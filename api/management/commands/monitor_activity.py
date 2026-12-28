"""Read-only aggregate activity snapshot for an owner-operated monitor."""
import json
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, connection, transaction
from django.db.models import Count, F, Func, IntegerField, Q
from django.utils import timezone

from api.models import FriendDuel, PracticeAttempt, Profile


def _range(field, start, end):
    """Use half-open windows to avoid double-counting boundary timestamps."""
    return Q(**{f'{field}__gte': start, f'{field}__lt': end})


def _duel_counts(duels, array_length, start, end):
    cohort = duels.filter(_range('created_at', start, end)).annotate(
        question_count=Func('questions', function=array_length, output_field=IntegerField()),
        host_count=Func('host_answers', function=array_length, output_field=IntegerField()),
        guest_count=Func('guest_answers', function=array_length, output_field=IntegerField()),
    )
    accepted = ~Q(guest_digest='')
    return {
        'start': start.isoformat(),
        'end_exclusive': end.isoformat(),
        **cohort.aggregate(
            invites=Count('pk'),
            distinct_hosts=Count('host_id', distinct=True),
            accepted=Count('pk', filter=accepted),
            guest_started=Count('pk', filter=accepted & Q(guest_count__gt=0)),
            both_completed=Count('pk', filter=accepted & Q(
                question_count__gt=0,
                host_count=F('question_count'),
                guest_count=F('question_count'),
            )),
        ),
    }


def activity_snapshot(now, array_length):
    people = get_user_model().objects.filter(
        is_active=True, is_staff=False, profile__is_bot=False,
    )
    profiles = Profile.objects.filter(user__in=people)
    premium = profiles.filter(is_premium=True).filter(
        Q(premium_until__isnull=True) | Q(premium_until__gt=now),
    )
    attempts = PracticeAttempt.objects.filter(user__in=people)
    snapshot = {
        'schema_version': 1,
        'as_of': now.isoformat(),
        'eligible_registered': people.count(),
        'active_premium': premium.count(),
        # A link alone does not establish an invoice or payment.
        'active_premium_subscription_linked': premium.exclude(
            Q(stripe_subscription_id__isnull=True) | Q(stripe_subscription_id=''),
        ).count(),
        'activity': {},
        'friend_duels': {},
    }
    for days, name in [(1, '24h'), (7, '7d')]:
        start = now - timedelta(days=days)
        snapshot['activity'][name] = {
            'start': start.isoformat(),
            'end_exclusive': now.isoformat(),
            'new_accounts': people.filter(_range('date_joined', start, now)).count(),
            'last_login_users': people.filter(_range('last_login', start, now)).count(),
            'practice_users': attempts.filter(_range('created_at', start, now))
                .values('user_id').distinct().count(),
            'free_week_claims': profiles.filter(
                _range('free_week_claimed_at', start, now),
            ).count(),
        }
    # Invite creation cohorts, not click/guest-uniqueness/attribution metrics.
    # Every invite in a mature cohort has had its full 48-hour window.
    duels = FriendDuel.objects.filter(host__in=people)
    mature_end = now - timedelta(hours=48)
    for days, name in [(1, 'mature_24h'), (7, 'mature_7d')]:
        snapshot['friend_duels'][name] = _duel_counts(
            duels, array_length, mature_end - timedelta(days=days), mature_end,
        )
    snapshot['friend_duels']['preliminary_48h'] = _duel_counts(
        duels, array_length, mature_end, now,
    )
    return snapshot


class Command(BaseCommand):
    help = 'Print a private aggregate activity snapshot as JSON (no user records).'
    requires_system_checks = []

    def handle(self, *args, **options):
        # Fail closed: the reporting command must own its transaction.
        if connection.in_atomic_block:
            raise CommandError('Activity monitor must run outside an existing transaction.')
        if connection.vendor not in ('postgresql', 'sqlite'):
            raise CommandError('Unsupported database backend for activity monitor.')
        try:
            with transaction.atomic():
                if connection.vendor == 'postgresql':
                    with connection.cursor() as cursor:
                        cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
                        cursor.execute('SET LOCAL statement_timeout = 10000')
                    snapshot = activity_snapshot(timezone.now(), 'JSONB_ARRAY_LENGTH')
                else:
                    # SQLite supports local synthetic QA; enforce read-only here too.
                    with connection.cursor() as cursor:
                        cursor.execute('PRAGMA query_only')
                        original = cursor.fetchone()[0]
                        cursor.execute('PRAGMA query_only = ON')
                    try:
                        snapshot = activity_snapshot(timezone.now(), 'JSON_ARRAY_LENGTH')
                    finally:
                        with connection.cursor() as cursor:
                            cursor.execute(f'PRAGMA query_only = {int(original)}')
        except DatabaseError:
            # Don't leak SQL, connection details, identifiers, or bogus zeros.
            raise CommandError('Activity monitor failed; no snapshot produced.') from None
        # Emit only after successful transaction completion.
        self.stdout.write(json.dumps(snapshot, sort_keys=True))
