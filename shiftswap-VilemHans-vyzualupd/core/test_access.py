from datetime import time, timedelta
from io import StringIO
from smtplib import SMTPException
from unittest.mock import patch

from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.core import mail
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlsafe_base64_encode

from .models import Company, Notification, Position, Profile, Shift, ShiftRequest, ShiftTemplate


class CompanyAccessTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.a = Company.objects.create(name='Firma A')
        cls.b = Company.objects.create(name='Firma B')
        cls.manager = cls.member('manager_a', cls.a, 'manager')
        cls.employee = cls.member('employee_a', cls.a)
        cls.colleague = cls.member('colleague_a', cls.a)
        cls.outside = cls.member('employee_b', cls.b)
        cls.other_manager = cls.member('manager_b', cls.b, 'manager')
        cls.start = timezone.now() + timedelta(hours=8)
        cls.own = cls.shift(cls.employee, cls.a)
        cls.foreign = cls.shift(cls.outside, cls.b, 'offered')
        cls.position = Position.objects.create(company=cls.b, name='Pozice B')
        cls.template = ShiftTemplate.objects.create(
            company=cls.b, employee=cls.outside, name='Týden B',
            start_time=time(8), end_time=time(16), weekdays=[0],
        )

    @staticmethod
    def member(name, company, role='employee'):
        user = User.objects.create_user(username=name)
        Profile.objects.create(user=user, company=company, role=role)
        return user

    @classmethod
    def shift(cls, user, company, status='assigned'):
        return Shift.objects.create(
            user=user, company=company, start_time=cls.start,
            end_time=cls.start + timedelta(hours=4), status=status, note=company.name,
        )

    def test_missing_membership_even_with_only_one_company(self):
        self.b.delete()
        for user in [User.objects.create_user('no_profile'), self.member('detached', None)]:
            self.client.force_login(user)
            for url in ['/', '/api/calendar-events/', '/calendar/export.ics']:
                self.assertEqual(self.client.get(url).status_code, 403)

    def test_inactive_profile_blocks_existing_session(self):
        self.client.force_login(self.manager)
        Profile.objects.filter(user=self.manager).update(is_active=False)
        self.assertEqual(self.client.get('/').status_code, 403)
        self.assertEqual(self.client.post(f'/delete-shift/{self.own.pk}/').status_code, 403)
        self.assertTrue(Shift.objects.filter(pk=self.own.pk).exists())

    def test_staff_manager_is_not_platform_operator(self):
        self.manager.is_staff = True
        self.manager.save(update_fields=['is_staff'])
        self.client.force_login(self.manager)
        self.assertNotContains(self.client.get('/'), '/admin/core/shiftswaplog/')
        for url in ['/admin/', '/admin/core/shiftswaplog/']:
            self.assertRedirects(self.client.get(url), '/admin/login/?next=' + url,
                                 fetch_redirect_response=False)

    def test_operator_without_company_uses_admin_only(self):
        operator = User.objects.create_superuser('platform')
        self.client.force_login(operator)
        session = self.client.session
        session['operator_verified'] = operator.pk
        session.save()
        self.assertRedirects(self.client.get('/'), '/admin/')
        self.assertEqual(self.client.get('/api/calendar-events/?all=1').status_code, 403)
        self.assertEqual(self.client.post(f'/delete-shift/{self.foreign.pk}/').status_code, 403)

    def test_manager_calendar_and_dashboard_only_include_own_company(self):
        self.client.force_login(self.manager)
        self.assertNotContains(self.client.get('/'), self.outside.username)
        events = self.client.get('/api/calendar-events/?all=1').json()
        self.assertEqual([event['id'] for event in events], [self.own.pk])
        self.assertEqual(self.client.get('/api/calendar-events/', {
            'all': '1', 'employee': self.outside.pk,
        }).json(), [])

    def test_employee_cannot_use_manager_controls(self):
        self.client.force_login(self.colleague)
        self.assertEqual(self.client.get('/api/calendar-events/?all=1').json(), [])
        self.client.post(f'/employee/{self.employee.pk}/manage/', {})
        self.client.post(f'/delete-shift/{self.own.pk}/')
        self.client.post('/position/create/', {'name': 'Nová pozice'})
        self.client.post('/company/settings/', {
            'minimum_rest_hours': '6', 'maximum_weekly_hours': '55',
        })
        self.a.refresh_from_db()
        self.employee.refresh_from_db()
        self.assertEqual(self.a.maximum_weekly_hours, 40)
        self.assertFalse(Position.objects.filter(company=self.a).exists())
        self.assertTrue(self.employee.is_active)
        self.assertTrue(Shift.objects.filter(pk=self.own.pk).exists())

    def test_foreign_objects_are_not_accessible_to_manager(self):
        self.client.force_login(self.manager)
        start = self.start + timedelta(days=1)
        payload = {'start': start.isoformat(), 'end': (start + timedelta(hours=4)).isoformat()}
        for name, pk in [
            ('delete_shift', self.foreign.pk), ('move_calendar_shift', self.foreign.pk),
            ('update_shift', self.foreign.pk), ('request_shift', self.foreign.pk),
            ('manage_employee', self.outside.pk), ('delete_position', self.position.pk),
            ('generate_template_shifts', self.template.pk), ('delete_shift_template', self.template.pk),
        ]:
            with self.subTest(name=name):
                self.assertEqual(self.client.post(reverse(name, args=[pk]), payload).status_code, 404)
        self.foreign.refresh_from_db()
        self.outside.refresh_from_db()
        self.template.refresh_from_db()
        self.position.refresh_from_db()
        self.assertTrue(self.outside.is_active)
        self.assertTrue(self.template.is_active)
        self.assertEqual(self.foreign.start_time, self.start)
        self.assertFalse(ShiftRequest.objects.exists())

    def test_manager_cannot_edit_privileged_accounts_or_assign_foreign_positions(self):
        self.client.force_login(self.manager)
        self.colleague.is_staff = True
        self.colleague.save(update_fields=['is_staff'])
        for target in [self.colleague, self.manager]:
            response = self.client.post(reverse('manage_employee', args=[target.pk]))
            self.assertEqual(response.status_code, 404)
        self.client.post(reverse('manage_employee', args=[self.employee.pk]), {
            'positions': [self.position.pk],
        })
        self.employee.refresh_from_db()
        self.assertTrue(self.employee.is_active)
        self.assertFalse(self.employee.profile.positions.exists())

    def test_foreign_swap_is_hidden_and_unchanged(self):
        swap = ShiftRequest.objects.create(
            shift=self.foreign, offered_by=self.outside, accepted_by=self.other_manager,
        )
        self.client.force_login(self.manager)
        for action in ['approve_request', 'reject_request', 'cancel_direct_offer']:
            self.assertEqual(self.client.post(reverse(action, args=[swap.pk])).status_code, 404)
        swap.refresh_from_db()
        self.assertEqual(swap.status, 'pending')
        self.assertFalse(Notification.objects.exists())

    def test_mismatched_shift_not_exposed_or_offered(self):
        wrong = self.shift(self.employee, self.b)
        self.client.force_login(self.employee)
        for url in ['/', '/api/calendar-events/', '/calendar/export.ics']:
            self.assertNotContains(self.client.get(url), self.b.name)
        self.assertEqual(self.client.post(f'/offer/{wrong.pk}/').status_code, 404)
        self.assertEqual(self.client.post(f'/offer/{self.own.pk}/', {
            'target_user': self.outside.pk,
        }).status_code, 404)
        self.assertFalse(ShiftRequest.objects.exists())
        self.assertFalse(Notification.objects.exists())

    def test_reminders_skip_inactive_and_mismatched_accounts(self):
        wrong = self.shift(self.employee, self.b)
        inactive = self.shift(self.colleague, self.a)
        Profile.objects.filter(user=self.colleague).update(is_active=False)
        call_command('send_shift_reminders', stdout=StringIO())
        # A public offer still belongs to the original employee until transferred.
        self.assertCountEqual(
            Notification.objects.values_list('user_id', 'shift_id'),
            [(self.employee.pk, self.own.pk), (self.outside.pk, self.foreign.pk)],
        )
        self.assertFalse(Shift.objects.filter(pk__in=[wrong.pk, inactive.pk], reminder_sent_at__isnull=False).exists())

    def test_invitation_failure_is_reported_and_employee_can_reset_password(self):
        self.client.force_login(self.manager)
        for index, result in enumerate([SMTPException('SMTP unavailable'), 0]):
            email = f'invitee{index}@example.com'
            with self.subTest(result=result), patch(
                'django.core.mail.EmailMultiAlternatives.send', side_effect=[result],
            ), self.assertLogs(level='ERROR'):
                response = self.client.post('/employee/create/', {
                    'username': f'invitee{index}', 'email': email,
                })
                employee = User.objects.get(profile__company=self.a, email=email)
                self.assertTrue(employee.has_usable_password())
                feedback = [str(m) for m in get_messages(response.wsgi_request)]
                self.assertTrue(any('pozvánku se nepodařilo odeslat' in m for m in feedback), feedback)
                self.assertFalse(any('pozvánka odeslána' in m for m in feedback))

    def test_no_demo_logins_without_demo_accounts(self):
        with self.settings(DEBUG=True):
            self.assertNotContains(self.client.get('/login/'), 'data-demo-login=')

    def test_invitation_only_targets_new_account_with_shared_email(self):
        email = 'shared@example.com'
        self.outside.email = email
        self.outside.set_password('existing-account')
        self.outside.save()
        self.client.force_login(self.manager)
        self.client.post('/employee/create/', {'username': 'invitee', 'email': email})
        new_user = User.objects.get(profile__company=self.a, email=email)
        self.assertEqual(len(mail.outbox), 1)
        uid = urlsafe_base64_encode(str(new_user.pk).encode())
        self.assertIn(f'/password-reset-confirm/{uid}/', mail.outbox[0].body)

    def test_admin_login_requires_operator_even_for_staff(self):
        self.manager.is_staff = True
        self.manager.set_password('staff-test')
        self.manager.save()
        login_url = reverse('admin:login')
        response = self.client.post(login_url, {
            'username': self.manager.username, 'password': 'staff-test',
        })
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('_auth_user_id', self.client.session)
        operator = User.objects.create_superuser('platform', password='operator-test')
        response = self.client.post(login_url, {
            'username': operator.username, 'password': 'operator-test', 'next': '/admin/',
        })
        self.assertRedirects(response, reverse('operator_verify'), fetch_redirect_response=False)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_manager_can_save_template_only_for_own_company(self):
        self.client.force_login(self.manager)
        data = {
            'name': 'Ranní', 'weekdays': ['0', '2'],
            'start_time': '08:00', 'end_time': '14:00',
        }
        url = reverse('create_shift_template')
        self.client.post(url, {**data, 'employee_id': self.outside.pk})
        self.client.post(url, {**data, 'employee_id': self.employee.pk, 'position': self.position.pk})
        self.assertFalse(ShiftTemplate.objects.filter(company=self.a).exists())
        self.client.post(url, {**data, 'employee_id': self.employee.pk})
        template = ShiftTemplate.objects.get(company=self.a)
        self.assertEqual(template.employee, self.employee)
        self.assertEqual(template.weekdays, [0, 2])

    def test_deleted_shift_history_preserved_for_participants(self):
        swap = ShiftRequest.objects.create(
            shift=self.own, offered_by=self.employee, accepted_by=self.colleague,
        )
        self.own.delete()
        self.client.force_login(self.colleague)
        self.assertIn(swap, self.client.get('/').context['my_sent_requests'])
        self.client.force_login(self.outside)
        self.assertNotIn(swap, self.client.get('/').context['my_sent_requests'])

    def test_deactivation_cancels_only_local_requests(self):
        swap = ShiftRequest.objects.create(
            shift=self.own, offered_by=self.employee, accepted_by=self.colleague, direct_offer=True,
        )
        foreign_swap = ShiftRequest.objects.create(
            shift=self.foreign, offered_by=self.outside, accepted_by=self.other_manager,
        )
        self.client.force_login(self.manager)
        self.client.post(reverse('manage_employee', args=[self.employee.pk]))
        swap.refresh_from_db()
        foreign_swap.refresh_from_db()
        self.employee.refresh_from_db()
        self.assertFalse(self.employee.is_active)
        self.assertEqual(swap.status, 'cancelled')
        self.assertEqual(foreign_swap.status, 'pending')
