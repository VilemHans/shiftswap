from django.test import TestCase, Client
from django.contrib.auth.models import User
from django.utils import timezone
from django.test import override_settings
from datetime import timedelta
from urllib.parse import urlparse
from core.models import Company, Notification, Position, Profile, Shift, ShiftRequest, ShiftSwapLog


class DashboardNavigationTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.company = Company.objects.create(name="Test Company")
        self.user1 = User.objects.create_user(username="jan", password="password123")
        self.user2 = User.objects.create_user(username="petr", password="password123")
        Profile.objects.create(user=self.user1, company=self.company)
        Profile.objects.create(user=self.user2, company=self.company)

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

    def test_employee_overview_has_personal_shortcuts_only(self):
        self.client.force_login(self.user1)
        response = self.client.get('/')
        self.assertContains(response, 'data-open-view="home"')
        self.assertContains(response, 'data-views="shifts home"')
        self.assertNotContains(response, 'data-open-view="manager"')
        self.assertNotContains(response, 'data-drawer-view="manager"')
        self.assertNotContains(response, 'id="section-manager"')
        self.assertEqual(response.context['next_shift'].user_id, self.user1.pk)

    def test_manager_overview_and_team_tools(self):
        self.user1.profile.role = 'manager'
        self.user1.profile.save(update_fields=['role'])
        self.client.force_login(self.user1)
        response = self.client.get('/')
        self.assertContains(response, 'data-views="calendar home"')
        self.assertContains(response, 'data-open-view="manager"')
        self.assertContains(response, 'data-drawer-view="manager"')
        for panel in ('team-create', 'manager-shifts', 'team-people', 'team-history'):
            self.assertContains(response, f'id="{panel}"', count=1)
        self.assertNotContains(response, 'id="rosterSearch"')

    def test_next_shift_is_independent_of_pagination(self):
        now = timezone.now()
        current = Shift.objects.create(user=self.user1, company=self.company,
                                       start_time=now-timedelta(hours=1), end_time=now+timedelta(hours=1))
        for day in range(10, 22):
            start = now + timedelta(days=day)
            Shift.objects.create(user=self.user1, company=self.company, start_time=start,
                                 end_time=start+timedelta(hours=2))
        self.client.force_login(self.user1)
        response = self.client.get('/?shifts_page=2')
        self.assertEqual(response.context['next_shift'], current)
        self.assertContains(response, 'Probíhající směna')
        self.assertNotIn(current, response.context['shifts'])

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

    def test_manager_calendar_filters_employees_and_moves_shift(self):
        manager = User.objects.create_user(username="manager", password="password123")
        Profile.objects.create(user=manager, company=self.company, role='manager')
        self.client.force_login(manager)

        response = self.client.get('/api/calendar-events/', {'all': '1'})
        event_ids = [event['id'] for event in response.json()]
        self.assertIn(self.shift1.id, event_ids)
        self.assertIn(self.shift2.id, event_ids)

        response = self.client.get('/api/calendar-events/', {'all': '1', 'employee': self.user1.id})
        self.assertEqual([event['id'] for event in response.json()], [self.shift1.id])

        new_start = timezone.localtime(timezone.now() + timedelta(days=4)).replace(
            hour=9, minute=0, second=0, microsecond=0
        )
        new_end = new_start + timedelta(hours=8)
        response = self.client.post(f'/api/calendar-events/{self.shift1.id}/move/', {
            'start': new_start.isoformat(),
            'end': new_end.isoformat(),
        })
        self.assertEqual(response.status_code, 200)
        self.shift1.refresh_from_db()
        self.assertEqual(timezone.localtime(self.shift1.start_time), new_start)
        self.assertTrue(ShiftSwapLog.objects.filter(shift=self.shift1, action='edited').exists())

    def test_calendar_move_requires_manager(self):
        self.client.force_login(self.user1)
        response = self.client.post(f'/api/calendar-events/{self.shift1.id}/move/', {
            'start': (self.shift1.start_time + timedelta(days=3)).isoformat(),
            'end': (self.shift1.end_time + timedelta(days=3)).isoformat(),
        })
        self.assertEqual(response.status_code, 403)

    def test_manager_can_configure_positions_and_company_limits(self):
        self.user1.profile.role = 'manager'
        self.user1.profile.save(update_fields=['role'])
        self.client.force_login(self.user1)

        self.client.post('/position/create/', {'name': 'Pokladna'})
        position = Position.objects.get(company=self.company, name='Pokladna')
        self.client.post(f'/employee/{self.user2.id}/manage/', {
            'is_active': '1',
            'positions': [str(position.id)],
        })
        self.user2.profile.refresh_from_db()
        self.assertTrue(self.user2.profile.positions.filter(id=position.id).exists())

        self.client.post('/company/settings/', {
            'minimum_rest_hours': '10',
            'maximum_weekly_hours': '38',
            'manager_approval_required': 'on',
        })
        self.company.refresh_from_db()
        self.assertEqual(self.company.minimum_rest_hours, 10)
        self.assertEqual(self.company.maximum_weekly_hours, 38)
        self.assertTrue(self.company.manager_approval_required)

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_manager_invites_employee_with_password_setup_link(self):
        self.user1.profile.role = 'manager'
        self.user1.profile.save(update_fields=['role'])
        self.client.force_login(self.user1)
        response = self.client.post('/employee/create/', {
            'username': 'invitee',
            'email': 'invitee@example.com',
            'first_name': 'Eva',
        })
        self.assertEqual(response.status_code, 302)
        invitee = User.objects.get(
            profile__company=self.company,
            profile__login_name='invitee',
        )
        self.assertNotEqual(invitee.username, 'invitee')
        self.assertTrue(invitee.has_usable_password())
        self.assertEqual(invitee.profile.company, self.company)
        from django.core import mail
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('/password-reset-confirm/', mail.outbox[0].body)
        self.assertIn('Nastavit heslo', mail.outbox[0].alternatives[0][0])
        reset_url = next(line for line in mail.outbox[0].body.splitlines() if line.startswith('http'))
        reset_path = urlparse(reset_url).path
        response = self.client.get(reset_path, follow=True)
        self.assertContains(response, 'Nastavit nové heslo')
        reset_path = response.request['PATH_INFO']
        response = self.client.post(reset_path, {
            'new_password1': 'ComplexStrongPassphrase#742',
            'new_password2': 'ComplexStrongPassphrase#742',
        })
        self.assertEqual(response.status_code, 302)
        invitee.refresh_from_db()
        self.assertTrue(invitee.check_password('ComplexStrongPassphrase#742'))


