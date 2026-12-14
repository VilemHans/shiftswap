from django.conf import settings
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.contrib.auth import login, logout, update_session_auth_hash
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.contrib.auth.tokens import default_token_generator
from django.core.paginator import Paginator
from django.db import IntegrityError, connection, transaction
from django.db.models import F, Q
from django.http import HttpResponse, JsonResponse
from django.urls import reverse
from django.utils.encoding import force_str
from django.utils import timezone
from django.utils.http import (
    url_has_allowed_host_and_scheme,
    urlsafe_base64_decode,
    urlsafe_base64_encode,
)
from django.utils.crypto import get_random_string
from django.utils.dateparse import parse_date, parse_datetime
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST
from django.core.mail import send_mail
from smtplib import SMTPException
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
import logging
from datetime import datetime, timedelta, timezone as datetime_timezone
from django.contrib.auth.forms import PasswordResetForm
from .forms import (
    CompanyAuthenticationForm,
    CompanyRegistrationForm,
    ShiftCreateForm,
    ShiftTemplateForm,
    clamp_shift_end_time,
    get_hours_in_period,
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
    ShiftTemplate,
    get_company_login_name,
)

logger = logging.getLogger(__name__)


def _elapsed_hours_between(start_time, end_time):
    return (
        end_time.astimezone(datetime_timezone.utc)
        - start_time.astimezone(datetime_timezone.utc)
    ).total_seconds() / 3600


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
        company__isnull=False,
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
    profile = _get_user_profile(user)
    return bool(
        user.is_active
        and profile
        and profile.is_active
        and profile.role == 'manager'
        and (profile.company_id is not None or user.is_superuser)
    )


def _is_manager_for_company(user, company):
    profile = _get_user_profile(user)
    if not user.is_active or not profile or not profile.is_active or profile.role != 'manager':
        return False
    return profile.company_id == company.id or (profile.company_id is None and user.is_superuser)


def _user_belongs_to_company(user, company):
    profile = _get_user_profile(user)
    if profile:
        return profile.is_active and profile.company_id == company.id
    company_ids = list(Company.objects.order_by('pk').values_list('pk', flat=True)[:2])
    return len(company_ids) == 1 and company_ids[0] == company.id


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
        shift_summary=f"{date_str}{note_part}",
    )


def _notify(user, title, message):
    if not user:
        return
    Notification.objects.create(user=user, title=title, message=message)
    if user.email:
        email = user.email
        user_id = user.pk

        def send_notification_email():
            try:
                send_mail(title, message, settings.DEFAULT_FROM_EMAIL, [email], fail_silently=False)
            except (SMTPException, OSError):
                logger.exception("Could not email notification to user %s", user_id)

        transaction.on_commit(send_notification_email)


def _user_has_position(user, shift):
    if not shift.position:
        return True
    profile = _get_user_profile(user)
    return bool(profile and profile.positions.filter(id=shift.position_id).exists())


class _ShiftValidationContext:
    """Check many candidate shifts against one prefetched employee schedule."""

    def __init__(self, user, candidates):
        self.user = user
        self.existing_shifts = []
        self.position_ids = set()
        self.minimum_rest_hours = 11
        self.maximum_weekly_hours = 40
        if not candidates:
            return

        profile = _get_user_profile(user)
        company = profile.company if profile and profile.company else Company.objects.order_by('pk').first()
        if company:
            self.minimum_rest_hours = company.minimum_rest_hours
            self.maximum_weekly_hours = company.maximum_weekly_hours
        if profile:
            self.position_ids = set(profile.positions.values_list('id', flat=True))

        first_week = get_week_start(min(shift.start_time for shift in candidates))
        last_end = max(shift.end_time for shift in candidates)
        last_week = get_week_start(last_end - timedelta(microseconds=1))
        schedule_start = first_week - timedelta(days=1)
        schedule_end = last_week + timedelta(days=8)
        self.existing_shifts = list(Shift.objects.filter(
            user=user,
            start_time__lt=schedule_end,
            end_time__gt=schedule_start,
        ).order_by('start_time'))

    def error(self, shift, offered_shift=None):
        if has_shift_length_violation(shift.start_time, shift.end_time):
            return "Délka směny nesmí přesáhnout 12 hodin."

        excluded_id = offered_shift.id if offered_shift else None
        rest = timedelta(hours=self.minimum_rest_hours)
        for existing in self.existing_shifts:
            if existing.id == excluded_id:
                continue
            if existing.start_time < shift.end_time and existing.end_time > shift.start_time:
                return "Časová kolize s již naplánovanou směnou."
            if shift.end_time <= existing.start_time:
                if existing.start_time - shift.end_time < rest:
                    return "Směna porušuje minimální dobu odpočinku."
            elif shift.start_time >= existing.end_time:
                if shift.start_time - existing.end_time < rest:
                    return "Směna porušuje minimální dobu odpočinku."

        week_start = get_week_start(shift.start_time)
        last_week_start = get_week_start(shift.end_time - timedelta(microseconds=1))
        while week_start <= last_week_start:
            week_end = week_start + timedelta(days=7)
            proposed_start = max(shift.start_time, week_start)
            proposed_end = min(shift.end_time, week_end)
            proposed_hours = _elapsed_hours_between(proposed_start, proposed_end)
            existing_hours = 0
            for existing in self.existing_shifts:
                if existing.id == excluded_id:
                    continue
                overlap_start = max(existing.start_time, week_start)
                overlap_end = min(existing.end_time, week_end)
                if overlap_start < overlap_end:
                    existing_hours += _elapsed_hours_between(overlap_start, overlap_end)
            if existing_hours + proposed_hours > self.maximum_weekly_hours:
                return "Směna by překročila maximální týdenní dotaci."
            week_start = week_end

        if shift.position_id and shift.position_id not in self.position_ids:
            return "Nemáte kvalifikaci pro tuto pracovní pozici."
        return None


