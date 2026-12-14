from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('lajmet', '0022_kategoria_lifestyle'),
    ]

    operations = [
        migrations.CreateModel(
            name='AutopilotKuota',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('dita', models.DateField(unique=True, verbose_name='Dita e kuotës (ora e Paqësorit)')),
                ('thirrje', models.PositiveIntegerField(default=0, verbose_name='Thirrje sot')),
                ('ora', models.DateTimeField(blank=True, null=True, verbose_name='Ora aktuale')),
                ('thirrje_ore', models.PositiveIntegerField(default=0, verbose_name='Thirrje këtë orë')),
                ('bllokuar_deri', models.DateTimeField(blank=True, null=True, verbose_name='Pritet deri')),
                ('limiti_mesuar', models.PositiveIntegerField(blank=True, null=True, verbose_name='Limiti ditor (nga Google)')),
            ],
            options={
                'verbose_name': 'Kuota e autopilotit',
                'verbose_name_plural': 'Kuota e autopilotit',
                'ordering': ['-dita'],
            },
        ),
    ]
