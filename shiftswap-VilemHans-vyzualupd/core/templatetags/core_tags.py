from django import template

from core.models import get_company_login_name

register = template.Library()


@register.filter
def company_login_name(user):
    if user is None:
        return ''
    return get_company_login_name(user)
