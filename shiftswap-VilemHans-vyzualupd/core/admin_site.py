from django.contrib.admin import AdminSite
from django.contrib.admin.forms import AdminAuthenticationForm

from .access import is_operator
from .audit import recent_alerts
from .auth_views import sign_in
from .models import SecurityEvent


class OperatorLoginForm(AdminAuthenticationForm):
    def confirm_login_allowed(self, user):
        super().confirm_login_allowed(user)
        if not is_operator(user):
            raise self.get_invalid_login_error()


class OperatorSite(AdminSite):
    login_form = OperatorLoginForm
    index_template = 'admin/operator_index.html'

    def index(self, request, extra_context=None):
        recent = recent_alerts(SecurityEvent.objects.all()).count()
        return super().index(request, {**(extra_context or {}), 'security_alert_count': recent})

    def login(self, request, extra_context=None):
        return sign_in(request, admin_form=self.login_form)

    def has_permission(self, request):
        return is_operator(request.user)
