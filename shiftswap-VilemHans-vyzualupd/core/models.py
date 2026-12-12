from datetime import timedelta, timezone as datetime_timezone
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.contrib.auth.models import User
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.utils import timezone

# Model pro firmu / provozovnu
class Company(models.Model):
    name = models.CharField(max_length=100, verbose_name="Název provozovny")
    created_at = models.DateTimeField(auto_now_add=True)
    manager_approval_required = models.BooleanField(default=False, verbose_name="Vyžadovat finální schválení manažera")
    minimum_rest_hours = models.PositiveIntegerField(default=11, verbose_name="Minimální odpočinek (hodiny)")
    maximum_weekly_hours = models.PositiveIntegerField(default=40, verbose_name="Maximální týdenní dotace (hodiny)")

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
    role = models.CharField(max_length=10, choices=ROLE_CHOICES, default='employee')
    is_active = models.BooleanField(default=True, verbose_name="Aktivní účet")
    positions = models.ManyToManyField('Position', blank=True, related_name='employees', verbose_name="Pracovní pozice")

    def __str__(self):
        return f"{self.user.username} ({self.get_role_display()})"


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
        return f"Směna: {self.user.username} ({self.start_time.strftime('%d.%m. %H:%M')})"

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
        return f"Žádost o výměnu: {shift_label} -> pro {self.accepted_by.username}"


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
        from_name = self.from_user.username if self.from_user else "—"
        to_name = self.to_user.username if self.to_user else "—"
        return f"[{self.created_at.strftime('%d.%m.%Y %H:%M')}] {self.get_action_display()}: {from_name} -> {to_name}"


@receiver(pre_delete, sender=Shift)
def close_pending_requests_before_shift_delete(sender, instance, **kwargs):
    ShiftRequest.objects.filter(
        Q(shift=instance) | Q(offered_shift=instance),
        status='pending',
    ).update(status='cancelled')
