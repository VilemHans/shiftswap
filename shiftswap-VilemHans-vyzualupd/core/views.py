from urllib.parse import urlencode

from django.conf import settings
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.contrib.auth import logout, update_session_auth_hash
from django.contrib.auth.forms import PasswordChangeForm
from .auth_views import sign_in
from . import notifications as inbox
from .notifications import deliver as _notify
from .availability import Availability, prepare_recipients
from .exchange import (
    URGENT_WINDOW, active_condition, active_requests, exchange_version, market_snapshot,
    offer_revision, progress_for, team_condition,
)
from .audit import Kind, record
from django.core.exceptions import PermissionDenied
from .headers import CALENDAR_SCRIPTS
from .security import clear_limit, digest, reserve, revoke_all
from .access import active_managers, company_required, company_requests, company_shifts, is_member, is_operator
from django.contrib.auth.models import User
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.core.paginator import Paginator
from django.forms.utils import from_current_timezone
from django.db import IntegrityError, connection, transaction
from django.db.models import F, Q
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.urls import reverse
from django.utils.encoding import force_str
from django.utils import timezone
from django.utils.http import (
    urlsafe_base64_decode,
    urlsafe_base64_encode,
)
from django.utils.crypto import get_random_string
from django.utils.dateparse import parse_date, parse_datetime
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_POST, require_http_methods
from django.core.mail import send_mail
from smtplib import SMTPException
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
import logging
from datetime import datetime, timedelta, timezone as datetime_timezone
from .forms import (
    EmployeeInvitationForm,
    ShiftPreferencesForm,
    weekly_preferences,
    CompanyRegistrationForm,
    ShiftCreateForm,
    ShiftTemplateForm,
    clamp_shift_end_time,
    get_hours_in_period,
    get_team_hours_in_period,
    get_week_start,
    get_weekly_hours,
    has_shift_length_violation,
    has_overlapping_shift,
    has_rest_violation,
    has_weekly_limit_violation,
)
from .models import (
    Company,
    Position,
    Profile,
    Shift,
    ShiftRequest,
    ShiftSwapLog,
    Notification,
    SecurityEvent,
    ShiftTemplate,
    get_company_login_name,
)

logger = logging.getLogger(__name__)


def _get_user_profile(user):
    return getattr(user, 'profile', None)


def _new_internal_username():
    while True:
        candidate = f"account_{get_random_string(32, allowed_chars='abcdefghijklmnopqrstuvwxyz0123456789')}"
        if not User.objects.filter(username=candidate).exists():
            return candidate


def _demo_company_code():
    if not settings.DEBUG:
        return ''
    profile = Profile.objects.filter(
        user__username__in=['jan', 'admin'],
        company__name='Centrála Praha',
    ).select_related('company').first()
    return profile.company.code if profile else ''


def _demo_test_company_code():
    if not settings.DEBUG:
        return ''
    profile = Profile.objects.filter(
        company__name='Testovací firma',
        login_name='jan',
    ).select_related('company').first()
    return profile.company.code if profile else ''


def _is_manager(user):
    return is_member(user) and user.profile.role == 'manager'


def _is_manager_for_company(user, company):
    return _is_manager(user) and user.profile.company_id == company.pk


def _user_belongs_to_company(user, company):
    return is_member(user) and user.profile.company_id == company.pk


def _market_shifts(user, now):
    return company_shifts(user.profile.company).filter(
        status='offered', start_time__gt=now, user__is_active=True, user__profile__is_active=True,
    ).exclude(user=user).select_related('user__profile', 'company', 'position').order_by('start_time')


def _lock_users(*users):
    user_ids = sorted({user.pk for user in users if user is not None})
    if user_ids:
        if connection.vendor == 'sqlite':
            User.objects.filter(pk__in=user_ids).update(last_login=F('last_login'))
        list(User.objects.select_for_update().filter(pk__in=user_ids).order_by('pk'))
        for user in users:
            if user is not None:
                user.refresh_from_db()


def _lock_sqlite_rows(queryset, field_name):
    if connection.vendor == 'sqlite':
        queryset.update(**{field_name: F(field_name)})


def _acquire_sqlite_write_lock():
    """Reserve SQLite's single-writer slot before reading mutable state."""
    if connection.vendor == 'sqlite':
        # A no-op UPDATE is still a write statement, so SQLite obtains its
        # RESERVED lock before this transaction performs any reads.
        Shift.objects.filter(pk__isnull=True).update(start_time=F('start_time'))


def _format_shift_times(shift):
    start_local = timezone.localtime(shift.start_time)
    end_local = timezone.localtime(shift.end_time) if shift.end_time else None
    start_iso = start_local.isoformat(timespec='seconds')
    end_iso = end_local.isoformat(timespec='seconds') if end_local else None
    end_label = ''
    if end_local:
        end_format = '%d.%m.%Y %H:%M' if start_local.date() != end_local.date() else '%H:%M'
        end_label = f" – {end_local.strftime(end_format)}"
    date_str = f"{start_local.strftime('%d.%m.%Y %H:%M')}{end_label}"
    return start_iso, end_iso, date_str


SHIFT_CHANGED = "Směna se mezitím změnila. Zkontrolujte aktuální údaje a zkuste to znovu."


def _shift_changed(request, shift):
    # Older clients omit the revision. Compare under the same lock as the write.
    return 'shift_revision' in request.POST and request.POST['shift_revision'] != offer_revision(shift)


def _log_shift_action(shift, action, performed_by, from_user=None, to_user=None):
    _, _, date_str = _format_shift_times(shift)
    note_part = f" ({shift.note})" if shift.note else ""
    ShiftSwapLog.objects.create(
        company=shift.company,
        shift=shift,
        action=action,
        from_user=from_user,
        to_user=to_user,
        performed_by=performed_by,
        shift_summary=f"{date_str}{note_part}"[:ShiftSwapLog._meta.get_field('shift_summary').max_length],
    )


def _user_has_position(user, shift):
    if not shift.position:
        return True
    profile = _get_user_profile(user)
    return bool(profile and profile.positions.filter(id=shift.position_id).exists())


def _shift_request_error(user, shift, offered_shift=None):
    # Recheck at submit time. The schedule can change while the picker is open.
    return Availability(shift.company, [user], [shift]).error(user, shift, offered_shift)


def _close_other_invitations(winner):
    siblings = company_requests(winner.shift.company).filter(
        shift_id=winner.shift_id, direct_offer=True, status='pending',
    ).exclude(pk=winner.pk).select_for_update(of=('self',)).select_related('accepted_by__profile', 'shift')
    for sibling in siblings:
        sibling.status = 'cancelled'
        sibling.save(update_fields=['status'])
        _notify(sibling.accepted_by, "Nabídka uzavřena", "Směnu už přijal jiný kolega.", exchange=sibling)


def _finalize_shift_request(shift_request, shift, performed_by):
    # approve_request locks both shifts before reading the request.
    offered_shift = shift_request.offered_shift

    _lock_users(shift_request.offered_by, shift_request.accepted_by)
    if shift.start_time <= timezone.now():
        return "Směna už začala a nelze ji převést."
    if (
        shift.user_id != shift_request.offered_by_id
        or not _user_belongs_to_company(shift_request.offered_by, shift.company)
    ):
        shift_request.status = 'cancelled'
        shift_request.save(update_fields=['status'])
        _notify(shift_request.accepted_by, "Žádost uzavřena", "Vlastník nebo dostupnost směny se mezitím změnily.", exchange=shift_request)
        return "Žádost byla zrušena, protože vlastník směny nebo jeho účet už neodpovídá nabídce."
    if not _user_belongs_to_company(shift_request.accepted_by, shift.company):
        return "Zaměstnanec již není aktivní nebo nepatří do této provozovny."

    accepted_shift_error = _shift_request_error(
        shift_request.accepted_by,
        shift,
        offered_shift,
    )
    if accepted_shift_error:
        return f"Žádost nelze schválit: {accepted_shift_error}"

    if offered_shift:
        if (
            offered_shift.user_id != shift_request.accepted_by_id
            or offered_shift.status != 'assigned'
            or offered_shift.start_time <= timezone.now()
            or offered_shift.company_id != shift.company_id
        ):
            return "Nabízená protisměna již není dostupná."
        owner_shift_error = _shift_request_error(
            shift_request.offered_by,
            offered_shift,
            shift,
        )
        if owner_shift_error:
            return f"Žádost nelze schválit: {owner_shift_error}"
        offered_shift.user = shift_request.offered_by
        offered_shift.reminder_sent_at = None
        offered_shift.save(update_fields=['user', 'reminder_sent_at'])

    shift.user = shift_request.accepted_by
    shift.status = 'assigned'
    shift.reminder_sent_at = None
    shift.save(update_fields=['user', 'status', 'reminder_sent_at'])

    shift_request.status = 'approved'
    request_update_fields = ['status']
    if _is_manager_for_company(performed_by, shift.company) and shift.company.manager_approval_required:
        shift_request.manager_approved = True
        shift_request.manager_approved_at = timezone.now()
        request_update_fields.extend(['manager_approved', 'manager_approved_at'])
    shift_request.save(update_fields=request_update_fields)
    if shift_request.direct_offer:
        _close_other_invitations(shift_request)
    if offered_shift:
        # Both shifts changed owner. The winning request is already approved.
        _cancel_pending_shift_requests(
            offered_shift,
            "Výměna zrušena",
            "Protisměna už byla použita v jiné výměně.",
            status='cancelled',
        )
    _notify(shift_request.accepted_by, "Směna schválena", "Vaše žádost o směnu byla schválena.", exchange=shift_request)
    _notify(shift_request.offered_by, "Směna schválena", "Výměna směny byla schválena.", exchange=shift_request)
    _log_shift_action(
        shift,
        'approved',
        performed_by=performed_by,
        from_user=shift_request.offered_by,
        to_user=shift_request.accepted_by,
    )
    _cancel_pending_shift_requests(
        shift,
        "Směna již není dostupná",
        "O vaší žádosti rozhodla jiná výměna; tato žádost byla uzavřena.",
    )
    return None