def _shift_request_error(user, shift, offered_shift=None, validation_context=None):
    if validation_context is not None:
        return validation_context.error(shift, offered_shift)
    if has_shift_length_violation(shift.start_time, shift.end_time):
        return "Délka směny nesmí přesáhnout 12 hodin."
    if has_overlapping_shift(user, shift.start_time, shift.end_time, exclude_shift_id=offered_shift.id if offered_shift else None):
        return "Časová kolize s již naplánovanou směnou."
    if has_rest_violation(user, shift.start_time, shift.end_time, exclude_shift_id=offered_shift.id if offered_shift else None):
        return "Směna porušuje minimální dobu odpočinku."
    if has_weekly_limit_violation(user, shift.start_time, shift.end_time, exclude_shift_id=offered_shift.id if offered_shift else None):
        return "Směna by překročila maximální týdenní dotaci."
    if not _user_has_position(user, shift):
        return "Nemáte kvalifikaci pro tuto pracovní pozici."
    return None


def _finalize_shift_request(shift_request, shift, performed_by):
    offered_shift = None
    if shift_request.offered_shift_id:
        offered_shift = get_object_or_404(
            Shift.objects.select_for_update(),
            id=shift_request.offered_shift_id,
        )

    _lock_users(shift_request.offered_by, shift_request.accepted_by)
    owner_profile = _get_user_profile(shift_request.offered_by)
    if (
        shift.user_id != shift_request.offered_by_id
        or not shift_request.offered_by.is_active
        or (owner_profile and not owner_profile.is_active)
        or not _user_belongs_to_company(shift_request.offered_by, shift.company)
    ):
        shift_request.status = 'cancelled'
        shift_request.save(update_fields=['status'])
        _notify(shift_request.accepted_by, "Žádost uzavřena", "Vlastník nebo dostupnost směny se mezitím změnily.")
        return "Žádost byla zrušena, protože vlastník směny nebo jeho účet už neodpovídá nabídce."
    recipient_profile = _get_user_profile(shift_request.accepted_by)
    if (
        not shift_request.accepted_by.is_active
        or (recipient_profile and not recipient_profile.is_active)
        or (shift_request.direct_offer and not recipient_profile)
        or not _user_belongs_to_company(shift_request.accepted_by, shift.company)
    ):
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
            or offered_shift.end_time < timezone.now()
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
    _notify(shift_request.accepted_by, "Směna schválena", "Vaše žádost o směnu byla schválena.")
    _notify(shift_request.offered_by, "Směna schválena", "Výměna směny byla schválena.")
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
    pending = ShiftRequest.objects.filter(
        Q(shift=shift) | Q(offered_shift=shift),
        status='pending',
    ).select_for_update().select_related('accepted_by')
    for shift_request in pending:
        _notify(shift_request.accepted_by, title, message)
    pending.update(status=status)


def _parse_local_date(value):
    value = (value or '').strip()
    parsed = parse_date(value)
    if parsed:
        return parsed
    try:
        return datetime.strptime(value, '%d.%m.%Y').date()
    except (TypeError, ValueError):
        return None


