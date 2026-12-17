from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from .availability import Availability, Conflict
from .exchange import offer_revision
from .forms import get_week_start, has_weekly_limit_violation
from .models import Company, Notification, Profile, Shift, ShiftRequest, ShiftSwapLog


class CalendarChangeTests(TestCase):
    def setUp(self):
        company = Company.objects.create(name='Provozovna')
        manager = User.objects.create_user(username='manager')
        owner = User.objects.create_user(username='owner')
        Profile.objects.create(user=manager, role='manager', company=company)
        Profile.objects.create(user=owner, company=company)
        self.client.force_login(manager)
        self.start = timezone.now().replace(microsecond=0) + timedelta(days=2)
        self.shift = Shift.objects.create(
            company=company, user=owner, status='offered', reminder_sent_at=timezone.now(),
            start_time=self.start, end_time=self.start + timedelta(hours=4),
        )
        self.bid = ShiftRequest.objects.create(shift=self.shift, offered_by=owner, accepted_by=manager)
        self.move_url = f'/api/calendar-events/{self.shift.pk}/move/'

    def assert_unchanged(self):
        saved = Shift.objects.get(pk=self.shift.pk)
        self.assertEqual(saved.start_time, self.shift.start_time)
        self.assertEqual(saved.end_time, self.shift.end_time)
        self.assertEqual(saved.reminder_sent_at, self.shift.reminder_sent_at)
        self.bid.refresh_from_db()
        self.assertEqual(self.bid.status, 'pending')
        self.assertFalse(Notification.objects.exists())
        self.assertFalse(ShiftSwapLog.objects.exists())

    def test_same_calendar_time_keeps_request_and_reminder(self):
        response = self.client.post(self.move_url, {
            'start': timezone.localtime(self.start).isoformat(),
            'end': timezone.localtime(self.shift.end_time).isoformat(),
        })
        self.assertEqual(response.status_code, 200)
        self.assert_unchanged()

    def test_stale_manager_actions_preserve_newer_changes_and_requests(self):
        old = offer_revision(self.shift)
        self.shift.note = 'Změněná směna'
        self.shift.save(update_fields=['note'])
        data = {
            'shift_revision': old,
            'start': (self.start + timedelta(days=1)).isoformat(),
            'end': (self.shift.end_time + timedelta(days=1)).isoformat(),
        }
        response = self.client.post(self.move_url, data)
        self.assertEqual(response.status_code, 409)
        self.client.post(f'/delete-shift/{self.shift.pk}/', data)
        self.assert_unchanged()
        current = offer_revision(self.shift)
        self.assertContains(self.client.get('/'), f'name="shift_revision" value="{current}"')
        event = self.client.get('/api/calendar-events/?all=1').json()[0]
        self.assertEqual(event['extendedProps']['shiftRevision'], current)
        data['shift_revision'] = current
        self.assertEqual(self.client.post(self.move_url, data).status_code, 200)

    def test_long_note_does_not_exceed_log_column(self):
        self.shift.note = 'Dlouhá poznámka ' * 25
        self.shift.save(update_fields=['note'])
        self.client.post(f'/delete-shift/{self.shift.pk}/')
        log = ShiftSwapLog.objects.get(action='deleted')
        self.assertLessEqual(len(log.shift_summary), ShiftSwapLog._meta.get_field('shift_summary').max_length)
        self.assertIn('Dlouhá poznámka', log.shift_summary)

    def test_exact_weekly_limit_for_planning_and_exchange(self):
        employee = self.shift.user
        company = self.shift.company
        monday = get_week_start(self.start) + timedelta(weeks=2, hours=8)
        for day, minutes in enumerate((420, 450, 530, 530)):
            start = monday + timedelta(days=day)
            Shift.objects.create(company=company, user=employee, start_time=start,
                                 end_time=start + timedelta(minutes=minutes))
        friday = monday + timedelta(days=4)
        proposal = Shift(company=company, start_time=friday, end_time=friday + timedelta(minutes=470))
        checks = Availability(company, [employee], [proposal])
        self.assertFalse(has_weekly_limit_violation(employee, friday, proposal.end_time))
        self.assertIsNone(checks.conflict(employee, proposal))
        proposal.end_time += timedelta(seconds=1)
        self.assertTrue(has_weekly_limit_violation(employee, friday, proposal.end_time))
        self.assertEqual(checks.conflict(employee, proposal), Conflict.HOURS)

    def test_calendar_rejects_nonexistent_local_start(self):
        response = self.client.post(self.move_url, {
            'start': '2027-03-28T02:30', 'end': '2027-03-28T03:15',
        })
        self.assertEqual(response.status_code, 400)
        self.assert_unchanged()

    def test_edit_rejects_repeated_hour_without_offset(self):
        self.client.post(f'/update-shift/{self.shift.pk}/', {
            'employee_id': self.shift.user_id, 'start_time': '31.10.2027 01:00',
            'end_time': '31.10.2027 02:30',
        })
        self.assert_unchanged()

    def test_calendar_respects_explicit_offsets_during_time_change(self):
        response = self.client.post(self.move_url, {
            'start': '2027-10-31T02:30:00+02:00', 'end': '2027-10-31T02:30:00+01:00',
        })
        self.assertEqual(response.status_code, 200)
        self.shift.refresh_from_db()
        self.assertEqual(self.shift.end_time - self.shift.start_time, timedelta(hours=1))
        self.bid.refresh_from_db()
        self.assertEqual(self.bid.status, 'rejected')
