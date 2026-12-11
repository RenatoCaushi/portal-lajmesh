from django.db import migrations


def krijo_lifestyle(apps, schema_editor):
    Kategoria = apps.get_model('lajmet', 'Kategoria')
    if not Kategoria.objects.filter(emri__iexact='Lifestyle').exists():
        Kategoria.objects.create(emri='Lifestyle')


class Migration(migrations.Migration):

    dependencies = [
        ('lajmet', '0021_artikull_autopilot'),
    ]

    operations = [
        migrations.RunPython(krijo_lifestyle, migrations.RunPython.noop),
    ]
