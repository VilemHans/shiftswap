from django.db import migrations, models
from django.db.models import Q
from django.utils.text import slugify


def populate_company_codes_and_login_names(apps, schema_editor):
    Company = apps.get_model('core', 'Company')
    Profile = apps.get_model('core', 'Profile')
    database = schema_editor.connection.alias

    for company in Company.objects.using(database).order_by('pk'):
        base = slugify(company.name)[:24] or 'firma'
        company.code = f'{base}-{company.pk}'[:40]
        company.save(update_fields=['code'])

    profiles = Profile.objects.using(database).select_related('user')
    for profile in profiles.iterator():
        profile.login_name = profile.user.username
        profile.save(update_fields=['login_name'])


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0009_shiftswaplog_cancelled_request'),
    ]

    operations = [
        migrations.AddField(
            model_name='company',
            name='code',
            field=models.SlugField(blank=True, max_length=40, null=True, unique=True, verbose_name='Kód firmy'),
        ),
        migrations.AddField(
            model_name='profile',
            name='login_name',
            field=models.CharField(blank=True, default='', max_length=150, verbose_name='Přihlašovací jméno v rámci firmy'),
        ),
        migrations.RunPython(populate_company_codes_and_login_names, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='company',
            name='code',
            field=models.SlugField(blank=True, max_length=40, unique=True, verbose_name='Kód firmy'),
        ),
        migrations.AddConstraint(
            model_name='profile',
            constraint=models.UniqueConstraint(
                condition=Q(company__isnull=False),
                fields=('company', 'login_name'),
                name='unique_company_login_name',
            ),
        ),
    ]
