from django.conf import settings
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_POST
from .forms import ShiftCreateForm, has_overlapping_shift
from .models import Shift, ShiftRequest, ShiftSwapLog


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
        shift.has_conflict = any(
            s.start_time < shift.end_time and s.end_time > shift.start_time
            for s in user_shifts_all
        )

    # Odeslané žádosti přihlášeného uživatele (přehled mých žádostí)
    my_sent_requests = ShiftRequest.objects.filter(
        accepted_by=request.user
    ).select_related('shift', 'shift__user').order_by('-created_at')[:10]

    # Manažerská data (zaměstnanci provozovny + čekající výměny v provozovně + log výměn)
    company_employees = []
    company_pending_requests = []
    swap_logs_page = None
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
        has_conflict = any(
            s.start_time < shift.end_time and s.end_time > shift.start_time
            for s in user_shifts
        )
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

        if has_overlapping_shift(request.user, shift.start_time, shift.end_time):
            messages.error(request, "Nelze zažádat o směnu: časově se překrývá s vaší stávající směnou.")
            return redirect('dashboard')

        try:
            ShiftRequest.objects.get_or_create(
                shift=shift,
                offered_by=shift.user,
                accepted_by=request.user,
                status='pending',
            )
        except IntegrityError:
            messages.info(request, "Žádost o tuto směnu již byla odeslána.")
            return redirect('dashboard')

    messages.success(request, "Žádost o převzetí směny byla odeslána.")
    return redirect('dashboard')


@login_required(login_url='login')
@require_POST
def cancel_request(request, shift_id):
    shift = get_object_or_404(Shift, id=shift_id, status='offered')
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
            ShiftRequest.objects.select_for_update().select_related('shift', 'offered_by', 'accepted_by'),
            id=request_id,
            status='pending',
        )
        if shift_request.offered_by != request.user and not _is_manager_for_company(request.user, shift_request.shift.company):
            messages.error(request, "Nemáte oprávnění schválit tuto žádost.")
            return redirect('dashboard')

        shift = get_object_or_404(Shift.objects.select_for_update(), id=shift_request.shift_id)
        if shift.status != 'offered' or shift.end_time < timezone.now():
            messages.error(request, "Směnu již nelze převést (není v nabídce nebo již proběhla).")
            return redirect('dashboard')

        if has_overlapping_shift(shift_request.accepted_by, shift.start_time, shift.end_time, exclude_shift_id=shift.id):
            messages.error(
                request,
                f"Žádost nelze schválit: uživatel {shift_request.accepted_by.username} má v tomto čase jinou směnu."
            )
            return redirect('dashboard')

        shift.user = shift_request.accepted_by
        shift.status = 'assigned'
        shift.save()

        shift_request.status = 'approved'
        shift_request.save()

        _log_shift_action(
            shift,
            'approved',
            performed_by=request.user,
            from_user=shift_request.offered_by,
            to_user=shift_request.accepted_by,
        )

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


def login_view(request):
    if request.method == 'POST':
        form = AuthenticationForm(request, data=request.POST)
        if form.is_valid():
            user = form.get_user()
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
