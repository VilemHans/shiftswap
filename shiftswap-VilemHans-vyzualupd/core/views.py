from django.conf import settings
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.contrib.auth import login, logout, update_session_auth_hash
from django.contrib.auth.forms import AuthenticationForm, PasswordChangeForm, SetPasswordForm
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_POST
from django.core.mail import send_mail
from datetime import timedelta
from django.contrib.auth.forms import PasswordResetForm
from .forms import ShiftCreateForm, has_overlapping_shift, has_rest_violation, has_weekly_limit_violation
from .models import Company, Position, Profile, Shift, ShiftRequest, ShiftSwapLog, Notification


def _get_user_profile(user):
    return getattr(user, 'profile', None)


def _is_manager_for_company(user, company):
    profile = _get_user_profile(user)
    if not profile or profile.role != 'manager':
        return False
    return profile.company is None or profile.company == company


def _format_shift_times(shift):
    start_local = timezone.localtime(shift.start_time)
    end_local = timezone.localtime(shift.end_time) if shift.end_time else None
    start_iso = start_local.strftime('%Y-%m-%dT%H:%M:%S')
    end_iso = end_local.strftime('%Y-%m-%dT%H:%M:%S') if end_local else None
    date_str = f"{start_local.strftime('%d.%m.%Y %H:%M')}" + (f" – {end_local.strftime('%H:%M')}" if end_local else "")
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
        try:
            send_mail(title, message, settings.DEFAULT_FROM_EMAIL if hasattr(settings, 'DEFAULT_FROM_EMAIL') else None, [user.email], fail_silently=True)
        except Exception:
            pass


def _user_has_position(user, shift):
    if not shift.position:
        return True
    profile = _get_user_profile(user)
    return bool(profile and profile.positions.filter(id=shift.position_id).exists())


def _shift_request_error(user, shift, offered_shift=None):
    if has_overlapping_shift(user, shift.start_time, shift.end_time, exclude_shift_id=offered_shift.id if offered_shift else None):
        return "Časová kolize s již naplánovanou směnou."
    if has_rest_violation(user, shift.start_time, shift.end_time, exclude_shift_id=offered_shift.id if offered_shift else None):
        return "Směna porušuje minimální dobu odpočinku."
    if has_weekly_limit_violation(user, shift.start_time, shift.end_time, exclude_shift_id=offered_shift.id if offered_shift else None):
        return "Směna by překročila maximální týdenní dotaci."
    if not _user_has_position(user, shift):
        return "Nemáte kvalifikaci pro tuto pracovní pozici."
    return None