def _cancel_pending_shift_requests(shift, title, message, status='rejected'):
    pending = company_requests(shift.company).filter(
        Q(shift=shift) | Q(offered_shift=shift),
        status='pending',
    ).select_for_update(of=('self',)).select_related('accepted_by__profile', 'offered_by__profile', 'shift')
    for shift_request in pending:
        _notify(shift_request.accepted_by, title, message, exchange=shift_request)
        if shift_request.offered_shift_id == shift.pk:
            _notify(shift_request.offered_by, title, message, exchange=shift_request)
    pending.update(status=status)


def _parse_local_date(value):
    value = (value or '').strip()
    try:
        date = parse_date(value) or datetime.strptime(value, '%d.%m.%Y').date()
    except (TypeError, ValueError, OverflowError):
        return None
    return date if 1 < date.year < 9999 else None


@never_cache
@company_required(redirect_operator=True)
def dashboard(request):
    now = timezone.now()
    user_profile = _get_user_profile(request.user)
    is_manager = _is_manager(request.user)

    requests = active_requests(company_requests(request.company), now)
    user_shifts_qs = company_shifts(request.company).filter(user=request.user, end_time__gte=now).order_by('start_time')
    user_shifts_all = list(user_shifts_qs)
    notice = None
    if 'notice' in request.GET:
        notice = get_object_or_404(Notification, user=request.user, pk=inbox.notification_id(request.GET['notice']))
    shift_id = notice.shift_id if notice else None
    own_target = _parse_int(request.GET.get('my_shift')) if not notice else None
    shift_pages = Paginator(user_shifts_all, 10)
    shifts_page = shift_pages.get_page(inbox.page_for(
        user_shifts_all, own_target or shift_id, request.GET.get('shifts_page'), shift_pages.per_page,
    ))
    participant = Q(offered_by=request.user) | Q(accepted_by=request.user)
    related = ('shift__position', 'offered_shift', 'offered_by__profile', 'accepted_by__profile')
    personal = list(requests.filter(participant).select_related(*related))
    for req in personal:
        req.progress = progress_for(req, request.user, request.company, is_manager)
    personal.sort(key=lambda req: (not req.progress.my_turn, req.exchange_deadline, req.pk))
    pending_requests = [r for r in personal if not r.direct_offer and r.offered_by_id == request.user.pk]
    incoming_direct_offers = [
        r for r in personal if r.direct_offer and r.accepted_by_id == request.user.pk and not r.recipient_approved
    ]
    offers_by_shift = {}
    for req in personal:
        if req.direct_offer and req.offered_by_id == request.user.pk:
            offers_by_shift.setdefault(req.shift_id, []).append(req)
    # Keep every open exchange visible even after many completed requests.
    past = company_requests(request.company, history=True).filter(participant).exclude(
        active_condition(now)
    ).select_related(*related).order_by('-created_at', '-pk')
    history = list(past[:10])
    if notice and notice.shift_request_id and all(r.pk != notice.shift_request_id for r in history):
        older = past.filter(pk=notice.shift_request_id).first()
        if older:
            history.append(older)
    for req in history:
        req.expired = req.status == 'pending'
    my_sent_requests = [
        r for r in [*personal, *history]
        if (r.offered_by_id if r.direct_offer else r.accepted_by_id) == request.user.pk
    ]
    counter_ids = {r.offered_shift_id for r in personal if r.accepted_by_id == request.user.pk and r.offered_shift_id}
    for shift in user_shifts_all:
        shift.pending_counter = shift.pk in counter_ids
        shift.pending_direct_offers = offers_by_shift.get(shift.id, [])
        shift.started = shift.start_time <= now
    exchange_shifts = [
        shift for shift in user_shifts_all
        if shift.start_time > now and shift.status == 'assigned' and not shift.pending_direct_offers
    ]
    for shift in exchange_shifts:
        shift.offer_revision = offer_revision(shift)

    market_shifts_qs = _market_shifts(request.user, now)
    market_count, market_version = market_snapshot(market_shifts_qs)
    date_from = _parse_local_date(request.GET.get('date_from'))
    date_to = _parse_local_date(request.GET.get('date_to'))
    raw_position_id = request.GET.get('position')
    position_id = _parse_int(raw_position_id) if raw_position_id else None
    hide_conflicts = request.GET.get('hide_conflicts') == '1'
    if date_from:
        market_shifts_qs = market_shifts_qs.filter(start_time__date__gte=date_from)
    if date_to:
        market_shifts_qs = market_shifts_qs.filter(start_time__date__lte=date_to)
    if raw_position_id:
        market_shifts_qs = market_shifts_qs.filter(position_id=position_id) if position_id is not None else market_shifts_qs.none()

    urgent_only = request.GET.get('urgent') == '1'
    urgent_until = now + URGENT_WINDOW
    if urgent_only:
        market_shifts_qs = market_shifts_qs.filter(start_time__lte=urgent_until)
    my_bids = {r.shift_id: r for r in personal if not r.direct_offer and r.accepted_by_id == request.user.pk}
    user_requested_shift_ids = set(my_bids)

    # Rank across the whole filtered market, before slicing it into pages.
    candidates = list(market_shifts_qs)
    checks = Availability(request.company, [request.user], candidates)
    market_source = []
    for shift in candidates:
        shift.is_requested = shift.pk in user_requested_shift_ids
        shift.bid = my_bids.get(shift.pk)
        shift.conflict_reason = checks.error(request.user, shift)
        shift.has_conflict = bool(shift.conflict_reason)
        shift.urgent = shift.start_time <= urgent_until
        if not hide_conflicts or not shift.has_conflict:
            market_source.append(shift)
    market_source.sort(key=lambda shift: (
        1 if shift.is_requested else 2 if shift.has_conflict else 0,
        shift.start_time, shift.pk,
    ))
    market_pages = Paginator(market_source, 10)
    market_page = market_pages.get_page(inbox.page_for(
        market_source, shift_id, request.GET.get('market_page'), market_pages.per_page,
    ))
    for shift in market_page:
        if not shift.is_requested:
            shift.offer_revision = offer_revision(shift)
            shift.counter_choices = (
                checks.resolving_counters(request.user, shift, exchange_shifts)
                if shift.has_conflict else exchange_shifts
            )

    # Manažerská data (zaměstnanci provozovny + čekající výměny v provozovně + log výměn)
    company_employees = []
    company_pending_requests = []
    shift_templates = []
    swap_logs_page = None
    positions = Position.objects.filter(company=request.company)
    colleagues = User.objects.filter(
        profile__company=request.company,
        profile__is_active=True,
        is_active=True,
    ).exclude(id=request.user.id).select_related('profile').order_by('first_name', 'last_name', 'profile__login_name')
    prepare_recipients(request.company, colleagues, [
        shift for shift in shifts_page
        if not shift.started and shift.status == 'assigned' and not shift.pending_direct_offers and not shift.pending_counter
    ])
    manager_company = user_profile.company if is_manager else None
    if is_manager:
        company_employees = User.objects.filter(profile__company=user_profile.company).select_related('profile').prefetch_related('profile__positions').order_by('profile__login_name')
        shift_templates = ShiftTemplate.objects.filter(
            Q(position__isnull=True) | Q(position__company=request.company),
            employee__profile__company=request.company,
            company=user_profile.company,
            is_active=True,
        ).select_related('employee__profile', 'position')
        company_pending_requests = list(requests.filter(team_condition(request.user)).select_related(*related))
        for req in company_pending_requests:
            req.progress = progress_for(req, request.user, request.company, is_manager)
        company_pending_requests.sort(key=lambda req: (not req.progress.manager_can_approve, req.exchange_deadline, req.pk))
        swap_logs_qs = ShiftSwapLog.objects.filter(
            company=user_profile.company
        ).select_related('from_user__profile', 'to_user__profile', 'performed_by__profile')
        swap_logs_page = Paginator(swap_logs_qs, 10).get_page(request.GET.get('logs_page'))

    week_start = get_week_start(now)
    month_start = timezone.localtime(now).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    next_month = (month_start.replace(day=28) + timedelta(days=4)).replace(day=1)
    weekly_hours = get_weekly_hours(request.user, week_start)
    notice_target = inbox.destination(notice, personal, company_pending_requests, history, shifts_page, market_page)
    if own_target and any(shift.pk == own_target for shift in shifts_page):
        notice_target = f'upcoming-{own_target}'
    if (notice or own_target) and not notice_target:
        messages.info(request, "Směna nebo žádost už není dostupná v aktuálním přehledu.")
    notifications = Notification.objects.filter(user=request.user)
    raw_manager_date_from = (request.GET.get('manager_date_from') or '').strip()
    raw_manager_date_to = (request.GET.get('manager_date_to') or '').strip()
    manager_date_from = _parse_local_date(request.GET.get('manager_date_from'))
    manager_date_to = _parse_local_date(request.GET.get('manager_date_to'))
    manager_date_range_error = False
    if (raw_manager_date_from and not manager_date_from) or (raw_manager_date_to and not manager_date_to):
        manager_date_range_error = True
        messages.error(request, "Vyberte platná data z kalendáře.")
        manager_date_from = None
        manager_date_to = None
    elif manager_date_from and manager_date_to and manager_date_to < manager_date_from:
        manager_date_range_error = True
        messages.error(request, "Datum „Do“ musí být stejné nebo pozdější než datum „Od“.")
        manager_date_from = None
        manager_date_to = None
    manager_employee_id = _parse_int(request.GET.get('manager_employee'))
    manager_position_id = _parse_int(request.GET.get('manager_position'))
    manager_shift_filters_active = any((
        manager_date_from,
        manager_date_to,
        request.GET.get('manager_employee'),
        request.GET.get('manager_position'),
    ))

    if is_manager:
        totals = get_team_hours_in_period(request.company, month_start, next_month)
        monthly_hours = totals.get(request.user.pk, 0)
        employee_hours = [(emp, round(totals.get(emp.pk, 0), 1)) for emp in company_employees]
        company_shifts_qs = company_shifts(request.company).filter(
            end_time__gte=now,
        ).select_related('user__profile', 'position').order_by('start_time', 'pk')
        if manager_date_from:
            company_shifts_qs = company_shifts_qs.filter(start_time__date__gte=manager_date_from)
        if manager_date_to:
            company_shifts_qs = company_shifts_qs.filter(start_time__date__lte=manager_date_to)
        if request.GET.get('manager_employee'):
            company_shifts_qs = company_shifts_qs.filter(user_id=manager_employee_id) if manager_employee_id else company_shifts_qs.none()
        if request.GET.get('manager_position'):
            company_shifts_qs = company_shifts_qs.filter(position_id=manager_position_id) if manager_position_id else company_shifts_qs.none()
        company_shifts_page = Paginator(company_shifts_qs, 10).get_page(request.GET.get('manager_shifts_page'))
        company_shifts_total = company_shifts_page.paginator.count
    else:
        monthly_hours = get_hours_in_period(request.user, month_start, next_month)
        employee_hours = []
        company_shifts_page = Shift.objects.none()
        company_shifts_total = 0

    return render(request, 'core/dashboard.html', {
        'shifts': shifts_page,
        'next_shift': user_shifts_all[0] if user_shifts_all else None,
        'current_shift': bool(user_shifts_all and user_shifts_all[0].start_time <= now),
        'shifts_total': shifts_page.paginator.count,
        'shifts_query_prefix': _pagination_query_prefix(request.GET, 'shifts_page'),
        'exchange_shifts': exchange_shifts,
        'market_shifts': market_page,
        'market_total': market_page.paginator.count,
        'market_count': market_count,
        'market_version': market_version,
        'market_filters_active': bool(date_from or date_to or raw_position_id or hide_conflicts or urgent_only),
        'urgent_only': urgent_only,
        'urgent_until': urgent_until,
        'server_now': now,
        'market_date_from': date_from,
        'market_date_to': date_to,
        'market_query_prefix': _pagination_query_prefix(request.GET, 'market_page'),
        'market_return_query': _market_return_query(request.GET),
        'user_requested_shift_ids': user_requested_shift_ids,
        'pending_requests': pending_requests,
        'personal_exchanges': personal,
        'exchange_version': exchange_version(
            ((r.pk, r.owner_approved, r.recipient_approved) for r in personal + company_pending_requests),
            request.company,
        ),
        'exchange_history': history,
        'approval_required': request.company.manager_approval_required,
        'team_ready': sum(req.progress.manager_can_approve for req in company_pending_requests),
        'incoming_direct_offers': incoming_direct_offers,
        'my_sent_requests': my_sent_requests,
        'user_profile': user_profile,
        'shift_preferences': ShiftPreferencesForm(
            initial=weekly_preferences(user_profile.shift_preferences), prefix='prefs',
        ),
        'is_manager': is_manager,
        'company_employees': company_employees,
        'colleagues': colleagues,
        'company_pending_requests': company_pending_requests,
        'shift_templates': shift_templates,
        'today': timezone.localdate(),
        'template_end_date': timezone.localdate() + timedelta(days=27),
        'shift_template_form': ShiftTemplateForm(manager_profile=user_profile) if is_manager else None,
        'swap_logs': swap_logs_page,
        'logs_query_prefix': _pagination_query_prefix(request.GET, 'logs_page'),
        'positions': positions,
        'notice_target': notice_target,
        'notice_options': inbox.OPTIONS.items(),
        'latest_notice': notifications.order_by('-pk').values_list('pk', flat=True).first() or 0,
        'notifications_unread_count': notifications.filter(is_read=False).count(),
        'weekly_hours': round(weekly_hours, 1),
        'monthly_hours': round(monthly_hours, 1),
        'employee_hours': employee_hours,
        'company_shifts': company_shifts_page,
        'company_shifts_total': company_shifts_total,
        'manager_shifts_query_prefix': _pagination_query_prefix(request.GET, 'manager_shifts_page'),
        'manager_shift_filters_active': manager_shift_filters_active,
        'manager_date_range_error': manager_date_range_error,
        'manager_date_from': manager_date_from,
        'manager_date_to': manager_date_to,
        'manager_company': manager_company,
        'calendar_scripts': CALENDAR_SCRIPTS,
        'can_access_admin': is_operator(request.user),
    })


