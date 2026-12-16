"""Regression tests for a four-week roster and a second company."""
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from .forms import get_team_hours_in_period, get_week_start
from .models import (
    Company, Notification, Position, Profile, Shift, ShiftRequest, ShiftSwapLog, ShiftTemplate,
)


def create_roster():
    """Populate an isolated Django test database for single and concurrent reads."""
    company = Company.objects.create(name='Provoz A')
    manager = User.objects.create_user(username='manager-a')
    Profile.objects.create(company=company, user=manager, role='manager')
    people = User.objects.bulk_create([
        User(username=f'worker-{i:02d}', password='!') for i in range(50)
    ])
    profiles = Profile.objects.bulk_create([
        Profile(user=u, company=company, login_name=u.username,
                shift_preferences={'slots': ['0-morning', '3-afternoon']})
        for u in people
    ])
    positions = [Position.objects.create(company=company, name=f'Pozice {i}') for i in range(3)]
    Profile.positions.through.objects.bulk_create([
        Profile.positions.through(profile_id=p.pk, position_id=positions[i % 3].pk)
        for i, p in enumerate(profiles)
    ])
    monday = get_week_start(timezone.now()) + timedelta(weeks=1)
    shifts = []
    for i, employee in enumerate(people):
        for n in range(20):
            day = 7 * (n // 5) + (n % 5 + i) % 7
            start = monday + timedelta(days=day, hours=(6, 14, 22)[i % 3])
            shifts.append(Shift(
                company=company, user=employee, start_time=start,
                end_time=start + timedelta(hours=6), position=positions[i % 3],
                status='offered' if (n + i) % 10 == 0 else 'assigned',
            ))
    Shift.objects.bulk_create(shifts)
    return company, manager, people


class RosterScaleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.company, cls.manager, cls.people = create_roster()
        start = get_week_start(timezone.now()) + timedelta(weeks=1)
        other = Company.objects.create(name='Provoz B')
        outsider = User.objects.create_user(username='outside-team')
        Profile.objects.create(user=outsider, company=other, role='manager')
        cls.foreign = Shift.objects.create(
            user=outsider, company=other, status='offered', note='outside-team',
            start_time=start, end_time=start + timedelta(hours=6),
        )
        cls.notice = Notification.objects.create(user=outsider, shift=cls.foreign,
                                                 title='outside-team', message='outside-team')

    def test_manager_dashboard_and_calendar(self):
        for i, employee in enumerate(self.people[:12]):
            ShiftTemplate.objects.create(
                employee=employee, company=self.company, name=f'Týden {i}',
                start_time=time(6), end_time=time(12), weekdays=[0, 2],
            )
            ShiftSwapLog.objects.create(
                company=self.company, action='approved', performed_by=self.manager,
                from_user=employee, to_user=self.people[i + 1], shift_summary=f'Směna {i}',
            )
        self.client.force_login(self.manager)
        with CaptureQueriesContext(connection) as queries:
            page = self.client.get('/')
        self.assertNotContains(page, 'outside-team')
        self.assertEqual(page.context['company_shifts_total'], 1000)
        self.assertEqual(len(page.context['employee_hours']), 51)
        self.assertEqual(page.context['market_total'], 100)
        with CaptureQueriesContext(connection) as calendar_queries:
            calendar = self.client.get('/api/calendar-events/', {'all': 1})
        events = calendar.json()
        self.assertEqual(len(events), 1000)
        self.assertEqual({e['extendedProps']['employeeId'] for e in events}, {u.pk for u in self.people})
        self.assertEqual({e['extendedProps']['position'] for e in events}, {'Pozice 0', 'Pozice 1', 'Pozice 2'})
        self.assertEqual({e['extendedProps']['owner'] for e in events}, {u.username for u in self.people})
        self.assertLessEqual(len(calendar_queries), 10)
        self.assertLessEqual(len(queries), 40)

    def test_employee_market_and_calendar_are_scoped_before_pagination(self):
        employee = self.people[0]
        self.client.force_login(employee)
        with CaptureQueriesContext(connection) as queries:
            page = self.client.get('/')
        self.assertNotContains(page, 'outside-team')
        self.assertEqual(page.context['market_total'], 98)
        self.assertEqual(page.context['shifts_total'], 20)
        self.assertEqual(len(page.context['shifts']), 10)
        self.assertEqual(len(page.context['market_shifts']), 10)
        self.assertEqual(len(page.context['colleagues']), 50)
        self.assertLessEqual(len(queries), 25)
        events = self.client.get('/api/calendar-events/', {'all': 1}).json()
        own = {e['id'] for e in events if e['extendedProps']['type'] == 'my_shift'}
        self.assertEqual(own, set(employee.shifts.values_list('pk', flat=True)))
        self.assertEqual(len(events), 118)
        self.assertNotIn(self.foreign.pk, [e['id'] for e in events])
        self.assertEqual(self.client.get('/calendar/export.ics').content.count(b'BEGIN:VEVENT'), 20)
        eligible = {e['id'] for e in events if e['extendedProps']['type'] == 'market_shift'
                    and not e['extendedProps']['hasConflict']}
        self.assertTrue(eligible)
        visible = self.client.get('/', {'hide_conflicts': 1}).context['market_shifts']
        self.assertEqual(visible.paginator.count, len(eligible))
        self.assertEqual({s.pk for s in visible.paginator.object_list}, eligible)

    def test_other_company_cannot_be_targeted_from_this_roster(self):
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get('/api/exchange-updates/').json()['offers'], 100)
        self.assertEqual(self.client.get('/api/notifications/').json()['items'], [])
        self.assertEqual(self.client.get('/', {'notice': self.notice.pk}).status_code, 404)
        self.assertEqual(self.client.post(f'/delete-shift/{self.foreign.pk}/').status_code, 404)
        self.assertEqual(self.client.post(f'/request/{self.foreign.pk}/').status_code, 404)
        self.assertTrue(Shift.objects.filter(pk=self.foreign.pk, status='offered').exists())
        self.assertFalse(ShiftRequest.objects.exists())

    def test_team_totals_clip_both_boundaries_and_use_elapsed_hours(self):
        # A fixed month outside the generated roster, with the Prague spring clock change.
        zone = ZoneInfo('Europe/Prague')
        start = datetime(2020, 3, 1, tzinfo=zone)
        end = datetime(2020, 4, 1, tzinfo=zone)
        for user, begin, finish in [
            (self.people[0], start - timedelta(hours=4), start + timedelta(hours=3)),
            (self.people[0], end - timedelta(minutes=90), end + timedelta(hours=2)),
            (self.people[1], datetime(2020, 3, 29, 1, tzinfo=zone), datetime(2020, 3, 29, 5, tzinfo=zone)),
            (self.people[2], end, end + timedelta(hours=4)),
            (self.foreign.user, start, start + timedelta(hours=6)),
        ]:
            Shift.objects.create(user=user, company=user.profile.company, start_time=begin, end_time=finish)
        with self.assertNumQueries(1):
            hours = get_team_hours_in_period(self.company, start, end)
        self.assertEqual(hours, {self.people[0].pk: 4.5, self.people[1].pk: 3})
