# ShiftSwap

## Local development

On Windows, run `start-local.ps1` from this directory. It checks the virtual
environment and rebuilds it with `uv` when the configured Python has moved.
The app opens at `http://127.0.0.1:8000`.

For a manual setup, install the packages from `requirements.txt`, then start
the server with debug mode explicitly enabled. In PowerShell:

```powershell
$env:DJANGO_DEBUG = 'True'
$env:DJANGO_SECRET_KEY = 'local-development-only'
python manage.py runserver
```

The fallback secret is intended only for local development. Do not use it for a
public deployment.

## Production configuration

Before starting the application, set these environment variables:

- `DJANGO_SECRET_KEY`: a long, random secret kept outside the repository.
- `DJANGO_ALLOWED_HOSTS`: comma-separated hostnames serving the application,
  for example `shifts.example.com`.
- `DJANGO_DEBUG`: leave unset or set it to `False`.
- `DATABASE_URL`: a PostgreSQL connection URL. Keep the Supabase database
  password in the hosting provider's secret environment settings, never in Git.
- `DB_CONN_MAX_AGE` (optional): persistent connection lifetime in seconds;
  defaults to `60`.

For Supabase, use the direct connection when the hosting network supports IPv6,
or the Supavisor session pooler from an IPv4-only host. Keep `sslmode=require`
in the URL. After configuring the URL, run `python manage.py migrate` against
that database before starting the app. Local debug mode continues to use
`db.sqlite3` when `DATABASE_URL` is unset.

The application refuses to start in production mode if the secret key, host
list, or database URL is missing, and rejects `*` in the production host list.

## Planning and reminders

Managers can save weekly shift templates and generate matching shifts for up to
12 weeks. Employees can download upcoming shifts as an `.ics` calendar file
from the shifts panel.

To create an in-app and email reminder during the 24 hours before a shift,
schedule this command to run hourly with the same environment and database as
the application:

```powershell
python manage.py send_shift_reminders
```

The command records each reminder on the shift so repeated runs do not send it
again. Configure SMTP as described in `EMAIL_CONFIGURATION.md` for email
delivery. The demo-data script only runs with `DJANGO_DEBUG=True` and without
`DATABASE_URL`.
