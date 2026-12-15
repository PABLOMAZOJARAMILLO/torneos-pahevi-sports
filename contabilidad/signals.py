from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from torneos.models import Equipo, Tarjeta

from .models import CobroTarjeta, Configuracion, ConfiguracionInscripcionCategoria, CuentaEquipo


def sincronizar_tarjeta(tarjeta):
    if tarjeta.tipo == "AMARILLA":
        amarillas = Tarjeta.objects.filter(
            partido_id=tarjeta.partido_id, jugador_id=tarjeta.jugador_id,
            equipo_id=tarjeta.equipo_id, tipo="AMARILLA",
        )
        if amarillas.count() >= 2:
            roja = Tarjeta.objects.filter(
                partido_id=tarjeta.partido_id, jugador_id=tarjeta.jugador_id,
                equipo_id=tarjeta.equipo_id, tipo="ROJA",
            ).order_by("id").first()
            if roja is None:
                Tarjeta.objects.create(
                    partido_id=tarjeta.partido_id, jugador_id=tarjeta.jugador_id,
                    equipo_id=tarjeta.equipo_id, tipo="ROJA",
                    origen_roja="DOBLE_AMARILLA", minuto=tarjeta.minuto,
                )
            elif roja.origen_roja != "DOBLE_AMARILLA":
                roja.origen_roja = "DOBLE_AMARILLA"
                roja.save(update_fields=["origen_roja"])
    torneo = tarjeta.partido.categoria.torneo
    configuracion, _ = Configuracion.objects.get_or_create(torneo=torneo)
    categoria = tarjeta.partido.categoria
    cuenta, _ = CuentaEquipo.objects.update_or_create(
        torneo=torneo,
        equipo=tarjeta.equipo,
        defaults={"torneo": torneo, "categoria": categoria},
    )
    CobroTarjeta.objects.update_or_create(
        tarjeta=tarjeta,
        defaults={
            "cuenta": cuenta, "tipo": tarjeta.tipo,
            "valor": configuracion.valor_tarjeta(tarjeta.tipo),
            "anulado_por_doble_amarilla": tarjeta.tipo == "AMARILLA" and Tarjeta.objects.filter(
                partido_id=tarjeta.partido_id, jugador_id=tarjeta.jugador_id,
                equipo_id=tarjeta.equipo_id, tipo="ROJA", origen_roja="DOBLE_AMARILLA",
            ).exists(),
        },
    )
    if tarjeta.tipo == "ROJA":
        _actualizar_amarillas_doble_amarilla(tarjeta)


def _actualizar_amarillas_doble_amarilla(tarjeta):
    hay_expulsion = Tarjeta.objects.filter(
        partido_id=tarjeta.partido_id, jugador_id=tarjeta.jugador_id,
        equipo_id=tarjeta.equipo_id, tipo="ROJA", origen_roja="DOBLE_AMARILLA",
    ).exists()
    CobroTarjeta.objects.filter(
        tarjeta__partido_id=tarjeta.partido_id,
        tarjeta__jugador_id=tarjeta.jugador_id,
        tarjeta__equipo_id=tarjeta.equipo_id,
        tarjeta__tipo="AMARILLA",
    ).update(anulado_por_doble_amarilla=hay_expulsion)


@receiver(post_save, sender=Tarjeta)
def tarjeta_a_contabilidad(sender, instance, **kwargs):
    sincronizar_tarjeta(instance)


@receiver(post_delete, sender=Tarjeta)
def restaurar_cobros_amarillas(sender, instance, **kwargs):
    if instance.tipo == "ROJA":
        _actualizar_amarillas_doble_amarilla(instance)


@receiver(post_save, sender=Equipo)
def equipo_a_contabilidad(sender, instance, **kwargs):
    """Mantiene una única cuenta contable por cada equipo de la app deportiva."""
    if not instance.categoria_id:
        return
    valor_inscripcion = ConfiguracionInscripcionCategoria.objects.filter(
        torneo=instance.categoria.torneo, categoria=instance.categoria,
    ).values_list("valor", flat=True).first() or 0
    cuenta, creada = CuentaEquipo.objects.get_or_create(
        torneo=instance.categoria.torneo,
        equipo=instance,
        defaults={
            "torneo": instance.categoria.torneo,
            "categoria": instance.categoria,
            "valor_inscripcion": valor_inscripcion,
        },
    )
    if not creada and cuenta.categoria_id != instance.categoria_id:
        cuenta.categoria = instance.categoria
        cuenta.valor_inscripcion = valor_inscripcion
        cuenta.save(update_fields=["categoria", "valor_inscripcion", "actualizado_en"])
