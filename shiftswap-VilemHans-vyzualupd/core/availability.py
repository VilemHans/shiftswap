"""Shared eligibility checks for the market, direct offers and final handover."""
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import timedelta, timezone
from enum import Enum

from django.db.models import Q
from django.utils.timezone import localtime, now

from .access import company_shifts
from .exchange import URGENT_WINDOW
from .forms import elapsed_time, get_week_start, has_shift_length_violation, weekly_preferences
from .models import Profile, ShiftTemplate, get_company_login_name


class Conflict(Enum):
    LENGTH = ("Délka směny nesmí přesáhnout 12 hodin.", "Příliš dlouhá směna")
    OVERLAP = ("Časová kolize s již naplánovanou směnou.", "Časová kolize")
    REST = ("Směna porušuje minimální dobu odpočinku.", "Krátký odpočinek mezi směnami")
    HOURS = ("Směna by překročila maximální týdenní dotaci.", "Překročení týdenního limitu")
    POSITION = ("Nemáte kvalifikaci pro tuto pracovní pozici.", "Chybí kvalifikace pro pozici")

    def __init__(self, message, label):
        self.message = message
        self.label = label


def _hours(start, end):
    return elapsed_time(start, end) / timedelta(hours=1)


def _weeks(shift):
    week = get_week_start(shift.start_time)
    while week < shift.end_time:
        yield week
        week += timedelta(days=7)


class Availability:
    """Load only relevant time ranges and qualifications, once for the group."""

    def __init__(self, company, people, shifts):
        self.rest = timedelta(hours=company.minimum_rest_hours)
        self.maximum_hours = company.maximum_weekly_hours
        self.positions = defaultdict(set)
        self.schedules = defaultdict(list)
        if not shifts or not people:
            return

        ids = [person.pk for person in people]
        positions = {s.position_id for s in shifts if s.position_id}
        if positions:
            qualifications = Profile.objects.filter(
                company=company, user_id__in=ids, positions__company=company, positions__pk__in=positions,
            ).values_list('user_id', 'positions__pk')
            for person_id, position_id in qualifications:
                self.positions[person_id].add(position_id)

        weeks = sorted({week for shift in shifts for week in _weeks(shift)})
        if not weeks:
            return
        # The team picker has at most ten shifts per page, sometimes months
        # apart. Keep its query bounded. The market may span many more weeks.
        ranges = [(weeks[0], weeks[-1])] if len(ids) == 1 else [(week, week) for week in weeks]
        window = Q()
        for first, last in ranges:
            window |= Q(
                start_time__lt=(last + timedelta(days=7)).astimezone(timezone.utc) + self.rest,
                end_time__gt=first.astimezone(timezone.utc) - self.rest,
            )
        schedule = company_shifts(company).filter(window, user_id__in=ids).values_list(
            'user_id', 'pk', 'start_time', 'end_time',
        )
        for person_id, pk, start, end in schedule:
            self.schedules[person_id].append((pk, start, end))

    def planned_hours(self, user, shift):
        # A Sunday night shift may affect two different work weeks.
        return sum(
            _hours(max(a, week), min(b, week + timedelta(days=7)))
            for week in _weeks(shift)
            for _, a, b in self.schedules[user.pk]
            if a < week + timedelta(days=7) and b > week
        )

    def conflict(self, user, shift, offered_shift=None):
        start, end = shift.start_time, shift.end_time
        if has_shift_length_violation(start, end):
            return Conflict.LENGTH

        schedule = self.schedules[user.pk]
        if offered_shift:
            schedule = [row for row in schedule if row[0] != offered_shift.pk]
        if any(a < end and b > start for _, a, b in schedule):
            return Conflict.OVERLAP
        # No overlaps remain, so only check the gap to the nearer boundary.
        for _, a, b in schedule:
            gap = a - end if a >= end else start - b
            if gap < self.rest:
                return Conflict.REST

        for week in _weeks(shift):
            until = week + timedelta(days=7)
            previous = sum((
                elapsed_time(max(a, week), min(b, until))
                for _, a, b in schedule if a < until and b > week
            ), timedelta())
            proposed = elapsed_time(max(start, week), min(end, until))
            if previous + proposed > timedelta(hours=self.maximum_hours):
                return Conflict.HOURS
        if shift.position_id and shift.position_id not in self.positions[user.pk]:
            return Conflict.POSITION
        return None

    def error(self, user, shift, offered_shift=None):
        reason = self.conflict(user, shift, offered_shift)
        return reason.message if reason else None

    def resolving_counters(self, user, shift, choices):
        # Only shifts in the affected weeks or rest window can remove a conflict.
        weeks = list(_weeks(shift))
        if not weeks:
            return []
        start = weeks[0].astimezone(timezone.utc) - self.rest
        end = (weeks[-1] + timedelta(days=7)).astimezone(timezone.utc) + self.rest
        return [
            counter for counter in choices
            if counter.end_time > start and counter.start_time < end
            and not has_shift_length_violation(counter.start_time, counter.end_time)
            and not self.conflict(user, shift, counter)
        ]