def _parse_int(value):
    try:
        number = int(value)
        return number if 0 < number <= 2**63 - 1 else None
    except (TypeError, ValueError):
        return None


def _market_return_query(params):
    fields = ('date_from', 'date_to', 'position', 'hide_conflicts', 'urgent', 'market_page')
    query = urlencode({key: params[key] for key in fields if params.get(key)})
    return f'?{query}' if query else ''


def _pagination_query_prefix(query_dict, param_name):
    params = query_dict.copy()
    params.pop(param_name, None)
    params.pop("notice", None)
    params.pop("my_shift", None)
    encoded = params.urlencode()
    return f"{encoded}&" if encoded else ""


def _redirect_to_manager_panel(request):
    destination = reverse('dashboard')
    query_params = request.GET.copy()
    query_params.pop('logs_page', None)
    query = query_params.urlencode()
    if query:
        destination = f'{destination}?{query}'
    return redirect(f'{destination}#manager-shifts')


def _parse_iso_param(value):
    if not value:
        return None
    try:
        dt = parse_datetime(value) or datetime.strptime(value.strip(), '%d.%m.%Y %H:%M')
        if not 1 < dt.year < 9999:
            return None
        # Match the create form: local wall times must identify one instant.
        return from_current_timezone(dt)
    except (TypeError, ValueError, OverflowError, ValidationError):
        return None


@company_required
def calendar_events(request):
    now = timezone.now()
    start_dt = _parse_iso_param(request.GET.get('start'))
    end_dt = _parse_iso_param(request.GET.get('end'))

    manager_calendar = _is_manager(request.user) and request.GET.get('all') == '1'
    # Avoid loading the entire company and both JSON preference fields for
    # each calendar entry. Only the team view needs employee names.
    user_shifts_qs = company_shifts(request.company).annotate(
        position_name=F('position__name'),
    ).order_by('start_time', 'pk')
    if manager_calendar:
        user_shifts_qs = user_shifts_qs.select_related('user__profile').only(
            'start_time', 'end_time', 'note', 'status', 'position_id', 'user__username',
            'user__first_name', 'user__last_name', 'user__profile__login_name',
        )
        raw_employee_id = request.GET.get('employee')
        if raw_employee_id:
            employee_id = _parse_int(raw_employee_id)
            user_shifts_qs = user_shifts_qs.filter(user_id=employee_id) if employee_id else user_shifts_qs.none()
    else:
        user_shifts_qs = user_shifts_qs.filter(user=request.user)
    if start_dt and end_dt:
        user_shifts_qs = user_shifts_qs.filter(start_time__lt=end_dt, end_time__gt=start_dt)

    user_shifts = list(user_shifts_qs)

    market_shifts_qs = _market_shifts(request.user, now)
    if start_dt and end_dt:
        market_shifts_qs = market_shifts_qs.filter(start_time__lt=end_dt, end_time__gt=start_dt)

    pending = active_requests(company_requests(request.company), now).filter(
        Q(accepted_by=request.user) | Q(offered_by=request.user, direct_offer=True)
    ).values_list('shift_id', 'accepted_by_id', 'pk', 'offered_shift_id', 'offered_shift__start_time')
    requested = {}
    direct_offer_ids = set()
    counter_ids = set()
    for pk, recipient, bid, counter_id, counter_start in pending:
        if recipient == request.user.pk:
            requested[pk] = (bid, counter_start)
            if counter_id:
                counter_ids.add(counter_id)
        else:
            direct_offer_ids.add(pk)

    market_shifts = []
    market_validation_context = None
    if not manager_calendar:
        market_shifts = list(market_shifts_qs)
        market_validation_context = Availability(request.company, [request.user], market_shifts)

    events = []
    for shift in user_shifts:
        is_offered = shift.status == 'offered' and shift.start_time > now
        status_label = "Nabídnuto k výměně" if is_offered else "Přiřazená směna"
        start_iso, end_iso, date_str = _format_shift_times(shift)
        is_past = shift.start_time <= now
        if manager_calendar:
            owner_name = shift.user.get_full_name() or get_company_login_name(shift.user)
            title = f"{owner_name}: {shift.note or shift.position_name or 'Směna'}"
        else:
            owner_name = get_company_login_name(request.user)
            title = shift.note or 'Moje směna'

        events.append({
            'id': shift.id,
            'title': title,
            'start': start_iso,
            'end': end_iso,
            'color': '#f59e0b' if is_offered else '#2563eb',
            'textColor': '#ffffff',
            'extendedProps': {
                'shiftId': shift.id,
                'type': 'manager_shift' if manager_calendar else 'my_shift',
                'shiftRevision': offer_revision(shift),
                'status': 'offered' if is_offered else 'assigned',
                'statusLabel': status_label,
                'exchangeDeadline': start_iso,
                'owner': owner_name,
                **({'employeeId': shift.user_id} if manager_calendar else {}),
                'isOwner': not manager_calendar and shift.user_id == request.user.id,
                'isManagerEditable': manager_calendar,
                'note': shift.note or 'Bez poznámky',
                'position': shift.position_name or '',
                'canOffer': (shift.status == 'assigned' and not is_past
                             and shift.pk not in direct_offer_ids and shift.pk not in counter_ids),
                'counterPending': not manager_calendar and shift.pk in counter_ids,
                'directPending': not manager_calendar and shift.pk in direct_offer_ids,
                'canCancelOffer': shift.status == 'offered' and not is_past,
                'dateStr': date_str,
            }
        })

    for shift in market_shifts if not manager_calendar else []:
        bid_id, counter_start = requested.get(shift.id, (None, None))
        is_req = bid_id is not None
        conflict_reason = market_validation_context.error(request.user, shift)
        title_prefix = "Zažádáno" if is_req else "Volná"
        owner_name = get_company_login_name(shift.user) if shift.user else "Kolega"
        start_iso, end_iso, date_str = _format_shift_times(shift)

        events.append({
            'id': shift.id,
            'title': f"{title_prefix}: {owner_name}",
            'start': start_iso,
            'end': end_iso,
            'color': '#0d9488' if not is_req else '#d97706',
            'textColor': '#ffffff',
            'extendedProps': {
                'shiftId': shift.id,
                'type': 'market_shift',
                'offerRevision': offer_revision(shift),
                'status': 'requested' if is_req else 'offered',
                'statusLabel': 'Čeká na schválení' if is_req else 'K dispozici k převzetí',
                'owner': owner_name,
                'isOwner': False,
                'note': shift.note or 'Bez poznámky',
                'isRequested': is_req,
                'requestId': bid_id,
                'hasConflict': bool(conflict_reason),
                'conflictReason': conflict_reason,
                'exchangeDeadline': (
                    timezone.localtime(counter_start).isoformat(timespec='seconds')
                    if counter_start and counter_start < shift.start_time else start_iso
                ),
                'urgent': shift.start_time <= now + URGENT_WINDOW,
                'dateStr': date_str,
            }
        })

    return JsonResponse(events, safe=False)


