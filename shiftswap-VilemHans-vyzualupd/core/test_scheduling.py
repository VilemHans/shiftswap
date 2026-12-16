from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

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