@dataclass(frozen=True)
class Recipient:
    pk: int
    name: str
    reason: str
    recommended: bool = False
    matches: tuple[str, ...] = ()


def _preference_options(shift, urgent_until):
    start = localtime(shift.start_time)
    if 5 <= start.hour < 12:
        period, label = 'morning', 'Ranní směna'
    elif 12 <= start.hour < 20:
        period, label = 'afternoon', 'Odpolední směna'
    else:
        period, label = 'night', 'Noční směna'
    # Count both day and period only when the exact combination was selected.
    slot = f'{start.weekday()}-{period}'
    yield 'slots', slot, label
    yield 'slots', slot, ShiftTemplate.WEEKDAY_CHOICES[start.weekday()][1]
    hours = _hours(shift.start_time, shift.end_time)
    if hours.is_integer():
        yield 'lengths', str(int(hours)), f'{int(hours)} h'
    if shift.start_time <= urgent_until:
        yield 'offers', 'urgent', 'Urgentní záskok'
    yield 'offers', 'extra', 'Zájem o směny navíc'


def prepare_recipients(company, colleagues, shifts):
    if not shifts:
        return
    checks = Availability(company, colleagues, shifts)
    labels = {u.pk: u.get_full_name() or get_company_login_name(u) for u in colleagues}
    preferences = {u.pk: weekly_preferences(u.profile.shift_preferences) for u in colleagues}
    counts = Counter(name.casefold() for name in labels.values())
    for person in colleagues:
        if counts[labels[person.pk].casefold()] > 1:
            labels[person.pk] += f" ({get_company_login_name(person)})"

    urgent_until = now() + URGENT_WINDOW
    for shift in shifts:
        options = list(_preference_options(shift, urgent_until))
        available, unavailable = [], []
        for person in colleagues:
            conflict = checks.conflict(person, shift)
            if conflict:
                unavailable.append(Recipient(person.pk, labels[person.pk], conflict.label))
            else:
                matches = tuple(
                    label for field, value, label in options if value in preferences[person.pk].get(field, ())
                )
                rank = (-len(matches), checks.planned_hours(person, shift))
                available.append((rank, person.pk, matches))

        # Stable sort preserves alphabetical order within tied groups.
        available.sort(key=lambda row: row[0])
        best = available[0][0] if available else None
        # A match is useful even for a single recipient. Hours alone only
        # distinguish people if at least one peer has more hours booked.
        shift.hours_decide = any(rank[0] == best[0] and rank[1] > best[1] for rank, _, _ in available)
        if shift.hours_decide:
            weeks = list(_weeks(shift))
            shift.ranking_start = weeks[0]
            shift.ranking_end = weeks[-1] + timedelta(days=6)
        shift.recipients = [
            Recipient(pk, labels[pk], '', rank == best and (bool(matches) or shift.hours_decide), matches)
            for rank, pk, matches in available
        ] + unavailable
        shift.recommendation_count = sum(person.recommended for person in shift.recipients)
        shift.available_count = len(available)
