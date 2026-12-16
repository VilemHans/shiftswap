from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from core.exchange import close_expired_offers
from core.models import Shift
from core.notifications import deliver
from core.reminders import remind_pending


class Command(BaseCommand):
    help = 'Remind current owners about upcoming shifts within 24 hours and pending exchanges within 2 hours.'

    def handle(self, *args, **options):
        now = timezone.now()
        close_expired_offers(now)
        upcoming = Shift.objects.filter(
            company_id=F('user__profile__company_id'),
            user__profile__is_active=True,
            status__in=('assigned', 'offered'),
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
                    'user__profile', 'company',
                ).filter(pk=shift_id).first()
                if not shift or shift.start_time <= timezone.now():
                    continue

                claimed = Shift.objects.filter(
                    pk=shift.pk,
                    reminder_sent_at__isnull=True,
                ).update(reminder_sent_at=now)
                if not claimed:
                    continue

                message = f"Připomínáme vaši směnu {shift.time_range} v provozovně {shift.company.name}."
                if deliver(shift.user, 'Připomínka nadcházející směny', message, shift=shift, category='reminder'):
                    sent += 1
                else:
                    # Release the claim if delivery was muted. The owner can
                    # still enable reminders before the shift begins.
                    transaction.set_rollback(True)

        sent += remind_pending()
        self.stdout.write(self.style.SUCCESS(f'Vytvořeno připomínek: {sent}'))
