from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('members', '0023_sante_app_confirmed'),
    ]

    operations = [
        migrations.AddField(
            model_name='member',
            name='twc_home_confirmed_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
