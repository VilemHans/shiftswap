from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import login, logout
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.decorators import login_required
from django.utils import timezone
from .models import Shift, ShiftRequest, Profile, Company


@login_required(login_url='login')
def dashboard(request):
    user_shifts = Shift.objects.filter(user=request.user).order_by('start_time')
    market_shifts = Shift.objects.filter(status='offered').exclude(user=request.user).order_by('start_time')
    pending_requests = ShiftRequest.objects.filter(offered_by=request.user, status='pending').select_related('shift', 'accepted_by')

    # IDs směn, o které již přihlášený uživatel zažádal a žádost čeká na schválení
    user_requested_shift_ids = set(
        ShiftRequest.objects.filter(
            accepted_by=request.user,
            status='pending'
        ).values_list('shift_id', flat=True)
    )

    for shift in market_shifts:
        shift.is_requested = shift.id in user_requested_shift_ids

    # Odeslané žádosti přihlášeného uživatele (přehled mých žádostí)
    my_sent_requests = ShiftRequest.objects.filter(
        accepted_by=request.user
    ).select_related('shift', 'shift__user').order_by('-created_at')[:10]

    # Uživatelský profil a firma
    user_profile = getattr(request.user, 'profile', None)

    # Příprava událostí pro FullCalendar v lokálním časovém pásmu
    events = []

    # 1. Moje směny
    for shift in user_shifts:
        is_offered = shift.status == 'offered'
        status_label = "Nabídnuto k výměně" if is_offered else "Přiřazená směna"
        start_local = timezone.localtime(shift.start_time)
        end_local = timezone.localtime(shift.end_time) if shift.end_time else None
        start_iso = start_local.strftime('%Y-%m-%dT%H:%M:%S')
        end_iso = end_local.strftime('%Y-%m-%dT%H:%M:%S') if end_local else None
        date_str = f"{start_local.strftime('%d.%m.%Y %H:%M')}" + (f" – {end_local.strftime('%H:%M')}" if end_local else "")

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
                'canOffer': shift.status == 'assigned',
                'canCancelOffer': shift.status == 'offered',
                'dateStr': date_str,
            }
        })

    # 2. Volné směny z burzy
    for shift in market_shifts:
        is_req = shift.id in user_requested_shift_ids
        title_prefix = "Zažádáno" if is_req else "Volná"
        owner_name = shift.user.username if shift.user else "Kolega"
        start_local = timezone.localtime(shift.start_time)
        end_local = timezone.localtime(shift.end_time) if shift.end_time else None
        start_iso = start_local.strftime('%Y-%m-%dT%H:%M:%S')
        end_iso = end_local.strftime('%Y-%m-%dT%H:%M:%S') if end_local else None
        date_str = f"{start_local.strftime('%d.%m.%Y %H:%M')}" + (f" – {end_local.strftime('%H:%M')}" if end_local else "")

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
                'dateStr': date_str,
            }
        })

    return render(request, 'core/dashboard.html', {
        'shifts': user_shifts,
        'market_shifts': market_shifts,
        'user_requested_shift_ids': user_requested_shift_ids,
        'pending_requests': pending_requests,
        'my_sent_requests': my_sent_requests,
        'user_profile': user_profile,
        'calendar_events': events
    })


@login_required(login_url='login')
def offer_shift(request, shift_id):
    shift = get_object_or_404(Shift, id=shift_id, user=request.user)
    shift.status = 'offered'
    shift.save()
    return redirect('dashboard')


@login_required(login_url='login')
def cancel_offer(request, shift_id):
    shift = get_object_or_404(Shift, id=shift_id, user=request.user, status='offered')
    shift.status = 'assigned'
    shift.save()
    ShiftRequest.objects.filter(shift=shift, status='pending').delete()
    return redirect('dashboard')


@login_required(login_url='login')
def request_shift(request, shift_id):
    shift = get_object_or_404(Shift, id=shift_id, status='offered')
    if shift.user != request.user:
        ShiftRequest.objects.get_or_create(
            shift=shift,
            offered_by=shift.user,
            accepted_by=request.user,
            status='pending'
        )
    return redirect('dashboard')


@login_required(login_url='login')
def cancel_request(request, shift_id):
    shift = get_object_or_404(Shift, id=shift_id, status='offered')
    ShiftRequest.objects.filter(
        shift=shift,
        accepted_by=request.user,
        status='pending'
    ).delete()
    return redirect('dashboard')


@login_required(login_url='login')
def approve_request(request, request_id):
    shift_request = get_object_or_404(ShiftRequest, id=request_id, offered_by=request.user)

    shift = shift_request.shift
    shift.user = shift_request.accepted_by
    shift.status = 'assigned'
    shift.save()

    shift_request.status = 'approved'
    shift_request.save()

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
    return render(request, 'core/login.html', {'form': form})


def logout_view(request):
    logout(request)
    return redirect('login')
