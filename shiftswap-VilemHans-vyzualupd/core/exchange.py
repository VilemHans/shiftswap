"""Exchange deadlines apply even if scheduled maintenance has not run yet."""
from dataclasses import dataclass
from datetime import timedelta
from hashlib import blake2s

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Q

from .models import Shift, ShiftRequest


URGENT_WINDOW = timedelta(hours=24)
OFFER_FIELDS = ('pk', 'user_id', 'start_time', 'end_time', 'position_id', 'note', 'status')


def offer_revision(shift):
    # A change marker for the confirmation dialog, independent of permissions.
    row = tuple(getattr(shift, field) for field in OFFER_FIELDS)
    return blake2s(repr(row).encode(), digest_size=16).hexdigest()


def market_snapshot(offers):
    # Two offers can replace one another between polls without changing the count.
    version = blake2s(digest_size=16)
    count = 0
    rows = offers.order_by('pk').values_list(*OFFER_FIELDS).iterator()
    for count, row in enumerate(rows, start=1):
        version.update(repr(row).encode())
    return count, version.hexdigest()


def active_condition(now):
    return (
        (Q(offered_shift__isnull=True) | Q(offered_shift__start_time__gt=now))
        & Q(shift__start_time__gt=now, status='pending')
    )


def active_requests(requests, now):
    return requests.filter(active_condition(now))


def team_condition(user):
    return (
        (Q(direct_offer=False) & ~Q(offered_by=user))
        | Q(direct_offer=True, recipient_approved=True)
    )


def exchange_version(rows, company):
    # Only use requests already visible to this viewer. A manager may also
    # be a participant, so each request contributes exactly once.
    keys = {f'{pk}.{int(owner)}{int(recipient)}' for pk, owner, recipient in rows}
    return str(int(company.manager_approval_required)) + ':' + ','.join(sorted(keys))


@dataclass(frozen=True)
class Progress:
    # The first decision belongs to the recipient of a direct offer,
    # or the original owner of a publicly offered shift.
    deciding_user: User
    confirmed: bool
    approval_required: bool
    my_turn: bool
    manager_can_approve: bool

    @property
    def waiting_for_manager(self):
        return self.confirmed and self.approval_required


def progress_for(req, viewer, company, is_manager):
    deciding_user = req.accepted_by if req.direct_offer else req.offered_by
    required = company.manager_approval_required
    confirmed = req.recipient_approved if req.direct_offer else (req.owner_approved and required)
    # Public requests may also be decided by a manager without a separate
    # confirmation step when the company does not require both decisions.
    manager_can_approve = is_manager and (
        (required and confirmed) or (not required and not req.direct_offer)
    )
    return Progress(
        deciding_user=deciding_user,
        confirmed=confirmed,
        approval_required=required,
        my_turn=deciding_user == viewer and (not confirmed or manager_can_approve),
        manager_can_approve=manager_can_approve,
    )


@transaction.atomic
def close_expired_offers(now):
    # Keep the original assignment and history. No write is needed on page reads.
    ShiftRequest.objects.filter(
        Q(shift__start_time__lte=now) | Q(offered_shift__start_time__lte=now),
        status='pending',
    ).update(status='cancelled')
    Shift.objects.filter(status='offered', start_time__lte=now).update(status='assigned')
