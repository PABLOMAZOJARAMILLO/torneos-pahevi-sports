import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("torneos", "0073_accionsinconexionpartido"),
    ]

    operations = [
        migrations.AddField(
            model_name="torneo",
            name="torneo_anterior_sanciones",
            field=models.ForeignKey(
                blank=True,
                help_text="Las fechas pendientes por tarjetas rojas se cumplirán en este torneo, identificando al jugador por cédula.",
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="torneos_que_heredan_sanciones",
                to="torneos.torneo",
                verbose_name="Torneo anterior para sanciones por expulsión",
            ),
        ),
    ]
