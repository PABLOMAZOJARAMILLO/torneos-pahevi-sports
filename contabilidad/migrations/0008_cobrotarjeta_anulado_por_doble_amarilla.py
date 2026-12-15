from django.db import migrations, models


def marcar_amarillas_historicas(apps, schema_editor):
    Tarjeta = apps.get_model("torneos", "Tarjeta")
    CobroTarjeta = apps.get_model("contabilidad", "CobroTarjeta")
    for roja in Tarjeta.objects.filter(tipo="ROJA", origen_roja="DOBLE_AMARILLA").iterator(chunk_size=500):
        CobroTarjeta.objects.filter(
            tarjeta__partido_id=roja.partido_id,
            tarjeta__jugador_id=roja.jugador_id,
            tarjeta__equipo_id=roja.equipo_id,
            tarjeta__tipo="AMARILLA",
        ).update(anulado_por_doble_amarilla=True)


class Migration(migrations.Migration):
    dependencies = [
        ("contabilidad", "0007_configuracioninscripcioncategoria"),
        ("torneos", "0074_torneo_anterior_sanciones"),
    ]

    operations = [
        migrations.AddField(
            model_name="cobrotarjeta",
            name="anulado_por_doble_amarilla",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(marcar_amarillas_historicas, migrations.RunPython.noop),
    ]