class CompanyLoginAndRegistrationTests(TestCase):
    def test_company_code_scopes_duplicate_login_names(self):
        company_one = Company.objects.create(name='První firma')
        company_two = Company.objects.create(name='Druhá firma')
        user_one = User.objects.create_user(username='account_one', password='password123')
        user_two = User.objects.create_user(username='account_two', password='password123')
        Profile.objects.create(
            user=user_one, company=company_one, login_name='jan', role='employee',
        )
        Profile.objects.create(
            user=user_two, company=company_two, login_name='jan', role='employee',
        )

        for company, expected_user in (
            (company_one, user_one),
            (company_two, user_two),
        ):
            response = self.client.post('/login/', {
                'company_code': company.code,
                'username': 'jan',
                'password': 'password123',
            })
            self.assertRedirects(response, '/')
            self.assertEqual(
                int(self.client.session['_auth_user_id']),
                expected_user.pk,
            )
            self.client.post('/logout/')

        ambiguous_response = self.client.post('/login/', {
            'username': 'jan',
            'password': 'password123',
        })
        self.assertEqual(ambiguous_response.status_code, 200)
        self.assertTrue(ambiguous_response.context['form'].errors)
        self.assertNotIn('_auth_user_id', self.client.session)

    @override_settings(
        DEBUG=True,
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    )
    def test_company_registration_does_not_replace_existing_session(self):
        from django.core import mail

        existing_company = Company.objects.create(name='Stávající firma')
        existing_user = User.objects.create_user(
            username='existing_manager', password='password123',
        )
        Profile.objects.create(
            user=existing_user,
            company=existing_company,
            login_name='spravce',
            role='manager',
        )
        self.client.force_login(existing_user)

        response = self.client.post('/company/register/', {
            'company_name': 'Nová firma',
            'username': 'novy_spravce',
            'first_name': 'Nový',
            'last_name': 'Správce',
            'email': 'new-manager@example.com',
            'password1': 'VioletRiver!5274Strong',
            'password2': 'VioletRiver!5274Strong',
        })

        self.assertEqual(response.status_code, 200)
        new_user = User.objects.get(email='new-manager@example.com')
        self.assertFalse(new_user.is_active)
        self.assertEqual(new_user.profile.company.name, 'Nová firma')
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(int(self.client.session['_auth_user_id']), existing_user.pk)

        activation_path = urlparse(response.context['activation_url']).path
        self.assertContains(self.client.get(activation_path), 'Aktivovat firmu')
        new_user.refresh_from_db()
        self.assertFalse(new_user.is_active)
        activation_response = self.client.post(activation_path)
        self.assertRedirects(activation_response, '/login/')
        self.assertEqual(self.client.post(activation_path).status_code, 400)
        new_user.refresh_from_db()
        self.assertTrue(new_user.is_active)
        self.assertEqual(int(self.client.session['_auth_user_id']), existing_user.pk)


class ShiftRequestRegressionTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.company = Company.objects.create(name="Regression Company")
        self.owner = User.objects.create_user(username="owner", password="password123")
        self.employee = User.objects.create_user(username="employee", password="password123")
        Profile.objects.create(user=self.owner, company=self.company, role='employee')
        Profile.objects.create(user=self.employee, company=self.company, role='employee')
        now = timezone.now()
        self.owned_shift = Shift.objects.create(
            user=self.owner,
            company=self.company,
            start_time=now + timedelta(days=1, hours=8),
            end_time=now + timedelta(days=1, hours=16),
            note="Owner shift",
        )
        self.market_shift = Shift.objects.create(
            user=self.employee,
            company=self.company,
            start_time=now + timedelta(days=3, hours=8),
            end_time=now + timedelta(days=3, hours=16),
            note="Market shift",
            status='offered',
        )

    def test_hide_conflicts_filters_before_market_pagination(self):
        conflict = Shift.objects.create(
            user=self.employee,
            company=self.company,
            start_time=self.owned_shift.start_time + timedelta(hours=1),
            end_time=self.owned_shift.end_time + timedelta(hours=1),
            status='offered',
        )
        now = timezone.now()
        for day in range(10, 20):
            Shift.objects.create(
                user=self.employee,
                company=self.company,
                start_time=now + timedelta(days=day, hours=8),
                end_time=now + timedelta(days=day, hours=16),
                status='offered',
            )

        self.client.force_login(self.owner)
        response = self.client.get('/?hide_conflicts=1')

        self.assertEqual(response.context['market_total'], 11)
        self.assertEqual(len(response.context['market_shifts']), 10)
        self.assertNotIn(conflict.id, [shift.id for shift in response.context['market_shifts']])

    def test_employee_can_receive_and_accept_direct_offer(self):
        self.client.force_login(self.owner)
        response = self.client.get('/')
        self.assertIn(self.employee, response.context['colleagues'])
        self.assertContains(response, f'value="{self.employee.id}"')

        self.client.post(f'/offer/{self.owned_shift.id}/', {'target_user': self.employee.id})
        request = ShiftRequest.objects.get(shift=self.owned_shift, accepted_by=self.employee)
        self.assertTrue(request.direct_offer)
        self.assertEqual(self.owned_shift.status, 'assigned')

        self.client.force_login(self.employee)
        response = self.client.get('/')
        self.assertContains(response, 'Přímé nabídky směn')
        self.client.post(f'/approve/{request.id}/')

        request.refresh_from_db()
        self.owned_shift.refresh_from_db()
        self.assertEqual(request.status, 'approved')
        self.assertEqual(self.owned_shift.user, self.employee)

    def test_direct_offer_rejects_recipient_with_a_conflict(self):
        Shift.objects.create(
            user=self.employee,
            company=self.company,
            start_time=self.owned_shift.start_time,
            end_time=self.owned_shift.end_time,
        )
        self.client.force_login(self.owner)

        self.client.post(f'/offer/{self.owned_shift.id}/', {'target_user': self.employee.id})

        self.assertFalse(ShiftRequest.objects.filter(shift=self.owned_shift).exists())
        self.owned_shift.refresh_from_db()
        self.assertEqual(self.owned_shift.status, 'assigned')

    def test_direct_offer_waits_for_manager_after_recipient_accepts(self):
        manager = User.objects.create_user(username="manager", password="password123")
        Profile.objects.create(user=manager, company=self.company, role='manager')
        self.company.manager_approval_required = True
        self.company.save(update_fields=['manager_approval_required'])

        self.client.force_login(self.owner)
        self.client.post(f'/offer/{self.owned_shift.id}/', {'target_user': self.employee.id})
        request = ShiftRequest.objects.get(shift=self.owned_shift, accepted_by=self.employee)

        self.client.force_login(self.employee)
        self.client.post(f'/approve/{request.id}/')
        request.refresh_from_db()
        self.owned_shift.refresh_from_db()
        self.assertTrue(request.recipient_approved)
        self.assertEqual(request.status, 'pending')
        self.assertEqual(self.owned_shift.user, self.owner)

        self.client.force_login(manager)
        response = self.client.get('/')
        self.assertIn(request, response.context['company_pending_requests'])
        self.client.post(f'/approve/{request.id}/')

        request.refresh_from_db()
        self.owned_shift.refresh_from_db()
        self.assertEqual(request.status, 'approved')
        self.assertTrue(request.manager_approved)
        self.assertEqual(self.owned_shift.user, self.employee)

    def test_counter_shift_must_be_future_and_assigned(self):
        now = timezone.now()
        invalid_shifts = [
            Shift.objects.create(
                user=self.owner,
                company=self.company,
                start_time=now + timedelta(days=8),
                end_time=now + timedelta(days=8, hours=8),
                status='offered',
            ),
            Shift.objects.create(
                user=self.owner,
                company=self.company,
                start_time=now - timedelta(days=2),
                end_time=now - timedelta(days=2) + timedelta(hours=8),
                status='assigned',
            ),
        ]
        self.client.force_login(self.owner)

        for counter_shift in invalid_shifts:
            self.client.post(
                f'/request/{self.market_shift.id}/',
                {'offered_shift': counter_shift.id},
            )
        self.assertFalse(
            ShiftRequest.objects.filter(
                shift=self.market_shift,
                accepted_by=self.owner,
            ).exists()
        )

    def test_counter_shift_selector_includes_all_assigned_shifts(self):
        now = timezone.now()
        for day in range(10, 21):
            Shift.objects.create(
                user=self.owner,
                company=self.company,
                start_time=now + timedelta(days=day, hours=8),
                end_time=now + timedelta(days=day, hours=16),
            )
        self.client.force_login(self.owner)

        response = self.client.get('/?shifts_page=1')

        self.assertEqual(len(response.context['shifts']), 10)
        self.assertEqual(len(response.context['exchange_shifts']), 12)
        self.assertContains(response, f'value="{response.context["exchange_shifts"][-1].id}"')

    def test_manager_edit_rejects_pending_requests_atomically(self):
        self.owner.profile.role = 'manager'
        self.owner.profile.save(update_fields=['role'])
        request = ShiftRequest.objects.create(
            shift=self.owned_shift,
            offered_by=self.owner,
            accepted_by=self.employee,
        )
        counter_request = ShiftRequest.objects.create(
            shift=self.market_shift,
            offered_by=self.employee,
            accepted_by=self.owner,
            offered_shift=self.owned_shift,
        )
        new_start = timezone.localtime(timezone.now() + timedelta(days=10)).replace(
            hour=8, minute=0, second=0, microsecond=0,
        )

        self.client.force_login(self.owner)
        response = self.client.post(f'/update-shift/{self.owned_shift.id}/', {
            'employee_id': self.owner.id,
            'start_time': new_start.strftime('%Y-%m-%dT%H:%M'),
            'end_time': (new_start + timedelta(hours=8)).strftime('%Y-%m-%dT%H:%M'),
            'note': 'Updated shift',
        })

        self.assertEqual(response.status_code, 302)
        request.refresh_from_db()
        counter_request.refresh_from_db()
        self.owned_shift.refresh_from_db()
        self.assertEqual(request.status, 'rejected')
        self.assertEqual(counter_request.status, 'rejected')
        self.assertEqual(self.owned_shift.user, self.owner)
        self.assertEqual(timezone.localtime(self.owned_shift.start_time), new_start)

    def test_repeated_owner_approval_does_not_duplicate_manager_notification(self):
        manager = User.objects.create_user(username="manager", password="password123")
        Profile.objects.create(user=manager, company=self.company, role='manager')
        self.company.manager_approval_required = True
        self.company.save(update_fields=['manager_approval_required'])
        self.market_shift.user = self.owner
        self.market_shift.save(update_fields=['user'])
        request = ShiftRequest.objects.create(
            shift=self.market_shift,
            offered_by=self.owner,
            accepted_by=self.employee,
        )
        self.client.force_login(self.owner)

        self.client.post(f'/approve/{request.id}/')
        request.refresh_from_db()
        first_approval_at = request.owner_approved_at
        self.client.post(f'/approve/{request.id}/')
        request.refresh_from_db()

        self.assertTrue(request.owner_approved)
        self.assertEqual(request.owner_approved_at, first_approval_at)
        self.assertEqual(
            Notification.objects.filter(
                user=manager,
                title="Žádost čeká na manažera",
            ).count(),
            1,
        )

    def test_dashboard_and_calendar_ignore_invalid_filter_params(self):
        self.client.force_login(self.owner)

        dashboard_response = self.client.get(
            '/',
            {'date_from': 'not-a-date', 'date_to': 'also-bad', 'position': 'abc'},
        )
        self.assertEqual(dashboard_response.status_code, 200)

        manager = User.objects.create_user(username="cal_manager", password="password123")
        Profile.objects.create(user=manager, company=self.company, role='manager')
        self.client.force_login(manager)
        calendar_response = self.client.get(
            '/api/calendar-events/',
            {'all': '1', 'employee': 'abc'},
        )
        self.assertEqual(calendar_response.status_code, 200)
        self.assertEqual(calendar_response.json(), [])

    def test_update_shift_rejects_invalid_employee_or_position_without_500(self):
        new_start = timezone.localtime(timezone.now() + timedelta(days=10)).replace(
            hour=8, minute=0, second=0, microsecond=0,
        )
        self.client.force_login(self.owner)

        bad_emp = self.client.post(f'/update-shift/{self.owned_shift.id}/', {
            'employee_id': 'abc',
            'start_time': new_start.strftime('%Y-%m-%dT%H:%M'),
            'end_time': (new_start + timedelta(hours=8)).strftime('%Y-%m-%dT%H:%M'),
        })
        self.assertEqual(bad_emp.status_code, 302)

        bad_pos = self.client.post(f'/update-shift/{self.owned_shift.id}/', {
            'employee_id': self.owner.id,
            'position': 'abc',
            'start_time': new_start.strftime('%Y-%m-%dT%H:%M'),
            'end_time': (new_start + timedelta(hours=8)).strftime('%Y-%m-%dT%H:%M'),
        })
        self.assertEqual(bad_pos.status_code, 302)

    def test_duplicate_request_shift_does_not_duplicate_notification(self):
        self.client.force_login(self.owner)

        self.client.post(f'/request/{self.market_shift.id}/')
        self.client.post(f'/request/{self.market_shift.id}/')

        self.assertEqual(
            Notification.objects.filter(
                user=self.employee,
                title="Nová žádost o směnu",
            ).count(),
            1,
        )

    def test_market_pagination_preserves_active_filters(self):
        base_start = timezone.localtime(timezone.now() + timedelta(days=2)).replace(
            hour=9, minute=0, second=0, microsecond=0,
        )
        for idx in range(11):
            Shift.objects.create(
                user=self.employee,
                company=self.company,
                start_time=base_start + timedelta(days=idx),
                end_time=base_start + timedelta(days=idx, hours=4),
                status='offered',
            )

        self.client.force_login(self.owner)
        response = self.client.get('/', {'hide_conflicts': '1', 'market_page': '1'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '?hide_conflicts=1&amp;market_page=2#burza')
