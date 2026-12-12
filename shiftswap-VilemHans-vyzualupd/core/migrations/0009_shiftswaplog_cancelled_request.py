from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0008_preserve_shift_request_history'),
    ]

    operations = [
        migrations.AlterField(
            model_name='shiftswaplog',
            name='action',
            field=models.CharField(
                choices=[
                    ('approved', 'V\u00fdm\u011bna schv\u00e1lena'),
                    ('rejected', '\u017d\u00e1dost zam\u00edtnuta'),
                    ('cancelled_request', '\u017d\u00e1dost zru\u0161ena po potvrzen\u00ed'),
                    ('offered', 'Nab\u00eddnuto na burzu'),
                    ('cancelled_offer', 'Nab\u00eddka sta\u017eena'),
                    ('created', 'Sm\u011bna vytvo\u0159ena mana\u017eerem'),
                    ('edited', 'Sm\u011bna upravena mana\u017eerem'),
                ],
                default='approved',
                max_length=20,
            ),
        ),
    ]
