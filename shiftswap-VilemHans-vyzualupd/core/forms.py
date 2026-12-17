from smtplib import SMTPException

from django import forms
from django.contrib.auth import authenticate
from django.contrib.auth.forms import AuthenticationForm, PasswordResetForm
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.template.loader import render_to_string
from django.utils import timezone
from datetime import datetime, time, timedelta, timezone as datetime_timezone
from .access import company_shifts, is_operator
from .models import (
    Position,
    Profile,
    Shift,
    ShiftTemplate,
    MAX_SHIFT_HOURS,
    clamp_shift_end_time,
    get_company_login_name,
)


SHIFT_PERIODS = (('morning', 'Ranní'), ('afternoon', 'Odpolední'), ('night', 'Noční'))


def weekly_preferences(preferences):
    """Expand legacy independent selections when reading a profile."""
    days, periods = preferences.get('days'), preferences.get('periods')
    if not days and not periods:
        return preferences
    slots = [
        f'{day}-{period}'
        for day in (days or range(7))
        for period in (periods or dict(SHIFT_PERIODS))
    ]
    return {**preferences, 'slots': slots}


class ShiftPreferencesForm(forms.Form):
    periods = SHIFT_PERIODS
    slots = forms.MultipleChoiceField(
        label='Směny podle dne', required=False, widget=forms.CheckboxSelectMultiple,
        choices=[
            (f'{day}-{period}', f'{name} – {label}')
            for day, name in ShiftTemplate.WEEKDAY_CHOICES
            for period, label in SHIFT_PERIODS
        ],
    )
    lengths = forms.MultipleChoiceField(
        label='Délka směny', required=False, widget=forms.CheckboxSelectMultiple,
        choices=[(h, f'{h} h') for h in (4, 6, 8, 12)],
    )
    offers = forms.MultipleChoiceField(
        label='Mám zájem i o', required=False, widget=forms.CheckboxSelectMultiple,
        choices=[('urgent', 'Urgentní záskoky do 24 hodin'), ('extra', 'Směny navíc')],
    )

    def weekly_rows(self):
        choices = iter(self['slots'])
        for _, name in ShiftTemplate.WEEKDAY_CHOICES:
            yield name, [next(choices) for _ in SHIFT_PERIODS]

    def clean(self):
        cleaned = super().clean()
        # A tab open before the update may still submit the old checkboxes.
        if any(self.add_prefix(key) in self.data for key in ('days', 'periods')):
            raise ValidationError('Obnovte stránku a vyberte směny v tabulce.')
        return {key: sorted(set(values)) for key, values in cleaned.items() if values}


class EmployeeInvitationForm(PasswordResetForm):
    # The same email address may belong to accounts at multiple companies.
    def __init__(self, employee):
        super().__init__({'email': employee.email})
        self.employee = employee

    def get_users(self, email):
        if self.employee.email == email and self.employee.is_active:
            yield self.employee

    def send_mail(self, subject_template_name, email_template_name, context,
                  from_email, to_email, html_email_template_name=None):
        # PasswordResetForm suppresses delivery errors. Managers need feedback
        # when an invitation fails so they can arrange another reset.
        subject = ''.join(render_to_string(subject_template_name, context).splitlines())
        html = render_to_string(html_email_template_name, context) if html_email_template_name else None
        sent = send_mail(
            subject, render_to_string(email_template_name, context), from_email,
            [to_email], html_message=html, fail_silently=False,
        )
        if sent != 1:
            raise SMTPException('The employee invitation was not accepted.')


class CompanyAuthenticationForm(AuthenticationForm):
    company_code = forms.CharField(
        max_length=40,
        required=False,
        label='Kód firmy',
    )
    username = forms.CharField(
        max_length=150,
        label='Uživatelské jméno',
    )

    @staticmethod
    def resolve_profile(company_code, login_name):
        profiles = Profile.objects.filter(
            company__isnull=False, login_name=login_name,
        ).select_related('user', 'company')
        if company_code:
            return profiles.filter(company__code__iexact=company_code).first()
        matches = list(profiles.order_by('pk')[:2])
        return matches[0] if len(matches) == 1 else None

    def clean(self):
        cleaned_data = self.cleaned_data
        company_code = (cleaned_data.get('company_code') or '').strip()
        login_name = (cleaned_data.get('username') or '').strip()
        password = cleaned_data.get('password')
        if not login_name or not password:
            return cleaned_data

        profile = self.resolve_profile(company_code, login_name)
        if profile:
            user = authenticate(
                self.request,
                username=profile.user.username,
                password=password,
            )
            if user is not None:
                self.confirm_login_allowed(user)
                self.user_cache = user
                self.profile = profile
                return cleaned_data

        # Keep platform administrators with no company profile able to use
        # their existing global account when a company code is not supplied.
        if not profile and not company_code and not Profile.objects.filter(company__isnull=False, login_name=login_name).exists():
            user = authenticate(self.request, username=login_name, password=password)
            profile = getattr(user, 'profile', None)
            if user is not None and is_operator(user) and not (profile and profile.company_id):
                self.confirm_login_allowed(user)
                self.user_cache = user
                self.profile = None
                return cleaned_data

        elif not profile:
            # Unknown or ambiguous names must also perform password hashing.
            User().set_password(password)
        raise ValidationError(
            'Kód firmy, uživatelské jméno nebo heslo není správné.'
        )


