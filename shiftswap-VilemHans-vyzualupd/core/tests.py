from django.test import TestCase, Client
from django.contrib.auth.models import User
from django.utils import timezone
from datetime import timedelta
from core.models import Company, Profile, Shift, ShiftRequest, ShiftSwapLog


class DashboardNavigationTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.company = Company.objects.create(name="Test Company")
        self.user1 = User.objects.create_user(username="jan", password="password123")
        self.user2 = User.objects.create_user(username="petr", password="password123")

        now = timezone.now()
        self.shift1 = Shift.objects.create(
            user=self.user1,
            company=self.company,
            start_time=now + timedelta(days=1),
            end_time=now + timedelta(days=1, hours=8),
            note="Ranní směna",
            status="assigned"
        )
        self.shift2 = Shift.objects.create(
            user=self.user2,
            company=self.company,
            start_time=now + timedelta(days=2),
            end_time=now + timedelta(days=2, hours=8),
            note="Odpolední směna od Petra",
            status="offered"
        )

    def test_dashboard_requires_login(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login/', response.url)

    def test_dashboard_contains_top_left_hamburger_and_drawer(self):
        self.client.force_login(self.user1)
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)

        content = response.content.decode('utf-8')

        # Check hamburger button (3 lines) and drawer
        self.assertIn('drawerToggleBtn', content)
        self.assertIn('drawerSidebar', content)
        self.assertIn('drawerOverlay', content)

        # Navigation options must be inside the drawer
        self.assertIn('data-drawer-view="shifts"', content)
        self.assertIn('data-drawer-view="calendar"', content)
        self.assertIn('data-drawer-view="market"', content)
        self.assertIn('data-drawer-view="all"', content)

        # Removed from the top bar
        self.assertNotIn('nav-tab', content)
        self.assertNotIn('mobile-nav-btn', content)

        # Check section ids
        self.assertIn('section-shifts', content)
        self.assertIn('section-calendar', content)
        self.assertIn('section-market', content)

        # Check fullcalendar integration & local assets (no Tailwind CDN)
        self.assertIn('/api/calendar-events/', content)
        self.assertIn('fullcalendar', content.lower())
        self.assertIn('/static/core/js/app.js', content)
        self.assertIn('confirmActionModal', content)
        self.assertNotIn('cdn.tailwindcss.com', content)

    def test_offer_and_cancel_shift(self):
        self.client.force_login(self.user1)
        # GET must not mutate state
        get_response = self.client.get(f'/offer/{self.shift1.id}/')
        self.assertEqual(get_response.status_code, 405)

        response = self.client.post(f'/offer/{self.shift1.id}/')
        self.assertEqual(response.status_code, 302)
        self.shift1.refresh_from_db()
        self.assertEqual(self.shift1.status, 'offered')

        response = self.client.post(f'/cancel-offer/{self.shift1.id}/')
        self.assertEqual(response.status_code, 302)
        self.shift1.refresh_from_db()
        self.assertEqual(self.shift1.status, 'assigned')

    def test_request_and_cancel_request_shift(self):
        self.client.force_login(self.user1)
        # Initially user1 sees "Mám zájem o směnu"
        response = self.client.get('/')
        self.assertContains(response, 'Mám zájem o směnu')
        self.assertNotContains(response, 'Zažádáno o směnu')

        # user1 requests shift2
        response = self.client.post(f'/request/{self.shift2.id}/')
        self.assertEqual(response.status_code, 302)

        # Dashboard now marks it as requested
        response = self.client.get('/')
        self.assertContains(response, 'Zažádáno o směnu')
        self.assertContains(response, 'Žádost odeslána')
        self.assertContains(response, 'Zrušit žádost')

        # user1 cancels their request
        response = self.client.post(f'/cancel-request/{self.shift2.id}/')
        self.assertEqual(response.status_code, 302)

        # Dashboard shows it is available again
        response = self.client.get('/')
        self.assertContains(response, 'Mám zájem o směnu')
        self.assertNotContains(response, 'Zažádáno o směnu')

    def test_reject_request(self):
        self.shift1.status = 'offered'
        self.shift1.save()
        req = ShiftRequest.objects.create(
            shift=self.shift1,
            offered_by=self.user1,
            accepted_by=self.user2,
            status='pending'
        )
        self.client.force_login(self.user1)
        response = self.client.post(f'/reject/{req.id}/')
        self.assertEqual(response.status_code, 302)

        req.refresh_from_db()
        self.shift1.refresh_from_db()
        self.assertEqual(req.status, 'rejected')
        self.assertEqual(self.shift1.user, self.user1)

    def test_company_isolation_in_market(self):
        Profile.objects.create(user=self.user1, company=self.company, role='employee')
        other_company = Company.objects.create(name="Other Company")
        user3 = User.objects.create_user(username="karel", password="password123")
        Profile.objects.create(user=user3, company=other_company, role='employee')

        now = timezone.now()
        other_shift = Shift.objects.create(
            user=user3,
            company=other_company,
            start_time=now + timedelta(days=5),
            end_time=now + timedelta(days=5, hours=8),
            note="Směna v jiné firmě",
            status="offered"
        )

        self.client.force_login(self.user1)
        response = self.client.get('/')
        self.assertNotContains(response, "Směna v jiné firmě")

        # Direct request across companies must be blocked
        self.client.post(f'/request/{other_shift.id}/')
        self.assertFalse(ShiftRequest.objects.filter(shift=other_shift, accepted_by=self.user1).exists())

    def test_shift_overlap_prevention(self):
        overlapping_shift = Shift.objects.create(
            user=self.user2,
            company=self.company,
            start_time=self.shift1.start_time + timedelta(hours=2),
            end_time=self.shift1.end_time + timedelta(hours=2),
            note="Překrývající se směna",
            status="offered"
        )

        self.client.force_login(self.user1)
        response = self.client.get('/')
        self.assertContains(response, "Časová kolize")

        self.client.post(f'/request/{overlapping_shift.id}/')
        self.assertFalse(ShiftRequest.objects.filter(shift=overlapping_shift, accepted_by=self.user1).exists())

    def test_manager_create_shift(self):
        Profile.objects.create(user=self.user1, company=self.company, role='employee')
        manager = User.objects.create_user(username="sef", password="password123")
        Profile.objects.create(user=manager, company=self.company, role='manager')

        now = timezone.localtime(timezone.now())
        start_dt = (now + timedelta(days=10)).replace(hour=8, minute=0, second=0, microsecond=0)
        end_dt = start_dt + timedelta(hours=8)

        # Employee cannot create shift
        self.client.force_login(self.user1)
        self.client.post('/create-shift/', {
            'employee_id': self.user1.id,
            'start_time': start_dt.strftime('%Y-%m-%dT%H:%M'),
            'end_time': end_dt.strftime('%Y-%m-%dT%H:%M'),
            'note': 'Neoprávněná směna',
        })
        self.assertFalse(Shift.objects.filter(note='Neoprávněná směna').exists())

        # Manager can create shift
        self.client.force_login(manager)
        response = self.client.get('/')
        self.assertContains(response, 'section-manager')

        self.client.post('/create-shift/', {
            'employee_id': self.user1.id,
            'start_time': start_dt.strftime('%Y-%m-%dT%H:%M'),
            'end_time': end_dt.strftime('%Y-%m-%dT%H:%M'),
            'note': 'Směna od manažera',
        })
        self.assertTrue(Shift.objects.filter(user=self.user1, note='Směna od manažera').exists())

        # Manager cannot double-book overlapping shift
        self.client.post('/create-shift/', {
            'employee_id': self.user1.id,
            'start_time': (start_dt + timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M'),
            'end_time': (end_dt + timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M'),
            'note': 'Kolizní směna',
        })
        self.assertFalse(Shift.objects.filter(note='Kolizní směna').exists())

    def test_swap_log_records_who_and_when(self):
        Profile.objects.create(user=self.user1, company=self.company, role='employee')
        Profile.objects.create(user=self.user2, company=self.company, role='employee')
        manager = User.objects.create_user(username="sef", password="password123")
        Profile.objects.create(user=manager, company=self.company, role='manager')

        self.client.force_login(self.user1)
        self.client.post(f'/offer/{self.shift1.id}/')
        self.assertTrue(ShiftSwapLog.objects.filter(action='offered', from_user=self.user1).exists())

        self.client.force_login(self.user2)
        self.client.post(f'/request/{self.shift1.id}/')
        req = ShiftRequest.objects.get(shift=self.shift1, accepted_by=self.user2, status='pending')

        self.client.force_login(self.user1)
        self.client.post(f'/approve/{req.id}/')
        log = ShiftSwapLog.objects.filter(action='approved', from_user=self.user1, to_user=self.user2).first()
        self.assertIsNotNone(log)
        self.assertEqual(log.performed_by, self.user1)

        self.client.force_login(manager)
        response = self.client.get('/')
        self.assertContains(response, 'Výměna schválena')
        self.assertContains(response, 'jan → petr')

    def test_past_shifts_excluded_from_dashboard_and_actions(self):
        now = timezone.now()
        past_my_shift = Shift.objects.create(
            user=self.user1,
            company=self.company,
            start_time=now - timedelta(days=2, hours=8),
            end_time=now - timedelta(days=2),
            note="Minulá vlastní směna",
            status="assigned",
        )
        past_market_shift = Shift.objects.create(
            user=self.user2,
            company=self.company,
            start_time=now - timedelta(days=1, hours=8),
            end_time=now - timedelta(days=1),
            note="Minulá směna na burze",
            status="offered",
        )

        self.client.force_login(self.user1)
        response = self.client.get('/')
        self.assertNotContains(response, "Minulá vlastní směna")
        self.assertNotContains(response, "Minulá směna na burze")

        self.client.post(f'/offer/{past_my_shift.id}/')
        past_my_shift.refresh_from_db()
        self.assertEqual(past_my_shift.status, 'assigned')

        self.client.post(f'/request/{past_market_shift.id}/')
        self.assertFalse(ShiftRequest.objects.filter(shift=past_market_shift, accepted_by=self.user1).exists())

    def test_mutating_endpoints_reject_get_requests(self):
        self.shift1.status = 'offered'
        self.shift1.save()
        req = ShiftRequest.objects.create(
            shift=self.shift1,
            offered_by=self.user1,
            accepted_by=self.user2,
            status='pending',
        )
        self.client.force_login(self.user1)
        for url in [
            f'/offer/{self.shift1.id}/',
            f'/cancel-offer/{self.shift1.id}/',
            f'/request/{self.shift2.id}/',
            f'/cancel-request/{self.shift2.id}/',
            f'/approve/{req.id}/',
            f'/reject/{req.id}/',
            '/create-shift/',
            '/logout/',
        ]:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 405, f"GET {url} should return 405")

    def test_manager_approve_and_reject_request(self):
        Profile.objects.create(user=self.user1, company=self.company, role='employee')
        Profile.objects.create(user=self.user2, company=self.company, role='employee')
        manager = User.objects.create_user(username="sef", password="password123")
        Profile.objects.create(user=manager, company=self.company, role='manager')

        self.shift1.status = 'offered'
        self.shift1.save()
        req_approve = ShiftRequest.objects.create(
            shift=self.shift1,
            offered_by=self.user1,
            accepted_by=self.user2,
            status='pending',
        )

        self.client.force_login(manager)
        self.client.post(f'/approve/{req_approve.id}/')
        req_approve.refresh_from_db()
        self.shift1.refresh_from_db()
        self.assertEqual(req_approve.status, 'approved')
        self.assertEqual(self.shift1.user, self.user2)
        self.assertEqual(self.shift1.status, 'assigned')
        self.assertTrue(
            ShiftSwapLog.objects.filter(
                action='approved',
                from_user=self.user1,
                to_user=self.user2,
                performed_by=manager,
            ).exists()
        )

        req_reject = ShiftRequest.objects.create(
            shift=self.shift2,
            offered_by=self.user2,
            accepted_by=self.user1,
            status='pending',
        )
        self.client.post(f'/reject/{req_reject.id}/')
        req_reject.refresh_from_db()
        self.assertEqual(req_reject.status, 'rejected')

    def test_overlap_created_between_request_and_approval(self):
        self.shift1.status = 'offered'
        self.shift1.save()
        req = ShiftRequest.objects.create(
            shift=self.shift1,
            offered_by=self.user1,
            accepted_by=self.user2,
            status='pending',
        )
        # user2 gets another shift overlapping shift1 before approval happens
        Shift.objects.create(
            user=self.user2,
            company=self.company,
            start_time=self.shift1.start_time + timedelta(hours=1),
            end_time=self.shift1.end_time + timedelta(hours=1),
            note="Nová kolizní směna",
            status="assigned",
        )

        self.client.force_login(self.user1)
        self.client.post(f'/approve/{req.id}/')
        req.refresh_from_db()
        self.shift1.refresh_from_db()
        self.assertEqual(req.status, 'pending')
        self.assertEqual(self.shift1.user, self.user1)
        self.assertEqual(self.shift1.status, 'offered')

    def test_create_shift_invalid_inputs(self):
        Profile.objects.create(user=self.user1, company=self.company, role='employee')
        other_company = Company.objects.create(name="Other Company")
        outsider = User.objects.create_user(username="cizak", password="password123")
        Profile.objects.create(user=outsider, company=other_company, role='employee')
        manager = User.objects.create_user(username="sef", password="password123")
        Profile.objects.create(user=manager, company=self.company, role='manager')

        now = timezone.localtime(timezone.now())
        start_dt = (now + timedelta(days=15)).replace(hour=8, minute=0, second=0, microsecond=0)
        end_dt = start_dt + timedelta(hours=8)

        self.client.force_login(manager)
        initial_count = Shift.objects.count()

        # Missing fields
        self.client.post('/create-shift/', {'employee_id': self.user1.id})
        # end_time <= start_time
        self.client.post('/create-shift/', {
            'employee_id': self.user1.id,
            'start_time': end_dt.strftime('%Y-%m-%dT%H:%M'),
            'end_time': start_dt.strftime('%Y-%m-%dT%H:%M'),
            'note': 'Obrácený čas',
        })
        # Cross-company employee
        self.client.post('/create-shift/', {
            'employee_id': outsider.id,
            'start_time': start_dt.strftime('%Y-%m-%dT%H:%M'),
            'end_time': end_dt.strftime('%Y-%m-%dT%H:%M'),
            'note': 'Cizí zaměstnanec',
        })
        # Invalid datetime format
        self.client.post('/create-shift/', {
            'employee_id': self.user1.id,
            'start_time': 'not-a-date',
            'end_time': 'not-a-date',
            'note': 'Špatný formát',
        })

        self.assertEqual(Shift.objects.count(), initial_count)

    def test_calendar_events_json_endpoint(self):
        # Requires authentication
        unauth = self.client.get('/api/calendar-events/')
        self.assertEqual(unauth.status_code, 302)

        self.client.force_login(self.user1)
        now = timezone.localtime(timezone.now())
        range_start = (now - timedelta(days=1)).isoformat()
        range_end = (now + timedelta(days=1, hours=12)).isoformat()

        response = self.client.get('/api/calendar-events/', {'start': range_start, 'end': range_end})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        shift_ids = [item['id'] for item in data]
        self.assertIn(self.shift1.id, shift_ids)
        self.assertNotIn(self.shift2.id, shift_ids)

    def test_dashboard_pagination(self):
        now = timezone.now()
        for i in range(12):
            Shift.objects.create(
                user=self.user1,
                company=self.company,
                start_time=now + timedelta(days=20 + i, hours=8),
                end_time=now + timedelta(days=20 + i, hours=16),
                note=f"Stránkovaná směna {i}",
                status="assigned",
            )
        self.client.force_login(self.user1)
        resp_p1 = self.client.get('/')
        self.assertEqual(len(resp_p1.context['shifts']), 10)
        self.assertEqual(resp_p1.context['shifts_total'], 13)

        resp_p2 = self.client.get('/?shifts_page=2')
        self.assertEqual(len(resp_p2.context['shifts']), 3)
