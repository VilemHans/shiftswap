from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from .availability import prepare_recipients
from .forms import get_week_start
from .models import Company, Position, Profile, Shift, ShiftRequest


class RecipientTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(name='Praha', minimum_rest_hours=12, maximum_weekly_hours=8)
        self.owner = self.person('owner')
        self.client.force_login(self.owner)
        self.monday = get_week_start(timezone.now()) + timedelta(days=7)
        self.start = self.monday + timedelta(days=2, hours=8)
        self.slot = self.shift(self.owner, self.start)
        self.url = f'/offer/{self.slot.pk}/'

    def person(self, name, **kwargs):
        user = User.objects.create_user(username=name, **kwargs)
        Profile.objects.create(user=user, company=self.company)
        return user

    def shift(self, user, start, hours=4):
        return Shift.objects.create(company=self.company, user=user, start_time=start,
                                    end_time=start+timedelta(hours=hours), note='Interní poznámka ' + user.username)

    def test_only_eligible_recipients_selectable_and_same_rules_on_submit(self):
        qualified = Position.objects.create(company=self.company, name='Pokladna')
        self.slot.position = qualified
        self.slot.save()
        free = self.person('zuzana')
        busy = self.person('adam')
        rest = self.person('berta')
        hours = self.person('cyril')
        unqualified = self.person('dana')
        for person in (free, busy, rest, hours):
            person.profile.positions.add(qualified)
        self.shift(free, self.start - timedelta(hours=16))  # Exactly 12 hours of rest and 8 weekly hours
        self.shift(busy, self.start)
        self.shift(rest, self.start - timedelta(hours=15))
        self.shift(hours, self.monday, hours=5)
        self.person('inactive', is_active=False)
        disabled = self.person('disabled')
        Profile.objects.filter(user=disabled).update(is_active=False)
        outside = self.person('outside')
        Profile.objects.filter(user=outside).update(company=Company.objects.create(name='Brno'))

        page = self.client.get('/')
        slot = page.context['shifts'][0]
        self.assertEqual(slot.available_count, 1)
        self.assertEqual([r.pk for r in slot.recipients], [free.pk, busy.pk, rest.pk, hours.pk, unqualified.pk])
        self.assertEqual([r.reason for r in slot.recipients], [
            '', 'Časová kolize', 'Krátký odpočinek mezi směnami', 'Překročení týdenního limitu',
            'Chybí kvalifikace pro pozici',
        ])
        self.assertNotContains(page, 'Interní poznámka adam')
        self.assertContains(page, 'name="target_user"', count=1)
        for person in (busy, rest, hours, unqualified, disabled, outside):
            self.client.post(self.url, {'target_user': person.pk})
        self.assertFalse(ShiftRequest.objects.exists())
        self.client.post(self.url, {'direct_offer': '1', 'target_user': free.pk})
        self.assertEqual(ShiftRequest.objects.get(direct_offer=True).accepted_by, free)

    def test_eligibility_varies_by_shift_and_rechecks_after_schedule_change(self):
        person = self.person('jan')
        later = self.shift(self.owner, self.start + timedelta(days=7))
        self.shift(person, later.start_time)
        first, second = self.client.get('/').context['shifts']
        self.assertEqual((first.available_count, second.available_count), (1, 0))
        self.shift(person, self.start)
        self.client.post(self.url, {'target_user': person.pk})
        self.assertFalse(ShiftRequest.objects.exists())
        page = self.client.get('/')
        self.assertNotContains(page, 'name="target_user"')
        self.assertContains(page, 'Směnu teď nemá kdo převzít.')

    def test_missing_target_never_publishes_direct_offer(self):
        for data in ({'target_user': ''}, {'direct_offer': '1'}):
            self.client.post(self.url, data)
            self.slot.refresh_from_db()
            self.assertEqual(self.slot.status, 'assigned')
        self.client.post(self.url)
        self.slot.refresh_from_db()
        self.assertEqual(self.slot.status, 'offered')

    def test_overnight_shift_counts_both_weeks(self):
        jan = self.person('jan')
        self.slot.start_time = self.monday + timedelta(days=6, hours=22)
        self.slot.end_time = self.slot.start_time + timedelta(hours=4)
        self.slot.save()
        self.shift(jan, self.monday + timedelta(days=8), hours=7)
        self.assertContains(self.client.get('/'), 'Překročení týdenního limitu')
        self.client.post(self.url, {'target_user': jan.pk})
        self.assertFalse(ShiftRequest.objects.exists())

    def test_bulk_check_has_fixed_query_count_and_disambiguates_names(self):
        people = [self.person(f'jan{i}', first_name='Jan', last_name='Novák') for i in range(12)]
        position = Position.objects.create(company=self.company, name='Sklad')
        slots = [self.shift(self.owner, self.start + timedelta(weeks=n)) for n in range(1, 11)]
        for slot in slots:
            slot.position = position
        with self.assertNumQueries(2):
            prepare_recipients(self.company, people, slots)
        self.assertEqual(slots[0].recipients[0].name, 'Jan Novák (jan0)')
        self.assertEqual(slots[-1].recipients[-1].name, 'Jan Novák (jan11)')
