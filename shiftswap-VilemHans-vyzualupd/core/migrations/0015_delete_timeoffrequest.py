from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0014_alter_shifttemplate_options_and_more'),
    ]

    operations = [
        migrations.DeleteModel(
            name='TimeOffRequest',
        ),
    ]
