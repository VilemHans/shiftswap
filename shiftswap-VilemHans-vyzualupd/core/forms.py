from django import forms
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.utils import timezone
from datetime import timedelta
from .models import Company, Position, Shift


def has_overlapping_shift(user, start_time, end_time, exclude_shift_id=None):
    qs = Shift.objects.filter(
        user=user,
        start_time__lt=end_time,
        end_time__gt=start_time,
    )
    if exclude_shift_id is not None:
        qs = qs.exclude(id=exclude_shift_id)
    return qs.exists()


def has_rest_violation(user, start_time, end_time, exclude_shift_id=None, minimum_rest_hours=None):
    if minimum_rest_hours is None:
        profile = getattr(user, 'profile', None)
        company = profile.company if profile and profile.company else Company.objects.first()
        minimum_rest_hours = company.minimum_rest_hours if company else 11
    qs = Shift.objects.filter(user=user)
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


def get_weekly_hours(user, week_start, exclude_shift_id=None):
    week_end = week_start + timedelta(days=7)
    qs = Shift.objects.filter(user=user, start_time__gte=week_start, start_time__lt=week_end)
    if exclude_shift_id:
        qs = qs.exclude(id=exclude_shift_id)
    return sum((shift.end_time - shift.start_time).total_seconds() / 3600 for shift in qs)


def has_weekly_limit_violation(user, start_time, end_time, exclude_shift_id=None):
    profile = getattr(user, 'profile', None)
    company = profile.company if profile and profile.company else Company.objects.first()
    maximum = company.maximum_weekly_hours if company else 40
    week_start = (timezone.localtime(start_time) - timedelta(days=timezone.localtime(start_time).weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    week_start = timezone.make_aware(week_start.replace(tzinfo=None), timezone.get_current_timezone())
    existing = get_weekly_hours(user, week_start, exclude_shift_id)
    proposed = (end_time - start_time).total_seconds() / 3600
    return existing + proposed > maximum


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

        if manager_profile and manager_profile.company:
            self.fields['employee_id'].queryset = User.objects.filter(
                profile__company=manager_profile.company,
                profile__is_active=True,
                is_active=True,
            ).order_by('username')
            self.fields['position'].queryset = Position.objects.filter(company=manager_profile.company)
        else:
            self.fields['employee_id'].queryset = User.objects.filter(
                profile__is_active=True,
                is_active=True,
            ).order_by('username')
            self.fields['position'].queryset = Position.objects.all()

        dt_formats = ['%Y-%m-%dT%H:%M', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M']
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

        if end_dt <= start_dt:
            raise ValidationError("Konec směny musí být až po jejím začátku.")

        if has_overlapping_shift(target_user, start_dt, end_dt):
            raise ValidationError(f"Zaměstnanec {target_user.username} již má v tomto čase jinou směnu.")
        if has_rest_violation(target_user, start_dt, end_dt):
            raise ValidationError(f"Zaměstnanec {target_user.username} by mezi směnami neměl dostatečný odpočinek.")
        if has_weekly_limit_violation(target_user, start_dt, end_dt):
            raise ValidationError(f"Zaměstnanec {target_user.username} by překročil maximální týdenní dotace.")

        target_profile = getattr(target_user, 'profile', None)
        manager_company = self.manager_profile.company if self.manager_profile else None
        company = manager_company or (target_profile.company if target_profile else None) or Company.objects.first()
        if not company:
            raise ValidationError("Není definována žádná provozovna pro přiřazení směny.")
        if not target_profile or not target_profile.is_active or not target_user.is_active:
            raise ValidationError(f"Zaměstnanec {target_user.username} má deaktivovaný účet.")
        position = cleaned_data.get('position')
        if position and position.company_id != company.id:
            raise ValidationError("Vybraná pozice nepatří do této provozovny.")
        if position and (not target_profile or not target_profile.positions.filter(id=position.id).exists()):
            raise ValidationError(f"Zaměstnanec {target_user.username} nemá kvalifikaci pro tuto pozici.")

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
