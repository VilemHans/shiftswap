from datetime import timedelta, timezone as datetime_timezone
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.contrib.auth.models import User
from django.contrib.auth.signals import user_logged_in
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.utils import timezone
from django.utils.crypto import get_random_string
from django.utils.text import slugify

MAX_SHIFT_HOURS = 12


def clamp_shift_end_time(start_time, end_time):
    if not start_time or not end_time or end_time <= start_time:
        return end_time
    elapsed = end_time.astimezone(datetime_timezone.utc) - start_time.astimezone(datetime_timezone.utc)
    if elapsed <= timedelta(hours=MAX_SHIFT_HOURS):
        return end_time
    maximum_end_utc = start_time.astimezone(datetime_timezone.utc) + timedelta(hours=MAX_SHIFT_HOURS)
    return maximum_end_utc.astimezone(end_time.tzinfo)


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
    muted_notifications = models.JSONField(default=list, blank=True)
    shift_preferences = models.JSONField(default=dict, blank=True, editable=False)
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
    reminder_sent_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        indexes = [
            models.Index(fields=['status', 'start_time'], name='shift_status_start_idx'),
            models.Index(fields=['user', 'start_time', 'end_time'], name='shift_user_times_idx'),
        ]

    def clean(self):
        super().clean()
        self.end_time = clamp_shift_end_time(self.start_time, self.end_time)

    def save(self, *args, **kwargs):
        original_end_time = self.end_time
        self.end_time = clamp_shift_end_time(self.start_time, self.end_time)
        if self.end_time != original_end_time and kwargs.get('update_fields') is not None:
            kwargs['update_fields'] = set(kwargs['update_fields']) | {'end_time'}
        super().save(*args, **kwargs)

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

    @property
    def exchange_deadline(self):
        if self.offered_shift_id:
            return min(self.shift.start_time, self.offered_shift.start_time)
        return self.shift.start_time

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
    shift_request = models.ForeignKey(ShiftRequest, null=True, blank=True, on_delete=models.SET_NULL)
    shift = models.ForeignKey(Shift, null=True, blank=True, on_delete=models.SET_NULL)
    reminder_stage = models.CharField(max_length=16, blank=True, default='')
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'shift_request', 'reminder_stage'],
                condition=~models.Q(reminder_stage=''),
                name='one_reminder_per_decision',
            )
        ]


class ShiftTemplate(models.Model):
    WEEKDAY_CHOICES = (
        (0, 'Pondělí'),
        (1, 'Úterý'),
        (2, 'Středa'),
        (3, 'Čtvrtek'),
        (4, 'Pátek'),
        (5, 'Sobota'),
        (6, 'Neděle'),
    )

    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name='shift_templates')
    employee = models.ForeignKey(User, on_delete=models.CASCADE, related_name='shift_templates')
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_shift_templates',
    )
    name = models.CharField(max_length=100)
    weekdays = models.JSONField(default=list)
    start_time = models.TimeField()
    end_time = models.TimeField()
    note = models.CharField(max_length=255, blank=True)
    position = models.ForeignKey(Position, on_delete=models.SET_NULL, null=True, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['start_time', 'name']
        constraints = [
            models.UniqueConstraint(fields=['company', 'name'], name='unique_company_shift_template_name'),
        ]

    def get_weekdays_display(self):
        labels = dict(self.WEEKDAY_CHOICES)
        return ', '.join(labels.get(int(day), '') for day in self.weekdays if int(day) in labels)

    def __str__(self):
        return self.name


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
        ('deleted', 'Směna smazána manažerem'),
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


@receiver(user_logged_in)
def start_activity_timer(sender, request, **kwargs):
    if request is not None:
        request.session['last_activity'] = timezone.now().timestamp()


class AccountSecurity(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, primary_key=True)
    session_version = models.PositiveBigIntegerField(default=0)
    encrypted_totp = models.TextField(blank=True)
    last_step = models.BigIntegerField(default=-1)
    recovery_hashes = models.JSONField(default=list)


class AuthLimit(models.Model):
    key = models.CharField(max_length=64, primary_key=True)
    attempts = models.PositiveIntegerField(default=0)
    blocked_until = models.DateTimeField(null=True)
    expires_at = models.DateTimeField(db_index=True)
    alerted = models.BooleanField(default=False)


class SecurityEvent(models.Model):
    class Kind(models.TextChoices):
        LOGIN = 'login', 'Úspěšné přihlášení'
        PASSWORD_FAILED = 'password_failed', 'Neúspěšné přihlášení'
        FACTOR_FAILED = 'factor_failed', 'Chybný ověřovací kód'
        PASSWORD_LIMIT = 'password_limit', 'Přihlášení dočasně zablokováno'
        FACTOR_LIMIT = 'factor_limit', 'Ověřování dočasně zablokováno'
        SOURCE_LIMIT = 'source_limit', 'Limit pokusů z jedné adresy'
        FACTOR_SETUP = 'factor_setup', 'Nastavení dvoufázového ověření'
        RECOVERY = 'recovery', 'Použit záložní kód'
        LOGOUT_ALL = 'logout_all', 'Odhlášení ze všech zařízení'
        PASSWORD_CHANGED = 'password_changed', 'Změna hesla'
        PASSWORD_RESET = 'password_reset', 'Nastavení hesla přes e-mail'
        EMAIL_CHANGED = 'email_changed', 'Změna e-mailu'
        CREATED = 'created', 'Vytvoření účtu'
        ENABLED = 'enabled', 'Aktivace účtu'
        DISABLED = 'disabled', 'Deaktivace účtu'
        MANAGER = 'manager', 'Přidělena role manažera'
        EMPLOYEE = 'employee', 'Přidělena role zaměstnance'
        POSITIONS = 'positions', 'Změna pracovních pozic'
        PERMISSIONS = 'permissions', 'Změna oprávnění v administraci'
        MEMBERSHIP = 'membership', 'Změna příslušnosti k firmě'

    ALERTS = (Kind.PASSWORD_LIMIT, Kind.FACTOR_LIMIT, Kind.SOURCE_LIMIT, Kind.RECOVERY)
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Čas')
    kind = models.CharField(max_length=32, choices=Kind.choices, verbose_name='Událost')
    company = models.ForeignKey(Company, null=True, on_delete=models.SET_NULL, verbose_name='Firma')
    # Snapshot identifiers and display names. Never resolve a historical account
    # through its current company or attach unverified login form values.
    account_id = models.PositiveBigIntegerField(null=True, verbose_name='ID účtu')
    account_label = models.CharField(max_length=150, blank=True, verbose_name='Účet')
    actor_id = models.PositiveBigIntegerField(null=True, verbose_name='ID správce')
    actor_label = models.CharField(max_length=150, blank=True, verbose_name='Provedl')

    class Meta:
        ordering = ['-created_at', '-pk']
        verbose_name = 'Bezpečnostní událost'
        verbose_name_plural = 'Bezpečnostní události'
        indexes = [
            models.Index(fields=['company', '-created_at', '-id'], name='security_company_time'),
            models.Index(fields=['account_id', '-created_at', '-id'], name='security_account_time'),
        ]

    @property
    def alert(self):
        return self.kind in self.ALERTS

    def __str__(self):
        return self.get_kind_display()
