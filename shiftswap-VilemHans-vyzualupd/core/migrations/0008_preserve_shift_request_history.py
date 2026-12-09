from django.db import migrations, models
import django.db.models.deletion
from django.utils import timezone


def populate_shift_summaries(apps, schema_editor):
    ShiftRequest = apps.get_model('core', 'ShiftRequest')
    for request in ShiftRequest.objects.select_related('shift').iterator():
        shift = request.shift
        if shift is None:
            continue
        start = timezone.localtime(shift.start_time).strftime('%d.%m.%Y %H:%M')
        end = timezone.localtime(shift.end_time).strftime('%H:%M')
        note = f" ({shift.note})" if shift.note else ''
        request.shift_summary = f"{start} – {end}{note}"[:255]
        request.save(update_fields=['shift_summary'])


class Migration(migrations.Migration):
    dependencies = [
        ('core', '0007_shiftrequest_cancelled_status'),
    ]

    operations = [
        migrations.AddField(
            model_name='shiftrequest',
            name='shift_summary',
            field=models.CharField(blank=True, max_length=255),
        ),
        migrations.RunPython(populate_shift_summaries, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='shiftrequest',
            name='shift',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, to='core.shift'),
        ),
    ]

