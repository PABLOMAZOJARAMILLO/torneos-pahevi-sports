from django.conf import settings
from django.db import migrations, models
from django.utils import timezone
import django.db.models.deletion


def cerrar_partidos_finalizados_existentes(apps, schema_editor):
    Partido = apps.get_model("torneos", "Partido")
    Partido.objects.filter(estado="FINALIZADO").update(informacion_enviada_en=timezone.now())


class Migration(migrations.Migration):
    dependencies = [
        ("torneos", "0074_torneo_anterior_sanciones"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="partido", name="informacion_enviada_en",
            field=models.DateTimeField(blank=True, null=True, verbose_name="Información enviada en"),
        ),
        migrations.AddField(
            model_name="partido", name="informacion_enviada_por",
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                related_name="partidos_informacion_enviada", to=settings.AUTH_USER_MODEL,
                verbose_name="Información enviada por",
            ),
        ),
        migrations.RunPython(cerrar_partidos_finalizados_existentes, migrations.RunPython.noop),
    ]
