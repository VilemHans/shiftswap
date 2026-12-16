from datetime import timedelta
from io import StringIO

from django.contrib.auth.models import User
from django.core import mail
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from .models import Company, Notification, Profile, Shift, ShiftRequest
from .notifications import OPTIONS, deliver
from .reminders import remind_pending


class TeamExchangeTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(name='Tým')
        self.owner, self.jan, self.petr, self.manager = [
            User.objects.create_user(username=name) for name in ['owner', 'jan', 'petr', 'manager']
        ]
        for user in (self.owner, self.jan, self.petr, self.manager):
            Profile.objects.create(user=user, company=self.company,
                                   role='manager' if user == self.manager else 'employee')
        self.shift = self.slot(self.owner, 1)
        self.client.force_login(self.owner)

    def slot(self, person, hours):
        start = timezone.now() + timedelta(hours=hours)
        return Shift.objects.create(user=person, company=self.company, start_time=start,
                                    end_time=start+timedelta(hours=3))

    def offer(self, *people):
        return self.client.post(f'/offer/{self.shift.pk}/',
                                {'direct_offer': '1', 'target_user': [p.pk for p in people]})

    def accept(self, person):
        req = ShiftRequest.objects.get(accepted_by=person)
        self.client.force_login(person)
        self.client.post(f'/approve/{req.pk}/')
        req.refresh_from_db()
        return req

    def test_calendar_shortcut_finds_only_own_shift_across_pages(self):
        for day in range(1, 12):
            last = self.slot(self.owner, day * 24)
        page = self.client.get('/', {'my_shift': last.pk})
        self.assertEqual(page.context['notice_target'], f'upcoming-{last.pk}')
        self.assertEqual(page.context['shifts'].number, 2)
        self.assertNotIn('my_shift', page.context['shifts_query_prefix'])
        foreign = self.slot(self.petr, 48)
        page = self.client.get('/', {'my_shift': foreign.pk})
        self.assertEqual(page.context['notice_target'], '')
        self.assertEqual(page.context['shifts'].number, 1)
        self.assertFalse(ShiftRequest.objects.exists())

    def test_calendar_cannot_offer_a_shift_already_sent_to_a_colleague(self):
        def event():
            return next(item['extendedProps'] for item in self.client.get('/api/calendar-events/').json()
                        if item['id'] == self.shift.pk)
        self.assertTrue(event()['canOffer'])
        self.offer(self.jan)
        self.assertFalse(event()['canOffer'])
        self.assertTrue(event()['directPending'])
        self.client.post(f'/cancel-direct-offer/{ShiftRequest.objects.get().pk}/')
        self.assertTrue(event()['canOffer'])
        self.assertFalse(event()['directPending'])

    def test_group_only_one_winner_and_repeated_target_is_deduplicated(self):
        self.offer(self.jan, self.petr, self.jan)
        self.assertEqual(Notification.objects.count(), 2)
        self.assertContains(self.client.get('/'), 'Stáhnout všem')
        self.assertEqual(self.accept(self.jan).status, 'approved')
        self.assertEqual(self.accept(self.petr).status, 'cancelled')
        self.shift.refresh_from_db()
        self.assertEqual(self.shift.user, self.jan)
        self.assertEqual(ShiftRequest.objects.filter(status='approved').count(), 1)
        self.assertTrue(Notification.objects.filter(user=self.petr, title='Nabídka uzavřena').exists())

    def test_manager_approval_reserves_first_acceptance(self):
        self.company.manager_approval_required = True
        self.company.save()
        self.offer(self.petr, self.jan)
        winner = self.accept(self.petr)
        self.assertTrue(winner.recipient_approved)
        self.assertEqual(self.accept(self.jan).status, 'cancelled')
        self.shift.refresh_from_db()
        self.assertEqual(self.shift.user, self.owner)
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get('/').context['team_ready'], 1)
        self.client.post(f'/approve/{winner.pk}/')
        self.shift.refresh_from_db()
        self.assertEqual(self.shift.user, self.petr)

    def test_partial_failures_send_nothing(self):
        self.slot(self.petr, 1)
        self.offer(self.jan, self.petr)
        self.offer(self.jan, self.owner)
        self.petr.profile.company = Company.objects.create(name='Jiná firma')
        self.petr.profile.save()
        self.assertEqual(self.offer(self.jan, self.petr).status_code, 404)
        self.assertFalse(ShiftRequest.objects.exists())
        self.assertFalse(Notification.objects.exists())

    def test_offer_can_be_withdrawn_one_by_one_or_together(self):
        self.offer(self.jan, self.petr, self.manager)
        first = ShiftRequest.objects.get(accepted_by=self.jan)
        self.client.post(f'/cancel-direct-offer/{first.pk}/')
        pending = ShiftRequest.objects.filter(status='pending')
        self.assertEqual(pending.count(), 2)
        self.client.post(f'/cancel-direct-offer/{pending.first().pk}/', {'all': '1'})
        self.assertFalse(pending.exists())

    def test_old_tab_cannot_reject_or_withdraw_an_already_accepted_offer(self):
        self.offer(self.jan)
        req = self.accept(self.jan)
        before = Notification.objects.count()
        self.assertEqual(self.client.post(f'/reject/{req.pk}/').status_code, 302)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(f'/cancel-direct-offer/{req.pk}/').status_code, 302)
        req.refresh_from_db()
        self.shift.refresh_from_db()
        self.assertEqual(req.status, 'approved')
        self.assertEqual(self.shift.user, self.jan)
        self.assertEqual(Notification.objects.count(), before)

    def test_expired_offer_is_not_reported_as_a_rejection(self):
        self.offer(self.jan)
        req = ShiftRequest.objects.get()
        self.shift.start_time = timezone.now() - timedelta(minutes=5)
        self.shift.save()
        self.client.force_login(self.jan)
        self.client.post(f'/reject/{req.pk}/')
        req.refresh_from_db()
        self.assertNotEqual(req.status, 'rejected')
        self.assertFalse(Notification.objects.filter(user=self.owner).exists())

    def test_unavailable_first_responder_does_not_close_other_offers(self):
        self.offer(self.jan, self.petr)
        self.slot(self.jan, 1)
        self.assertFalse(self.accept(self.jan).recipient_approved)
        self.assertEqual(self.accept(self.petr).status, 'approved')

    def test_recommendation_is_scoped_to_affected_week(self):
        from .forms import get_week_start
        monday = get_week_start(timezone.now()) + timedelta(days=7)
        self.shift.start_time = monday + timedelta(days=3)
        self.shift.end_time = self.shift.start_time + timedelta(hours=3)
        self.shift.save()
        for user, days in ((self.manager, 0), (self.jan, 1), (self.petr, 8)):
            start = monday + timedelta(days=days)
            Shift.objects.create(user=user, company=self.company, start_time=start, end_time=start+timedelta(hours=3))
        choices = self.client.get('/').context['shifts'][0].recipients
        self.assertEqual([r.pk for r in choices if r.recommended], [self.petr.pk])
        self.assertEqual(choices[0].pk, self.petr.pk)
        page = self.client.get('/')
        self.assertContains(page, 'Nejméně plánovaných hodin mezi dostupnými kolegy', count=1)
        self.assertContains(page, 'class="recipient-why"', count=1)

    def test_explanation_for_shared_minimum_across_two_weeks(self):
        from .forms import get_week_start
        monday = get_week_start(timezone.now()) + timedelta(days=7)
        self.shift.start_time = monday + timedelta(days=6, hours=22)
        self.shift.end_time = self.shift.start_time + timedelta(hours=4)
        self.shift.save()
        page = self.client.get('/')
        self.assertNotContains(page, 'class="recipient-why"')
        self.assertContains(page, 'Všichni dostupní kolegové')
        start = monday + timedelta(days=9)
        Shift.objects.create(user=self.manager, company=self.company, start_time=start, end_time=start+timedelta(hours=3))
        page = self.client.get('/')
        slot = page.context['shifts'][0]
        self.assertEqual(slot.ranking_start, monday)
        self.assertEqual(slot.ranking_end, monday + timedelta(days=13))
        self.assertContains(page, 'Shodně nejméně plánovaných hodin', count=2)
        self.assertEqual({r.pk for r in slot.recipients if r.recommended}, {self.jan.pk, self.petr.pk})

    def test_preferences_are_personal_validated_and_optional(self):
        path = '/profile/shift-preferences/'
        self.assertEqual(self.client.get(path).status_code, 405)
        self.client.post(path, {
            'user': self.jan.pk, 'prefs-slots': ['0-morning', '6-night', '0-morning'],
            'prefs-lengths': ['8'], 'prefs-offers': ['extra', 'urgent'],
        })
        self.jan.profile.refresh_from_db()
        self.assertEqual(self.jan.profile.shift_preferences, {})
        self.client.post(path, {'prefs-lengths': ['9']})
        self.client.post(path, {'prefs-slots': ['7-night']})
        self.client.post(path, {'prefs-slots': ['3-invalid']})
        self.client.post(path, {'prefs-days': ['1']})
        self.owner.profile.refresh_from_db()
        self.assertEqual(self.owner.profile.shift_preferences, {
            'slots': ['0-morning', '6-night'],
            'lengths': ['8'], 'offers': ['extra', 'urgent'],
        })
        self.client.post(path, {})
        self.owner.profile.refresh_from_db()
        self.assertEqual(self.owner.profile.shift_preferences, {})

    def test_preferred_days_only_match_their_selected_periods(self):
        from .availability import prepare_recipients
        from .forms import get_week_start
        selections = ['0-morning', '1-morning', '3-afternoon', '4-afternoon', '4-night']
        self.client.force_login(self.jan)
        self.client.post('/profile/shift-preferences/', {'prefs-slots': selections})
        self.jan.profile.refresh_from_db()
        form = self.client.get('/').context['shift_preferences']
        self.assertEqual(form['slots'].value(), selections)
        monday = get_week_start(timezone.now()) + timedelta(days=7)
        for day in range(7):
            for hour, period in ((4, 'night'), (5, 'morning'), (12, 'afternoon'), (20, 'night')):
                with self.subTest(day=day, period=period, hour=hour):
                    start = monday + timedelta(days=day, hours=hour)
                    self.shift.start_time = start.astimezone(timezone.get_fixed_timezone(0))
                    self.shift.end_time = self.shift.start_time + timedelta(hours=4)
                    prepare_recipients(self.company, [self.jan, self.petr], [self.shift])
                    jan, petr = self.shift.recipients
                    selected = f'{day}-{period}' in selections
                    self.assertEqual(jan.recommended, selected)
                    self.assertEqual(len(jan.matches), 2 if selected else 0)
                    self.assertFalse(petr.recommended)
                    self.assertEqual(self.shift.available_count, 2)

    def test_legacy_shift_preferences_expand_for_the_weekly_grid(self):
        for old, expected in [
            ({'days': ['1', '3'], 'periods': ['morning', 'night']},
             ['1-morning', '1-night', '3-morning', '3-night']),
            ({'periods': ['night']}, [f'{day}-night' for day in range(7)]),
            ({'days': ['2']}, ['2-morning', '2-afternoon', '2-night']),
        ]:
            with self.subTest(old=old):
                self.owner.profile.shift_preferences = old
                self.owner.profile.save()
                page = self.client.get('/')
                self.assertEqual(page.context['shift_preferences']['slots'].value(), expected)
                self.owner.profile.refresh_from_db()
                self.assertEqual(self.owner.profile.shift_preferences, old)

    def test_preferences_rank_eligible_people_without_restricting_offers(self):
        self.jan.profile.shift_preferences = {'offers': ['urgent', 'extra']}
        self.jan.profile.save()
        self.slot(self.jan, 1)
        self.petr.profile.shift_preferences = {'offers': ['urgent']}
        self.petr.profile.save()
        page = self.client.get('/')
        best, other, busy = page.context['shifts'][0].recipients
        self.assertEqual((best.pk, best.recommended, best.matches), (self.petr.pk, True, ('Urgentní záskok',)))
        self.assertEqual((other.pk, other.recommended), (self.manager.pk, False))
        self.assertEqual((busy.pk, busy.recommended, busy.matches), (self.jan.pk, False, ()))
        self.offer(self.manager)
        self.assertTrue(ShiftRequest.objects.filter(accepted_by=self.manager).exists())

    def test_sunday_night_preferences_then_fewer_hours_break_tie(self):
        from .forms import get_week_start
        monday = get_week_start(timezone.now()) + timedelta(days=7)
        self.shift.start_time = monday + timedelta(days=6, hours=22)
        self.shift.end_time = self.shift.start_time + timedelta(hours=8)
        self.shift.save()
        for user, hours in ((self.jan, 6), (self.petr, 4)):
            user.profile.shift_preferences = {
                'days': ['6'], 'periods': ['night'], 'lengths': ['8'], 'offers': ['urgent'],
            }
            user.profile.save()
            Shift.objects.create(user=user, company=self.company, start_time=monday,
                                 end_time=monday+timedelta(hours=hours))
        page = self.client.get('/')
        best = page.context['shifts'][0].recipients[0]
        self.assertEqual(best.pk, self.petr.pk)
        self.assertTrue(best.recommended)
        self.assertEqual(best.matches, ('Noční směna', 'Neděle', '8 h'))
        self.assertContains(page, 'Noční směna · Neděle · 8 h', count=1)
        self.assertContains(page, 'mezi kolegy se stejnou mírou shody', count=1)

    def test_offered_shift_still_reminds_its_current_owner(self):
        self.client.post(f'/offer/{self.shift.pk}/')
        for _ in range(2):
            call_command('send_shift_reminders', stdout=StringIO())
        self.assertEqual(Notification.objects.filter(user=self.owner, shift=self.shift).count(), 1)

    def test_muted_reminder_can_still_be_delivered_after_reenabling(self):
        Profile.objects.filter(user=self.owner).update(muted_notifications=['reminder'])
        call_command('send_shift_reminders', stdout=StringIO())
        self.assertFalse(Notification.objects.exists())
        self.shift.refresh_from_db()
        self.assertIsNone(self.shift.reminder_sent_at)
        Profile.objects.filter(user=self.owner).update(muted_notifications=[])
        for _ in range(2):
            call_command('send_shift_reminders', stdout=StringIO())
        self.assertEqual(Notification.objects.get().shift_id, self.shift.pk)

    def test_direct_and_public_confirmations_reach_all_active_local_managers(self):
        self.company.manager_approval_required = True
        self.company.save()
        Profile.objects.filter(user=self.petr).update(role='manager')
        other = Company.objects.create(name='Jiná firma')
        for name, company, active, muted in (
            ('foreign', other, True, []), ('inactive', self.company, False, []),
            ('muted', self.company, True, ['exchange']),
        ):
            Profile.objects.create(user=User.objects.create_user(username=name), company=company,
                                   role='manager', is_active=active, muted_notifications=muted)
        self.offer(self.jan)
        direct = self.accept(self.jan)
        public = self.slot(self.owner, 48)
        public.status = 'offered'
        public.save()
        self.client.post(f'/request/{public.pk}/')
        bid = ShiftRequest.objects.get(shift=public)
        self.client.force_login(self.owner)
        self.client.post(f'/approve/{bid.pk}/')
        for req in (direct, bid):
            notified = Notification.objects.filter(shift_request=req, user__profile__role='manager')
            self.assertCountEqual(notified.values_list('user_id', flat=True), [self.manager.pk, self.petr.pk])

    def test_reminders_are_idempotent_per_decision(self):
        self.company.manager_approval_required = True
        self.company.save()
        self.offer(self.jan, self.petr)
        self.assertEqual(remind_pending(), 2)
        self.assertEqual(remind_pending(), 0)
        winner = self.accept(self.jan)
        self.assertEqual(remind_pending(), 1)
        self.assertTrue(Notification.objects.filter(user=self.manager, shift_request=winner, reminder_stage='manager').exists())
        self.assertEqual(remind_pending(), 0)
        self.client.force_login(self.manager)
        self.client.post(f'/approve/{winner.pk}/')
        self.assertEqual(remind_pending(), 0)

    def test_counter_shift_deadline_and_command(self):
        later = self.slot(self.jan, 50)
        later.status = 'offered'
        later.save()
        req = ShiftRequest.objects.create(shift=later, accepted_by=self.owner, offered_by=self.jan)
        self.assertEqual(remind_pending(), 0)
        req.offered_shift = self.shift
        req.save()
        for _ in range(2):
            call_command('send_shift_reminders', stdout=StringIO())
        notice = Notification.objects.get(reminder_stage='owner')
        self.assertEqual(notice.user, self.jan)
        self.assertEqual(notice.shift_request, req)
        self.assertIn(timezone.localtime(self.shift.start_time).strftime('%d.%m.%Y %H:%M'), notice.message)

    def test_settings_are_personal_and_do_not_change_requests(self):
        self.client.force_login(self.jan)
        url = '/notifications/preferences/'
        self.assertEqual(self.client.post(url, {'save': '1', 'enabled': ['other']}).status_code, 400)
        self.client.post(url, {'save': '1', 'enabled': ['schedule']})
        self.client.force_login(self.owner)
        self.offer(self.jan, self.petr)
        self.assertEqual(remind_pending(), 1)
        self.assertFalse(Notification.objects.filter(user=self.jan).exists())
        self.assertEqual(self.accept(self.jan).status, 'approved')
        self.assertEqual(self.petr.profile.muted_notifications, [])

    def test_email_preference_preserves_inbox(self):
        self.owner.email = 'owner@example.test'
        self.owner.save()
        self.client.post('/notifications/preferences/', {'save': '1', 'enabled': list(OPTIONS.keys() - {'email'})})
        self.owner.refresh_from_db()
        with self.captureOnCommitCallbacks(execute=True):
            deliver(self.owner, 'Nová směna', 'Zpráva', shift=self.shift)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(Notification.objects.get().user, self.owner)
