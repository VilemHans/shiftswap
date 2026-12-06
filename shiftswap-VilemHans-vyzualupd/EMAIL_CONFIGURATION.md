# E-mail configuration

The application uses Django's console e-mail backend when `DJANGO_EMAIL_HOST` is
unset. In that mode, invitation and password-reset messages are written to the
server console for development.

For SMTP, configure these environment variables before starting Django:

| Variable | Example | Notes |
| --- | --- | --- |
| `DJANGO_EMAIL_HOST` | `smtp.example.com` | Enables the SMTP backend |
| `DJANGO_EMAIL_PORT` | `587` | Defaults to `587` |
| `DJANGO_EMAIL_HOST_USER` | `shifts@example.com` | SMTP username and default sender |
| `DJANGO_EMAIL_HOST_PASSWORD` | — | Keep this secret; do not commit it |
| `DJANGO_EMAIL_USE_TLS` | `True` | STARTTLS; defaults to `True` |
| `DJANGO_EMAIL_USE_SSL` | `False` | Implicit TLS; disables STARTTLS |
| `DJANGO_DEFAULT_FROM_EMAIL` | `shifts@example.com` | Optional sender override |

Use the SMTP provider's recommended port and encryption mode. The manager
invitation flow creates an account with no usable password and sends the
employee a one-time Django password-setup link.
