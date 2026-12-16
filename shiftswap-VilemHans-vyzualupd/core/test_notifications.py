from datetime import timedelta

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.utils import timezone

from .models import Company, Notification, Profile, Shift, ShiftRequest


class NotificationTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(name='Kavárna')
        self.owner = User.objects.create_user(username='owner')
        self.person = User.objects.create_user(username='person')
        for user in (self.owner, self.person):
            Profile.objects.create(user=user, company=self.company)
        self.client.force_login(self.person)

    def shift(self, day=1, mine=False, offered=False):
        start = timezone.now() + timedelta(days=day)
        return Shift.objects.create(
            user=self.person if mine else self.owner, company=self.company,
            start_time=start, end_time=start+timedelta(hours=2),
            status='offered' if offered else 'assigned',
        )

    def test_history_contains_read_and_unread_and_paginates_without_duplicates(self):
        for i in range(14):
            Notification.objects.create(user=self.person, title=str(i), message='text', is_read=i < 10)
        Notification.objects.create(user=self.owner, title='private', message='other user')
        response = self.client.get('/api/notifications/')
        self.assertIn('no-store', response['Cache-Control'])
        page = response.json()
        self.assertEqual(page['unread'], 4)
        self.assertTrue(page['more'])
        self.assertEqual(len(page['items']), 12)
        self.assertEqual(page['items'][0]['title'], '13')
        self.assertIsNone(page['items'][0]['target'])
        cursor = page['items'][-1]['id']
        Notification.objects.create(user=self.person, title='new', message='new')
        rest = self.client.get('/api/notifications/', {'before': cursor}).json()
        self.assertFalse(rest['more'])
        self.assertEqual([x['title'] for x in rest['items']], ['1', '0'])
        self.assertEqual(len(self.client.get('/api/notifications/?unread=1').json()['items']), 5)

    def test_mark_single_and_through_only_affect_own_older_messages(self):
        foreign = Notification.objects.create(user=self.owner, title='owner', message='private')
        older, seen, later = [
            Notification.objects.create(user=self.person, title=name, message='text')
            for name in ('older', 'seen', 'later')
        ]
        url = '/notifications/read/'
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url, {'id': foreign.pk}).status_code, 404)
        self.assertEqual(self.client.get('/', {'notice': foreign.pk}).status_code, 404)
        self.assertEqual(self.client.post(url, {'id': 'bad'}).status_code, 404)
        self.assertEqual(self.client.post(url, {'id': older.pk}, HTTP_ACCEPT='application/json').json()['unread'], 2)
        self.client.post(url, {'through': seen.pk})
        self.assertCountEqual(Notification.objects.filter(is_read=False), [later, foreign])
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.person)
        self.assertEqual(browser.post(url, {'id': later.pk}).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get('/api/notifications/').status_code, 302)

    def test_direct_link_follows_current_state_and_older_history(self):
        shift = self.shift()
        self.client.force_login(self.owner)
        self.client.post(f'/offer/{shift.pk}/', {'target_user': self.person.pk})
        req = ShiftRequest.objects.get()
        notice = Notification.objects.get(user=self.person)
        self.assertEqual(notice.shift_request_id, req.pk)
        self.client.force_login(self.person)
        url = f'/?notice={notice.pk}'
        self.assertEqual(self.client.get(url).context['notice_target'], f'exchange-{req.pk}')
        notice.refresh_from_db()
        self.assertFalse(notice.is_read)
        self.client.post(f'/reject/{req.pk}/')
        for _ in range(12):
            ShiftRequest.objects.create(shift=shift, offered_by=self.owner, accepted_by=self.person,
                                        status='cancelled')
        self.assertNotContains(self.client.get('/'), f'id="past-exchange-{req.pk}"')
        self.assertContains(self.client.get(url), f'id="past-exchange-{req.pk}"')
        self.assertEqual(Notification.objects.get(user=self.owner).shift_request_id, req.pk)

    def test_market_and_personal_links_select_the_right_page(self):
        for day in range(1, 12):
            self.shift(day, mine=True)
            self.shift(day, offered=True)
        own = self.shift(15, mine=True)
        offer = self.shift(15)
        mine = Notification.objects.create(user=self.person, shift=own, title='mine', message='test')
        self.client.force_login(self.owner)
        self.client.post(f'/offer/{offer.pk}/')
        public = Notification.objects.get(user=self.person, shift=offer)
        self.client.force_login(self.person)
        for notice, prefix in ((mine, 'upcoming'), (public, 'market-shift')):
            page = self.client.get('/', {'notice': notice.pk})
            self.assertContains(page, f'id="{prefix}-{notice.shift_id}"')
            self.assertEqual(page.context['notice_target'], f'{prefix}-{notice.shift_id}')
        offer.status = 'assigned'
        offer.save()
        self.assertFalse(self.client.get('/', {'notice': public.pk}).context['notice_target'])
        own.delete()
        mine.refresh_from_db()
        self.assertIsNone(mine.shift_id)

    def test_manager_link_rechecks_permissions(self):
        manager = User.objects.create_user(username='manager')
        Profile.objects.create(user=manager, company=self.company, role='manager')
        self.company.manager_approval_required = True
        self.company.save()
        shift = self.shift(offered=True)
        self.client.post(f'/request/{shift.pk}/')
        req = ShiftRequest.objects.get()
        self.assertEqual(Notification.objects.get(user=self.owner).shift_request_id, req.pk)
        self.client.force_login(self.owner)
        self.client.post(f'/approve/{req.pk}/')
        notice = Notification.objects.get(user=manager)
        self.client.force_login(manager)
        url = f'/?notice={notice.pk}'
        self.assertContains(self.client.get(url), f'id="team-exchange-{req.pk}"')
        Profile.objects.filter(user=manager).update(role='employee')
        page = self.client.get(url)
        self.assertFalse(page.context['notice_target'])
        self.assertNotContains(page, f'id="team-exchange-{req.pk}"')
