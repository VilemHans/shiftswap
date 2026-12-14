from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.models import User

from .audit import Kind, record, recent_alerts
from .security import revoke_all
from .models import (
    Company,
    Notification,
    Position,
    Profile,
    SecurityEvent,
    Shift,
    ShiftRequest,
    ShiftSwapLog,
    ShiftTemplate,
)


@admin.register(ShiftSwapLog)
class ShiftSwapLogAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'action', 'from_user', 'to_user', 'performed_by', 'shift_summary', 'company')
    list_filter = ('action', 'company', 'created_at')
    search_fields = (
        'from_user__profile__login_name', 'to_user__profile__login_name',
        'performed_by__profile__login_name', 'from_user__username',
        'to_user__username', 'performed_by__username', 'shift_summary',
    )
    readonly_fields = ('created_at', 'company', 'shift', 'action', 'from_user', 'to_user', 'performed_by', 'shift_summary')


admin.site.register(Company)
admin.site.register(Shift)
admin.site.register(ShiftRequest)
admin.site.register(Position)
admin.site.register(Notification)
admin.site.register(ShiftTemplate)


class RecentAlertsFilter(admin.SimpleListFilter):
    title = 'Upozornění'
    parameter_name = 'recent_alerts'

    def lookups(self, request, model_admin):
        return [('yes', 'Za posledních 24 hodin')]

    def queryset(self, request, queryset):
        if self.value() == 'yes':
            return recent_alerts(queryset)
        return queryset


@admin.register(SecurityEvent)
class SecurityEventAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'kind', 'company', 'account_label', 'actor_label')
    list_filter = (RecentAlertsFilter, 'kind', 'company', 'created_at')
    search_fields = ('account_label', 'actor_label')
    list_select_related = ('company',)
    actions = None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Profile)
class ProfileAdmin(admin.ModelAdmin):
    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        profile = form.instance
        user = profile.user
        changed = set(form.changed_data)
        if not change:
            record(Kind.CREATED, user, actor=request.user)
            return
        if changed & {'user', 'company'}:
            record(Kind.MEMBERSHIP, user, actor=request.user, platform=True)
        if 'role' in changed:
            kind = Kind.MANAGER if profile.role == 'manager' else Kind.EMPLOYEE
            record(kind, user, actor=request.user)
        if 'is_active' in changed:
            record(Kind.ENABLED if profile.is_active else Kind.DISABLED, user, actor=request.user)
        if 'positions' in changed:
            record(Kind.POSITIONS, user, actor=request.user)
        if changed & {'role', 'is_active', 'company', 'user'}:
            revoke_all(user)


admin.site.unregister(User)


@admin.register(User)
class AuditedUserAdmin(UserAdmin):
    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        user = form.instance
        if not change:
            record(Kind.CREATED, user, actor=request.user, platform=True)
            return
        changed = set(form.changed_data)
        permissions = changed & {'is_staff', 'is_superuser', 'groups', 'user_permissions'}
        if permissions:
            record(Kind.PERMISSIONS, user, actor=request.user, platform=True)
        if 'is_active' in changed:
            record(Kind.ENABLED if user.is_active else Kind.DISABLED, user, actor=request.user)
        if 'email' in changed:
            record(Kind.EMAIL_CHANGED, user, actor=request.user)
        if permissions or 'is_active' in changed:
            revoke_all(user)
