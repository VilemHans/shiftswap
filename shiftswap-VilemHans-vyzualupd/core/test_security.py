from datetime import timedelta
from io import StringIO
from unittest.mock import patch
from urllib.parse import urlparse

import pyotp
import segno
from django.contrib.auth.models import User
from django.core import mail
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from .models import AccountSecurity, AuthLimit, Company, Profile
from .security import enroll, revoke_all


class LoginProtectionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.password = 'Test-only working phrase 8482'
        cls.user = User.objects.create_user('internal_a', email='a@example.com', password=cls.password)
        cls.company = Company.objects.create(name='Firma A')
        Profile.objects.create(user=cls.user, company=cls.company, login_name='jan')
        cls.data = {'username': 'jan', 'password': cls.password, 'company_code': cls.company.code}

    def test_progressive_wait_and_aliases(self):
        start = timezone.now()
        with patch('core.security.timezone.now', return_value=start):
            for _ in range(5):
                self.client.post('/login/', {**self.data, 'password': 'bad'})
            response = self.client.post('/login/', {'username': 'jan', 'password': self.password})
            self.assertEqual(response.status_code, 429)
            self.assertEqual(response['Retry-After'], '30')
            self.assertNotIn('_auth_user_id', self.client.session)
        with patch('core.security.timezone.now', return_value=start + timedelta(seconds=31)):
            self.client.post('/login/', {**self.data, 'password': 'bad'})
            self.assertEqual(self.client.post('/login/', self.data)['Retry-After'], '60')
        with patch('core.security.timezone.now', return_value=start + timedelta(seconds=92)):
            self.assertEqual(self.client.post('/login/', self.data).status_code, 302)
        self.assertNotIn('jan', ''.join(AuthLimit.objects.values_list('key', flat=True)))

    def test_same_name_in_another_company_has_own_limit(self):
        company = Company.objects.create(name='Firma B')
        other = User.objects.create_user('internal_b', password=self.password)
        Profile.objects.create(user=other, company=company, login_name='jan')
        for _ in range(5):
            self.client.post('/login/', {**self.data, 'password': 'bad'})
        self.client.post('/login/', {**self.data, 'company_code': company.code})
        self.assertEqual(int(self.client.session['_auth_user_id']), other.pk)

    def test_logout_all_invalidates_two_sessions_and_allows_login_again(self):
        other = Client()
        for client in (self.client, other):
            client.post('/login/', self.data)
            self.assertEqual(client.get('/').status_code, 200)
        self.assertEqual(self.client.get('/logout/all/').status_code, 405)
        self.client.post('/logout/all/')
        for client in (self.client, other):
            self.assertRedirects(client.get('/'), '/login/?next=/', fetch_redirect_response=False)
        self.assertRedirects(other.post('/login/', self.data), '/')

    def test_change_recovery_address_requires_current_password(self):
        self.client.force_login(self.user)
        self.client.post('/profile/update/', {'email': 'new@example.com'})
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, 'a@example.com')
        self.client.post('/profile/update/', {'email': 'new@example.com', 'current_password': self.password})
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, 'new@example.com')

    def test_short_password_rejected(self):
        self.client.force_login(self.user)
        result = self.client.post('/password/change/', {
            'old_password': self.password, 'new_password1': 'Short!Pwd84', 'new_password2': 'Short!Pwd84',
        })
        self.assertEqual(result.status_code, 200)
        self.assertIn('new_password2', result.context['form'].errors)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.password))

    def test_reset_is_generic_limited_and_single_use(self):
        for email in ('unknown@example.com', self.user.email):
            for _ in range(4):
                result = self.client.post('/password/reset/', {'email': email}, follow=True)
                self.assertContains(result, 'Pokud je e-mail přiřazen')
        self.assertEqual(len(mail.outbox), 3)
        link = urlparse(next(line for line in mail.outbox[0].body.splitlines() if line.startswith('http'))).path
        form_url = self.client.get(link).url
        phrase = 'A different test phrase 2026!'
        self.assertEqual(self.client.post(form_url, {
            'new_password1': phrase, 'new_password2': phrase,
        }).status_code, 302)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(phrase))
        self.assertFalse(self.client.get(link).context['validlink'])

    def test_expired_password_link(self):
        self.client.post('/password/reset/', {'email': self.user.email})
        link = urlparse(next(line for line in mail.outbox[0].body.splitlines() if line.startswith('http'))).path
        with override_settings(PASSWORD_RESET_TIMEOUT=-1):
            self.assertFalse(self.client.get(link).context['validlink'])

    def test_source_limit_is_shared_across_forms_and_usernames(self):
        from .security import digest
        AuthLimit.objects.create(
            key=digest('password.ip', '127.0.0.1'), attempts=49,
            expires_at=timezone.now() + timedelta(minutes=5),
        )
        self.client.post('/admin/login/', {'username': 'missing', 'password': 'wrong'})
        result = self.client.post('/login/', self.data, HTTP_X_FORWARDED_FOR='192.0.2.1')
        self.assertEqual(result.status_code, 429)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_successful_password_change_ends_other_sessions(self):
        other = Client()
        for client in (self.client, other):
            client.post('/login/', self.data)
        new = 'Very long new phrase #586'
        response = self.client.post('/password/change/', {
            'old_password': self.password, 'new_password1': new, 'new_password2': new,
        })
        self.assertRedirects(response, '/')
        self.assertEqual(other.get('/').status_code, 302)

    def test_external_redirect_not_followed(self):
        response = self.client.post('/login/', {**self.data, 'next': 'https://other.invalid/'})
        self.assertEqual(response.url, '/')


class OperatorFactorTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.data = {'username': 'platform', 'password': 'operator test password'}
        cls.operator = User.objects.create_superuser(**cls.data)
        cls.state = AccountSecurity.objects.create(user=cls.operator)
        cls.secret = pyotp.random_base32()
        cls.codes = enroll(cls.state, cls.secret, -1)

    def begin(self, admin=True):
        response = self.client.post('/admin/login/' if admin else '/login/', self.data)
        self.assertRedirects(response, '/login/verify/', fetch_redirect_response=False)
        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertEqual(self.client.get('/admin/').status_code, 302)

    def verify(self, code):
        return self.client.post('/login/verify/', {'code': code})

    def test_both_login_paths_require_mfa_and_disallow_replay(self):
        self.begin()
        code = pyotp.TOTP(self.secret).now()
        self.assertRedirects(self.verify(code), '/admin/')
        self.client.post('/logout/')
        self.begin(admin=False)
        self.assertContains(self.verify(code), 'neplatný')
        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertEqual(self.verify(self.codes[0]).url, '/')
        self.assertEqual(self.client.get('/admin/').status_code, 200)

    def test_paired_operator_never_receives_setup_qr(self):
        self.begin()
        response = self.client.get('/login/verify/')
        self.assertNotContains(response, 'data:image/png;base64,')
        self.assertNotContains(response, self.secret)

    def test_old_password_only_session_denied(self):
        self.client.force_login(self.operator)
        self.assertEqual(self.client.get('/admin/').status_code, 302)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_recovery_code_spent_once_and_secret_encrypted(self):
        self.state.refresh_from_db()
        self.assertNotIn(self.secret, self.state.encrypted_totp)
        self.assertNotIn(self.codes[0], self.state.recovery_hashes)
        self.begin()
        self.assertRedirects(self.verify(self.codes[0]), '/admin/')
        self.client.post('/logout/')
        self.begin()
        self.assertContains(self.verify(self.codes[0]), 'neplatný')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_factor_limited_across_new_password_logins(self):
        self.begin()
        for _ in range(5):
            self.verify('wrong')
        self.begin()
        self.assertEqual(self.verify(self.codes[0]).status_code, 429)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_revocation_and_expiry_cancel_pending_login(self):
        self.begin()
        revoke_all(self.operator)
        self.assertEqual(self.verify(self.codes[0]).url, '/login/')
        self.begin()
        with patch('core.auth_views.timezone.now', return_value=timezone.now() + timedelta(minutes=6)):
            self.assertEqual(self.verify(self.codes[0]).url, '/login/')
        self.assertNotIn('_auth_user_id', self.client.session)

    @override_settings(DEBUG=False)
    def test_production_no_web_enrollment(self):
        self.state.delete()
        self.begin()
        self.assertEqual(self.client.get('/login/verify/').status_code, 403)
        self.assertNotIn('setup', self.client.session['pending_operator'])

    @override_settings(DEBUG=True, ALLOWED_HOSTS=['localhost', 'testserver'])
    def test_local_enrollment_requires_code(self):
        self.state.delete()
        self.begin()
        url = '/login/verify/'
        self.assertEqual(self.client.get(url, HTTP_HOST='localhost', REMOTE_ADDR='192.0.2.1').status_code, 403)
        result = self.client.get(url, HTTP_HOST='localhost')
        secret = result.context['setup']
        uri = pyotp.TOTP(secret).provisioning_uri(name=self.operator.username, issuer_name='ShiftSwap')
        qr = segno.make_qr(uri, error='m').png_data_uri(scale=5, border=4)
        self.assertContains(result, f'src="{qr}"')
        self.assertIn('no-store', result['Cache-Control'])
        retry = self.client.post(url, {'code': 'err'}, HTTP_HOST='localhost')
        self.assertContains(retry, qr)
        self.assertNotIn(secret, str(self.client.session['pending_operator']))
        result = self.client.post(url, {'code': pyotp.TOTP(secret).now()}, HTTP_HOST='localhost')
        self.assertNotContains(result, qr)
        self.assertNotContains(result, secret)
        self.assertEqual(len(result.context['codes']), 8)
        self.assertIn('no-store', result['Cache-Control'])
        self.assertEqual(self.client.get('/admin/').status_code, 200)

    def test_cli_replacement_revokes_sessions_and_codes(self):
        self.begin()
        self.verify(self.codes[0])
        key = pyotp.random_base32()
        with patch('pyotp.random_base32', return_value=key), patch(
            'core.management.commands.setup_operator_2fa.getpass', return_value=pyotp.TOTP(key).now(),
        ):
            call_command('setup_operator_2fa', 'platform', '--replace', stdout=StringIO())
        self.assertEqual(self.client.get('/admin/').status_code, 302)
        self.begin()
        self.assertContains(self.verify(self.codes[1]), 'neplatný')
