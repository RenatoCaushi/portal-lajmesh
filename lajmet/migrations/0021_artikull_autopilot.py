from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('lajmet', '0020_lajmifundit'),
    ]

    operations = [
        migrations.AddField(
            model_name='artikull',
            name='burimi_emri',
            field=models.CharField(blank=True, default='', max_length=100, verbose_name='Burimi (autopilot)'),
        ),
        migrations.AddField(
            model_name='artikull',
            name='burimi_url',
            field=models.URLField(blank=True, max_length=500, null=True, unique=True, verbose_name='Linku i burimit (autopilot)'),
        ),
        migrations.AddField(
            model_name='artikull',
            name='foto_jashtme',
            field=models.URLField(blank=True, default='', max_length=500, verbose_name='Foto nga burimi (autopilot)'),
        ),
    ]
