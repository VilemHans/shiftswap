"""Shared login limits, session revocation and operator verification."""
import base64
import math
import secrets
from datetime import timedelta

import pyotp
from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.contrib.auth import logout
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from .audit import Kind, record
from .models import AccountSecurity, AuthLimit


def digest(purpose, value):
    return salted_hmac('shiftswap.' + purpose, str(value), algorithm='sha256').hexdigest()


def reserve(key, threshold, *, initial=30, maximum=900):
    """Count before verification so concurrent requests cannot share a free attempt."""
    now = timezone.now()
    expiry = now + timedelta(minutes=30)
    with transaction.atomic():
        # This first write also serializes writers in local SQLite.
        AuthLimit.objects.filter(expires_at__lte=now).delete()
        row, _ = AuthLimit.objects.select_for_update().get_or_create(
            key=key, defaults={'expires_at': expiry},
        )
        if row.blocked_until and row.blocked_until > now:
            return math.ceil((row.blocked_until - now).total_seconds())
        row.attempts += 1
        row.expires_at = expiry
        if row.attempts >= threshold:
            delay = min(maximum, initial * 2 ** min(10, row.attempts - threshold))
            row.blocked_until = now + timedelta(seconds=delay)
        row.save()
    return 0


def ip_key(request, action):
    # Forwarded headers are not trusted by the application.
    return digest(action + '.ip', request.META.get('REMOTE_ADDR', 'unknown'))


def clear_limit(key):
    AuthLimit.objects.filter(pk=key).delete()


def version(user):
    return AccountSecurity.objects.filter(user=user).values_list('session_version', flat=True).first() or 0


def revoke_all(user):
    state, _ = AccountSecurity.objects.get_or_create(user=user)
    AccountSecurity.objects.filter(pk=state.pk).update(session_version=F('session_version') + 1)


class SessionGuard:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = request.user
        if user.is_authenticated:
            request.idle_limit = (
                settings.OPERATOR_IDLE_SECONDS if user.is_superuser else settings.SESSION_IDLE_SECONDS
            )
            previous = request.session.get('last_activity', 0)
            now = timezone.now().timestamp()
            request.remaining = math.ceil(request.idle_limit - (now - previous))
            revision = version(user)
            if (request.remaining <= 0 or previous > now + 60
                    or request.session.get('account_version', 0) != revision
                    or (user.is_superuser and request.session.get('operator_verified') != user.pk)):
                logout(request)
        response = self.get_response(request)
        # Rejected requests and a tab checking its expiry must not keep it alive.
        if (hasattr(request, 'idle_limit') and request.user.is_authenticated
                and response.status_code < 400 and request.resolver_match
                and request.headers.get('Sec-Fetch-Site') != 'cross-site'
                and (request.resolver_match.url_name not in ('session_status', 'exchange_updates') or request.method == 'POST')):
            request.session['last_activity'] = now
        return response


def cipher():
    key = bytes.fromhex(digest('totp.encryption', 'v1'))
    return Fernet(base64.urlsafe_b64encode(key))


def matching_step(secret, code):
    if len(code) != 6 or not code.isascii() or not code.isdigit():
        return None
    otp = pyotp.TOTP(secret)
    now = timezone.now()
    for delta in (0, -1, 1):
        instant = now + timedelta(seconds=delta * otp.interval)
        if otp.verify(code, for_time=instant):
            return otp.timecode(instant)
    return None


@transaction.atomic
def enroll(state, secret, step):
    codes = [secrets.token_hex(10) for _ in range(8)]
    changed = AccountSecurity.objects.filter(
        pk=state.pk, session_version=state.session_version,
    ).update(
        encrypted_totp=cipher().encrypt(secret.encode()).decode(),
        recovery_hashes=[digest('recovery', code) for code in codes],
        last_step=step, session_version=F('session_version') + 1,
    )
    if changed:
        record(Kind.FACTOR_SETUP, state.user, platform=True)
        return codes
    return None


@transaction.atomic
def verify_factor(state, code):
    current = AccountSecurity.objects.filter(pk=state.pk, session_version=state.session_version)
    if len(code) == 20 and code.isascii():
        hashes = state.recovery_hashes
        candidate = digest('recovery', code.lower())
        if not any(constant_time_compare(candidate, item) for item in hashes):
            return False
        used = current.filter(recovery_hashes=hashes).update(
            recovery_hashes=[item for item in hashes if item != candidate],
        )
        if used:
            record(Kind.RECOVERY, state.user, platform=True)
        return bool(used)
    try:
        secret = cipher().decrypt(state.encrypted_totp.encode()).decode()
    except InvalidToken:
        return False
    step = matching_step(secret, code)
    return step is not None and bool(current.filter(last_step__lt=step).update(last_step=step))