@never_cache
@login_required(login_url='login')
def dashboard(request):
    now = timezone.now()
    user_profile = _get_user_profile(request.user)
    is_manager = _is_manager(request.user)

    user_shifts_qs = Shift.objects.filter(user=request.user, end_time__gte=now).order_by('start_time')
    user_shifts_all = list(user_shifts_qs)
    shifts_page = Paginator(user_shifts_qs, 10).get_page(request.GET.get('shifts_page'))
    pending_direct_offers_by_shift = {
        shift_request.shift_id: shift_request
        for shift_request in ShiftRequest.objects.filter(
            shift__in=user_shifts_all,
            offered_by=request.user,
            direct_offer=True,
            status='pending',
        ).select_related('accepted_by')
        if shift_request.shift_id
    }
    for shift in user_shifts_all:
        shift.pending_direct_offer = pending_direct_offers_by_shift.get(shift.id)
    for shift in shifts_page:
        shift.pending_direct_offer = pending_direct_offers_by_shift.get(shift.id)
    exchange_shifts = [
        shift for shift in user_shifts_all
        if shift.status == 'assigned' and not shift.pending_direct_offer
    ]

    market_shifts_qs = (
        Shift.objects.filter(status='offered', end_time__gte=now, user__is_active=True)
        .exclude(user=request.user)
        .select_related('user__profile', 'company', 'position')
        .order_by('start_time')
    )
    if user_profile and user_profile.company:
        market_shifts_qs = market_shifts_qs.filter(company=user_profile.company)
    elif not user_profile and Company.objects.count() == 1:
        market_shifts_qs = market_shifts_qs.filter(company=Company.objects.first())
    else:
        market_shifts_qs = market_shifts_qs.none()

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

    market_validation_context = None
    if hide_conflicts:
        market_candidates = list(market_shifts_qs)
        market_validation_context = _ShiftValidationContext(request.user, market_candidates)
        market_candidates = [
            shift for shift in market_candidates
            if not _shift_request_error(
                request.user,
                shift,
                validation_context=market_validation_context,
            )
        ]
        market_source = market_candidates
    else:
        market_source = market_shifts_qs
    market_page = Paginator(market_source, 10).get_page(request.GET.get('market_page'))
    if market_validation_context is None:
        market_validation_context = _ShiftValidationContext(request.user, list(market_page))

    pending_requests = ShiftRequest.objects.filter(
        offered_by=request.user,
        status='pending',
        direct_offer=False,
    ).select_related('shift', 'accepted_by', 'offered_shift')
    incoming_direct_offers = ShiftRequest.objects.filter(
        accepted_by=request.user,
        direct_offer=True,
        status='pending',
        recipient_approved=False,
    ).select_related('shift', 'offered_by', 'offered_shift').order_by('-created_at')

    # IDs směn, o které již přihlášený uživatel zažádal a žádost čeká na schválení
    user_requested_shift_ids = set(
        ShiftRequest.objects.filter(
            accepted_by=request.user,
            status='pending'
        ).values_list('shift_id', flat=True)
    )

    for shift in market_page:
        shift.is_requested = shift.id in user_requested_shift_ids
        shift.has_conflict = False if hide_conflicts else bool(_shift_request_error(
            request.user,
            shift,
            validation_context=market_validation_context,
        ))

    # Odeslané žádosti přihlášeného uživatele (přehled mých žádostí)
    my_sent_requests = ShiftRequest.objects.filter(
        Q(accepted_by=request.user, direct_offer=False)
        | Q(offered_by=request.user, direct_offer=True)
    ).select_related('shift', 'shift__user', 'offered_shift').order_by('-created_at')[:10]

    # Manažerská data (zaměstnanci provozovny + čekající výměny v provozovně + log výměn)
    company_employees = []
    colleagues = []
    company_pending_requests = []
    shift_templates = []
    swap_logs_page = None
    positions = Position.objects.none()
    if user_profile and user_profile.company:
        positions = Position.objects.filter(company=user_profile.company)
        colleagues = User.objects.filter(
            profile__company=user_profile.company,
            profile__is_active=True,
            is_active=True,
        ).exclude(id=request.user.id).select_related('profile').order_by('first_name', 'last_name', 'profile__login_name')
    manager_company = user_profile.company if is_manager else None
    if is_manager:
        if user_profile.company:
            company_employees = User.objects.filter(profile__company=user_profile.company).select_related('profile').prefetch_related('profile__positions').order_by('profile__login_name')
            shift_templates = ShiftTemplate.objects.filter(
                company=user_profile.company,
                is_active=True,
            ).select_related('employee', 'position')
            company_pending_requests = ShiftRequest.objects.filter(
                status='pending',
                shift__company=user_profile.company
            ).filter(
                (Q(direct_offer=False) & ~Q(offered_by=request.user))
                | Q(direct_offer=True, recipient_approved=True)
            ).select_related('shift', 'offered_by', 'accepted_by', 'offered_shift').order_by('-created_at')
            swap_logs_qs = ShiftSwapLog.objects.filter(
                company=user_profile.company
            ).select_related('from_user', 'to_user', 'performed_by')
        else:
            company_employees = User.objects.all().select_related('profile').prefetch_related('profile__positions').order_by('profile__login_name')
            company_pending_requests = ShiftRequest.objects.filter(
                status='pending'
            ).filter(
                (Q(direct_offer=False) & ~Q(offered_by=request.user))
                | Q(direct_offer=True, recipient_approved=True)
            ).select_related('shift', 'offered_by', 'accepted_by', 'offered_shift').order_by('-created_at')
            swap_logs_qs = ShiftSwapLog.objects.select_related('from_user', 'to_user', 'performed_by')
        swap_logs_page = Paginator(swap_logs_qs, 10).get_page(request.GET.get('logs_page'))

    week_start = get_week_start(now)
    month_start = timezone.localtime(now).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    next_month = (month_start.replace(day=28) + timedelta(days=4)).replace(day=1)
    weekly_hours = get_weekly_hours(request.user, week_start)
    monthly_hours = get_hours_in_period(request.user, month_start, next_month)
    notifications = Notification.objects.filter(user=request.user, is_read=False).order_by('-created_at')[:10]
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

    if is_manager and user_profile and user_profile.company:
        employee_hours = []
        for emp in company_employees:
            hours = get_hours_in_period(emp, month_start, next_month, company=user_profile.company)
            employee_hours.append((emp, round(hours, 1)))
        company_shifts_qs = Shift.objects.filter(
            company=user_profile.company,
            end_time__gte=now,
        ).select_related('user', 'position').order_by('start_time')
        if manager_date_from:
            company_shifts_qs = company_shifts_qs.filter(start_time__date__gte=manager_date_from)
        if manager_date_to:
            company_shifts_qs = company_shifts_qs.filter(start_time__date__lte=manager_date_to)
        if request.GET.get('manager_employee'):
            company_shifts_qs = company_shifts_qs.filter(user_id=manager_employee_id) if manager_employee_id else company_shifts_qs.none()
        if request.GET.get('manager_position'):
            company_shifts_qs = company_shifts_qs.filter(position_id=manager_position_id) if manager_position_id else company_shifts_qs.none()
        company_shifts = Paginator(company_shifts_qs, 10).get_page(request.GET.get('manager_shifts_page'))
        company_shifts_total = company_shifts.paginator.count
    else:
        employee_hours = []
        company_shifts = Shift.objects.none()
        company_shifts_total = 0

    return render(request, 'core/dashboard.html', {
        'shifts': shifts_page,
        'shifts_total': shifts_page.paginator.count,
        'shifts_query_prefix': _pagination_query_prefix(request.GET, 'shifts_page'),
        'exchange_shifts': exchange_shifts,
        'market_shifts': market_page,
        'market_total': market_page.paginator.count,
        'market_filters_active': bool(date_from or date_to or raw_position_id or hide_conflicts),
        'market_date_from': date_from,
        'market_date_to': date_to,
        'market_query_prefix': _pagination_query_prefix(request.GET, 'market_page'),
        'user_requested_shift_ids': user_requested_shift_ids,
        'pending_requests': pending_requests,
        'incoming_direct_offers': incoming_direct_offers,
        'my_sent_requests': my_sent_requests,
        'user_profile': user_profile,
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
        'notifications': notifications,
        'notifications_unread_count': Notification.objects.filter(user=request.user, is_read=False).count(),
        'weekly_hours': round(weekly_hours, 1),
        'monthly_hours': round(monthly_hours, 1),
        'employee_hours': employee_hours,
        'company_shifts': company_shifts,
        'company_shifts_total': company_shifts_total,
        'manager_shifts_query_prefix': _pagination_query_prefix(request.GET, 'manager_shifts_page'),
        'manager_shift_filters_active': manager_shift_filters_active,
        'manager_date_range_error': manager_date_range_error,
        'manager_date_from': manager_date_from,
        'manager_date_to': manager_date_to,
        'manager_company': manager_company,
    })


