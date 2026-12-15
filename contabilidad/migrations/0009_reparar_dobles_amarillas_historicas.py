from django.db import migrations
from django.db.models import Count, Max


def reparar_dobles_amarillas(apps, schema_editor):
    Tarjeta = apps.get_model("torneos", "Tarjeta")
    CobroTarjeta = apps.get_model("contabilidad", "CobroTarjeta")
    Configuracion = apps.get_model("contabilidad", "Configuracion")
    CuentaEquipo = apps.get_model("contabilidad", "CuentaEquipo")
    Partido = apps.get_model("torneos", "Partido")
    grupos = (Tarjeta.objects.filter(tipo="AMARILLA")
              .values("partido_id", "jugador_id", "equipo_id")
              .annotate(cantidad=Count("id"), ultimo_minuto=Max("minuto"))
              .filter(cantidad__gte=2))
    for grupo in grupos.iterator(chunk_size=500):
        filtro = {clave: grupo[clave] for clave in ("partido_id", "jugador_id", "equipo_id")}
        roja = Tarjeta.objects.filter(tipo="ROJA", **filtro).order_by("id").first()
        if roja is None:
            roja = Tarjeta.objects.create(
                tipo="ROJA", origen_roja="DOBLE_AMARILLA",
                minuto=grupo["ultimo_minuto"], **filtro,
            )
        elif roja.origen_roja != "DOBLE_AMARILLA":
            Tarjeta.objects.filter(pk=roja.pk).update(origen_roja="DOBLE_AMARILLA")
        partido = Partido.objects.select_related("categoria").get(pk=grupo["partido_id"])
        torneo_id = partido.categoria.torneo_id
        cuenta, _ = CuentaEquipo.objects.get_or_create(
            torneo_id=torneo_id, equipo_id=grupo["equipo_id"],
            defaults={"categoria_id": partido.categoria_id},
        )
        configuracion, _ = Configuracion.objects.get_or_create(torneo_id=torneo_id)
        CobroTarjeta.objects.update_or_create(
            tarjeta_id=roja.pk,
            defaults={"cuenta_id": cuenta.pk, "tipo": "ROJA", "valor": configuracion.valor_roja},
        )
        CobroTarjeta.objects.filter(
            tarjeta__tipo="AMARILLA", **{f"tarjeta__{clave}": valor for clave, valor in filtro.items()}
        ).update(anulado_por_doble_amarilla=True)


class Migration(migrations.Migration):
    dependencies = [
        ("contabilidad", "0008_cobrotarjeta_anulado_por_doble_amarilla"),
        ("torneos", "0074_torneo_anterior_sanciones"),
    ]

    operations = [migrations.RunPython(reparar_dobles_amarillas, migrations.RunPython.noop)]
