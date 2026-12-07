import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("torneos", "0072_tarjetacuerpotecnico"),
    ]

    operations = [
        migrations.CreateModel(
            name="AccionSinConexionPartido",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("clave", models.UUIDField(unique=True)),
                ("accion", models.CharField(max_length=80)),
                ("creada_en", models.DateTimeField(auto_now_add=True)),
                ("partido", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="acciones_sin_conexion", to="torneos.partido")),
                ("usuario", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="acciones_sin_conexion_partido", to=settings.AUTH_USER_MODEL)),
            ],
            options={"indexes": [models.Index(fields=["partido", "usuario"], name="accion_offline_part_usuario")]},
        ),
    ]