@company_required
@require_POST
def move_calendar_shift(request, shift_id):
    if not _is_manager(request.user):
        return JsonResponse({'error': 'Úpravy kalendáře jsou povoleny pouze manažerům.'}, status=403)

    start_time = _parse_iso_param(request.POST.get('start'))
    end_time = _parse_iso_param(request.POST.get('end'))
    if not start_time or not end_time or end_time <= start_time:
        return JsonResponse({'error': 'Neplatný čas směny.'}, status=400)

    end_time = clamp_shift_end_time(start_time, end_time)

    with transaction.atomic():
        _acquire_sqlite_write_lock()
        shifts = company_shifts(request.company).select_for_update()
        _lock_sqlite_rows(shifts.filter(pk=shift_id), 'start_time')
        shift = get_object_or_404(shifts, id=shift_id)
        if _shift_changed(request, shift):
            return JsonResponse({'error': SHIFT_CHANGED}, status=409)
        if shift.start_time == start_time and shift.end_time == end_time:
            return JsonResponse({'ok': True})
        _lock_users(shift.user)
        error = None
        if has_overlapping_shift(shift.user, start_time, end_time, exclude_shift_id=shift.id):
            error = "Čas směny se překrývá s jinou směnou zaměstnance."
        elif has_rest_violation(shift.user, start_time, end_time, exclude_shift_id=shift.id):
            error = "Mezi směnami zaměstnance by nebyl dodržen minimální odpočinek."
        elif has_weekly_limit_violation(shift.user, start_time, end_time, exclude_shift_id=shift.id):
            error = "Zaměstnanec by překročil maximální týdenní dotaci."
        elif not _user_has_position(shift.user, shift):
            error = "Zaměstnanec nemá kvalifikaci pro tuto pozici."
        if error:
            return JsonResponse({'error': error}, status=400)

        previous_owner = shift.user
        _cancel_pending_shift_requests(
            shift,
            "Žádost o směnu zrušena",
            "Manažer změnil čas směny; původní žádost byla zrušena.",
        )
        if min(shift.start_time, start_time) <= timezone.now():
            shift.status = 'assigned'
        shift.start_time = start_time
        shift.end_time = end_time
        shift.reminder_sent_at = None
        shift.save(update_fields=['start_time', 'end_time', 'reminder_sent_at', 'status'])
        _notify(shift.user, "Směna přesunuta", "Manažer změnil čas vaší směny.", shift=shift)
        _log_shift_action(shift, 'edited', performed_by=request.user, from_user=previous_owner, to_user=previous_owner)

    return JsonResponse({'ok': True})


@company_required
@require_POST
def offer_shift(request, shift_id):
    with transaction.atomic():
        _acquire_sqlite_write_lock()
        shift = get_object_or_404(company_shifts(request.company).select_for_update(), id=shift_id, user=request.user)
        if _shift_changed(request, shift):
            messages.warning(request, SHIFT_CHANGED)
            return redirect('dashboard')
        if shift.start_time <= timezone.now():
            messages.error(request, "Směna už začala a nelze ji nabídnout.")
            return redirect('dashboard')
        if has_shift_length_violation(shift.start_time, shift.end_time):
            messages.error(request, "D\u00e9lka sm\u011bny nesm\u00ed p\u0159es\u00e1hnout 12 hodin.")
            return redirect('dashboard')
        if shift.status != 'assigned':
            messages.info(request, "Tato směna již je nabídnuta na burze.")
            return redirect('dashboard')
        if ShiftRequest.objects.filter(shift=shift, status='pending').exists():
            messages.error(request, "Tato směna již má čekající žádost.")
            return redirect('dashboard')
        if active_requests(company_requests(request.company), timezone.now()).filter(
            offered_shift=shift, accepted_by=request.user,
        ).exists():
            messages.error(request, "Směnu už používáte jako protisměnu. Nejdřív zrušte související žádosti.")
            return redirect('dashboard')
        urgent = shift.start_time <= timezone.now() + URGENT_WINDOW
        if 'target_user' in request.POST or 'direct_offer' in request.POST:
            ids = {_parse_int(value) for value in request.POST.getlist('target_user')}
            if not ids or None in ids:
                messages.error(request, "Vyberte kolegu pro přímou nabídku.")
                return redirect('dashboard')
            targets = list(User.objects.filter(pk__in=ids, profile__company=request.company)
                           .select_related('profile').order_by('pk'))
            if len(targets) != len(ids):
                raise Http404
            if request.user.pk in ids or not all(is_member(user) for user in targets):
                messages.error(request, "Vyberte pouze aktivní kolegy ze stejné provozovny.")
                return redirect('dashboard')
            checks = Availability(request.company, targets, [shift])
            for target in targets:
                conflict = checks.conflict(target, shift)
                if conflict:
                    messages.error(request, f"Nabídka nebyla odeslána. {get_company_login_name(target)} – {conflict.label}.")
                    return redirect('dashboard')
            now = timezone.now()
            if shift.start_time <= now:
                messages.error(request, "Směna už začala.")
                return redirect('dashboard')
            sender = request.user.get_full_name() or get_company_login_name(request.user)
            for target in targets:
                offer = ShiftRequest.objects.create(
                    shift=shift, offered_by=request.user, accepted_by=target,
                    direct_offer=True, owner_approved=True, owner_approved_at=now,
                )
                _notify(target, "Přímá nabídka směny", f"{sender} vám nabízí směnu {shift.time_range}.", exchange=offer)
            messages.success(request, f"Přímá nabídka odeslána. Počet oslovených kolegů: {len(targets)}.")
            return redirect('dashboard')
        shift.status = 'offered'
        shift.save()
        _log_shift_action(shift, 'offered', performed_by=request.user, from_user=request.user)
        company_employees = User.objects.filter(profile__company=shift.company, profile__is_active=True, is_active=True).exclude(id=request.user.id)
        title = "Urgentní záskok" if urgent else "Nová směna na burze"
        for employee in company_employees.select_related('profile'):
            _notify(employee, title, f"Kolega nabízí směnu {shift.time_range}.", shift=shift,
                    category='urgent' if urgent else 'market')
    messages.success(request, "Směna byla nabídnuta na burzu k výměně.")
    return redirect('dashboard')


@company_required
@require_POST
def cancel_offer(request, shift_id):
    with transaction.atomic():
        _acquire_sqlite_write_lock()
        shift = get_object_or_404(company_shifts(request.company).select_for_update(), id=shift_id, user=request.user)
        if _shift_changed(request, shift):
            messages.warning(request, SHIFT_CHANGED)
            return redirect('dashboard')
        if shift.status != 'offered' or shift.start_time <= timezone.now():
            messages.info(request, "Nabídka už není na burze.")
            return redirect('dashboard')
        shift.status = 'assigned'
        shift.save()
        _cancel_pending_shift_requests(
            shift,
            "Nab\u00eddka sta\u017eena",
            "Vlastn\u00edk st\u00e1hl nab\u00eddku sm\u011bny; va\u0161e \u010dekaj\u00edc\u00ed \u017e\u00e1dost byla uzav\u0159ena.",
            status='cancelled',
        )
        _log_shift_action(shift, 'cancelled_offer', performed_by=request.user, from_user=request.user)
    messages.info(request, "Nabídka směny byla stažena z burzy.")
    return redirect('dashboard')


@company_required
@require_POST
def cancel_direct_offer(request, request_id):
    with transaction.atomic():
        _acquire_sqlite_write_lock()
        sent = company_requests(request.company).filter(
            offered_by=request.user, direct_offer=True,
        )
        anchor = get_object_or_404(sent, pk=request_id)
        shift = get_object_or_404(company_shifts(request.company).select_for_update(), pk=anchor.shift_id)
        group = active_requests(sent, timezone.now()).filter(shift_id=anchor.shift_id)
        if request.POST.get('all') != '1':
            group = group.filter(pk=request_id)
        offers = list(group.select_for_update(of=('self',)).select_related('accepted_by', 'shift'))
        if shift.user_id != request.user.pk or not any(r.pk == request_id for r in offers):
            messages.info(request, "Tato nabídka už není aktivní.")
            return redirect('dashboard')
        for offer in offers:
            offer.status = 'cancelled'
            offer.save(update_fields=['status'])
            _notify(
                offer.accepted_by, "Přímá nabídka stažena",
                f"{request.user.get_full_name() or get_company_login_name(request.user)} stáhl přímou nabídku směny.",
                exchange=offer,
            )
    messages.info(request, "Přímá nabídka směny byla stažena.")
    return redirect('dashboard')


