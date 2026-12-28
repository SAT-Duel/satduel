import json
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from api.models import FriendDuel, PracticeAttempt, Profile, Question


@override_settings(RESEND_API_KEY='')
class MonitorActivityTests(TransactionTestCase):
    def setUp(self):
        self.now = timezone.now()

    def run_monitor(self):
        out = StringIO()
        with patch('api.management.commands.monitor_activity.timezone.now', return_value=self.now):
            call_command('monitor_activity', stdout=out)
        return json.loads(out.getvalue())

    def person(self, name, age_days=0, login_days=None, staff=False, bot=False, active=True, **profile):
        User = get_user_model()
        person = User.objects.create_user(
            username=name, date_joined=self.now-timedelta(days=age_days, seconds=1),
            last_login=None if login_days is None else self.now-timedelta(days=login_days, seconds=1),
            is_staff=staff, is_active=active,
        )
        Profile.objects.create(user=person, is_bot=bot, **profile)
        return person

    def duel(self, host, age_hours, accepted=False, guest=0, answers=0):
        duel = FriendDuel.objects.create(
            host=host, expires_at=self.now+timedelta(hours=48-age_hours),
            subject='math', difficulty='any', questions=[{}, {}],
            host_answers=['A']*answers, guest_answers=['B']*guest,
            guest_digest='x'*64 if accepted else '',
        )
        FriendDuel.objects.filter(pk=duel.pk).update(created_at=self.now-timedelta(hours=age_hours))
        return duel

    def test_empty_snapshot(self):
        data = self.run_monitor()
        self.assertEqual(data['eligible_registered'], 0)
        self.assertEqual(data['active_premium_subscription_linked'], 0)
        self.assertEqual(data['activity']['24h']['practice_users'], 0)
        self.assertEqual(data['friend_duels']['mature_7d']['both_completed'], 0)
        self.assertEqual(data['as_of'], self.now.isoformat())

    def test_eligibility_windows_and_adoption(self):
        a = self.person('synthetic_alpha', login_days=0, is_premium=True, stripe_subscription_id='secret-sub')
        b = self.person('synthetic_beta', age_days=3, login_days=3, is_premium=True,
                        free_week_claimed_at=self.now-timedelta(days=2))
        self.person('synthetic_expired', age_days=12, is_premium=True,
                    premium_until=self.now-timedelta(seconds=1), stripe_subscription_id='expired-sub')
        excluded = [self.person('staff', staff=True), self.person('bot', bot=True),
                    self.person('inactive', active=False)]
        q = Question.objects.create(question='synthetic-only', answer='A', difficulty=1,
                                    choice_a='a', choice_b='b', choice_c='c', choice_d='d')
        for person, days in [(a, 0), (a, 0), (b, 3), (b, 10), *((u, 0) for u in excluded)]:
            row = PracticeAttempt.objects.create(user=person, question=q, correct=True)
            PracticeAttempt.objects.filter(pk=row.pk).update(created_at=self.now-timedelta(days=days, seconds=1))
        self.duel(a, 60, True, 2, 2)
        self.duel(a, 65, True, 1, 2)
        self.duel(b, 66)
        self.duel(b, 90, True)
        self.duel(b, 8, True, 1, 1)
        self.duel(a, 300, True, 2, 2)
        for u in excluded:
            self.duel(u, 60, True, 2, 2)
        data = self.run_monitor()
        self.assertEqual(data['eligible_registered'], 3)
        self.assertEqual(data['active_premium'], 2)
        self.assertEqual(data['active_premium_subscription_linked'], 1)
        for name, expected in [
            ('24h', (1, 1, 1, 0)), ('7d', (2, 2, 2, 1)),
        ]:
            row = data['activity'][name]
            self.assertEqual(tuple(row[k] for k in ('new_accounts', 'last_login_users',
                                                    'practice_users', 'free_week_claims')), expected)
        for name, expected in [
            ('mature_24h', (3, 2, 2, 2, 1)),
            ('mature_7d', (4, 2, 3, 2, 1)),
            ('preliminary_48h', (1, 1, 1, 1, 0)),
        ]:
            row = data['friend_duels'][name]
            self.assertEqual(tuple(row[k] for k in ('invites', 'distinct_hosts', 'accepted',
                                                    'guest_started', 'both_completed')), expected)
        encoded = json.dumps(data)
        self.assertNotIn('synthetic_', encoded)
        self.assertNotIn('secret-sub', encoded)
        self.assertNotIn('expired-sub', encoded)

    def test_failure_prints_no_snapshot(self):
        out = StringIO()
        with patch('api.management.commands.monitor_activity.activity_snapshot',
                   side_effect=DatabaseError('secret data')):
            with self.assertRaisesRegex(CommandError, 'no snapshot produced'):
                call_command('monitor_activity', stdout=out)
        self.assertEqual(out.getvalue(), '')
