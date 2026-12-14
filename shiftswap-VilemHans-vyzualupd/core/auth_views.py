from datetime import timedelta
from smtplib import SMTPException
import logging

import pyotp
import segno
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import PasswordResetConfirmView
from django.db import transaction
from django.contrib.auth.forms import PasswordResetForm
from django.contrib.auth.models import User
from django.db.models import F
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST, require_http_methods

from .access import is_member, is_operator
from .audit import Kind, alert_once, record
from .forms import CompanyAuthenticationForm
from .models import AccountSecurity, AuthLimit
from .security import (
    cipher, clear_limit, digest, enroll, ip_key, matching_step, reserve,
    revoke_all, verify_factor, version,
)

logger = logging.getLogger(__name__)


def _limited(request, template, context, wait):
    response = render(request, template, {**context, 'wait': wait}, status=429)
    response['Retry-After'] = str(wait)
    return response


def _finish(request, user, pending):
    login(request, user, backend=pending['backend'])
    request.session['account_version'] = pending['version']
    if user.is_superuser:
        request.session['operator_verified'] = user.pk
    request.session.set_expiry(settings.SESSION_COOKIE_AGE if pending['remember'] else 0)
    record(Kind.LOGIN, user, platform=pending['admin'])
    return redirect(pending['next'])


def _login_identity(request, admin, form):
    name = form.fields['username'].to_python(request.POST.get('username', ''))
    company = request.POST.get('company_code', '').strip() if not admin else ''
    profile = None if admin else CompanyAuthenticationForm.resolve_profile(company, name)
    # Use the same bucket for an unambiguous login with or without a company code,
    # including the internal username accepted by Django Admin.
    identity = profile.user.username if profile else name
    scope = '' if profile else company
    account = profile.user if profile else None
    if admin:
        account = User.objects.filter(username=name).first()
    elif not profile and not company:
        account = User.objects.filter(
            username=name, is_superuser=True, profile__company__isnull=True,
        ).first()
    return digest('password', (scope.casefold(), identity.casefold())), account


@never_cache
@sensitive_post_parameters('password')
@require_http_methods(['GET', 'POST'])
def sign_in(request, *, admin_form=None, demo=None):
    admin = admin_form is not None
    target = request.POST.get('next') or request.GET.get('next', '')
    if not target.startswith('/') or not url_has_allowed_host_and_scheme(
        target, {request.get_host()}, require_https=request.is_secure(),
    ):
        target = reverse('admin:index' if admin else 'dashboard')
    if admin and request.method == 'GET' and is_operator(request.user):
        return redirect(target)

    form_class = admin_form or CompanyAuthenticationForm
    form = form_class(request, data=request.POST if request.method == 'POST' else None)
    context = {
        **(demo or {}), 'form': form, 'admin_login': admin,
        'next': target, 'remember_me': request.POST.get('remember_me') == '1',
    }
    template = 'core/login.html'
    if request.method == 'POST':
        source = ip_key(request, 'password')
        wait = reserve(source, 50)
        if wait:
            alert_once(source, Kind.SOURCE_LIMIT, platform=True)
            return _limited(request, template, context, wait)
        key, account = _login_identity(request, admin, form)
        wait = reserve(key, 5)
        if wait:
            alert_once(source, Kind.SOURCE_LIMIT, platform=True)
            return _limited(request, template, context, wait)
        if form.is_valid():
            user = form.get_user()
            if not (is_member(user) or is_operator(user)):
                form.add_error(None, 'Neplatný účet.')
            else:
                clear_limit(key)
                AuthLimit.objects.filter(pk=source, attempts__gt=0).update(
                    attempts=F('attempts') - 1, blocked_until=None,
                )
                pending = {
                    'next': target, 'remember': context['remember_me'],
                    'backend': user.backend, 'version': version(user), 'admin': admin,
                }
                request.session.pop('pending_operator', None)
                if not user.is_superuser:
                    return _finish(request, user, pending)
                # No authenticated session exists until the second factor succeeds.
                request.session.flush()
                request.session['pending_operator'] = {
                    **pending, 'uid': user.pk, 'auth': user.get_session_auth_hash(),
                    'expires': (timezone.now() + timedelta(minutes=5)).timestamp(),
                }
                return redirect('operator_verify')
        record(Kind.PASSWORD_FAILED, account, platform=admin)
        alert_once(key, Kind.PASSWORD_LIMIT, account, platform=admin)
        alert_once(source, Kind.SOURCE_LIMIT, platform=True)
    return render(request, template, context)


