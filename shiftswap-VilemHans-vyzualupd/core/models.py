from datetime import timedelta, timezone as datetime_timezone
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.contrib.auth.models import User
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.utils import timezone
from django.utils.crypto import get_random_string
from django.utils.text import slugify

# Model pro firmu / provozovnu
class Company(models.Model):
    name = models.CharField(max_length=100, verbose_name="Název provozovny")
    code = models.SlugField(max_length=40, unique=True, blank=True, verbose_name="Kód firmy")
    created_at = models.DateTimeField(auto_now_add=True)
    manager_approval_required = models.BooleanField(default=False, verbose_name="Vyžadovat finální schválení manažera")
    minimum_rest_hours = models.PositiveIntegerField(default=11, verbose_name="Minimální odpočinek (hodiny)")
    maximum_weekly_hours = models.PositiveIntegerField(default=40, verbose_name="Maximální týdenní dotace (hodiny)")

    def save(self, *args, **kwargs):
        if not self.code:
            base = slugify(self.name)[:24] or 'firma'
            while True:
                suffix = get_random_string(5, allowed_chars='abcdefghjkmnpqrstuvwxyz23456789')
                code = f'{base}-{suffix}'
                if not Company.objects.filter(code=code).exclude(pk=self.pk).exists():
                    self.code = code
                    break
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name

# Rozšíření profilu uživatele o firmu a roli
class Profile(models.Model):
    ROLE_CHOICES = (
        ('manager', 'Manažer'),
        ('employee', 'Zaměstnanec'),
    )
    user = models.OneToOneField(User, on_delete=models.CASCADE)
    company = models.ForeignKey(Company, on_delete=models.SET_NULL, null=True, blank=True)
    login_name = models.CharField(max_length=150, blank=True, verbose_name="Přihlašovací jméno v rámci firmy")
    role = models.CharField(max_length=10, choices=ROLE_CHOICES, default='employee')
    is_active = models.BooleanField(default=True, verbose_name="Aktivní účet")
    positions = models.ManyToManyField('Position', blank=True, related_name='employees', verbose_name="Pracovní pozice")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['company', 'login_name'],
                condition=Q(company__isnull=False),
                name='unique_company_login_name',
            ),
        ]

    def save(self, *args, **kwargs):
        if not self.login_name and self.user_id:
            self.login_name = User.objects.filter(pk=self.user_id).values_list('username', flat=True).first() or ''
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{get_company_login_name(self.user)} ({self.get_role_display()})"


def get_company_login_name(user):
    try:
        profile = user.profile
    except (AttributeError, Profile.DoesNotExist):
        profile = None
    return profile.login_name if profile and profile.login_name else user.username


class Position(models.Model):
    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name='positions')
    name = models.CharField(max_length=100)

    class Meta:
        ordering = ['name']
        unique_together = ('company', 'name')

    def __str__(self):
        return self.name
# Model pro Směnu
class Shift(models.Model):
    STATUS_CHOICES = (
        ('assigned', 'Přiřazeno'),
        ('offered', 'Nabídnuto k výměně'),
    )
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='shifts')
    company = models.ForeignKey(Company, on_delete=models.CASCADE)
    start_time = models.DateTimeField(verbose_name="Začátek směny")
    end_time = models.DateTimeField(verbose_name="Konec směny")
    note = models.TextField(blank=True, verbose_name="Poznámka")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='assigned')
    position = models.ForeignKey(Position, on_delete=models.SET_NULL, null=True, blank=True, related_name='shifts')

    def clean(self):
        super().clean()
        if self.start_time and self.end_time and self.end_time > self.start_time:
            elapsed = self.end_time.astimezone(datetime_timezone.utc) - self.start_time.astimezone(datetime_timezone.utc)
            if elapsed > timedelta(hours=12):
                raise ValidationError({'end_time': "Délka směny nesmí přesáhnout 12 hodin."})

    @property
    def time_range(self):
        start = timezone.localtime(self.start_time)
        end = timezone.localtime(self.end_time)
        start_label = start.strftime('%d.%m.%Y %H:%M')
        end_label = end.strftime('%d.%m.%Y %H:%M') if start.date() != end.date() else end.strftime('%H:%M')
        return f"{start_label} – {end_label}"

    def __str__(self):
        return f"Směna: {get_company_login_name(self.user)} ({self.start_time.strftime('%d.%m. %H:%M')})"

# Model pro Žádost o výměnu
class ShiftRequest(models.Model):
    STATUS_CHOICES = (
        ('cancelled', '\u005Aru\u0161eno'),
        ('pending', 'Čeká na schválení manažerem'),
        ('approved', 'Schváleno'),
        ('rejected', 'Zamítnuto'),
    )
    shift = models.ForeignKey(Shift, on_delete=models.SET_NULL, null=True, blank=True)
    shift_summary = models.CharField(max_length=255, blank=True)
    offered_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='offered_requests')
    accepted_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='accepted_requests')
    offered_shift = models.ForeignKey(
        Shift,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='counter_requests',
    )
    direct_offer = models.BooleanField(default=False)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    owner_approved = models.BooleanField(default=False)
    recipient_approved = models.BooleanField(default=False)
    manager_approved = models.BooleanField(default=False)
    owner_approved_at = models.DateTimeField(null=True, blank=True)
    manager_approved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['shift', 'accepted_by'],
                condition=models.Q(status='pending'),
                name='unique_pending_shift_request',
            )
        ]

    def __str__(self):
        shift_label = self.shift if self.shift_id else (self.shift_summary or 'smazaná směna')
        return f"Žádost o výměnu: {shift_label} -> pro {get_company_login_name(self.accepted_by)}"


    def save(self, *args, **kwargs):
        if not self.shift_summary and self.shift_id:
            note = f" ({self.shift.note})" if self.shift.note else ''
            self.shift_summary = f"{self.shift.time_range}{note}"[:255]
        super().save(*args, **kwargs)


class Notification(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notifications')
    title = models.CharField(max_length=150)
    message = models.TextField()
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


# Auditní log výměn a změn směn pro admina / manažera
class ShiftSwapLog(models.Model):
    ACTION_CHOICES = (
        ('approved', 'Výměna schválena'),
        ('rejected', 'Žádost zamítnuta'),
        ('cancelled_request', 'Žádost zrušena po potvrzení'),
        ('offered', 'Nabídnuto na burzu'),
        ('cancelled_offer', 'Nabídka stažena'),
        ('created', 'Směna vytvořena manažerem'),
        ('edited', 'Směna upravena manažerem'),
    )
    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name='swap_logs')
    shift = models.ForeignKey(Shift, on_delete=models.SET_NULL, null=True, blank=True, related_name='logs')
    action = models.CharField(max_length=20, choices=ACTION_CHOICES, default='approved')
    from_user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='logs_from')
    to_user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='logs_to')
    performed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='logs_performed')
    shift_summary = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = "Záznam výměny směny"
        verbose_name_plural = "Log výměn směn"

    def __str__(self):
        from_name = get_company_login_name(self.from_user) if self.from_user else "—"
        to_name = get_company_login_name(self.to_user) if self.to_user else "—"
        return f"[{self.created_at.strftime('%d.%m.%Y %H:%M')}] {self.get_action_display()}: {from_name} -> {to_name}"


@receiver(pre_delete, sender=Shift)
def close_pending_requests_before_shift_delete(sender, instance, **kwargs):
    ShiftRequest.objects.filter(
        Q(shift=instance) | Q(offered_shift=instance),
        status='pending',
    ).update(status='cancelled')
