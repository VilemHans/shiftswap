import json
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.contrib.staticfiles import finders
from django.test import TestCase
from django.utils import timezone

from .exchange import close_expired_offers, offer_revision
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

    def test_market_actions_keep_only_market_filters_and_page(self):
        shift = self.shift(240)
        for day in range(10):
            self.shift(1 + day * 24)
        query = f'?date_from={timezone.localdate().isoformat()}&hide_conflicts=1&market_page=2'
        page = self.client.get('/' + query)
        self.assertEqual(page.context['market_shifts'].number, 2)
        for action in ('request', 'cancel-request'):
            path = f'/{action}/{shift.pk}/'
            self.assertContains(page, f'action="{path}{query.replace("&", "&amp;")}"')
            response = self.client.post(path + query + '&manager_employee=5&notice=7')
            self.assertEqual(response.url, '/' + query)
            page = self.client.get(response.url)
            self.assertEqual(page.context['market_shifts'].number, 2)
            self.assertEqual(page.context['market_shifts'][0], shift)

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

    def test_market_allows_only_the_counter_that_resolves_an_overlap(self):
        shift = self.shift(48)
        counter = self.shift(49, user=self.employee, status='assigned')
        self.shift(96, user=self.employee, status='assigned')
        page = self.client.get('/')
        self.assertContains(page, f'action="/request/{shift.pk}/"')
        self.assertNotContains(page, 'Bez protisměny')
        self.assertEqual(page.context['market_shifts'][0].counter_choices, [counter])
        self.client.post(f'/request/{shift.pk}/')
        self.assertFalse(ShiftRequest.objects.exists())
        self.client.post(f'/request/{shift.pk}/', {'offered_shift': counter.pk})
        req = ShiftRequest.objects.get()
        self.client.force_login(self.owner)
        self.client.post(f'/approve/{req.pk}/')
        req.refresh_from_db()
        self.assertEqual(req.status, 'approved')

    def test_invalid_counter_for_owner_is_not_sent(self):
        shift = self.shift(24)
        self.shift(72, status='assigned')
        counter = self.shift(73, user=self.employee, status='assigned')
        self.client.post(f'/request/{shift.pk}/', {'offered_shift': counter.pk})
        self.assertFalse(ShiftRequest.objects.exists())
        self.assertFalse(Notification.objects.exists())

    def test_used_counter_closes_competing_requests_but_not_other_offers(self):
        counter = self.shift(24, user=self.employee, status='assigned')
        first, second, unrelated = self.shift(48), self.shift(72), self.shift(96)
        for shift in (first, second):
            self.client.post(f'/request/{shift.pk}/', {'offered_shift': counter.pk})
        self.client.post(f'/request/{unrelated.pk}/')
        self.client.force_login(self.owner)
        winner = ShiftRequest.objects.get(shift=first)
        self.client.post(f'/approve/{winner.pk}/')
        self.assertEqual(ShiftRequest.objects.get(shift=first).status, 'approved')
        other = ShiftRequest.objects.get(shift=second)
        self.assertEqual(other.status, 'cancelled')
        self.assertTrue(Notification.objects.filter(user=self.employee, shift_request=other).exists())
        self.assertEqual(ShiftRequest.objects.get(shift=unrelated).status, 'pending')
        self.client.force_login(self.employee)
        self.client.post(f'/request/{second.pk}/')
        self.assertTrue(ShiftRequest.objects.filter(shift=second, status='pending', offered_shift=None).exists())

    def test_calendar_request_expires_at_earlier_counter_shift(self):
        shift = self.shift(48)
        counter = self.shift(24, user=self.employee, status='assigned')
        self.client.post(f'/request/{shift.pk}/', {'offered_shift': counter.pk})
        events = self.client.get('/api/calendar-events/').json()
        props = next(e['extendedProps'] for e in events if e['id'] == shift.pk)
        self.assertTrue(props['isRequested'])
        self.assertEqual(datetime.fromisoformat(props['exchangeDeadline']), counter.start_time)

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

    def test_live_market_detects_replacement_even_when_total_does_not_change(self):
        shift = self.shift(48)
        page = self.client.get('/?urgent=1')
        before = self.client.get('/api/exchange-updates/').json()
        self.assertEqual(before['marketVersion'], page.context['market_version'])
        shift.status = 'assigned'
        shift.save()
        self.shift(72)
        after = self.client.get('/api/exchange-updates/').json()
        self.assertEqual(after['offers'], before['offers'])
        self.assertNotEqual(after['marketVersion'], before['marketVersion'])

    def test_cannot_publish_or_send_a_rescheduled_shift_from_old_tab(self):
        shift = self.shift(48, user=self.employee, status='assigned')
        old = offer_revision(shift)
        shift.start_time += timedelta(hours=1)
        shift.save()
        url = f'/offer/{shift.pk}/'
        self.client.post(url, {'shift_revision': old, 'target_user': self.owner.pk})
        self.assertFalse(ShiftRequest.objects.exists())
        self.client.post(url, {'shift_revision': old})
        shift.refresh_from_db()
        self.assertEqual(shift.status, 'assigned')
        self.assertFalse(Notification.objects.exists())
        current = offer_revision(shift)
        self.assertContains(self.client.get('/'), f'name="shift_revision" value="{current}"', count=2)
        event = self.client.get('/api/calendar-events/').json()[0]
        self.assertEqual(event['extendedProps']['shiftRevision'], current)
        self.client.post(url, {'shift_revision': current})
        shift.refresh_from_db()
        self.assertEqual(shift.status, 'offered')
        self.client.post(f'/cancel-offer/{shift.pk}/', {'shift_revision': old})
        shift.refresh_from_db()
        self.assertEqual(shift.status, 'offered')

    def test_counter_already_sent_directly_is_unavailable_in_old_tab(self):
        shift = self.shift(48)
        counter = self.shift(96, user=self.employee, status='assigned')
        self.client.post(f'/offer/{counter.pk}/', {'target_user': self.owner.pk})
        self.assertNotIn(counter, self.client.get('/').context['exchange_shifts'])
        self.client.post(f'/request/{shift.pk}/', {'offered_shift': counter.pk})
        self.assertFalse(ShiftRequest.objects.filter(shift=shift).exists())
        self.assertEqual(ShiftRequest.objects.get(shift=counter).status, 'pending')

    def test_pending_counter_cannot_be_published_until_request_ends(self):
        shift = self.shift(48)
        counter = self.shift(96, user=self.employee, status='assigned')
        self.client.post(f'/request/{shift.pk}/', {'offered_shift': counter.pk})
        url = f'/offer/{counter.pk}/'
        self.client.post(url)
        counter.refresh_from_db()
        self.assertEqual(counter.status, 'assigned')
        self.client.post(url, {'target_user': self.owner.pk})
        self.assertFalse(ShiftRequest.objects.filter(shift=counter).exists())
        self.assertNotContains(self.client.get('/'), f'action="{url}"')
        events = self.client.get('/api/calendar-events/').json()
        props = next(e['extendedProps'] for e in events if e['id'] == counter.pk)
        self.assertFalse(props['canOffer'])
        self.assertTrue(props['counterPending'])
        self.client.post(f'/cancel-request/{shift.pk}/')
        self.assertContains(self.client.get('/'), f'action="{url}"')
        self.client.post(url)
        counter.refresh_from_db()
        self.assertEqual(counter.status, 'offered')

    def test_request_after_withdrawal_returns_to_market(self):
        shift = self.shift(48)
        self.client.force_login(self.owner)
        self.client.post(f'/cancel-offer/{shift.pk}/')
        self.client.force_login(self.employee)
        response = self.client.post(f'/request/{shift.pk}/?market_page=2')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/?market_page=2')
        self.assertFalse(ShiftRequest.objects.exists())

    def test_request_for_a_rescheduled_offer_requires_a_new_confirmation(self):
        shift = self.shift(48)
        page = self.client.get('/')
        revision = page.context['market_shifts'][0].offer_revision
        self.assertContains(page, f'name="offer_revision" value="{revision}"')
        event = self.client.get('/api/calendar-events/').json()[0]
        self.assertEqual(event['extendedProps']['offerRevision'], revision)
        shift.start_time += timedelta(hours=1)
        shift.save()
        self.client.post(f'/request/{shift.pk}/', {'offer_revision': revision})
        self.assertFalse(ShiftRequest.objects.exists())
        updated = self.client.get('/').context['market_shifts'][0]
        self.client.post(f'/request/{shift.pk}/', {'offer_revision': updated.offer_revision})
        self.assertTrue(ShiftRequest.objects.filter(shift=shift).exists())

    def test_cancel_from_old_tab_does_not_cancel_new_bid(self):
        shift = self.shift(48)
        url = f'/cancel-request/{shift.pk}/'
        self.client.post(f'/request/{shift.pk}/')
        old = ShiftRequest.objects.get()
        self.client.post(url, {'request_id': old.pk})
        self.client.post(f'/request/{shift.pk}/')
        new = ShiftRequest.objects.get(status='pending')
        self.client.post(url, {'request_id': old.pk})
        new.refresh_from_db()
        self.assertEqual(new.status, 'pending')
        page = self.client.get('/')
        self.assertContains(page, f'name="request_id" value="{new.pk}"', count=2)
        event = self.client.get('/api/calendar-events/').json()[0]
        self.assertEqual(event['extendedProps']['requestId'], new.pk)

    def test_changed_counter_requires_a_new_confirmation(self):
        shift = self.shift(48)
        counter = self.shift(96, user=self.employee, status='assigned')
        page = self.client.get('/')
        revision = page.context['exchange_shifts'][0].offer_revision
        self.assertContains(page, f'data-revision="{revision}"')
        counter.start_time += timedelta(hours=1)
        counter.save()
        self.client.post(f'/request/{shift.pk}/', {'offered_shift': counter.pk, 'counter_revision': revision})
        self.assertFalse(ShiftRequest.objects.exists())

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
