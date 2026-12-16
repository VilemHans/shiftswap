"""Notification history for the signed-in user and dashboard navigation."""
import logging
from smtplib import SMTPException

from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from .access import company_required, is_member
from .models import Notification


logger = logging.getLogger(__name__)

PAGE_SIZE = 12
OPTIONS = {
    'market': 'Nové nabídky na burze',
    'urgent': 'Urgentní záskoky do 24 hodin',
    'exchange': 'Přímé nabídky, žádosti a jejich výsledky',
    'schedule': 'Nové směny a změny rozvrhu',
    'reminder': 'Připomínky vlastních směn',
    'pending': 'Nevyřízené výměny před začátkem směny',
    'email': 'Posílat vybraná oznámení také e-mailem',
}


@never_cache
@company_required
@require_POST
def preferences(request):
    enabled = set(request.POST.getlist('enabled'))
    if request.POST.get('save') != '1' or not enabled.issubset(OPTIONS):
        return JsonResponse({'error': 'Neplatné nastavení.'}, status=400)
    profile = request.user.profile
    profile.muted_notifications = sorted(OPTIONS.keys() - enabled)
    profile.save(update_fields=['muted_notifications'])
    return JsonResponse({'user': request.user.pk})


def deliver(user, title, message, *, exchange=None, shift=None, category=None, stage=None):
    if not user or not is_member(user):
        return
    category = category or ('exchange' if exchange else 'schedule')
    muted = user.profile.muted_notifications
    if category in muted:
        return False
    # Include the time in the inbox so similar messages can be distinguished
    # even after a shift is removed. Keep the existing email content.
    slot = shift or (exchange.shift if exchange else None)
    inbox_message = message
    if slot and slot.time_range not in message:
        inbox_message = f"{message} {slot.time_range}"
    if stage:
        _, created = Notification.objects.get_or_create(
            user=user, shift_request=exchange, reminder_stage=stage,
            defaults={'title': title, 'message': inbox_message},
        )
        if not created:
            return False
    else:
        Notification.objects.create(
            user=user, title=title, message=inbox_message, shift_request=exchange, shift=shift,
        )
    if user.email and 'email' not in muted:
        email = user.email
        user_id = user.pk

        def send_notification_email():
            try:
                send_mail(title, message, settings.DEFAULT_FROM_EMAIL, [email], fail_silently=False)
            except (SMTPException, OSError):
                logger.exception("Could not email notification to user %s", user_id)

        transaction.on_commit(send_notification_email)
    return True



def notification_id(raw):
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise Http404
    if not 0 < value < 2**63:
        raise Http404
    return value


def items_for(query, limit):
    rows = query.order_by('-pk').values(
        'id', 'title', 'message', 'created_at', 'is_read', 'shift_id', 'shift_request_id',
    )[:limit]
    for row in rows:
        exchange = row.pop('shift_request_id')
        shift = row.pop('shift_id')
        row['target'] = 'exchange' if exchange else 'shift' if shift else None
        yield row


@never_cache
@company_required
@require_GET
def history(request):
    notifications = Notification.objects.filter(user=request.user)
    unread = notifications.filter(is_read=False)
    query = unread if request.GET.get('unread') == '1' else notifications
    if 'before' in request.GET:
        query = query.filter(pk__lt=notification_id(request.GET['before']))
    items = list(items_for(query, PAGE_SIZE + 1))
    return JsonResponse({
        'user': request.user.pk,
        'unread': unread.count(),
        'items': items[:PAGE_SIZE],
        'more': len(items) > PAGE_SIZE,
    })


@never_cache
@company_required
@require_POST
def mark_read(request):
    own = Notification.objects.filter(user=request.user)
    unread = own.filter(is_read=False)
    if 'id' in request.POST:
        item = get_object_or_404(own, pk=notification_id(request.POST['id']))
        unread.filter(pk=item.pk).update(is_read=True)
    elif 'through' in request.POST:
        # Keep new arrivals unread if they arrived after the panel opened.
        unread.filter(pk__lte=notification_id(request.POST['through'])).update(is_read=True)
    else:
        unread.update(is_read=True)
    if request.headers.get('Accept') == 'application/json':
        return JsonResponse({'user': request.user.pk, 'unread': unread.count()})
    return redirect('dashboard')


def page_for(items, target_id, default, size):
    if target_id:
        for index, item in enumerate(items):
            if item.pk == target_id:
                return index // size + 1
    return default


def destination(notice, personal, team, history, shifts, market):
    # Work only with the already permission-filtered dashboard data.
    if not notice:
        return ''
    exchange = notice.shift_request_id
    if exchange:
        if any(row.pk == exchange for row in team):
            return f'team-exchange-{exchange}'
        if any(row.pk == exchange for row in personal):
            return f'exchange-{exchange}'
        if any(row.pk == exchange for row in history):
            return f'past-exchange-{exchange}'
    if notice.shift_id:
        if any(row.pk == notice.shift_id for row in shifts):
            return f'upcoming-{notice.shift_id}'
        if any(row.pk == notice.shift_id for row in market):
            return f'market-shift-{notice.shift_id}'
    return ''
