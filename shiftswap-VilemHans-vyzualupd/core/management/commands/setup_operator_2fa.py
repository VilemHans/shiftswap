from getpass import getpass

import pyotp
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError

from core.access import is_operator
from core.models import AccountSecurity
from core.security import enroll, matching_step


class Command(BaseCommand):
    help = 'Pair or replace an operator authenticator from a trusted interactive console.'

    def add_arguments(self, parser):
        parser.add_argument('username')
        parser.add_argument('--replace', action='store_true')

    def handle(self, *args, **options):
        user = User.objects.filter(username=options['username']).first()
        if not user or not is_operator(user):
            raise CommandError('Účet není aktivním správcem platformy.')
        state, _ = AccountSecurity.objects.get_or_create(user=user)
        if state.encrypted_totp and not options['replace']:
            raise CommandError('Ověřování je již nastavené. Pro výměnu použijte --replace.')
        secret = pyotp.random_base32()
        self.stdout.write('Do ověřovací aplikace přidejte časový klíč pro ShiftSwap (TOTP).')
        self.stdout.write(secret)
        step = matching_step(secret, getpass('Šestimístný kód z aplikace: ').strip())
        if step is None:
            raise CommandError('Neplatný kód. Původní nastavení zůstalo zachováno.')
        codes = enroll(state, secret, step)
        if not codes:
            raise CommandError('Nastavení se mezitím změnilo. Spusťte příkaz znovu.')
        self.stdout.write('Ověření nastaveno. Uložte si jednorázové záložní kódy:')
        for code in codes:
            self.stdout.write(code)
