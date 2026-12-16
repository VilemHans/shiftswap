"""Remind the people who can still act before an exchange expires."""
from datetime import timedelta

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from .access import company_requests
from .exchange import active_requests
from .models import ShiftRequest
from .notifications import deliver


def remind_pending():
    now = timezone.now()
    deadline = now + timedelta(hours=2)
    due = active_requests(ShiftRequest.objects.all(), now).filter(
        Q(shift__start_time__lte=deadline) | Q(offered_shift__start_time__lte=deadline),
        shift__user_id=F('offered_by_id'),
        offered_by__is_active=True, offered_by__profile__is_active=True,
        accepted_by__is_active=True, accepted_by__profile__is_active=True,
    )
    sent = 0
    for pk, company_id in list(due.values_list('pk', 'shift__company_id')):
        with transaction.atomic():
            req = due.filter(pk=pk, pk__in=company_requests(company_id)).select_for_update(
                of=('self',)
            ).select_related(
                'shift__company', 'offered_shift', 'offered_by__profile', 'accepted_by__profile',
            ).first()
            if not req or req.exchange_deadline <= timezone.now():
                continue
            company = req.shift.company
            confirmed = req.recipient_approved if req.direct_offer else req.owner_approved
            if confirmed and company.manager_approval_required:
                stage = 'manager'
                recipients = User.objects.filter(
                    profile__company=company, profile__role='manager',
                    is_active=True, profile__is_active=True,
                ).select_related('profile')
            elif req.direct_offer:
                if confirmed:
                    continue
                stage, recipients = 'recipient', [req.accepted_by]
            else:
                stage, recipients = 'owner', [req.offered_by]

            when = timezone.localtime(req.exchange_deadline).strftime('%d.%m.%Y %H:%M')
            for person in recipients:
                if deliver(person, "Čeká se na vaše rozhodnutí",
                           f"Výměnu je potřeba vyřídit do {when}.",
                           exchange=req, stage=stage, category='pending'):
                    sent += 1
    return sent