def _parse_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _pagination_query_prefix(query_dict, param_name):
    params = query_dict.copy()
    params.pop(param_name, None)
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
    dt = parse_datetime(value)
    if dt is None:
        try:
            dt = datetime.strptime(value.strip(), '%d.%m.%Y %H:%M')
        except (AttributeError, ValueError):
            return None
    if dt is not None and timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    return dt


@login_required(login_url='login')
def calendar_events(request):
    now = timezone.now()
    start_dt = _parse_iso_param(request.GET.get('start'))
    end_dt = _parse_iso_param(request.GET.get('end'))

    user_profile = _get_user_profile(request.user)
    manager_calendar = bool(
        _is_manager(request.user)
        and request.GET.get('all') == '1'
    )
    user_shifts_qs = Shift.objects.filter(user=request.user).select_related('position', 'company').order_by('start_time')
    if manager_calendar:
        user_shifts_qs = Shift.objects.select_related('user__profile', 'position', 'company').order_by('start_time')
        if user_profile.company:
            user_shifts_qs = user_shifts_qs.filter(company=user_profile.company)
        raw_employee_id = request.GET.get('employee')
        if raw_employee_id:
            employee_id = _parse_int(raw_employee_id)
            if employee_id is None:
                user_shifts_qs = user_shifts_qs.none()
            else:
                employee_qs = User.objects.filter(id=employee_id)
                if user_profile.company:
                    employee_qs = employee_qs.filter(profile__company=user_profile.company)
                user_shifts_qs = user_shifts_qs.filter(user_id=employee_id) if employee_qs.exists() else user_shifts_qs.none()
    if start_dt and end_dt:
        user_shifts_qs = user_shifts_qs.filter(start_time__lt=end_dt, end_time__gt=start_dt)

    user_shifts = list(user_shifts_qs)

    market_shifts_qs = (
        Shift.objects.filter(status='offered', end_time__gte=now, user__is_active=True)
        .exclude(user=request.user)
        .select_related('user__profile', 'company', 'position')
        .order_by('start_time')
    )
    if user_profile and user_profile.company:
        market_shifts_qs = market_shifts_qs.filter(company=user_profile.company)
    elif not user_profile and Company.objects.count() == 1:
        market_shifts_qs = market_shifts_qs.filter(company=Company.objects.first())
    else:
        market_shifts_qs = market_shifts_qs.none()
    if start_dt and end_dt:
        market_shifts_qs = market_shifts_qs.filter(start_time__lt=end_dt, end_time__gt=start_dt)

    user_requested_shift_ids = set(
        ShiftRequest.objects.filter(
            accepted_by=request.user,
            status='pending'
        ).values_list('shift_id', flat=True)
    )

    market_shifts = []
    market_validation_context = None
    if not manager_calendar:
        market_shifts = list(market_shifts_qs)
        market_validation_context = _ShiftValidationContext(request.user, market_shifts)

    events = []
    for shift in user_shifts:
        is_offered = shift.status == 'offered'
        status_label = "Nabídnuto k výměně" if is_offered else "Přiřazená směna"
        start_iso, end_iso, date_str = _format_shift_times(shift)
        is_past = shift.end_time < now
        owner_name = shift.user.get_full_name() or get_company_login_name(shift.user)
        shift_label = shift.note or (shift.position.name if shift.position else "Směna")
        title = (
            f"{owner_name}: {shift_label}"
            if manager_calendar
            else f"{shift.note if shift.note else 'Moje směna'}"
        )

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
                'status': shift.status,
                'statusLabel': status_label,
                'owner': owner_name if manager_calendar else get_company_login_name(request.user),
                **({'employeeId': shift.user_id} if manager_calendar else {}),
                'isOwner': not manager_calendar and shift.user_id == request.user.id,
                'isManagerEditable': manager_calendar,
                'note': shift.note or 'Bez poznámky',
                'position': shift.position.name if shift.position else '',
                'canOffer': shift.status == 'assigned' and not is_past,
                'canCancelOffer': shift.status == 'offered' and not is_past,
                'dateStr': date_str,
            }
        })

    for shift in market_shifts if not manager_calendar else []:
        is_req = shift.id in user_requested_shift_ids
        has_conflict = bool(_shift_request_error(
            request.user,
            shift,
            validation_context=market_validation_context,
        ))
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
                'status': 'requested' if is_req else 'offered',
                'statusLabel': 'Čeká na schválení' if is_req else 'K dispozici k převzetí',
                'owner': owner_name,
                'isOwner': False,
                'note': shift.note or 'Bez poznámky',
                'isRequested': is_req,
                'hasConflict': has_conflict,
                'dateStr': date_str,
            }
        })

    return JsonResponse(events, safe=False)