@company_required
@require_POST
def request_shift(request, shift_id):
    destination = reverse('dashboard') + _market_return_query(request.GET)
    with transaction.atomic():
        _acquire_sqlite_write_lock()
        shift = get_object_or_404(company_shifts(request.company).select_for_update(), id=shift_id)
        if shift.status != 'offered':
            messages.info(request, "Nabídka už není na burze. Žádost se neodeslala.")
            return redirect(destination)
        if 'offer_revision' in request.POST and request.POST['offer_revision'] != offer_revision(shift):
            messages.warning(request, "Nabídka se změnila. Zkontrolujte nové údaje a požádejte o směnu znovu.")
            return redirect(destination)
        if shift.user == request.user:
            return redirect(destination)

        if not _user_belongs_to_company(shift.user, request.company):
            messages.error(request, "Tato nabídka už není dostupná.")
            return redirect(destination)

        if shift.start_time <= timezone.now():
            messages.error(request, "Nabídka vypršela, směna už začala.")
            return redirect(destination)

        offered_shift = None
        offered_shift_id = request.POST.get('offered_shift')
        if offered_shift_id:
            offered_shift = get_object_or_404(
                company_shifts(request.company).select_for_update(),
                id=_parse_int(offered_shift_id),
                user=request.user,
            )
            if 'counter_revision' in request.POST and request.POST['counter_revision'] != offer_revision(offered_shift):
                messages.warning(request, "Protisměna se změnila. Zkontrolujte její údaje a vyberte ji znovu.")
                return redirect(destination)
            if (
                offered_shift.status != 'assigned'
                or offered_shift.start_time <= timezone.now()
                or offered_shift.company_id != shift.company_id
            ):
                messages.error(request, "Protisměna musí být budoucí, přiřazená vám a ze stejné provozovny.")
                return redirect(destination)

            if ShiftRequest.objects.filter(shift=offered_shift, direct_offer=True, status='pending').exists():
                messages.error(request, "Protisměna je už nabídnutá přímo kolegovi. Nejdřív nabídku stáhněte.")
                return redirect(destination)
            if has_shift_length_violation(offered_shift.start_time, offered_shift.end_time):
                messages.error(request, "Protism\u011bna nesm\u00ed p\u0159es\u00e1hnout 12 hodin.")
                return redirect(destination)
        error = _shift_request_error(request.user, shift, offered_shift)
        if error:
            messages.error(request, f"Nelze zažádat o směnu: {error}")
            return redirect(destination)
        if offered_shift and _shift_request_error(shift.user, offered_shift, shift):
            messages.error(request, "Kolega nemůže tuto protisměnu převzít. Vyberte jinou směnu.")
            return redirect(destination)

        # An earlier counter-shift can expire while the main offer remains open.
        ShiftRequest.objects.filter(
            shift=shift, accepted_by=request.user, status='pending',
            offered_shift__start_time__lte=timezone.now(),
        ).update(status='cancelled')
        try:
            shift_request, created = ShiftRequest.objects.get_or_create(
                shift=shift,
                offered_by=shift.user,
                accepted_by=request.user,
                offered_shift=offered_shift,
                status='pending',
            )
        except IntegrityError:
            created = False
        if not created:
            messages.info(request, "Žádost o tuto směnu již byla odeslána.")
            return redirect(destination)

        _notify(shift.user, "Nová žádost o směnu", f"{request.user.get_full_name() or get_company_login_name(request.user)} má zájem o vaši směnu {shift.time_range}.", exchange=shift_request)
    messages.success(request, "Žádost o převzetí směny byla odeslána.")
    return redirect(destination)


@company_required
@require_POST
def cancel_request(request, shift_id):
    destination = reverse('dashboard') + _market_return_query(request.GET)
    with transaction.atomic():
        _acquire_sqlite_write_lock()
        shift = get_object_or_404(company_shifts(request.company), id=shift_id)
        pending = company_requests(request.company).select_for_update(of=('self',)).filter(
            shift=shift, accepted_by=request.user, status='pending', direct_offer=False,
        )
        if 'request_id' in request.POST:
            pending = pending.filter(pk=_parse_int(request.POST['request_id']))
        shift_request = active_requests(pending, timezone.now()).first()
        if not shift_request:
            messages.info(request, "Původní žádost už byla vyřízena. Nic se nezměnilo.")
            return redirect(destination)
        shift_request.status = 'cancelled'
        shift_request.save(update_fields=['status'])
        _notify(
            shift.user,
            "Žádost o směnu stažena",
            f"{request.user.get_full_name() or get_company_login_name(request.user)} stáhl žádost o vaši směnu.",
            exchange=shift_request,
        )
    messages.info(request, "Vaše žádost o směnu byla zrušena.")
    return redirect(destination)


@company_required
@require_POST
def approve_request(request, request_id):
    with transaction.atomic():
        _acquire_sqlite_write_lock()
        # Two different offers may share a counter. Lock both shifts in stable
        # order before locking requests, including those closed by the winner.
        scoped = company_requests(request.company)
        ref = get_object_or_404(
            scoped.only('shift_id', 'offered_shift_id', 'offered_by_id', 'accepted_by_id'), pk=request_id,
        )
        is_manager = _is_manager(request.user)
        if request.user.pk not in (ref.offered_by_id, ref.accepted_by_id) and not is_manager:
            raise Http404
        shift_ids = {ref.shift_id}
        if ref.offered_shift_id:
            shift_ids.add(ref.offered_shift_id)
        locked = company_shifts(request.company).filter(pk__in=shift_ids).order_by('pk').select_for_update(of=('self',))
        shifts = {item.pk: item for item in locked}
        if shifts.keys() != shift_ids:
            raise Http404
        shift = shifts[ref.shift_id]
        shift_request = get_object_or_404(
            scoped.select_for_update(of=('self',)).select_related('shift', 'offered_by', 'accepted_by', 'offered_shift'),
            id=request_id, shift=shift, offered_shift_id=ref.offered_shift_id,
        )
        if shift_request.status != 'pending':
            messages.info(request, "Tato výměna už byla vyřízena.")
            return redirect('dashboard')
        is_owner = shift_request.offered_by == request.user
        is_recipient = shift_request.accepted_by == request.user
        company = shift.company
        if shift.start_time <= timezone.now() or shift_request.exchange_deadline <= timezone.now():
            messages.error(request, "Směna nebo protisměna už začala. Výměna vypršela.")
            return redirect('dashboard')

        if shift_request.direct_offer:
            if is_recipient and not shift_request.recipient_approved:
                target_profile = _get_user_profile(request.user)
                if (
                    not request.user.is_active
                    or not target_profile
                    or not target_profile.is_active
                    or target_profile.company_id != shift.company_id
                    or shift.status != 'assigned'
                ):
                    messages.error(request, "Tuto nabídku již nelze přijmout.")
                    return redirect('dashboard')
                error = _shift_request_error(request.user, shift)
                if error:
                    messages.error(request, f"Nabídku nelze přijmout: {error}")
                    return redirect('dashboard')
                shift_request.recipient_approved = True
                shift_request.save(update_fields=['recipient_approved'])
                if company.manager_approval_required:
                    _close_other_invitations(shift_request)
                    for manager in active_managers(company):
                        _notify(manager, "Přímá nabídka čeká na schválení",
                                "Kolega nabídku přijal; je potřeba finální schválení manažera.", exchange=shift_request)
                    messages.success(request, "Nabídka přijata; čeká na finální schválení manažera.")
                    return redirect('dashboard')
            elif is_manager and company.manager_approval_required:
                if not shift_request.recipient_approved:
                    messages.error(request, "Nejprve musí nabídku přijmout oslovený kolega.")
                    return redirect('dashboard')
            elif is_recipient:
                messages.info(request, "Tuto přímou nabídku jste již přijali.")
                return redirect('dashboard')
            else:
                messages.error(request, "Přímou nabídku může přijmout pouze oslovený kolega.")
                return redirect('dashboard')
        elif not is_owner and not is_manager:
            messages.error(request, "Nemáte oprávnění schválit tuto žádost.")
            return redirect('dashboard')
        elif is_owner and company.manager_approval_required:
            if shift_request.owner_approved and not is_manager:
                messages.info(request, "Vaše potvrzení již bylo zaznamenáno; žádost čeká na manažera.")
                return redirect('dashboard')
            if not shift_request.owner_approved:
                shift_request.owner_approved = True
                shift_request.owner_approved_at = timezone.now()
                shift_request.save(update_fields=['owner_approved', 'owner_approved_at'])
                for manager in active_managers(company):
                    _notify(manager, "Žádost čeká na manažera",
                            "Výměna směny potřebuje finální schválení manažera.", exchange=shift_request)
                messages.success(request, "Potvrzení vlastníkem směny bylo uložené; žádost čeká na manažera.")
                return redirect('dashboard')
        elif is_manager and company.manager_approval_required and not shift_request.owner_approved:
            messages.error(request, "Nejprve musí žádost potvrdit vlastník směny.")
            return redirect('dashboard')

        if shift_request.direct_offer and shift.status != 'assigned':
            messages.error(request, "Tuto přímou nabídku již nelze přijmout.")
            return redirect('dashboard')
        if not shift_request.direct_offer and shift.status not in ('offered', 'assigned'):
            messages.error(request, "Směnu již nelze převést (není v nabídce nebo již proběhla).")
            return redirect('dashboard')

        error = _finalize_shift_request(shift_request, shift, request.user)
        if error:
            messages.error(request, error)
            return redirect('dashboard')

    messages.success(request, f"Směna byla předána uživateli {get_company_login_name(shift_request.accepted_by)}.")
    return redirect('dashboard')


@company_required
@require_POST
def reject_request(request, request_id):
    with transaction.atomic():
        _acquire_sqlite_write_lock()
        shift_request = get_object_or_404(
            company_requests(request.company).select_for_update(of=('self',)).select_related(
                'shift', 'offered_shift', 'offered_by', 'accepted_by',
            ),
            id=request_id,
        )
        is_manager = _is_manager_for_company(request.user, shift_request.shift.company)
        authorized = (
            shift_request.accepted_by == request.user or is_manager
            if shift_request.direct_offer
            else shift_request.offered_by == request.user or is_manager
        )
        if not authorized:
            messages.error(request, "Nemáte oprávnění zamítnout tuto žádost.")
            return redirect('dashboard')
        if shift_request.status != 'pending' or shift_request.exchange_deadline <= timezone.now():
            messages.info(request, "Tato výměna už byla vyřízena nebo vypršela.")
            return redirect('dashboard')

        owner_withdrawing_approval = bool(
            not shift_request.direct_offer
            and shift_request.owner_approved
            and shift_request.offered_by_id == request.user.id
        )
        shift_request.status = 'cancelled' if owner_withdrawing_approval else 'rejected'
        shift_request.save()
        reviewer = shift_request.accepted_by if shift_request.direct_offer else shift_request.offered_by
        if is_manager and reviewer != request.user:
            for person in (shift_request.offered_by, shift_request.accepted_by):
                if person != request.user:
                    _notify(person, "Výměna zamítnuta", f"Manažer zamítl výměnu směny {shift_request.shift.time_range}.", exchange=shift_request)
        elif shift_request.direct_offer:
            _notify(shift_request.offered_by, "P\u0159\u00edm\u00e1 nab\u00eddka odm\u00edtnuta", "Osloven\u00fd kolega va\u0161i nab\u00eddku odm\u00edtl.", exchange=shift_request)
        elif owner_withdrawing_approval:
            _notify(shift_request.accepted_by, "Potvrzen\u00ed sm\u011bny bylo zru\u0161eno", "Vlastn\u00edk sm\u011bny odvolal sv\u00e9 potvrzen\u00ed. M\u016f\u017eete po\u017e\u00e1dat znovu pozd\u011bji.", exchange=shift_request)
        else:
            _notify(shift_request.accepted_by, "Sm\u011bna zam\u00edtnuta", "Va\u0161e \u017e\u00e1dost o sm\u011bnu byla zam\u00edtnuta.", exchange=shift_request)
        _log_shift_action(
            shift_request.shift,
            'cancelled_request' if owner_withdrawing_approval else 'rejected',
            performed_by=request.user,
            from_user=shift_request.offered_by,
            to_user=shift_request.accepted_by,
        )
    if owner_withdrawing_approval:
        messages.info(request, "Va\u0161e potvrzen\u00ed bylo zru\u0161eno a \u017e\u00e1dost uzav\u0159ena.")
    else:
        messages.info(request, f"\u017d\u00e1dost u\u017eivatele {get_company_login_name(shift_request.accepted_by)} byla zam\u00edtnuta.")
    return redirect('dashboard')