def _local_setup(request):
    return (
        settings.DEBUG and request.META.get('REMOTE_ADDR') in ('127.0.0.1', '::1')
        and request.get_host().split(':')[0] in ('localhost', '127.0.0.1')
    )


@never_cache
@sensitive_post_parameters('code')
@require_http_methods(['GET', 'POST'])
def operator_verify(request):
    pending = request.session.get('pending_operator')
    if not pending or pending['expires'] <= timezone.now().timestamp():
        request.session.pop('pending_operator', None)
        return redirect('login')
    user = User.objects.filter(pk=pending['uid'], is_active=True, is_superuser=True).first()
    if (not user or not is_operator(user)
            or not constant_time_compare(user.get_session_auth_hash(), pending['auth'])):
        request.session.flush()
        return redirect('login')
    state, _ = AccountSecurity.objects.get_or_create(user=user)
    if state.session_version != pending['version']:
        request.session.flush()
        return redirect('login')

    template = 'core/operator_verify.html'
    context = {}
    if not state.encrypted_totp:
        if not _local_setup(request):
            return render(request, template, {'setup_required': True}, status=403)
        if 'setup' not in pending:
            pending['setup'] = cipher().encrypt(pyotp.random_base32().encode()).decode()
            request.session['pending_operator'] = pending
        context['setup'] = cipher().decrypt(pending['setup'].encode()).decode()
        uri = pyotp.TOTP(context['setup']).provisioning_uri(
            name=user.username, issuer_name='ShiftSwap',
        )
        context['setup_qr'] = segno.make_qr(uri, error='m').png_data_uri(scale=5, border=4)

    if request.method == 'POST':
        key = digest('factor', user.pk)
        wait = reserve(key, 5)
        if wait:
            return _limited(request, template, context, wait)
        code = request.POST.get('code', '').strip()
        codes = None
        if state.encrypted_totp:
            verified = verify_factor(state, code)
        else:
            step = matching_step(context['setup'], code)
            if step is not None:
                codes = enroll(state, context['setup'], step)
            verified = bool(codes)
        if verified:
            clear_limit(key)
            request.session.pop('pending_operator', None)
            if codes:
                pending['version'] += 1
            response = _finish(request, user, pending)
            if codes:
                return render(request, template, {'codes': codes, 'next': pending['next']})
            return response
        record(Kind.FACTOR_FAILED, user, platform=True)
        alert_once(key, Kind.FACTOR_LIMIT, user, platform=True)
        context['failed'] = True
    return render(request, template, context)


@never_cache
@require_http_methods(['GET', 'POST'])
def password_reset(request):
    form = PasswordResetForm(request.POST if request.method == 'POST' else None)
    if request.method == 'POST' and form.is_valid():
        address = form.cleaned_data['email'].casefold()
        if not (reserve(ip_key(request, 'reset'), 20, initial=900)
                or reserve(digest('reset', address), 3, initial=900)):
            try:
                form.save(
                    request=request, use_https=request.is_secure(),
                    email_template_name='core/registration/password_reset_email.txt',
                    html_email_template_name='core/registration/password_reset_email.html',
                    subject_template_name='core/registration/password_reset_subject.txt',
                )
            except (SMTPException, OSError):
                logger.exception('Could not send password reset email')
        messages.success(request, 'Pokud je e-mail přiřazen k aktivnímu účtu, přijde vám odkaz na změnu hesla. Platí jednu hodinu.')
        return redirect('login')
    return render(request, 'core/password.html', {'form': form, 'mode': 'reset'})


@require_http_methods(['GET', 'POST'])
def session_status(request):
    if not request.user.is_authenticated:
        return JsonResponse({'remaining': 0}, status=401)
    return JsonResponse({
        'remaining': request.idle_limit if request.method == 'POST' else request.remaining,
        'user': request.user.pk,
    })


@login_required(login_url='login')
@require_POST
def logout_all(request):
    revoke_all(request.user)
    record(Kind.LOGOUT_ALL, request.user)
    logout(request)
    messages.success(request, 'Odhlášení ze všech zařízení proběhlo úspěšně.')
    return redirect('login')


class AuditedPasswordResetConfirmView(PasswordResetConfirmView):
    @transaction.atomic
    def form_valid(self, form):
        response = super().form_valid(form)
        record(Kind.PASSWORD_RESET, self.user)
        return response
