import pyotp
from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase
from django.urls import reverse

from .audit import Kind, record
from .models import AccountSecurity, Company, Notification, Position, Profile, SecurityEvent
from .security import enroll


class SecurityHistoryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.a = Company.objects.create(name='Firma A')
        cls.b = Company.objects.create(name='Firma B')
        cls.password = 'unique-test-passphrase'
        cls.manager = cls.member('manager_a', cls.a, role='manager')
        cls.other_manager = cls.member('manager_b', cls.b, role='manager')
        cls.employee = cls.member('account_a', cls.a, name='jan')
        cls.outside = cls.member('account_b', cls.b, name='jan')
        cls.operator = User.objects.create_superuser('platform', password=cls.password)

    @classmethod
    def member(cls, username, company, *, name=None, role='employee'):
        user = User.objects.create_user(username=username, password=cls.password)
        Profile.objects.create(user=user, login_name=name or username, company=company, role=role)
        return user

    def sign_in(self, password, code=None):
        return self.client.post('/login/', {
            'company_code': self.a.code if code is None else code,
            'username': 'jan', 'password': password,
        })

    def operator_login(self):
        self.client.force_login(self.operator)
        session = self.client.session
        session['operator_verified'] = self.operator.pk
        session.save()

    def test_company_scoped_login_and_logout_all(self):
        self.sign_in(self.password)
        self.client.post('/logout/all/')
        events = SecurityEvent.objects.filter(company=self.a)
        self.assertEqual(list(events.values_list('kind', flat=True)), [Kind.LOGOUT_ALL, Kind.LOGIN])
        self.assertEqual(events.first().account_id, self.employee.pk)
        self.assertEqual(events.first().account_label, 'jan')
        self.assertFalse(SecurityEvent.objects.filter(company=self.b).exists())

    def test_lockout_alert_once_to_correct_people(self):
        for _ in range(5):
            self.sign_in('private-invalid-value')
        for _ in range(3):
            self.assertEqual(self.sign_in(self.password).status_code, 429)
        self.assertEqual(SecurityEvent.objects.filter(kind=Kind.PASSWORD_FAILED).count(), 5)
        self.assertEqual(SecurityEvent.objects.filter(kind=Kind.PASSWORD_LIMIT).count(), 1)
        self.assertCountEqual(Notification.objects.values_list('user_id', flat=True),
                              [self.manager.pk, self.employee.pk])
        self.assertNotIn('private-invalid-value', str(list(SecurityEvent.objects.values())))
        self.assertNotIn(self.password, str(list(SecurityEvent.objects.values())))
        self.assertNotIn('127.0.0.1', str(list(SecurityEvent.objects.values())))
        self.assertEqual(len(mail.outbox), 0)

    def test_unknown_and_ambiguous_names_stay_platform_only(self):
        self.sign_in('wrong', code='')
        self.client.post('/login/', {'username': 'not-a-real-account', 'password': 'secret'})
        self.assertEqual(SecurityEvent.objects.count(), 2)
        for event in SecurityEvent.objects.all():
            self.assertIsNone(event.company_id)
            self.assertIsNone(event.account_id)
            self.assertEqual(event.account_label, '')

    def test_factor_required_before_success_and_codes_excluded(self):
        state = AccountSecurity.objects.create(user=self.operator)
        secret = pyotp.random_base32()
        codes = enroll(state, secret, -1)
        self.client.post('/admin/login/', {'username': 'platform', 'password': self.password})
        self.client.post('/login/verify/', {'code': 'wrong-code'})
        self.assertFalse(SecurityEvent.objects.filter(kind=Kind.LOGIN).exists())
        self.client.post('/login/verify/', {'code': codes[0]})
        self.assertCountEqual(SecurityEvent.objects.values_list('kind', flat=True), [
            Kind.FACTOR_SETUP, Kind.FACTOR_FAILED, Kind.RECOVERY, Kind.LOGIN,
        ])
        self.assertEqual(Notification.objects.get().user_id, self.operator.pk)
        serialized = str(list(SecurityEvent.objects.values()))
        for value in (codes[0], secret, 'wrong-code', self.password):
            self.assertNotIn(value, serialized)

    def test_factor_limit_only_alerts_operator(self):
        enroll(AccountSecurity.objects.create(user=self.operator), pyotp.random_base32(), -1)
        self.client.post('/admin/login/', {'username': 'platform', 'password': self.password})
        for _ in range(6):
            self.client.post('/login/verify/', {'code': 'wrong-code'})
        self.assertEqual(SecurityEvent.objects.filter(kind=Kind.FACTOR_FAILED).count(), 5)
        self.assertIsNone(SecurityEvent.objects.get(kind=Kind.FACTOR_LIMIT).company_id)
        self.assertEqual(Notification.objects.get().user_id, self.operator.pk)

    def test_membership_and_personal_scope(self):
        mine = record(Kind.LOGIN, self.employee)
        manager = record(Kind.LOGIN, self.manager)
        record(Kind.LOGIN, self.outside)
        record(Kind.LOGIN, self.operator)
        self.client.force_login(self.employee)
        self.assertEqual(self.client.get('/security/company/').status_code, 403)
        page = self.client.get('/security/history/', {'team': 1, 'account_id': self.manager.pk})
        self.assertEqual(list(page.context['events']), [mine])
        self.client.force_login(self.manager)
        page = self.client.get('/security/company/', {'company': self.b.pk})
        self.assertEqual(list(page.context['events']), [manager, mine])
        self.assertNotContains(page, 'platform')
        self.assertEqual(self.client.post('/security/company/').status_code, 405)

    def test_alert_filter_and_pagination_preserve_scope(self):
        for _ in range(21):
            record(Kind.LOGIN, self.employee)
        record(Kind.PASSWORD_LIMIT, self.employee)
        self.client.force_login(self.manager)
        alerts = self.client.get('/security/company/?category=alerts')
        self.assertEqual(alerts.context['events'].paginator.count, 1)
        self.assertContains(alerts, 'Přihlášení dočasně zablokováno')
        logins = self.client.get('/security/company/?category=login')
        self.assertContains(logins, 'category=login&amp;page=2')
        self.assertEqual(len(self.client.get('/security/company/?category=login&page=2').context['events']), 1)

    def test_access_changes_only_when_committed(self):
        self.client.force_login(self.manager)
        url = reverse('manage_employee', args=[self.employee.pk])
        position = Position.objects.create(company=self.a, name='Tým')
        self.client.post(url, {'is_active': '1'})
        self.assertFalse(SecurityEvent.objects.exists())
        self.client.post(url, {'positions': [position.pk]})
        self.client.post(url, {'positions': [position.pk], 'is_active': '1'})
        self.assertCountEqual(SecurityEvent.objects.values_list('kind', flat=True),
                              [Kind.DISABLED, Kind.POSITIONS, Kind.ENABLED])
        for event in SecurityEvent.objects.all():
            self.assertEqual(event.actor_id, self.manager.pk)
            self.assertEqual(event.account_id, self.employee.pk)
        self.assertEqual(self.client.post(reverse('manage_employee', args=[self.outside.pk])).status_code, 404)
        self.assertEqual(SecurityEvent.objects.count(), 3)

    def test_admin_role_change_and_read_only_log(self):
        self.operator_login()
        result = self.client.post(reverse('admin:core_profile_change', args=[self.employee.profile.pk]), {
            'user': self.employee.pk, 'login_name': 'jan', 'company': self.a.pk,
            'role': 'manager', 'is_active': 'on', '_save': 'Save',
        })
        self.assertEqual(result.status_code, 302)
        event = SecurityEvent.objects.get(kind=Kind.MANAGER)
        self.assertEqual(event.actor_id, self.operator.pk)
        self.assertEqual(event.actor_label, 'Správce platformy')
        url = reverse('admin:core_securityevent_changelist')
        self.assertContains(self.client.get(url), 'Přidělena role manažera')
        for action in ('change', 'delete'):
            target = reverse(f'admin:core_securityevent_{action}', args=[event.pk])
            self.assertEqual(self.client.post(target).status_code, 403)
        self.assertEqual(self.client.post(reverse('admin:core_securityevent_add')).status_code, 403)
        self.assertTrue(SecurityEvent.objects.filter(pk=event.pk).exists())

    def test_operator_alert_summary_and_filter(self):
        record(Kind.PASSWORD_LIMIT, self.employee)
        record(Kind.LOGIN, self.outside)
        self.operator_login()
        page = self.client.get('/admin/')
        self.assertEqual(page.context['security_alert_count'], 1)
        self.assertContains(page, 'recent_alerts=yes')
        listing = self.client.get(reverse('admin:core_securityevent_changelist'), {'recent_alerts': 'yes'})
        self.assertEqual(listing.context['cl'].result_count, 1)
        self.assertEqual(listing.context['cl'].result_list[0].kind, Kind.PASSWORD_LIMIT)

    def test_password_reset_recorded_only_after_confirmation(self):
        self.employee.email = 'reset@example.com'
        self.employee.save()
        self.client.post('/password/reset/', {'email': self.employee.email})
        self.assertFalse(SecurityEvent.objects.exists())
        path = next(line for line in mail.outbox[0].body.splitlines() if line.startswith('http'))
        reset = self.client.get(path)
        phrase = 'fresh secret! 2847298'
        self.client.post(reset.url, {'new_password1': phrase, 'new_password2': phrase})
        event = SecurityEvent.objects.get()
        self.assertEqual(event.kind, Kind.PASSWORD_RESET)
        self.assertEqual(event.account_id, self.employee.pk)
        self.assertNotIn(phrase, str(event.__dict__))
