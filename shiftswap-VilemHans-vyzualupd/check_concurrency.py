"""Exercise simultaneous exchange decisions on a disposable SQLite database.

Run with the project's Python interpreter. A file-backed database is needed
because Django's shared in-memory SQLite tests use different locking rules.
"""
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from threading import Barrier
from time import perf_counter

import django
from django.conf import settings
from django.db import connections
from django.test import Client, TransactionTestCase
from django.utils import timezone


class ConcurrentRoster(TransactionTestCase):
    def test_employee_pages(self):
        from core.test_scale import create_roster

        _, _, users = create_roster()
        sessions = []
        for user in users:
            client = Client()
            client.force_login(user)
            sessions.append((user.pk, client))

        paths = ('/', '/api/calendar-events/', '/api/exchange-updates/')

        def browse(session):
            user_id, client = session
            elapsed = []
            try:
                for path in paths:
                    start = perf_counter()
                    response = client.get(path)
                    elapsed.append((perf_counter() - start) * 1000)
                    self.assertEqual(response.status_code, 200)
                    if path == '/':
                        self.assertEqual(response.context['shifts_total'], 20)
                    elif path == '/api/calendar-events/':
                        self.assertEqual(len(response.json()), 118)
                    else:
                        self.assertEqual(response.json()['offers'], 98)
                        self.assertEqual(response.json()['user'], user_id)
                return elapsed
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(browse, sessions))
        for path, timings in zip(paths, zip(*results)):
            print(f'{path} median {median(timings):.0f} ms, max {max(timings):.0f} ms')


class ConcurrentExchanges(TransactionTestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        from core.models import Company, Profile

        self.company = Company.objects.create(name='Test směn')
        self.people = [User.objects.create_user(username=f'user-{i}') for i in range(10)]
        self.clients = {}
        for i, user in enumerate(self.people):
            Profile.objects.create(user=user, company=self.company, role='manager' if i == 0 else 'employee')
            self.clients[user.pk] = Client()
            self.clients[user.pk].force_login(user)
        self.manager, self.owner, *self.candidates = self.people

    def shift(self, owner, days=1, status='assigned'):
        from core.models import Shift

        start = timezone.now() + timedelta(days=days)
        return Shift.objects.create(company=self.company, user=owner, status=status,
                                    start_time=start, end_time=start + timedelta(hours=4))

    def race(self, actions):
        # Separate sessions, requests and database connections even when the
        # same employee submits a form from several tabs at once.
        gate = Barrier(len(actions), timeout=15)

        def submit(action):
            user_id, url = action
            client = Client()
            client.cookies.update(self.clients[user_id].cookies)
            try:
                gate.wait()
                return client.post(url).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(actions)) as pool:
            self.assertEqual(list(pool.map(submit, actions)), [302] * len(actions))

    def test_two_owners_accept_the_same_counter(self):
        from core.models import ShiftRequest

        counter = self.shift(self.owner)
        for day, person in enumerate(self.candidates[:2], start=2):
            shift = self.shift(person, days=day, status='offered')
            self.clients[self.owner.pk].post(f'/request/{shift.pk}/', {'offered_shift': counter.pk})
        bids = ShiftRequest.objects.filter(offered_shift=counter)
        self.assertEqual(bids.count(), 2)
        self.race([(bid.offered_by_id, f'/approve/{bid.pk}/') for bid in bids])
        winner = bids.get(status='approved')
        loser = bids.get(status='cancelled')
        counter.refresh_from_db()
        self.assertEqual(counter.user_id, winner.offered_by_id)
        self.assertEqual(winner.shift.user_id, self.owner.pk)
        self.assertEqual(loser.shift.user_id, loser.offered_by_id)
        self.assertEqual(loser.shift.status, 'offered')

    def direct_race(self, days):
        from core.models import ShiftRequest

        shift = self.shift(self.owner, days)
        self.clients[self.owner.pk].post(f'/offer/{shift.pk}/', {
            'direct_offer': '1', 'target_user': [u.pk for u in self.candidates],
        })
        offers = ShiftRequest.objects.filter(shift=shift)
        self.assertEqual(offers.count(), len(self.candidates))
        self.race([(r.accepted_by_id, f'/approve/{r.pk}/') for r in offers])
        self.assertEqual(offers.filter(status='cancelled').count(), len(self.candidates) - 1)
        return shift, offers.get(recipient_approved=True)

    def assert_transferred_once(self, shift, winner):
        from core.models import ShiftRequest, ShiftSwapLog

        shift.refresh_from_db()
        self.assertEqual(shift.user_id, winner.accepted_by_id)
        self.assertEqual(ShiftRequest.objects.get(shift=shift, status='approved'), winner)
        self.assertFalse(ShiftRequest.objects.filter(shift=shift, status='pending').exists())
        self.assertEqual(ShiftSwapLog.objects.get(shift=shift, action='approved').to_user_id, shift.user_id)

    def test_direct_offers(self):
        for day in range(1, 6):
            with self.subTest(day=day):
                self.assert_transferred_once(*self.direct_race(day))

    def test_manager_approval(self):
        self.company.manager_approval_required = True
        self.company.save()
        shift, winner = self.direct_race(1)
        shift.refresh_from_db()
        self.assertEqual(shift.user, self.owner)
        self.assertEqual(winner.status, 'pending')
        self.race([(self.manager.pk, f'/approve/{winner.pk}/')] * 3)
        self.assert_transferred_once(shift, winner)

    def test_market_requests(self):
        from core.models import ShiftRequest

        shift = self.shift(self.owner, status='offered')
        self.race([(u.pk, f'/request/{shift.pk}/') for u in self.candidates] * 2)
        requests = ShiftRequest.objects.filter(shift=shift)
        self.assertEqual(requests.count(), len(self.candidates))
        self.race([(self.owner.pk, f'/approve/{r.pk}/') for r in requests])
        self.assert_transferred_once(shift, requests.get(status='approved'))

    def test_same_recipient_overlapping_shifts(self):
        from core.models import ShiftRequest

        recipient = self.candidates[0]
        for owner in [self.owner, self.candidates[1]]:
            shift = self.shift(owner)
            self.clients[owner.pk].post(f'/offer/{shift.pk}/', {'target_user': recipient.pk})
        offers = ShiftRequest.objects.filter(accepted_by=recipient)
        self.assertEqual(offers.count(), 2)
        self.race([(recipient.pk, f'/approve/{r.pk}/') for r in offers])
        self.assertEqual(recipient.shifts.count(), 1)
        self.assertEqual(offers.get(status='approved').shift, recipient.shifts.get())


if __name__ == '__main__':
    os.environ.update(DJANGO_SETTINGS_MODULE='shift_swap.settings', DJANGO_DEBUG='True',
                      DATABASE_URL='', DJANGO_EMAIL_HOST='')
    with TemporaryDirectory(prefix='shiftswap-check-') as folder:
        settings.DATABASES['default']['NAME'] = ':memory:'
        settings.DATABASES['default']['TEST'] = {'NAME': str(Path(folder) / 'concurrency.sqlite3')}
        django.setup()
        from django.core.management import call_command

        call_command('test', '__main__', interactive=False, verbosity=1)
