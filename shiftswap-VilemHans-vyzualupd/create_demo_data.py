import os
import django
from datetime import timedelta
from django.utils import timezone

if os.environ.get('DJANGO_DEBUG', '').strip().lower() not in ('1', 'true', 'yes'):
    raise SystemExit('Demo data can only be created when DJANGO_DEBUG=True.')
if os.environ.get('DATABASE_URL', '').strip():
    raise SystemExit('Demo data cannot be created while DATABASE_URL is configured.')

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'shift_swap.settings')
django.setup()

from django.contrib.auth.models import User
from django.db import transaction
from core.models import Company, Profile, Shift

print("Vytvářím ukázková data...")

with transaction.atomic():
    # 1. Provozovna
    company, _ = Company.objects.get_or_create(name="Centrála Praha")

    # 2. Uživatelé
    def get_or_create_user(username, password, role):
        user = User.objects.filter(username=username).first()
        if user is None:
            user = User.objects.create_user(username=username, password=password)
            Profile.objects.create(user=user, company=company, role=role)
        elif not Profile.objects.filter(user=user, company=company, login_name=username, role=role).exists():
            raise SystemExit(f'Účet {username} už existuje mimo demo. Jeho nastavení zůstalo beze změny.')
        return user

    jan = get_or_create_user("jan", "heslo123", "employee")
    petr = get_or_create_user("petr", "heslo123", "employee")
    vilem = get_or_create_user("vilem", "heslo123", "employee")
    # The demo manager only needs access to their own company.
    get_or_create_user("admin", "heslo123", "manager")

    # 3. Ukázkové směny
    now = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)

    # Janovy směny
    Shift.objects.get_or_create(
        user=jan,
        company=company,
        start_time=now + timedelta(days=1, hours=8),
        end_time=now + timedelta(days=1, hours=16, minutes=30),
        defaults={'note': 'Ranní směna - sklad', 'status': 'assigned'}
    )

    Shift.objects.get_or_create(
        user=jan,
        company=company,
        start_time=now + timedelta(days=3, hours=14),
        end_time=now + timedelta(days=3, hours=22),
        defaults={'note': 'Odpolední směna - pokladna', 'status': 'offered'}
    )

    # Petrovy směny na burze
    Shift.objects.get_or_create(
        user=petr,
        company=company,
        start_time=now + timedelta(days=2, hours=8),
        end_time=now + timedelta(days=2, hours=16),
        defaults={'note': 'Nabízím směnu k výměně', 'status': 'offered'}
    )

    Shift.objects.get_or_create(
        user=petr,
        company=company,
        start_time=now + timedelta(days=4, hours=6),
        end_time=now + timedelta(days=4, hours=14, minutes=30),
        defaults={'note': 'Víkendová ranní směna', 'status': 'offered'}
    )

print("Hotovo! Byli vytvořeni uživatelé:")
print(" - Uživatel: 'jan' | Heslo: 'heslo123' (Zaměstnanec)")
print(" - Uživatel: 'petr' | Heslo: 'heslo123' (Zaměstnanec)")
print(" - Uživatel: 'vilem' | Heslo: 'heslo123' (Zaměstnanec)")
print(" - Uživatel: 'admin' | Heslo: 'heslo123' (Manažer)")