@company_required
@require_POST
def create_shift_template(request):
    profile = _get_user_profile(request.user)
    if not _is_manager(request.user):
        messages.error(request, "Šablony směn může spravovat manažer provozovny.")
        return redirect('dashboard')

    form = ShiftTemplateForm(request.POST, manager_profile=profile)
    if not form.is_valid():
        invalid_field, field_errors = next(iter(form.errors.items()))
        field_label = form.fields.get(invalid_field).label if invalid_field in form.fields else ''
        message = field_errors[0]
        messages.error(request, f'{field_label}: {message}' if field_label else message)
        return redirect('dashboard')

    data = form.cleaned_data
    if ShiftTemplate.objects.filter(company=profile.company, name__iexact=data['name']).exists():
        messages.error(request, "Šablona s tímto názvem už existuje.")
        return redirect('dashboard')
    try:
        with transaction.atomic():
            ShiftTemplate.objects.create(
                company=profile.company,
                employee=data['employee_id'],
                created_by=request.user,
                name=data['name'],
                weekdays=data['weekdays'],
                start_time=data['start_time'],
                end_time=data['end_time'],
                note=data['note'],
                position=data['position'],
            )
    except IntegrityError:
        messages.error(request, "Šablona s tímto názvem už existuje.")
        return redirect('dashboard')
    messages.success(request, f"Týdenní šablona „{data['name']}“ byla uložena.")
    return redirect('dashboard')


@company_required
@require_POST
def generate_template_shifts(request, template_id):
    profile = _get_user_profile(request.user)
    if not _is_manager(request.user):
        messages.error(request, "Opakované směny může plánovat manažer provozovny.")
        return redirect('dashboard')

    template = get_object_or_404(
        ShiftTemplate.objects.select_related('employee', 'company', 'position'),
        Q(position__isnull=True) | Q(position__company=request.company),
        id=template_id,
        company=profile.company,
        employee__profile__company=request.company,
        is_active=True,
    )
    start_date = _parse_local_date(request.POST.get('start_date'))
    end_date = _parse_local_date(request.POST.get('end_date'))
    if (
        not start_date
        or not end_date
        or start_date < timezone.localdate()
        or end_date < start_date
        or (end_date - start_date).days > 83
    ):
        messages.error(request, "Zadejte platný budoucí rozsah dlouhý nejvýše 12 týdnů.")
        return redirect('dashboard')

    created_count = 0
    skipped_count = 0
    current_date = start_date
    with transaction.atomic():
        _acquire_sqlite_write_lock()
        _lock_sqlite_rows(User.objects.filter(pk=template.employee_id), 'last_login')
        _lock_users(template.employee)
        while current_date <= end_date:
            if current_date.weekday() in template.weekdays:
                shift_end_date = current_date + timedelta(days=1) if template.end_time <= template.start_time else current_date
                start_value = datetime.combine(current_date, template.start_time).strftime('%Y-%m-%dT%H:%M')
                end_value = datetime.combine(shift_end_date, template.end_time).strftime('%Y-%m-%dT%H:%M')
                occurrence_start = timezone.make_aware(datetime.combine(current_date, template.start_time))
                if occurrence_start <= timezone.now():
                    skipped_count += 1
                else:
                    form = ShiftCreateForm({
                        'employee_id': str(template.employee_id),
                        'start_time': start_value,
                        'end_time': end_value,
                        'note': template.note,
                        'position': str(template.position_id or ''),
                    }, manager_profile=profile)
                    if form.is_valid():
                        shift = form.save()
                        _log_shift_action(shift, 'created', performed_by=request.user, to_user=shift.user)
                        _notify(shift.user, "Nová naplánovaná směna", "Manažer vám přiřadil novou směnu z týdenní šablony.", shift=shift)
                        created_count += 1
                    else:
                        skipped_count += 1
            current_date += timedelta(days=1)

    if created_count:
        messages.success(request, f"Vytvořeno směn: {created_count}. Přeskočeno kvůli kolizi nebo limitu: {skipped_count}.")
    else:
        messages.warning(request, "V zadaném období se nepodařilo vytvořit žádnou směnu. Zkontrolujte kolize a limity zaměstnance.")
    return redirect('dashboard')


@company_required
@require_POST
def delete_shift_template(request, template_id):
    profile = _get_user_profile(request.user)
    if not _is_manager(request.user):
        messages.error(request, "Šablony směn může spravovat manažer provozovny.")
        return redirect('dashboard')
    template = get_object_or_404(ShiftTemplate, id=template_id, company=profile.company)
    template.delete()
    messages.info(request, "Šablona směn byla odstraněna.")
    return redirect('dashboard')


