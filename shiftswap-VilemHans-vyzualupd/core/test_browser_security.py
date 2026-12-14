from datetime import timedelta
from html.parser import HTMLParser
from unittest.mock import patch

from django.contrib.auth.models import User
from django.contrib.auth.tokens import default_token_generator
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from django.utils.http import urlsafe_base64_encode

from .headers import CALENDAR_SCRIPTS
from .models import Company, Position, Profile, Shift
from .views import activation_tokens


class ScriptCheck(HTMLParser):
    def __init__(self):
        super().__init__()
        self.handlers = []
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        self.handlers.extend(k for k, _ in attrs if k.startswith('on'))
        if tag == 'script':
            self.scripts.append(dict(attrs))


class BrowserSecurityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.company = Company.objects.create(name='Firma A')
        cls.manager = User.objects.create_user(username='manager')
        Profile.objects.create(user=cls.manager, role='manager', company=cls.company)
        cls.owner = User.objects.create_user(username='owner')
        Profile.objects.create(user=cls.owner, company=cls.company)

    def test_headers_and_script_sources(self):
        for url in ('/login/', '/admin/login/', '/'):
            if url == '/':
                self.client.force_login(self.manager)
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response['X-Content-Type-Options'], 'nosniff')
            self.assertEqual(response['X-Frame-Options'], 'DENY')
            self.assertEqual(response['Referrer-Policy'], 'same-origin')
            self.assertIn('no-store', response['Cache-Control'])
            self.assertIn('camera=()', response['Permissions-Policy'])
            policy = response['Content-Security-Policy']
            self.assertIn("frame-ancestors 'none'", policy)
            self.assertIn("form-action 'self'", policy)
            scripts = policy.split('script-src ')[1].split(';')[0]
            self.assertNotIn('unsafe-inline', scripts)
            self.assertNotIn('unsafe-eval', scripts)
            markup = ScriptCheck()
            markup.feed(response.content.decode())
            self.assertFalse(markup.handlers)
            self.assertTrue(all('src' in tag for tag in markup.scripts))
            if url == '/':
                for src, checksum in CALENDAR_SCRIPTS:
                    self.assertIn(checksum, scripts)
                    self.assertIn({'src': src, 'integrity': checksum, 'crossorigin': 'anonymous'}, markup.scripts)

    def test_csrf_required_for_calendar_and_profile(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.manager)
        page = client.get('/')
        for path in ('/profile/update/', '/api/calendar-events/1/move/', '/logout/all/', '/session/status/'):
            self.assertEqual(client.post(path).status_code, 403)
        header = {'HTTP_X_CSRFTOKEN': str(page.context['csrf_token'])}
        self.assertEqual(client.post('/session/status/', **header).status_code, 200)
        self.assertEqual(client.post('/session/status/', HTTP_ORIGIN='https://outside.invalid', **header).status_code, 403)
        self.assertEqual(client.post('/profile/update/', {'first_name': 'Petr'}, **header).status_code, 302)
        self.manager.refresh_from_db()
        self.assertEqual(self.manager.first_name, 'Petr')

    @override_settings(SESSION_COOKIE_SECURE=True, CSRF_COOKIE_SECURE=True, SECURE_SSL_REDIRECT=True)
    def test_https_cookie_policy(self):
        client = Client()
        self.assertRedirects(client.get('/login/'), 'https://testserver/login/', status_code=301,
                             fetch_redirect_response=False)
        client.force_login(self.manager)
        page = client.get('/', secure=True)
        for key in ('sessionid', 'csrftoken'):
            cookie = page.cookies[key]
            self.assertTrue(cookie['secure'])
            self.assertTrue(cookie['httponly'])
            self.assertEqual(cookie['samesite'], 'Lax')

    def test_idle_deadline_checked_before_profile_write(self):
        self.client.force_login(self.manager)
        now = timezone.now()
        with patch('core.security.timezone.now', return_value=now + timedelta(minutes=29)):
            status = self.client.get('/session/status/')
            self.assertGreater(status.json()['remaining'], 0)
        with patch('core.security.timezone.now', return_value=now + timedelta(minutes=30)):
            self.client.post('/profile/update/', {'first_name': 'Too late'})
            self.assertNotIn('_auth_user_id', self.client.session)
            self.manager.refresh_from_db()
            self.assertEqual(self.manager.first_name, '')

    def test_real_activity_extends_session_but_rejected_csrf_does_not(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        now = timezone.now()
        token = str(client.get('/').context['csrf_token'])
        with patch('core.security.timezone.now', return_value=now + timedelta(minutes=28)):
            self.assertEqual(client.post('/session/status/', HTTP_X_CSRFTOKEN=token).status_code, 200)
        with patch('core.security.timezone.now', return_value=now + timedelta(minutes=40)):
            self.assertEqual(client.get('/session/status/').status_code, 200)
            self.assertEqual(client.post('/session/status/').status_code, 403)
        with patch('core.security.timezone.now', return_value=now + timedelta(minutes=59)):
            self.assertEqual(client.get('/session/status/').status_code, 401)

    def test_admin_session_has_shorter_deadline(self):
        op = User.objects.create_superuser('platform')
        self.client.force_login(op)
        session = self.client.session
        session['operator_verified'] = op.pk
        session.save()
        self.assertContains(self.client.get('/admin/'), 'core/js/session.js')
        with patch('core.security.timezone.now', return_value=timezone.now() + timedelta(minutes=16)):
            self.assertEqual(self.client.get('/admin/').status_code, 302)
            self.assertNotIn('_auth_user_id', self.client.session)

    def test_activation_requires_distinct_token_and_csrf(self):
        client = Client(enforce_csrf_checks=True)
        user = User.objects.create_user('invite', is_active=False)
        Profile.objects.create(user=user, company=self.company, role='manager', is_active=False)
        uid = urlsafe_base64_encode(str(user.pk).encode())
        token = activation_tokens.make_token(user)
        self.assertFalse(default_token_generator.check_token(user, token))
        path = f'/company/activate/{uid}/{token}/'
        page = client.get(path)
        self.assertEqual(client.post(path).status_code, 403)
        user.refresh_from_db()
        self.assertFalse(user.is_active)
        result = client.post(path, {'csrfmiddlewaretoken': str(page.context['csrf_token'])})
        self.assertEqual(result.status_code, 302)
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertEqual(client.get(path).status_code, 400)

    def test_invalid_calendar_dates_are_handled(self):
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get('/', {'date_from': '2026-02-31'}).status_code, 200)
        self.assertEqual(self.client.get('/api/calendar-events/', {'start': '2026-19-01'}).status_code, 200)
        result = self.client.post('/api/calendar-events/1/move/', {
            'start': '2026-02-31T12:00', 'end': '2026-03-01T14:00',
        })
        self.assertEqual(result.status_code, 400)

    def test_overlong_inputs_are_rejected_before_save(self):
        self.client.force_login(self.manager)
        self.client.post('/position/create/', {'name': 'A' * 101})
        self.client.post('/employee/create/', {'username': 'B' * 151, 'email': 'new@example.com'})
        self.assertFalse(Position.objects.exists())
        self.assertEqual(User.objects.count(), 2)

    def test_invalid_text_does_not_modify_records(self):
        self.client.force_login(self.manager)
        response = self.client.post('/position/create/', {'name': 'Jedna\x00Dvě'})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Position.objects.exists())

    def test_export_escapes_all_line_endings(self):
        self.client.force_login(self.owner)
        now = timezone.now()
        Shift.objects.create(user=self.owner, company=self.company, start_time=now,
                             end_time=now + timedelta(hours=4), note='Ráno\rOdpoledne\r\nVečer')
        result = self.client.get('/calendar/export.ics')
        self.assertContains(result, r'Ráno\nOdpoledne\nVečer')
        self.assertIn('no-store', result['Cache-Control'])
