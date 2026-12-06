from django.db import models
from django.contrib.auth.models import User

# Model pro firmu / provozovnu
class Company(models.Model):
    name = models.CharField(max_length=100, verbose_name="Název provozovny")
    created_at = models.DateTimeField(auto_now_add=True)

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

    def __str__(self):
        return f"{self.user.username} ({self.get_role_display()})"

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

    def __str__(self):
        return f"Směna: {self.user.username} ({self.start_time.strftime('%d.%m. %H:%M')})"

# Model pro Žádost o výměnu
class ShiftRequest(models.Model):
    STATUS_CHOICES = (
        ('pending', 'Čeká na schválení manažerem'),
        ('approved', 'Schváleno'),
        ('rejected', 'Zamítnuto'),
    )
    shift = models.ForeignKey(Shift, on_delete=models.CASCADE)
    offered_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='offered_requests')
    accepted_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='accepted_requests')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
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
        return f"Žádost o výměnu: {self.shift} -> pro {self.accepted_by.username}"


# Auditní log výměn a změn směn pro admina / manažera
class ShiftSwapLog(models.Model):
    ACTION_CHOICES = (
        ('approved', 'Výměna schválena'),
        ('rejected', 'Žádost zamítnuta'),
        ('offered', 'Nabídnuto na burzu'),
        ('cancelled_offer', 'Nabídka stažena'),
        ('created', 'Směna vytvořena manažerem'),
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
