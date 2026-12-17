from django import template

from core.exchange import offer_revision
from core.models import get_company_login_name

register = template.Library()
register.filter('shift_revision', offer_revision)


@register.filter
def company_login_name(user):
    if user is None:
        return ''
    return get_company_login_name(user)
