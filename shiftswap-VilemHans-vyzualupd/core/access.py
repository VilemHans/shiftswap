from functools import wraps

from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.shortcuts import redirect

from .models import Position, Shift, ShiftRequest


def is_member(user):
    profile = getattr(user, 'profile', None)
    return bool(
        user.is_active and profile and profile.is_active
        and profile.company_id and profile.role in ('employee', 'manager')
    )


def is_operator(user):
    profile = getattr(user, 'profile', None)
    return user.is_active and user.is_staff and user.is_superuser and (
        profile is None or profile.is_active
    )


def company_required(view=None, *, redirect_operator=False):
    if view is None:
        return lambda func: company_required(func, redirect_operator=redirect_operator)

    @login_required(login_url='login')
    @wraps(view)
    def checked(request, *args, **kwargs):
        if not is_member(request.user):
            if redirect_operator and is_operator(request.user):
                return redirect('admin:index')
            raise PermissionDenied
        request.company = request.user.profile.company
        return view(request, *args, **kwargs)

    return checked


def active_managers(company):
    return User.objects.filter(
        profile__company=company, profile__role='manager',
        is_active=True, profile__is_active=True,
    ).select_related('profile')


def company_shifts(company):
    if company is None:
        return Shift.objects.none()
    return Shift.objects.filter(
        Q(position__isnull=True) | Q(position__in=Position.objects.filter(company=company)),
        company=company, user__profile__company=company,
    )


def company_requests(company, *, history=False):
    # Keep completed requests after deletion of the original shift.
    if company is None:
        return ShiftRequest.objects.none()
    shifts = company_shifts(company)
    visible = Q(shift__in=shifts)
    if history:
        visible |= Q(shift__isnull=True) & ~Q(status='pending')
    return ShiftRequest.objects.filter(
        visible,
        Q(offered_shift__isnull=True) | Q(offered_shift__in=shifts),
        offered_by__profile__company=company,
        accepted_by__profile__company=company,
    )
