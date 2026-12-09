from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0006_direct_offer_acceptance'),
    ]

    operations = [
        migrations.AlterField(
            model_name='shiftrequest',
            name='status',
            field=models.CharField(
                choices=[
                    ('cancelled', '\u005Aru\u0161eno'),
                    ('pending', '\u010Cek\u00E1 na schv\u00E1len\u00ED mana\u017Eerem'),
                    ('approved', 'Schv\u00E1leno'),
                    ('rejected', 'Zam\u00EDtnuto'),
                ],
                default='pending',
                max_length=20,
            ),
        ),
    ]