@login_required(login_url='login')
@require_POST
def move_calendar_shift(request, shift_id):
    profile = _get_user_profile(request.user)
    if not _is_manager(request.user):
        return JsonResponse({'error': 'Úpravy kalendáře jsou povoleny pouze manažerům.'}, status=403)

    start_time = _parse_iso_param(request.POST.get('start'))
    end_time = _parse_iso_param(request.POST.get('end'))
    if not start_time or not end_time or end_time <= start_time:
        return JsonResponse({'error': 'Neplatný čas směny.'}, status=400)

    end_time = clamp_shift_end_time(start_time, end_time)

    with transaction.atomic():
        _acquire_sqlite_write_lock()
        shifts = Shift.objects.select_for_update()
        if profile.company:
            shifts = shifts.filter(company=profile.company)
        _lock_sqlite_rows(shifts.filter(pk=shift_id), 'start_time')
        shift = get_object_or_404(shifts, id=shift_id)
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
        shift.start_time = start_time
        shift.end_time = end_time
        shift.reminder_sent_at = None
        shift.save(update_fields=['start_time', 'end_time', 'reminder_sent_at'])
        _notify(shift.user, "Směna přesunuta", "Manažer změnil čas vaší směny.")
        _log_shift_action(shift, 'edited', performed_by=request.user, from_user=previous_owner, to_user=previous_owner)

    return JsonResponse({'ok': True})


@login_required(login_url='login')
@require_POST
def offer_shift(request, shift_id):
    with transaction.atomic():
        _acquire_sqlite_write_lock()
        shift = get_object_or_404(Shift.objects.select_for_update(), id=shift_id, user=request.user)
        if shift.end_time < timezone.now():
            messages.error(request, "Nelze nabídnout již proběhlou směnu.")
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
        target_user_id = request.POST.get('target_user')
        if target_user_id:
            target = get_object_or_404(User, id=target_user_id)
            profile = _get_user_profile(target)
            if (
                target == request.user
                or not target.is_active
                or not profile
                or not profile.is_active
                or profile.company_id != shift.company_id
            ):
                messages.error(request, "Směnu lze nabídnout pouze kolegovi ze stejné provozovny.")
                return redirect('dashboard')
            error = _shift_request_error(target, shift)
            if error:
                messages.error(request, f"Nelze nabídnout směnu tomuto kolegovi: {error}")
                return redirect('dashboard')
            try:
                ShiftRequest.objects.create(
                    shift=shift,
                    offered_by=request.user,
                    accepted_by=target,
                    status='pending',
                    direct_offer=True,
                    owner_approved=True,
                    owner_approved_at=timezone.now(),
                )
            except IntegrityError:
                messages.info(request, "Přímá žádost pro tohoto kolegu již existuje.")
                return redirect('dashboard')
            _notify(target, "Přímá nabídka směny", f"{request.user.get_full_name() or get_company_login_name(request.user)} vám nabízí směnu.")
            messages.success(request, "Směna byla nabídnuta konkrétnímu kolegovi.")
            return redirect('dashboard')
        shift.status = 'offered'
        shift.save()
        _log_shift_action(shift, 'offered', performed_by=request.user, from_user=request.user)
        company_employees = User.objects.filter(profile__company=shift.company, is_active=True).exclude(id=request.user.id)
        for employee in company_employees:
            _notify(employee, "Nová směna na burze", "Kolega nabídl směnu na burzu.")
    messages.success(request, "Směna byla nabídnuta na burzu k výměně.")
    return redirect('dashboard')


@login_required(login_url='login')
@require_POST
def cancel_offer(request, shift_id):
    with transaction.atomic():
        _acquire_sqlite_write_lock()
        shift = get_object_or_404(Shift.objects.select_for_update(), id=shift_id, user=request.user, status='offered')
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


@login_required(login_url='login')
@require_POST
def cancel_direct_offer(request, request_id):
    with transaction.atomic():
        _acquire_sqlite_write_lock()
        shift_request = get_object_or_404(
            ShiftRequest.objects.select_for_update().select_related('accepted_by'),
            id=request_id,
            offered_by=request.user,
            direct_offer=True,
            status='pending',
        )
        shift_request.status = 'cancelled'
        shift_request.save(update_fields=['status'])
        _notify(
            shift_request.accepted_by,
            "Přímá nabídka stažena",
            f"{request.user.get_full_name() or get_company_login_name(request.user)} stáhl přímou nabídku směny.",
        )
    messages.info(request, "Přímá nabídka směny byla stažena.")
    return redirect('dashboard')


