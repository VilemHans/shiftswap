import json
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.contrib.staticfiles import finders
from django.test import TestCase
from django.utils import timezone

from .exchange import close_expired_offers
from .models import Company, Notification, Position, Profile, Shift, ShiftRequest


class ExchangeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.company = Company.objects.create(name='Kavárna')
        cls.owner = User.objects.create_user(username='owner')
        cls.employee = User.objects.create_user(username='employee')
        for person in (cls.owner, cls.employee):
            Profile.objects.create(company=cls.company, user=person)

    def setUp(self):
        self.now = timezone.now().replace(microsecond=0)
        self.client.force_login(self.employee)

    def shift(self, hours, user=None, status='offered', **kwargs):
        start = self.now + timedelta(hours=hours)
        return Shift.objects.create(company=self.company, user=user or self.owner, status=status,
                                    start_time=start, end_time=start+timedelta(hours=3), **kwargs)

    def test_available_first_before_pagination(self):
        position = Position.objects.create(company=self.company, name='Barista')
        for i in range(12):
            self.shift(i+1, position=position)
        later = self.shift(48)
        page = self.client.get('/').context['market_shifts']
        self.assertEqual(page[0], later)
        self.assertIn('kvalifikaci', page[1].conflict_reason)
        self.assertEqual(self.client.get('/?hide_conflicts=1').context['market_total'], 1)

    def test_urgent_boundary_and_active_shift(self):
        started = self.shift(0)
        urgent = self.shift(24)
        self.shift(25)
        with patch('django.utils.timezone.now', return_value=self.now):
            result = self.client.get('/?urgent=1')
            self.assertEqual(list(result.context['market_shifts']), [urgent])
            self.assertTrue(result.context['market_shifts'][0].urgent)
            events = self.client.get('/api/calendar-events/').json()
            self.assertEqual([e['id'] for e in events if e['extendedProps']['urgent']], [urgent.id])
            self.client.post(f'/request/{started.id}/')
        self.assertFalse(ShiftRequest.objects.exists())

    def test_started_shift_stays_on_schedule_but_cannot_be_offered(self):
        shift = self.shift(-1, user=self.employee, status='assigned')
        self.client.post(f'/offer/{shift.id}/')
        self.client.post(f'/offer/{shift.id}/', {'target_user': self.owner.id})
        shift.refresh_from_db()
        self.assertEqual(shift.status, 'assigned')
        self.assertFalse(ShiftRequest.objects.exists())
        page = self.client.get('/')
        self.assertEqual(page.context['next_shift'], shift)
        self.assertNotIn(shift, page.context['exchange_shifts'])
        self.assertNotContains(page, f'action="/offer/{shift.id}/"')
        self.assertFalse(self.client.get('/api/calendar-events/').json()[0]['extendedProps']['canOffer'])

    def test_expired_counter_cannot_transfer_and_does_not_block_new_request(self):
        shift = self.shift(48)
        counter = self.shift(-1, user=self.employee, status='assigned')
        old = ShiftRequest.objects.create(shift=shift, offered_by=self.owner, accepted_by=self.employee,
                                          offered_shift=counter)
        self.assertContains(self.client.get('/'), 'Vypršelo')
        self.client.force_login(self.owner)
        self.assertFalse(self.client.get('/').context['pending_requests'])
        self.client.post(f'/approve/{old.pk}/')
        shift.refresh_from_db()
        self.assertEqual(shift.user, self.owner)
        self.client.force_login(self.employee)
        self.client.post(f'/request/{shift.id}/', {'offered_shift': counter.pk})
        self.assertEqual(ShiftRequest.objects.count(), 1)
        self.client.post(f'/request/{shift.id}/')
        old.refresh_from_db()
        self.assertEqual(old.status, 'cancelled')
        self.assertTrue(ShiftRequest.objects.filter(shift=shift, status='pending', offered_shift=None).exists())

    def test_direct_and_public_offers_expire_without_changing_owner(self):
        started = self.shift(-1, status='assigned')
        public = self.shift(-2)
        future = self.shift(48)
        direct = ShiftRequest.objects.create(shift=started, offered_by=self.owner,
                                             accepted_by=self.employee, direct_offer=True)
        self.assertFalse(self.client.get('/').context['incoming_direct_offers'])
        self.client.post(f'/approve/{direct.pk}/')
        started.refresh_from_db()
        self.assertEqual(started.user, self.owner)
        close_expired_offers(self.now)
        close_expired_offers(self.now)
        direct.refresh_from_db()
        public.refresh_from_db()
        future.refresh_from_db()
        self.assertEqual(direct.status, 'cancelled')
        self.assertEqual(public.status, 'assigned')
        self.assertEqual(future.status, 'offered')

    def test_updates_are_private_and_do_not_extend_session(self):
        shift = self.shift(4, status='assigned')
        self.client.force_login(self.owner)
        self.client.post(f'/offer/{shift.pk}/')
        self.client.post(f'/offer/{shift.pk}/')
        Notification.objects.create(user=self.owner, title='private', message='pouze pro vlastníka')
        self.client.force_login(self.employee)
        self.client.get('/')
        activity = self.client.session['last_activity']
        response = self.client.get('/api/exchange-updates/')
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(activity, self.client.session['last_activity'])
        payload = response.json()
        self.assertEqual(payload['offers'], 1)
        self.assertEqual(payload['unread'], 1)
        self.assertEqual(payload['items'][0]['title'], 'Urgentní záskok')
        self.assertIn(shift.time_range, payload['items'][0]['message'])
        self.assertNotContains(response, 'private')
        self.client.post('/notifications/read/')
        self.assertFalse(self.client.get('/api/exchange-updates/').json()['items'])
        self.client.logout()
        self.assertEqual(self.client.get('/api/exchange-updates/').status_code, 302)

    def test_app_manifest_and_worker(self):
        manifest = json.loads(Path(finders.find('core/app.webmanifest')).read_text(encoding='utf-8'))
        self.assertEqual(manifest['display'], 'standalone')
        for icon in manifest['icons']:
            data = Path(finders.find('core/' + icon['src'])).read_bytes()
            self.assertEqual(int.from_bytes(data[16:20], 'big'), int(icon['sizes'].split('x')[0]))
        worker = self.client.get('/sw.js')
        self.assertEqual(worker.status_code, 200)
        self.assertEqual(worker['Content-Type'], 'application/javascript')
        worker.close()

    def require_manager(self):
        self.company.manager_approval_required = True
        self.company.save(update_fields=['manager_approval_required'])
        manager = User.objects.create_user(username='manager')
        Profile.objects.create(company=self.company, user=manager, role='manager')
        return manager

    def test_direct_progress_is_visible_to_both_until_manager_decides(self):
        manager = self.require_manager()
        shift = self.shift(48, status='assigned')
        self.client.force_login(self.owner)
        self.client.post(f'/offer/{shift.pk}/', {'target_user': self.employee.pk})
        req = ShiftRequest.objects.get()
        before = self.client.get('/').context['exchange_version']
        self.assertEqual(self.client.get('/api/exchange-updates/').json()['exchanges'], before)
        self.client.force_login(manager)
        self.assertFalse(self.client.get('/').context['company_pending_requests'])
        self.assertEqual(self.client.get('/api/exchange-updates/').json()['exchanges'], '1:')
        self.client.force_login(self.employee)
        self.assertContains(self.client.get('/'), 'Na řadě jste vy')
        self.client.post(f'/approve/{req.pk}/')
        for person in (self.employee, self.owner):
            self.client.force_login(person)
            page = self.client.get('/')
            self.assertContains(page, 'Čeká na manažera')
            self.assertNotContains(page, f'action="/approve/{req.pk}/"')
            self.assertNotEqual(before, self.client.get('/api/exchange-updates/').json()['exchanges'])
        self.client.force_login(manager)
        self.assertEqual(self.client.get('/').context['team_ready'], 1)
        self.client.post(f'/approve/{req.pk}/')
        for person in (self.employee, self.owner):
            self.client.force_login(person)
            page = self.client.get('/')
            self.assertFalse(page.context['personal_exchanges'])
            self.assertContains(page, 'Schváleno')
            self.assertEqual(page.context['exchange_history'][0].offered_by, self.owner)

    def test_public_exchange_is_ready_only_after_owner_confirmation(self):
        manager = self.require_manager()
        shift = self.shift(48)
        counter = self.shift(24, user=self.employee, status='assigned')
        req = ShiftRequest.objects.create(shift=shift, offered_by=self.owner, accepted_by=self.employee,
                                          offered_shift=counter)
        self.client.force_login(manager)
        page = self.client.get('/')
        self.assertEqual(page.context['team_ready'], 0)
        self.assertNotContains(page, f'action="/approve/{req.pk}/"')
        self.assertContains(page, 'Čeká na potvrzení · owner')
        self.client.force_login(self.owner)
        self.assertContains(self.client.get('/'), 'Protisměna')
        self.client.post(f'/approve/{req.pk}/')
        self.client.force_login(self.employee)
        page = self.client.get('/')
        self.assertContains(page, 'Čeká na manažera')
        self.assertEqual(page.context['personal_exchanges'][0].exchange_deadline, counter.start_time)
        self.client.force_login(manager)
        page = self.client.get('/')
        self.assertEqual(page.context['team_ready'], 1)
        self.assertContains(page, f'action="/approve/{req.pk}/"')
        self.client.post(f'/approve/{req.pk}/')
        counter.refresh_from_db()
        shift.refresh_from_db()
        self.assertEqual(counter.user, self.owner)
        self.assertEqual(shift.user, self.employee)

    def test_open_requests_outlive_history_limit_and_prioritize_decisions(self):
        earlier = self.shift(30)
        sent = ShiftRequest.objects.create(shift=earlier, offered_by=self.owner, accepted_by=self.employee)
        direct = ShiftRequest.objects.create(shift=self.shift(48, status='assigned'), direct_offer=True,
                                             offered_by=self.owner, accepted_by=self.employee, owner_approved=True)
        for _ in range(12):
            ShiftRequest.objects.create(shift=earlier, offered_by=self.owner, accepted_by=self.employee,
                                        status='cancelled')
        page = self.client.get('/')
        self.assertEqual(page.context['personal_exchanges'], [direct, sent])
        self.assertEqual(len(page.context['exchange_history']), 10)
        self.assertFalse(page.context['personal_exchanges'][0].progress.approval_required)
        self.assertContains(page, 'Čeká na odpověď · owner')
        self.assertNotContains(page, 'Čeká na manažera')

    def test_manager_rejection_does_not_blame_the_recipient(self):
        manager = self.require_manager()
        shift = self.shift(48, status='assigned')
        req = ShiftRequest.objects.create(shift=shift, offered_by=self.owner, accepted_by=self.employee,
                                          direct_offer=True, owner_approved=True, recipient_approved=True)
        self.client.force_login(manager)
        self.client.post(f'/reject/{req.pk}/')
        for person in (self.owner, self.employee):
            notice = Notification.objects.get(user=person)
            self.assertIn('Manažer zamítl', notice.message)
            self.assertIn(shift.time_range, notice.message)
            self.client.force_login(person)
            self.assertContains(self.client.get('/'), 'Zamítnuto')