@login_required(login_url='login')
def dashboard(request):
    now = timezone.now()
    user_profile = _get_user_profile(request.user)
    is_manager = bool(user_profile and user_profile.role == 'manager')

    user_shifts_qs = Shift.objects.filter(user=request.user, end_time__gte=now).order_by('start_time')
    user_shifts_all = list(user_shifts_qs)
    shifts_page = Paginator(user_shifts_qs, 10).get_page(request.GET.get('shifts_page'))

    market_shifts_qs = (
        Shift.objects.filter(status='offered', end_time__gte=now)
        .exclude(user=request.user)
        .select_related('user', 'company')
        .order_by('start_time')
    )
    if user_profile and user_profile.company:
        market_shifts_qs = market_shifts_qs.filter(company=user_profile.company)

    date_from = request.GET.get('date_from')
    date_to = request.GET.get('date_to')
    position_id = request.GET.get('position')
    hide_conflicts = request.GET.get('hide_conflicts') == '1'
    if date_from:
        market_shifts_qs = market_shifts_qs.filter(start_time__date__gte=date_from)
    if date_to:
        market_shifts_qs = market_shifts_qs.filter(start_time__date__lte=date_to)
    if position_id:
        market_shifts_qs = market_shifts_qs.filter(position_id=position_id)

    market_page = Paginator(market_shifts_qs, 10).get_page(request.GET.get('market_page'))

    pending_requests = ShiftRequest.objects.filter(
        offered_by=request.user,
        status='pending'
    ).select_related('shift', 'accepted_by')

    # IDs směn, o které již přihlášený uživatel zažádal a žádost čeká na schválení
    user_requested_shift_ids = set(
        ShiftRequest.objects.filter(
            accepted_by=request.user,
            status='pending'
        ).values_list('shift_id', flat=True)
    )

    for shift in market_page:
        shift.is_requested = shift.id in user_requested_shift_ids
        shift.has_conflict = bool(_shift_request_error(request.user, shift))
    if hide_conflicts:
        market_shifts_qs = market_shifts_qs.filter(id__in=[s.id for s in market_shifts_qs if not _shift_request_error(request.user, s)])

    # Odeslané žádosti přihlášeného uživatele (přehled mých žádostí)
    my_sent_requests = ShiftRequest.objects.filter(
        accepted_by=request.user
    ).select_related('shift', 'shift__user').order_by('-created_at')[:10]

    # Manažerská data (zaměstnanci provozovny + čekající výměny v provozovně + log výměn)
    company_employees = []
    company_pending_requests = []
    swap_logs_page = None
    positions = Position.objects.none()
    if user_profile and user_profile.company:
        positions = Position.objects.filter(company=user_profile.company)
    if is_manager:
        if user_profile.company:
            company_employees = User.objects.filter(profile__company=user_profile.company).order_by('username')
            company_pending_requests = ShiftRequest.objects.filter(
                status='pending',
                shift__company=user_profile.company
            ).exclude(offered_by=request.user).select_related('shift', 'offered_by', 'accepted_by').order_by('-created_at')
            swap_logs_qs = ShiftSwapLog.objects.filter(
                company=user_profile.company
            ).select_related('from_user', 'to_user', 'performed_by')
        else:
            company_employees = User.objects.all().order_by('username')
            company_pending_requests = ShiftRequest.objects.filter(
                status='pending'
            ).exclude(offered_by=request.user).select_related('shift', 'offered_by', 'accepted_by').order_by('-created_at')
            swap_logs_qs = ShiftSwapLog.objects.select_related('from_user', 'to_user', 'performed_by')
        swap_logs_page = Paginator(swap_logs_qs, 10).get_page(request.GET.get('logs_page'))

    week_start = (timezone.localtime(now) - timedelta(days=timezone.localtime(now).weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    week_end = week_start + timedelta(days=7)
    month_start = timezone.localtime(now).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    next_month = (month_start.replace(day=28) + timedelta(days=4)).replace(day=1)
    weekly_hours = sum(
        (s.end_time - s.start_time).total_seconds() / 3600
        for s in Shift.objects.filter(user=request.user, start_time__gte=week_start, start_time__lt=week_end)
    )
    monthly_hours = sum(
        (s.end_time - s.start_time).total_seconds() / 3600
        for s in Shift.objects.filter(user=request.user, start_time__gte=month_start, start_time__lt=next_month)
    )
    notifications = Notification.objects.filter(user=request.user, is_read=False).order_by('-created_at')[:10]
    if is_manager and user_profile and user_profile.company:
        employee_hours = []
        for emp in company_employees:
            hours = sum(
                (s.end_time - s.start_time).total_seconds() / 3600
                for s in Shift.objects.filter(user=emp, company=user_profile.company, start_time__gte=month_start, start_time__lt=next_month)
            )
            employee_hours.append((emp, round(hours, 1)))
        company_shifts = Shift.objects.filter(company=user_profile.company, end_time__gte=now).select_related('user', 'position').order_by('start_time')[:50]
    else:
        employee_hours = []
        company_shifts = Shift.objects.none()

    return render(request, 'core/dashboard.html', {
        'shifts': shifts_page,
        'shifts_total': shifts_page.paginator.count,
        'market_shifts': market_page,
        'market_total': market_page.paginator.count,
        'user_requested_shift_ids': user_requested_shift_ids,
        'pending_requests': pending_requests,
        'my_sent_requests': my_sent_requests,
        'user_profile': user_profile,
        'is_manager': is_manager,
        'company_employees': company_employees,
        'company_pending_requests': company_pending_requests,
        'swap_logs': swap_logs_page,
        'positions': positions,
        'notifications': notifications,
        'weekly_hours': round(weekly_hours, 1),
        'monthly_hours': round(monthly_hours, 1),
        'employee_hours': employee_hours,
        'company_shifts': company_shifts,
    })


def _parse_iso_param(value):
    if not value:
        return None
    dt = parse_datetime(value)
    if dt is not None and timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    return dt


@login_required(login_url='login')
def calendar_events(request):
    now = timezone.now()
    start_dt = _parse_iso_param(request.GET.get('start'))
    end_dt = _parse_iso_param(request.GET.get('end'))

    user_profile = _get_user_profile(request.user)
    user_shifts_qs = Shift.objects.filter(user=request.user).order_by('start_time')
    if user_profile and user_profile.role == 'manager' and request.GET.get('all') == '1':
        user_shifts_qs = Shift.objects.all().order_by('start_time')
        if user_profile.company:
            user_shifts_qs = user_shifts_qs.filter(company=user_profile.company)
        employee_id = request.GET.get('employee')
        if employee_id:
            user_shifts_qs = user_shifts_qs.filter(user_id=employee_id)
    if start_dt and end_dt:
        user_shifts_qs = user_shifts_qs.filter(start_time__lt=end_dt, end_time__gt=start_dt)

    user_shifts = list(user_shifts_qs)

    market_shifts_qs = (
        Shift.objects.filter(status='offered', end_time__gte=now)
        .exclude(user=request.user)
        .select_related('user', 'company')
        .order_by('start_time')
    )
    if user_profile and user_profile.company:
        market_shifts_qs = market_shifts_qs.filter(company=user_profile.company)
    if start_dt and end_dt:
        market_shifts_qs = market_shifts_qs.filter(start_time__lt=end_dt, end_time__gt=start_dt)

    user_requested_shift_ids = set(
        ShiftRequest.objects.filter(
            accepted_by=request.user,
            status='pending'
        ).values_list('shift_id', flat=True)
    )

    events = []
    for shift in user_shifts:
        is_offered = shift.status == 'offered'
        status_label = "Nabídnuto k výměně" if is_offered else "Přiřazená směna"
        start_iso, end_iso, date_str = _format_shift_times(shift)
        is_past = shift.end_time < now

        events.append({
            'id': shift.id,
            'title': f"{shift.note if shift.note else 'Moje směna'}",
            'start': start_iso,
            'end': end_iso,
            'color': '#f59e0b' if is_offered else '#2563eb',
            'textColor': '#ffffff',
            'extendedProps': {
                'shiftId': shift.id,
                'type': 'my_shift',
                'status': shift.status,
                'statusLabel': status_label,
                'owner': request.user.username,
                'isOwner': True,
                'note': shift.note or 'Bez poznámky',
                'canOffer': shift.status == 'assigned' and not is_past,
                'canCancelOffer': shift.status == 'offered' and not is_past,
                'dateStr': date_str,
            }
        })

    for shift in market_shifts_qs:
        is_req = shift.id in user_requested_shift_ids
        has_conflict = bool(_shift_request_error(request.user, shift))
        title_prefix = "Zažádáno" if is_req else "Volná"
        owner_name = shift.user.username if shift.user else "Kolega"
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
def offer_shift(request, shift_id):
    with transaction.atomic():
        shift = get_object_or_404(Shift.objects.select_for_update(), id=shift_id, user=request.user)
        if shift.end_time < timezone.now():
            messages.error(request, "Nelze nabídnout již proběhlou směnu.")
            return redirect('dashboard')
        if shift.status != 'assigned':
            messages.info(request, "Tato směna již je nabídnuta na burze.")
            return redirect('dashboard')
        target_user_id = request.POST.get('target_user')
        if target_user_id:
            target = get_object_or_404(User, id=target_user_id)
            profile = _get_user_profile(target)
            if not profile or profile.company_id != shift.company_id:
                messages.error(request, "Směnu lze nabídnout pouze kolegovi ze stejné provozovny.")
                return redirect('dashboard')
            try:
                ShiftRequest.objects.create(
                    shift=shift,
                    offered_by=request.user,
                    accepted_by=target,
                    status='pending',
                )
            except IntegrityError:
                messages.info(request, "Přímá žádost pro tohoto kolegu již existuje.")
                return redirect('dashboard')
            _notify(target, "Přímá nabídka směny", f"{request.user.get_full_name() or request.user.username} vám nabízí směnu.")
            messages.success(request, "Směna byla nabídnuta konkrétnímu kolegovi.")
            return redirect('dashboard')
        shift.status = 'offered'
        shift.save()
        _log_shift_action(shift, 'offered', performed_by=request.user, from_user=request.user)
    messages.success(request, "Směna byla nabídnuta na burzu k výměně.")
    return redirect('dashboard')


@login_required(login_url='login')
@require_POST
def cancel_offer(request, shift_id):
    with transaction.atomic():
        shift = get_object_or_404(Shift.objects.select_for_update(), id=shift_id, user=request.user, status='offered')
        shift.status = 'assigned'
        shift.save()
        ShiftRequest.objects.filter(shift=shift, status='pending').delete()
        _log_shift_action(shift, 'cancelled_offer', performed_by=request.user, from_user=request.user)
    messages.info(request, "Nabídka směny byla stažena z burzy.")
    return redirect('dashboard')


@login_required(login_url='login')
@require_POST
def request_shift(request, shift_id):
    user_profile = _get_user_profile(request.user)
    with transaction.atomic():
        shift = get_object_or_404(Shift.objects.select_for_update(), id=shift_id, status='offered')
        if shift.user == request.user:
            return redirect('dashboard')

        if shift.end_time < timezone.now():
            messages.error(request, "Nelze žádat o již proběhlou směnu.")
            return redirect('dashboard')

        if user_profile and user_profile.company and shift.company != user_profile.company:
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
            if offered_shift.company_id != shift.company_id:
                messages.error(request, "Obě směny musí patřit do stejné provozovny.")
                return redirect('dashboard')

        error = _shift_request_error(request.user, shift, offered_shift)
        if error:
            messages.error(request, f"Nelze zažádat o směnu: {error}")
            return redirect('dashboard')

        try:
            ShiftRequest.objects.get_or_create(
                shift=shift,
                offered_by=shift.user,
                accepted_by=request.user,
                offered_shift=offered_shift,
                status='pending',
            )
        except IntegrityError:
            messages.info(request, "Žádost o tuto směnu již byla odeslána.")
            return redirect('dashboard')

        _notify(shift.user, "Nová žádost o směnu", f"{request.user.get_full_name() or request.user.username} má zájem o vaši směnu.")
    messages.success(request, "Žádost o převzetí směny byla odeslána.")
    return redirect('dashboard')


@login_required(login_url='login')
@require_POST
def cancel_request(request, shift_id):
    shift = get_object_or_404(Shift, id=shift_id)
    ShiftRequest.objects.filter(
        shift=shift,
        accepted_by=request.user,
        status='pending'
    ).delete()
    messages.info(request, "Vaše žádost o směnu byla zrušena.")
    return redirect('dashboard')


@login_required(login_url='login')
@require_POST
def approve_request(request, request_id):
    with transaction.atomic():
        shift_request = get_object_or_404(
            ShiftRequest.objects.select_for_update().select_related('shift', 'offered_by', 'accepted_by', 'offered_shift'),
            id=request_id,
            status='pending',
        )
        is_owner = shift_request.offered_by == request.user
        is_manager = _is_manager_for_company(request.user, shift_request.shift.company)
        if not is_owner and not is_manager:
            messages.error(request, "Nemáte oprávnění schválit tuto žádost.")
            return redirect('dashboard')

        shift = get_object_or_404(Shift.objects.select_for_update(), id=shift_request.shift_id)
        if shift.status not in ('offered', 'assigned') or shift.end_time < timezone.now():
            messages.error(request, "Směnu již nelze převést (není v nabídce nebo již proběhla).")
            return redirect('dashboard')

        company = shift.company
        if is_owner:
            shift_request.owner_approved = True
            shift_request.owner_approved_at = timezone.now()
            shift_request.save(update_fields=['owner_approved', 'owner_approved_at'])
            if company.manager_approval_required:
                _notify(
                    User.objects.filter(profile__role='manager', profile__company=company).first(),
                    "Žádost čeká na manažera",
                    f"Výměna směny potřebuje finální schválení manažera.",
                )
                messages.success(request, "Potvrzení vlastníkem směny bylo uložené; žádost čeká na manažera.")
                return redirect('dashboard')
        elif is_manager and company.manager_approval_required:
            if not shift_request.owner_approved:
                messages.error(request, "Nejprve musí žádost potvrdit vlastník směny.")
                return redirect('dashboard')
            shift_request.manager_approved = True
            shift_request.manager_approved_at = timezone.now()
            shift_request.save(update_fields=['manager_approved', 'manager_approved_at'])

        accepted_shift_error = _shift_request_error(
            shift_request.accepted_by,
            shift,
            shift_request.offered_shift,
        )
        if accepted_shift_error:
            messages.error(request, f"Žádost nelze schválit: {accepted_shift_error}")
            return redirect('dashboard')

        if shift_request.offered_shift:
            owner_shift_error = _shift_request_error(
                shift_request.offered_by,
                shift_request.offered_shift,
                shift,
            )
            if owner_shift_error:
                messages.error(request, f"Žádost nelze schválit: {owner_shift_error}")
                return redirect('dashboard')
            offered_shift = get_object_or_404(Shift.objects.select_for_update(), id=shift_request.offered_shift_id)
            if offered_shift.user_id != shift_request.accepted_by.id or offered_shift.status != 'assigned':
                messages.error(request, "Nabízená protisměna již není přiřazena žádajícího zaměstnance.")
                return redirect('dashboard')
            offered_shift.user = shift_request.offered_by
            offered_shift.status = 'assigned'
            offered_shift.save()

        shift.user = shift_request.accepted_by
        shift.status = 'assigned'
        shift.save()

        shift_request.status = 'approved'
        shift_request.save()
        _notify(shift_request.accepted_by, "Směna schválena", "Vaše žádost o směnu byla schválena.")
        _notify(shift_request.offered_by, "Směna schválena", "Výměna směny byla schválena.")
        _log_shift_action(shift, 'approved', performed_by=request.user, from_user=shift_request.offered_by, to_user=shift_request.accepted_by)
        ShiftRequest.objects.filter(shift=shift, status='pending').exclude(id=shift_request.id).update(status='rejected')

    messages.success(request, f"Směna byla předána uživateli {shift_request.accepted_by.username}.")
    return redirect('dashboard')


@login_required(login_url='login')
@require_POST
def reject_request(request, request_id):
    with transaction.atomic():
        shift_request = get_object_or_404(
            ShiftRequest.objects.select_for_update().select_related('shift', 'offered_by', 'accepted_by'),
            id=request_id,
            status='pending',
        )
        if shift_request.offered_by != request.user and not _is_manager_for_company(request.user, shift_request.shift.company):
            messages.error(request, "Nemáte oprávnění zamítnout tuto žádost.")
            return redirect('dashboard')

        shift_request.status = 'rejected'
        shift_request.save()
        _notify(shift_request.accepted_by, "Směna zamítnuta", "Vaše žádost o směnu byla zamítnuta.")
        _log_shift_action(
            shift_request.shift,
            'rejected',
            performed_by=request.user,
            from_user=shift_request.offered_by,
            to_user=shift_request.accepted_by,
        )
    messages.info(request, f"Žádost uživatele {shift_request.accepted_by.username} byla zamítnuta.")
    return redirect('dashboard')


@login_required(login_url='login')
@require_POST
def create_shift(request):
    user_profile = _get_user_profile(request.user)
    if not (user_profile and user_profile.role == 'manager'):
        messages.error(request, "Směny může vytvářet pouze manažer.")
        return redirect('dashboard')
    form = ShiftCreateForm(request.POST, manager_profile=user_profile)
    if form.is_valid():
        created_shift = form.save()
        _log_shift_action(created_shift, 'created', performed_by=request.user, to_user=created_shift.user)
        messages.success(request, f"Nová směna byla přiřazena zaměstnanci {created_shift.user.username}.")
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
        shift = get_object_or_404(Shift, id=shift_id)
        if not profile or profile.role != 'manager' or (profile.company and shift.company_id != profile.company_id):
            messages.error(request, "Nemáte oprávnění upravit tuto směnu.")
            return redirect('dashboard')
        try:
            start_time = parse_datetime(request.POST.get('start_time', ''))
            end_time = parse_datetime(request.POST.get('end_time', ''))
            if timezone.is_naive(start_time):
                start_time = timezone.make_aware(start_time, timezone.get_current_timezone())
            if timezone.is_naive(end_time):
                end_time = timezone.make_aware(end_time, timezone.get_current_timezone())
        except Exception:
            start_time = end_time = None
        employee_id = request.POST.get('employee_id')
        target = get_object_or_404(User, id=employee_id)
        if end_time is None or start_time is None or end_time <= start_time:
            messages.error(request, "Neplatný časový rozsah směny.")
            return redirect('dashboard')
        if target.profile.company_id != shift.company_id:
            messages.error(request, "Zaměstnanec musí být z této provozovny.")
            return redirect('dashboard')
        if has_overlapping_shift(target, start_time, end_time, exclude_shift_id=shift.id):
            messages.error(request, "Nový čas se překrývá s jinou směnou zaměstnance.")
            return redirect('dashboard')
        position_id = request.POST.get('position')
        shift.start_time = start_time
        shift.end_time = end_time
        shift.user = target
        shift.note = (request.POST.get('note') or '').strip()
        shift.position_id = position_id or None
        shift.save()
        _log_shift_action(shift, 'created', performed_by=request.user, from_user=None, to_user=target)
        messages.success(request, "Směna byla upravena.")
        return redirect('dashboard')


@login_required(login_url='login')
@require_POST
def delete_shift(request, shift_id):
        profile = _get_user_profile(request.user)
        shift = get_object_or_404(Shift, id=shift_id)
        if not profile or profile.role != 'manager' or (profile.company and shift.company_id != profile.company_id):
            messages.error(request, "Nemáte oprávnění smazat tuto směnu.")
            return redirect('dashboard')
        shift.delete()
        messages.success(request, "Směna byla smazána.")
        return redirect('dashboard')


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
                form.save(
                    request=request,
                    use_https=request.is_secure(),
                    email_template_name='registration/password_reset_email.html',
                )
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
    if not manager_profile or manager_profile.role != 'manager' or not target_profile or (
        manager_profile.company and target_profile.company_id != manager_profile.company_id
    ):
        messages.error(request, "Nemáte oprávnění spravovat tohoto zaměstnance.")
        return redirect('dashboard')
    target_profile.is_active = request.POST.get('is_active') == '1'
    target_profile.save(update_fields=['is_active'])
    target.is_active = target_profile.is_active
    target.save(update_fields=['is_active'])
    position_ids = request.POST.getlist('positions')
    target_profile.positions.set(Position.objects.filter(company=target_profile.company, id__in=position_ids))
    messages.success(request, "Nastavení zaměstnance bylo aktualizováno.")
    return redirect('dashboard')


@login_required(login_url='login')
@require_POST
def create_employee(request):
    manager_profile = _get_user_profile(request.user)
    if not manager_profile or manager_profile.role != 'manager':
        messages.error(request, "Zaměstnance může vytvářet pouze manažer.")
        return redirect('dashboard')
    username = (request.POST.get('username') or '').strip()
    email = (request.POST.get('email') or '').strip()
    password = request.POST.get('password') or User.objects.make_random_password()
    first_name = (request.POST.get('first_name') or '').strip()
    last_name = (request.POST.get('last_name') or '').strip()
    if not username:
        messages.error(request, "Vyplňte uživatelské jméno.")
        return redirect('dashboard')
    if User.objects.filter(username=username).exists():
        messages.error(request, "Uživatelské jméno již existuje.")
        return redirect('dashboard')
    user = User.objects.create_user(username=username, email=email, password=password, first_name=first_name, last_name=last_name)
    Profile.objects.create(user=user, company=manager_profile.company, role='employee')
    _notify(user, "Účet vytvořen", "Pro vás byl vytvořen účet do systému směn.")
    messages.success(request, f"Zaměstnanec {username} byl vytvořen.")
    return redirect('dashboard')


@login_required(login_url='login')
@require_POST
def mark_notifications_read(request):
    Notification.objects.filter(user=request.user, is_read=False).update(is_read=True)
    return redirect('dashboard')


def login_view(request):
    if request.method == 'POST':
        form = AuthenticationForm(request, data=request.POST)
        if form.is_valid():
            user = form.get_user()
            profile = _get_user_profile(user)
            if profile and not profile.is_active:
                messages.error(request, "Tento uživatelský účet je deaktivovaný.")
                return render(request, 'core/login.html', {'form': form, 'show_demo_login': settings.DEBUG})
            login(request, user)
            return redirect('dashboard')
    else:
        form = AuthenticationForm()
    return render(request, 'core/login.html', {
        'form': form,
        'show_demo_login': settings.DEBUG,
    })


@require_POST
def logout_view(request):
    logout(request)
    return redirect('login')