@login_required(login_url='login')
@require_POST
def request_shift(request, shift_id):
    with transaction.atomic():
        _acquire_sqlite_write_lock()
        shift = get_object_or_404(Shift.objects.select_for_update(), id=shift_id, status='offered')
        if shift.user == request.user:
            return redirect('dashboard')

        owner_profile = _get_user_profile(shift.user)
        if not shift.user.is_active or (owner_profile and not owner_profile.is_active):
            messages.error(request, "Tato nabídka už není dostupná.")
            return redirect('dashboard')

        if shift.end_time < timezone.now():
            messages.error(request, "Nelze žádat o již proběhlou směnu.")
            return redirect('dashboard')

        if not _user_belongs_to_company(request.user, shift.company):
            messages.error(request, "Nelze žádat o směnu z jiné provozovny.")
            return redirect('dashboard')

        offered_shift = None
        offered_shift_id = request.POST.get('offered_shift')
        if offered_shift_id:
            offered_shift = get_object_or_404(
                Shift.objects.select_for_update(),
                id=offered_shift_id,
                user=request.user,
            )
            if (
                offered_shift.status != 'assigned'
                or offered_shift.end_time < timezone.now()
                or offered_shift.company_id != shift.company_id
            ):
                messages.error(request, "Protisměna musí být budoucí, přiřazená vám a ze stejné provozovny.")
                return redirect('dashboard')

            if has_shift_length_violation(offered_shift.start_time, offered_shift.end_time):
                messages.error(request, "Protism\u011bna nesm\u00ed p\u0159es\u00e1hnout 12 hodin.")
                return redirect('dashboard')
        error = _shift_request_error(request.user, shift, offered_shift)
        if error:
            messages.error(request, f"Nelze zažádat o směnu: {error}")
            return redirect('dashboard')

        try:
            _, created = ShiftRequest.objects.get_or_create(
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
            return redirect('dashboard')

        _notify(shift.user, "Nová žádost o směnu", f"{request.user.get_full_name() or get_company_login_name(request.user)} má zájem o vaši směnu.")
    messages.success(request, "Žádost o převzetí směny byla odeslána.")
    return redirect('dashboard')


@login_required(login_url='login')
@require_POST
def cancel_request(request, shift_id):
    with transaction.atomic():
        _acquire_sqlite_write_lock()
        shift = get_object_or_404(Shift, id=shift_id)
        cancelled_count = ShiftRequest.objects.filter(
            shift=shift,
            accepted_by=request.user,
            status='pending'
        ).update(status='cancelled')
        if cancelled_count:
            _notify(
                shift.user,
                "Žádost o směnu stažena",
                f"{request.user.get_full_name() or get_company_login_name(request.user)} stáhl žádost o vaši směnu.",
            )
    messages.info(request, "Vaše žádost o směnu byla zrušena.")
    return redirect('dashboard')


@login_required(login_url='login')
@require_POST
def approve_request(request, request_id):
    with transaction.atomic():
        _acquire_sqlite_write_lock()
        shift_request = get_object_or_404(
            ShiftRequest.objects.select_for_update().select_related('shift', 'offered_by', 'accepted_by', 'offered_shift'),
            id=request_id,
            status='pending',
        )
        is_owner = shift_request.offered_by == request.user
        is_recipient = shift_request.accepted_by == request.user
        is_manager = _is_manager_for_company(request.user, shift_request.shift.company)
        shift = get_object_or_404(Shift.objects.select_for_update(), id=shift_request.shift_id)
        company = shift.company
        if shift.end_time < timezone.now():
            messages.error(request, "Směnu již nelze převést (není v nabídce nebo již proběhla).")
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
                    manager = User.objects.filter(
                        profile__role='manager',
                        profile__is_active=True,
                        is_active=True,
                    ).filter(
                        Q(profile__company=company)
                        | Q(is_superuser=True, profile__company__isnull=True)
                    ).first()
                    _notify(manager, "Přímá nabídka čeká na schválení", "Kolega nabídku přijal; je potřeba finální schválení manažera.")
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
                manager = User.objects.filter(
                    profile__role='manager',
                    profile__is_active=True,
                    is_active=True,
                ).filter(
                    Q(profile__company=company)
                    | Q(is_superuser=True, profile__company__isnull=True)
                ).first()
                _notify(
                    manager,
                    "Žádost čeká na manažera",
                    "Výměna směny potřebuje finální schválení manažera.",
                )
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


@login_required(login_url='login')
@require_POST
def reject_request(request, request_id):
    with transaction.atomic():
        _acquire_sqlite_write_lock()
        shift_request = get_object_or_404(
            ShiftRequest.objects.select_for_update().select_related('shift', 'offered_by', 'accepted_by'),
            id=request_id,
            status='pending',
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

        owner_withdrawing_approval = bool(
            not shift_request.direct_offer
            and shift_request.owner_approved
            and shift_request.offered_by_id == request.user.id
        )
        shift_request.status = 'cancelled' if owner_withdrawing_approval else 'rejected'
        shift_request.save()
        if shift_request.direct_offer:
            _notify(shift_request.offered_by, "P\u0159\u00edm\u00e1 nab\u00eddka odm\u00edtnuta", "Osloven\u00fd kolega va\u0161i nab\u00eddku odm\u00edtl.")
        elif owner_withdrawing_approval:
            _notify(shift_request.accepted_by, "Potvrzen\u00ed sm\u011bny bylo zru\u0161eno", "Vlastn\u00edk sm\u011bny odvolal sv\u00e9 potvrzen\u00ed. M\u016f\u017eete po\u017e\u00e1dat znovu pozd\u011bji.")
        else:
            _notify(shift_request.accepted_by, "Sm\u011bna zam\u00edtnuta", "Va\u0161e \u017e\u00e1dost o sm\u011bnu byla zam\u00edtnuta.")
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


@login_required(login_url='login')
@require_POST
def create_shift_template(request):
    profile = _get_user_profile(request.user)
    if not _is_manager(request.user) or not profile or not profile.company:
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


@login_required(login_url='login')
@require_POST
def generate_template_shifts(request, template_id):
    profile = _get_user_profile(request.user)
    if not _is_manager(request.user) or not profile or not profile.company:
        messages.error(request, "Opakované směny může plánovat manažer provozovny.")
        return redirect('dashboard')

    template = get_object_or_404(
        ShiftTemplate.objects.select_related('employee', 'company', 'position'),
        id=template_id,
        company=profile.company,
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
                        _notify(shift.user, "Nová naplánovaná směna", "Manažer vám přiřadil novou směnu z týdenní šablony.")
                        created_count += 1
                    else:
                        skipped_count += 1
            current_date += timedelta(days=1)

    if created_count:
        messages.success(request, f"Vytvořeno směn: {created_count}. Přeskočeno kvůli kolizi nebo limitu: {skipped_count}.")
    else:
        messages.warning(request, "V zadaném období se nepodařilo vytvořit žádnou směnu. Zkontrolujte kolize a limity zaměstnance.")
    return redirect('dashboard')


@login_required(login_url='login')
@require_POST
def delete_shift_template(request, template_id):
    profile = _get_user_profile(request.user)
    if not _is_manager(request.user) or not profile or not profile.company:
        messages.error(request, "Šablony směn může spravovat manažer provozovny.")
        return redirect('dashboard')
    template = get_object_or_404(ShiftTemplate, id=template_id, company=profile.company)
    template.delete()
    messages.info(request, "Šablona směn byla odstraněna.")
    return redirect('dashboard')


@login_required(login_url='login')
@never_cache
def export_calendar_ics(request):
    now = timezone.now()
    shifts = Shift.objects.filter(
        user=request.user,
        end_time__gte=now,
    ).select_related('company', 'position').order_by('start_time')

    def escape_ics(value):
        return (value or '').replace('\\', '\\\\').replace(';', r'\;').replace(',', r'\,').replace('\r\n', r'\n').replace('\n', r'\n')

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


@login_required(login_url='login')
@require_POST
def create_shift(request):
    user_profile = _get_user_profile(request.user)
    if not _is_manager(request.user):
        messages.error(request, "Směny může vytvářet pouze manažer.")
        return redirect('dashboard')
    try:
        employee_id = int(request.POST.get('employee_id', ''))
    except (TypeError, ValueError):
        employee_id = None
    with transaction.atomic():
        _acquire_sqlite_write_lock()
        if employee_id:
            _lock_sqlite_rows(User.objects.filter(pk=employee_id), 'last_login')
        employee = User.objects.filter(pk=employee_id).first() if employee_id else None
        _lock_users(employee)
        form = ShiftCreateForm(request.POST, manager_profile=user_profile)
        if form.is_valid():
            created_shift = form.save()
            _log_shift_action(created_shift, 'created', performed_by=request.user, to_user=created_shift.user)
            _notify(created_shift.user, "Nová naplánovaná směna", "Manažer vám přiřadil novou směnu.")
            messages.success(request, f"Nová směna byla přiřazena zaměstnanci {get_company_login_name(created_shift.user)}.")
        else:
            for error_list in form.errors.values():
                for err in error_list:
                    messages.error(request, err)
                    break
                break
    return redirect('dashboard')


@login_required(login_url='login')
@require_POST
def update_shift(request, shift_id):
    profile = _get_user_profile(request.user)
    if not _is_manager(request.user):
        messages.error(request, "Nemáte oprávnění upravit tuto směnu.")
        return _redirect_to_manager_panel(request)
    shifts = Shift.objects.filter(pk=shift_id)
    if profile.company:
        shifts = shifts.filter(company=profile.company)
    with transaction.atomic():
        _acquire_sqlite_write_lock()
        _lock_sqlite_rows(shifts, 'start_time')
        shift = get_object_or_404(
            shifts.select_for_update().select_related('company', 'user'),
            id=shift_id,
        )
        if not _is_manager_for_company(request.user, shift.company):
            messages.error(request, "Nemáte oprávnění upravit tuto směnu.")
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
        target = get_object_or_404(User, id=target_id)
        _lock_users(shift.user, target)
        target_profile = _get_user_profile(target)
        if (
            not target.is_active
            or not target_profile
            or not target_profile.is_active
            or target_profile.company_id != shift.company_id
        ):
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
        shift.start_time = start_time
        shift.end_time = end_time
        shift.user = target
        shift.note = (request.POST.get('note') or '').strip()
        shift.position_id = position_id
        if reminder_schedule_changed:
            shift.reminder_sent_at = None
        shift.save()
        _notify(target, "Směna upravena", "Manažer upravil vaši naplánovanou směnu.")
        if previous_owner != target:
            _notify(previous_owner, "Směna přeřazena", "Manažer přeřadil vaši směnu jinému zaměstnanci.")
        _log_shift_action(shift, 'edited', performed_by=request.user, from_user=previous_owner, to_user=target)
    messages.success(request, "Směna byla upravena.")
    return _redirect_to_manager_panel(request)


@login_required(login_url='login')
@require_POST
def delete_shift(request, shift_id):
    with transaction.atomic():
        _acquire_sqlite_write_lock()
        shift = get_object_or_404(
            Shift.objects.select_for_update().select_related('company', 'user'),
            id=shift_id,
        )
        if not _is_manager_for_company(request.user, shift.company):
            messages.error(request, "Nemáte oprávnění smazat tuto směnu.")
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


@login_required(login_url='login')
@require_POST
def update_profile(request):
        user = request.user
        user.first_name = (request.POST.get('first_name') or '').strip()
        user.last_name = (request.POST.get('last_name') or '').strip()
        user.email = (request.POST.get('email') or '').strip()
        user.save(update_fields=['first_name', 'last_name', 'email'])
        messages.success(request, "Profil byl aktualizován.")
        return redirect('dashboard')


@login_required(login_url='login')
def password_change(request):
        if request.method == 'POST':
            form = PasswordChangeForm(request.user, request.POST)
            if form.is_valid():
                user = form.save()
                update_session_auth_hash(request, user)
                messages.success(request, "Heslo bylo změněno.")
                return redirect('dashboard')
        else:
            form = PasswordChangeForm(request.user)
        return render(request, 'core/password.html', {'form': form, 'mode': 'change'})


def password_reset(request):
        if request.method == 'POST':
            form = PasswordResetForm(request.POST)
            if form.is_valid():
                try:
                    form.save(
                        request=request,
                        use_https=request.is_secure(),
                        email_template_name='core/registration/password_reset_email.txt',
                        html_email_template_name='core/registration/password_reset_email.html',
                        subject_template_name='core/registration/password_reset_subject.txt',
                    )
                except (SMTPException, OSError):
                    logger.exception("Could not send password reset email")
                    messages.error(request, "E-mail s odkazem se nepodařilo odeslat. Zkuste to později.")
                else:
                    messages.success(request, "Pokyny k obnovení hesla byly odeslány na e-mail.")
                    return redirect('login')
        else:
            form = PasswordResetForm()
        return render(request, 'core/password.html', {'form': form, 'mode': 'reset'})

@login_required(login_url='login')
@require_POST
def manage_employee(request, user_id):
    manager_profile = _get_user_profile(request.user)
    target = get_object_or_404(User, id=user_id)
    target_profile = _get_user_profile(target)
    if not _is_manager(request.user) or not manager_profile or not target_profile or (
        manager_profile.company and target_profile.company_id != manager_profile.company_id
    ):
        messages.error(request, "Nemáte oprávnění spravovat tohoto zaměstnance.")
        return redirect('dashboard')
    if target_profile.role != 'employee' or (target == request.user and request.POST.get('is_active') != '1'):
        messages.error(request, "Tento účet nelze upravit jako zaměstnanecký účet.")
        return redirect('dashboard')
    is_active = request.POST.get('is_active') == '1'
    with transaction.atomic():
        _acquire_sqlite_write_lock()
        target_profile.is_active = is_active
        target_profile.save(update_fields=['is_active'])
        target.is_active = is_active
        target.save(update_fields=['is_active'])
        if not is_active:
            Shift.objects.filter(user=target, status='offered').update(status='assigned')
            requests = list(ShiftRequest.objects.select_for_update().filter(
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
                _notify(counterpart, "Žádost uzavřena", "Žádost byla uzavřena kvůli deaktivaci zaměstnance.")
        position_ids = request.POST.getlist('positions')
        target_profile.positions.set(Position.objects.filter(company=target_profile.company, id__in=position_ids))
    messages.success(request, "Nastavení zaměstnance bylo aktualizováno.")
    return redirect('dashboard')


@login_required(login_url='login')
@require_POST
def create_employee(request):
    manager_profile = _get_user_profile(request.user)
    if not _is_manager(request.user) or not manager_profile or not manager_profile.company:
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
        User._meta.get_field('username').run_validators(username)
        validate_email(email)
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
    except IntegrityError:
        messages.error(request, "Toto přihlašovací jméno už ve vaší firmě existuje.")
        return redirect('dashboard')
    reset_form = PasswordResetForm({'email': email})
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


@login_required(login_url='login')
@require_POST
def create_position(request):
    profile = _get_user_profile(request.user)
    name = (request.POST.get('name') or '').strip()
    if not _is_manager(request.user) or not profile or not profile.company:
        messages.error(request, "Pozice může spravovat pouze manažer přiřazený k provozovně.")
        return redirect('dashboard')
    if not name:
        messages.error(request, "Zadejte název pozice.")
    else:
        with transaction.atomic():
            _acquire_sqlite_write_lock()
            position, created = Position.objects.get_or_create(company=profile.company, name=name)
        messages.success(request, "Pozice byla přidána." if created else "Tato pozice již existuje.")
    return redirect('dashboard')


@login_required(login_url='login')
@require_POST
def delete_position(request, position_id):
    profile = _get_user_profile(request.user)
    if not _is_manager(request.user) or not profile or not profile.company:
        messages.error(request, "Pozice může spravovat pouze manažer přiřazený k provozovně.")
        return redirect('dashboard')
    with transaction.atomic():
        _acquire_sqlite_write_lock()
        position = get_object_or_404(Position, id=position_id, company=profile.company)
        position.delete()
    messages.success(request, "Pozice byla odstraněna.")
    return redirect('dashboard')


@login_required(login_url='login')
@require_POST
def update_company_settings(request):
    profile = _get_user_profile(request.user)
    if not _is_manager(request.user) or not profile or not profile.company:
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


@login_required(login_url='login')
@require_POST
def mark_notifications_read(request):
    Notification.objects.filter(user=request.user, is_read=False).update(is_read=True)
    return redirect('dashboard')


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
                token = default_token_generator.make_token(user)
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
                        'activation_url': activation_url if settings.DEBUG else '',
                    })
    else:
        form = CompanyRegistrationForm()

    return render(request, 'core/company_registration.html', {'form': form})


def activate_company(request, uidb64, token):
    try:
        user_id = force_str(urlsafe_base64_decode(uidb64))
        user = User.objects.get(pk=user_id)
    except (TypeError, ValueError, OverflowError, User.DoesNotExist):
        user = None

    profile = _get_user_profile(user) if user else None
    if user and profile and profile.company_id and profile.role == 'manager':
        if user.is_active and profile.is_active:
            messages.info(request, 'Účet firmy už je aktivní. Můžete se přihlásit.')
            return redirect('login')
        if default_token_generator.check_token(user, token):
            with transaction.atomic():
                User.objects.filter(pk=user.pk).update(is_active=True)
                Profile.objects.filter(pk=profile.pk).update(is_active=True)
            messages.success(request, 'E-mail je ověřený. Firma je aktivní a můžete se přihlásit.')
            if request.user.is_authenticated and request.user.pk != user.pk:
                messages.info(request, 'Stále jste přihlášeni k původní firmě. Pro přepnutí účtu se odhlaste a přihlaste jako nový manažer.')
            return redirect('login')

    return render(request, 'core/company_activation_invalid.html', status=400)


def login_view(request):
    next_url = request.POST.get('next') or request.GET.get('next', '')
    remember_me = request.method == 'POST' and request.POST.get('remember_me') == '1'
    context = {
        'show_demo_login': settings.DEBUG,
        'demo_company_code': _demo_company_code(),
        'test_company_code': _demo_test_company_code(),
        'next': next_url,
        'remember_me': remember_me,
    }

    if request.method == 'POST':
        form = CompanyAuthenticationForm(request, data=request.POST)
        if form.is_valid():
            user = form.get_user()
            profile = _get_user_profile(user)
            if profile and not profile.is_active:
                messages.error(request, "Tento uživatelský účet je deaktivovaný.")
                return render(request, 'core/login.html', {'form': form, **context})
            login(request, user)
            request.session.set_expiry(
                settings.SESSION_COOKIE_AGE if remember_me else 0
            )
            if next_url and url_has_allowed_host_and_scheme(
                next_url,
                allowed_hosts={request.get_host()},
                require_https=request.is_secure(),
            ):
                return redirect(next_url)
            return redirect('dashboard')
    else:
        form = CompanyAuthenticationForm()
    return render(request, 'core/login.html', {'form': form, **context})


@require_POST
def logout_view(request):
    logout(request)
    return redirect('login')
