from django.contrib import admin
from .models import (
    Company,
    Notification,
    Position,
    Profile,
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
admin.site.register(Profile)
admin.site.register(Shift)
admin.site.register(ShiftRequest)
admin.site.register(Position)
admin.site.register(Notification)
admin.site.register(ShiftTemplate)