@company_required
@never_cache
def export_calendar_ics(request):
    now = timezone.now()
    shifts = company_shifts(request.company).filter(
        user=request.user,
        end_time__gte=now,
    ).select_related('company', 'position').order_by('start_time')

    def escape_ics(value):
        return (value or '').replace('\\', '\\\\').replace(';', r'\;').replace(',', r'\,').replace('\r\n', '\n').replace('\r', '\n').replace('\n', r'\n')

    lines = [
        'BEGIN:VCALENDAR',
        'VERSION:2.0',
        'PRODID:-//ShiftSwap//Shift Calendar//CS',
        'CALSCALE:GREGORIAN',
        'METHOD:PUBLISH',
    ]
    stamp = now.astimezone(datetime_timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    for shift in shifts:
        start = shift.start_time.astimezone(datetime_timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        end = shift.end_time.astimezone(datetime_timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        summary = shift.note or (shift.position.name if shift.position else 'Směna')
        details = []
        if shift.position:
            details.append(f"Pozice: {shift.position.name}")
        if shift.note:
            details.append(shift.note)
        lines.extend([
            'BEGIN:VEVENT',
            f'UID:shiftswap-shift-{shift.pk}@local',
            f'DTSTAMP:{stamp}',
            f'DTSTART:{start}',
            f'DTEND:{end}',
            f'SUMMARY:{escape_ics(summary)}',
            f'DESCRIPTION:{escape_ics("; ".join(details))}',
            f'LOCATION:{escape_ics(shift.company.name)}',
            'END:VEVENT',
        ])
    lines.append('END:VCALENDAR')
    response = HttpResponse('\r\n'.join(lines) + '\r\n', content_type='text/calendar; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="shiftswap-smeny.ics"'
    return response


@company_required
@require_POST
def create_shift(request):
    user_profile = _get_user_profile(request.user)
    if not _is_manager(request.user):
        messages.error(request, "Směny může vytvářet pouze manažer.")
        return redirect('dashboard')
    employee_id = _parse_int(request.POST.get('employee_id'))
    with transaction.atomic():
        _acquire_sqlite_write_lock()
        employee = User.objects.filter(pk=employee_id, profile__company=request.company).first()
        _lock_users(employee)
        form = ShiftCreateForm(request.POST, manager_profile=user_profile)
        if form.is_valid():
            created_shift = form.save()
            _log_shift_action(created_shift, 'created', performed_by=request.user, to_user=created_shift.user)
            _notify(created_shift.user, "Nová naplánovaná směna", "Manažer vám přiřadil novou směnu.", shift=created_shift)
            messages.success(request, f"Nová směna byla přiřazena zaměstnanci {get_company_login_name(created_shift.user)}.")
        else:
            for error_list in form.errors.values():
                for err in error_list:
                    messages.error(request, err)
                    break
                break
    return redirect('dashboard')


@company_required
@require_POST
def update_shift(request, shift_id):
    if not _is_manager(request.user):
        messages.error(request, "Nemáte oprávnění upravit tuto směnu.")
        return _redirect_to_manager_panel(request)
    shifts = company_shifts(request.company).filter(pk=shift_id)
    with transaction.atomic():
        _acquire_sqlite_write_lock()
        _lock_sqlite_rows(shifts, 'start_time')
        shift = get_object_or_404(
            shifts.select_for_update().select_related('company', 'user'),
            id=shift_id,
        )
        if _shift_changed(request, shift):
            messages.warning(request, SHIFT_CHANGED)
            return _redirect_to_manager_panel(request)

        start_time = _parse_iso_param(request.POST.get('start_time', ''))
        end_time = _parse_iso_param(request.POST.get('end_time', ''))
        if not start_time or not end_time or end_time <= start_time:
            messages.error(request, "Neplatný časový rozsah směny.")
            return _redirect_to_manager_panel(request)

        end_time = clamp_shift_end_time(start_time, end_time)

        target_id = _parse_int(request.POST.get('employee_id'))
        if target_id is None:
            messages.error(request, "Vyberte platného zaměstnance.")
            return _redirect_to_manager_panel(request)
        target = get_object_or_404(User, id=target_id, profile__company=request.company)
        _lock_users(shift.user, target)
        target_profile = _get_user_profile(target)
        if not _user_belongs_to_company(target, request.company):
            messages.error(request, "Zaměstnanec musí být aktivní a z této provozovny.")
            return _redirect_to_manager_panel(request)

        raw_position_id = request.POST.get('position') or None
        position_id = None
        if raw_position_id:
            parsed_position_id = _parse_int(raw_position_id)
            if parsed_position_id is None:
                messages.error(request, "Vybraná pozice neexistuje.")
                return _redirect_to_manager_panel(request)
            position = get_object_or_404(Position, id=parsed_position_id, company=shift.company)
            position_id = position.pk
            if not target_profile.positions.filter(id=position.id).exists():
                messages.error(request, "Zaměstnanec nemá kvalifikaci pro vybranou pozici.")
                return _redirect_to_manager_panel(request)

        if has_overlapping_shift(target, start_time, end_time, exclude_shift_id=shift.id):
            messages.error(request, "Nový čas se překrývá s jinou směnou zaměstnance.")
            return _redirect_to_manager_panel(request)
        if has_rest_violation(target, start_time, end_time, exclude_shift_id=shift.id):
            messages.error(request, "Mezi směnami zaměstnance by nebyl dodržen minimální odpočinek.")
            return _redirect_to_manager_panel(request)
        if has_weekly_limit_violation(target, start_time, end_time, exclude_shift_id=shift.id):
            messages.error(request, "Zaměstnanec by překročil maximální týdenní dotaci.")
            return _redirect_to_manager_panel(request)
        previous_owner = shift.user
        changed_for_requests = (
            shift.start_time != start_time
            or shift.end_time != end_time
            or shift.user_id != target.id
            or shift.position_id != position_id
        )
        reminder_schedule_changed = (
            shift.start_time != start_time
            or shift.end_time != end_time
            or shift.user_id != target.id
        )
        if changed_for_requests:
            _cancel_pending_shift_requests(
                shift,
                "Žádost o směnu zrušena",
                "Manažer změnil čas, vlastníka nebo pozici směny; původní žádost byla zrušena.",
            )
        if shift.user_id != target.pk or min(shift.start_time, start_time) <= timezone.now():
            shift.status = 'assigned'
        shift.start_time = start_time
        shift.end_time = end_time
        shift.user = target
        shift.note = (request.POST.get('note') or '').strip()
        shift.position_id = position_id
        if reminder_schedule_changed:
            shift.reminder_sent_at = None
        shift.save()
        _notify(target, "Směna upravena", "Manažer upravil vaši naplánovanou směnu.", shift=shift)
        if previous_owner != target:
            _notify(previous_owner, "Směna přeřazena", "Manažer přeřadil vaši směnu jinému zaměstnanci.")
        _log_shift_action(shift, 'edited', performed_by=request.user, from_user=previous_owner, to_user=target)
    messages.success(request, "Směna byla upravena.")
    return _redirect_to_manager_panel(request)


@company_required
@require_POST
def delete_shift(request, shift_id):
    if not _is_manager(request.user):
        messages.error(request, "Nemáte oprávnění smazat tuto směnu.")
        return _redirect_to_manager_panel(request)
    with transaction.atomic():
        _acquire_sqlite_write_lock()
        shift = get_object_or_404(
            company_shifts(request.company).select_for_update().select_related('company', 'user'),
            id=shift_id,
        )
        if _shift_changed(request, shift):
            messages.warning(request, SHIFT_CHANGED)
            return _redirect_to_manager_panel(request)
        _cancel_pending_shift_requests(
            shift,
            "Žádost o směnu zrušena",
            "Manažer odstranil jednu ze směn uvedených v žádosti; původní žádost byla zrušena.",
        )
        _notify(shift.user, "Směna zrušena", "Manažer odstranil vaši naplánovanou směnu.")
        _log_shift_action(shift, 'deleted', performed_by=request.user, from_user=shift.user)
        shift.delete()
    messages.success(request, "Směna byla smazána.")
    return _redirect_to_manager_panel(request)


@company_required
@require_POST
def update_shift_preferences(request):
    form = ShiftPreferencesForm(request.POST, prefix='prefs')
    if form.is_valid():
        profile = request.user.profile
        profile.shift_preferences = form.cleaned_data
        profile.save(update_fields=['shift_preferences'])
        messages.success(request, 'Preference směn byly uloženy.' if form.cleaned_data else 'Preference směn byly zrušeny.')
    else:
        messages.error(request, 'Preference směn se nezměnily. Obnovte stránku a zkuste výběr znovu.')
    return redirect('dashboard')


@company_required
@require_POST
@sensitive_post_parameters('current_password')
def update_profile(request):
    user = request.user
    email = (request.POST.get('email') or '').strip()
    email_changed = email != user.email
    if email_changed:
        try:
            validate_email(email)
        except ValidationError:
            messages.error(request, 'Zadejte platnou e-mailovou adresu.')
            return redirect('dashboard')
        key = digest('reauth', user.pk)
        if reserve(key, 5) or not user.check_password(request.POST.get('current_password', '')):
            messages.error(request, 'Změna e-mailu vyžaduje současné heslo. Po více pokusech chvíli počkejte.')
            return redirect('dashboard')
        clear_limit(key)
    user.first_name = (request.POST.get('first_name') or '').strip()
    user.last_name = (request.POST.get('last_name') or '').strip()
    if len(user.first_name) > 150 or len(user.last_name) > 150 or len(email) > 254:
        messages.error(request, 'Jméno nebo e-mail je příliš dlouhý.')
        return redirect('dashboard')
    user.email = email
    with transaction.atomic():
        user.save(update_fields=['first_name', 'last_name', 'email'])
        if email_changed:
            record(Kind.EMAIL_CHANGED, user)
    messages.success(request, "Profil byl aktualizován.")
    return redirect('dashboard')


@company_required
@never_cache
@sensitive_post_parameters()
def password_change(request):
    form = PasswordChangeForm(request.user)
    if request.method == 'POST':
        key = digest('reauth', request.user.pk)
        wait = reserve(key, 5)
        if wait:
            messages.error(request, f'Další pokus o změnu hesla bude možný za {wait} s.')
            return redirect('dashboard')
        form = PasswordChangeForm(request.user, request.POST)
        if form.is_valid():
            clear_limit(key)
            with transaction.atomic():
                user = form.save()
                record(Kind.PASSWORD_CHANGED, user)
            update_session_auth_hash(request, user)
            messages.success(request, "Heslo bylo změněno.")
            return redirect('dashboard')
        if 'old_password' not in form.errors:
            clear_limit(key)
    return render(request, 'core/password.html', {'form': form, 'mode': 'change'})


@company_required
@require_POST
def manage_employee(request, user_id):
    if not _is_manager(request.user):
        return redirect('dashboard')
    is_active = request.POST.get('is_active') == '1'
    with transaction.atomic():
        _acquire_sqlite_write_lock()
        target = get_object_or_404(
            User.objects.select_for_update().select_related('profile'),
            pk=user_id, profile__company=request.company, profile__role='employee',
            is_staff=False, is_superuser=False,
        )
        target_profile = target.profile
        position_ids = {_parse_int(value) for value in request.POST.getlist('positions')}
        positions = list(Position.objects.filter(company=request.company, pk__in=position_ids))
        if len(positions) != len(position_ids):
            messages.error(request, "Vyberte pouze platné pozice své firmy.")
            return redirect('dashboard')
        active_changed = target_profile.is_active != is_active or target.is_active != is_active
        previous_positions = set(target_profile.positions.values_list('pk', flat=True))
        target_profile.is_active = is_active
        target_profile.save(update_fields=['is_active'])
        target.is_active = is_active
        target.save(update_fields=['is_active'])
        if not is_active:
            revoke_all(target)
            company_shifts(request.company).filter(user=target, status='offered').update(status='assigned')
            requests = list(company_requests(request.company).select_for_update(of=('self',)).filter(
                Q(offered_by=target) | Q(accepted_by=target) | Q(offered_shift__user=target),
                status='pending',
            ).select_related('offered_by', 'accepted_by'))
            for shift_request in requests:
                shift_request.status = 'cancelled'
                shift_request.save(update_fields=['status'])
                counterpart = (
                    shift_request.accepted_by if shift_request.offered_by_id == target.id
                    else shift_request.offered_by
                )
                _notify(counterpart, "Žádost uzavřena", "Žádost byla uzavřena kvůli deaktivaci zaměstnance.", exchange=shift_request)
        target_profile.positions.set(positions)
        if active_changed:
            record(Kind.ENABLED if is_active else Kind.DISABLED, target, actor=request.user)
        if previous_positions != position_ids:
            record(Kind.POSITIONS, target, actor=request.user)
    messages.success(request, "Nastavení zaměstnance bylo aktualizováno.")
    return redirect('dashboard')


@company_required
@require_POST
def create_employee(request):
    manager_profile = _get_user_profile(request.user)
    if not _is_manager(request.user):
        messages.error(request, "Zaměstnance může vytvářet pouze manažer přiřazený k provozovně.")
        return redirect('dashboard')
    username = (request.POST.get('username') or '').strip()
    email = (request.POST.get('email') or '').strip()
    first_name = (request.POST.get('first_name') or '').strip()
    last_name = (request.POST.get('last_name') or '').strip()
    if not username or not email:
        messages.error(request, "Vyplňte uživatelské jméno i e-mail pro zaslání pozvánky.")
        return redirect('dashboard')
    try:
        for field, value in (
            ('username', username), ('email', email),
            ('first_name', first_name), ('last_name', last_name),
        ):
            User._meta.get_field(field).run_validators(value)
    except ValidationError as error:
        messages.error(request, error.messages[0])
        return redirect('dashboard')
    if Profile.objects.filter(company=manager_profile.company, login_name=username).exists():
        messages.error(request, "Toto přihlašovací jméno už ve vaší firmě existuje.")
        return redirect('dashboard')
    try:
        with transaction.atomic():
            user = User.objects.create_user(
                username=_new_internal_username(),
                email=email,
                password=get_random_string(50),
                first_name=first_name,
                last_name=last_name,
            )
            Profile.objects.create(
                user=user,
                company=manager_profile.company,
                login_name=username,
                role='employee',
            )
            record(Kind.CREATED, user, actor=request.user)
    except IntegrityError:
        messages.error(request, "Toto přihlašovací jméno už ve vaší firmě existuje.")
        return redirect('dashboard')
    reset_form = EmployeeInvitationForm(user)
    if reset_form.is_valid():
        try:
            reset_form.save(
                request=request,
                use_https=request.is_secure(),
                email_template_name='core/registration/password_reset_email.txt',
                html_email_template_name='core/registration/password_reset_email.html',
                subject_template_name='core/registration/password_reset_subject.txt',
            )
        except (SMTPException, OSError):
            logger.exception("Could not send account invitation to user %s", user.pk)
            messages.error(request, "Účet byl vytvořen, ale pozvánku se nepodařilo odeslat. Zkontrolujte nastavení e-mailu a odešlete reset hesla znovu.")
            return redirect('dashboard')
    else:
        user.delete()
        messages.error(request, "Pozvánku nelze vytvořit pro zadaný účet.")
        return redirect('dashboard')
    messages.success(request, f"Účet zaměstnance {username} byl vytvořen a pozvánka odeslána.")
    return redirect('dashboard')


@company_required
@require_POST
def create_position(request):
    profile = _get_user_profile(request.user)
    name = (request.POST.get('name') or '').strip()
    if not _is_manager(request.user):
        messages.error(request, "Pozice může spravovat pouze manažer přiřazený k provozovně.")
        return redirect('dashboard')
    if not name or len(name) > Position._meta.get_field('name').max_length:
        messages.error(request, "Zadejte název pozice o délce 1 až 100 znaků.")
    else:
        with transaction.atomic():
            _acquire_sqlite_write_lock()
            position, created = Position.objects.get_or_create(company=profile.company, name=name)
        messages.success(request, "Pozice byla přidána." if created else "Tato pozice již existuje.")
    return redirect('dashboard')


@company_required
@require_POST
def delete_position(request, position_id):
    profile = _get_user_profile(request.user)
    if not _is_manager(request.user):
        messages.error(request, "Pozice může spravovat pouze manažer přiřazený k provozovně.")
        return redirect('dashboard')
    with transaction.atomic():
        _acquire_sqlite_write_lock()
        position = get_object_or_404(Position, id=position_id, company=profile.company)
        position.delete()
    messages.success(request, "Pozice byla odstraněna.")
    return redirect('dashboard')


@company_required
@require_POST
def update_company_settings(request):
    profile = _get_user_profile(request.user)
    if not _is_manager(request.user):
        messages.error(request, "Nastavení provozovny může měnit pouze její manažer.")
        return redirect('dashboard')
    try:
        min_rest = int(request.POST.get('minimum_rest_hours', ''))
        max_weekly = int(request.POST.get('maximum_weekly_hours', ''))
    except (TypeError, ValueError):
        messages.error(request, "Limity musí být zadané jako celá čísla.")
        return redirect('dashboard')
    if not 0 <= min_rest <= 24 or not 1 <= max_weekly <= 168:
        messages.error(request, "Odpočinek musí být 0–24 hodin a týdenní limit 1–168 hodin.")
        return redirect('dashboard')
    with transaction.atomic():
        _acquire_sqlite_write_lock()
        company = Company.objects.select_for_update().get(pk=profile.company_id)
        company.manager_approval_required = request.POST.get('manager_approval_required') == 'on'
        company.minimum_rest_hours = min_rest
        company.maximum_weekly_hours = max_weekly
        company.save(update_fields=['manager_approval_required', 'minimum_rest_hours', 'maximum_weekly_hours'])
    messages.success(request, "Nastavení provozovny bylo uloženo.")
    return redirect('dashboard')


@require_GET
def app_worker(request):
    return FileResponse(
        (settings.BASE_DIR / 'core' / 'sw.js').open('rb'),
        content_type='application/javascript',
    )


@company_required
@require_GET
def exchange_updates(request):
    unread = Notification.objects.filter(user=request.user, is_read=False)
    latest = inbox.items_for(unread, 10)
    now = timezone.now()
    market_count, market_version = market_snapshot(_market_shifts(request.user, now))
    visible = Q(offered_by=request.user) | Q(accepted_by=request.user)
    if _is_manager(request.user):
        visible |= team_condition(request.user)
    rows = active_requests(company_requests(request.company), now).filter(visible).values_list(
        'pk', 'owner_approved', 'recipient_approved',
    )
    return JsonResponse({
        'exchanges': exchange_version(rows, request.company),
        'user': request.user.pk,
        'now': now,
        'unread': unread.count(),
        'items': list(latest),
        'offers': market_count,
        'marketVersion': market_version,
    })


class CompanyActivationToken(PasswordResetTokenGenerator):
    key_salt = 'core.company_activation'

    def _make_hash_value(self, user, timestamp):
        return f'{super()._make_hash_value(user, timestamp)}:{user.is_active}:{user.profile.company_id}'


activation_tokens = CompanyActivationToken()


@never_cache
@sensitive_post_parameters('password1', 'password2')
def register_company(request):
    if request.method == 'POST':
        form = CompanyRegistrationForm(request.POST)
        if form.is_valid() and not settings.DEBUG and not settings.EMAIL_HOST:
            form.add_error(None, 'Registraci zatím nelze dokončit, protože není nastavené odesílání e-mailů.')
            return render(request, 'core/company_registration.html', {'form': form})
        if form.is_valid():
            data = form.cleaned_data
            try:
                with transaction.atomic():
                    company = Company.objects.create(name=data['company_name'])
                    user = User.objects.create_user(
                        username=_new_internal_username(),
                        email=data['email'],
                        password=data['password1'],
                        first_name=data['first_name'].strip(),
                        last_name=data['last_name'].strip(),
                        is_active=False,
                    )
                    Profile.objects.create(
                        user=user,
                        company=company,
                        login_name=data['username'],
                        role='manager',
                        is_active=False,
                    )
            except IntegrityError:
                form.add_error(None, 'Registraci se nepodařilo uložit. Zkuste to prosím znovu.')
            else:
                uid = urlsafe_base64_encode(str(user.pk).encode())
                token = activation_tokens.make_token(user)
                activation_url = request.build_absolute_uri(reverse(
                    'activate_company',
                    kwargs={'uidb64': uid, 'token': token},
                ))
                email_body = (
                    f"Dobrý den, {user.first_name},\n\n"
                    f"Potvrďte e-mail a aktivujte firmu {company.name}:\n{activation_url}\n\n"
                    f"Kód firmy: {company.code}\n"
                    f"Vaše přihlašovací jméno: {data['username']}\n"
                )
                try:
                    sent_count = send_mail(
                        'Potvrzení registrace firmy — Smart Shift-Swap',
                        email_body,
                        settings.DEFAULT_FROM_EMAIL,
                        [data['email']],
                        fail_silently=False,
                    )
                    if sent_count != 1:
                        raise SMTPException('The company activation email was not accepted.')
                except (SMTPException, OSError):
                    logger.exception('Could not send company activation email for company %s', company.pk)
                    user.delete()
                    company.delete()
                    form.add_error(None, 'Ověřovací e-mail se nepodařilo odeslat. Zkontrolujte adresu a zkuste to znovu.')
                else:
                    return render(request, 'core/company_registration_sent.html', {
                        'company': company,
                        'activation_url': activation_url if settings.DEBUG and request.META.get('REMOTE_ADDR') in ('127.0.0.1', '::1') else '',
                    })
    else:
        form = CompanyRegistrationForm()

    return render(request, 'core/company_registration.html', {'form': form})


@never_cache
@require_http_methods(['GET', 'POST'])
def activate_company(request, uidb64, token):
    try:
        user_id = force_str(urlsafe_base64_decode(uidb64))
        user = User.objects.get(pk=user_id)
    except (TypeError, ValueError, OverflowError, User.DoesNotExist):
        user = None

    profile = _get_user_profile(user) if user else None
    if (user and profile and profile.company_id and profile.role == 'manager'
            and not user.is_active and not profile.is_active and activation_tokens.check_token(user, token)):
        if request.method == 'GET':
            return render(request, 'core/company_activation_confirm.html', {'company': profile.company})
        with transaction.atomic():
            if not User.objects.filter(pk=user.pk, is_active=False).update(is_active=True):
                return render(request, 'core/company_activation_invalid.html', status=400)
            Profile.objects.filter(pk=profile.pk).update(is_active=True)
            record(Kind.ENABLED, user)
        messages.success(request, 'E-mail je ověřený. Firma je aktivní a můžete se přihlásit.')
        if request.user.is_authenticated and request.user.pk != user.pk:
            messages.info(request, 'Stále jste přihlášeni k původní firmě. Pro přepnutí účtu se odhlaste a přihlaste jako nový manažer.')
        return redirect('login')

    return render(request, 'core/company_activation_invalid.html', status=400)


def login_view(request):
    if not settings.DEBUG or request.META.get('REMOTE_ADDR') not in ('127.0.0.1', '::1'):
        return sign_in(request)
    demo_code = _demo_company_code()
    return sign_in(request, demo={
        'show_demo_login': bool(demo_code),
        'demo_company_code': demo_code,
        'test_company_code': _demo_test_company_code(),
    })


@require_POST
def logout_view(request):
    logout(request)
    return redirect('login')


@company_required
@require_GET
def security_events(request, *, team=False):
    if team and not _is_manager(request.user):
        raise PermissionDenied
    events = SecurityEvent.objects.filter(company=request.company)
    if not team:
        events = events.filter(account_id=request.user.pk)

    category = request.GET.get('category', '')
    if category == 'alerts':
        events = events.filter(kind__in=SecurityEvent.ALERTS)
    elif category == 'failed':
        events = events.filter(kind__in=[Kind.PASSWORD_FAILED, Kind.FACTOR_FAILED])
    elif category == 'login':
        events = events.filter(kind=Kind.LOGIN)
    elif category == 'accounts':
        events = events.exclude(kind__in=[
            Kind.LOGIN, Kind.PASSWORD_FAILED, Kind.FACTOR_FAILED, *SecurityEvent.ALERTS,
        ])
    else:
        category = ''
    return render(request, 'core/security_events.html', {
        'team': team,
        'company': request.company,
        'category': category,
        'events': Paginator(events, 20).get_page(request.GET.get('page')),
        'query_prefix': f'category={category}&' if category else '',
    })
