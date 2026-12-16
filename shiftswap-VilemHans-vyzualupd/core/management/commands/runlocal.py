"""Run the development server and its local exchange reminder loop together."""
import logging
from threading import Thread
from time import sleep

from django.conf import settings
from django.contrib.staticfiles.management.commands.runserver import Command as RunServer
from django.core.management.base import CommandError
from django.db import close_old_connections

from core.reminders import remind_pending


def watch_pending():
    while True:
        try:
            remind_pending()
        except Exception:
            logging.getLogger(__name__).exception("Exchange reminder check failed")
        finally:
            close_old_connections()
        sleep(60)


class Command(RunServer):
    help = 'Start ShiftSwap locally with pending exchange reminders.'

    def handle(self, *args, **options):
        if not settings.DEBUG:
            raise CommandError('runlocal requires debug mode.')
        super().handle(*args, **options)

    def on_bind(self, server_port):
        super().on_bind(server_port)
        Thread(target=watch_pending, daemon=True, name='exchange-reminders').start()
