import logging
from datetime import timedelta

from django.conf import settings
from django.core.mail import send_mail
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from core.exchange import close_expired_offers
from core.models import Notification, Shift


logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = 'Create in-app reminders for assigned shifts starting within 24 hours.'

    def handle(self, *args, **options):
        now = timezone.now()
        close_expired_offers(now)
        upcoming = Shift.objects.filter(
            company_id=F('user__profile__company_id'),
            user__profile__is_active=True,
            status='assigned',
            user__is_active=True,
            start_time__gt=now,
            start_time__lte=now + timedelta(hours=24),
            reminder_sent_at__isnull=True,
        ).order_by('start_time')
        upcoming_ids = upcoming.values_list('id', flat=True)

        sent = 0
        for shift_id in list(upcoming_ids):
            with transaction.atomic():
                shift = upcoming.select_for_update(of=('self',)).select_related(
                    'user', 'company',
                ).filter(pk=shift_id).first()
                if not shift or shift.start_time <= now or shift.start_time > now + timedelta(hours=24):
                    continue

                claimed = Shift.objects.filter(
                    pk=shift.pk,
                    reminder_sent_at__isnull=True,
                ).update(reminder_sent_at=now)
                if not claimed:
                    continue

                message = f"Připomínáme vaši směnu {shift.time_range} v provozovně {shift.company.name}."
                Notification.objects.create(
                    user=shift.user,
                    title='Připomínka nadcházející směny',
                    message=message,
                    shift=shift,
                )
                if shift.user.email:
                    user_id = shift.user_id
                    email = shift.user.email
                    subject = 'Připomínka nadcházející směny'

                    def send_reminder_email():
                        try:
                            send_mail(
                                subject,
                                message,
                                settings.DEFAULT_FROM_EMAIL,
                                [email],
                                fail_silently=False,
                            )
                        except Exception:
                            logger.exception('Could not send shift reminder to user %s', user_id)

                    transaction.on_commit(send_reminder_email)
                sent += 1

        self.stdout.write(self.style.SUCCESS(f'Vytvořeno připomínek: {sent}'))
