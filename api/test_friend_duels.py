from datetime import timedelta

from django.contrib.auth.models import User
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from api.models import FriendDuel, Profile, Question


@override_settings(FRIEND_DUELS_ENABLED=True)
class FriendDuelTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.host = User.objects.create_user(username='duel_host')
        cls.profile = Profile.objects.create(user=cls.host)
        for index in range(16):
            Question.objects.create(question=f'Math prompt {index}', choice_a='One', choice_b='Two',
                                    choice_c='Three', choice_d='Four', answer='A', difficulty=3,
                                    question_type='Linear equations in one variable', explanation='Answer explanation')

    def setUp(self):
        self.client.force_authenticate(self.host)
        self.guest = APIClient()
        self.invites = reverse('friend_duels')
        self.key = 'a' * 64

    def create(self, count=1, subject='math'):
        return self.client.post(self.invites, {'count': count, 'subject': subject}, format='json')

    def play(self, client, address, action='state', guest_key=None, **data):
        payload = {'action': action, **data}
        if guest_key:
            payload['guest_key'] = guest_key
        return client.post(address, payload, format='json')

    def test_entitlement_controls_question_count(self):
        self.assertEqual(self.client.get(self.invites).data['cap'], 5)
        self.assertEqual(self.create(6).status_code, 400)
        self.assertEqual(self.create(5).data['count'], 5)
        self.profile.is_premium = True
        self.profile.save(update_fields=['is_premium'])
        self.assertEqual(self.client.get(self.invites).data['cap'], 15)
        self.assertEqual(self.create(15).data['count'], 15)
        self.assertEqual(self.create(16).status_code, 400)
        self.profile.premium_until = timezone.now() - timedelta(seconds=1)
        self.profile.save(update_fields=['premium_until'])
        self.assertEqual(self.create(6).status_code, 400)

    def test_guest_and_host_play_same_set_and_review_only_at_end(self):
        initial_elo = self.profile.elo_rating
        created = self.create(2)
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data['subject'], 'math')
        address = reverse('play_friend_duel', args=[created.data['code']])
        invite = self.play(self.guest, address).data
        self.assertEqual(invite['role'], 'invite')
        self.assertNotIn('question', invite)
        self.assertNotIn('host', invite)
        self.assertNotIn('review', invite)
        joined = self.play(self.guest, address, 'join', self.key)
        self.assertEqual(joined.status_code, 200, joined.data)
        self.assertEqual(joined.data['question'], created.data['question'])
        self.assertEqual(set(joined.data['question']), {'prompt', 'choices', 'subject'})
        self.assertEqual(joined.data['question']['subject'], 'math')
        self.assertEqual(self.play(APIClient(), address, 'join', 'b' * 64).status_code, 403)

        first_host = self.play(self.client, address, 'answer', index=0, choice='A')
        first_guest = self.play(self.guest, address, 'answer', self.key, index=0, choice='A')
        self.assertEqual(first_host.data['question'], first_guest.data['question'])
        self.assertNotEqual(first_host.data['question'], joined.data['question'])
        repeated = self.play(self.client, address, 'answer', index=0, choice='A')
        self.assertEqual(repeated.data['answered'], 1)
        waiting = self.play(self.client, address, 'answer', index=1, choice='A').data
        self.assertNotIn('question', waiting)
        self.assertNotIn('review', waiting)
        completed = self.play(self.guest, address, 'answer', self.key, index=1, choice='A').data
        self.assertEqual(completed['outcome'], 'tie')
        self.assertEqual(completed['score'], 2)
        self.assertEqual(completed['review'][0]['explanation'], 'Answer explanation')
        self.assertEqual(self.play(self.client, address).data['outcome'], 'tie')
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.elo_rating, initial_elo)

    def test_authentication_and_expiry(self):
        self.assertIn(self.guest.post(self.invites, {'count': 1, 'subject': 'math'}, format='json').status_code,
                      (401, 403))
        self.assertEqual(self.create(subject='unavailable').status_code, 400)
        code = self.create().data['code']
        duel = FriendDuel.objects.get(pk=code)
        self.assertAlmostEqual((duel.expires_at - duel.created_at).total_seconds(), 48 * 3600, delta=2)
        FriendDuel.objects.filter(pk=code).update(expires_at=timezone.now() - timedelta(seconds=1))
        address = reverse('play_friend_duel', args=[code])
        self.assertEqual(self.play(self.guest, address, 'join', self.key).status_code, 410)

    @override_settings(FRIEND_DUELS_ENABLED=False)
    def test_disabled_until_configured(self):
        self.assertEqual(self.client.get(self.invites).status_code, 404)
