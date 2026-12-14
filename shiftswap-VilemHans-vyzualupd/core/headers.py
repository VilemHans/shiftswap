from django.http import HttpResponseBadRequest
from django.utils.cache import add_never_cache_headers


CALENDAR_SCRIPTS = (
    ('https://cdn.jsdelivr.net/npm/luxon@3.5.0/build/global/luxon.min.js',
     'sha384-CU0J6nu6GO5gWB5IqOOhPQsG0LKyjpotF5Gw502R+0zbkzKHjDWc6FKSZsNTJfLX'),
    ('https://cdn.jsdelivr.net/npm/fullcalendar@6.1.10/index.global.min.js',
     'sha384-WfE/vOHqht3KDj6FvpwQUf3UxEPUHoGJ3w1yZ8rhpLWnVigt8HjXL2zXqtcfS7mf'),
    ('https://cdn.jsdelivr.net/npm/@fullcalendar/luxon3@6.1.10/index.global.min.js',
     'sha384-L0k8e1gQKJnHE/tuerncNZrnfHt4JpyPjqbe7Nk2nB0Pyru2spbuiCuoRIk4JyfH'),
)


# FullCalendar sets layout styles at runtime. Scripts are restricted separately.
POLICY = '; '.join([
    "default-src 'self'",
    "script-src 'self' " + ' '.join(f"'{integrity}'" for _, integrity in CALENDAR_SCRIPTS),
    "script-src-attr 'none'",
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
    "font-src 'self' https://fonts.gstatic.com data:",
    "img-src 'self' data:",
    "connect-src 'self'",
    "frame-ancestors 'none'",
    "form-action 'self'",
    "base-uri 'none'",
    "object-src 'none'",
])


class BrowserSecurity:
    def __init__(self, get_response):
        self.get_response = get_response

    def process_view(self, request, view, args, kwargs):
        # PostgreSQL text columns cannot store NUL. Reject before view side effects.
        if request.method == 'POST' and any(
            '\x00' in value for _, values in request.POST.lists() for value in values
        ):
            return HttpResponseBadRequest('Neplatný znak ve formuláři.')

    def __call__(self, request):
        response = self.get_response(request)
        response.setdefault('Content-Security-Policy', POLICY)
        response.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=(), payment=()')
        response.setdefault('Cross-Origin-Resource-Policy', 'same-origin')
        if not request.path_info.startswith('/static/'):
            add_never_cache_headers(response)
        return response
