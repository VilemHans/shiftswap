"""Persist only typed events and labels taken from verified database records."""
from datetime import timedelta

from django.contrib.auth.models import User
from django.utils import timezone
from django.db import transaction
from django.db.models import Q

from .models import AuthLimit, Notification, SecurityEvent

Kind = SecurityEvent.Kind


def recent_alerts(queryset):
    return queryset.filter(
        kind__in=SecurityEvent.ALERTS, created_at__gte=timezone.now() - timedelta(days=1),
    )


def record(kind, account=None, *, actor=None, platform=False):
    profile = getattr(account, 'profile', None)
    company_id = profile.company_id if profile and not platform else None
    label = profile.login_name if profile else ''
    if account and not company_id:
        label = account.username
    actor_label = ''
    if actor:
        actor_profile = getattr(actor, 'profile', None)
        if company_id and actor_profile and actor_profile.company_id == company_id:
            actor_label = actor_profile.login_name
        elif company_id:
            actor_label = 'Správce platformy'
        else:
            actor_label = actor.username
    event = SecurityEvent.objects.create(
        kind=kind, company_id=company_id,
        account_id=account.pk if account else None, account_label=label,
        actor_id=actor.pk if actor else None, actor_label=actor_label,
    )
    if event.alert:
        _notify_alert(event, account)
    return event


def _notify_alert(event, account):
    if event.company_id:
        recipients = User.objects.filter(
            Q(pk=event.account_id) | Q(profile__role='manager'),
            profile__company_id=event.company_id, profile__is_active=True, is_active=True,
        )
    else:
        recipients = User.objects.filter(is_active=True, is_superuser=True, is_staff=True)
    message = event.get_kind_display()
    if event.account_label:
        message += f' · {event.account_label}'
    if event.kind != Kind.RECOVERY:
        message += '. Došlo k opakovaným neúspěšným pokusům.'
    if account:
        message += ' Pokud pokusy nepoznáváte, zkontrolujte zabezpečení účtu.'
    Notification.objects.bulk_create([
        Notification(user_id=pk, title='Bezpečnostní upozornění', message=message)
        for pk in recipients.values_list('pk', flat=True)
    ])


def alert_once(key, kind, account=None, *, platform=False):
    # A blocked request does not create another alert or a new row on every retry.
    with transaction.atomic():
        claimed = AuthLimit.objects.filter(
            pk=key, blocked_until__isnull=False, alerted=False,
        ).update(alerted=True)
        if claimed:
            record(kind, account, platform=platform)