class CompanyRegistrationForm(forms.Form):
    company_name = forms.CharField(max_length=100, label='Název firmy')
    username = forms.CharField(
        max_length=150,
        label='Přihlašovací jméno manažera',
        validators=User._meta.get_field('username').validators,
    )
    first_name = forms.CharField(max_length=150, label='Jméno')
    last_name = forms.CharField(max_length=150, label='Příjmení')
    email = forms.EmailField(max_length=254, label='E-mail')
    password1 = forms.CharField(
        label='Heslo',
        strip=False,
        widget=forms.PasswordInput(attrs={'autocomplete': 'new-password'}),
    )
    password2 = forms.CharField(
        label='Heslo znovu',
        strip=False,
        widget=forms.PasswordInput(attrs={'autocomplete': 'new-password'}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        autocomplete = {
            'company_name': 'organization',
            'username': 'username',
            'first_name': 'given-name',
            'last_name': 'family-name',
            'email': 'email',
            'password1': 'new-password',
            'password2': 'new-password',
        }
        for name, field in self.fields.items():
            field.widget.attrs.update({
                'class': 'login-touch-target w-full px-3 py-2 text-sm bg-white dark:bg-slate-800 border border-slate-300 dark:border-slate-700 rounded-md text-slate-900 dark:text-white focus:outline-none focus:ring-2 focus:ring-indigo-500/20 focus:border-indigo-500 transition',
                'autocomplete': autocomplete[name],
            })
        self.fields['username'].widget.attrs.update({'autocapitalize': 'none', 'spellcheck': 'false'})

    def clean_company_name(self):
        return self.cleaned_data['company_name'].strip()

    def clean_username(self):
        return self.cleaned_data['username'].strip()

    def clean_email(self):
        return self.cleaned_data['email'].strip()

    def clean(self):
        cleaned_data = super().clean()
        password1 = cleaned_data.get('password1')
        password2 = cleaned_data.get('password2')
        if password1 and password2 and password1 != password2:
            self.add_error('password2', 'Zadaná hesla se neshodují.')
        if password1 and cleaned_data.get('username'):
            prospective_user = User(
                username=cleaned_data['username'],
                email=cleaned_data.get('email', ''),
                first_name=cleaned_data.get('first_name', ''),
                last_name=cleaned_data.get('last_name', ''),
            )
            try:
                validate_password(password1, user=prospective_user)
            except ValidationError as error:
                self.add_error('password1', error)
        return cleaned_data


def _employee_shifts(user):
    profile = getattr(user, 'profile', None)
    return company_shifts(profile.company if profile else None).filter(user=user)


def has_overlapping_shift(user, start_time, end_time, exclude_shift_id=None):
    qs = _employee_shifts(user).filter(
        start_time__lt=end_time,
        end_time__gt=start_time,
    )
    if exclude_shift_id is not None:
        qs = qs.exclude(id=exclude_shift_id)
    return qs.exists()


def has_rest_violation(user, start_time, end_time, exclude_shift_id=None, minimum_rest_hours=None):
    if minimum_rest_hours is None:
        profile = getattr(user, 'profile', None)
        company = profile.company if profile else None
        minimum_rest_hours = company.minimum_rest_hours if company else 11
    qs = _employee_shifts(user)
    if exclude_shift_id is not None:
        qs = qs.exclude(id=exclude_shift_id)
    rest = timedelta(hours=minimum_rest_hours)
    for shift in qs:
        if end_time <= shift.start_time:
            if shift.start_time - end_time < rest:
                return True
        elif start_time >= shift.end_time:
            if start_time - shift.end_time < rest:
                return True
        else:
            return True
    return False


def get_week_start(value):
    local_value = timezone.localtime(value)
    monday = (local_value - timedelta(days=local_value.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return timezone.make_aware(monday.replace(tzinfo=None), timezone.get_current_timezone())


def elapsed_time(start_time, end_time):
    return end_time.astimezone(datetime_timezone.utc) - start_time.astimezone(datetime_timezone.utc)


def has_shift_length_violation(start_time, end_time):
    return not timedelta(0) < elapsed_time(start_time, end_time) <= timedelta(hours=MAX_SHIFT_HOURS)


def _durations_by_user(shifts, period_start, period_end):
    # Keep exact elapsed durations for limit checks, including across DST.
    intervals = shifts.filter(
        start_time__lt=period_end, end_time__gt=period_start,
    ).values_list('user_id', 'start_time', 'end_time')
    totals = {}
    for user_id, start, end in intervals.iterator():
        duration = elapsed_time(max(start, period_start), min(end, period_end))
        totals[user_id] = totals.get(user_id, timedelta()) + duration
    return totals


def get_team_hours_in_period(company, period_start, period_end):
    totals = _durations_by_user(company_shifts(company), period_start, period_end)
    return {pk: duration / timedelta(hours=1) for pk, duration in totals.items()}


def _duration_in_period(user, period_start, period_end, exclude_shift_id=None, company=None):
    qs = _employee_shifts(user)
    if company is not None:
        qs = qs.filter(company=company)
    if exclude_shift_id:
        qs = qs.exclude(id=exclude_shift_id)
    return _durations_by_user(qs, period_start, period_end).get(user.pk, timedelta())


def get_hours_in_period(user, period_start, period_end, exclude_shift_id=None, company=None):
    duration = _duration_in_period(user, period_start, period_end, exclude_shift_id, company)
    return duration / timedelta(hours=1)


def get_weekly_hours(user, week_start, exclude_shift_id=None):
    return get_hours_in_period(user, week_start, week_start + timedelta(days=7), exclude_shift_id)


def has_weekly_limit_violation(user, start_time, end_time, exclude_shift_id=None):
    profile = getattr(user, 'profile', None)
    company = profile.company if profile else None
    maximum = company.maximum_weekly_hours if company else 40
    week_start = get_week_start(start_time)
    last_week_start = get_week_start(end_time - timedelta(microseconds=1))
    while week_start <= last_week_start:
        week_end = week_start + timedelta(days=7)
        proposed_start = max(start_time, week_start)
        proposed_end = min(end_time, week_end)
        proposed = elapsed_time(proposed_start, proposed_end)
        existing = _duration_in_period(user, week_start, week_end, exclude_shift_id)
        if existing + proposed > timedelta(hours=maximum):
            return True
        week_start = week_end
    return False


def _set_schedule_choices(form, profile):
    if not profile or profile.role != 'manager' or not profile.is_active or not profile.company_id:
        form.fields['position'].queryset = Position.objects.none()
        return
    form.fields['employee_id'].queryset = User.objects.filter(
        profile__company=profile.company,
        profile__is_active=True,
        is_active=True,
    ).order_by('profile__login_name')
    form.fields['position'].queryset = Position.objects.filter(company=profile.company)


class ShiftTemplateForm(forms.Form):
    name = forms.CharField(max_length=100, label='Název šablony')
    employee_id = forms.ModelChoiceField(queryset=User.objects.none(), label='Zaměstnanec')
    weekdays = forms.TypedMultipleChoiceField(
        choices=ShiftTemplate.WEEKDAY_CHOICES,
        coerce=int,
        label='Dny v týdnu',
        widget=forms.CheckboxSelectMultiple,
    )
    start_time = forms.TimeField(
        label='Začátek',
        required=False,
        input_formats=['%H:%M'],
        error_messages={'invalid': 'Vyberte čas začátku v 24hodinovém formátu.'},
        widget=forms.HiddenInput,
    )
    end_time = forms.TimeField(
        label='Konec',
        required=False,
        input_formats=['%H:%M'],
        error_messages={'invalid': 'Vyberte čas konce v 24hodinovém formátu.'},
        widget=forms.HiddenInput,
    )
    position = forms.ModelChoiceField(queryset=Position.objects.none(), required=False, label='Pozice')
    note = forms.CharField(max_length=255, required=False, label='Poznámka')

    def __init__(self, *args, manager_profile=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.manager_profile = manager_profile
        self.fields['name'].widget.attrs['placeholder'] = 'Např. Ranní směna'
        self.fields['employee_id'].empty_label = 'Vyberte zaměstnance'
        self.fields['position'].empty_label = 'Bez pozice'
        for field in self.fields.values():
            field.widget.attrs.update({
                'class': (
                    'accent-indigo-600'
                    if isinstance(field.widget, forms.CheckboxSelectMultiple)
                    else 'w-full px-2 py-1.5 border rounded dark:bg-slate-800'
                ),
            })
        _set_schedule_choices(self, manager_profile)

    def clean_name(self):
        return self.cleaned_data['name'].strip()

    def clean_note(self):
        return self.cleaned_data.get('note', '').strip()

    def clean_weekdays(self):
        return sorted(set(self.cleaned_data['weekdays']))

    def clean(self):
        cleaned_data = super().clean()
        start_time = cleaned_data.get('start_time')
        end_time = cleaned_data.get('end_time')
        employee = cleaned_data.get('employee_id')
        position = cleaned_data.get('position')
        company = self.manager_profile.company if self.manager_profile else None
        if not start_time:
            self.add_error('start_time', 'Vyberte čas začátku.')
        if not end_time:
            self.add_error('end_time', 'Vyberte čas konce.')
        if start_time and end_time:
            duration = (datetime.combine(timezone.localdate(), end_time) - datetime.combine(timezone.localdate(), start_time))
            if duration.total_seconds() <= 0:
                duration += timedelta(days=1)
            if duration > timedelta(hours=MAX_SHIFT_HOURS):
                max_end = datetime.combine(timezone.localdate(), start_time) + timedelta(hours=MAX_SHIFT_HOURS)
                cleaned_data['end_time'] = max_end.time()
        if position and company and position.company_id != company.id:
            self.add_error('position', 'Vybraná pozice nepatří do této provozovny.')
        if position and employee and not employee.profile.positions.filter(id=position.id).exists():
            self.add_error('position', f'{get_company_login_name(employee)} nemá kvalifikaci pro tuto pozici.')
        if employee and (not employee.is_active or not employee.profile.is_active):
            self.add_error('employee_id', 'Zaměstnanec nemá aktivní účet.')
        return cleaned_data


class ShiftCreateForm(forms.ModelForm):
    employee_id = forms.ModelChoiceField(
        queryset=User.objects.none(),
        label="Zaměstnanec",
        error_messages={
            'required': "Vyberte zaměstnance.",
            'invalid_choice': "Nelze přiřadit směnu zaměstnanci z jiné provozovny nebo neexistujícímu uživateli.",
        },
    )

    class Meta:
        model = Shift
        fields = ['start_time', 'end_time', 'note', 'position']
        error_messages = {
            'start_time': {
                'required': "Vyplňte začátek směny.",
                'invalid': "Neplatný formát data nebo času začátku směny.",
            },
            'end_time': {
                'required': "Vyplňte konec směny.",
                'invalid': "Neplatný formát data nebo času konce směny.",
            },
        }

    def __init__(self, *args, manager_profile=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.manager_profile = manager_profile
        self.cleaned_company = None

        _set_schedule_choices(self, manager_profile)

        dt_formats = ['%d.%m.%Y %H:%M', '%Y-%m-%dT%H:%M', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M']
        self.fields['start_time'].input_formats = dt_formats
        self.fields['end_time'].input_formats = dt_formats

    def clean_note(self):
        return (self.cleaned_data.get('note') or '').strip()

    def clean(self):
        cleaned_data = super().clean()
        target_user = cleaned_data.get('employee_id')
        start_dt = cleaned_data.get('start_time')
        end_dt = cleaned_data.get('end_time')

        if not (target_user and start_dt and end_dt):
            return cleaned_data

        if not (1 < start_dt.year < 9999 and 1 < end_dt.year < 9999):
            raise ValidationError("Zadejte platné datum směny.")
        if end_dt <= start_dt:
            raise ValidationError("Konec směny musí být až po jejím začátku.")

        end_dt = clamp_shift_end_time(start_dt, end_dt)
        cleaned_data['end_time'] = end_dt
        if has_overlapping_shift(target_user, start_dt, end_dt):
            raise ValidationError(f"Zaměstnanec {get_company_login_name(target_user)} již má v tomto čase jinou směnu.")
        if has_rest_violation(target_user, start_dt, end_dt):
            raise ValidationError(f"Zaměstnanec {get_company_login_name(target_user)} by mezi směnami neměl dostatečný odpočinek.")
        if has_weekly_limit_violation(target_user, start_dt, end_dt):
            raise ValidationError(f"Zaměstnanec {get_company_login_name(target_user)} by překročil maximální týdenní dotace.")
        target_profile = getattr(target_user, 'profile', None)
        company = self.manager_profile.company if self.manager_profile else None
        if not company:
            raise ValidationError("Není definována žádná provozovna pro přiřazení směny.")
        if not target_profile or not target_profile.is_active or not target_user.is_active:
            raise ValidationError(f"Zaměstnanec {get_company_login_name(target_user)} má deaktivovaný účet.")
        position = cleaned_data.get('position')
        if position and position.company_id != company.id:
            raise ValidationError("Vybraná pozice nepatří do této provozovny.")
        if position and (not target_profile or not target_profile.positions.filter(id=position.id).exists()):
            raise ValidationError(f"Zaměstnanec {get_company_login_name(target_user)} nemá kvalifikaci pro tuto pozici.")

        self.cleaned_company = company
        return cleaned_data

    def save(self, commit=True):
        shift = super().save(commit=False)
        shift.user = self.cleaned_data['employee_id']
        shift.company = self.cleaned_company
        shift.status = 'assigned'
        if commit:
            shift.save()
        return shift
