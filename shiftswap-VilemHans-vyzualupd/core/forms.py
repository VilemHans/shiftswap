from django import forms
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from .models import Company, Shift


def has_overlapping_shift(user, start_time, end_time, exclude_shift_id=None):
    qs = Shift.objects.filter(
        user=user,
        start_time__lt=end_time,
        end_time__gt=start_time,
    )
    if exclude_shift_id is not None:
        qs = qs.exclude(id=exclude_shift_id)
    return qs.exists()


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
        fields = ['start_time', 'end_time', 'note']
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
                profile__company=manager_profile.company
            ).order_by('username')
        else:
            self.fields['employee_id'].queryset = User.objects.all().order_by('username')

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

        target_profile = getattr(target_user, 'profile', None)
        manager_company = self.manager_profile.company if self.manager_profile else None
        company = manager_company or (target_profile.company if target_profile else None) or Company.objects.first()
        if not company:
            raise ValidationError("Není definována žádná provozovna pro přiřazení směny.")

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
