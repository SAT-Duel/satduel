from datetime import timedelta
from hashlib import sha256
from hmac import compare_digest
import random

from django.conf import settings
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from api.models import FriendDuel, Question, TestSection
from api.views.party_views import DIFFICULTY_RANGES


class CreateDuel(serializers.Serializer):
    count = serializers.IntegerField(min_value=1, max_value=15)
    subject = serializers.CharField(max_length=32)
    difficulty = serializers.ChoiceField(choices=['any', 'easy', 'medium', 'hard'], default='any')


class PlayDuel(serializers.Serializer):
    action = serializers.ChoiceField(choices=['state', 'join', 'answer'])
    guest_key = serializers.RegexField(r'^[a-f0-9]{64}$', required=False)
    index = serializers.IntegerField(required=False, min_value=0, max_value=14)
    choice = serializers.ChoiceField(choices=['A', 'B', 'C', 'D'], required=False)


def _meta(duel):
    complete = (len(duel.host_answers) == len(duel.questions)
                and len(duel.guest_answers) == len(duel.questions))
    state = 'complete' if complete else 'expired' if duel.expires_at <= timezone.now() else 'open'
    return {'code': duel.pk, 'count': len(duel.questions), 'subject': duel.subject,
            'difficulty': duel.difficulty, 'expires_at': duel.expires_at, 'state': state}


def _player_view(duel, host):
    data = _meta(duel)
    data['role'] = 'host' if host else 'guest'
    mine = duel.host_answers if host else duel.guest_answers
    theirs = duel.guest_answers if host else duel.host_answers
    data['answered'] = len(mine)
    if data['state'] == 'complete':
        correct = [row['correct'] for row in duel.questions]
        score = sum(a == b for a, b in zip(mine, correct))
        other_score = sum(a == b for a, b in zip(theirs, correct))
        data.update(score=score, other_score=other_score,
                    outcome='tie' if score == other_score else 'win' if score > other_score else 'loss',
                    review=[dict(row, selected=answer) for row, answer in zip(duel.questions, mine)])
    elif data['state'] == 'open' and len(mine) < len(duel.questions):
        question = duel.questions[len(mine)]
        data['question'] = {key: question[key] for key in ('prompt', 'choices', 'subject')}
    return data


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def friend_duels(request):
    if not settings.FRIEND_DUELS_ENABLED:
        raise Http404
    profile = request.user.profile
    cap = 15 if profile.has_premium else 5
    prep = profile.active_test_prep
    sections = TestSection.objects.filter(test_prep=prep, active=True)
    if request.method == 'GET':
        rows = FriendDuel.objects.filter(host=request.user).order_by('-created_at')[:12]
        return Response({'cap': cap, 'sections': list(sections.values('code', 'name')),
                         'duels': [dict(_meta(row), answered=len(row.host_answers)) for row in rows]})

    form = CreateDuel(data=request.data)
    form.is_valid(raise_exception=True)
    count, subject, difficulty = (form.validated_data[key] for key in ('count', 'subject', 'difficulty'))
    if count > cap:
        return Response({'error': f'Your plan allows up to {cap} questions.'}, status=400)
    subjects = list(sections.values_list('code', flat=True))
    if subject != 'mixed' and subject not in subjects:
        return Response({'error': 'Choose an available question type.'}, status=400)
    lo, hi = (1, 5) if difficulty == 'any' else DIFFICULTY_RANGES[difficulty]
    pool = Question.objects.filter(test_prep=prep, subject__in=subjects if subject == 'mixed' else [subject],
                                   difficulty__range=(lo, hi))
    ids = list(pool.values_list('pk', flat=True))
    if len(ids) < count:
        return Response({'error': 'Not enough questions. Choose fewer questions or try Mixed or Any difficulty.'},
                        status=400)
    chosen = random.sample(ids, count)
    questions = pool.in_bulk(chosen)
    if len(questions) != count:
        return Response({'error': 'The question pool just changed. Try again.'}, status=409)
    snapshot = [{'prompt': q.question, 'subject': q.subject,
                 'choices': [q.choice_a, q.choice_b, q.choice_c, q.choice_d],
                 'correct': q.answer, 'explanation': q.explanation or ''}
                for q in (questions[pk] for pk in chosen)]
    with transaction.atomic():
        type(request.user).objects.select_for_update().get(pk=request.user.pk)
        if FriendDuel.objects.filter(host=request.user, expires_at__gt=timezone.now()).count() >= 12:
            return Response({'error': 'You already have 12 recent invites. Wait for one to expire.'}, status=429)
        duel = FriendDuel.objects.create(host=request.user, subject=subject, difficulty=difficulty,
                                        expires_at=timezone.now() + timedelta(hours=48), questions=snapshot)
    return Response(_player_view(duel, host=True), status=201)


@api_view(['POST'])
@permission_classes([AllowAny])
@transaction.atomic
def play_friend_duel(request, code):
    if not settings.FRIEND_DUELS_ENABLED:
        raise Http404
    form = PlayDuel(data=request.data)
    form.is_valid(raise_exception=True)
    action = form.validated_data['action']
    key = form.validated_data.get('guest_key')
    digest = sha256(key.encode()).hexdigest() if key else ''
    duel = get_object_or_404(FriendDuel.objects.select_for_update(), pk=code)
    host = request.user.is_authenticated and request.user.pk == duel.host_id
    guest = bool(digest and duel.guest_digest and compare_digest(digest, duel.guest_digest))
    data = _meta(duel)
    if data['state'] == 'expired':
        return Response({'error': 'This challenge expired after 48 hours.'}, status=410)
    if not (host or guest):
        if duel.guest_digest or data['state'] == 'complete':
            return Response({'error': 'This invite is already in use. Reopen it in the browser that joined.'},
                            status=403)
        if action == 'state':
            return Response(dict(data, role='invite'))
        if action != 'join' or not digest:
            return Response({'error': 'Join the challenge before playing.'}, status=403)
        duel.guest_digest = digest
        duel.save(update_fields=['guest_digest'])
    if action == 'answer' and data['state'] == 'open':
        field = 'host_answers' if host else 'guest_answers'
        answers = getattr(duel, field)
        index = form.validated_data.get('index')
        choice = form.validated_data.get('choice')
        if index is None or choice is None:
            return Response({'error': 'Select one answer.'}, status=400)
        if index == len(answers) and index < len(duel.questions):
            answers.append(choice)
            duel.save(update_fields=[field])
        elif index >= len(answers) or answers[index] != choice:
            return Response({'error': 'That question is no longer current. Refresh and continue.'}, status=409)
    return Response(_player_view(duel, host))
