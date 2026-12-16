from collections import defaultdict
import base64
import csv
import hashlib
import json
import logging
from io import BytesIO
from types import SimpleNamespace
from datetime import date, datetime, time, timedelta
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import os
import random
import re
import uuid
import zipfile
from urllib.parse import quote, unquote, urlencode, urlparse

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login as auth_login, logout, update_session_auth_hash
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth.models import User
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.views import LoginView
from django.http import FileResponse, HttpResponse, HttpResponseForbidden, JsonResponse, QueryDict
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import IntegrityError, connection, transaction
from django.db.models import Case, Count, DateField, F, IntegerField, Prefetch, Q, Sum, TimeField, Value, When
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import resolve, reverse
from django.contrib.staticfiles import finders
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.utils.html import escape
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.dateparse import parse_date, parse_datetime
from django.utils.text import slugify
from html2image import Html2Image
from django.views.decorators.http import require_POST
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill

from .forms import TorneoForm, OrganizadorForm, CategoriaForm, ReglaEdadCategoriaFormSet, ReemplazoJugadorForm, DocumentoForm, PlanillaJuegoUploadForm, EquipoForm, EquipoDelegadoForm, EquipoFotosCuerpoTecnicoDelegadoForm, EquipoReinscripcionForm, JugadorForm, JugadorDelegadoForm, JugadorFotoDelegadoForm, PartidoForm, PartidoProgramacionForm, AdminTorneoForm, AdminOrganizadorForm, CrearAdminOrganizadorForm
from .models import Torneo, Organizador, Categoria, Documento, Equipo, Partido, Gol, CobroPenal, Tarjeta, TarjetaCuerpoTecnico, Jugador, ReemplazoJugador, AlineacionPartido, EntregaAlineacionPartido, SustitucionPartido, AccionSinConexionPartido, IncidenciaReglaEdad, ReglaEdadCategoria, AdminTorneo, AdminOrganizador, RegistroActividad, VisitaPublicaDiaria, SolicitudValidacion, limpiar_ruta_cloudinary, normalizar_nombre_persona
from .media_cleanup import nombres_imagenes_instancias, programar_limpieza_imagenes
from .planillas_pdf import generar_planilla_juego_pdf, nombre_archivo_planilla
from .templatetags.texto_limpio import etiqueta_fecha
from django.utils import timezone


logger = logging.getLogger(__name__)


class DocumentoStorageError(Exception):
    """Error seguro para mostrar cuando ningún almacenamiento acepta el archivo."""


def formatear_hora_12(valor):
    if not valor:
        return "Por definir"
    return valor.strftime("%I:%M %p").lstrip("0")


def ajustes_para_dejar_sin_puntos(goles_local, goles_visitante):
    """Neutraliza únicamente los puntos deportivos obtenidos en el partido."""
    if goles_local > goles_visitante:
        return -3, 0
    if goles_visitante > goles_local:
        return 0, -3
    return -1, -1


def partido_quedo_sin_puntos_ambos(partido):
    esperado_local, esperado_visitante = ajustes_para_dejar_sin_puntos(
        partido.goles_local or 0, partido.goles_visitante or 0,
    )
    return bool(
        partido.estado == "DECIDIDO_COMITE"
        and partido.ajuste_puntos_local == esperado_local
        and partido.ajuste_puntos_visitante == esperado_visitante
    )


def dia_semana_abreviado(valor):
    if not valor:
        return ""
    return ("LUN", "MAR", "MIÉ", "JUE", "VIE", "SÁB", "DOM")[valor.weekday()]

def puede_gestionar_organizadores(user):
    if not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    if not user.is_staff:
        return False
    if user.has_perm("torneos.add_organizador") or user.has_perm("torneos.change_organizador"):
        return True

    tiene_torneos = tabla_disponible("torneos_admintorneo") and AdminTorneo.objects.filter(usuario=user, activo=True).exists()
    tiene_organizadores = (
        tabla_disponible("torneos_adminorganizador")
        and AdminOrganizador.objects.filter(usuario=user, activo=True).exists()
    )
    return not tiene_torneos and not tiene_organizadores


def es_editor_torneo(user):
    if not user.is_authenticated:
        return False
    if user.is_superuser or puede_gestionar_organizadores(user):
        return True
    if not tabla_disponible("torneos_admintorneo"):
        return user.is_staff
    tiene_torneos = AdminTorneo.objects.filter(usuario=user, activo=True).exists()
    tiene_organizadores = (
        tabla_disponible("torneos_adminorganizador")
        and AdminOrganizador.objects.filter(usuario=user, activo=True).exists()
    )
    return tiene_torneos or tiene_organizadores


def es_superadmin(user):
    return user.is_authenticated and user.is_superuser


def puede_descargar_programacion(user):
    if not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    return (
        tabla_disponible("torneos_adminorganizador")
        and AdminOrganizador.objects.filter(usuario=user, activo=True).exists()
    )


def puede_diligenciar_partido(user, partido):
    if user.is_authenticated and user.is_superuser:
        return True
    if user.is_authenticated and user.is_staff and partido:
        if not tabla_disponible("torneos_admintorneo"):
            return True
        return usuario_puede_editar_torneo(user, partido.categoria.torneo if partido.categoria_id else None)
    if not user.is_authenticated or not partido:
        return False
    if partido.informacion_enviada_en:
        return False
    return partido.planilleros.filter(id=user.id).exists()


def puede_cargar_planillas_juego(user):
    if not user.is_authenticated:
        return False
    if es_editor_torneo(user):
        return True
    return user.partidos_planillero.exists()


def es_planillero_asignado(user):
    return bool(user.is_authenticated and not es_editor_torneo(user) and user.partidos_planillero.exists())


def torneos_asignados_planillero(user):
    if not user.is_authenticated:
        return Torneo.objects.none()
    torneo_ids = user.partidos_planillero.values_list("categoria__torneo_id", flat=True)
    return Torneo.objects.filter(
        id__in=torneo_ids,
    ).distinct().order_by("-fecha_inicio", "nombre")


def torneo_actual_planillero(request):
    torneos = torneos_asignados_planillero(request.user)
    torneo_id = request.GET.get("torneo") or request.session.get("torneo_planillero_id")
    torneo = torneos.filter(id=torneo_id).first() if torneo_id else None

    if not torneo:
        torneo = torneos.filter(estado="ACTIVO").first() or torneos.first()

    if torneo:
        request.session["torneo_planillero_id"] = torneo.id

    return torneo, torneos


def denegar_partido_no_autorizado():
    return HttpResponseForbidden("No tienes permiso para editar este partido.")


def equipos_delegado_vigentes(user):
    if not user.is_authenticated:
        return Equipo.objects.none()
    return Equipo.objects.select_related("categoria").filter(
        responsable=user,
        acceso_delegado_hasta__gte=timezone.now(),
    )


def equipos_delegado_asignados(user, torneo=None):
    if not user.is_authenticated:
        return Equipo.objects.none()
    equipos = Equipo.objects.select_related("categoria", "categoria__torneo").filter(responsable=user)
    if torneo:
        equipos = equipos.filter(categoria__torneo=torneo)
    return equipos


def torneos_delegado_asignados(user):
    if not user.is_authenticated:
        return Torneo.objects.none()
    return Torneo.objects.filter(categorias__equipos__responsable=user).distinct().order_by("-fecha_inicio", "nombre")


def torneo_actual_delegado(request):
    torneos = torneos_delegado_asignados(request.user)
    torneo_id = request.GET.get("torneo") or request.session.get("torneo_id")
    torneo = None

    if torneo_id:
        torneo = torneos.filter(id=torneo_id, estado="ACTIVO").first()

    if not torneo:
        torneo = torneos.filter(estado="ACTIVO").first()

    if torneo:
        request.session["torneo_id"] = torneo.id

    return torneo


def equipos_alineacion_delegado_actual(request):
    torneo = torneo_actual_delegado(request)
    if not torneo:
        return Equipo.objects.none()
    return equipos_alineacion_para_usuario(request.user).filter(categoria__torneo=torneo)


def equipos_editables_delegado_actual(request):
    torneo = torneo_actual_delegado(request)
    if not torneo:
        return Equipo.objects.none()
    return equipos_editables_para_usuario(request.user).filter(categoria__torneo=torneo)


def puede_editar_equipo_delegado(user, equipo):
    if user.is_authenticated and user.is_superuser:
        return True
    if user.is_authenticated and user.is_staff:
        if not tabla_disponible("torneos_admintorneo"):
            return True
        return usuario_puede_editar_torneo(user, equipo.categoria.torneo if equipo.categoria_id else None)
    return bool(
        user.is_authenticated
        and equipo.responsable_id == user.id
        and equipo.acceso_delegado_vigente()
        and equipo.delegado_puede_editar_equipo
    )


def puede_cargar_fotos_jugadores_delegado(user, equipo):
    if user.is_authenticated and user.is_superuser:
        return True
    if user.is_authenticated and user.is_staff:
        if not tabla_disponible("torneos_admintorneo"):
            return True
        return usuario_puede_editar_torneo(user, equipo.categoria.torneo if equipo.categoria_id else None)
    return bool(
        user.is_authenticated
        and equipo.responsable_id == user.id
        and equipo.acceso_delegado_vigente()
        and equipo.delegado_puede_cargar_fotos_jugadores
    )


def equipos_editables_para_usuario(user):
    equipos = Equipo.objects.select_related("categoria")
    if user.is_authenticated and user.is_superuser:
        return equipos
    if user.is_authenticated and user.is_staff:
        if not tabla_disponible("torneos_admintorneo"):
            return equipos
        filtro = Q(categoria__torneo__admins_asignados__usuario=user, categoria__torneo__admins_asignados__activo=True)
        if tabla_disponible("torneos_adminorganizador"):
            filtro |= Q(categoria__torneo__organizador__admins_asignados__usuario=user, categoria__torneo__organizador__admins_asignados__activo=True)
        return equipos.filter(filtro).distinct()
    return equipos_delegado_vigentes(user).filter(delegado_puede_editar_equipo=True)


def equipos_con_fotos_delegado_actual(request):
    torneo = torneo_actual_delegado(request)
    if not torneo:
        return Equipo.objects.none()
    return equipos_delegado_vigentes(request.user).filter(
        categoria__torneo=torneo,
        delegado_puede_cargar_fotos_jugadores=True,
    )


def equipos_alineacion_para_usuario(user):
    equipos = Equipo.objects.select_related("categoria")
    if user.is_authenticated and user.is_superuser:
        return equipos
    if user.is_authenticated and user.is_staff:
        if not tabla_disponible("torneos_admintorneo"):
            return equipos
        filtro = Q(categoria__torneo__admins_asignados__usuario=user, categoria__torneo__admins_asignados__activo=True)
        if tabla_disponible("torneos_adminorganizador"):
            filtro |= Q(categoria__torneo__organizador__admins_asignados__usuario=user, categoria__torneo__organizador__admins_asignados__activo=True)
        return equipos.filter(filtro).distinct()
    return equipos_delegado_asignados(user)


def inicio_programado_partido(partido):
    if not partido.fecha or not partido.hora:
        return None
    inicio = datetime.combine(partido.fecha, partido.hora)
    if timezone.is_naive(inicio):
        return timezone.make_aware(inicio, timezone.get_current_timezone())
    return inicio


def ventana_alineacion_delegado(partido, equipo=None, ahora=None):
    ahora = ahora or timezone.now()
    if equipo and EntregaAlineacionPartido.objects.filter(partido=partido, equipo=equipo).exists():
        return False, "La alineación definitiva ya fue enviada."

    if partido.estado_programacion not in {"MANUAL", "OFICIAL"}:
        return False, "El partido todavía no tiene programación oficial."

    inicio = inicio_programado_partido(partido)
    if not inicio:
        return False, "Sin fecha u hora programada."
    apertura = inicio - timedelta(hours=1)
    if ahora < apertura:
        return False, f"Disponible desde {apertura.strftime('%d/%m/%Y %I:%M %p')}."

    if partido.estado == "PROGRAMADO":
        cierre = inicio + timedelta(minutes=15)
        if ahora <= cierre:
            return True, "Disponible desde una hora antes y hasta 15 minutos después del inicio programado."
        return False, "La ventana de alineación de este partido ya finalizó."
    if partido.estado == "EN_JUEGO":
        inicio_real = partido.inicio_en_vivo or inicio
        cierre = inicio_real + timedelta(minutes=15)
        if ahora <= cierre:
            return True, f"Disponible hasta {cierre.strftime('%I:%M %p').lstrip('0')}."
        return False, "La ventana de 15 minutos después del inicio ya finalizó."
    return False, "Disponible solo antes del partido o durante sus primeros 15 minutos."


def partido_pertenece_equipo(partido, equipo):
    return equipo.id in [partido.equipo_local_id, partido.equipo_visitante_id]


def puede_editar_alineacion_delegado(user, partido, equipo):
    if user.is_authenticated and user.is_superuser:
        return partido_pertenece_equipo(partido, equipo)
    # Un usuario responsable del equipo conserva siempre las restricciones de
    # la ventana de alineacion, aunque tambien tenga la marca is_staff.
    if user.is_authenticated and equipo.responsable_id == user.id:
        if not partido_pertenece_equipo(partido, equipo):
            return False
        habilitado, _ = ventana_alineacion_delegado(partido, equipo)
        return habilitado
    if user.is_authenticated and user.is_staff:
        if not tabla_disponible("torneos_admintorneo"):
            return partido_pertenece_equipo(partido, equipo)
        return partido_pertenece_equipo(partido, equipo) and usuario_puede_editar_torneo(user, partido.categoria.torneo if partido.categoria_id else None)
    return False


def partidos_alineacion_para_equipo(equipo):
    partidos = Partido.objects.select_related(
        "categoria",
        "equipo_local",
        "equipo_visitante",
    ).filter(
        categoria=equipo.categoria,
    ).filter(
        Q(equipo_local=equipo) | Q(equipo_visitante=equipo)
    ).filter(
        estado__in=["PROGRAMADO", "EN_JUEGO"],
        estado_programacion__in=["MANUAL", "OFICIAL"],
    ).order_by("fecha", "hora", "id")

    entregados = set(
        EntregaAlineacionPartido.objects.filter(equipo=equipo).values_list("partido_id", flat=True)
    )
    items = []
    for partido in partidos:
        if partido.id in entregados:
            continue
        habilitado, motivo = ventana_alineacion_delegado(partido, equipo)
        # El portal del equipo es operativo: no anticipa alineaciones de
        # jornadas futuras. El partido aparece cuando abre su ventana.
        if not habilitado:
            continue
        items.append(SimpleNamespace(
            partido=partido,
            rival=partido.equipo_visitante if partido.equipo_local_id == equipo.id else partido.equipo_local,
            habilitado=habilitado,
            motivo=motivo,
        ))
    return items


def equipo_delegado_para_partido(user, partido):
    if not user.is_authenticated or not partido or es_editor_torneo(user):
        return None
    return equipos_delegado_asignados(user).filter(
        id__in=[partido.equipo_local_id, partido.equipo_visitante_id],
    ).first()


def url_alineacion_delegado_si_aplica(user, partido):
    equipo = equipo_delegado_para_partido(user, partido)
    if not equipo:
        return ""
    habilitado, _ = ventana_alineacion_delegado(partido, equipo)
    if not habilitado:
        return ""
    return reverse("delegado_alineacion_partido", args=[equipo.id, partido.id])


class IngresoTorneosView(LoginView):
    template_name = "registration/login.html"
    redirect_authenticated_user = True

    def get_success_url(self):
        if (
            self.request.user.is_authenticated
            and not es_editor_torneo(self.request.user)
            and equipos_delegado_asignados(self.request.user).exists()
        ):
            return reverse("delegado_mis_equipos")
        if (
            self.request.user.is_authenticated
            and not es_editor_torneo(self.request.user)
            and self.request.user.partidos_planillero.exists()
        ):
            return reverse("planillero_mis_partidos")
        return super().get_success_url()

    def form_valid(self, form):
        auth_login(self.request, form.get_user())
        user = self.request.user
        registrar_actividad(
            self.request,
            "INICIAR_SESION",
            descripcion=f"{user.username} inicio sesion.",
            datos={"ruta": self.request.path},
        )
        if es_editor_torneo(user):
            mensaje = "Acceso exitoso. Bienvenido al panel de gestion."
            acciones = [
                ("Gestion", reverse("gestion_panel")),
                ("Partidos", reverse("gestion_partidos")),
                ("Planillas de juego", reverse("gestion_planillas_juego")),
                ("Panel principal", reverse("panel")),
            ]
        elif equipos_delegado_asignados(user).exists():
            mensaje = "Acceso exitoso. Bienvenido al portal de delegados."
            acciones = [
                ("Mis equipos", reverse("delegado_mis_equipos")),
                ("Panel principal", reverse("panel")),
            ]
        elif user.partidos_planillero.exists():
            mensaje = "Acceso exitoso. Ya puedes diligenciar tus partidos asignados."
            acciones = [
                ("Mis partidos", reverse("planillero_mis_partidos")),
                ("Planillas de juego", reverse("gestion_planillas_juego")),
                ("Panel principal", reverse("panel")),
            ]
        else:
            mensaje = "Acceso exitoso."
            acciones = [("Panel principal", reverse("panel"))]

        acciones.append(("Cambiar mi contraseña", reverse("cambiar_contrasena")))

        botones = "".join(
            f'<a class="btn" href="{escape(url)}">{escape(texto)}</a>'
            for texto, url in acciones
        )
        return HttpResponse(f"""
<!DOCTYPE html>
<html lang="es">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Acceso exitoso</title>
    <style>
        * {{ box-sizing: border-box; }}
        body {{
            margin: 0;
            min-height: 100vh;
            display: grid;
            place-items: center;
            padding: 18px;
            background: radial-gradient(circle at top, #12345a, #07111f);
            color: #ffffff;
            font-family: Arial, sans-serif;
            font-weight: 800;
        }}
        .card {{
            width: min(100%, 460px);
            background: #101d30;
            border: 1px solid rgba(0, 255, 102, 0.35);
            border-radius: 18px;
            padding: 22px;
            box-shadow: 0 20px 44px rgba(0, 0, 0, 0.35);
        }}
        h1 {{
            margin: 0 0 10px;
            color: #00ff66;
            font-size: clamp(28px, 7vw, 40px);
            text-transform: uppercase;
            text-align: center;
        }}
        p {{
            margin: 0 0 18px;
            color: #dbeafe;
            text-align: center;
        }}
        .actions {{
            display: grid;
            gap: 10px;
        }}
        .btn {{
            display: flex;
            align-items: center;
            justify-content: center;
            min-height: 48px;
            border-radius: 999px;
            background: #00e565;
            color: #03110a;
            text-decoration: none;
            font-weight: 900;
        }}
    </style>
</head>
<body>
    <main class="card">
        <h1>Acceso exitoso</h1>
        <p>{escape(mensaje)}</p>
        <div class="actions">{botones}</div>
    </main>
</body>
</html>
""")

    def get_default_redirect_url(self):
        if self.request.user.is_authenticated and es_editor_torneo(self.request.user):
            return reverse("gestion_panel")
        if (
            self.request.user.is_authenticated
            and not es_editor_torneo(self.request.user)
            and equipos_delegado_asignados(self.request.user).exists()
        ):
            return reverse("delegado_mis_equipos")
        if (
            self.request.user.is_authenticated
            and not es_editor_torneo(self.request.user)
            and self.request.user.partidos_planillero.exists()
        ):
            return reverse("planillero_mis_partidos")
        return super().get_default_redirect_url()


ESTADOS_PLANILLERO_PARTIDO = {"PROGRAMADO", "EN_JUEGO", "FINALIZADO", "APLAZADO", "SUSPENDIDO", "WO"}


def entero_post(request, campo, predeterminado=0, minimo=None):
    try:
        valor = int(request.POST.get(campo, predeterminado) or predeterminado)
    except (TypeError, ValueError):
        valor = predeterminado
    if minimo is not None:
        valor = max(valor, minimo)
    return valor


def tabla_disponible(nombre_tabla):
    try:
        return nombre_tabla in connection.introspection.table_names()
    except Exception:
        return False


def torneos_para_usuario(request):
    # No usamos select_related ni filtros por Organizador aqui porque Render puede
    # servir el codigo nuevo unos segundos antes de aplicar la migracion.
    torneos = Torneo.objects.order_by("-fecha_inicio", "nombre")
    usuario = getattr(request, "user", None)

    if not usuario or not usuario.is_authenticated:
        return torneos.filter(visible_publico=True)

    if usuario.is_superuser:
        return torneos

    if tabla_disponible("torneos_admintorneo"):
        filtro = Q(admins_asignados__usuario=usuario, admins_asignados__activo=True)
        if tabla_disponible("torneos_adminorganizador"):
            filtro |= Q(organizador__admins_asignados__usuario=usuario, organizador__admins_asignados__activo=True)
        torneos_asignados = torneos.filter(filtro).distinct()
        if torneos_asignados.exists() or usuario.is_staff:
            return torneos_asignados

    return torneos


def permisos_torneo_usuario(user, torneo):
    if not user.is_authenticated:
        return None
    if user.is_superuser:
        return SimpleNamespace(
            puede_editar=True,
            puede_validar=True,
            puede_programar=True,
            puede_descargar_planillas=True,
            activo=True,
        )
    if not torneo or not tabla_disponible("torneos_admintorneo"):
        return None
    permiso_torneo = AdminTorneo.objects.filter(usuario=user, torneo=torneo, activo=True).first()
    permiso_organizador = None
    if (
        tabla_disponible("torneos_adminorganizador")
        and getattr(torneo, "organizador_id", None)
    ):
        permiso_organizador = AdminOrganizador.objects.filter(
            usuario=user,
            organizador_id=torneo.organizador_id,
            activo=True,
        ).first()

    if permiso_torneo and permiso_organizador:
        return SimpleNamespace(
            puede_editar=permiso_torneo.puede_editar or permiso_organizador.puede_editar,
            puede_validar=permiso_torneo.puede_validar or permiso_organizador.puede_validar,
            puede_programar=permiso_torneo.puede_programar or permiso_organizador.puede_programar,
            puede_descargar_planillas=(
                getattr(permiso_torneo, "puede_descargar_planillas", False)
                or getattr(permiso_organizador, "puede_descargar_planillas", False)
            ),
            activo=True,
        )

    return permiso_torneo or permiso_organizador


def usuario_puede_editar_torneo(user, torneo):
    permisos = permisos_torneo_usuario(user, torneo)
    return bool(permisos and permisos.puede_editar)


def usuario_puede_validar_torneo(user, torneo):
    permisos = permisos_torneo_usuario(user, torneo)
    return bool(permisos and permisos.puede_validar)


def usuario_puede_programar_torneo(user, torneo):
    permisos = permisos_torneo_usuario(user, torneo)
    return bool(permisos and permisos.puede_programar)


def usuario_puede_descargar_planillas_torneo(user, torneo):
    permisos = permisos_torneo_usuario(user, torneo)
    return bool(permisos and getattr(permisos, "puede_descargar_planillas", False))


def usuario_solo_descarga_planillas(user, torneo):
    permisos = permisos_torneo_usuario(user, torneo)
    return bool(
        permisos
        and getattr(permisos, "puede_descargar_planillas", False)
        and not permisos.puede_editar
        and not permisos.puede_validar
        and not permisos.puede_programar
    )


def denegar_permiso_torneo():
    return HttpResponseForbidden("No tienes permiso para manipular este torneo.")


def puede_gestionar_torneo(request, torneo, permiso="editar"):
    if request.user.is_superuser:
        return True
    if not tabla_disponible("torneos_admintorneo"):
        return True
    if permiso == "validar":
        return usuario_puede_validar_torneo(request.user, torneo)
    if permiso == "programar":
        return usuario_puede_programar_torneo(request.user, torneo)
    if permiso == "descargar_planillas":
        return usuario_puede_descargar_planillas_torneo(request.user, torneo)
    return usuario_puede_editar_torneo(request.user, torneo)


def solicitudes_validacion_para_usuario(user, estado="PENDIENTE"):
    if not tabla_disponible("torneos_solicitudvalidacion"):
        return SolicitudValidacion.objects.none()
    solicitudes = SolicitudValidacion.objects.select_related(
        "torneo",
        "partido",
        "partido__equipo_local",
        "partido__equipo_visitante",
        "equipo",
        "jugador",
        "creado_por",
    ).order_by("-creado_en")
    if estado:
        solicitudes = solicitudes.filter(estado=estado)
    if user.is_superuser:
        return solicitudes
    if not user.is_staff or not tabla_disponible("torneos_admintorneo"):
        return solicitudes.none()

    filtro = Q(torneo__admins_asignados__usuario=user, torneo__admins_asignados__activo=True, torneo__admins_asignados__puede_validar=True)
    if tabla_disponible("torneos_adminorganizador"):
        filtro |= Q(torneo__organizador__admins_asignados__usuario=user, torneo__organizador__admins_asignados__activo=True, torneo__organizador__admins_asignados__puede_validar=True)
    return solicitudes.filter(filtro).distinct()


def crear_solicitud_validacion(tipo, titulo, descripcion="", user=None, torneo=None, partido=None, equipo=None, jugador=None, datos=None):
    if not tabla_disponible("torneos_solicitudvalidacion"):
        return None
    if not torneo:
        if partido and partido.categoria_id:
            torneo = partido.categoria.torneo
        elif equipo and equipo.categoria_id:
            torneo = equipo.categoria.torneo

    filtros = {"tipo": tipo, "estado": "PENDIENTE"}
    if tipo == "ALINEACION" and partido and equipo:
        filtros["partido"] = partido
        filtros["equipo"] = equipo
    elif partido:
        filtros["partido"] = partido
    elif jugador:
        filtros["jugador"] = jugador
    elif equipo:
        filtros["equipo"] = equipo

    solicitud = SolicitudValidacion.objects.filter(**filtros).first()
    if solicitud:
        solicitud.titulo = titulo
        solicitud.descripcion = descripcion
        solicitud.creado_por = user if getattr(user, "is_authenticated", False) else solicitud.creado_por
        solicitud.torneo = torneo
        solicitud.partido = partido
        solicitud.equipo = equipo
        solicitud.jugador = jugador
        solicitud.datos = datos or solicitud.datos
        solicitud.creado_en = timezone.now()
        solicitud.save(update_fields=[
            "titulo",
            "descripcion",
            "creado_por",
            "torneo",
            "partido",
            "equipo",
            "jugador",
            "datos",
            "creado_en",
        ])
        return solicitud

    return SolicitudValidacion.objects.create(
        tipo=tipo,
        titulo=titulo,
        descripcion=descripcion,
        creado_por=user if getattr(user, "is_authenticated", False) else None,
        torneo=torneo,
        partido=partido,
        equipo=equipo,
        jugador=jugador,
        datos=datos or {},
    )


def ip_cliente(request):
    encabezado = request.META.get("HTTP_X_FORWARDED_FOR")
    if encabezado:
        return encabezado.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR")


def registrar_actividad(request, accion, objeto=None, torneo=None, descripcion="", datos=None):
    if not tabla_disponible("torneos_registroactividad"):
        return

    if not torneo and objeto is not None:
        torneo = torneo_de_objeto(objeto)
    if not torneo:
        torneo = torneo_de_actividad_request(request)

    datos_registro = dict(datos or {})
    datos_registro.setdefault("tipo_usuario", tipo_usuario_actividad(request))

    RegistroActividad.objects.create(
        usuario=request.user if request.user.is_authenticated else None,
        torneo=torneo,
        accion=accion,
        modelo=objeto.__class__.__name__ if objeto is not None else "",
        objeto_id=getattr(objeto, "id", None),
        objeto_repr=str(objeto)[:255] if objeto is not None else "",
        descripcion=descripcion,
        datos=datos_registro,
        ip=ip_cliente(request),
        user_agent=(request.META.get("HTTP_USER_AGENT") or "")[:300],
    )
    request._actividad_registrada = True


def torneo_de_actividad_request(request):
    torneo_id = request.session.get("torneo_id") if hasattr(request, "session") else None
    if torneo_id:
        torneo = Torneo.objects.filter(id=torneo_id).first()
        if torneo:
            return torneo

    coincidencia = getattr(request, "resolver_match", None)
    parametros = (getattr(coincidencia, "kwargs", {}) or {}) if coincidencia else {}
    partido_id = parametros.get("partido_id")
    if partido_id:
        torneo = Torneo.objects.filter(categorias__partido__id=partido_id).first()
        if torneo:
            return torneo

    equipo_id = parametros.get("equipo_id") or request.POST.get("equipo")
    if equipo_id:
        torneo = Torneo.objects.filter(categorias__equipos__id=equipo_id).first()
        if torneo:
            return torneo

    jugador_id = parametros.get("jugador_id")
    if jugador_id:
        torneo = Torneo.objects.filter(categorias__equipos__jugadores__id=jugador_id).first()
        if torneo:
            return torneo

    user = getattr(request, "user", None)
    if getattr(user, "is_authenticated", False):
        torneos_delegado = list(
            Torneo.objects.filter(categorias__equipos__responsable=user)
            .distinct()
            .order_by("id")[:2]
        )
        if len(torneos_delegado) == 1:
            return torneos_delegado[0]
    return None


def tipo_usuario_actividad(request):
    cache = getattr(request, "_tipo_usuario_actividad", None)
    if cache:
        return cache

    user = request.user
    if not getattr(user, "is_authenticated", False):
        tipo = "Público"
    elif user.is_superuser:
        tipo = "Superadministrador"
    elif equipos_delegado_asignados(user).exists():
        tipo = "Delegado"
    elif user.partidos_planillero.exists():
        tipo = "Planillero"
    elif es_editor_torneo(user):
        tipo = "Administrador"
    else:
        tipo = "Usuario"

    request._tipo_usuario_actividad = tipo
    return tipo


def torneo_de_objeto(objeto):
    if isinstance(objeto, Torneo):
        return objeto
    if isinstance(objeto, Categoria):
        return objeto.torneo
    if isinstance(objeto, Documento):
        return objeto.torneo
    if isinstance(objeto, Equipo):
        return objeto.categoria.torneo if objeto.categoria_id else None
    if isinstance(objeto, Jugador):
        return objeto.equipo.categoria.torneo if objeto.equipo_id and objeto.equipo.categoria_id else None
    if isinstance(objeto, Partido):
        return objeto.categoria.torneo if objeto.categoria_id else None
    return None


def organizador_seguro(torneo):
    if torneo.organizador_id:
        try:
            return torneo.organizador
        except Exception:
            return None
    return None


def nombre_organizador_torneo(torneo):
    organizador = organizador_seguro(torneo)
    if organizador:
        return organizador.nombre.strip() or torneo.nombre
    return torneo.nombre


def organizadores_para_portal(torneos):
    organizadores = {}
    independientes = []

    for torneo in torneos:
        organizador = organizador_seguro(torneo)
        if organizador:
            grupo = organizadores.get(torneo.organizador_id)
            if not grupo:
                grupo = SimpleNamespace(
                    id=torneo.organizador_id,
                    nombre=nombre_organizador_torneo(torneo),
                    logo=organizador.logo or torneo.logo_portada,
                    torneos=[],
                    es_organizador=True,
                )
                organizadores[torneo.organizador_id] = grupo
            if not grupo.logo and torneo.logo_portada:
                grupo.logo = torneo.logo_portada
            grupo.torneos.append(torneo)
        else:
            independientes.append(SimpleNamespace(
                id=None,
                nombre=torneo.nombre,
                logo=torneo.logo_portada,
                torneos=[torneo],
                es_organizador=False,
                torneo_id=torneo.id,
            ))

    return list(organizadores.values()) + independientes


def cerrar_sesion(request):
    if request.user.is_authenticated:
        registrar_actividad(
            request,
            "CERRAR_SESION",
            descripcion=f"{request.user.username} cerro sesion.",
            datos={"ruta": request.path},
        )
    logout(request)
    return redirect("panel")


@login_required
def cambiar_contrasena(request):
    form = PasswordChangeForm(request.user, request.POST or None)
    if request.method == "POST" and form.is_valid():
        usuario = form.save()
        update_session_auth_hash(request, usuario)
        registrar_actividad(
            request,
            "CAMBIAR_CONTRASENA",
            descripcion=f"{usuario.username} cambió su propia contraseña.",
            datos={"ruta": request.path},
        )
        messages.success(request, "Contraseña actualizada correctamente. Tu sesión continúa abierta.")
        return redirect("cambiar_contrasena")

    if es_editor_torneo(request.user):
        volver_url = reverse("gestion_panel")
    elif equipos_delegado_asignados(request.user).exists():
        volver_url = reverse("delegado_mis_equipos")
    elif request.user.partidos_planillero.exists():
        volver_url = reverse("planillero_mis_partidos")
    else:
        volver_url = reverse("panel")

    return render(request, "registration/cambiar_contrasena.html", {
        "form": form,
        "volver_url": volver_url,
        "volver_panel_url": volver_url,
        "volver_panel_text": "Volver",
    })


def service_worker(request):
    sw_path = finders.find("sw.js")
    if not sw_path:
        return HttpResponse("", content_type="application/javascript")

    with open(sw_path, "r", encoding="utf-8") as archivo:
        response = HttpResponse(archivo.read(), content_type="application/javascript")
    response["Service-Worker-Allowed"] = "/"
    return response


def manifest_webapp(request):
    """Entrega siempre la identidad vigente de la aplicación instalable."""
    response = JsonResponse({
        "name": "TORNEOS PAHEVI SPORTS",
        "short_name": "PAHEVI",
        "id": "/",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "display_override": ["standalone", "minimal-ui"],
        "background_color": "#07111f",
        "theme_color": "#07111f",
        "orientation": "portrait",
        "icons": [
            {"src": "/static/torneos/img/icono-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/static/torneos/img/icono-512.png", "sizes": "512x512", "type": "image/png"},
        ],
    })
    response["Content-Type"] = "application/manifest+json"
    response["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


def torneo_actual(request, auto_seleccionar=True):
    torneos = torneos_para_usuario(request)
    torneo_id = request.GET.get("torneo") or request.session.get("torneo_id")
    torneo = None

    if torneo_id:
        torneo = torneos.filter(id=torneo_id).first()

    if not torneo and auto_seleccionar:
        torneo = torneos.filter(estado="ACTIVO").first() or torneos.first()

    if torneo:
        request.session["torneo_id"] = torneo.id

    return torneo


def ids_imagenes_del_torneo(torneo):
    if not torneo:
        return set()

    ids = set()

    def agregar(valor):
        nombre = str(getattr(valor, "name", valor) or "").strip()
        if nombre:
            ids.add(nombre)

    for campo in ("logo_portada", "logo_izquierdo", "imagen_central", "logo_derecho"):
        agregar(getattr(torneo, campo, None))
    if torneo.organizador_id:
        agregar(torneo.organizador.logo)
        agregar(torneo.organizador.portada)

    equipos = Equipo.objects.filter(categoria__torneo=torneo)
    for equipo in equipos:
        for campo in ("escudo", "foto_delegado", "foto_administrador_app", "foto_director_tecnico", "foto_asistente_tecnico"):
            agregar(getattr(equipo, campo, None))
    for foto in Jugador.objects.filter(equipo__categoria__torneo=torneo).values_list("foto", flat=True):
        agregar(foto)

    return ids


def listar_imagenes_cloudinary(max_results=80, torneo=None, incluir_global=False):
    imagenes = []
    ids_permitidos = ids_imagenes_del_torneo(torneo) if torneo and not incluir_global else None
    prefijo_torneo = ""
    if torneo and not incluir_global:
        prefijo_torneo = f"torneos/{limpiar_ruta_cloudinary(torneo.nombre)}/"

    if getattr(settings, "USE_CLOUDINARY_STORAGE", False):
        try:
            import cloudinary.api

            configurar = getattr(default_storage, "_configure", None)
            if configurar:
                configurar()

            respuesta = cloudinary.api.resources(
                resource_type="image",
                type="upload",
                max_results=max_results,
            )
        except Exception as exc:
            print(f"No se pudieron listar imagenes de Cloudinary: {exc}")
        else:
            for recurso in respuesta.get("resources", []):
                public_id = recurso.get("public_id", "")
                if not public_id:
                    continue
                if public_id.startswith("documentos/"):
                    continue
                if ids_permitidos is not None and public_id not in ids_permitidos and not public_id.startswith(prefijo_torneo):
                    continue

                url = url_imagen_cloudinary(public_id, ancho=320)
                if not url:
                    url = recurso.get("secure_url") or recurso.get("url")
                if not url:
                    continue

                carpeta = public_id.split("/", 1)[0] if "/" in public_id else "General"
                imagenes.append({
                    "public_id": public_id,
                    "url": url,
                    "carpeta": carpeta,
                    "nombre": public_id.rsplit("/", 1)[-1],
                })

    if imagenes:
        return imagenes

    return listar_imagenes_usadas(torneo=None if incluir_global else torneo)


def listar_imagenes_usadas(torneo=None):
    imagenes = []
    vistos = set()

    def agregar(nombre, url):
        nombre = str(nombre or "").strip()
        url = str(url or "").strip()
        if not nombre or nombre in vistos:
            return
        vistos.add(nombre)
        imagenes.append({
            "public_id": nombre,
            "url": url,
            "carpeta": nombre.split("/", 1)[0] if "/" in nombre else "General",
            "nombre": nombre.rsplit("/", 1)[-1],
        })

    if torneo:
        for campo in ("logo_portada", "logo_izquierdo", "imagen_central", "logo_derecho"):
            archivo = getattr(torneo, campo, None)
            if archivo:
                try:
                    agregar(archivo.name, archivo.url)
                except Exception:
                    continue
        if torneo.organizador_id:
            for campo in ("logo", "portada"):
                archivo = getattr(torneo.organizador, campo, None)
                if archivo:
                    try:
                        agregar(archivo.name, archivo.url)
                    except Exception:
                        continue

    equipos = Equipo.objects.exclude(escudo="").exclude(escudo__isnull=True).order_by("nombre")
    jugadores = Jugador.objects.exclude(foto="").exclude(foto__isnull=True).order_by("nombres")
    if torneo:
        equipos = equipos.filter(categoria__torneo=torneo)
        jugadores = jugadores.filter(equipo__categoria__torneo=torneo)

    for equipo in equipos:
        try:
            agregar(equipo.escudo.name, equipo.escudo.url)
        except Exception:
            continue

    for jugador in jugadores:
        try:
            agregar(jugador.foto.name, jugador.foto.url)
        except Exception:
            continue

    return imagenes


def url_imagen_cloudinary(public_id, ancho=900):
    if not public_id:
        return ""

    try:
        configurar = getattr(default_storage, "_configure", None)
        if configurar:
            configurar()

        import cloudinary.utils

        return cloudinary.utils.cloudinary_url(
            str(public_id),
            resource_type="image",
            secure=True,
            transformation=[{
                "width": ancho,
                "crop": "limit",
                "quality": "auto",
                "fetch_format": "auto",
            }],
        )[0]
    except Exception:
        return ""


@login_required
@user_passes_test(es_editor_torneo)
def gestion_biblioteca_cloudinary(request):
    torneo = torneo_actual(request)
    if not puede_gestionar_torneo(request, torneo, "editar"):
        return denegar_permiso_torneo()
    imagenes = listar_imagenes_cloudinary(500, incluir_global=True)
    q = request.GET.get("q", "").strip()
    equipos = Equipo.objects.select_related("categoria").order_by("categoria__nombre", "nombre")
    jugadores = Jugador.objects.select_related("equipo", "equipo__categoria").order_by("equipo__nombre", "nombres")

    if torneo:
        equipos = equipos.filter(categoria__torneo=torneo)
        jugadores = jugadores.filter(equipo__categoria__torneo=torneo)

    if q:
        imagenes = [
            imagen for imagen in imagenes
            if q.lower() in imagen["public_id"].lower()
        ]

    return render(request, "gestion/biblioteca_cloudinary.html", {
        "imagenes": imagenes,
        "q": q,
        "equipos": equipos,
        "jugadores": jugadores,
    })


@login_required
@user_passes_test(es_editor_torneo)
def gestion_asignar_imagen_cloudinary(request):
    if request.method != "POST":
        return redirect("gestion_biblioteca_cloudinary")

    torneo = torneo_actual(request)
    if not puede_gestionar_torneo(request, torneo, "editar"):
        return denegar_permiso_torneo()
    public_id = (request.POST.get("public_id") or "").strip()
    tipo = request.POST.get("tipo")
    objeto_id = request.POST.get("objeto_id")

    if not public_id or not tipo or not objeto_id:
        messages.error(request, "Selecciona una imagen y un destino.")
        return redirect("gestion_biblioteca_cloudinary")

    if tipo == "equipo":
        equipos = Equipo.objects.select_related("categoria")
        if torneo:
            equipos = equipos.filter(categoria__torneo=torneo)
        equipo = get_object_or_404(equipos, id=objeto_id)
        equipo.escudo = public_id
        equipo.save(update_fields=["escudo"])
        registrar_actividad(request, "ASIGNAR_IMAGEN", equipo, descripcion=f"Asigno imagen al equipo {equipo.nombre}.")
        messages.success(request, f"Imagen asignada al equipo {equipo.nombre}.")
        return redirect("gestion_equipo_editar", equipo_id=equipo.id)

    if tipo == "jugador":
        jugadores = Jugador.objects.select_related("equipo", "equipo__categoria")
        if torneo:
            jugadores = jugadores.filter(equipo__categoria__torneo=torneo)
        jugador = get_object_or_404(jugadores, id=objeto_id)
        jugador.foto = public_id
        jugador.save(update_fields=["foto"])
        registrar_actividad(request, "ASIGNAR_IMAGEN", jugador, descripcion=f"Asigno imagen al jugador {jugador.nombres}.")
        messages.success(request, f"Imagen asignada al jugador {jugador.nombres}.")
        return redirect("gestion_jugador_editar", jugador_id=jugador.id)

    messages.error(request, "Destino no valido.")
    return redirect("gestion_biblioteca_cloudinary")


def aplicar_imagen_cloudinary(instancia, campo, public_id, archivo_subido):
    public_id = (public_id or "").strip()
    if public_id and not archivo_subido:
        setattr(instancia, campo, public_id)


def _public_id_versionado_imagen_torneo(archivo, campo):
    contenido = archivo.read()
    version_contenido = hashlib.sha256(contenido).hexdigest()[:12]
    archivo.seek(0)
    return f"{campo}_{version_contenido}"


def subir_imagen_torneo_cloudinary(archivo, torneo, campo):
    if not archivo:
        return ""
    if not getattr(settings, "USE_CLOUDINARY_STORAGE", False):
        return ""

    import cloudinary
    import cloudinary.uploader

    cloudinary_url = getattr(settings, "CLOUDINARY_URL", "").strip()
    if cloudinary_url:
        os.environ["CLOUDINARY_URL"] = cloudinary_url

    cloudinary.config(secure=True)

    torneo_nombre = limpiar_ruta_cloudinary(getattr(torneo, "nombre", "SIN_TORNEO"))
    public_id_versionado = _public_id_versionado_imagen_torneo(archivo, campo)
    resultado = cloudinary.uploader.upload(
        archivo,
        resource_type="image",
        folder=f"torneos/{torneo_nombre}",
        # Una URL distinta por contenido evita que el navegador o el CDN
        # conserven la imagen anterior al reemplazar logos del torneo.
        public_id=public_id_versionado,
        overwrite=True,
        invalidate=True,
    )
    return resultado.get("public_id") or ""


def aplicar_imagenes_torneo_cloudinary(torneo, archivos):
    for campo in ("logo_portada", "logo_izquierdo", "imagen_central", "logo_derecho"):
        public_id = subir_imagen_torneo_cloudinary(archivos.get(campo), torneo, campo)
        if public_id:
            setattr(torneo, campo, public_id)


def documentos_publicos_por_tipo(torneo=None):
    documentos = Documento.objects.select_related(
        "categoria", "equipo_local", "equipo_visitante",
    ).filter(activo=True).order_by("tipo", "-creado_en", "titulo")
    if torneo:
        documentos = documentos.filter(torneo=torneo)
    else:
        documentos = documentos.none()

    return {
        "reglamentos": documentos.filter(tipo="REGLAMENTO"),
        "resoluciones": documentos.filter(tipo="RESOLUCION"),
        "demandas": documentos.filter(tipo="DEMANDA"),
        "comunicados": documentos.filter(tipo="COMUNICADO"),
        "planillas": documentos.filter(tipo="PLANILLA_JUEGO"),
        "otros": documentos.filter(tipo="OTRO"),
    }


def listar_documentos_cloudinary_por_tipo(max_results=500):
    documentos = {
        "reglamentos": [],
        "resoluciones": [],
        "demandas": [],
        "comunicados": [],
        "otros": [],
    }

    if not getattr(settings, "USE_CLOUDINARY_STORAGE", False):
        return documentos

    try:
        configurar = getattr(default_storage, "_configure", None)
        if configurar:
            configurar()

        import cloudinary.api

        recursos = []
        for resource_type in ("raw", "image"):
            respuesta = cloudinary.api.resources(
                resource_type=resource_type,
                type="upload",
                prefix="documentos/",
                max_results=max_results,
            )
            recursos.extend(respuesta.get("resources", []))
    except Exception as exc:
        print(f"No se pudieron recuperar documentos de Cloudinary: {exc}")
        return documentos

    tipos = {
        "REGLAMENTO": "reglamentos",
        "RESOLUCION": "resoluciones",
        "DEMANDA": "demandas",
        "COMUNICADO": "comunicados",
        "OTRO": "otros",
    }

    vistos = set()
    for recurso in recursos:
        public_id = recurso.get("public_id", "")
        url = recurso.get("secure_url") or recurso.get("url")
        if not public_id or not url or public_id in vistos:
            continue

        partes = public_id.split("/")
        if len(partes) < 3:
            continue

        tipo = partes[1].upper()
        llave = tipos.get(tipo)
        if not llave:
            continue

        vistos.add(public_id)
        titulo = partes[-1].rsplit(".", 1)[0].replace("_", " ").replace("-", " ").strip().upper()
        documentos[llave].append(SimpleNamespace(
            id=None,
            titulo=titulo or tipo,
            descripcion="",
            archivo=url,
            tipo=tipo,
        ))

    for llave in documentos:
        documentos[llave].sort(key=lambda item: item.titulo)

    return documentos


def documento_visible_en_torneo_actual(request, documento_id):
    torneo = torneo_actual(request, auto_seleccionar=False)
    documentos = Documento.objects.filter(id=documento_id, activo=True)
    if torneo:
        documentos = documentos.filter(torneo=torneo)
    else:
        documentos = documentos.none()
    return get_object_or_404(documentos)


def documento_publico(request, documento_id):
    documento = documento_visible_en_torneo_actual(request, documento_id)
    if documento.tipo == "PLANILLA_JUEGO":
        return redirect(documento.archivo)
    # El visor obtiene el documento directamente desde Cloudinary o Supabase.
    # Render únicamente valida que sea visible para el torneo seleccionado.
    archivo_url = documento.archivo
    visor_url = f"https://docs.google.com/gview?embedded=1&url={quote(archivo_url, safe='')}"
    return redirect(visor_url)


def documento_archivo_publico(request, documento_id):
    documento = documento_visible_en_torneo_actual(request, documento_id)
    # Conservamos esta ruta por compatibilidad con enlaces antiguos, pero ya no
    # retransmitimos el archivo a través de Render.
    return redirect(documento.archivo)


def subir_documento_supabase(archivo, tipo):
    import boto3
    from urllib.parse import quote

    bucket = os.getenv("SUPABASE_STORAGE_BUCKET", "torneos-media").strip()
    endpoint_url = os.getenv("SUPABASE_S3_ENDPOINT_URL", "").strip()
    access_key = os.getenv("SUPABASE_S3_ACCESS_KEY_ID", "").strip()
    secret_key = os.getenv("SUPABASE_S3_SECRET_ACCESS_KEY", "").strip()
    region_name = os.getenv("SUPABASE_S3_REGION_NAME", "us-east-1").strip()
    public_base = os.getenv("SUPABASE_PUBLIC_MEDIA_URL", "").strip().rstrip("/")

    if not all([bucket, endpoint_url, access_key, secret_key, public_base]):
        return ""

    # Supabase S3 puede rechazar claves con caracteres no ASCII (por ejemplo Ñ).
    # El título y el archivo original no cambian; solo normalizamos la ruta interna.
    nombre_archivo = slugify(os.path.splitext(archivo.name)[0], allow_unicode=False).replace("-", "_").upper()
    nombre_archivo = nombre_archivo or "DOCUMENTO"
    carpeta_tipo = slugify(tipo, allow_unicode=False).replace("-", "_").upper() or "OTRO"
    extension = os.path.splitext(archivo.name)[1].lower() or ".pdf"
    llave = f"documentos/{carpeta_tipo}/{uuid.uuid4().hex}_{nombre_archivo}{extension}"

    cliente = boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name=region_name,
    )

    archivo.seek(0)
    cliente.upload_fileobj(
        archivo,
        bucket,
        llave,
        ExtraArgs={
            "ContentType": getattr(archivo, "content_type", "application/octet-stream"),
        },
    )
    return f"{public_base}/{quote(llave, safe='/')}"


def subir_documento_cloudinary(archivo, tipo):
    import cloudinary
    import cloudinary.uploader

    cloudinary_url = (
        os.getenv("CLOUDINARY_URL", "").strip()
        or getattr(settings, "CLOUDINARY_URL", "").strip()
    )
    if cloudinary_url:
        os.environ["CLOUDINARY_URL"] = cloudinary_url
        cloudinary.config(secure=True)
    else:
        cloud_name = os.getenv("CLOUDINARY_CLOUD_NAME", "").strip() or getattr(settings, "CLOUDINARY_CLOUD_NAME", "")
        api_key = os.getenv("CLOUDINARY_API_KEY", "").strip() or getattr(settings, "CLOUDINARY_API_KEY", "")
        api_secret = os.getenv("CLOUDINARY_API_SECRET", "").strip() or getattr(settings, "CLOUDINARY_API_SECRET", "")
        if not all([cloud_name, api_key, api_secret]):
            raise DocumentoStorageError("Cloudinary no está configurado.")
        cloudinary.config(
            cloud_name=cloud_name,
            api_key=api_key,
            api_secret=api_secret,
            secure=True,
        )

    archivo.seek(0)
    resultado = cloudinary.uploader.upload(
        archivo,
        resource_type="raw",
        folder=f"documentos/{limpiar_ruta_cloudinary(tipo)}",
    )
    return resultado.get("secure_url") or resultado["url"]


def subir_documento_torneo(archivo, tipo):
    errores = []
    try:
        url_supabase = subir_documento_supabase(archivo, tipo)
        if url_supabase:
            return url_supabase
    except Exception as exc:
        errores.append(exc)
        logger.warning("Supabase rechazó la carga del documento; se intentará Cloudinary.", exc_info=True)

    try:
        archivo.seek(0)
        return subir_documento_cloudinary(archivo, tipo)
    except Exception as exc:
        errores.append(exc)
        logger.error("No fue posible cargar el documento en Supabase ni Cloudinary.", exc_info=True)
        raise DocumentoStorageError(
            "No fue posible guardar el archivo en el almacenamiento. Intenta nuevamente o revisa las credenciales de Supabase/Cloudinary."
        ) from errores[-1]


def eliminar_documento_almacenamiento(archivo_url):
    """Retira un documento de Supabase o Cloudinary sin bloquear su baja en la app."""
    if not archivo_url:
        return
    try:
        public_base = os.getenv("SUPABASE_PUBLIC_MEDIA_URL", "").strip().rstrip("/")
        if public_base and archivo_url.startswith(f"{public_base}/"):
            import boto3

            cliente = boto3.client(
                "s3",
                endpoint_url=os.getenv("SUPABASE_S3_ENDPOINT_URL", "").strip(),
                aws_access_key_id=os.getenv("SUPABASE_S3_ACCESS_KEY_ID", "").strip(),
                aws_secret_access_key=os.getenv("SUPABASE_S3_SECRET_ACCESS_KEY", "").strip(),
                region_name=os.getenv("SUPABASE_S3_REGION_NAME", "us-east-1").strip(),
            )
            cliente.delete_object(
                Bucket=os.getenv("SUPABASE_STORAGE_BUCKET", "torneos-media").strip(),
                Key=unquote(archivo_url[len(public_base) + 1:]),
            )
            return

        if "res.cloudinary.com" in archivo_url:
            import cloudinary
            import cloudinary.uploader

            cloudinary_url = getattr(settings, "CLOUDINARY_URL", "").strip()
            if cloudinary_url:
                os.environ["CLOUDINARY_URL"] = cloudinary_url
            cloudinary.config(secure=True)
            ruta = unquote(urlparse(archivo_url).path)
            marcador = "/raw/upload/"
            if marcador in ruta:
                public_id = re.sub(r"^v\d+/", "", ruta.split(marcador, 1)[1])
                cloudinary.uploader.destroy(public_id, resource_type="raw", invalidate=True)
    except Exception:
        return


def limpiar_nombre(nombre):
    nombre = str(nombre).strip()
    nombre = re.sub(r'[\\/*?:"<>|]', '', nombre)
    return nombre.replace(' ', '_').upper()


def limpiar_texto_excel(valor):
    return "" if valor is None else str(valor).strip()


def limpiar_cedula_excel(valor):
    if valor is None:
        return ""

    valor = str(valor).strip()

    if valor.endswith(".0"):
        valor = valor[:-2]

    return valor.replace(".", "").replace(",", "").replace(" ", "")


def clave_documento_jugador(valor):
    """Compara cédulas sin los separadores usados por distintas planillas."""
    return re.sub(r"[^0-9A-Za-z]", "", limpiar_cedula_excel(valor)).upper()


def limpiar_entero_excel(valor):
    if valor in [None, ""]:
        return None

    try:
        return int(float(valor))
    except Exception:
        return None


def normalizar_anio_excel(anio):
    anio = limpiar_entero_excel(anio)

    if anio is None:
        return None

    if anio < 100:
        return 2000 + anio if anio <= 30 else 1900 + anio

    return anio


def construir_fecha_excel(dia, mes, anio):
    dia = limpiar_entero_excel(dia)
    mes = limpiar_entero_excel(mes)
    anio = normalizar_anio_excel(anio)

    if not dia or not mes or not anio:
        return None

    try:
        return date(anio, mes, dia)
    except Exception:
        return None


def obtener_hoja_planilla_excel(workbook):
    nombres = [
        "Planilla inscripcion",
        "Planilla inscripción",
        "PLANILLA INSCRIPCION",
        "PLANILLA INSCRIPCIÓN",
        "Inscripcion",
        "Inscripción",
    ]

    for nombre in nombres:
        if nombre in workbook.sheetnames:
            return workbook[nombre]

    return workbook.active


def estructura_planilla_inscripcion(hoja):
    """Detecta el final de jugadores y lee DT/AT/AC en formatos nuevos o antiguos."""
    fila_cuerpo_tecnico = None
    for fila in range(8, hoja.max_row + 1):
        valores = [limpiar_texto_excel(hoja.cell(fila, columna).value).upper() for columna in range(1, 10)]
        if any("CUERPO TECNICO" in valor or "CUERPO TÉCNICO" in valor for valor in valores):
            fila_cuerpo_tecnico = fila
            break

    integrantes = {}
    if fila_cuerpo_tecnico:
        for fila in range(fila_cuerpo_tecnico + 1, min(hoja.max_row, fila_cuerpo_tecnico + 8) + 1):
            cargo = limpiar_texto_excel(hoja.cell(fila, 2).value).upper().replace(".", "")
            if cargo not in {"DT", "AT", "AC"}:
                continue
            integrantes[cargo] = {
                "nombre": limpiar_texto_excel(hoja.cell(fila, 3).value),
                "cedula": limpiar_cedula_excel(hoja.cell(fila, 6).value),
                "telefono": limpiar_cedula_excel(hoja.cell(fila, 9).value),
            }
        ultima_fila_jugadores = fila_cuerpo_tecnico - 1
    else:
        # Compatibilidad con la planilla anterior de 30 jugadores.
        ultima_fila_jugadores = 37
        integrantes = {
            "DT": {"nombre": limpiar_texto_excel(hoja["C39"].value), "cedula": "", "telefono": limpiar_cedula_excel(hoja["H39"].value)},
            "AT": {"nombre": limpiar_texto_excel(hoja["C40"].value), "cedula": "", "telefono": limpiar_cedula_excel(hoja["H40"].value)},
        }

    return ultima_fila_jugadores, integrantes, bool(fila_cuerpo_tecnico)


def normalizar_encabezado_excel(valor):
    valor = limpiar_nombre(limpiar_texto_excel(valor)).lower()
    return valor.replace("_", "")


def valor_por_encabezado(row, indices, *nombres):
    for nombre in nombres:
        indice = indices.get(normalizar_encabezado_excel(nombre))

        if indice is not None:
            return row[indice].value

    return None


def encabezado_existe(indices, *nombres):
    return any(normalizar_encabezado_excel(nombre) in indices for nombre in nombres)


def separar_planilleros_excel(valor):
    texto = limpiar_texto_excel(valor)
    if not texto:
        return []

    return [
        item.strip()
        for item in re.split(r"[;,\n\r]+", texto)
        if item.strip()
    ]


def normalizar_usuario_excel(valor):
    return re.sub(r"[^a-z0-9]+", "", limpiar_texto_excel(valor).lower())


def buscar_planilleros_excel(valor):
    usuarios = []
    no_encontrados = []

    for identificador in separar_planilleros_excel(valor):
        usuario = User.objects.filter(
            Q(username__iexact=identificador) | Q(email__iexact=identificador),
            is_active=True,
        ).first()

        if not usuario:
            identificador_normalizado = normalizar_usuario_excel(identificador)
            for candidato in User.objects.filter(is_active=True):
                valores_candidato = [
                    candidato.username,
                    candidato.email,
                    candidato.get_full_name(),
                    f"{candidato.first_name}{candidato.last_name}",
                ]
                if any(normalizar_usuario_excel(valor) == identificador_normalizado for valor in valores_candidato):
                    usuario = candidato
                    break

        if usuario:
            if usuario not in usuarios:
                usuarios.append(usuario)
        else:
            no_encontrados.append(identificador)

    return usuarios, no_encontrados


def construir_fecha_partido_excel(valor):
    if not valor:
        return None

    if isinstance(valor, datetime):
        return valor.date()

    if isinstance(valor, date):
        return valor

    texto = limpiar_texto_excel(valor)

    for formato in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y", "%d-%m-%y"):
        try:
            return datetime.strptime(texto, formato).date()
        except ValueError:
            pass

    return None


def construir_hora_partido_excel(valor):
    if not valor:
        return None

    if isinstance(valor, datetime):
        return valor.time().replace(second=0, microsecond=0)

    if isinstance(valor, time):
        return valor.replace(second=0, microsecond=0)

    texto = limpiar_texto_excel(valor).upper().replace(".", "")

    for formato in ("%H:%M", "%I:%M %p", "%I %p"):
        try:
            return datetime.strptime(texto, formato).time().replace(second=0, microsecond=0)
        except ValueError:
            pass

    return None


def escudo_estatico_url(nombre_archivo):
    if not nombre_archivo:
        return ""

    ruta = f"torneos/escudos/{nombre_archivo}"

    if finders.find(ruta):
        return static(ruta)

    return ""


def escudo_default_url():
    ruta = "torneos/img/escudo_default.svg"
    try:
        return static(ruta)
    except ValueError:
        # Permite usar el recurso antes de regenerar el manifiesto de
        # archivos estáticos; collectstatic lo versionará en el despliegue.
        return f"{settings.STATIC_URL.rstrip('/')}/{ruta}"


def escudo_url(equipo):
    if not equipo:
        return escudo_default_url()

    if equipo.escudo:
        if getattr(settings, "USE_CLOUDINARY_STORAGE", False):
            miniatura = url_imagen_cloudinary(equipo.escudo.name, ancho=320)
            if miniatura:
                return miniatura
        try:
            if equipo.escudo.url:
                return equipo.escudo.url
        except Exception:
            pass

        try:
            if equipo.escudo.storage.exists(equipo.escudo.name):
                return equipo.escudo.url
        except Exception:
            pass

        nombre_archivo = os.path.basename(equipo.escudo.name).replace(" ", "_")
        escudo = escudo_estatico_url(nombre_archivo)

        if escudo:
            return escudo

    nombre_equipo = limpiar_nombre(equipo.nombre)

    for extension in ("png", "jpg", "jpeg", "webp"):
        escudo = escudo_estatico_url(f"{nombre_equipo}.{extension}")

        if escudo:
            return escudo

    return escudo_default_url()


def escudo_descarga(request, equipo):
    url = escudo_url(equipo)
    if not equipo or url == escudo_default_url():
        return "", True
    return url_absoluta(request, url), False

def url_absoluta(request, url):
    if not url:
        return ""

    url = str(url)

    if url.startswith("http://") or url.startswith("https://"):
        return url

    return request.build_absolute_uri(url)


def rutas_logos(request):
    return {
        "logo_alcaldia": request.build_absolute_uri(static("torneos/img/logo_alcaldia.png")),
        "logo_app": request.build_absolute_uri(static("torneos/img/logo_app.png")),
        "logo_torneo": request.build_absolute_uri(static("torneos/img/logo_torneo.png")),
        "logo_imcred": request.build_absolute_uri(static("torneos/img/logo_imcred.png")),
    }


def url_campo_imagen(campo):
    if not campo:
        return ""
    try:
        url = campo.url
        nombre = str(getattr(campo, "name", "") or "")
        # Las imágenes antiguas del torneo se guardaban con un public_id fijo.
        # Este parámetro rompe una vez el caché persistente del navegador/CDN;
        # las cargas nuevas ya incluyen la huella del contenido en el nombre.
        if nombre and not re.search(r"_[0-9a-f]{12}$", nombre, flags=re.IGNORECASE):
            separador = "&" if "?" in url else "?"
            return f"{url}{separador}v=20260916"
        return url
    except Exception:
        return ""


def logos_torneo(request, torneo=None):
    logos = rutas_logos(request)
    if not torneo:
        return logos
    return {
        "logo_alcaldia": url_campo_imagen(torneo.logo_izquierdo),
        "logo_torneo": url_campo_imagen(torneo.imagen_central),
        "logo_imcred": url_campo_imagen(torneo.logo_derecho),
    }


def estructura_base_categoria():
    return {
        "grupos": {},
        "mostrar_grupos": False,
        "hay_partidos_en_vivo": False,
        "disciplina_equipos": [],
        "tabla_general_mata_mata": [],
        "partidos_por_fecha": {},
        "columnas_planilla": [],
        "goleadores_planilla": [],
        "tarjetas_planilla": [],
        "valla_planilla": [],
        "alertas_tarjetas": [],
        "foraneos": [],
        "controlar_foraneos": False,
        "porcentaje_foraneos": 50,
        "equipos": [],
        "llaves": {
            "cuartos": [],
            "semifinal": [],
            "final": [],
            "tercer_puesto": [],
        },
    }


def nombre_columna_partido(partido):
    fase = partido.fase or "GRUPOS"

    if fase == "GRUPOS":
        return partido.numero_fecha or "SIN FECHA"

    return fase


def etiqueta_columna_planilla(columna):
    etiquetas = {
        "CUARTOS": "CT",
        "SEMIFINAL": "SM",
        "TERCER_PUESTO": "TP",
        "FINAL": "F",
    }
    if columna in etiquetas:
        return etiquetas[columna]
    texto = str(columna or "").strip()
    if not texto or texto.upper() == "SIN FECHA":
        return "S/F"
    if texto.lower().startswith("fecha"):
        return f"F{texto[5:].strip()}" if texto[5:].strip() else "F"
    return f"F{texto}"


def clave_orden_fecha_fixture(valor):
    """Orden natural para jornadas: Fecha 2 debe ir antes de Fecha 10."""
    texto = str(valor or "").strip()
    numeros = re.findall(r"\d+", texto)
    if numeros:
        return (0, tuple(int(numero) for numero in numeros), texto.casefold())
    return (1, (), texto.casefold())


ESTADOS_PARTIDO_CERRADO = ["FINALIZADO", "DECIDIDO_COMITE", "WO"]


def podios_torneo(torneo):
    podios = {}
    finales = Partido.objects.filter(
        categoria__torneo=torneo,
        fase="FINAL",
        estado__in=ESTADOS_PARTIDO_CERRADO,
    ).select_related(
        "categoria",
        "equipo_local",
        "equipo_visitante",
    ).order_by("categoria__nombre", "fecha", "hora", "id")

    for partido in finales:
        campeon = ganador_partido(partido)
        if not campeon:
            continue
        subcampeon = (
            partido.equipo_visitante
            if campeon.id == partido.equipo_local_id
            else partido.equipo_local
        )
        podios[partido.categoria_id] = SimpleNamespace(
            categoria=partido.categoria,
            campeon=campeon,
            subcampeon=subcampeon,
            partido=partido,
        )

    return sorted(podios.values(), key=lambda podio: podio.categoria.nombre)


def _marcar_estadisticas_pendientes(partido, user=None):
    if user is not None and es_editor_torneo(user):
        return
    partido.estadisticas_validadas = False
    partido.estadisticas_validadas_en = None
    partido.estadisticas_validadas_por = None
    partido.save(update_fields=[
        "estadisticas_validadas",
        "estadisticas_validadas_en",
        "estadisticas_validadas_por",
    ])
    crear_solicitud_validacion(
        "ESTADISTICAS",
        f"Validar estadisticas: {partido.equipo_local} vs {partido.equipo_visitante}",
        descripcion="Las acciones del partido fueron modificadas y deben validarse antes de quedar oficiales en estadisticas.",
        user=user,
        partido=partido,
        equipo=partido.equipo_local,
        datos={"partido_id": partido.id},
    )


def _validar_estadisticas_partido(partido, user):
    partido.estadisticas_validadas = True
    partido.estadisticas_validadas_en = timezone.now()
    partido.estadisticas_validadas_por = user
    partido.save(update_fields=[
        "estadisticas_validadas",
        "estadisticas_validadas_en",
        "estadisticas_validadas_por",
    ])
    if tabla_disponible("torneos_solicitudvalidacion"):
        SolicitudValidacion.objects.filter(
            tipo="ESTADISTICAS",
            partido=partido,
            estado="PENDIENTE",
        ).update(
            estado="VALIDADO",
            resuelto_por=user,
            resuelto_en=timezone.now(),
        )


def construir_estadisticas_foraneos(categoria):
    if not categoria or not categoria.controlar_foraneos:
        return []

    partidos_fase1 = Partido.objects.filter(
        categoria=categoria,
        fase="GRUPOS",
    )
    total_partidos_por_equipo = defaultdict(int)
    partidos_por_equipo = defaultdict(set)
    for partido in partidos_fase1.only("id", "equipo_local_id", "equipo_visitante_id"):
        partidos_por_equipo[partido.equipo_local_id].add(partido.id)
        partidos_por_equipo[partido.equipo_visitante_id].add(partido.id)
    for equipo_id, partidos_ids in partidos_por_equipo.items():
        total_partidos_por_equipo[equipo_id] = len(partidos_ids)

    partidos_jugados_por_jugador = defaultdict(set)
    alineaciones = AlineacionPartido.objects.filter(
        partido__categoria=categoria,
        partido__fase="GRUPOS",
        partido__estado__in=ESTADOS_PARTIDO_CERRADO,
        rol="TITULAR",
        jugador__es_foraneo=True,
    ).values_list("jugador_id", "partido_id")
    for jugador_id, partido_id in alineaciones:
        partidos_jugados_por_jugador[jugador_id].add(partido_id)

    sustituciones = SustitucionPartido.objects.filter(
        partido__categoria=categoria,
        partido__fase="GRUPOS",
        partido__estado__in=ESTADOS_PARTIDO_CERRADO,
        jugador_entra__es_foraneo=True,
    ).values_list("jugador_entra_id", "partido_id")
    for jugador_id, partido_id in sustituciones:
        partidos_jugados_por_jugador[jugador_id].add(partido_id)

    porcentaje = categoria.porcentaje_minimo_foraneos or 0
    filas = []
    jugadores = Jugador.objects.filter(
        equipo__categoria=categoria,
        es_foraneo=True,
    ).select_related("equipo").only(
        "id",
        "nombres",
        "equipo_id",
        "equipo__id",
        "equipo__nombre",
        "equipo__escudo",
    ).order_by("equipo__nombre", "nombres")
    for jugador in jugadores:
        total_fase1 = total_partidos_por_equipo.get(jugador.equipo_id, 0)
        minimo = int((total_fase1 * porcentaje) / 100)
        jugados = len(partidos_jugados_por_jugador.get(jugador.id, set()))
        filas.append({
            "jugador": jugador.nombres,
            "equipo": jugador.equipo.nombre,
            "escudo": escudo_url(jugador.equipo),
            "partidos_fase1": total_fase1,
            "jugados": jugados,
            "minimo": minimo,
            "porcentaje": porcentaje,
            "cumple": jugados >= minimo,
            "estado": "Habilitado" if jugados >= minimo else "Pendiente",
        })

    return sorted(filas, key=lambda fila: (fila["cumple"], fila["equipo"], fila["jugador"]))


FASES_ELIMINATORIAS = {"CUARTOS", "SEMIFINAL", "FINAL", "TERCER_PUESTO"}


def foraneos_no_habilitados_fase_final(partido, equipo=None):
    categoria = partido.categoria
    if (
        not categoria.controlar_foraneos
        or partido.fase not in FASES_ELIMINATORIAS
    ):
        return {}

    equipos_ids = {
        equipo.id
    } if equipo else {
        partido.equipo_local_id,
        partido.equipo_visitante_id,
    }
    equipos_ids.discard(None)
    partidos_por_equipo = defaultdict(set)
    for partido_id, local_id, visitante_id in Partido.objects.filter(
        categoria=categoria,
        fase="GRUPOS",
    ).values_list("id", "equipo_local_id", "equipo_visitante_id"):
        if local_id in equipos_ids:
            partidos_por_equipo[local_id].add(partido_id)
        if visitante_id in equipos_ids:
            partidos_por_equipo[visitante_id].add(partido_id)

    jugados_por_jugador = defaultdict(set)
    for jugador_id, partido_id in AlineacionPartido.objects.filter(
        partido__categoria=categoria,
        partido__fase="GRUPOS",
        partido__estado__in=ESTADOS_PARTIDO_CERRADO,
        rol="TITULAR",
        jugador__equipo_id__in=equipos_ids,
        jugador__es_foraneo=True,
    ).values_list("jugador_id", "partido_id"):
        jugados_por_jugador[jugador_id].add(partido_id)
    for jugador_id, partido_id in SustitucionPartido.objects.filter(
        partido__categoria=categoria,
        partido__fase="GRUPOS",
        partido__estado__in=ESTADOS_PARTIDO_CERRADO,
        jugador_entra__equipo_id__in=equipos_ids,
        jugador_entra__es_foraneo=True,
    ).values_list("jugador_entra_id", "partido_id"):
        jugados_por_jugador[jugador_id].add(partido_id)

    porcentaje = categoria.porcentaje_minimo_foraneos or 0
    bloqueados = {}
    for jugador in Jugador.objects.filter(
        equipo_id__in=equipos_ids,
        es_foraneo=True,
    ).only("id", "equipo_id"):
        minimo = int((len(partidos_por_equipo[jugador.equipo_id]) * porcentaje) / 100)
        jugados = len(jugados_por_jugador.get(jugador.id, set()))
        if jugados < minimo:
            bloqueados[jugador.id] = {"jugados": jugados, "minimo": minimo}
    return bloqueados


def marcar_foraneos_no_habilitados(jugadores, bloqueados):
    for jugador in jugadores:
        detalle = bloqueados.get(jugador.id)
        jugador.foraneo_no_habilitado = bool(detalle)
        jugador.foraneo_jugados = detalle["jugados"] if detalle else 0
        jugador.foraneo_minimo = detalle["minimo"] if detalle else 0
    return jugadores


def construir_estructura(torneo=None, *, solo_posiciones=False, categoria_nombre=None):
    estructura = {}

    categorias = Categoria.objects.all().order_by("nombre")
    if torneo:
        categorias = categorias.filter(torneo=torneo)
    if categoria_nombre:
        categorias = categorias.filter(nombre=categoria_nombre)

    for categoria in categorias:
        estructura[categoria.nombre] = estructura_base_categoria()
        estructura[categoria.nombre]["controlar_foraneos"] = categoria.controlar_foraneos
        estructura[categoria.nombre]["porcentaje_foraneos"] = categoria.porcentaje_minimo_foraneos
        if not solo_posiciones:
            estructura[categoria.nombre]["foraneos"] = construir_estadisticas_foraneos(categoria)

    partidos = Partido.objects.select_related(
        "categoria",
        "equipo_local",
        "equipo_visitante"
    ).prefetch_related("tarjetas").order_by(
        "categoria__nombre",
        "grupo",
        "numero_fecha",
        "fase",
        "fecha",
        "hora"
    )
    if torneo:
        partidos = partidos.filter(categoria__torneo=torneo)
    if categoria_nombre:
        partidos = partidos.filter(categoria__nombre=categoria_nombre)

    columnas_por_categoria = defaultdict(list)
    grupos_fase_1_por_categoria = defaultdict(set)

    for partido in partidos:
        categoria = partido.categoria.nombre
        grupo = partido.grupo or "SIN GRUPO"
        fecha = partido.numero_fecha or "SIN FECHA"
        columna = nombre_columna_partido(partido)

        estructura.setdefault(categoria, estructura_base_categoria())

        if columna not in columnas_por_categoria[categoria]:
            columnas_por_categoria[categoria].append(columna)

        estructura[categoria]["grupos"].setdefault(grupo, {
            "fechas": {},
            "tabla": {}
        })

        datos_grupo = estructura[categoria]["grupos"][grupo]

        datos_grupo["fechas"].setdefault(fecha, [])
        datos_grupo["fechas"][fecha].append(partido)

        if partido.fase == "GRUPOS":
            grupos_fase_1_por_categoria[categoria].add(grupo)
            if not solo_posiciones:
                estructura[categoria]["partidos_por_fecha"].setdefault(fecha, [])
                estructura[categoria]["partidos_por_fecha"][fecha].append({
                    "grupo": grupo,
                    "partido": partido,
                    "escudo_local": escudo_url(partido.equipo_local),
                    "escudo_visitante": escudo_url(partido.equipo_visitante),
                })

        for equipo in [partido.equipo_local, partido.equipo_visitante]:
            if equipo:
                datos_grupo["tabla"].setdefault(equipo.id, {
                    "id": equipo.id,
                    "equipo": equipo.nombre,
                    "escudo": escudo_url(equipo),
                    "pj": 0,
                    "pg": 0,
                    "pe": 0,
                    "pp": 0,
                    "gf": 0,
                    "gc": 0,
                    "dg": 0,
                    "pts": 0,
                    "ajuste_puntos": 0,
                    "ta": 0,
                    "tr": 0,
                    "puntos_disciplina": 0,
                    "partidos_en_vivo": [],
                })

        resultado_en_vivo = partido.estado == "EN_JUEGO"
        resultado_oficial = partido.estado in ESTADOS_PARTIDO_CERRADO and partido.estadisticas_validadas
        if resultado_en_vivo or resultado_oficial:
            gl = partido.goles_local or 0
            gv = partido.goles_visitante or 0

            local = datos_grupo["tabla"][partido.equipo_local_id]
            visitante = datos_grupo["tabla"][partido.equipo_visitante_id]

            if resultado_en_vivo:
                estructura[categoria]["hay_partidos_en_vivo"] = True
                marcador_base = {
                    "partido_id": partido.id,
                    "marcador": f"{gl}-{gv}",
                    "local": partido.equipo_local.nombre,
                    "visitante": partido.equipo_visitante.nombre,
                }
                if gl > gv:
                    estado_local, estado_visitante = "ganando", "perdiendo"
                elif gl < gv:
                    estado_local, estado_visitante = "perdiendo", "ganando"
                else:
                    estado_local = estado_visitante = "empatando"
                local["partidos_en_vivo"].append({
                    **marcador_base,
                    "estado_equipo": estado_local,
                })
                visitante["partidos_en_vivo"].append({
                    **marcador_base,
                    "estado_equipo": estado_visitante,
                })

            local["pj"] += 1
            visitante["pj"] += 1

            local["gf"] += gl
            local["gc"] += gv

            visitante["gf"] += gv
            visitante["gc"] += gl

            if gl > gv:
                local["pg"] += 1
                local["pts"] += 3
                visitante["pp"] += 1

            elif gl < gv:
                visitante["pg"] += 1
                visitante["pts"] += 3
                local["pp"] += 1

            else:
                local["pe"] += 1
                visitante["pe"] += 1
                local["pts"] += 1
                visitante["pts"] += 1

            if resultado_oficial:
                local["pts"] += partido.ajuste_puntos_local or 0
                visitante["pts"] += partido.ajuste_puntos_visitante or 0
                local["ajuste_puntos"] += partido.ajuste_puntos_local or 0
                visitante["ajuste_puntos"] += partido.ajuste_puntos_visitante or 0

            tarjetas_partido = list(partido.tarjetas.all())
            expulsados_doble_amarilla = {
                (tarjeta.jugador_id, tarjeta.equipo_id)
                for tarjeta in tarjetas_partido
                if tarjeta.tipo == "ROJA" and tarjeta.origen_roja == "DOBLE_AMARILLA"
            }
            for tarjeta in tarjetas_partido:
                if tarjeta.tipo == "AMARILLA" and (tarjeta.jugador_id, tarjeta.equipo_id) in expulsados_doble_amarilla:
                    continue
                fila_equipo = datos_grupo["tabla"].get(tarjeta.equipo_id)
                if not fila_equipo:
                    continue
                if tarjeta.tipo == "ROJA":
                    fila_equipo["tr"] += 1
                    fila_equipo["puntos_disciplina"] += 3
                else:
                    fila_equipo["ta"] += 1
                    fila_equipo["puntos_disciplina"] += 1

    for categoria, datos_categoria in estructura.items():
        tabla_general_mata = {}
        disciplina_equipos = {}
        for grupo, datos_grupo in datos_categoria["grupos"].items():
            for equipo in datos_grupo["tabla"].values():
                equipo["dg"] = equipo["gf"] - equipo["gc"]
                disciplina = disciplina_equipos.setdefault(equipo["id"], {
                    "id": equipo["id"],
                    "equipo": equipo["equipo"],
                    "escudo": equipo["escudo"],
                    "ta": 0,
                    "tr": 0,
                    "puntos_disciplina": 0,
                })
                disciplina["ta"] += equipo["ta"]
                disciplina["tr"] += equipo["tr"]
                disciplina["puntos_disciplina"] += equipo["puntos_disciplina"]

                if str(grupo).startswith("MATA "):
                    acumulado = tabla_general_mata.setdefault(equipo["id"], {
                        "id": equipo["id"],
                        "equipo": equipo["equipo"],
                        "escudo": equipo["escudo"],
                        "pj": 0,
                        "pg": 0,
                        "pe": 0,
                        "pp": 0,
                        "gf": 0,
                        "gc": 0,
                        "dg": 0,
                        "pts": 0,
                        "ajuste_puntos": 0,
                        "ta": 0,
                        "tr": 0,
                        "puntos_disciplina": 0,
                        "partidos_en_vivo": [],
                    })
                    for campo in ["pj", "pg", "pe", "pp", "gf", "gc", "pts", "ajuste_puntos", "ta", "tr", "puntos_disciplina"]:
                        acumulado[campo] += equipo[campo]
                    acumulado["dg"] = acumulado["gf"] - acumulado["gc"]
                    acumulado["partidos_en_vivo"].extend(equipo["partidos_en_vivo"])

            datos_grupo["tabla"] = sorted(
                datos_grupo["tabla"].values(),
                key=lambda x: (
                    -x["pts"],
                    -x["dg"],
                    -x["gf"],
                    x["puntos_disciplina"],
                    x["equipo"].casefold(),
                ),
            )
            datos_grupo["tiene_ajuste_administrativo"] = any(
                equipo["ajuste_puntos"] for equipo in datos_grupo["tabla"]
            )

        datos_categoria["disciplina_equipos"] = sorted(
            disciplina_equipos.values(),
            key=lambda x: (x["puntos_disciplina"], x["equipo"].casefold()),
        )
        datos_categoria["tabla_general_mata_mata"] = sorted(
            tabla_general_mata.values(),
            key=lambda x: (
                -x["pts"],
                -x["dg"],
                -x["gf"],
                x["puntos_disciplina"],
                x["equipo"].casefold(),
            ),
        )
        datos_categoria["tabla_general_tiene_ajuste_administrativo"] = any(
            equipo["ajuste_puntos"] for equipo in datos_categoria["tabla_general_mata_mata"]
        )

    if solo_posiciones:
        for categoria, datos_categoria in estructura.items():
            datos_categoria["mostrar_grupos"] = len(grupos_fase_1_por_categoria[categoria]) > 1
        return estructura

    goleadores_temp = defaultdict(lambda: defaultdict(lambda: {
        "jugador": "",
        "equipo": "",
        "escudo": "",
        "valores": defaultdict(int),
        "autogoles": set(),
        "total": 0,
    }))

    goles_qs = Gol.objects.select_related(
        "partido__categoria",
        "jugador",
        "equipo",
        "partido"
    )
    if torneo:
        goles_qs = goles_qs.filter(partido__categoria__torneo=torneo)
    goles_qs = goles_qs.filter(partido__estadisticas_validadas=True)

    for gol in goles_qs:
        if gol.partido.estado not in ESTADOS_PARTIDO_CERRADO:
            continue

        categoria = gol.partido.categoria.nombre
        columna = nombre_columna_partido(gol.partido)
        jugador = gol.jugador.nombres
        cantidad = gol.cantidad or 1

        data = goleadores_temp[categoria][jugador]
        data["jugador"] = jugador
        data["equipo"] = gol.equipo.nombre
        data["escudo"] = escudo_url(gol.equipo)
        if gol.es_autogol:
            data["autogoles"].add(columna)
        else:
            data["valores"][columna] += cantidad
            data["total"] += cantidad

        if columna not in columnas_por_categoria[categoria]:
            columnas_por_categoria[categoria].append(columna)

    tarjetas_temp = defaultdict(lambda: defaultdict(lambda: {
        "jugador": "",
        "equipo": "",
        "escudo": "",
        "valores": defaultdict(str),
        "total_a": 0,
        "total_r": 0,
        "total": 0,
    }))

    tarjetas_qs = Tarjeta.objects.select_related(
        "partido__categoria",
        "jugador",
        "equipo",
        "partido"
    )
    if torneo:
        tarjetas_qs = tarjetas_qs.filter(partido__categoria__torneo=torneo)
    tarjetas_qs = tarjetas_qs.filter(partido__estadisticas_validadas=True)

    expulsiones_doble_amarilla = set(tarjetas_qs.filter(
        tipo="ROJA", origen_roja="DOBLE_AMARILLA"
    ).values_list("partido_id", "jugador_id", "equipo_id"))

    for tarjeta in tarjetas_qs:
        if tarjeta.partido.estado not in ESTADOS_PARTIDO_CERRADO:
            continue

        categoria = tarjeta.partido.categoria.nombre
        columna = nombre_columna_partido(tarjeta.partido)
        jugador = tarjeta.jugador.nombres
        clave_tarjeta = (tarjeta.partido_id, tarjeta.jugador_id, tarjeta.equipo_id)
        if tarjeta.tipo == "AMARILLA" and clave_tarjeta in expulsiones_doble_amarilla:
            continue
        data = tarjetas_temp[categoria][jugador]
        data["jugador"] = jugador
        data["equipo"] = tarjeta.equipo.nombre
        data["escudo"] = escudo_url(tarjeta.equipo)

        actual = data["valores"][columna]

        if tarjeta.tipo == "AMARILLA":
            data["total_a"] += 1
            data["valores"][columna] = (actual + " A").strip()

        elif tarjeta.tipo == "ROJA":
            data["total_r"] += 1
            etiqueta_roja = "R2A" if tarjeta.origen_roja == "DOBLE_AMARILLA" else "RD"
            data["valores"][columna] = (actual + f" {etiqueta_roja}").strip()

        data["total"] += 1

        if columna not in columnas_por_categoria[categoria]:
            columnas_por_categoria[categoria].append(columna)

    valla_temp = defaultdict(lambda: defaultdict(lambda: {
        "equipo": "",
        "escudo": "",
        "valores": defaultdict(str),
        "pj": 0,
        "gc": 0,
        "promedio": 0,
    }))

    for partido in partidos:
        if partido.estado not in ESTADOS_PARTIDO_CERRADO or not partido.estadisticas_validadas:
            continue

        categoria = partido.categoria.nombre
        columna = nombre_columna_partido(partido)

        gl = partido.goles_local or 0
        gv = partido.goles_visitante or 0

        local = partido.equipo_local.nombre
        visitante = partido.equipo_visitante.nombre

        data_local = valla_temp[categoria][local]
        data_local["equipo"] = local
        data_local["escudo"] = escudo_url(partido.equipo_local)
        data_local["valores"][columna] = str(gv)
        data_local["pj"] += 1
        data_local["gc"] += gv

        data_visitante = valla_temp[categoria][visitante]
        data_visitante["equipo"] = visitante
        data_visitante["escudo"] = escudo_url(partido.equipo_visitante)
        data_visitante["valores"][columna] = str(gl)
        data_visitante["pj"] += 1
        data_visitante["gc"] += gl

    alertas_temp = defaultdict(lambda: defaultdict(lambda: {
        "jugador": "",
        "equipo": "",
        "equipo_id": None,
        "escudo": "",
        "amarillas_grupos": 0,
        "amarillas_finales": 0,
        "amarillas_grupos_partidos": set(),
        "amarillas_finales_partidos": set(),
        "rojas_total": 0,
        "rojas_doble_amarilla": 0,
        "rojas_directas": 0,
        "rojas_eventos": [],
    }))

    partidos_cerrados_por_equipo = defaultdict(list)
    categorias_en_fase_final = {
        partido.categoria_id for partido in partidos
        if partido.fase in FASES_ELIMINATORIAS
    }
    for partido in partidos:
        if partido.estado in ESTADOS_PARTIDO_CERRADO and partido.estadisticas_validadas:
            partidos_cerrados_por_equipo[partido.equipo_local_id].append(partido)
            partidos_cerrados_por_equipo[partido.equipo_visitante_id].append(partido)
    for encuentros in partidos_cerrados_por_equipo.values():
        encuentros.sort(key=lambda p: (p.fecha or date.min, p.hora or time.min, p.id))

    alertas_tarjetas_qs = Tarjeta.objects.select_related(
        "partido__categoria",
        "jugador",
        "equipo",
        "partido"
    )
    if torneo:
        alertas_tarjetas_qs = alertas_tarjetas_qs.filter(partido__categoria__torneo=torneo)
    alertas_tarjetas_qs = alertas_tarjetas_qs.filter(partido__estadisticas_validadas=True)

    for tarjeta in alertas_tarjetas_qs:
        if tarjeta.partido.estado not in ESTADOS_PARTIDO_CERRADO:
            continue
        clave_tarjeta = (tarjeta.partido_id, tarjeta.jugador_id, tarjeta.equipo_id)
        if tarjeta.tipo == "AMARILLA" and clave_tarjeta in expulsiones_doble_amarilla:
            continue

        categoria = tarjeta.partido.categoria.nombre
        jugador_id = tarjeta.jugador.id
        fase = tarjeta.partido.fase or "GRUPOS"

        data = alertas_temp[categoria][jugador_id]
        data["jugador"] = tarjeta.jugador.nombres
        data["equipo"] = tarjeta.equipo.nombre
        data["equipo_id"] = tarjeta.equipo_id
        data["escudo"] = escudo_url(tarjeta.equipo)

        if tarjeta.tipo == "AMARILLA":
            if fase == "GRUPOS":
                data["amarillas_grupos"] += 1
                data["amarillas_grupos_partidos"].add(tarjeta.partido_id)
            else:
                data["amarillas_finales"] += 1
                data["amarillas_finales_partidos"].add(tarjeta.partido_id)

        elif tarjeta.tipo == "ROJA":
            data["rojas_total"] += 1
            data["rojas_eventos"].append((tarjeta.partido_id, tarjeta.origen_roja or "DIRECTA"))
            if tarjeta.origen_roja == "DOBLE_AMARILLA":
                data["rojas_doble_amarilla"] += 1
            else:
                data["rojas_directas"] += 1

    for categoria, datos_categoria in estructura.items():
        fases_finales = ["CUARTOS", "SEMIFINAL", "TERCER_PUESTO", "FINAL"]
        columnas_fase_uno = {
            col for col in columnas_por_categoria[categoria]
            if col not in fases_finales
        }
        columnas_ordenadas = sorted(
            columnas_fase_uno,
            key=clave_orden_fecha_fixture,
        )

        for fase_fija in fases_finales:
            columnas_ordenadas.append(fase_fija)

        datos_categoria["columnas_planilla"] = columnas_ordenadas
        datos_categoria["columnas_planilla_display"] = [
            {
                "valor": col,
                "etiqueta": etiqueta_columna_planilla(col),
            }
            for col in columnas_ordenadas
        ]

        goleadores = []

        for jugador in goleadores_temp[categoria].values():
            fila = {
                "jugador": jugador["jugador"],
                "equipo": jugador["equipo"],
                "escudo": jugador["escudo"],
                "celdas": [],
                "total": jugador["total"],
            }

            for col in columnas_ordenadas:
                goles = jugador["valores"].get(col, 0)
                tiene_autogol = col in jugador["autogoles"]
                if goles and tiene_autogol:
                    valor = f"{goles} AG"
                elif tiene_autogol:
                    valor = "AG"
                else:
                    valor = goles or ""
                fila["celdas"].append(valor)

            goleadores.append(fila)

        datos_categoria["goleadores_planilla"] = sorted(
            goleadores,
            key=lambda x: x["total"],
            reverse=True
        )

        tarjetas = []

        for jugador in tarjetas_temp[categoria].values():
            fila = {
                "jugador": jugador["jugador"],
                "equipo": jugador["equipo"],
                "escudo": jugador["escudo"],
                "celdas": [],
                "total_a": jugador["total_a"],
                "total_r": jugador["total_r"],
                "total": jugador["total"],
            }

            for col in columnas_ordenadas:
                fila["celdas"].append(jugador["valores"].get(col, ""))

            tarjetas.append(fila)

        datos_categoria["tarjetas_planilla"] = sorted(
            tarjetas,
            key=lambda x: x["total"],
            reverse=True
        )

        vallas = []

        for equipo in valla_temp[categoria].values():
            promedio = round(equipo["gc"] / equipo["pj"], 2) if equipo["pj"] > 0 else 0

            fila = {
                "equipo": equipo["equipo"],
                "escudo": equipo["escudo"],
                "celdas": [],
                "pj": equipo["pj"],
                "gc": equipo["gc"],
                "promedio": promedio,
            }

            for col in columnas_ordenadas:
                fila["celdas"].append(equipo["valores"].get(col, ""))

            vallas.append(fila)

        datos_categoria["valla_planilla"] = sorted(
            vallas,
            key=lambda x: (x["promedio"], x["gc"])
        )

        alertas = []
        situaciones_tarjetas = {}

        for data in alertas_temp[categoria].values():
            observaciones = []
            partidos_equipo = partidos_cerrados_por_equipo[data["equipo_id"]]
            indice_partido = {partido.id: indice for indice, partido in enumerate(partidos_equipo)}
            sancion_cumplida = False

            fase_final_generada = any(
                partido.categoria_id in categorias_en_fase_final
                for partido in partidos_equipo
            )
            for campo, fase, etiqueta in (
                ("amarillas_grupos_partidos", "GRUPOS", "EN GRUPOS"),
                ("amarillas_finales_partidos", "FASE FINAL", "EN FASE FINAL"),
            ):
                if fase == "GRUPOS" and fase_final_generada:
                    continue
                partidos_amarillas = sorted(
                    data[campo], key=lambda partido_id: indice_partido.get(partido_id, -1)
                )
                if len(partidos_amarillas) >= 3:
                    origen = partidos_amarillas[(len(partidos_amarillas) // 3) * 3 - 1]
                    if origen in indice_partido and len(partidos_equipo) - indice_partido[origen] - 1 < 1:
                        observaciones.append(f"VIGENTE: SUSPENSIÓN 1 FECHA POR 3 AMARILLAS {etiqueta}")
                    else:
                        sancion_cumplida = True
                if len(partidos_amarillas) % 3 == 2:
                    observaciones.append(f"PREVENTIVA: A 1 AMARILLA DE SUSPENSIÓN {etiqueta}")

            for partido_id, origen_roja in data["rojas_eventos"]:
                if partido_id not in indice_partido:
                    continue
                fechas_sancion = 1 if origen_roja == "DOBLE_AMARILLA" else 2
                partidos_posteriores = len(partidos_equipo) - indice_partido[partido_id] - 1
                if partidos_posteriores < fechas_sancion:
                    tipo = "ROJA POR DOBLE AMARILLA" if origen_roja == "DOBLE_AMARILLA" else "ROJA DIRECTA"
                    observaciones.append(f"VIGENTE: SUSPENSIÓN {fechas_sancion} FECHA{'S' if fechas_sancion > 1 else ''} POR {tipo}")
                else:
                    sancion_cumplida = True
            if data["rojas_total"] >= 3:
                observaciones.append("VIGENTE: SANCIÓN RESTO DEL TORNEO POR 3 ROJAS")

            situaciones_tarjetas[data["jugador"]] = (
                "Vigente" if any(item.startswith("VIGENTE") for item in observaciones)
                else "Preventiva" if observaciones
                else "Sanción cumplida" if sancion_cumplida
                else "Sin sanción vigente"
            )

            if observaciones:
                alertas.append({
                    "jugador": data["jugador"],
                    "equipo": data["equipo"],
                    "escudo": data["escudo"],
                    "amarillas_grupos": data["amarillas_grupos"],
                    "amarillas_finales": data["amarillas_finales"],
                    "rojas_total": data["rojas_total"],
                    "rojas_doble_amarilla": data["rojas_doble_amarilla"],
                    "rojas_directas": data["rojas_directas"],
                    "observacion": " / ".join(observaciones),
                })

        datos_categoria["alertas_tarjetas"] = sorted(
            alertas,
            key=lambda x: (
                x["rojas_total"],
                x["amarillas_grupos"],
                x["amarillas_finales"]
            ),
            reverse=True
        )
        for fila in datos_categoria["tarjetas_planilla"]:
            fila["situacion"] = situaciones_tarjetas.get(fila["jugador"], "Sin sanción vigente")

        # ==================================================
    # LLAVES DE FASE FINAL
    # ==================================================

    for categoria_nombre, datos_categoria in estructura.items():
        partidos_finales = Partido.objects.filter(
            categoria__nombre=categoria_nombre,
            fase__in=["CUARTOS", "SEMIFINAL", "FINAL", "TERCER_PUESTO"]
        ).select_related(
            "equipo_local",
            "equipo_visitante"
        ).order_by(
            "fase",
            "numero_fecha",
            "id"
        )
        if torneo:
            partidos_finales = partidos_finales.filter(categoria__torneo=torneo)

        llaves = {
            "cuartos": [],
            "semifinal": [],
            "final": [],
            "tercer_puesto": [],
        }

        for p in partidos_finales:
            gl = p.goles_local if p.goles_local is not None else 0
            gv = p.goles_visitante if p.goles_visitante is not None else 0
            pl = p.goles_local_penales if p.goles_local_penales is not None else 0
            pv = p.goles_visitante_penales if p.goles_visitante_penales is not None else 0

            ganador_local = False
            ganador_visitante = False

            if p.estado in ESTADOS_PARTIDO_CERRADO:
                if gl > gv:
                    ganador_local = True
                elif gv > gl:
                    ganador_visitante = True
                else:
                    if pl > pv:
                        ganador_local = True
                    elif pv > pl:
                        ganador_visitante = True

            item = {
                "id": p.id,
                "local": p.equipo_local.nombre if p.equipo_local else "Por definir",
                "visitante": p.equipo_visitante.nombre if p.equipo_visitante else "Por definir",
                "escudo_local": escudo_url(p.equipo_local),
                "escudo_visitante": escudo_url(p.equipo_visitante),
                "gl": gl,
                "gv": gv,
                "pl": pl,
                "pv": pv,
                "tiene_penales": gl == gv and (pl > 0 or pv > 0),
                "ganador_local": ganador_local,
                "ganador_visitante": ganador_visitante,
                "estado": p.estado,
                "estado_display": p.get_estado_display(),
                "numero_fecha": p.numero_fecha,
                "numero_llave": int(re.search(r"\d+", p.numero_fecha or "0").group()) if re.search(r"\d+", p.numero_fecha or "") else 0,
                "fecha": p.fecha,
                "hora": p.hora,
                "cancha": p.cancha,
                "inicio_en_vivo": p.inicio_en_vivo,
                "cronometro_pausado": p.cronometro_pausado,
                "periodo_en_vivo": p.periodo_en_vivo,
                "segundos_vivos": segundos_vivos_partido(p),
            }

            if p.fase == "CUARTOS":
                llaves["cuartos"].append(item)
            elif p.fase == "SEMIFINAL":
                llaves["semifinal"].append(item)
            elif p.fase == "FINAL":
                llaves["final"].append(item)
            elif p.fase == "TERCER_PUESTO":
                llaves["tercer_puesto"].append(item)

        orden_cuartos = {1: 1, 4: 2, 2: 3, 3: 4}
        llaves["cuartos"] = sorted(
            llaves["cuartos"],
            key=lambda item: (orden_cuartos.get(item["numero_llave"], item["numero_llave"] or 99), item["id"] or 0)
        )
        llaves["semifinal"] = sorted(
            llaves["semifinal"],
            key=lambda item: (item["numero_llave"] or 99, item["id"] or 0)
        )

        datos_categoria["llaves"] = llaves

    # ==================================================
    # EQUIPOS Y JUGADORES POR CATEGORÍA
    # ==================================================

    for categoria_nombre, datos_categoria in estructura.items():
        equipos_categoria = Equipo.objects.filter(
            categoria__nombre=categoria_nombre,
            activo=True
        ).prefetch_related("jugadores").order_by("nombre")
        if torneo:
            equipos_categoria = equipos_categoria.filter(categoria__torneo=torneo)

        lista_equipos = []

        for equipo_obj in equipos_categoria:
            jugadores = []

            for jugador in equipo_obj.jugadores.all().order_by("dorsal", "nombres"):
                edad = ""

                if jugador.fecha_nacimiento:
                    hoy = date.today()
                    edad = hoy.year - jugador.fecha_nacimiento.year - (
                        (hoy.month, hoy.day) < (
                            jugador.fecha_nacimiento.month,
                            jugador.fecha_nacimiento.day
                        )
                    )

                jugadores.append({
                    "dorsal": jugador.dorsal,
                    "nombres": jugador.nombres,
                    "cedula": jugador.cedula,
                    "estado": jugador.estado,
                    "foto": jugador.foto.url if jugador.foto else "",
                    "edad": edad,
                })

            lista_equipos.append({
                "id": equipo_obj.id,
                "nombre": equipo_obj.nombre,
                "escudo": escudo_url(equipo_obj),
                "jugadores": jugadores,
                "director_tecnico": equipo_obj.director_tecnico,
                "asistente_tecnico": equipo_obj.asistente_tecnico,
                "delegado": equipo_obj.delegado,
                "administrador_app": equipo_obj.administrador_app,
            })

        datos_categoria["equipos"] = lista_equipos

        datos_categoria["partidos_por_fecha"] = dict(sorted(
            datos_categoria["partidos_por_fecha"].items(),
            key=lambda item: clave_orden_fecha_fixture(item[0]),
        ))
        grupos_fase_1 = {
            item["grupo"]
            for partidos_fecha in datos_categoria["partidos_por_fecha"].values()
            for item in partidos_fecha
            if item.get("grupo")
        }
        datos_categoria["mostrar_grupos"] = len(grupos_fase_1) > 1
    return estructura


def preparar_categoria_para_descarga(request, datos_categoria):
    if not datos_categoria:
        return datos_categoria

    for grupo, datos_grupo in datos_categoria["grupos"].items():
        for equipo in datos_grupo["tabla"]:
            equipo["escudo"] = url_absoluta(request, equipo.get("escudo"))

    for g in datos_categoria["goleadores_planilla"]:
        g["escudo"] = url_absoluta(request, g.get("escudo"))

    for t in datos_categoria["tarjetas_planilla"]:
        t["escudo"] = url_absoluta(request, t.get("escudo"))

    for v in datos_categoria["valla_planilla"]:
        v["escudo"] = url_absoluta(request, v.get("escudo"))

    return datos_categoria


def segundos_vivos_partido(partido):
    segundos = partido.segundos_acumulados or 0
    if (
        partido.estado == "EN_JUEGO"
        and partido.inicio_en_vivo
        and not partido.cronometro_pausado
    ):
        diferencia = timezone.now() - partido.inicio_en_vivo
        segundos += max(0, int(diferencia.total_seconds()))
    return segundos


def foto_jugador_url(jugador):
    if jugador and jugador.foto:
        if getattr(settings, "USE_CLOUDINARY_STORAGE", False):
            miniatura = url_imagen_cloudinary(jugador.foto.name, ancho=320)
            if miniatura:
                return miniatura
        try:
            return jugador.foto.url
        except Exception:
            return ""
    return ""


def cuerpo_tecnico_live(equipo):
    personas = []
    personas_por_nombre = {}
    integrantes = [
        ("Director técnico", equipo.director_tecnico, equipo.foto_director_tecnico),
        ("Asistente técnico", equipo.asistente_tecnico, equipo.foto_asistente_tecnico),
        ("Delegado", equipo.delegado, equipo.foto_delegado),
        ("Admin App", equipo.administrador_app, equipo.foto_administrador_app),
    ]
    torneo = equipo.categoria.torneo if equipo.categoria_id else None
    if torneo and torneo.habilitar_auxiliar_campo and equipo.auxiliar_campo:
        integrantes.insert(2, ("Auxiliar de campo", equipo.auxiliar_campo, None))

    for indice, (cargo, nombre, foto) in enumerate(integrantes):
        nombre = str(nombre or "").strip()
        clave = slugify(nombre) if nombre else f"sin-registrar-{indice}"
        persona = personas_por_nombre.get(clave)
        if persona:
            persona.cargos.append(cargo)
            persona.cargo = " / ".join(persona.cargos)
            if not persona.foto and foto:
                persona.foto = foto
            continue

        persona = SimpleNamespace(
            nombre=nombre or "No registrado",
            cargos=[cargo],
            cargo=cargo,
            foto=foto,
            iniciales={"Director técnico": "DT", "Asistente técnico": "AT", "Auxiliar de campo": "AC", "Delegado": "DE", "Admin App": "APP"}[cargo],
        )
        personas_por_nombre[clave] = persona
        personas.append(persona)

    return personas


def integrantes_tarjetas_cuerpo_tecnico(partido):
    integrantes = []
    campos = (
        ("DT", "director_tecnico"),
        ("AT", "asistente_tecnico"),
        ("AC", "auxiliar_campo"),
        ("DELEGADO", "delegado"),
        ("ADMIN_APP", "administrador_app"),
    )
    for equipo in (partido.equipo_local, partido.equipo_visitante):
        for cargo, campo in campos:
            if cargo == "AC" and not partido.categoria.torneo.habilitar_auxiliar_campo:
                continue
            nombre = (getattr(equipo, campo, "") or "").strip()
            if nombre:
                integrantes.append({
                    "equipo": equipo, "cargo": cargo, "nombre": nombre,
                    "etiqueta": dict(TarjetaCuerpoTecnico.CARGOS)[cargo],
                })
    return integrantes


def iniciales_jugador(jugador):
    nombre = (getattr(jugador, "nombres", "") or "").strip()
    partes = [parte[0] for parte in nombre.split()[:2] if parte]
    return "".join(partes).upper() or "J"


def _nombre_primer_apellido(jugador):
    nombre = (getattr(jugador, "nombres", "") or "").strip()
    partes = [parte for parte in nombre.split() if parte]
    conectores_apellido = {"de", "del", "la", "las", "los", "da", "das", "do", "dos", "van", "von", "y"}
    if len(partes) >= 4:
        apellido = [partes[2]]
        idx = 3
        while apellido[-1].lower() in conectores_apellido and idx < len(partes):
            apellido.append(partes[idx])
            idx += 1
        return f"{partes[0]} {' '.join(apellido)}"
    if len(partes) >= 3:
        apellido = [partes[1]]
        idx = 2
        while apellido[-1].lower() in conectores_apellido and idx < len(partes):
            apellido.append(partes[idx])
            idx += 1
        return f"{partes[0]} {' '.join(apellido)}"
    if len(partes) >= 2:
        return f"{partes[0]} {partes[1]}"
    return nombre or "Jugador"


def nombre_corto_jugador(jugador):
    return _nombre_primer_apellido(jugador)


def nombre_resumen_jugador(jugador):
    return nombre_corto_jugador(jugador)


def edad_jugador_en_fecha(jugador, fecha_referencia=None):
    if not jugador or not jugador.fecha_nacimiento:
        return None
    fecha = fecha_referencia or date.today()
    return fecha.year - jugador.fecha_nacimiento.year - (
        (fecha.month, fecha.day) < (jugador.fecha_nacimiento.month, jugador.fecha_nacimiento.day)
    )


def reglas_edad_categoria(categoria):
    if not categoria:
        return []
    reglas_cache = getattr(categoria, "_reglas_edad_cache", None)
    if reglas_cache is None:
        reglas_cache = list(
            categoria.reglas_edad.filter(activa=True).order_by("orden", "edad_minima", "id")
        )
        categoria._reglas_edad_cache = reglas_cache
    return reglas_cache


def regla_edad_jugador(jugador, categoria=None, fecha_referencia=None):
    categoria = categoria or getattr(getattr(jugador, "equipo", None), "categoria", None)
    edad = edad_jugador_en_fecha(jugador, fecha_referencia)
    for regla in reglas_edad_categoria(categoria):
        if regla.coincide_con_edad(edad):
            return regla
    return None


def etiqueta_edad_jugador(jugador, categoria=None, fecha_referencia=None):
    regla = regla_edad_jugador(jugador, categoria, fecha_referencia)
    return regla.etiqueta if regla else ""


def texto_edad_jugador(jugador, categoria=None, fecha_referencia=None):
    etiqueta = etiqueta_edad_jugador(jugador, categoria, fecha_referencia)
    if etiqueta:
        return etiqueta
    edad = edad_jugador_en_fecha(jugador, fecha_referencia)
    if edad is None:
        return ""
    return f"{edad} años"


def reglas_edad_para_frontend(categoria):
    return [
        {
            "etiqueta": regla.etiqueta,
            "edad_minima": regla.edad_minima,
            "minimo": regla.minimo_titulares or 0,
            "maximo": regla.maximo_titulares,
        }
        for regla in reglas_edad_categoria(categoria)
        if regla.minimo_titulares or regla.maximo_titulares is not None
    ]


def validar_reglas_edad_titulares(partido, equipo, titulares_ids):
    reglas = [
        regla for regla in reglas_edad_categoria(partido.categoria)
        if regla.minimo_titulares or regla.maximo_titulares is not None
    ]
    if not reglas:
        return []

    jugadores = Jugador.objects.filter(id__in=titulares_ids, equipo=equipo)
    conteos = {regla.id: 0 for regla in reglas}
    for jugador in jugadores:
        regla = regla_edad_jugador(jugador, partido.categoria, partido.fecha)
        if regla and regla.id in conteos:
            conteos[regla.id] += 1

    errores = []
    reglas_ordenadas = sorted(reglas, key=lambda regla: (regla.edad_minima, regla.id))
    for regla in reglas:
        cantidad = conteos.get(regla.id, 0)
        maximo_titulares = regla.maximo_titulares
        if maximo_titulares is not None and cantidad > maximo_titulares:
            errores.append(
                f"{regla.etiqueta}: maximo {maximo_titulares} en cancha, tienes {cantidad}."
            )

    sobrantes_mayores = 0
    for regla in reversed(reglas_ordenadas):
        cantidad = conteos.get(regla.id, 0) + sobrantes_mayores
        if regla.minimo_titulares and cantidad < regla.minimo_titulares:
            errores.append(
                f"{regla.etiqueta}: minimo {regla.minimo_titulares} en cancha, tienes {cantidad}."
            )
        sobrantes_mayores = max(0, cantidad - regla.minimo_titulares)
    return errores


TOLERANCIA_REGLA_EDAD_SEGUNDOS = 60


def categoria_permite_reingresos(categoria):
    """Senior Master y Plus 50 usan sustituciones libres con reingreso."""
    return slugify(categoria.nombre or "") in {"senior-master", "plus-50"}


def jugadores_actuales_en_cancha(partido, equipo):
    """Calcula quienes juegan sin modificar la alineación inicial registrada."""
    jugadores_ids = set(
        AlineacionPartido.objects.filter(
            partido=partido,
            equipo=equipo,
            rol="TITULAR",
        ).values_list("jugador_id", flat=True)
    )
    sustituciones = SustitucionPartido.objects.filter(
        partido=partido,
        equipo=equipo,
    ).order_by("creado_en", "id")
    for cambio in sustituciones:
        jugadores_ids.discard(cambio.jugador_sale_id)
        jugadores_ids.add(cambio.jugador_entra_id)
    return jugadores_ids


def actualizar_incidencia_regla_edad(partido, equipo, request=None, sustitucion=None, permitir_crear=False):
    incidencia = IncidenciaReglaEdad.objects.filter(
        partido=partido,
        equipo=equipo,
        estado="ABIERTA",
    ).order_by("-id").first()

    # En el descanso se pueden registrar varios cambios; se evalúan juntos al iniciar el ST.
    if partido.periodo_en_vivo == "ET":
        return incidencia

    segundos = segundos_vivos_partido(partido)
    jugadores_ids = jugadores_actuales_en_cancha(partido, equipo)
    errores = validar_reglas_edad_titulares(partido, equipo, jugadores_ids)

    if errores:
        if not incidencia and permitir_crear:
            incidencia = IncidenciaReglaEdad.objects.create(
                partido=partido,
                equipo=equipo,
                sustitucion_inicio=sustitucion,
                errores=errores,
                segundo_inicio=segundos,
                minuto_inicio=max(segundos // 60, 1),
                periodo_inicio=partido.periodo_en_vivo or "",
                creada_por=request.user if request and request.user.is_authenticated else None,
            )
            if request:
                detalle_cambio = ""
                if sustitucion:
                    detalle_cambio = f" Cambio: entró {sustitucion.jugador_entra.nombres} por {sustitucion.jugador_sale.nombres}."
                registrar_actividad(
                    request,
                    "ALERTA_REGLA_EDAD",
                    partido,
                    descripcion=(
                        f"Minuto {max(segundos // 60, 1)}: posible infracción de reglas de edad de {equipo.nombre}."
                        f"{detalle_cambio} {' '.join(errores)}"
                    ),
                    datos={
                        "equipo_id": equipo.id,
                        "sustitucion_id": getattr(sustitucion, "id", None),
                        "segundo_inicio": segundos,
                        "errores": errores,
                    },
                )
        elif incidencia:
            cambios = []
            se_confirmo = False
            if incidencia.errores != errores:
                incidencia.errores = errores
                cambios.append("errores")
            if not incidencia.confirmada and segundos - incidencia.segundo_inicio >= TOLERANCIA_REGLA_EDAD_SEGUNDOS:
                incidencia.confirmada = True
                cambios.append("confirmada")
                se_confirmo = True
            if cambios:
                incidencia.save(update_fields=cambios)
            if se_confirmo and request:
                registrar_actividad(
                    request,
                    "CONFIRMAR_INFRACCION_REGLA_EDAD",
                    partido,
                    descripcion=(
                        f"Minuto {max(segundos // 60, 1)}: se confirmó la infracción de reglas de edad de "
                        f"{equipo.nombre} al superar {TOLERANCIA_REGLA_EDAD_SEGUNDOS} segundos. "
                        f"{' '.join(incidencia.errores)}"
                    ),
                    datos={
                        "equipo_id": equipo.id,
                        "incidencia_id": incidencia.id,
                        "duracion_segundos": segundos - incidencia.segundo_inicio,
                        "errores": incidencia.errores,
                    },
                )
        return incidencia

    if incidencia:
        duracion = max(segundos - incidencia.segundo_inicio, 0)
        incidencia.estado = "CORREGIDA"
        incidencia.segundo_fin = segundos
        incidencia.minuto_fin = max(segundos // 60, 1)
        incidencia.finalizada_en = timezone.now()
        incidencia.duracion_segundos = duracion
        incidencia.confirmada = incidencia.confirmada or duracion >= TOLERANCIA_REGLA_EDAD_SEGUNDOS
        incidencia.corregida_por = request.user if request and request.user.is_authenticated else None
        incidencia.save(update_fields=[
            "estado", "segundo_fin", "minuto_fin", "finalizada_en",
            "duracion_segundos", "confirmada", "corregida_por",
        ])
        if request:
            registrar_actividad(
                request,
                "CORREGIR_REGLA_EDAD",
                partido,
                descripcion=f"Se corrigió la alineación en juego de {equipo.nombre} después de {duracion} segundos.",
                datos={
                    "equipo_id": equipo.id,
                    "incidencia_id": incidencia.id,
                    "duracion_segundos": duracion,
                    "confirmada": incidencia.confirmada,
                },
            )
    return incidencia


def construir_partidos_portada(torneo=None):
    partidos = Partido.objects.filter(
        fecha__isnull=False,
    ).select_related(
        "categoria",
        "equipo_local",
        "equipo_visitante",
    )
    if torneo:
        partidos = partidos.filter(categoria__torneo=torneo)

    grupos_por_categoria = defaultdict(set)
    grupos_fase_1 = Partido.objects.filter(fase="GRUPOS")
    if torneo:
        grupos_fase_1 = grupos_fase_1.filter(categoria__torneo=torneo)
    for categoria_id, grupo in grupos_fase_1.exclude(
        grupo__isnull=True,
    ).exclude(grupo="").values_list("categoria_id", "grupo"):
        grupos_por_categoria[categoria_id].add(str(grupo).strip().upper())

    estados_visibles = [
        "PROGRAMADO",
        "EN_JUEGO",
        "FINALIZADO",
        "DECIDIDO_COMITE",
        "WO",
        "APLAZADO",
        "SUSPENDIDO",
    ]
    tarjetas_por_partido = defaultdict(int)
    goles_por_partido = defaultdict(int)

    tarjetas_eventos = Tarjeta.objects.all()
    goles_eventos = Gol.objects.all()
    if torneo:
        tarjetas_eventos = tarjetas_eventos.filter(partido__categoria__torneo=torneo)
        goles_eventos = goles_eventos.filter(partido__categoria__torneo=torneo)

    for item in tarjetas_eventos.values("partido_id"):
        tarjetas_por_partido[item["partido_id"]] += 1

    for item in goles_eventos.values("partido_id"):
        goles_por_partido[item["partido_id"]] += 1

    partidos_portada = []

    for partido in partidos:
        if partido.estado not in estados_visibles:
            continue

        cancha_normalizada = (partido.cancha or "").strip().lower()
        programacion_completa = (
            bool(cancha_normalizada)
            and cancha_normalizada != "por definir"
            and partido.hora
            and partido.hora != time(0, 0)
        )

        if partido.estado in ESTADOS_PARTIDO_CERRADO:
            bloque = "RESULTADOS RECIENTES"
            orden_bloque = 0
            orden_fecha = partido.fecha.toordinal()
        elif partido.estado == "EN_JUEGO" or programacion_completa:
            bloque = "PROGRAMADOS"
            orden_bloque = 1
            orden_fecha = partido.fecha.toordinal()
        else:
            bloque = "FUTUROS"
            orden_bloque = 2
            orden_fecha = partido.fecha.toordinal()

        fase = partido.fase or "GRUPOS"
        gl = partido.goles_local or 0
        gv = partido.goles_visitante or 0
        pl = partido.goles_local_penales or 0
        pv = partido.goles_visitante_penales or 0
        ganador_local = False
        ganador_visitante = False

        if fase != "GRUPOS" and partido.estado in ESTADOS_PARTIDO_CERRADO:
            if gl > gv:
                ganador_local = True
            elif gv > gl:
                ganador_visitante = True
            elif pl > pv:
                ganador_local = True
            elif pv > pl:
                ganador_visitante = True

        categoria_nombre = partido.categoria.nombre
        categoria_mayuscula = categoria_nombre.upper()
        if "PLUS" in categoria_mayuscula:
            categoria_clase = "cat-plus"
        elif "SENIOR" in categoria_mayuscula:
            categoria_clase = "cat-senior"
        elif "INTER" in categoria_mayuscula:
            categoria_clase = "cat-interbarrios"
        else:
            categoria_clase = "cat-general"

        partidos_portada.append({
            "id": partido.id,
            "bloque": bloque,
            "orden_bloque": orden_bloque,
            "orden_fecha": orden_fecha,
            "categoria": categoria_nombre,
            "categoria_clase": categoria_clase,
            "grupo": partido.grupo or "",
            "mostrar_grupo": len(grupos_por_categoria[partido.categoria_id]) > 1,
            "fase": fase,
            "numero_fecha": partido.numero_fecha or "",
            "estado": partido.estado,
            "estado_display": partido.get_estado_display(),
            "fecha": partido.fecha,
            "dia_abreviado": dia_semana_abreviado(partido.fecha),
            "fecha_corta": partido.fecha.strftime("%d/%m/%Y"),
            "hora": (
                "Por definir"
                if not partido.hora or partido.hora == time(0, 0)
                else formatear_hora_12(partido.hora)
            ),
            "hora_orden": partido.hora or time(0, 0),
            "cancha": partido.cancha or "Por definir",
            "local": partido.equipo_local.nombre,
            "visitante": partido.equipo_visitante.nombre,
            "escudo_local": escudo_url(partido.equipo_local),
            "escudo_visitante": escudo_url(partido.equipo_visitante),
            "goles_local": gl,
            "goles_visitante": gv,
            "goles_local_penales": pl,
            "goles_visitante_penales": pv,
            "tiene_penales": pl > 0 or pv > 0,
            "ganador_local": ganador_local,
            "ganador_visitante": ganador_visitante,
            "eventos": goles_por_partido[partido.id] + tarjetas_por_partido[partido.id],
            "inicio_en_vivo": partido.inicio_en_vivo,
            "cronometro_pausado": partido.cronometro_pausado,
            "segundos_acumulados": partido.segundos_acumulados,
            "segundos_vivos": segundos_vivos_partido(partido),
            "periodo_en_vivo": partido.periodo_en_vivo,
        })

    return sorted(
        partidos_portada,
        key=lambda partido: (
            partido["orden_bloque"],
            partido["orden_fecha"],
            partido["hora_orden"],
            partido["categoria"],
        )
    )


def panel_principal(request):
    if request.GET.get("portal") == "1":
        request.session.pop("torneo_id", None)

    torneo = torneo_actual(request, auto_seleccionar=False)
    torneos_menu = torneos_para_usuario(request)
    if not torneo:
        organizador_id = request.GET.get("organizador")
        organizador_actual = None
        torneos_portal = torneos_menu
        if organizador_id and str(organizador_id).isdigit():
            torneos_portal = torneos_menu.filter(organizador_id=organizador_id)
            try:
                organizador = Organizador.objects.filter(id=organizador_id, activo=True).first()
            except Exception:
                organizador = None
            if organizador:
                organizador_actual = SimpleNamespace(
                    id=organizador.id,
                    nombre=organizador.nombre,
                )

        torneos_portal = list(torneos_portal)
        for torneo_portal in torneos_portal:
            torneo_portal.podios_archivo = (
                podios_torneo(torneo_portal)
                if torneo_portal.estado == "ARCHIVADO"
                else []
            )

        logos = rutas_logos(request)
        return render(request, "portal_torneos.html", {
            "torneos_menu": torneos_portal,
            "organizadores_portal": organizadores_para_portal(torneos_menu),
            "organizador_actual": organizador_actual,
            "tiene_gestion_torneo": es_editor_torneo(request.user),
            "tiene_equipos_delegado": equipos_delegado_asignados(request.user).exists(),
            "tiene_partidos_planillero": es_planillero_asignado(request.user),
            "logo_alcaldia": logos["logo_alcaldia"],
            "logo_app": logos["logo_app"],
            "logo_torneo": logos["logo_torneo"],
            "logo_imcred": logos["logo_imcred"],
        })

    if torneo.organizador_id:
        torneos_menu = torneos_menu.filter(organizador_id=torneo.organizador_id)
    else:
        torneos_menu = torneos_menu.filter(id=torneo.id)

    if torneo.estado == "ARCHIVADO":
        logos = logos_torneo(request, torneo)
        return render(request, "torneo_archivado.html", {
            "torneo": torneo,
            "podios": podios_torneo(torneo),
            "organizador_portal_id": torneo.organizador_id,
            "logo_app": rutas_logos(request)["logo_app"],
            "logo_torneo": logos["logo_torneo"],
        })

    categoria_seleccionada = request.GET.get("categoria", "").strip()
    categorias = Categoria.objects.order_by("nombre")
    if torneo:
        categorias = categorias.filter(torneo=torneo)

    if categoria_seleccionada:
        pestaña_solicitada = request.GET.get("tab", "").strip().lower()
        fase_final_iniciada = Partido.objects.filter(
            categoria__torneo=torneo,
            categoria__nombre=categoria_seleccionada,
            fase__in=["CUARTOS", "SEMIFINAL", "TERCER_PUESTO", "FINAL"],
        ).exists()
        pestaña_categoria = pestaña_solicitada or ("finales" if fase_final_iniciada else "posiciones")
        if pestaña_categoria not in {"posiciones", "goleadores", "valla", "tarjetas", "foraneos", "fase1", "finales", "equipos", "todas"}:
            pestaña_categoria = "finales" if fase_final_iniciada else "posiciones"
        estructura_total = construir_estructura(
            torneo,
            solo_posiciones=pestaña_categoria == "posiciones",
            categoria_nombre=categoria_seleccionada,
        )
        estructura = {
            nombre: datos
            for nombre, datos in estructura_total.items()
            if nombre == categoria_seleccionada
        }
    else:
        pestaña_categoria = "posiciones"
        estructura = {
            categoria.nombre: estructura_base_categoria()
            for categoria in categorias
        }

    logos = logos_torneo(request, torneo)
    partidos_portada = construir_partidos_portada(torneo)
    documentos = documentos_publicos_por_tipo(torneo)
    planillas_publicas = list(documentos["planillas"])
    categorias_planillas = {}
    for documento in planillas_publicas:
        categoria_nombre = documento.categoria.nombre if documento.categoria else "Sin categoría"
        fecha_nombre = documento.numero_fecha or "Sin fecha del fixture"
        categoria = categorias_planillas.setdefault(categoria_nombre, {})
        categoria.setdefault(fecha_nombre, []).append(documento)
    planillas_agrupadas = [
        SimpleNamespace(
            nombre=categoria_nombre,
            fechas=[
                SimpleNamespace(
                    nombre=fecha_nombre,
                    etiqueta=(
                        fecha_nombre.upper()
                        if str(fecha_nombre).strip().lower().startswith("fecha")
                        else f"FECHA {fecha_nombre}"
                    ),
                    documentos=documentos_fecha,
                )
                for fecha_nombre, documentos_fecha in fechas.items()
            ],
        )
        for categoria_nombre, fechas in categorias_planillas.items()
    ]
    fechas_grupos = sorted(
        {
            p["numero_fecha"]
            for p in partidos_portada
            if p["numero_fecha"]
        },
        key=lambda valor: (
            int(valor) if str(valor).isdigit() else 9999,
            str(valor),
        )
    )
    partidos_fechas = [
        {
            "key": f"fecha-{re.sub(r'[^a-zA-Z0-9_-]+', '-', str(fecha)).strip('-').lower()}",
            "label": f"Fecha {fecha}",
            "partidos": [p for p in partidos_portada if p["numero_fecha"] == fecha],
        }
        for fecha in fechas_grupos
    ]
    partidos_cuartos = [p for p in partidos_portada if p["fase"] == "CUARTOS"]
    partidos_semifinal = [p for p in partidos_portada if p["fase"] == "SEMIFINAL"]
    partidos_final = [p for p in partidos_portada if p["fase"] in ["FINAL", "TERCER_PUESTO"]]

    def orden_fecha_fixture(partido):
        numero_fecha = partido["numero_fecha"]
        return (
            int(numero_fecha) if str(numero_fecha).isdigit() else 9999,
            str(numero_fecha),
        )

    partidos_resultados = sorted(
        [p for p in partidos_portada if p["bloque"] == "RESULTADOS RECIENTES"],
        key=lambda p: (
            0 if torneo.estado == "FINALIZADO" and p["fase"] == "FINAL" else 1,
            p["orden_fecha"],
            p["hora_orden"],
            p["categoria"],
            p["grupo"],
            p["id"],
        ),
    )
    partidos_programados = sorted(
        [p for p in partidos_portada if p["bloque"] == "PROGRAMADOS"],
        key=lambda p: (
            0 if p["estado"] == "EN_JUEGO" else 1,
            p["orden_fecha"],
            p["hora_orden"],
            p["categoria"],
            p["grupo"],
            p["id"],
        ),
    )
    partidos_futuros = sorted(
        [p for p in partidos_portada if p["bloque"] == "FUTUROS"],
        key=lambda p: (
            orden_fecha_fixture(p),
            p["orden_fecha"],
            p["hora_orden"],
            p["categoria"],
            p["grupo"],
        ),
    )

    return render(request, "panel_principal.html", {
        "estructura": estructura,
        "torneos_menu": torneos_menu,
        "torneo_seleccionado": torneo,
        "organizador_portal_id": torneo.organizador_id,
        "categorias_menu": categorias,
        "categoria_seleccionada": categoria_seleccionada,
        "pestaña_categoria": pestaña_categoria,
        "renderizar_categorias_detalle": bool(categoria_seleccionada),
        "partidos_portada": partidos_portada,
        "partidos_resultados": partidos_resultados,
        "partidos_programados": partidos_programados,
        "partidos_futuros": partidos_futuros,
        "partidos_fechas": partidos_fechas,
        "partidos_cuartos": partidos_cuartos,
        "partidos_semifinal": partidos_semifinal,
        "partidos_final": partidos_final,
        "reglamentos": documentos["reglamentos"],
        "resoluciones": documentos["resoluciones"],
        "demandas": documentos["demandas"],
        "comunicados": documentos["comunicados"],
        "planillas": planillas_publicas,
        "planillas_agrupadas": planillas_agrupadas,
        "otros": documentos["otros"],
        "logo_alcaldia": logos["logo_alcaldia"],
        "logo_torneo": logos["logo_torneo"],
        "logo_imcred": logos["logo_imcred"],
        "tiene_gestion_torneo": es_editor_torneo(request.user),
        "puede_descargar_programacion": puede_descargar_programacion(request.user),
        "tiene_equipos_delegado": equipos_delegado_asignados(request.user).exists(),
        "tiene_partidos_planillero": es_planillero_asignado(request.user),
    })


def panel_posiciones_en_vivo(request):
    torneo = torneo_actual(request, auto_seleccionar=False)
    categoria_nombre = request.GET.get("categoria", "").strip()
    if not torneo or not categoria_nombre:
        return JsonResponse({"activo": False, "tablas": []})

    categoria = Categoria.objects.filter(torneo=torneo, nombre=categoria_nombre).first()
    if not categoria:
        return JsonResponse({"activo": False, "tablas": []}, status=404)

    datos_categoria = construir_estructura(torneo).get(categoria.nombre) or {}

    def serializar_fila(fila):
        return {
            "id": fila["id"],
            "pj": fila["pj"],
            "pg": fila["pg"],
            "pe": fila["pe"],
            "pp": fila["pp"],
            "gf": fila["gf"],
            "gc": fila["gc"],
            "dg": fila["dg"],
            "pts": fila["pts"],
            "partidos_en_vivo": fila.get("partidos_en_vivo", []),
        }

    tablas = []
    tabla_general = datos_categoria.get("tabla_general_mata_mata") or []
    if tabla_general:
        tablas.append({
            "clave": "general",
            "filas": [serializar_fila(fila) for fila in tabla_general],
        })

    for grupo, datos_grupo in (datos_categoria.get("grupos") or {}).items():
        if grupo != "FINAL":
            tablas.append({
                "clave": f"grupo:{grupo}",
                "filas": [serializar_fila(fila) for fila in datos_grupo.get("tabla", [])],
            })

    return JsonResponse({
        "activo": bool(datos_categoria.get("hay_partidos_en_vivo")),
        "tablas": tablas,
    })


def detalle_partido_publico(request, partido_id):
    return redirect("partido_live", partido_id=partido_id)


def url_retorno_descarga(request):
    return (
        request.GET.get("volver")
        or request.META.get("HTTP_REFERER")
        or reverse("panel")
    )


def url_retorno_gestion(request, fallback_name):
    fallback = reverse(fallback_name)
    volver_url = (request.POST.get("volver") or request.GET.get("volver") or "").strip()
    if volver_url and url_has_allowed_host_and_scheme(
        volver_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return volver_url
    return fallback


def respuesta_descarga_sin_partidos(request, mensaje):
    volver_url = escape(url_retorno_descarga(request))
    mensaje = escape(mensaje)
    return HttpResponse(f"""
<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Sin programación</title>
<style>
body {{
    margin: 0;
    min-height: 100vh;
    display: grid;
    place-items: center;
    background: #eef3f9;
    color: #061426;
    font-family: Arial, sans-serif;
    padding: 24px;
    box-sizing: border-box;
}}
.caja {{
    width: min(92vw, 520px);
    background: #ffffff;
    border: 1px solid #cbd5e1;
    border-radius: 18px;
    padding: 24px;
    box-shadow: 0 18px 40px rgba(15, 23, 42, 0.12);
    text-align: center;
}}
p {{
    font-size: 20px;
    font-weight: 800;
    margin: 0 0 18px;
}}
a {{
    display: inline-flex;
    align-items: center;
    justify-content: center;
    min-height: 44px;
    padding: 0 22px;
    border-radius: 999px;
    background: #00e676;
    color: #061426;
    font-weight: 900;
    text-decoration: none;
}}
</style>
</head>
<body>
<div class="caja">
    <p>{mensaje}</p>
    <a href="{volver_url}">Volver al panel</a>
</div>
<script>
setTimeout(function() {{
    window.location.href = "{volver_url}";
}}, 3500);
</script>
</body>
</html>
""")


def crear_imagen_desde_html(html, nombre_archivo, ancho=1600, alto=1800, volver_url="/"):
    respuesta = render(None, "descargas/auto_descarga.html", {
        "contenido_html": html,
        "nombre_archivo": nombre_archivo,
        "ancho": ancho,
        "alto": alto,
        "volver_url": volver_url,
    })
    respuesta["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    respuesta["Pragma"] = "no-cache"
    respuesta["Expires"] = "0"
    return respuesta
    carpeta_media = os.path.join(os.getcwd(), "media", "descargas")
    os.makedirs(carpeta_media, exist_ok=True)

    ruta_archivo = os.path.join(carpeta_media, nombre_archivo)

    hti = Html2Image(output_path=carpeta_media)
    hti.browser.flags = [
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--allow-file-access-from-files",
    ]

    hti.screenshot(
        html_str=html,
        save_as=nombre_archivo,
        size=(ancho, alto)
    )

    return FileResponse(
        open(ruta_archivo, "rb"),
        as_attachment=True,
        filename=nombre_archivo,
        content_type="image/png"
    )


def crear_imagenes_desde_html(paginas, volver_url="/"):
    return render(None, "descargas/auto_descarga.html", {
        "paginas": paginas,
        "volver_url": volver_url,
    })


@login_required
@user_passes_test(es_editor_torneo)
def descargar_tabla_grupo(request, categoria, grupo):
    torneo = torneo_actual(request)
    estructura = construir_estructura(torneo)
    datos_categoria = estructura.get(categoria)

    if not datos_categoria:
        return HttpResponse("Categoría no encontrada")

    datos_categoria = preparar_categoria_para_descarga(request, datos_categoria)
    datos_grupo = datos_categoria["grupos"].get(grupo)

    if not datos_grupo:
        return HttpResponse("Grupo no encontrado")

    logos = logos_torneo(request, torneo)
    mostrar_grupo = bool(datos_categoria.get("mostrar_grupos"))

    html = render_to_string("descargas/tabla_grupo.html", {
        "torneo_nombre": torneo.nombre if torneo else "",
        "titulo_tabla": "TABLA DE POSICIONES",
        "categoria": categoria,
        "grupo": grupo,
        "mostrar_grupo": mostrar_grupo,
        "datos_grupo": datos_grupo,
        "logo_alcaldia": logos["logo_alcaldia"],
        "logo_torneo": logos["logo_torneo"],
        "logo_imcred": logos["logo_imcred"],
    })

    partes_nombre = ["TABLA", categoria]
    if mostrar_grupo:
        partes_nombre.append(grupo)
    nombre = limpiar_nombre("_".join(partes_nombre) + ".png")
    return crear_imagen_desde_html(html, nombre, 1600, 1200, url_retorno_descarga(request))


@login_required
@user_passes_test(es_editor_torneo)
def descargar_tabla_general_mata_mata(request, categoria):
    torneo = torneo_actual(request)
    estructura = construir_estructura(torneo)
    datos_categoria = estructura.get(categoria)

    if not datos_categoria:
        return HttpResponse("Categoría no encontrada")

    datos_categoria = preparar_categoria_para_descarga(request, datos_categoria)
    tabla_general = datos_categoria.get("tabla_general_mata_mata") or []

    if not tabla_general:
        return HttpResponse("Tabla general mata-mata no encontrada")

    logos = logos_torneo(request, torneo)

    html = render_to_string("descargas/tabla_grupo.html", {
        "torneo_nombre": torneo.nombre if torneo else "",
        "titulo_tabla": "TABLA GENERAL MATA MATA",
        "categoria": categoria,
        "grupo": "General mata-mata",
        "mostrar_grupo": True,
        "datos_grupo": {
            "tabla": tabla_general,
            "tiene_ajuste_administrativo": datos_categoria.get("tabla_general_tiene_ajuste_administrativo", False),
        },
        "logo_alcaldia": logos["logo_alcaldia"],
        "logo_torneo": logos["logo_torneo"],
        "logo_imcred": logos["logo_imcred"],
    })

    nombre = limpiar_nombre(f"TABLA_GENERAL_MATA_MATA_{categoria}.png")
    return crear_imagen_desde_html(html, nombre, 1600, 1200, url_retorno_descarga(request))


@login_required
@user_passes_test(es_editor_torneo)
def descargar_goleadores_categoria(request, categoria):
    torneo = torneo_actual(request)
    estructura = construir_estructura(torneo)
    datos_categoria = estructura.get(categoria)

    if not datos_categoria:
        return HttpResponse("Categoría no encontrada")

    datos_categoria = preparar_categoria_para_descarga(request, datos_categoria)
    logos = logos_torneo(request, torneo)
    goleadores = list(datos_categoria.get("goleadores_planilla") or [])
    tamano_pagina = 18
    bloques = [
        goleadores[inicio:inicio + tamano_pagina]
        for inicio in range(0, len(goleadores), tamano_pagina)
    ] or [[]]
    total_paginas = len(bloques)
    paginas = []
    for indice, filas in enumerate(bloques):
        datos_pagina = {
            **datos_categoria,
            "goleadores_planilla": filas,
        }
        html = render_to_string("descargas/goleadores_categoria.html", {
            "torneo_nombre": torneo.nombre if torneo else "",
            "categoria": categoria,
            "datos_categoria": datos_pagina,
            "posicion_inicial": indice * tamano_pagina,
            "pagina_actual": indice + 1,
            "total_paginas": total_paginas,
            "logo_alcaldia": logos["logo_alcaldia"],
            "logo_torneo": logos["logo_torneo"],
            "logo_imcred": logos["logo_imcred"],
        })
        paginas.append({
            "contenido_html": html,
            "nombre_archivo": limpiar_nombre(
                f"GOLEADORES_{categoria}_PAGINA_{indice + 1}_DE_{total_paginas}.png"
            ),
        })
    return crear_imagenes_desde_html(paginas, url_retorno_descarga(request))


@login_required
@user_passes_test(es_editor_torneo)
def descargar_tarjetas_categoria(request, categoria):
    torneo = torneo_actual(request)
    estructura = construir_estructura(torneo)
    datos_categoria = estructura.get(categoria)

    if not datos_categoria:
        return HttpResponse("Categoría no encontrada")

    datos_categoria = preparar_categoria_para_descarga(request, datos_categoria)
    logos = logos_torneo(request, torneo)

    html = render_to_string("descargas/tarjetas_categoria.html", {
        "torneo_nombre": torneo.nombre if torneo else "",
        "categoria": categoria,
        "datos_categoria": datos_categoria,
        "logo_alcaldia": logos["logo_alcaldia"],
        "logo_torneo": logos["logo_torneo"],
        "logo_imcred": logos["logo_imcred"],
    })

    nombre = limpiar_nombre(f"TARJETAS_{categoria}.png")
    return crear_imagen_desde_html(html, nombre, 1800, 2000, url_retorno_descarga(request))


@login_required
@user_passes_test(es_editor_torneo)
def descargar_disciplina_equipos_categoria(request, categoria):
    torneo = torneo_actual(request)
    estructura = construir_estructura(torneo)
    datos_categoria = estructura.get(categoria)

    if not datos_categoria:
        return HttpResponse("Categoría no encontrada")

    logos = logos_torneo(request, torneo)
    html = render_to_string("descargas/disciplina_equipos_categoria.html", {
        "torneo_nombre": torneo.nombre if torneo else "",
        "categoria": categoria,
        "equipos": datos_categoria.get("disciplina_equipos") or [],
        "logo_alcaldia": logos["logo_alcaldia"],
        "logo_torneo": logos["logo_torneo"],
        "logo_imcred": logos["logo_imcred"],
    })

    nombre = limpiar_nombre(f"CLASIFICACION_DISCIPLINARIA_EQUIPOS_{categoria}.png")
    return crear_imagen_desde_html(html, nombre, 1600, 1400, url_retorno_descarga(request))


@login_required
@user_passes_test(es_editor_torneo)
def descargar_valla_categoria(request, categoria):
    torneo = torneo_actual(request)
    estructura = construir_estructura(torneo)
    datos_categoria = estructura.get(categoria)

    if not datos_categoria:
        return HttpResponse("Categoría no encontrada")

    datos_categoria = preparar_categoria_para_descarga(request, datos_categoria)
    logos = logos_torneo(request, torneo)

    html = render_to_string("descargas/valla_categoria.html", {
        "torneo_nombre": torneo.nombre if torneo else "",
        "categoria": categoria,
        "datos_categoria": datos_categoria,
        "logo_alcaldia": logos["logo_alcaldia"],
        "logo_torneo": logos["logo_torneo"],
        "logo_imcred": logos["logo_imcred"],
    })

    nombre = limpiar_nombre(f"VALLA_MENOS_VENCIDA_{categoria}.png")
    return crear_imagen_desde_html(html, nombre, 1800, 1800, url_retorno_descarga(request))


@login_required
@user_passes_test(es_editor_torneo)
def descargar_foraneos_categoria(request, categoria):
    torneo = torneo_actual(request)
    estructura = construir_estructura(torneo)
    datos_categoria = estructura.get(categoria)

    if not datos_categoria:
        return HttpResponse("Categoria no encontrada")

    datos_categoria = preparar_categoria_para_descarga(request, datos_categoria)
    logos = logos_torneo(request, torneo)

    foraneos = list(datos_categoria.get("foraneos") or [])
    tamano_pagina = 22
    total_paginas = max(1, (len(foraneos) + tamano_pagina - 1) // tamano_pagina)
    paginas = []
    for indice_pagina in range(total_paginas):
        inicio = indice_pagina * tamano_pagina
        filas = [
            SimpleNamespace(numero=inicio + indice + 1, datos=fila)
            for indice, fila in enumerate(foraneos[inicio:inicio + tamano_pagina])
        ]
        datos_pagina = dict(datos_categoria)
        datos_pagina["foraneos_paginados"] = filas
        html = render_to_string("descargas/foraneos_categoria.html", {
            "torneo_nombre": torneo.nombre if torneo else "",
            "categoria": categoria,
            "datos_categoria": datos_pagina,
            "pagina_actual": indice_pagina + 1,
            "total_paginas": total_paginas,
            "logo_alcaldia": logos["logo_alcaldia"],
            "logo_torneo": logos["logo_torneo"],
            "logo_imcred": logos["logo_imcred"],
            "tiene_equipos_delegado": equipos_delegado_asignados(request.user).exists(),
        })
        paginas.append({
            "contenido_html": html,
            "nombre_archivo": limpiar_nombre(
                f"FORANEOS_{categoria}_PAGINA_{indice_pagina + 1}_DE_{total_paginas}.png"
            ),
        })

    return crear_imagenes_desde_html(paginas, url_retorno_descarga(request))


@login_required
@user_passes_test(es_editor_torneo)
def descargar_imagen(request, categoria):
    torneo = torneo_actual(request)
    estructura_total = construir_estructura(torneo)

    if categoria not in estructura_total:
        return HttpResponse("Categoría no encontrada")

    estructura = {
        categoria: estructura_total[categoria]
    }

    logos = logos_torneo(request, torneo)

    html = render_to_string("panel_principal.html", {
        "estructura": estructura,
        "logo_alcaldia": logos["logo_alcaldia"],
        "logo_torneo": logos["logo_torneo"],
        "logo_imcred": logos["logo_imcred"],
    })

    nombre = limpiar_nombre(f"PANEL_{categoria}.png")
    return crear_imagen_desde_html(html, nombre, 1600, 2800, url_retorno_descarga(request))


def es_fixture_mata_mata_ida_vuelta(categoria):
    return Partido.objects.filter(
        categoria=categoria,
        fase="GRUPOS",
        grupo__startswith="MATA ",
    ).exists()


def tabla_general_mata_mata_ida_vuelta(categoria):
    partidos = Partido.objects.filter(
        categoria=categoria,
        fase="GRUPOS",
        grupo__startswith="MATA ",
    )

    if not partidos.exists():
        return []

    if partidos.exclude(estado__in=ESTADOS_PARTIDO_CERRADO).exists():
        return []

    if partidos.filter(estadisticas_validadas=False).exists():
        return []

    estructura = construir_estructura(categoria.torneo)
    datos_categoria = estructura.get(categoria.nombre) or {}
    return list(datos_categoria.get("tabla_general_mata_mata") or [])


def crear_partidos_mata_mata_desde_parejas(parejas):
    partidos = []

    for indice, (local, visitante) in enumerate(parejas, start=1):
        grupo = f"MATA {indice}"
        partidos.append((grupo, "1", local, visitante))
        partidos.append((grupo, "2", visitante, local))

    return partidos


def crear_partidos_mata_mata_ida_vuelta(categoria, equipos):
    equipos_sorteados = list(equipos)
    random.shuffle(equipos_sorteados)
    parejas = [
        (equipos_sorteados[indice], equipos_sorteados[indice + 1])
        for indice in range(0, len(equipos_sorteados), 2)
    ]
    return crear_partidos_mata_mata_desde_parejas(parejas)


def parejas_mata_mata_desde_formulario(equipos, request_post):
    equipos_por_id = {str(equipo.id): equipo for equipo in equipos}
    cantidad_parejas = len(equipos) // 2
    parejas = []
    seleccionados = []
    hay_manual = False

    for indice in range(cantidad_parejas):
        local_id = request_post.get(f"mata_local_{indice}") or ""
        visitante_id = request_post.get(f"mata_visitante_{indice}") or ""

        if local_id or visitante_id:
            hay_manual = True

        if not local_id and not visitante_id:
            continue

        if not local_id or not visitante_id:
            return True, [], "Completa ambos equipos en cada pareja manual o dejala totalmente vacia."

        if local_id == visitante_id:
            return True, [], "Un equipo no puede jugar contra si mismo en una pareja mata-mata."

        if local_id not in equipos_por_id or visitante_id not in equipos_por_id:
            return True, [], "Hay un equipo seleccionado que no pertenece a esta categoria."

        parejas.append((equipos_por_id[local_id], equipos_por_id[visitante_id]))
        seleccionados.extend([local_id, visitante_id])

    if not hay_manual:
        return False, [], ""

    repetidos = {equipo_id for equipo_id in seleccionados if seleccionados.count(equipo_id) > 1}
    if repetidos:
        nombres = ", ".join(equipos_por_id[equipo_id].nombre for equipo_id in repetidos)
        return True, [], f"No repitas equipos en el sorteo manual: {nombres}."

    faltantes = [equipo.nombre for equipo_id, equipo in equipos_por_id.items() if equipo_id not in seleccionados]
    if faltantes:
        return True, [], "Faltan equipos por emparejar en el sorteo manual: " + ", ".join(faltantes) + "."

    return True, parejas, ""


def grupo_completo(categoria, grupo):
    partidos = Partido.objects.filter(
        categoria=categoria,
        grupo=grupo,
        fase="GRUPOS"
    )

    if not partidos.exists():
        return False

    for partido in partidos:
        if partido.estado not in ESTADOS_PARTIDO_CERRADO:
            return False

    return True


def obtener_tabla_categoria_grupo(categoria_nombre, grupo, torneo=None):
    estructura = construir_estructura(torneo)
    datos_categoria = estructura.get(categoria_nombre)

    if not datos_categoria:
        return []

    datos_grupo = datos_categoria["grupos"].get(grupo)

    if not datos_grupo:
        return []

    return datos_grupo["tabla"]


def crear_o_actualizar_cuarto(categoria, numero, local, visitante):
    partido, creado = Partido.objects.get_or_create(
        categoria=categoria,
        fase="CUARTOS",
        numero_fecha=f"CUARTOS #{numero}",
        defaults={
            "grupo": "FINAL",
            "equipo_local": local,
            "equipo_visitante": visitante,
            "goles_local": 0,
            "goles_visitante": 0,
            "estado": "PROGRAMADO",
            "fecha": date.today(),
            "hora": time(0, 0),
            "cancha": "Por definir",
        }
    )

    if partido.estado in ESTADOS_PARTIDO_CERRADO:
        return partido

    partido.grupo = "FINAL"
    partido.equipo_local = local
    partido.equipo_visitante = visitante
    partido.estado = "PROGRAMADO"

    if not partido.fecha:
        partido.fecha = date.today()

    if not partido.hora:
        partido.hora = time(0, 0)

    if not partido.cancha:
        partido.cancha = "Por definir"

    partido.save()

    return partido


@login_required
@user_passes_test(es_editor_torneo)
def generar_llaves_cuartos(request, categoria):
    torneo = torneo_actual(request)
    categorias = Categoria.objects.filter(nombre=categoria)
    if torneo:
        categorias = categorias.filter(torneo=torneo)
    categoria_obj = categorias.first()

    if not categoria_obj:
        messages.error(request, "Categoría no encontrada.")
        return redirect("panel")

    if es_fixture_mata_mata_ida_vuelta(categoria_obj):
        tabla_general = tabla_general_mata_mata_ida_vuelta(categoria_obj)

        if not tabla_general:
            messages.error(request, "La primera ronda mata-mata todavia tiene partidos pendientes.")
            return redirect("panel")

        if len(tabla_general) < 8:
            messages.error(request, "Se necesitan al menos 8 equipos clasificados para generar los cuartos.")
            return redirect("panel")

        clasificados = tabla_general[:8]
        equipos_clasificados = {
            equipo.id: equipo
            for equipo in Equipo.objects.filter(
                categoria=categoria_obj,
                id__in=[fila["id"] for fila in clasificados],
            )
        }

        crear_o_actualizar_cuarto(categoria_obj, 1, equipos_clasificados[clasificados[0]["id"]], equipos_clasificados[clasificados[7]["id"]])
        crear_o_actualizar_cuarto(categoria_obj, 2, equipos_clasificados[clasificados[1]["id"]], equipos_clasificados[clasificados[6]["id"]])
        crear_o_actualizar_cuarto(categoria_obj, 3, equipos_clasificados[clasificados[2]["id"]], equipos_clasificados[clasificados[5]["id"]])
        crear_o_actualizar_cuarto(categoria_obj, 4, equipos_clasificados[clasificados[3]["id"]], equipos_clasificados[clasificados[4]["id"]])

        messages.success(request, f"Llaves mata-mata generadas para {categoria}: 1 vs 8, 2 vs 7, 3 vs 6 y 4 vs 5.")
        return redirect("panel")

    # PLUS 50: un solo grupo
    if categoria.upper() == "PLUS 50":
        tabla_general = obtener_tabla_categoria_grupo(categoria, "A", torneo)

        if len(tabla_general) < 4:
            messages.error(request, "No hay suficientes equipos para generar las semifinales de PLUS 50.")
            return redirect("panel")

        primero = Equipo.objects.get(nombre=tabla_general[0]["equipo"], categoria=categoria_obj)
        segundo = Equipo.objects.get(nombre=tabla_general[1]["equipo"], categoria=categoria_obj)
        tercero = Equipo.objects.get(nombre=tabla_general[2]["equipo"], categoria=categoria_obj)
        cuarto = Equipo.objects.get(nombre=tabla_general[3]["equipo"], categoria=categoria_obj)

        crear_o_actualizar_cuarto(categoria_obj, 1, primero, cuarto)
        crear_o_actualizar_cuarto(categoria_obj, 2, segundo, tercero)

        messages.success(request, f"Llaves generadas correctamente para {categoria}.")
        return redirect("panel")

    # SENIOR MASTER u otras categorías con grupos A y B
    if not grupo_completo(categoria_obj, "A"):
        messages.error(request, f"El Grupo A de {categoria} todavía tiene partidos pendientes.")
        return redirect("panel")

    if not grupo_completo(categoria_obj, "B"):
        messages.error(request, f"El Grupo B de {categoria} todavía tiene partidos pendientes.")
        return redirect("panel")

    tabla_a = obtener_tabla_categoria_grupo(categoria, "A", torneo)
    tabla_b = obtener_tabla_categoria_grupo(categoria, "B", torneo)

    if len(tabla_a) < 4 or len(tabla_b) < 4:
        messages.error(request, "No hay suficientes equipos para generar los cuartos.")
        return redirect("panel")

    primero_a = Equipo.objects.get(nombre=tabla_a[0]["equipo"], categoria=categoria_obj)
    segundo_a = Equipo.objects.get(nombre=tabla_a[1]["equipo"], categoria=categoria_obj)
    tercero_a = Equipo.objects.get(nombre=tabla_a[2]["equipo"], categoria=categoria_obj)
    cuarto_a = Equipo.objects.get(nombre=tabla_a[3]["equipo"], categoria=categoria_obj)

    primero_b = Equipo.objects.get(nombre=tabla_b[0]["equipo"], categoria=categoria_obj)
    segundo_b = Equipo.objects.get(nombre=tabla_b[1]["equipo"], categoria=categoria_obj)
    tercero_b = Equipo.objects.get(nombre=tabla_b[2]["equipo"], categoria=categoria_obj)
    cuarto_b = Equipo.objects.get(nombre=tabla_b[3]["equipo"], categoria=categoria_obj)

    crear_o_actualizar_cuarto(categoria_obj, 1, primero_a, cuarto_b)
    crear_o_actualizar_cuarto(categoria_obj, 2, segundo_a, tercero_b)
    crear_o_actualizar_cuarto(categoria_obj, 3, primero_b, cuarto_a)
    crear_o_actualizar_cuarto(categoria_obj, 4, segundo_b, tercero_a)

    messages.success(request, f"Llaves de cuartos generadas correctamente para {categoria}.")
    return redirect("panel")

def ganador_partido(partido):
    if partido.estado not in ESTADOS_PARTIDO_CERRADO:
        return None

    gl = partido.goles_local or 0
    gv = partido.goles_visitante or 0

    if gl > gv:
        return partido.equipo_local

    if gv > gl:
        return partido.equipo_visitante

    # Si el partido quedó empatado, decide por penales
    pl = partido.goles_local_penales or 0
    pv = partido.goles_visitante_penales or 0

    if pl > pv:
        return partido.equipo_local

    if pv > pl:
        return partido.equipo_visitante

    return None


def crear_o_actualizar_partido_final(categoria, fase, numero_fecha, local, visitante):
    partido, creado = Partido.objects.get_or_create(
        categoria=categoria,
        fase=fase,
        numero_fecha=numero_fecha,
        defaults={
            "grupo": "FINAL",
            "equipo_local": local,
            "equipo_visitante": visitante,
            "goles_local": 0,
            "goles_visitante": 0,
            "estado": "PROGRAMADO",
            "fecha": date.today(),
            "hora": time(0, 0),
            "cancha": "Por definir",
        }
    )

    if partido.estado in ESTADOS_PARTIDO_CERRADO:
        return partido

    partido.grupo = "FINAL"
    partido.equipo_local = local
    partido.equipo_visitante = visitante
    partido.estado = "PROGRAMADO"

    if not partido.fecha:
        partido.fecha = date.today()

    if not partido.hora:
        partido.hora = time(0, 0)

    if not partido.cancha:
        partido.cancha = "Por definir"

    partido.save()
    return partido


@login_required
@user_passes_test(es_editor_torneo)
def generar_semifinales(request, categoria):
    torneo = torneo_actual(request)
    categorias = Categoria.objects.filter(nombre=categoria)
    if torneo:
        categorias = categorias.filter(torneo=torneo)
    categoria_obj = categorias.first()

    if not categoria_obj:
        messages.error(request, "Categoría no encontrada.")
        return redirect("panel")

    q1 = Partido.objects.filter(categoria=categoria_obj, fase="CUARTOS", numero_fecha="CUARTOS #1").first()
    q2 = Partido.objects.filter(categoria=categoria_obj, fase="CUARTOS", numero_fecha="CUARTOS #2").first()
    q3 = Partido.objects.filter(categoria=categoria_obj, fase="CUARTOS", numero_fecha="CUARTOS #3").first()
    q4 = Partido.objects.filter(categoria=categoria_obj, fase="CUARTOS", numero_fecha="CUARTOS #4").first()

    if not all([q1, q2, q3, q4]):
        messages.error(request, "Primero debes generar los cuartos de final.")
        return redirect("panel")

    g1 = ganador_partido(q1)
    g2 = ganador_partido(q2)
    g3 = ganador_partido(q3)
    g4 = ganador_partido(q4)

    if not all([g1, g2, g3, g4]):
        messages.error(request, "Todos los cuartos deben estar finalizados para generar semifinales.")
        return redirect("panel")

    crear_o_actualizar_partido_final(categoria_obj, "SEMIFINAL", "SEMIFINAL #1", g1, g4)
    crear_o_actualizar_partido_final(categoria_obj, "SEMIFINAL", "SEMIFINAL #2", g2, g3)

    messages.success(request, f"Semifinales generadas correctamente para {categoria}.")
    return redirect("panel")


@login_required
@user_passes_test(es_editor_torneo)
def generar_final(request, categoria):
    torneo = torneo_actual(request)
    categorias = Categoria.objects.filter(nombre=categoria)
    if torneo:
        categorias = categorias.filter(torneo=torneo)
    categoria_obj = categorias.first()

    if not categoria_obj:
        messages.error(request, "Categoría no encontrada.")
        return redirect("panel")

    sf1 = Partido.objects.filter(categoria=categoria_obj, fase="SEMIFINAL", numero_fecha="SEMIFINAL #1").first()
    sf2 = Partido.objects.filter(categoria=categoria_obj, fase="SEMIFINAL", numero_fecha="SEMIFINAL #2").first()

    if not all([sf1, sf2]):
        messages.error(request, "Primero debes generar las semifinales.")
        return redirect("panel")

    g1 = ganador_partido(sf1)
    g2 = ganador_partido(sf2)

    if not all([g1, g2]):
        messages.error(request, "Las semifinales deben estar finalizadas para generar la final.")
        return redirect("panel")

    crear_o_actualizar_partido_final(categoria_obj, "FINAL", "FINAL", g1, g2)

    messages.success(request, f"Final generada correctamente para {categoria}.")
    return redirect("panel")

def perdedor_partido(partido):
    if partido.estado not in ESTADOS_PARTIDO_CERRADO:
        return None

    gl = partido.goles_local or 0
    gv = partido.goles_visitante or 0

    if gl > gv:
        return partido.equipo_visitante

    if gv > gl:
        return partido.equipo_local

    pl = partido.goles_local_penales or 0
    pv = partido.goles_visitante_penales or 0

    if pl > pv:
        return partido.equipo_visitante

    if pv > pl:
        return partido.equipo_local

    return None


@login_required
@user_passes_test(es_editor_torneo)
def generar_tercer_puesto(request, categoria):
    torneo = torneo_actual(request)
    categorias = Categoria.objects.filter(nombre=categoria)
    if torneo:
        categorias = categorias.filter(torneo=torneo)
    categoria_obj = categorias.first()

    if not categoria_obj:
        messages.error(request, "Categoría no encontrada.")
        return redirect("panel")

    sf1 = Partido.objects.filter(
        categoria=categoria_obj,
        fase="SEMIFINAL",
        numero_fecha="SEMIFINAL #1"
    ).first()

    sf2 = Partido.objects.filter(
        categoria=categoria_obj,
        fase="SEMIFINAL",
        numero_fecha="SEMIFINAL #2"
    ).first()

    if not all([sf1, sf2]):
        messages.error(request, "Primero debes generar las semifinales.")
        return redirect("panel")

    perdedor_1 = perdedor_partido(sf1)
    perdedor_2 = perdedor_partido(sf2)

    if not all([perdedor_1, perdedor_2]):
        messages.error(request, "Las semifinales deben estar finalizadas para generar el tercer puesto.")
        return redirect("panel")

    crear_o_actualizar_partido_final(
        categoria_obj,
        "TERCER_PUESTO",
        "TERCER PUESTO",
        perdedor_1,
        perdedor_2
    )

    messages.success(request, f"Partido por tercer puesto generado correctamente para {categoria}.")
    return redirect("panel")
def construir_partidos_programacion(
    request,
    categoria_obj=None,
    numero_fecha="",
    dia=None,
    incluir_resultados=False,
    fases=None,
    incluir_sugeridos=False,
):
    dias_semana = {
        0: "LUNES",
        1: "MARTES",
        2: "MIÉRCOLES",
        3: "JUEVES",
        4: "VIERNES",
        5: "SÁBADO",
        6: "DOMINGO",
    }
    meses = {
        1: "ENERO",
        2: "FEBRERO",
        3: "MARZO",
        4: "ABRIL",
        5: "MAYO",
        6: "JUNIO",
        7: "JULIO",
        8: "AGOSTO",
        9: "SEPTIEMBRE",
        10: "OCTUBRE",
        11: "NOVIEMBRE",
        12: "DICIEMBRE",
    }

    torneo = torneo_actual(request)
    partidos = Partido.objects.filter(
        fecha__isnull=False,
        hora__isnull=False,
        cancha__isnull=False,
    ).exclude(
        cancha=""
    ).exclude(
        cancha__iexact="Por definir"
    ).exclude(
        hora=time(0, 0)
    ).select_related(
        "categoria",
        "equipo_local",
        "equipo_visitante"
    ).order_by(
        "fecha",
        "hora",
        "cancha",
        "categoria__nombre",
        "grupo",
        "fase"
    )

    if not incluir_sugeridos:
        partidos = partidos.filter(estado_programacion__in=["MANUAL", "OFICIAL"])

    if torneo:
        partidos = partidos.filter(categoria__torneo=torneo)

    if not incluir_resultados:
        # Un partido suspendido que ya tiene una nueva programacion oficial
        # debe volver a publicarse sin perder su estado ni sus incidencias.
        partidos = partidos.filter(estado__in=["PROGRAMADO", "SUSPENDIDO"])

    if categoria_obj:
        partidos = partidos.filter(categoria=categoria_obj)

    if fases:
        partidos = partidos.filter(fase__in=fases)

    if numero_fecha:
        partidos = partidos.filter(numero_fecha__iexact=numero_fecha)

    if dia:
        partidos = partidos.filter(fecha=dia)

    categoria_ids = list(partidos.values_list("categoria_id", flat=True).distinct())
    grupos_por_categoria = defaultdict(set)
    # La etiqueta de grupo depende solo de la programación vigente. Un grupo
    # histórico, sugerido o ya finalizado no debe hacer aparecer "Grupo A" en
    # una categoría cuya programación actual tiene un único grupo.
    for categoria_id, grupo in Partido.objects.filter(
        categoria_id__in=categoria_ids,
        fase="GRUPOS",
        estado__in=["PROGRAMADO", "SUSPENDIDO"],
        estado_programacion__in=["MANUAL", "OFICIAL"],
        fecha__isnull=False,
        hora__isnull=False,
    ).exclude(grupo__isnull=True).exclude(grupo="").values_list("categoria_id", "grupo"):
        grupo_normalizado = str(grupo).strip().upper()
        if grupo_normalizado:
            grupos_por_categoria[categoria_id].add(grupo_normalizado)

    partidos_programacion = []

    for p in partidos:
        escudo_local, escudo_local_default = escudo_descarga(request, p.equipo_local)
        escudo_visitante, escudo_visitante_default = escudo_descarga(request, p.equipo_visitante)
        dia_semana = ""

        if p.fecha:
            dia_semana = dias_semana[p.fecha.weekday()]

        fase = p.fase or "GRUPOS"
        fecha_corta = ""

        if p.fecha:
            fecha_corta = f"{dia_semana} {p.fecha.day} {meses[p.fecha.month]}"

        hora_12 = ""

        if p.hora:
            hora = p.hora.hour
            periodo = "AM" if hora < 12 else "PM"
            hora_12 = hora % 12 or 12
            minuto = f":{p.hora.minute:02d}"
            hora_12 = f"{hora_12}{minuto} {periodo}"

        categoria_nombre = p.categoria.nombre if p.categoria else ""
        categoria_normalizada = limpiar_nombre(categoria_nombre)
        color_categoria = "#f1db19"
        color_texto_categoria = "#111827"

        if "PLUS_50" in categoria_normalizada:
            color_categoria = "#075985"
            color_texto_categoria = "#ffffff"
        elif "INTERBARRIOS" in categoria_normalizada:
            color_categoria = "#166534"
            color_texto_categoria = "#ffffff"
        elif "SENIOR" in categoria_normalizada:
            color_categoria = "#f1db19"
            color_texto_categoria = "#111827"

        destinos_cuartos = {
            "CUARTOS #1": "GANADOR LLAVE 1 vs GANADOR LLAVE 4 · SEMIFINAL 1",
            "CUARTOS #4": "GANADOR LLAVE 4 vs GANADOR LLAVE 1 · SEMIFINAL 1",
            "CUARTOS #2": "GANADOR LLAVE 2 vs GANADOR LLAVE 3 · SEMIFINAL 2",
            "CUARTOS #3": "GANADOR LLAVE 3 vs GANADOR LLAVE 2 · SEMIFINAL 2",
        }
        destino_eliminatoria = ""
        if fase == "CUARTOS":
            destino_eliminatoria = destinos_cuartos.get((p.numero_fecha or "").upper(), "")

        ganador = ganador_partido(p)
        penales_local = p.goles_local_penales or 0
        penales_visitante = p.goles_visitante_penales or 0
        tiene_penales = (
            p.estado in ESTADOS_PARTIDO_CERRADO
            and (p.goles_local or 0) == (p.goles_visitante or 0)
            and penales_local != penales_visitante
        )

        partidos_programacion.append({
            "categoria": categoria_nombre,
            "color_categoria": color_categoria,
            "color_texto_categoria": color_texto_categoria,
            "bloque": f"{fecha_corta} / CANCHA {p.cancha}",
            "hora_texto": hora_12,
            "numero_fecha": p.numero_fecha or "",
            "grupo": p.grupo,
            "mostrar_grupo": fase == "GRUPOS" and len(grupos_por_categoria[p.categoria_id]) > 1,
            "fase": fase,
            "destino_eliminatoria": destino_eliminatoria,
            "estado": p.estado,
            "reprogramado": p.estado == "SUSPENDIDO",
            "finalizado": p.estado == "FINALIZADO",
            "marcador_texto": f"{p.goles_local} - {p.goles_visitante}" if p.estado == "FINALIZADO" else "VS",
            "tiene_penales": tiene_penales,
            "penales_texto": f"Penales: {penales_local} - {penales_visitante}" if tiene_penales else "",
            "ganador_local": bool(ganador and ganador.id == p.equipo_local_id),
            "ganador_visitante": bool(ganador and ganador.id == p.equipo_visitante_id),
            "dia_semana": dia_semana,
            "fecha": p.fecha,
            "hora": p.hora,
            "cancha": p.cancha,
            "local": p.equipo_local.nombre if p.equipo_local else "POR DEFINIR",
            "visitante": p.equipo_visitante.nombre if p.equipo_visitante else "POR DEFINIR",
            "escudo_local": escudo_local,
            "escudo_visitante": escudo_visitante,
            "escudo_local_default": escudo_local_default,
            "escudo_visitante_default": escudo_visitante_default,
        })

    return partidos_programacion


def medidas_programacion(cantidad, bloques=0):
    if cantidad <= 4:
        alto = 1920
    else:
        # Las programaciones extensas usan filas agrupadas por día y cancha.
        # La altura crece para que todos los partidos queden en una sola imagen.
        alto = max(1920, 430 + cantidad * 135 + bloques * 65)

    return {
        "ancho": 1080,
        "alto": alto,
        "compacta": cantidad > 4,
        "alto_tarjeta": 0,
        "fuente_detalle": 0,
        "fuente_grupo": 0,
        "fuente_equipo": 0,
        "escudo": 0,
    }


def filtros_descarga_programacion(request):
    torneo = torneo_actual(request)
    categoria_id = (request.GET.get("categoria") or "").strip()
    numero_fecha = (request.GET.get("fecha_fixture") or "").strip()
    dia = fecha_desde_texto(request.GET.get("dia"))
    categoria_obj = None

    if categoria_id:
        categorias = Categoria.objects.filter(id=categoria_id)
        if torneo:
            categorias = categorias.filter(torneo=torneo)
        categoria_obj = categorias.first()

    return torneo, categoria_obj, numero_fecha, dia


def titulo_descarga_programacion(categoria_obj=None, numero_fecha="", dia=None):
    partes = []
    if categoria_obj:
        partes.append(categoria_obj.nombre)
    else:
        partes.append("TODAS LAS CATEGORIAS")
    if numero_fecha:
        partes.append(etiqueta_fecha(numero_fecha).upper())
    if dia:
        partes.append(f"DIA {dia.strftime('%d/%m/%Y')}")
    return " - ".join(partes)


def fechas_presentes_en_programacion(partidos_programacion):
    fechas = []
    for partido in partidos_programacion:
        numero_fecha = str(partido.get("numero_fecha") or "").strip()
        if numero_fecha and numero_fecha not in fechas:
            fechas.append(numero_fecha)
    cuartos_esperados = {"CUARTOS #1", "CUARTOS #2", "CUARTOS #3", "CUARTOS #4"}
    cuartos_presentes = {fecha.upper() for fecha in fechas}
    if cuartos_presentes == cuartos_esperados:
        return "CUARTOS DE FINAL · SEMIFINAL 1: LLAVES 1 Y 4 · SEMIFINAL 2: LLAVES 2 Y 3"
    orden_cuartos = {
        "CUARTOS #1": 1,
        "CUARTOS #4": 2,
        "CUARTOS #2": 3,
        "CUARTOS #3": 4,
    }
    fechas.sort(key=lambda fecha: (orden_cuartos.get(fecha.upper(), 99), fecha.upper()))
    if len(fechas) == 1:
        return fechas[0]
    if len(fechas) > 1:
        etiquetas = [re.sub(r"^fecha\s+", "", etiqueta_fecha(fecha), flags=re.IGNORECASE) for fecha in fechas]
        return f"FECHAS {' Y '.join(etiquetas)}"
    return ""


@login_required
@user_passes_test(puede_descargar_programacion)
def seleccionar_descarga_programacion(request):
    torneo = torneo_actual(request)
    # Los selectores describen el fixture creado, no solamente los encuentros
    # que ya tienen programación oficial completa. Así pueden elegirse la
    # categoría y la jornada antes de asignar hora o cancha.
    partidos = Partido.objects.all()
    if torneo:
        partidos = partidos.filter(categoria__torneo=torneo)

    categorias = Categoria.objects.filter(partido__in=partidos).distinct().order_by("nombre")
    fechas_fixture = sorted(
        partidos.exclude(numero_fecha="").values_list("numero_fecha", flat=True).distinct(),
        key=clave_orden_fecha_fixture,
    )
    dias = partidos.exclude(fecha__isnull=True).values_list("fecha", flat=True).distinct().order_by("fecha")
    grupos_por_categoria = {}
    for categoria in categorias:
        grupos = sorted({
            str(grupo).strip().upper()
            for grupo in partidos.filter(categoria=categoria, fase="GRUPOS")
            .exclude(grupo__isnull=True).exclude(grupo="")
            .values_list("grupo", flat=True)
            if str(grupo).strip()
        })
        if len(grupos) > 1:
            grupos_por_categoria[str(categoria.id)] = grupos

    return render(request, "gestion/descargar_programacion.html", {
        "torneo_seleccionado": torneo,
        "categorias": categorias,
        "fechas_fixture": fechas_fixture,
        "dias": dias,
        "grupos_por_categoria": grupos_por_categoria,
        "volver_url": url_retorno_descarga(request),
    })


@login_required
@user_passes_test(puede_descargar_programacion)
def descargar_programacion_categoria(request, categoria):
    torneo = torneo_actual(request)
    categorias = Categoria.objects.filter(nombre=categoria)
    if torneo:
        categorias = categorias.filter(torneo=torneo)
    categoria_obj = categorias.first()
    numero_fecha = (request.GET.get("fecha_fixture") or "").strip()
    dia = fecha_desde_texto(request.GET.get("dia"))
    solo_fases_finales = request.GET.get("fase_final") == "1"

    if not categoria_obj:
        return HttpResponse("Categoría no encontrada")

    partidos_programacion = construir_partidos_programacion(
        request,
        categoria_obj,
        numero_fecha,
        dia,
        incluir_resultados=solo_fases_finales,
        fases=["CUARTOS", "SEMIFINAL", "FINAL", "TERCER_PUESTO"] if solo_fases_finales else None,
        incluir_sugeridos=solo_fases_finales,
    )

    if not partidos_programacion:
        return respuesta_descarga_sin_partidos(request, "No hay partidos programados con fecha, hora y cancha para esta categoria.")

    logos = logos_torneo(request, torneo)
    cantidad = len(partidos_programacion)
    medidas = medidas_programacion(cantidad, len({p["bloque"] for p in partidos_programacion}))

    contexto_logos = {
        "logo_alcaldia": logos["logo_alcaldia"],
        "logo_torneo": logos["logo_torneo"],
        "logo_imcred": logos["logo_imcred"],
    }

    if solo_fases_finales:
        llaves = {
            "q1": None,
            "q2": None,
            "q3": None,
            "q4": None,
            "s1": None,
            "s2": None,
            "final": None,
            "tercero": None,
        }
        for partido in partidos_programacion:
            numero = str(partido.get("numero_fecha") or "").upper()
            fase = partido.get("fase")
            if fase == "CUARTOS":
                coincidencia = re.search(r"\d+", numero)
                if coincidencia and f"q{coincidencia.group()}" in llaves:
                    llaves[f"q{coincidencia.group()}"] = partido
            elif fase == "SEMIFINAL":
                coincidencia = re.search(r"\d+", numero)
                if coincidencia and f"s{coincidencia.group()}" in llaves:
                    llaves[f"s{coincidencia.group()}"] = partido
            elif fase == "FINAL":
                llaves["final"] = partido
            elif fase == "TERCER_PUESTO":
                llaves["tercero"] = partido

        alto_llaves = 1750 if llaves["tercero"] else 1550
        html = render_to_string("descargas/programacion_llaves.html", {
            "torneo_nombre": torneo.nombre if torneo else "",
            "categoria": categoria_obj.nombre,
            "llaves": llaves,
            "alto": alto_llaves,
            **contexto_logos,
        })
        medidas = {"ancho": 900, "alto": alto_llaves}
    else:
        html = render_to_string("descargas/programacion_categoria.html", {
            "torneo_nombre": torneo.nombre if torneo else "",
            "categoria": titulo_descarga_programacion(categoria_obj, numero_fecha, dia),
            "partidos": partidos_programacion,
            "cantidad_partidos": cantidad,
            "ancho": medidas["ancho"],
            "alto": medidas["alto"],
            "compacta": medidas["compacta"],
            "alto_tarjeta": medidas["alto_tarjeta"],
            "fuente_detalle": medidas["fuente_detalle"],
            "fuente_grupo": medidas["fuente_grupo"],
            "fuente_equipo": medidas["fuente_equipo"],
            "escudo": medidas["escudo"],
            **contexto_logos,
        })

    sufijo_fase = " FASES FINALES" if solo_fases_finales else ""
    nombre = limpiar_nombre(
        f"PROGRAMACION_PARTIDOS_PROGRAMADOS_{titulo_descarga_programacion(categoria_obj, numero_fecha, dia)}{sufijo_fase}.png"
    )
    return crear_imagen_desde_html(html, nombre, medidas["ancho"], medidas["alto"], url_retorno_descarga(request))


@login_required
@user_passes_test(puede_descargar_programacion)
def descargar_programacion_general(request):
    torneo, categoria_obj, numero_fecha, dia = filtros_descarga_programacion(request)
    partidos_programacion = construir_partidos_programacion(request, categoria_obj, numero_fecha, dia)

    if not partidos_programacion:
        return respuesta_descarga_sin_partidos(request, "No hay partidos programados con fecha, hora y cancha asignada.")

    if not numero_fecha:
        numero_fecha = fechas_presentes_en_programacion(partidos_programacion)

    logos = logos_torneo(request, torneo)
    cantidad = len(partidos_programacion)
    medidas = medidas_programacion(cantidad, len({p["bloque"] for p in partidos_programacion}))
    titulo_programacion = titulo_descarga_programacion(categoria_obj, numero_fecha, dia)
    titulo_visible = titulo_programacion.removeprefix("TODAS LAS CATEGORIAS - ") if numero_fecha or dia else "PROGRAMACIÓN GENERAL"
    nombre = limpiar_nombre(f"PROGRAMACION_{titulo_programacion}.png")
    html = render_to_string("descargas/programacion_categoria.html", {
        "torneo_nombre": torneo.nombre if torneo else "",
        "categoria": titulo_visible,
        "mostrar_categoria": not categoria_obj,
        "partidos": partidos_programacion,
        "cantidad_partidos": cantidad,
        "ancho": medidas["ancho"],
        "alto": medidas["alto"],
        "compacta": medidas["compacta"],
        "alto_tarjeta": medidas["alto_tarjeta"],
        "fuente_detalle": medidas["fuente_detalle"],
        "fuente_grupo": medidas["fuente_grupo"],
        "fuente_equipo": medidas["fuente_equipo"],
        "escudo": medidas["escudo"],
        "logo_alcaldia": logos["logo_alcaldia"],
        "logo_torneo": logos["logo_torneo"],
        "logo_imcred": logos["logo_imcred"],
    })

    return crear_imagen_desde_html(html, nombre, medidas["ancho"], medidas["alto"], url_retorno_descarga(request))


@login_required
@user_passes_test(puede_descargar_programacion)
def descargar_fixture_completo(request):
    torneo = torneo_actual(request)
    if not torneo:
        return HttpResponse("Selecciona un torneo para descargar su fixture.", status=400)

    categoria_id = (request.GET.get("categoria") or "").strip()
    categoria_obj = None
    grupo_filtro = (request.GET.get("grupo") or "").strip().upper()
    partidos = Partido.objects.filter(categoria__torneo=torneo).select_related(
        "categoria", "equipo_local", "equipo_visitante",
    )
    if categoria_id:
        categoria_obj = Categoria.objects.filter(id=categoria_id, torneo=torneo).first()
        if not categoria_obj:
            return HttpResponse("Categoría no encontrada.", status=404)
        partidos = partidos.filter(categoria=categoria_obj)
        if grupo_filtro:
            partidos = partidos.filter(grupo__iexact=grupo_filtro)
    elif grupo_filtro:
        return HttpResponse("Selecciona una categoría para descargar un grupo.", status=400)

    orden_fase = Case(
        When(fase="GRUPOS", then=Value(1)),
        When(fase="CUARTOS", then=Value(2)),
        When(fase="SEMIFINAL", then=Value(3)),
        When(fase="TERCER_PUESTO", then=Value(4)),
        When(fase="FINAL", then=Value(5)),
        default=Value(9),
        output_field=IntegerField(),
    )
    partidos = partidos.annotate(orden_fase=orden_fase).order_by(
        "categoria__nombre", "orden_fase", "grupo", "fecha", "hora", "id",
    )

    if not partidos.exists():
        return respuesta_descarga_sin_partidos(request, "No hay partidos creados en el fixture seleccionado.")

    libro = Workbook()
    hoja = libro.active
    hoja.title = "Fixture completo"
    encabezados = [
        "Categoría", "Fase", "Grupo", "Fecha fixture", "Fecha calendario",
        "Hora", "Cancha", "Equipo local", "Equipo visitante", "Estado", "Marcador",
    ]
    hoja.append(encabezados)

    relleno = PatternFill("solid", fgColor="12372A")
    for celda in hoja[1]:
        celda.fill = relleno
        celda.font = Font(color="FFFFFF", bold=True)
        celda.alignment = Alignment(horizontal="center", vertical="center")

    for partido in partidos:
        marcador = ""
        if partido.estado in {"FINALIZADO", "WO", "DECIDIDO_COMITE"}:
            marcador = f"{partido.goles_local} - {partido.goles_visitante}"
            if partido.goles_local_penales or partido.goles_visitante_penales:
                marcador += f" (Penales {partido.goles_local_penales} - {partido.goles_visitante_penales})"
        hora_texto = "Por definir" if partido.hora == time(0, 0) else formatear_hora_12(partido.hora)
        hoja.append([
            partido.categoria.nombre,
            partido.get_fase_display(),
            partido.grupo or "Sin grupo",
            etiqueta_fecha(partido.numero_fecha) or "Sin fecha fixture",
            partido.fecha,
            hora_texto,
            partido.cancha or "Por definir",
            partido.equipo_local.nombre,
            partido.equipo_visitante.nombre,
            partido.get_estado_display(),
            marcador,
        ])

    hoja.freeze_panes = "A2"
    hoja.auto_filter.ref = hoja.dimensions
    hoja.row_dimensions[1].height = 26
    anchos = [20, 18, 14, 20, 18, 14, 22, 28, 28, 18, 24]
    for indice, ancho in enumerate(anchos, start=1):
        hoja.column_dimensions[hoja.cell(row=1, column=indice).column_letter].width = ancho
    for fila in hoja.iter_rows(min_row=2):
        fila[4].number_format = "dd/mm/yyyy"
        for celda in fila:
            celda.alignment = Alignment(vertical="center", wrap_text=True)

    salida = BytesIO()
    libro.save(salida)
    salida.seek(0)
    titulo = categoria_obj.nombre if categoria_obj else "TODAS LAS CATEGORIAS"
    if grupo_filtro:
        titulo = f"{titulo}_GRUPO_{grupo_filtro}"
    nombre = limpiar_nombre(f"FIXTURE_COMPLETO_{torneo.nombre}_{titulo}.xlsx")
    respuesta = HttpResponse(
        salida.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    respuesta["Content-Disposition"] = f'attachment; filename="{nombre}"'
    return respuesta


def construir_fixture_compartible(request, torneo, categoria_obj=None, grupo_filtro=""):
    categorias = Categoria.objects.filter(torneo=torneo).order_by("nombre")
    if categoria_obj:
        categorias = categorias.filter(id=categoria_obj.id)

    resultado = []
    for categoria in categorias:
        partidos_base = Partido.objects.filter(
            categoria=categoria,
            fase="GRUPOS",
        ).exclude(numero_fecha="")
        grupos_categoria = sorted({
            (str(grupo).strip().upper() or "ÚNICO")
            for grupo in partidos_base.values_list("grupo", flat=True)
        })
        mostrar_grupos = len(grupos_categoria) > 1
        partidos = partidos_base
        if grupo_filtro:
            partidos = partidos.filter(grupo__iexact=grupo_filtro)
        partidos = partidos.select_related(
            "equipo_local", "equipo_visitante",
        ).order_by("grupo", "equipo_local__nombre", "equipo_visitante__nombre", "id")

        por_fecha = defaultdict(lambda: defaultdict(list))
        equipos_por_grupo = defaultdict(dict)
        participantes_por_fecha_grupo = defaultdict(set)
        for partido in partidos:
            cerrado = partido.estado in ESTADOS_PARTIDO_CERRADO
            escudo_local, escudo_local_default = escudo_descarga(request, partido.equipo_local)
            escudo_visitante, escudo_visitante_default = escudo_descarga(request, partido.equipo_visitante)
            grupo = partido.grupo or "ÚNICO"
            equipos_por_grupo[grupo][partido.equipo_local_id] = partido.equipo_local.nombre
            equipos_por_grupo[grupo][partido.equipo_visitante_id] = partido.equipo_visitante.nombre
            participantes_por_fecha_grupo[(partido.numero_fecha, grupo)].update(
                (partido.equipo_local_id, partido.equipo_visitante_id)
            )
            por_fecha[partido.numero_fecha][grupo].append({
                "local": partido.equipo_local.nombre,
                "visitante": partido.equipo_visitante.nombre,
                "escudo_local": escudo_local,
                "escudo_visitante": escudo_visitante,
                "escudo_local_default": escudo_local_default,
                "escudo_visitante_default": escudo_visitante_default,
                "centro": f"{partido.goles_local} - {partido.goles_visitante}" if cerrado else "VS",
                "cerrado": cerrado,
                "grupo": grupo,
            })

        fechas = []
        for fecha in sorted(por_fecha, key=clave_orden_fecha_fixture):
            grupos_fecha = []
            for grupo, partidos_grupo in por_fecha[fecha].items():
                participantes = participantes_por_fecha_grupo[(fecha, grupo)]
                descansan = [
                    nombre for equipo_id, nombre in equipos_por_grupo[grupo].items()
                    if equipo_id not in participantes
                ]
                grupos_fecha.append({
                    "nombre": grupo,
                    "partidos": partidos_grupo,
                    "descansan": sorted(descansan, key=str.casefold),
                })
            fechas.append({"nombre": etiqueta_fecha(fecha), "grupos": grupos_fecha})
        if fechas:
            resultado.append({
                "nombre": categoria.nombre,
                "fechas": fechas,
                "mostrar_grupos": mostrar_grupos,
            })
    return resultado


@login_required
@user_passes_test(puede_descargar_programacion)
def descargar_fixture_compartible(request):
    torneo = torneo_actual(request)
    if not torneo:
        return HttpResponse("Selecciona un torneo para descargar su fixture.", status=400)

    categoria_id = (request.GET.get("categoria") or "").strip()
    grupo_filtro = (request.GET.get("grupo") or "").strip().upper()
    categoria_obj = None
    if categoria_id:
        categoria_obj = Categoria.objects.filter(id=categoria_id, torneo=torneo).first()
        if not categoria_obj:
            return HttpResponse("Categoría no encontrada.", status=404)
    if grupo_filtro and not categoria_obj:
        return HttpResponse("Selecciona una categoría para descargar un grupo.", status=400)

    categorias_fixture = construir_fixture_compartible(request, torneo, categoria_obj, grupo_filtro)
    if not categorias_fixture:
        return respuesta_descarga_sin_partidos(request, "No hay partidos de fase 1 creados en el fixture seleccionado.")

    # Con ocho fechas o menos se aprovecha mejor el ancho usando dos tarjetas
    # por fila. Los fixtures más largos conservan tres columnas para no crecer
    # excesivamente hacia abajo.
    total_fechas_maximo = max(len(categoria["fechas"]) for categoria in categorias_fixture)
    columnas = 2 if total_fechas_maximo <= 8 else 3
    filas_bloques = 0
    for categoria in categorias_fixture:
        fechas = categoria["fechas"]
        for indice in range(0, len(fechas), columnas):
            filas_bloques += 130 + max(
                sum(
                    len(grupo["partidos"]) * 82 + 34 + (40 if grupo["descansan"] else 0)
                    for grupo in fecha["grupos"]
                )
                for fecha in fechas[indice:indice + columnas]
            )
    alto = max(900, 260 + filas_bloques + len(categorias_fixture) * 90)
    ancho = 1080
    logos = logos_torneo(request, torneo)
    html = render_to_string("descargas/fixture_compartible.html", {
        "torneo": torneo,
        "categorias_fixture": categorias_fixture,
        "ancho": ancho,
        "columnas": columnas,
        **logos,
    })
    titulo = categoria_obj.nombre if categoria_obj else "TODAS LAS CATEGORIAS"
    if grupo_filtro:
        titulo = f"{titulo}_GRUPO_{grupo_filtro}"
    nombre = limpiar_nombre(f"FIXTURE_POR_FECHAS_{torneo.nombre}_{titulo}.png")
    return crear_imagen_desde_html(html, nombre, ancho, alto, url_retorno_descarga(request))


# ======================================================
# EDITOR MÓVIL PROFESIONAL DE PARTIDOS
# ======================================================

def _jugadores_del_partido(partido):
    jugadores_local = Jugador.objects.filter(
        equipo=partido.equipo_local,
        estado='ACTIVO'
    ).order_by('dorsal', 'nombres')

    jugadores_visitante = Jugador.objects.filter(
        equipo=partido.equipo_visitante,
        estado='ACTIVO'
    ).order_by('dorsal', 'nombres')

    return jugadores_local, jugadores_visitante


def _validar_jugador_equipo(jugador, equipo, partido):
    equipos_validos = [partido.equipo_local_id, partido.equipo_visitante_id]
    return jugador.equipo_id == equipo.id and equipo.id in equipos_validos


def _volver_editor_partido_url(request, partido):
    fallback = (
        reverse("planillero_mis_partidos")
        if es_planillero_asignado(request.user)
        else f"{reverse('panel')}?torneo={partido.categoria.torneo_id}"
    )
    volver_url = (request.POST.get("volver") or request.GET.get("volver") or "").strip()
    if volver_url and url_has_allowed_host_and_scheme(
        volver_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return volver_url
    return fallback


def _url_editor_tab(partido_id, tab, volver_url=""):
    url = reverse('editor_partido_movil', args=[partido_id])
    if volver_url:
        url = f"{url}?volver={quote(volver_url, safe='')}"
    return f"{url}#{tab}"


def _url_editor_partido(request, partido, tab=""):
    volver_url = _volver_editor_partido_url(request, partido)
    if tab:
        return _url_editor_tab(partido.id, tab, volver_url)
    return f"{reverse('editor_partido_movil', args=[partido.id])}?volver={quote(volver_url, safe='')}"


POSICIONES_ALINEACION_DEFAULT = [codigo for codigo, _ in AlineacionPartido.POSICIONES_CANCHA]


def _orden_partido(partido):
    return (
        partido.fecha or date.min,
        partido.hora or time.min,
        partido.id or 0,
    )


def _partidos_equipo_antes(partido, equipo):
    fecha_partido, hora_partido, _ = _orden_partido(partido)
    return Partido.objects.filter(
        categoria=partido.categoria,
        estado__in=ESTADOS_PARTIDO_CERRADO,
        estadisticas_validadas=True,
    ).filter(
        Q(equipo_local=equipo) | Q(equipo_visitante=equipo)
    ).filter(
        Q(fecha__lt=fecha_partido) |
        Q(fecha=fecha_partido, hora__lt=hora_partido) |
        Q(fecha=fecha_partido, hora=hora_partido, id__lt=partido.id)
    ).order_by("fecha", "hora", "id")


def _sanciones_rojas_pendientes_torneo_anterior(partido, equipo, partidos_previos):
    torneo_anterior_id = partido.categoria.torneo.torneo_anterior_sanciones_id
    if not torneo_anterior_id:
        return {}
    jugadores = list(Jugador.objects.filter(equipo=equipo, estado="ACTIVO"))
    por_cedula = {jugador.cedula.strip(): jugador for jugador in jugadores if jugador.cedula.strip()}
    if not por_cedula:
        return {}
    tarjetas = Tarjeta.objects.filter(
        partido__categoria__torneo_id=torneo_anterior_id,
        partido__categoria__nombre__iexact=partido.categoria.nombre,
        partido__estado__in=ESTADOS_PARTIDO_CERRADO,
        partido__estadisticas_validadas=True,
        jugador__cedula__in=por_cedula.keys(),
        tipo="ROJA",
    ).select_related("partido", "jugador", "equipo").order_by("partido__fecha", "partido__hora", "partido_id")
    cumplidos_nuevo = len(partidos_previos)
    sancionados = {}
    for tarjeta in tarjetas:
        origen = tarjeta.partido
        posteriores_origen = Partido.objects.filter(
            categoria=origen.categoria,
            estado__in=ESTADOS_PARTIDO_CERRADO,
            estadisticas_validadas=True,
        ).filter(Q(equipo_local=tarjeta.equipo) | Q(equipo_visitante=tarjeta.equipo)).filter(
            Q(fecha__gt=origen.fecha) |
            Q(fecha=origen.fecha, hora__gt=origen.hora) |
            Q(fecha=origen.fecha, hora=origen.hora, id__gt=origen.id)
        ).count()
        fechas = 1 if tarjeta.origen_roja == "DOBLE_AMARILLA" else 2
        if fechas - posteriores_origen - cumplidos_nuevo <= 0:
            continue
        jugador = por_cedula.get(tarjeta.jugador.cedula.strip())
        if jugador:
            sancionados[jugador.id] = {
                "equipo_id": equipo.id,
                "motivo": "roja pendiente del torneo anterior",
                "partido_origen": origen,
            }
    return sancionados


def _jugadores_sancionados_por_tarjetas(partido):
    sancionados = {}

    for equipo in [partido.equipo_local, partido.equipo_visitante]:
        partidos_previos = list(_partidos_equipo_antes(partido, equipo))
        sancionados.update(_sanciones_rojas_pendientes_torneo_anterior(partido, equipo, partidos_previos))
        if not partidos_previos:
            continue

        ultimo_partido = partidos_previos[-1]
        tarjetas_previas = list(Tarjeta.objects.filter(
            partido__in=partidos_previos,
            equipo=equipo,
        ).select_related("partido", "jugador", "equipo"))
        expulsados_doble_amarilla = {
            (tarjeta.jugador_id, tarjeta.partido_id)
            for tarjeta in tarjetas_previas
            if tarjeta.tipo == "ROJA" and tarjeta.origen_roja == "DOBLE_AMARILLA"
        }

        tarjetas_por_jugador_partido = defaultdict(lambda: {"A": 0, "R": 0, "origenes_roja": []})
        amarillas_por_fase_jugador = defaultdict(set)
        indice_partido = {partido_previo.id: indice for indice, partido_previo in enumerate(partidos_previos)}

        for tarjeta in tarjetas_previas:
            if tarjeta.tipo == "AMARILLA" and (tarjeta.jugador_id, tarjeta.partido_id) in expulsados_doble_amarilla:
                continue
            resumen = tarjetas_por_jugador_partido[(tarjeta.jugador_id, tarjeta.partido_id)]
            if tarjeta.tipo == "AMARILLA":
                resumen["A"] += 1
                fase_acumulacion = "GRUPOS" if (tarjeta.partido.fase or "GRUPOS") == "GRUPOS" else "FINAL"
                amarillas_por_fase_jugador[(tarjeta.jugador_id, fase_acumulacion)].add(tarjeta.partido_id)
            elif tarjeta.tipo == "ROJA":
                resumen["R"] += 1
                resumen["origenes_roja"].append(tarjeta.origen_roja or "DIRECTA")

        jugadores_con_tarjeta = {
            jugador_id
            for jugador_id, _ in tarjetas_por_jugador_partido.keys()
        }

        for jugador_id in jugadores_con_tarjeta:
            tarjetas_ultimo = tarjetas_por_jugador_partido.get(
                (jugador_id, ultimo_partido.id), {"A": 0, "R": 0, "origenes_roja": []}
            )
            motivo = ""
            partido_origen = ultimo_partido

            rojas_jugador = [
                (partido_id, resumen)
                for (jugador_tarjeta_id, partido_id), resumen in tarjetas_por_jugador_partido.items()
                if jugador_tarjeta_id == jugador_id and resumen["R"]
            ]
            rojas_jugador.sort(key=lambda item: indice_partido[item[0]], reverse=True)

            for partido_roja_id, resumen_roja in rojas_jugador:
                origen = resumen_roja["origenes_roja"][-1]
                fechas_sancion = 1 if origen == "DOBLE_AMARILLA" else 2
                partidos_cumplidos = len(partidos_previos) - indice_partido[partido_roja_id] - 1
                if partidos_cumplidos < fechas_sancion:
                    motivo = "doble amarilla" if origen == "DOBLE_AMARILLA" else "roja directa"
                    partido_origen = partidos_previos[indice_partido[partido_roja_id]]
                    break

            if not motivo and tarjetas_ultimo["A"] >= 2:
                motivo = "doble amarilla"
            elif tarjetas_ultimo["A"] > 0:
                fase_actual = "GRUPOS" if (partido.fase or "GRUPOS") == "GRUPOS" else "FINAL"
                fase_ultimo = "GRUPOS" if (ultimo_partido.fase or "GRUPOS") == "GRUPOS" else "FINAL"
                if fase_actual == fase_ultimo:
                    amarillas = len(amarillas_por_fase_jugador[(jugador_id, fase_actual)])
                    if amarillas and amarillas % 3 == 0:
                        motivo = "3 amarillas en grupos" if fase_actual == "GRUPOS" else "3 amarillas en fase final"

            if motivo:
                sancionados[jugador_id] = {
                    "equipo_id": equipo.id,
                    "motivo": motivo,
                    "partido_origen": partido_origen,
                }

    return sancionados


def _sincronizar_no_disponibles_por_tarjetas(partido):
    if partido.estado in ESTADOS_PARTIDO_CERRADO:
        return {}

    sancionados = _jugadores_sancionados_por_tarjetas(partido)
    if not sancionados:
        return {}

    alineaciones = AlineacionPartido.objects.filter(
        partido=partido,
        jugador_id__in=sancionados.keys(),
    )
    alineaciones_por_jugador = {alineacion.jugador_id: alineacion for alineacion in alineaciones}
    nuevas = []

    for jugador_id, data in sancionados.items():
        alineacion = alineaciones_por_jugador.get(jugador_id)
        if alineacion:
            if alineacion.rol != "NO_DISPONIBLE" or alineacion.posicion_cancha:
                alineacion.rol = "NO_DISPONIBLE"
                alineacion.posicion_cancha = ""
                alineacion.equipo_id = data["equipo_id"]
                alineacion.save(update_fields=["rol", "posicion_cancha", "equipo"])
        else:
            nuevas.append(AlineacionPartido(
                partido=partido,
                equipo_id=data["equipo_id"],
                jugador_id=jugador_id,
                rol="NO_DISPONIBLE",
                posicion_cancha="",
            ))

    if nuevas:
        AlineacionPartido.objects.bulk_create(nuevas, ignore_conflicts=True)

    return sancionados


def _marcar_roles_alineacion(jugadores, alineaciones_por_jugador, partido=None):
    for jugador in jugadores:
        alineacion = alineaciones_por_jugador.get(jugador.id)
        jugador.rol_alineacion = alineacion.rol if alineacion else ""
        jugador.posicion_alineacion = alineacion.posicion_cancha if alineacion else ""
        jugador.documento_validado_alineacion = bool(alineacion and alineacion.documento_validado)
        jugador.foto_alineacion = foto_jugador_url(jugador)
        jugador.iniciales_alineacion = iniciales_jugador(jugador)
        fecha_referencia = partido.fecha if partido else date.today()
        jugador.etiqueta_edad = etiqueta_edad_jugador(
            jugador,
            partido.categoria if partido else None,
            fecha_referencia,
        )
        jugador.texto_edad = texto_edad_jugador(
            jugador,
            partido.categoria if partido else None,
            fecha_referencia,
        )
    return jugadores



def asignar_posiciones_titulares_automaticas(seleccionados, indice_rol=1, indice_posicion=2):
    posiciones_usadas = {
        item[indice_posicion]
        for item in seleccionados
        if item[indice_rol] == "TITULAR" and item[indice_posicion]
    }
    posiciones_libres = [
        codigo
        for codigo, _ in AlineacionPartido.POSICIONES_CANCHA
        if codigo not in posiciones_usadas
    ]
    random.shuffle(posiciones_libres)

    nuevos = []
    for item in seleccionados:
        valores = list(item)
        if valores[indice_rol] == "TITULAR" and not valores[indice_posicion] and posiciones_libres:
            valores[indice_posicion] = posiciones_libres.pop(0)
        nuevos.append(tuple(valores))
    return nuevos


def preparar_dorsales_alineacion(request, equipo, jugadores):
    """Conserva el dorsal previo salvo cambio explícito de un titular o suplente."""
    jugadores_editables = {jugador.id for jugador in jugadores}
    jugadores = list(Jugador.objects.filter(equipo=equipo).only("id", "nombres", "dorsal"))
    dorsales_propuestos = {jugador.id: jugador.dorsal for jugador in jugadores}
    seleccionados = {
        int(llave[4:])
        for llave, rol in request.POST.items()
        if llave.startswith("rol_") and llave[4:].isdigit() and rol in {"TITULAR", "SUPLENTE"}
    }
    seleccionados.update(
        int(jugador_id)
        for llave, jugador_id in request.POST.items()
        if llave.startswith("cancha_") and str(jugador_id).isdigit()
    )

    for jugador in jugadores:
        llave = f"dorsal_{jugador.id}"
        if jugador.id not in jugadores_editables or jugador.id not in seleccionados or llave not in request.POST:
            continue
        valor = (request.POST.get(llave) or "").strip()
        if not valor:
            continue
        elif not valor.isdigit() or not 1 <= int(valor) <= 999:
            # Un dorsal antiguo o mal digitado nunca debe impedir guardar la alineación.
            # Se conserva el valor que ya tenía el jugador.
            continue
        else:
            dorsales_propuestos[jugador.id] = int(valor)

    actualizados = []
    for jugador in jugadores:
        nuevo_dorsal = dorsales_propuestos[jugador.id]
        if jugador.dorsal != nuevo_dorsal:
            jugador.dorsal = nuevo_dorsal
            actualizados.append(jugador)
    return actualizados, []


def guardar_dorsales_alineacion(request, equipo, jugadores_actualizados):
    if not jugadores_actualizados:
        return
    Jugador.objects.bulk_update(jugadores_actualizados, ["dorsal"])
    registrar_actividad(
        request,
        "ACTUALIZAR_DORSALES_ALINEACION",
        equipo,
        descripcion=(
            f"Actualizó dorsales desde la alineación de {equipo.nombre}: "
            + ", ".join(
                f"{jugador.nombres} #{jugador.dorsal}" if jugador.dorsal else f"{jugador.nombres} sin dorsal"
                for jugador in jugadores_actualizados
            )
        ),
        datos={
            "equipo_id": equipo.id,
            "jugadores": [
                {"jugador_id": jugador.id, "dorsal": jugador.dorsal}
                for jugador in jugadores_actualizados
            ],
        },
    )

def _registrar_alertas_validacion_alineacion(partido, equipo, user, seleccionados, errores_edad):
    titulares = [int(jugador_id) for jugador_id, rol, _, _ in seleccionados if rol == "TITULAR"]
    documentos_faltantes = [int(jugador_id) for jugador_id, rol, _, documento_ok in seleccionados if rol == "TITULAR" and not documento_ok]

    if not documentos_faltantes and not errores_edad:
        return

    jugadores = {
        jugador.id: jugador
        for jugador in Jugador.objects.filter(id__in=titulares).only("id", "nombres", "cedula", "dorsal")
    }
    faltantes = [jugadores[jugador_id] for jugador_id in documentos_faltantes if jugador_id in jugadores]
    nombres_faltantes = [jugador.nombres for jugador in faltantes]
    partes = []

    if nombres_faltantes:
        partes.append("Titulares sin documento validado: " + ", ".join(nombres_faltantes) + ".")
    if errores_edad:
        partes.append("Reglas de edad: " + " ".join(errores_edad))

    crear_solicitud_validacion(
        "ALINEACION",
        f"Validar alineacion: {equipo.nombre}",
        descripcion=" ".join(partes),
        user=user,
        partido=partido,
        equipo=equipo,
        datos={
            "equipo_id": equipo.id,
            "partido_id": partido.id,
            "titulares": [
                {
                    "jugador_id": jugador_id,
                    "nombre": jugadores[jugador_id].nombres if jugador_id in jugadores else "",
                    "cedula": jugadores[jugador_id].cedula if jugador_id in jugadores else "",
                    "documento_validado": jugador_id not in documentos_faltantes,
                }
                for jugador_id in titulares
            ],
            "documentos_faltantes": documentos_faltantes,
            "errores_edad": errores_edad,
        },
    )


def _ordenar_titulares_cancha(items):
    usadas = {item.posicion for item in items if item.posicion}
    disponibles = [posicion for posicion in POSICIONES_ALINEACION_DEFAULT if posicion not in usadas]
    for item in items:
        if not item.posicion:
            item.posicion = disponibles.pop(0) if disponibles else ""
    return sorted(items, key=lambda item: AlineacionPartido.ORDEN_POSICIONES_CANCHA.get(item.posicion, 99))


def _recalcular_marcador_por_goles(partido):
    goles_local = 0
    goles_visitante = 0

    for gol in Gol.objects.filter(partido=partido).only("equipo_id", "cantidad", "es_autogol"):
        cantidad = max(gol.cantidad or 1, 1)
        if gol.es_autogol:
            if gol.equipo_id == partido.equipo_local_id:
                goles_visitante += cantidad
            elif gol.equipo_id == partido.equipo_visitante_id:
                goles_local += cantidad
        elif gol.equipo_id == partido.equipo_local_id:
            goles_local += cantidad
        elif gol.equipo_id == partido.equipo_visitante_id:
            goles_visitante += cantidad

    partido.goles_local = goles_local
    partido.goles_visitante = goles_visitante
    partido.save(update_fields=["goles_local", "goles_visitante"])


def _minuto_evento_en_vivo(partido):
    if partido.estado != "EN_JUEGO":
        return None

    segundos = partido.segundos_acumulados or 0
    if partido.inicio_en_vivo and not partido.cronometro_pausado:
        segundos += max(int((timezone.now() - partido.inicio_en_vivo).total_seconds()), 0)

    return max(segundos // 60, 1)


def _minuto_evento_solicitado(request, partido):
    minuto_manual = (request.POST.get("minuto") or "").strip()
    if not minuto_manual:
        return _minuto_evento_en_vivo(partido), None
    try:
        minuto = int(minuto_manual)
    except (TypeError, ValueError):
        return None, "El minuto debe ser un numero entre 0 y 300."
    if minuto < 0 or minuto > 300:
        return None, "El minuto debe estar entre 0 y 300."
    return minuto, None


def _clave_orden_evento_resumen(evento):
    creado_en = getattr(evento, "creado_en", None)
    return (
        evento.minuto is not None,
        evento.minuto if evento.minuto is not None else -1,
        creado_en.timestamp() if creado_en else 0,
        evento.orden or 0,
    )


def _grupo_tiempo_evento_resumen(evento):
    minuto = evento.minuto
    if minuto is None:
        return "primero", ""
    if minuto >= 46:
        return "segundo", ""
    return "primero", ""


def _agrupar_eventos_resumen_live(eventos):
    grupos = {
        "segundo": [],
        "primero": [],
    }
    titulos = {
        "segundo": "",
        "primero": "",
    }
    for evento in eventos:
        codigo, _titulo = _grupo_tiempo_evento_resumen(evento)
        grupos[codigo].append(evento)

    resultado = []
    for codigo in ("segundo", "primero"):
        if not grupos[codigo]:
            continue
        resultado.append(SimpleNamespace(
            codigo=codigo,
            titulo=titulos[codigo],
            eventos=grupos[codigo],
            mostrar_descanso=codigo == "primero" and bool(grupos["segundo"]),
        ))
    return resultado


@login_required
def editor_partido_movil(request, partido_id):
    partido = get_object_or_404(
        Partido.objects.select_related('categoria', 'equipo_local', 'equipo_visitante'),
        id=partido_id
    )
    equipo_delegado = equipo_delegado_para_partido(request.user, partido)
    if equipo_delegado:
        if puede_editar_alineacion_delegado(request.user, partido, equipo_delegado):
            return redirect("delegado_alineacion_partido", equipo_id=equipo_delegado.id, partido_id=partido.id)
        _, motivo = ventana_alineacion_delegado(partido, equipo_delegado)
        return HttpResponseForbidden(f"Los delegados solo pueden editar la alineacion de su equipo. {motivo}")
    if not puede_diligenciar_partido(request.user, partido):
        return denegar_partido_no_autorizado()
    sancionados_tarjetas = _sincronizar_no_disponibles_por_tarjetas(partido)

    jugadores_local, jugadores_visitante = _jugadores_del_partido(partido)
    foraneos_bloqueados = foraneos_no_habilitados_fase_final(partido)
    marcar_foraneos_no_habilitados(jugadores_local, foraneos_bloqueados)
    marcar_foraneos_no_habilitados(jugadores_visitante, foraneos_bloqueados)

    goles = Gol.objects.filter(partido=partido).select_related('jugador', 'equipo').order_by('equipo__nombre', 'jugador__nombres')
    tarjetas = Tarjeta.objects.filter(partido=partido).select_related('jugador', 'equipo').order_by('equipo__nombre', 'tipo', 'jugador__nombres')
    tarjetas_cuerpo_tecnico = TarjetaCuerpoTecnico.objects.filter(partido=partido).select_related('equipo').order_by('equipo__nombre', 'cargo', 'creado_en')
    alineaciones = AlineacionPartido.objects.filter(partido=partido).select_related('jugador', 'equipo').order_by('equipo__nombre', 'rol', 'jugador__nombres')
    sustituciones = SustitucionPartido.objects.filter(partido=partido).select_related('equipo', 'jugador_sale', 'jugador_entra').order_by('-minuto', '-creado_en', '-id')
    for equipo_partido in (partido.equipo_local, partido.equipo_visitante):
        actualizar_incidencia_regla_edad(partido, equipo_partido, request=request)
    incidencias_reglas_edad = IncidenciaReglaEdad.objects.filter(partido=partido).select_related(
        "equipo", "sustitucion_inicio", "sustitucion_inicio__jugador_sale", "sustitucion_inicio__jugador_entra",
    ).order_by("-iniciada_en", "-id")
    alineaciones_por_jugador = {alineacion.jugador_id: alineacion for alineacion in alineaciones}
    jugadores_local = _marcar_roles_alineacion(jugadores_local, alineaciones_por_jugador, partido)
    jugadores_visitante = _marcar_roles_alineacion(jugadores_visitante, alineaciones_por_jugador, partido)
    jugadores_en_cancha_local = jugadores_actuales_en_cancha(partido, partido.equipo_local)
    jugadores_en_cancha_visitante = jugadores_actuales_en_cancha(partido, partido.equipo_visitante)
    jugadores_que_salieron = set(
        SustitucionPartido.objects.filter(partido=partido).values_list("jugador_sale_id", flat=True)
    )
    permite_reingresos = categoria_permite_reingresos(partido.categoria)
    canchas_partido = partido.categoria.torneo.lista_canchas()
    if partido.cancha and partido.cancha.casefold() not in {cancha.casefold() for cancha in canchas_partido}:
        canchas_partido.append(partido.cancha)
    for jugador in jugadores_local:
        jugador.en_cancha_actual = jugador.id in jugadores_en_cancha_local
        jugador.puede_entrar_actual = (
            not jugador.en_cancha_actual
            and (permite_reingresos or jugador.id not in jugadores_que_salieron)
        )
    for jugador in jugadores_visitante:
        jugador.en_cancha_actual = jugador.id in jugadores_en_cancha_visitante
        jugador.puede_entrar_actual = (
            not jugador.en_cancha_actual
            and (permite_reingresos or jugador.id not in jugadores_que_salieron)
        )
    volver_url = _volver_editor_partido_url(request, partido)
    cobros_penales = list(
        CobroPenal.objects.filter(partido=partido).select_related("jugador", "equipo").order_by("orden", "id")
    )
    equipo_siguiente_penal = _equipo_turno_tanda(partido, len(cobros_penales))
    cobradores_penal = _cobradores_disponibles_tanda(partido, equipo_siguiente_penal, cobros_penales)
    cobros_equipo_siguiente = sum(1 for cobro in cobros_penales if cobro.equipo_id == equipo_siguiente_penal.id)
    elegibles_penales = {
        partido.equipo_local_id: set(jugadores_en_cancha_local),
        partido.equipo_visitante_id: set(jugadores_en_cancha_visitante),
    }
    jugadores_edicion_penales = {
        partido.equipo_local_id: list(Jugador.objects.filter(
            id__in=elegibles_penales[partido.equipo_local_id], equipo=partido.equipo_local, estado="ACTIVO"
        ).order_by("nombres")),
        partido.equipo_visitante_id: list(Jugador.objects.filter(
            id__in=elegibles_penales[partido.equipo_visitante_id], equipo=partido.equipo_visitante, estado="ACTIVO"
        ).order_by("nombres")),
    }
    for cobro in cobros_penales:
        cobro.cobradores_editables = [
            jugador for jugador in jugadores_edicion_penales.get(cobro.equipo_id, [])
            if _secuencia_cobradores_valida_con_elegibles(
                cobros_penales, elegibles_penales, cobro.id, jugador.id
            )
        ]

    return render(request, 'editor_partido_movil.html', {
        'partido': partido,
        'jugadores_local': jugadores_local,
        'jugadores_visitante': jugadores_visitante,
        'goles': goles,
        'tarjetas': tarjetas,
        'tarjetas_cuerpo_tecnico': tarjetas_cuerpo_tecnico,
        'integrantes_tarjetas_cuerpo_tecnico': integrantes_tarjetas_cuerpo_tecnico(partido),
        'alineaciones': alineaciones,
        'sustituciones': sustituciones,
        'incidencias_reglas_edad': incidencias_reglas_edad,
        'tolerancia_regla_edad_segundos': TOLERANCIA_REGLA_EDAD_SEGUNDOS,
        'segundos_vivos': segundos_vivos_partido(partido),
        'incidencia_reloj_activo': partido.estado == "EN_JUEGO" and not partido.cronometro_pausado and partido.periodo_en_vivo != "ET",
        'estados_partido': (
            Partido.ESTADOS
            if es_editor_torneo(request.user)
            else [(valor, etiqueta) for valor, etiqueta in Partido.ESTADOS if valor in ESTADOS_PLANILLERO_PARTIDO]
        ),
        'fases_partido': Partido.FASES,
        'posiciones_cancha': AlineacionPartido.POSICIONES_CANCHA,
        'reglas_edad_alineacion': reglas_edad_para_frontend(partido.categoria),
        'sancionados_tarjetas': sancionados_tarjetas,
        'foraneos_bloqueados': foraneos_bloqueados,
        'puede_editar_programacion': es_editor_torneo(request.user),
        'canchas_partido': canchas_partido,
        'ajuste_puntos_local_abs': abs(partido.ajuste_puntos_local or 0),
        'ajuste_puntos_visitante_abs': abs(partido.ajuste_puntos_visitante or 0),
        'ajuste_puntos_local_signo': '-' if (partido.ajuste_puntos_local or 0) < 0 else '+',
        'ajuste_puntos_visitante_signo': '-' if (partido.ajuste_puntos_visitante or 0) < 0 else '+',
        'sin_puntos_ambos': partido_quedo_sin_puntos_ambos(partido),
        'editor_volver_url': volver_url,
        'editor_volver_text': "Mis partidos" if es_planillero_asignado(request.user) else "Panel",
        'editor_live_url': f"{reverse('partido_live', args=[partido.id])}?volver={quote(volver_url, safe='')}",
        'es_fase_eliminatoria': partido.fase in FASES_ELIMINATORIAS,
        'puede_iniciar_penales': partido.fase in FASES_ELIMINATORIAS and partido.goles_local == partido.goles_visitante,
        'modo_penales': partido.periodo_en_vivo == "PEN",
        'tanda_penales_activa': partido.periodo_en_vivo == "PEN" and bool(partido.equipo_inicia_penales_id),
        'cobros_penales': cobros_penales,
        'equipo_siguiente_penal': equipo_siguiente_penal,
        'cobradores_penal': cobradores_penal,
        'numero_cobro_equipo_siguiente': cobros_equipo_siguiente + 1,
        'es_muerte_subita': cobros_equipo_siguiente >= 5,
        'tanda_penales_definida': _tanda_penales_definida(partido, cobros_penales),
    })


ACCIONES_EDITOR_SIN_CONEXION = {
    'guardar_info_partido_movil',
    'agregar_gol_movil',
    'agregar_tarjeta_movil',
    'agregar_tarjeta_cuerpo_tecnico_movil',
    'guardar_alineacion_masiva_movil',
    'agregar_alineacion_movil',
    'agregar_sustitucion_movil',
}


class AccionEditorRechazada(Exception):
    pass


@login_required
@require_POST
def sincronizar_accion_editor(request, partido_id):
    """Aplica una anotación una sola vez aunque el celular reintente el envío."""
    partido = get_object_or_404(Partido, id=partido_id)

    try:
        clave = uuid.UUID(request.POST.get('clave', ''))
        usuario_id = int(request.POST.get('usuario_id', ''))
        datos_json = request.POST.get('datos', '')
        datos = json.loads(datos_json)
        destino = request.POST.get('destino', '')
    except (ValueError, TypeError, json.JSONDecodeError):
        return JsonResponse({'error': 'La anotación pendiente tiene datos inválidos.'}, status=400)
    if usuario_id != request.user.id:
        return JsonResponse({'error': 'Esta anotación pertenece a otra cuenta.'}, status=403)
    if not isinstance(datos, list) or len(datos) > 500 or len(datos_json) > 100000:
        return JsonResponse({'error': 'La anotación pendiente es demasiado grande.'}, status=400)
    if not destino.startswith('/') or destino.startswith('//') or '?' in destino or '#' in destino:
        return JsonResponse({'error': 'Destino de anotación inválido.'}, status=400)
    try:
        ruta = resolve(destino)
    except Exception:
        return JsonResponse({'error': 'Destino de anotación desconocido.'}, status=400)
    if ruta.url_name not in ACCIONES_EDITOR_SIN_CONEXION or ruta.kwargs.get('partido_id') != partido.id:
        return JsonResponse({'error': 'Esta acción no admite sincronización automática.'}, status=400)
    if any(not isinstance(item, list) or len(item) != 2 or not all(isinstance(valor, str) for valor in item) for item in datos):
        return JsonResponse({'error': 'Campos de anotación inválidos.'}, status=400)
    campos = {nombre: valor for nombre, valor in datos}
    obligatorios = {
        'agregar_gol_movil': ('equipo', 'jugador'),
        'agregar_tarjeta_movil': ('equipo', 'jugador', 'tipo'),
        'agregar_sustitucion_movil': ('equipo', 'jugador_entra', 'jugador_sale', 'dorsal_entra'),
        'agregar_tarjeta_cuerpo_tecnico_movil': ('destinatario', 'tipo'),
    }.get(ruta.url_name, ())
    if any(not campos.get(nombre) for nombre in obligatorios):
        return JsonResponse({'error': 'Faltan datos obligatorios. La anotación permanece pendiente.'}, status=422)

    existente = AccionSinConexionPartido.objects.filter(clave=clave).first()
    if existente:
        if existente.partido_id != partido.id or existente.usuario_id != request.user.id or existente.accion != ruta.url_name:
            return JsonResponse({'error': 'Identificador de anotación en conflicto.'}, status=409)
        return JsonResponse({'guardado': True, 'repetido': True})
    if not puede_diligenciar_partido(request.user, partido):
        return JsonResponse({'error': 'Ya no tienes permiso para editar este partido.'}, status=403)

    try:
        with transaction.atomic():
            AccionSinConexionPartido.objects.create(
                clave=clave, partido=partido, usuario=request.user, accion=ruta.url_name,
            )
            datos_originales = request._post
            try:
                request._post = QueryDict('', mutable=True)
                for nombre, valor in datos:
                    request._post.appendlist(nombre, valor)
                respuesta = ruta.func(request, **ruta.kwargs)
            finally:
                request._post = datos_originales

            mensajes = list(messages.get_messages(request))
            errores = [str(mensaje) for mensaje in mensajes if mensaje.level >= messages.ERROR]
            if errores or not 300 <= respuesta.status_code < 400:
                raise AccionEditorRechazada(errores[0] if errores else 'No se pudo confirmar la anotación.')
    except IntegrityError:
        existente = AccionSinConexionPartido.objects.filter(clave=clave).first()
        if existente and existente.partido_id == partido.id and existente.usuario_id == request.user.id and existente.accion == ruta.url_name:
            return JsonResponse({'guardado': True, 'repetido': True})
        return JsonResponse({'error': 'No se pudo verificar la anotación.'}, status=409)
    except AccionEditorRechazada as error:
        return JsonResponse({'error': str(error)}, status=422)
    return JsonResponse({'guardado': True, 'repetido': False})


@login_required
@require_POST
def guardar_info_partido_movil(request, partido_id):
    partido = get_object_or_404(Partido, id=partido_id)
    if not puede_diligenciar_partido(request.user, partido):
        return denegar_partido_no_autorizado()

    enlace_transmision = (request.POST.get('enlace_transmision') or '').strip()
    if enlace_transmision and not re.match(r'^https?://', enlace_transmision, flags=re.IGNORECASE):
        enlace_transmision = f"https://{enlace_transmision}"
    if enlace_transmision:
        enlace_partes = urlparse(enlace_transmision)
        if enlace_partes.scheme.lower() not in {'http', 'https'} or not enlace_partes.netloc:
            messages.error(request, 'Pega un enlace válido de YouTube, Facebook u otra plataforma.')
            return redirect(_url_editor_partido(request, partido, "resultado"))

    minimo_goles = None if es_editor_torneo(request.user) else 0
    if request.POST.get('_offline_preservar_marcador') != '1':
        partido.goles_local = entero_post(request, 'goles_local', 0, minimo_goles)
        partido.goles_visitante = entero_post(request, 'goles_visitante', 0, minimo_goles)
    estado_solicitado = request.POST.get('estado') or partido.estado
    if partido.estado == "FINALIZADO" and not es_editor_torneo(request.user):
        estado_solicitado = "FINALIZADO"
    if estado_solicitado == "WO" and partido.goles_local == partido.goles_visitante:
        messages.error(request, "Para registrar un W.O. indica un marcador con ganador, por ejemplo 3-0 o 0-3.")
        return redirect(_url_editor_partido(request, partido, "resultado"))
    if es_editor_torneo(request.user) or estado_solicitado in ESTADOS_PLANILLERO_PARTIDO:
        partido.estado = estado_solicitado

    if partido.estado == "FINALIZADO" and partido.fase in FASES_ELIMINATORIAS and partido.goles_local == partido.goles_visitante:
        if not _tanda_penales_definida(partido):
            partido.estado = "EN_JUEGO"
            messages.error(request, "El partido eliminatorio esta empatado. Debe definirse mediante tanda de penales antes de finalizar.")

    if partido.estado == "EN_JUEGO" and not partido.inicio_en_vivo:
        partido.inicio_en_vivo = timezone.now()

    partido.goles_local_penales = entero_post(request, 'goles_local_penales', 0, 0)
    partido.goles_visitante_penales = entero_post(request, 'goles_visitante_penales', 0, 0)
    partido.observaciones = request.POST.get('observaciones') or ''
    partido.enlace_transmision = enlace_transmision

    if es_editor_torneo(request.user):
        partido.fecha = request.POST.get('fecha') or partido.fecha
        partido.hora = request.POST.get('hora') or partido.hora
        partido.cancha = request.POST.get('cancha') or ''
        partido.numero_fecha = request.POST.get('numero_fecha') or ''
        partido.grupo = request.POST.get('grupo') or ''
        partido.fase = request.POST.get('fase') or partido.fase
        partido.observacion_comite = request.POST.get('observacion_comite') or ''
        if request.POST.get('sin_puntos_ambos') == '1':
            if not partido.observacion_comite.strip():
                messages.error(request, 'Describe en la observación del comité la decisión que deja sin puntos a ambos equipos.')
                return redirect(_url_editor_partido(request, partido, "penales-comite"))
            partido.ajuste_puntos_local, partido.ajuste_puntos_visitante = ajustes_para_dejar_sin_puntos(
                partido.goles_local,
                partido.goles_visitante,
            )
            partido.estado = "DECIDIDO_COMITE"
        else:
            partido.ajuste_puntos_local = entero_post(request, 'ajuste_puntos_local', 0)
            partido.ajuste_puntos_visitante = entero_post(request, 'ajuste_puntos_visitante', 0)
    if partido.estado == "FINALIZADO":
        if partido.inicio_en_vivo and not partido.cronometro_pausado:
            _pausar_cronometro(partido)
        partido.inicio_en_vivo = None
        partido.cronometro_pausado = True
        partido.periodo_en_vivo = "FIN"
    partido.save()
    _marcar_estadisticas_pendientes(partido, request.user)

    messages.success(request, 'Partido actualizado correctamente.')
    return redirect(_url_editor_partido(request, partido))


@login_required
@require_POST
def agregar_gol_movil(request, partido_id):
    partido = get_object_or_404(Partido, id=partido_id)
    if not puede_diligenciar_partido(request.user, partido):
        return denegar_partido_no_autorizado()
    jugador_id = request.POST.get('jugador')
    equipo_id = request.POST.get('equipo')
    cantidad = request.POST.get('cantidad') or 1
    es_autogol = request.POST.get('es_autogol') == '1'
    es_penal = request.POST.get('es_penal') == '1'
    minuto_evento, error_minuto = _minuto_evento_solicitado(request, partido)
    if error_minuto:
        messages.error(request, error_minuto)
        return redirect(_url_editor_partido(request, partido))
    try:
        cantidad = max(int(cantidad), 1)
    except (TypeError, ValueError):
        cantidad = 1

    if jugador_id and equipo_id:
        jugador = get_object_or_404(Jugador, id=jugador_id)
        equipo = get_object_or_404(Equipo, id=equipo_id)

        if _validar_jugador_equipo(jugador, equipo, partido):
            Gol.objects.create(
                partido=partido,
                jugador=jugador,
                equipo=equipo,
                cantidad=cantidad,
                es_autogol=es_autogol,
                es_penal=es_penal,
                minuto=minuto_evento,
            )
            _recalcular_marcador_por_goles(partido)
            _marcar_estadisticas_pendientes(partido, request.user)
            if es_autogol:
                messages.success(request, 'Autogol agregado correctamente.')
            elif es_penal:
                messages.success(request, 'Gol de penal agregado correctamente.')
            else:
                messages.success(request, 'Gol agregado correctamente.')
        else:
            messages.error(request, 'El jugador no pertenece al equipo seleccionado.')

    return redirect(_url_editor_partido(request, partido))


@login_required
@require_POST
def agregar_tarjeta_movil(request, partido_id):
    partido = get_object_or_404(Partido, id=partido_id)
    if not puede_diligenciar_partido(request.user, partido):
        return denegar_partido_no_autorizado()
    jugador_id = request.POST.get('jugador')
    equipo_id = request.POST.get('equipo')
    tipo = request.POST.get('tipo')
    minuto_evento, error_minuto = _minuto_evento_solicitado(request, partido)
    if error_minuto:
        messages.error(request, error_minuto)
        return redirect(_url_editor_partido(request, partido))

    if jugador_id and equipo_id and tipo:
        jugador = get_object_or_404(Jugador, id=jugador_id)
        equipo = get_object_or_404(Equipo, id=equipo_id)

        if _validar_jugador_equipo(jugador, equipo, partido):
            amarillas_mismo_partido = Tarjeta.objects.filter(
                partido=partido,
                jugador=jugador,
                equipo=equipo,
                tipo="AMARILLA",
            )
            es_expulsion_por_doble_amarilla = (
                tipo in {"AMARILLA", "ROJA"} and amarillas_mismo_partido.exists()
            )

            if es_expulsion_por_doble_amarilla:
                # Se conserva el historial completo: la segunda amarilla es un
                # evento propio y la roja adicional identifica la expulsión.
                if tipo == "AMARILLA":
                    Tarjeta.objects.create(
                        partido=partido,
                        jugador=jugador,
                        equipo=equipo,
                        tipo="AMARILLA",
                        origen_roja="",
                        minuto=minuto_evento,
                    )
                Tarjeta.objects.get_or_create(
                    partido=partido,
                    jugador=jugador,
                    equipo=equipo,
                    tipo="ROJA",
                    defaults={"minuto": minuto_evento, "origen_roja": "DOBLE_AMARILLA"},
                )
                messages.warning(
                    request,
                    "Doble amarilla: se conservaron las dos amarillas y se registró además la roja.",
                )
            else:
                Tarjeta.objects.create(
                    partido=partido,
                    jugador=jugador,
                    equipo=equipo,
                    tipo=tipo,
                    origen_roja="DIRECTA" if tipo == "ROJA" else "",
                    minuto=minuto_evento,
                )
                messages.success(request, 'Tarjeta agregada correctamente.')
            _marcar_estadisticas_pendientes(partido, request.user)
        else:
            messages.error(request, 'El jugador no pertenece al equipo seleccionado.')

    return redirect(_url_editor_partido(request, partido))


@login_required
@require_POST
def agregar_tarjeta_cuerpo_tecnico_movil(request, partido_id):
    partido = get_object_or_404(Partido.objects.select_related(
        "categoria__torneo", "equipo_local", "equipo_visitante",
    ), id=partido_id)
    if not puede_diligenciar_partido(request.user, partido):
        return denegar_partido_no_autorizado()
    minuto, error = _minuto_evento_solicitado(request, partido)
    if error:
        messages.error(request, error)
        return redirect(_url_editor_partido(request, partido))
    tipo = request.POST.get("tipo")
    if tipo not in dict(TarjetaCuerpoTecnico.TIPOS):
        messages.error(request, "Selecciona una tarjeta válida.")
        return redirect(_url_editor_partido(request, partido))
    destinatario = request.POST.get("destinatario", "")
    if destinatario == "OTRO":
        equipo_id = request.POST.get("equipo")
        equipo = next((equipo for equipo in (partido.equipo_local, partido.equipo_visitante)
                       if str(equipo.id) == equipo_id), None)
        nombre = (request.POST.get("nombre") or "").strip()
        cargo_detalle = (request.POST.get("cargo_detalle") or "").strip()
        if not equipo or not nombre or not cargo_detalle or len(nombre) > 150 or len(cargo_detalle) > 80:
            messages.error(request, "Indica un equipo, nombre y cargo válidos del integrante.")
            return redirect(_url_editor_partido(request, partido))
        integrante = {"equipo": equipo, "cargo": "OTRO", "nombre": nombre,
                      "cargo_detalle": cargo_detalle}
    else:
        integrante = next((item for item in integrantes_tarjetas_cuerpo_tecnico(partido)
                          if f"{item['equipo'].id}:{item['cargo']}" == destinatario), None)
        if not integrante:
            messages.error(request, "Selecciona un integrante registrado del cuerpo técnico.")
            return redirect(_url_editor_partido(request, partido))
    TarjetaCuerpoTecnico.objects.create(
        partido=partido, equipo=integrante["equipo"], cargo=integrante["cargo"],
        nombre=integrante["nombre"], cargo_detalle=integrante.get("cargo_detalle", ""),
        tipo=tipo, minuto=minuto,
    )
    _marcar_estadisticas_pendientes(partido, request.user)
    messages.success(request, "Tarjeta del cuerpo técnico registrada.")
    return redirect(_url_editor_partido(request, partido))


@login_required
@require_POST
def agregar_alineacion_movil(request, partido_id):
    partido = get_object_or_404(Partido, id=partido_id)
    if not puede_diligenciar_partido(request.user, partido):
        return denegar_partido_no_autorizado()
    sancionados_tarjetas = _sincronizar_no_disponibles_por_tarjetas(partido)
    jugador_id = request.POST.get('jugador')
    equipo_id = request.POST.get('equipo')
    rol = request.POST.get('rol') or 'TITULAR'
    posicion_cancha = request.POST.get('posicion_cancha') or ''
    posiciones_validas = {codigo for codigo, _ in AlineacionPartido.POSICIONES_CANCHA}
    if posicion_cancha not in posiciones_validas:
        posicion_cancha = ''

    if jugador_id and equipo_id:
        jugador = get_object_or_404(Jugador, id=jugador_id)
        equipo = get_object_or_404(Equipo, id=equipo_id)

        if _validar_jugador_equipo(jugador, equipo, partido):
            bloqueados_foraneos = foraneos_no_habilitados_fase_final(partido, equipo)
            if jugador.id in bloqueados_foraneos and rol != "NO_DISPONIBLE":
                detalle = bloqueados_foraneos[jugador.id]
                messages.error(
                    request,
                    f"El jugador foráneo no está habilitado para fases finales "
                    f"({detalle['jugados']} de {detalle['minimo']} partidos mínimos)."
                )
                return redirect(_url_editor_partido(request, partido, "alineacion"))
            if jugador.id in sancionados_tarjetas and rol != "NO_DISPONIBLE":
                messages.error(request, 'Este jugador esta sancionado por tarjetas y queda como no disponible.')
                return redirect(_url_editor_partido(request, partido, "alineacion"))
            AlineacionPartido.objects.update_or_create(
                partido=partido,
                jugador=jugador,
                defaults={
                    'equipo': equipo,
                    'rol': rol,
                    'posicion_cancha': posicion_cancha if rol == 'TITULAR' else '',
                    'documento_validado': False,
                    'documento_validado_por': None,
                    'documento_validado_en': None,
                }
            )
            _marcar_estadisticas_pendientes(partido, request.user)
            messages.success(request, 'Jugador agregado a la alineación.')
        else:
            messages.error(request, 'El jugador no pertenece al equipo seleccionado.')

    return redirect(_url_editor_partido(request, partido))


@login_required
@require_POST
def guardar_alineacion_masiva_movil(request, partido_id):
    partido = get_object_or_404(Partido, id=partido_id)
    if not puede_diligenciar_partido(request.user, partido):
        return denegar_partido_no_autorizado()
    sancionados_tarjetas = _sincronizar_no_disponibles_por_tarjetas(partido)
    equipo_id = request.POST.get("equipo")
    equipo = get_object_or_404(Equipo, id=equipo_id)

    if equipo.id not in [partido.equipo_local_id, partido.equipo_visitante_id]:
        messages.error(request, "Ese equipo no pertenece al partido.")
        return redirect(_url_editor_partido(request, partido, "alineacion"))

    jugadores_equipo = list(Jugador.objects.filter(equipo=equipo).only("id", "nombres", "dorsal"))
    jugadores_validos = {str(jugador.id) for jugador in jugadores_equipo}
    dorsales_actualizados, errores_dorsales = preparar_dorsales_alineacion(request, equipo, jugadores_equipo)
    if errores_dorsales:
        messages.error(request, " ".join(errores_dorsales))
        return redirect(_url_editor_partido(request, partido, "alineacion"))
    roles_validos = {"TITULAR", "SUPLENTE", "NO_DISPONIBLE"}
    posiciones_validas = {codigo for codigo, _ in AlineacionPartido.POSICIONES_CANCHA}
    sancionados_equipo = {
        str(jugador_id)
        for jugador_id, data in sancionados_tarjetas.items()
        if data["equipo_id"] == equipo.id
    }
    foraneos_bloqueados = foraneos_no_habilitados_fase_final(partido, equipo)
    foraneos_bloqueados_ids = {str(jugador_id) for jugador_id in foraneos_bloqueados}
    posiciones_usadas = set()
    documentos_validados = set(request.POST.getlist("documento_validado"))
    seleccionados = []

    for llave, rol in request.POST.items():
        if not llave.startswith("rol_") or rol not in roles_validos:
            continue

        jugador_id = llave.replace("rol_", "", 1)
        if jugador_id in jugadores_validos:
            posicion = request.POST.get(f"posicion_{jugador_id}") or ""
            if jugador_id in sancionados_equipo:
                rol = "NO_DISPONIBLE"
            if jugador_id in foraneos_bloqueados_ids:
                rol = "NO_DISPONIBLE"
            if rol == "TITULAR":
                if posicion not in posiciones_validas:
                    posicion = ""
                if posicion and posicion in posiciones_usadas:
                    messages.error(request, "No repitas la misma posición en la cancha.")
                    return redirect(_url_editor_partido(request, partido, "alineacion"))
                if posicion:
                    posiciones_usadas.add(posicion)
            else:
                posicion = ""
            documento_validado = rol == "TITULAR" and jugador_id in documentos_validados
            seleccionados.append((jugador_id, rol, posicion, documento_validado))

    seleccionados_ids = {jugador_id for jugador_id, _, _, _ in seleccionados}
    for jugador_id in sancionados_equipo - seleccionados_ids:
        if jugador_id in jugadores_validos:
            seleccionados.append((jugador_id, "NO_DISPONIBLE", "", False))
    seleccionados_ids = {jugador_id for jugador_id, _, _, _ in seleccionados}
    for jugador_id in foraneos_bloqueados_ids - seleccionados_ids:
        if jugador_id in jugadores_validos:
            seleccionados.append((jugador_id, "NO_DISPONIBLE", "", False))

    titulares = [jugador_id for jugador_id, rol, _, _ in seleccionados if rol == "TITULAR"]
    if len(titulares) > 11:
        messages.error(request, "Solo puedes seleccionar 11 titulares por equipo.")
        return redirect(_url_editor_partido(request, partido, "alineacion"))
    errores_edad = validar_reglas_edad_titulares(partido, equipo, titulares)
    seleccionados = asignar_posiciones_titulares_automaticas(seleccionados, indice_rol=1, indice_posicion=2)

    with transaction.atomic():
        guardar_dorsales_alineacion(request, equipo, dorsales_actualizados)
        AlineacionPartido.objects.filter(partido=partido, equipo=equipo).delete()
        ahora_validacion = timezone.now()
        nuevas_alineaciones = [
            AlineacionPartido(
                partido=partido,
                equipo=equipo,
                jugador_id=jugador_id,
                rol=rol,
                posicion_cancha=posicion,
                documento_validado=documento_validado,
                documento_validado_por=request.user if documento_validado else None,
                documento_validado_en=ahora_validacion if documento_validado else None,
            )
            for jugador_id, rol, posicion, documento_validado in seleccionados
        ]
        AlineacionPartido.objects.bulk_create(nuevas_alineaciones)
    _marcar_estadisticas_pendientes(partido, request.user)
    _registrar_alertas_validacion_alineacion(partido, equipo, request.user, seleccionados, errores_edad)

    documentos_faltantes = [jugador_id for jugador_id, rol, _, documento_ok in seleccionados if rol == "TITULAR" and not documento_ok]
    if documentos_faltantes:
        messages.warning(
            request,
            f"Cedulas pendientes por validar en titulares: {len(documentos_faltantes)}. Quedo registro para validacion."
        )

    if sancionados_equipo:
        messages.warning(
            request,
            "Los jugadores sancionados por tarjetas quedaron como no disponibles."
        )
    if foraneos_bloqueados_ids:
        messages.warning(
            request,
            "Los jugadores foráneos que no cumplieron el mínimo quedaron como no disponibles."
        )
    if errores_edad:
        messages.warning(
            request,
            "Advertencia de reglas de edad: " + " ".join(errores_edad)
        )
    messages.success(
        request,
        f"Alineacion de {equipo.nombre} guardada: {len(titulares)} titulares, "
        f"{sum(1 for _, rol, _, _ in seleccionados if rol == 'SUPLENTE')} suplentes."
    )
    return redirect(_url_editor_partido(request, partido, "alineacion"))


@login_required
@require_POST
def agregar_sustitucion_movil(request, partido_id):
    partido = get_object_or_404(Partido, id=partido_id)
    if not puede_diligenciar_partido(request.user, partido):
        return denegar_partido_no_autorizado()
    equipo_id = request.POST.get('equipo')
    jugador_sale_id = request.POST.get('jugador_sale')
    jugador_entra_id = request.POST.get('jugador_entra')
    dorsal_entra = (request.POST.get('dorsal_entra') or '').strip()
    minuto = request.POST.get('minuto') or _minuto_evento_en_vivo(partido)
    observacion = request.POST.get('observacion') or ''

    if equipo_id and jugador_sale_id and jugador_entra_id:
        equipo = get_object_or_404(Equipo, id=equipo_id)
        jugador_sale = get_object_or_404(Jugador, id=jugador_sale_id)
        jugador_entra = get_object_or_404(Jugador, id=jugador_entra_id)

        jugadores_en_cancha = jugadores_actuales_en_cancha(partido, equipo)
        jugadores_validos = (
            _validar_jugador_equipo(jugador_sale, equipo, partido)
            and _validar_jugador_equipo(jugador_entra, equipo, partido)
        )

        if not jugadores_validos:
            messages.error(request, 'Los jugadores deben pertenecer al equipo seleccionado.')
        elif jugador_sale.id == jugador_entra.id:
            messages.error(request, 'El jugador que entra debe ser distinto del jugador que sale.')
        elif jugador_sale.id not in jugadores_en_cancha:
            messages.error(request, f'{jugador_sale.nombres} no puede salir porque no está actualmente en cancha.')
        elif jugador_entra.id in jugadores_en_cancha:
            messages.error(request, f'{jugador_entra.nombres} no puede entrar porque ya está actualmente en cancha.')
        elif dorsal_entra and (not dorsal_entra.isdigit() or not 1 <= int(dorsal_entra) <= 999):
            messages.error(request, 'El dorsal del jugador que entra debe ser un número entre 1 y 999.')
        elif (
            not categoria_permite_reingresos(partido.categoria)
            and SustitucionPartido.objects.filter(
                partido=partido,
                equipo=equipo,
                jugador_sale=jugador_entra,
            ).exists()
        ):
            messages.error(
                request,
                f'{jugador_entra.nombres} no puede volver a ingresar en esta categoría después de haber salido.',
            )
        else:
            with transaction.atomic():
                if dorsal_entra and jugador_entra.dorsal != int(dorsal_entra):
                    jugador_entra.dorsal = int(dorsal_entra)
                    jugador_entra.save(update_fields=['dorsal'])
                sustitucion = SustitucionPartido.objects.create(
                    partido=partido,
                    equipo=equipo,
                    jugador_sale=jugador_sale,
                    jugador_entra=jugador_entra,
                    minuto=minuto,
                    observacion=observacion
                )
                alineacion_entra, creada = AlineacionPartido.objects.get_or_create(
                    partido=partido,
                    jugador=jugador_entra,
                    defaults={
                        "equipo": equipo,
                        "rol": "SUPLENTE",
                        "posicion_cancha": "",
                    },
                )
                if not creada and alineacion_entra.rol == "NO_DISPONIBLE":
                    alineacion_entra.equipo = equipo
                    alineacion_entra.rol = "SUPLENTE"
                    alineacion_entra.posicion_cancha = ""
                    alineacion_entra.save(update_fields=["equipo", "rol", "posicion_cancha"])
                actualizar_incidencia_regla_edad(
                    partido,
                    equipo,
                    request=request,
                    sustitucion=sustitucion,
                    permitir_crear=True,
                )
            _marcar_estadisticas_pendientes(partido, request.user)
            messages.success(request, 'Sustitución agregada correctamente.')

    return redirect(_url_editor_partido(request, partido))


@login_required
@require_POST
def eliminar_gol_movil(request, gol_id):
    gol = get_object_or_404(Gol, id=gol_id)
    partido_id = gol.partido_id
    partido = gol.partido
    if not puede_diligenciar_partido(request.user, partido):
        return denegar_partido_no_autorizado()
    gol.delete()
    _recalcular_marcador_por_goles(partido)
    _marcar_estadisticas_pendientes(partido, request.user)
    messages.success(request, 'Gol eliminado.')
    return redirect(_url_editor_partido(request, partido))


@login_required
@require_POST
def eliminar_tarjeta_movil(request, tarjeta_id):
    tarjeta = get_object_or_404(Tarjeta, id=tarjeta_id)
    partido_id = tarjeta.partido_id
    if not puede_diligenciar_partido(request.user, tarjeta.partido):
        return denegar_partido_no_autorizado()
    tarjeta.delete()
    _marcar_estadisticas_pendientes(tarjeta.partido, request.user)
    messages.success(request, 'Tarjeta eliminada.')
    return redirect(_url_editor_partido(request, tarjeta.partido))


@login_required
@require_POST
def eliminar_tarjeta_cuerpo_tecnico_movil(request, tarjeta_id):
    tarjeta = get_object_or_404(TarjetaCuerpoTecnico.objects.select_related("partido"), id=tarjeta_id)
    if not puede_diligenciar_partido(request.user, tarjeta.partido):
        return denegar_partido_no_autorizado()
    partido = tarjeta.partido
    tarjeta.delete()
    _marcar_estadisticas_pendientes(partido, request.user)
    messages.success(request, "Tarjeta del cuerpo técnico eliminada.")
    return redirect(_url_editor_partido(request, partido))


@login_required
@require_POST
def eliminar_alineacion_movil(request, alineacion_id):
    alineacion = get_object_or_404(AlineacionPartido, id=alineacion_id)
    partido_id = alineacion.partido_id
    if not puede_diligenciar_partido(request.user, alineacion.partido):
        return denegar_partido_no_autorizado()
    alineacion.delete()
    _marcar_estadisticas_pendientes(alineacion.partido, request.user)
    messages.success(request, 'Jugador eliminado de la alineación.')
    return redirect(_url_editor_partido(request, alineacion.partido))


@login_required
@require_POST
def eliminar_sustitucion_movil(request, sustitucion_id):
    sustitucion = get_object_or_404(SustitucionPartido, id=sustitucion_id)
    partido_id = sustitucion.partido_id
    if not puede_diligenciar_partido(request.user, sustitucion.partido):
        return denegar_partido_no_autorizado()
    partido = sustitucion.partido
    equipo = sustitucion.equipo
    sustitucion.delete()
    actualizar_incidencia_regla_edad(partido, equipo, request=request)
    _marcar_estadisticas_pendientes(sustitucion.partido, request.user)
    messages.success(request, 'Sustitución eliminada.')
    return redirect(_url_editor_partido(request, sustitucion.partido))

def lista_equipos(request):
    equipos = Equipo.objects.select_related(
        'categoria'
    ).order_by(
        'categoria__nombre',
        'nombre'
    )

    return render(request, 'equipos/lista_equipos.html', {
        'equipos': equipos
    })


def detalle_equipo(request, equipo_id):
    equipo = get_object_or_404(
        Equipo.objects.select_related('categoria'),
        id=equipo_id
    )

    jugadores = Jugador.objects.filter(
        equipo=equipo
    ).order_by(
        'dorsal',
        'nombres'
    )

    return render(request, 'equipos/detalle_equipo.html', {
        'equipo': equipo,
        'jugadores': jugadores
    })

@login_required
def mis_equipos(request):
    torneo = torneo_actual_delegado(request)
    equipos_qs = equipos_delegado_asignados(request.user, torneo=torneo) if torneo else Equipo.objects.none()
    equipos = list(equipos_qs.order_by('categoria__nombre', 'nombre'))
    ahora = timezone.now()
    for equipo in equipos:
        equipo.acceso_vigente_delegado = equipo.acceso_delegado_vigente()
        equipo.puede_editar_datos_delegado = puede_editar_equipo_delegado(request.user, equipo)
        equipo.puede_cargar_fotos_delegado = puede_cargar_fotos_jugadores_delegado(request.user, equipo)
        if not equipo.acceso_delegado_hasta:
            equipo.estado_acceso_delegado = "Sin fecha de acceso asignada."
        elif equipo.acceso_delegado_hasta < ahora:
            equipo.estado_acceso_delegado = f"Acceso vencido el {timezone.localtime(equipo.acceso_delegado_hasta).strftime('%d/%m/%Y %I:%M %p')}."
        else:
            equipo.estado_acceso_delegado = f"Disponible hasta {timezone.localtime(equipo.acceso_delegado_hasta).strftime('%d/%m/%Y %I:%M %p')}."

    return render(request, 'equipos/mis_equipos.html', {
        'equipos': equipos,
        'torneo_actual': torneo,
    })


@login_required
def delegado_equipo_editar(request, equipo_id):
    equipo = get_object_or_404(equipos_alineacion_delegado_actual(request), id=equipo_id)
    if not puede_editar_equipo_delegado(request.user, equipo):
        if puede_cargar_fotos_jugadores_delegado(request.user, equipo):
            messages.warning(request, "La edicion de datos esta bloqueada. Solo puedes cargar fotos de jugadores.")
            return redirect("delegado_fotos_jugadores", equipo_id=equipo.id)
        messages.warning(request, "La edicion del equipo esta bloqueada. Puedes cargar la alineacion de partidos desde aqui.")
        return redirect("delegado_partidos_equipo", equipo_id=equipo.id)

    form = EquipoDelegadoForm(request.POST or None, request.FILES or None, instance=equipo)
    jugadores = equipo.jugadores.order_by("dorsal", "nombres")

    if request.method == "POST" and form.is_valid():
        equipo = form.save(commit=False)
        aplicar_imagen_cloudinary(
            equipo,
            "escudo",
            request.POST.get("imagen_cloudinary"),
            request.FILES.get("escudo"),
        )
        equipo.save()
        crear_solicitud_validacion(
            "EQUIPO",
            f"Validar cambios del equipo {equipo.nombre}",
            descripcion=f"El delegado actualizo datos generales del equipo {equipo.nombre}.",
            user=request.user,
            equipo=equipo,
            datos={"equipo_id": equipo.id},
        )
        registrar_actividad(
            request,
            "EDITAR_EQUIPO_DELEGADO",
            equipo,
            descripcion=f"El delegado actualizó los datos del equipo {equipo.nombre}.",
            datos={"equipo_id": equipo.id, "escudo_actualizado": bool(request.FILES.get("escudo") or request.POST.get("imagen_cloudinary"))},
        )
        messages.success(request, "Equipo actualizado correctamente.")
        return redirect("delegado_equipo_editar", equipo_id=equipo.id)

    return render(request, "equipos/delegado_equipo_formulario.html", {
        "titulo": f"Editar equipo: {equipo.nombre}",
        "equipo": equipo,
        "form": form,
        "jugadores": jugadores,
        "escudo_actual": escudo_url(equipo),
        "cloudinary_images": listar_imagenes_cloudinary(torneo=equipo.categoria.torneo),
        "cloudinary_label": "Seleccionar escudo existente de Cloudinary",
        "agrupar_cuerpo_tecnico": True,
    })


@login_required
def delegado_fotos_jugadores(request, equipo_id):
    equipo = get_object_or_404(equipos_alineacion_delegado_actual(request), id=equipo_id)
    if not puede_cargar_fotos_jugadores_delegado(request.user, equipo):
        return HttpResponseForbidden("No tienes permiso para cargar fotos de jugadores de este equipo.")

    jugadores = list(equipo.jugadores.order_by("dorsal", "nombres"))
    cuerpo_form = EquipoFotosCuerpoTecnicoDelegadoForm(
        request.POST or None,
        request.FILES or None,
        instance=equipo,
        prefix="cuerpo",
    )

    if request.method == "POST":
        actualizados = 0
        cuerpo_actualizado = False
        if cuerpo_form.is_valid() and cuerpo_form.has_changed():
            cuerpo_form.save()
            cuerpo_actualizado = True
        for jugador in jugadores:
            form = JugadorFotoDelegadoForm(
                request.POST,
                request.FILES,
                instance=jugador,
                prefix=f"jugador_{jugador.id}",
            )
            if form.is_valid() and form.cleaned_data.get("foto"):
                form.save()
                actualizados += 1
        if actualizados or cuerpo_actualizado:
            partes = []
            if cuerpo_actualizado:
                partes.append("fotos del cuerpo técnico")
            if actualizados:
                partes.append(f"{actualizados} foto(s) de jugadores")
            resumen_fotos = " y ".join(partes)
            crear_solicitud_validacion(
                "JUGADOR",
                f"Validar fotos del equipo: {equipo.nombre}",
                descripcion=f"El delegado cargó o actualizó {resumen_fotos} en {equipo.nombre}.",
                user=request.user,
                equipo=equipo,
                datos={"equipo_id": equipo.id, "accion": "FOTOS_EQUIPO", "cantidad": actualizados, "cantidad_jugadores": actualizados, "cuerpo_tecnico": cuerpo_actualizado},
            )
            registrar_actividad(
                request,
                "CARGAR_FOTOS_JUGADORES",
                equipo,
                descripcion=f"El delegado cargó o actualizó {resumen_fotos} de {equipo.nombre}.",
                datos={"equipo_id": equipo.id, "cantidad": actualizados, "cantidad_jugadores": actualizados, "cuerpo_tecnico": cuerpo_actualizado},
            )
            messages.success(request, f"Fotos actualizadas: {resumen_fotos}.")
        else:
            request._actividad_registrada = True
            messages.info(request, "No seleccionaste fotos nuevas para cargar.")
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return JsonResponse({
                "ok": bool(actualizados or cuerpo_actualizado),
                "jugadores_actualizados": actualizados,
                "cuerpo_tecnico_actualizado": cuerpo_actualizado,
            })
        return redirect("delegado_fotos_jugadores", equipo_id=equipo.id)

    filas = [
        {
            "jugador": jugador,
            "form": JugadorFotoDelegadoForm(instance=jugador, prefix=f"jugador_{jugador.id}"),
            "foto_url": foto_jugador_url(jugador),
        }
        for jugador in jugadores
    ]

    def url_archivo(archivo):
        if not archivo:
            return ""
        try:
            return archivo.url
        except Exception:
            return ""

    fotos_cuerpo = [
        {"cargo": "Director técnico", "nombre": equipo.director_tecnico or "No registrado", "foto_url": url_archivo(equipo.foto_director_tecnico), "field": cuerpo_form["foto_director_tecnico"]},
        {"cargo": "Asistente técnico", "nombre": equipo.asistente_tecnico or "No registrado", "foto_url": url_archivo(equipo.foto_asistente_tecnico), "field": cuerpo_form["foto_asistente_tecnico"]},
        {"cargo": "Delegado", "nombre": equipo.delegado or "No registrado", "foto_url": url_archivo(equipo.foto_delegado), "field": cuerpo_form["foto_delegado"]},
        {"cargo": "Admin App", "nombre": equipo.administrador_app or "No registrado", "foto_url": url_archivo(equipo.foto_administrador_app), "field": cuerpo_form["foto_administrador_app"]},
    ]

    return render(request, "equipos/delegado_fotos_jugadores.html", {
        "titulo": f"Fotos del equipo: {equipo.nombre}",
        "equipo": equipo,
        "filas": filas,
        "fotos_cuerpo": fotos_cuerpo,
        "cuerpo_form": cuerpo_form,
    })


@login_required
def delegado_partidos_equipo(request, equipo_id):
    equipo = get_object_or_404(equipos_alineacion_delegado_actual(request), id=equipo_id)

    return render(request, "equipos/delegado_partidos_equipo.html", {
        "equipo": equipo,
        "torneo_actual": equipo.categoria.torneo if equipo.categoria_id else None,
        "partidos_alineacion": partidos_alineacion_para_equipo(equipo),
    })


@login_required
def delegado_alineacion_partido(request, equipo_id, partido_id):
    equipo = get_object_or_404(equipos_alineacion_delegado_actual(request), id=equipo_id)
    partido = get_object_or_404(
        Partido.objects.select_related("categoria", "equipo_local", "equipo_visitante"),
        id=partido_id,
        categoria=equipo.categoria,
    )
    if not partido_pertenece_equipo(partido, equipo):
        return HttpResponseForbidden("Este equipo no pertenece al partido.")
    if not puede_editar_alineacion_delegado(request.user, partido, equipo):
        _, motivo = ventana_alineacion_delegado(partido, equipo)
        return HttpResponseForbidden(f"No puedes editar esta alineacion en este momento. {motivo}")

    sancionados_tarjetas = _sincronizar_no_disponibles_por_tarjetas(partido)
    jugadores = list(Jugador.objects.filter(equipo=equipo, estado="ACTIVO").order_by("dorsal", "nombres"))
    foraneos_bloqueados = foraneos_no_habilitados_fase_final(partido, equipo)
    marcar_foraneos_no_habilitados(jugadores, foraneos_bloqueados)
    alineaciones = AlineacionPartido.objects.filter(partido=partido, equipo=equipo).select_related("jugador")
    alineaciones_por_jugador = {alineacion.jugador_id: alineacion for alineacion in alineaciones}
    jugadores = _marcar_roles_alineacion(jugadores, alineaciones_por_jugador, partido)
    sancionados_equipo = {
        jugador_id: data
        for jugador_id, data in sancionados_tarjetas.items()
        if data["equipo_id"] == equipo.id
    }

    if request.method == "POST":
        accion_envio = request.POST.get("accion") or "guardar_borrador"
        es_definitiva = accion_envio == "enviar_definitiva"
        jugadores_validos = {str(jugador.id) for jugador in jugadores}
        roles_validos = {"TITULAR", "SUPLENTE", "NO_DISPONIBLE"}
        posiciones_validas = {codigo for codigo, _ in AlineacionPartido.POSICIONES_CANCHA}
        posiciones_usadas = set()
        jugadores_en_cancha = {}
        seleccionados = []
        dorsales_actualizados, errores_dorsales = preparar_dorsales_alineacion(request, equipo, jugadores)
        if errores_dorsales:
            messages.error(request, " ".join(errores_dorsales))
            return redirect("delegado_alineacion_partido", equipo_id=equipo.id, partido_id=partido.id)

        for posicion in posiciones_validas:
            jugador_id = request.POST.get(f"cancha_{posicion}") or ""
            if not jugador_id:
                continue
            if jugador_id not in jugadores_validos:
                continue
            if jugador_id in jugadores_en_cancha:
                messages.error(request, "No repitas el mismo jugador en la cancha.")
                return redirect("delegado_alineacion_partido", equipo_id=equipo.id, partido_id=partido.id)
            if int(jugador_id) in sancionados_equipo:
                messages.error(request, "Un jugador sancionado no puede quedar como titular.")
                return redirect("delegado_alineacion_partido", equipo_id=equipo.id, partido_id=partido.id)
            if int(jugador_id) in foraneos_bloqueados:
                messages.error(request, "Un jugador foráneo sin el mínimo exigido no puede quedar como titular.")
                return redirect("delegado_alineacion_partido", equipo_id=equipo.id, partido_id=partido.id)
            jugadores_en_cancha[jugador_id] = posicion
            posiciones_usadas.add(posicion)

        for jugador in jugadores:
            jugador_id = str(jugador.id)
            rol = request.POST.get(f"rol_{jugador_id}") or ""
            if jugador_id in jugadores_en_cancha:
                rol = "TITULAR"
            if rol not in roles_validos:
                continue
            if jugador_id not in jugadores_validos:
                continue
            if jugador.id in sancionados_equipo:
                rol = "NO_DISPONIBLE"
            if jugador.id in foraneos_bloqueados:
                rol = "NO_DISPONIBLE"
            posicion = jugadores_en_cancha.get(jugador_id) or request.POST.get(f"posicion_{jugador_id}") or ""
            if rol == "TITULAR":
                if posicion not in posiciones_validas:
                    posicion = ""
                if posicion and posicion not in jugadores_en_cancha.values() and posicion in posiciones_usadas:
                    messages.error(request, "No repitas la misma posicion en la cancha.")
                    return redirect("delegado_alineacion_partido", equipo_id=equipo.id, partido_id=partido.id)
                if posicion:
                    posiciones_usadas.add(posicion)
            else:
                posicion = ""
            seleccionados.append((jugador.id, rol, posicion))

        seleccionados_ids = {jugador_id for jugador_id, _, _ in seleccionados}
        for jugador_id in sancionados_equipo.keys() - seleccionados_ids:
            seleccionados.append((jugador_id, "NO_DISPONIBLE", ""))
        seleccionados_ids = {jugador_id for jugador_id, _, _ in seleccionados}
        for jugador_id in foraneos_bloqueados.keys() - seleccionados_ids:
            seleccionados.append((jugador_id, "NO_DISPONIBLE", ""))

        titulares = [jugador_id for jugador_id, rol, _ in seleccionados if rol == "TITULAR"]
        if len(titulares) > 11:
            messages.error(request, "Solo puedes seleccionar 11 titulares.")
            return redirect("delegado_alineacion_partido", equipo_id=equipo.id, partido_id=partido.id)

        errores_edad = validar_reglas_edad_titulares(partido, equipo, titulares)
        seleccionados = asignar_posiciones_titulares_automaticas(seleccionados, indice_rol=1, indice_posicion=2)
        with transaction.atomic():
            guardar_dorsales_alineacion(request, equipo, dorsales_actualizados)
            AlineacionPartido.objects.filter(partido=partido, equipo=equipo).delete()
            AlineacionPartido.objects.bulk_create([
                AlineacionPartido(partido=partido, equipo=equipo, jugador_id=jugador_id, rol=rol, posicion_cancha=posicion)
                for jugador_id, rol, posicion in seleccionados
            ])
        _marcar_estadisticas_pendientes(partido, request.user)

        if es_definitiva:
            EntregaAlineacionPartido.objects.get_or_create(
                partido=partido,
                equipo=equipo,
                defaults={"enviada_por": request.user},
            )
            registrar_actividad(
                request,
                "ENVIAR_ALINEACION_DEFINITIVA",
                partido,
                descripcion=f"El delegado envió la alineación definitiva de {equipo.nombre}.",
                datos={"equipo_id": equipo.id, "partido_id": partido.id},
            )
        else:
            registrar_actividad(
                request,
                "GUARDAR_BORRADOR_ALINEACION",
                partido,
                descripcion=f"El delegado guardó un borrador de alineación de {equipo.nombre}.",
                datos={
                    "equipo_id": equipo.id,
                    "partido_id": partido.id,
                    "titulares": len(titulares),
                    "suplentes": sum(1 for _, rol, _ in seleccionados if rol == "SUPLENTE"),
                    "no_disponibles": sum(1 for _, rol, _ in seleccionados if rol == "NO_DISPONIBLE"),
                },
            )

        if sancionados_equipo:
            messages.warning(request, "Los jugadores sancionados quedaron como no disponibles.")
        if foraneos_bloqueados:
            messages.warning(
                request,
                "Los jugadores foráneos que no cumplieron el mínimo quedaron como no disponibles."
            )
        if errores_edad:
            messages.warning(request, "Advertencia de reglas de edad: " + " ".join(errores_edad))
        if es_definitiva:
            messages.success(request, f"Alineación definitiva enviada para {equipo.nombre}.")
            return redirect("delegado_partidos_equipo", equipo_id=equipo.id)
        messages.success(request, f"Borrador de alineación guardado para {equipo.nombre}.")
        return redirect("delegado_alineacion_partido", equipo_id=equipo.id, partido_id=partido.id)

    return render(request, "equipos/delegado_alineacion_partido.html", {
        "equipo": equipo,
        "partido": partido,
        "jugadores": jugadores,
        "posiciones_cancha": AlineacionPartido.POSICIONES_CANCHA,
        "reglas_edad_alineacion": reglas_edad_para_frontend(partido.categoria),
        "sancionados_tarjetas": sancionados_equipo,
        "foraneos_bloqueados": foraneos_bloqueados,
    })


@login_required
def delegado_jugador_nuevo(request, equipo_id):
    equipo = get_object_or_404(equipos_editables_delegado_actual(request), id=equipo_id)
    if not puede_editar_equipo_delegado(request.user, equipo):
        return HttpResponseForbidden("El acceso a este equipo ya no esta vigente.")

    form = JugadorDelegadoForm(
        request.POST or None,
        request.FILES or None,
        permitir_foto=puede_cargar_fotos_jugadores_delegado(request.user, equipo),
    )

    if request.method == "POST" and form.is_valid():
        if equipo.categoria.controlar_reemplazos_jugadores and tercera_fecha_iniciada(equipo):
            messages.error(request, "El equipo ya inició su tercer partido. Solo se admiten ingresos mediante reemplazo por fuerza mayor.")
            return redirect("delegado_equipo_editar", equipo_id=equipo.id)
        jugador = form.save(commit=False)
        jugador.equipo = equipo
        jugador.nombres = jugador.nombres.upper()
        jugador.save()
        crear_solicitud_validacion(
            "JUGADOR",
            f"Validar jugador nuevo: {jugador.nombres}",
            descripcion=f"El delegado agrego a {jugador.nombres} en {equipo.nombre}.",
            user=request.user,
            equipo=equipo,
            jugador=jugador,
            datos={"equipo_id": equipo.id, "jugador_id": jugador.id, "accion": "CREAR"},
        )
        registrar_actividad(
            request,
            "CREAR_JUGADOR_DELEGADO",
            jugador,
            descripcion=f"El delegado agregó a {jugador.nombres} en {equipo.nombre}.",
            datos={"equipo_id": equipo.id, "jugador_id": jugador.id, "foto_cargada": bool(request.FILES.get("foto"))},
        )
        messages.success(request, "Jugador agregado correctamente.")
        return redirect("delegado_equipo_editar", equipo_id=equipo.id)

    return render(request, "equipos/delegado_jugador_formulario.html", {
        "titulo": f"Agregar jugador: {equipo.nombre}",
        "equipo": equipo,
        "form": form,
    })


@login_required
def delegado_jugador_editar(request, jugador_id):
    jugador = get_object_or_404(
        Jugador.objects.select_related("equipo", "equipo__categoria").filter(equipo__in=equipos_editables_delegado_actual(request)),
        id=jugador_id,
    )
    if not puede_editar_equipo_delegado(request.user, jugador.equipo):
        return HttpResponseForbidden("No tienes permiso para editar este jugador.")

    form = JugadorDelegadoForm(
        request.POST or None,
        request.FILES or None,
        instance=jugador,
        permitir_foto=puede_cargar_fotos_jugadores_delegado(request.user, jugador.equipo),
    )

    identidad_original = (jugador.cedula, jugador.fecha_nacimiento)
    if request.method == "POST" and form.is_valid():
        identidad_nueva = (form.cleaned_data.get("cedula"), form.cleaned_data.get("fecha_nacimiento"))
        politica = politica_reemplazo_jugador(jugador)
        if politica["controlada"] and not politica["permitido_normal"] and identidad_nueva != identidad_original:
            messages.error(request, "La identidad está bloqueada. Un administrador debe usar Reemplazar.")
            return redirect("delegado_equipo_editar", equipo_id=jugador.equipo_id)
        jugador = form.save(commit=False)
        jugador.nombres = jugador.nombres.upper()
        jugador.save()
        crear_solicitud_validacion(
            "JUGADOR",
            f"Validar cambios de jugador: {jugador.nombres}",
            descripcion=f"El delegado actualizo datos de {jugador.nombres} en {jugador.equipo.nombre}.",
            user=request.user,
            equipo=jugador.equipo,
            jugador=jugador,
            datos={"equipo_id": jugador.equipo_id, "jugador_id": jugador.id, "accion": "EDITAR"},
        )
        registrar_actividad(
            request,
            "EDITAR_JUGADOR_DELEGADO",
            jugador,
            descripcion=f"El delegado actualizó a {jugador.nombres} en {jugador.equipo.nombre}.",
            datos={"equipo_id": jugador.equipo_id, "jugador_id": jugador.id, "foto_actualizada": bool(request.FILES.get("foto"))},
        )
        messages.success(request, "Jugador actualizado correctamente.")
        return redirect("delegado_equipo_editar", equipo_id=jugador.equipo_id)

    return render(request, "equipos/delegado_jugador_formulario.html", {
        "titulo": f"Editar jugador: {jugador.nombres}",
        "equipo": jugador.equipo,
        "form": form,
        "jugador": jugador,
    })


@login_required
@require_POST
def delegado_jugador_eliminar(request, jugador_id):
    jugador = get_object_or_404(
        Jugador.objects.select_related("equipo", "equipo__categoria").filter(equipo__in=equipos_editables_delegado_actual(request)),
        id=jugador_id,
    )
    equipo_id = jugador.equipo_id
    if not puede_editar_equipo_delegado(request.user, jugador.equipo):
        return HttpResponseForbidden("No tienes permiso para eliminar este jugador.")

    politica = politica_reemplazo_jugador(jugador)
    if politica["controlada"] and not politica["permitido_normal"]:
        messages.error(
            request,
            "Este jugador no puede eliminarse: ya pisó cancha o el equipo inició su tercer partido. "
            "Un administrador debe tramitar el reemplazo por fuerza mayor.",
        )
        return redirect("delegado_equipo_editar", equipo_id=jugador.equipo_id)

    nombre = jugador.nombres
    equipo = jugador.equipo
    crear_solicitud_validacion(
        "JUGADOR",
        f"Validar eliminacion de jugador: {nombre}",
        descripcion=f"El delegado elimino a {nombre} del equipo {equipo.nombre}.",
        user=request.user,
        equipo=equipo,
        datos={"equipo_id": equipo.id, "jugador_id": jugador.id, "accion": "ELIMINAR", "jugador": nombre},
    )
    registrar_actividad(
        request,
        "ELIMINAR_JUGADOR_DELEGADO",
        jugador,
        descripcion=f"El delegado eliminó a {nombre} del equipo {equipo.nombre}.",
        datos={"equipo_id": equipo.id, "jugador_id": jugador.id, "jugador": nombre},
    )
    imagenes = nombres_imagenes_instancias([jugador])
    jugador.delete()
    programar_limpieza_imagenes(imagenes)
    messages.success(request, f"Jugador eliminado: {nombre}.")
    return redirect("delegado_equipo_editar", equipo_id=equipo_id)


@login_required
@user_passes_test(es_editor_torneo)
def crear_jugador_equipo(request, equipo_id):
    equipo = get_object_or_404(
        Equipo,
        id=equipo_id,
        responsable=request.user
    )

    if request.method == 'POST':
        nombres = request.POST.get('nombres')
        dorsal = request.POST.get('dorsal')
        cedula = request.POST.get('cedula')
        fecha_nacimiento = request.POST.get('fecha_nacimiento')
        foto = request.FILES.get('foto')

        Jugador.objects.create(
            equipo=equipo,
            nombres=nombres,
            dorsal=dorsal,
            cedula=cedula,
            fecha_nacimiento=fecha_nacimiento,
            foto=foto
        )

        return redirect('detalle_equipo', equipo_id=equipo.id)

    return render(request, 'equipos/crear_jugador.html', {
        'equipo': equipo
    })


@login_required
@user_passes_test(es_editor_torneo)
def gestion_probar_storage(request):
    def subir_prueba():
        nombre_archivo = f"pruebas/render-test-{datetime.now().strftime('%Y%m%d%H%M%S')}.txt"
        nombre = default_storage.save(nombre_archivo, ContentFile(b"ok"))
        return nombre, default_storage.url(nombre)

    try:
        executor = ThreadPoolExecutor(max_workers=1)
        future = executor.submit(subir_prueba)
        try:
            nombre, url = future.result(timeout=10)
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
    except TimeoutError:
        return HttpResponse(
            "ERROR STORAGE\n\nTimeoutError: Supabase Storage no respondio en 10 segundos desde Render.",
            status=504,
            content_type="text/plain",
        )
    except Exception as exc:
        return HttpResponse(
            f"ERROR STORAGE\n\n{type(exc).__name__}: {exc}",
            status=500,
            content_type="text/plain",
        )

    return HttpResponse(
        f"STORAGE OK\n\nArchivo: {nombre}\nURL: {url}",
        content_type="text/plain",
    )


@login_required
@user_passes_test(es_editor_torneo)
def gestion_panel(request):
    torneo = torneo_actual(request)
    permisos = permisos_torneo_usuario(request.user, torneo)
    puede_editar = bool(permisos and permisos.puede_editar)
    puede_validar = bool(permisos and permisos.puede_validar)
    puede_programar = bool(permisos and permisos.puede_programar)
    puede_descargar_planillas = bool(permisos and getattr(permisos, "puede_descargar_planillas", False))
    organizadores = Organizador.objects.all() if tabla_disponible("torneos_organizador") else None
    categorias = Categoria.objects.all()
    equipos = Equipo.objects.all()
    jugadores = Jugador.objects.all()
    partidos = Partido.objects.all()
    documentos = Documento.objects.all()

    if torneo:
        categorias = categorias.filter(torneo=torneo)
        equipos = equipos.filter(categoria__torneo=torneo)
        jugadores = jugadores.filter(equipo__categoria__torneo=torneo)
        partidos = partidos.filter(categoria__torneo=torneo)
        documentos = documentos.filter(torneo=torneo)

    return render(request, "gestion/panel.html", {
        "torneo_seleccionado": torneo,
        "total_organizadores": organizadores.count() if organizadores is not None else 0,
        "total_categorias": categorias.count(),
        "total_equipos": equipos.count(),
        "total_jugadores": jugadores.count(),
        "total_partidos": partidos.count(),
        "total_documentos": documentos.count(),
        "puede_editar": puede_editar,
        "puede_validar": puede_validar,
        "puede_programar": puede_programar,
        "puede_descargar_planillas": puede_descargar_planillas,
        "puede_cargar_planillas_juego": puede_cargar_planillas_juego(request.user),
        "puede_gestionar_organizadores": puede_gestionar_organizadores(request.user),
    })


def enriquecer_registros_actividad_legacy(registros):
    """Presenta con contexto los antiguos MODIFICAR de goles, tarjetas y sustituciones."""
    registros = list(registros)
    candidatos = []
    partido_ids = set()
    patron = re.compile(r"/partido/(\d+)/agregar-(gol|tarjeta|sustitucion)-movil/")
    for registro in registros:
        if registro.accion != "MODIFICAR":
            continue
        coincidencia = patron.search((registro.datos or {}).get("ruta", ""))
        if coincidencia:
            partido_id = int(coincidencia.group(1))
            partido_ids.add(partido_id)
            candidatos.append((registro, partido_id, coincidencia.group(2)))
    partidos = {
        partido.id: partido
        for partido in Partido.objects.select_related("equipo_local", "equipo_visitante").filter(id__in=partido_ids)
    }
    eventos = {"sustitucion": defaultdict(list), "gol": defaultdict(list), "tarjeta": defaultdict(list)}
    for cambio in SustitucionPartido.objects.select_related(
        "equipo", "jugador_sale", "jugador_entra",
    ).filter(partido_id__in=partido_ids):
        eventos["sustitucion"][cambio.partido_id].append(cambio)
    for gol in Gol.objects.select_related("equipo", "jugador").filter(partido_id__in=partido_ids):
        eventos["gol"][gol.partido_id].append(gol)
    for tarjeta in Tarjeta.objects.select_related("equipo", "jugador").filter(partido_id__in=partido_ids):
        eventos["tarjeta"][tarjeta.partido_id].append(tarjeta)

    for registro, partido_id, tipo_evento in candidatos:
        partido = partidos.get(partido_id)
        if not partido:
            continue
        registro.accion = {
            "sustitucion": "REGISTRAR_SUSTITUCION",
            "gol": "REGISTRAR_GOL",
            "tarjeta": "REGISTRAR_INFRACCION",
        }[tipo_evento]
        datos = dict(registro.datos or {})
        datos.update({
            "partido_id": partido.id,
            "equipo_local": partido.equipo_local.nombre,
            "equipo_visitante": partido.equipo_visitante.nombre,
        })
        cercanos = sorted(
            eventos[tipo_evento].get(partido_id, []),
            key=lambda evento: abs((evento.creado_en - registro.creado_en).total_seconds()),
        )
        evento = cercanos[0] if cercanos and abs((cercanos[0].creado_en - registro.creado_en).total_seconds()) <= 20 else None
        if tipo_evento == "sustitucion" and evento:
            datos.update({
                "equipo_id": evento.equipo_id, "equipo": evento.equipo.nombre,
                "jugador_sale": evento.jugador_sale.nombres,
                "jugador_entra": evento.jugador_entra.nombres,
                "minuto": evento.minuto or "sin minuto",
            })
            registro.descripcion = (
                f"Partido #{partido.id}: {partido.equipo_local.nombre} vs {partido.equipo_visitante.nombre}. "
                f"Registró una sustitución de {evento.equipo.nombre}: salió {evento.jugador_sale.nombres} "
                f"y entró {evento.jugador_entra.nombres}. Minuto: {evento.minuto or 'sin minuto'}."
            )
        elif tipo_evento == "gol" and evento:
            clase = "autogol" if evento.es_autogol else "gol de penal" if evento.es_penal else "gol"
            datos.update({
                "equipo_id": evento.equipo_id, "equipo": evento.equipo.nombre,
                "jugador": evento.jugador.nombres, "minuto": evento.minuto or "sin minuto",
                "cantidad": evento.cantidad or 1,
            })
            registro.descripcion = (
                f"Partido #{partido.id}: {partido.equipo_local.nombre} vs {partido.equipo_visitante.nombre}. "
                f"Registró {clase} para {evento.equipo.nombre}, jugador {evento.jugador.nombres}, "
                f"cantidad {evento.cantidad or 1}. Minuto: {evento.minuto or 'sin minuto'}."
            )
        elif tipo_evento == "tarjeta" and evento:
            datos.update({
                "equipo_id": evento.equipo_id, "equipo": evento.equipo.nombre,
                "jugador": evento.jugador.nombres, "tipo_infraccion": evento.tipo,
                "minuto": evento.minuto or "sin minuto",
            })
            registro.descripcion = (
                f"Partido #{partido.id}: {partido.equipo_local.nombre} vs {partido.equipo_visitante.nombre}. "
                f"Registró infracción {evento.get_tipo_display()} para {evento.equipo.nombre}, "
                f"jugador {evento.jugador.nombres}. Minuto: {evento.minuto or 'sin minuto'}."
            )
        else:
            nombres = {"sustitucion": "una sustitución", "gol": "un gol", "tarjeta": "una tarjeta"}
            registro.descripcion = (
                f"Partido #{partido.id}: {partido.equipo_local.nombre} vs {partido.equipo_visitante.nombre}. "
                f"Registró {nombres[tipo_evento]}; el registro antiguo no conservó el detalle involucrado."
            )
        registro.datos = datos

    pendientes = []
    ids_pendientes = set()
    patron_partido = re.compile(r"/partido/(\d+)/(.*)")
    for registro in registros:
        if registro.accion != "MODIFICAR":
            continue
        ruta = (registro.datos or {}).get("ruta", "")
        coincidencia = patron_partido.search(ruta)
        if coincidencia:
            partido_id = int(coincidencia.group(1))
            ids_pendientes.add(partido_id)
            pendientes.append((registro, partido_id, coincidencia.group(2).strip("/")))
            continue
        eliminacion = re.search(r"/(gol|tarjeta|alineacion|sustitucion)/(\d+)/eliminar-movil/", ruta)
        if eliminacion:
            tipo, objeto_id = eliminacion.groups()
            registro.accion = {
                "gol": "ELIMINAR_GOL", "tarjeta": "ELIMINAR_INFRACCION",
                "alineacion": "ELIMINAR_ALINEACION", "sustitucion": "ELIMINAR_SUSTITUCION",
            }[tipo]
            registro.descripcion = (
                f"Eliminó {tipo} #{objeto_id}. Este registro antiguo no conservó el partido, equipo ni jugador eliminados."
            )
            continue
        correccion_cobro = re.search(r"/partido/cronometro/penales/cobro/(\d+)/modificar/", ruta)
        if correccion_cobro:
            cobro = CobroPenal.objects.select_related(
                "partido__equipo_local", "partido__equipo_visitante", "equipo", "jugador",
            ).filter(id=correccion_cobro.group(1)).first()
            registro.accion = "MODIFICAR_COBRADOR_PENAL"
            if cobro:
                registro.descripcion = (
                    f"Partido #{cobro.partido_id}: {cobro.partido.equipo_local.nombre} vs {cobro.partido.equipo_visitante.nombre}. "
                    f"Corrigió el cobrador del penal #{cobro.orden}: actualmente figura {cobro.jugador.nombres}, "
                    f"equipo {cobro.equipo.nombre}, resultado {'anotó' if cobro.convertido else 'falló'}."
                )
            else:
                registro.descripcion = "Corrigió un cobrador de penal; el registro antiguo ya no conserva el cobro relacionado."

    partidos_pendientes = {
        partido.id: partido
        for partido in Partido.objects.select_related(
            "equipo_local", "equipo_visitante", "equipo_inicia_penales",
        ).filter(id__in=ids_pendientes)
    }
    cobros_por_partido = defaultdict(list)
    for cobro in CobroPenal.objects.select_related("equipo", "jugador").filter(partido_id__in=ids_pendientes):
        cobros_por_partido[cobro.partido_id].append(cobro)
    etiquetas_ruta = {
        "guardar-info-movil": ("ACTUALIZAR_PARTIDO", "Actualizó la información general del partido."),
        "guardar-alineacion-movil": ("GUARDAR_ALINEACION", "Guardó una alineación del partido."),
        "agregar-alineacion-movil": ("AGREGAR_ALINEACION", "Agregó un jugador a la alineación."),
        "cronometro/primer-tiempo": ("INICIAR_PRIMER_TIEMPO", "Inició el primer tiempo."),
        "cronometro/entretiempo": ("MARCAR_ENTRETIEMPO", "Marcó el entretiempo."),
        "cronometro/segundo-tiempo": ("INICIAR_SEGUNDO_TIEMPO", "Inició el segundo tiempo."),
        "cronometro/pausar": ("PAUSAR_CRONOMETRO", "Pausó el cronómetro."),
        "cronometro/reanudar": ("REANUDAR_CRONOMETRO", "Reanudó el cronómetro."),
        "cronometro/suspender": ("SUSPENDER_PARTIDO", "Suspendió el partido."),
        "cronometro/finalizar": ("FINALIZAR_PARTIDO", "Finalizó el partido."),
        "cronometro/penales/preparar": ("PREPARAR_PENALES", "Activó la sección de tanda de penales."),
        "cronometro/penales/iniciar": ("INICIAR_PENALES", "Inició la tanda de penales."),
        "cronometro/penales/cambiar-equipo-inicial": ("CAMBIAR_EQUIPO_INICIAL_PENALES", "Cambió el equipo que cobra primero."),
        "cronometro/penales/cobro": ("REGISTRAR_COBRO_PENAL", "Registró un cobro de la tanda de penales."),
        "cronometro/penales/deshacer": ("DESHACER_COBRO_PENAL", "Deshizo el último cobro de la tanda."),
    }
    for registro, partido_id, operacion in pendientes:
        partido = partidos_pendientes.get(partido_id)
        if not partido:
            continue
        accion, detalle = etiquetas_ruta.get(operacion, (operacion.replace("/", "_").replace("-", "_").upper()[:40], f"Ejecutó {operacion.replace('-', ' ')}."))
        registro.accion = accion
        registro.datos = {
            **dict(registro.datos or {}), "partido_id": partido.id,
            "equipo_local": partido.equipo_local.nombre,
            "equipo_visitante": partido.equipo_visitante.nombre,
        }
        extra = ""
        if operacion == "guardar-info-movil":
            extra = f" Marcador actual: {partido.equipo_local.nombre} {partido.goles_local} - {partido.goles_visitante} {partido.equipo_visitante.nombre}. Estado actual: {partido.get_estado_display()}."
        elif operacion in {"cronometro/penales/iniciar", "cronometro/penales/cambiar-equipo-inicial"}:
            extra = f" Equipo que figura cobrando primero: {partido.equipo_inicia_penales.nombre if partido.equipo_inicia_penales else 'por identificar'}."
        elif operacion == "cronometro/penales/cobro":
            cercanos = sorted(
                cobros_por_partido.get(partido_id, []),
                key=lambda cobro: abs((cobro.creado_en - registro.creado_en).total_seconds()),
            )
            cobro = cercanos[0] if cercanos and abs((cercanos[0].creado_en - registro.creado_en).total_seconds()) <= 20 else None
            if cobro:
                resultado = "anotó" if cobro.convertido else "falló"
                extra = f" Cobro #{cobro.orden}: {cobro.jugador.nombres}, equipo {cobro.equipo.nombre}, {resultado}."
            else:
                extra = " El registro antiguo no conservó el cobrador ni el resultado."
        elif operacion == "cronometro/penales/deshacer":
            extra = " El registro antiguo no conservó el cobro eliminado."
        registro.descripcion = (
            f"Partido #{partido.id}: {partido.equipo_local.nombre} vs {partido.equipo_visitante.nombre}. {detalle}{extra}"
        )
    return registros


@login_required
def gestion_actividad(request):
    es_delegado = equipos_delegado_asignados(request.user).exists()
    if not request.user.is_superuser and not es_delegado:
        return HttpResponseForbidden("La auditoría está disponible únicamente para superusuarios y delegados asignados.")
    if request.GET.get("formato") == "csv" and not request.user.is_superuser:
        return HttpResponseForbidden("La descarga de auditoría está disponible únicamente para superusuarios.")
    if usuario_solo_descarga_planillas(request.user, torneo_actual(request)):
        return denegar_permiso_torneo()
    if not tabla_disponible("torneos_registroactividad"):
        messages.error(request, "La tabla de actividad todavia no esta creada. Ejecuta las migraciones.")
        return redirect("gestion_panel")

    torneo = torneo_actual(request)
    registros = RegistroActividad.objects.select_related("usuario", "torneo").order_by("-creado_en")
    if es_delegado and not request.user.is_superuser:
        torneos_delegado = Torneo.objects.filter(
            categorias__equipos__responsable=request.user,
        ).distinct()
        registros = registros.filter(
            Q(torneo__in=torneos_delegado)
            | Q(usuario=request.user, torneo__isnull=True)
        )
    elif torneo:
        registros = registros.filter(torneo=torneo)

    registros_disponibles = registros

    usuario_id = request.GET.get("usuario", "").strip()
    accion = request.GET.get("accion", "").strip()
    fecha_desde = request.GET.get("desde", "").strip()
    fecha_hasta = request.GET.get("hasta", "").strip()
    busqueda = request.GET.get("q", "").strip()

    if usuario_id:
        registros = registros.filter(usuario_id=usuario_id)

    if accion:
        registros = registros.filter(accion=accion)

    desde = parse_date(fecha_desde) if fecha_desde else None
    hasta = parse_date(fecha_hasta) if fecha_hasta else None
    if desde:
        registros = registros.filter(creado_en__date__gte=desde)
    if hasta:
        registros = registros.filter(creado_en__date__lte=hasta)
    if busqueda:
        registros = registros.filter(
            Q(usuario__username__icontains=busqueda)
            | Q(usuario__first_name__icontains=busqueda)
            | Q(usuario__last_name__icontains=busqueda)
            | Q(descripcion__icontains=busqueda)
            | Q(objeto_repr__icontains=busqueda)
        )

    if request.GET.get("formato") == "csv":
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="auditoria_usuarios.csv"'
        response.write("\ufeff")
        writer = csv.writer(response)
        writer.writerow([
            "Fecha", "Usuario", "Tipo de usuario", "Acción", "Torneo",
            "Descripción", "Objeto", "Ruta", "IP", "Dispositivo",
        ])
        for registro in registros[:10000]:
            writer.writerow([
                timezone.localtime(registro.creado_en).strftime("%Y-%m-%d %H:%M:%S"),
                registro.usuario.username if registro.usuario else "Sistema",
                registro.datos.get("tipo_usuario", ""),
                registro.accion,
                registro.torneo.nombre if registro.torneo else "",
                registro.descripcion,
                registro.objeto_repr,
                registro.datos.get("ruta", ""),
                registro.ip or "",
                registro.user_agent,
            ])
        return response

    acciones = registros_disponibles.order_by("accion").values_list("accion", flat=True).distinct()
    if request.user.is_superuser:
        usuarios = User.objects.filter(actividad_admin__isnull=False).distinct().order_by("username")
    else:
        usuarios = User.objects.filter(actividad_admin__in=registros_disponibles).distinct().order_by("username")
    visitas_publicas = None
    if request.user.is_superuser:
        hoy = timezone.localdate()
        visitas_qs = VisitaPublicaDiaria.objects.all()
        if torneo:
            visitas_qs = visitas_qs.filter(torneo=torneo)
        canales = {
            item["canal"]: item["total"]
            for item in visitas_qs.filter(fecha__gte=hoy - timedelta(days=29))
            .values("canal")
            .annotate(total=Count("id"))
        }
        totales = visitas_qs.aggregate(
            hoy=Count("id", filter=Q(fecha=hoy)),
            ayer=Count("id", filter=Q(fecha=hoy - timedelta(days=1))),
            siete_dias=Count("id", filter=Q(fecha__gte=hoy - timedelta(days=6))),
            treinta_dias=Count("id", filter=Q(fecha__gte=hoy - timedelta(days=29))),
            total_acumulado=Count("id"),
        )
        visitas_publicas = {
            **totales,
            "canales": [
                {"nombre": "Aplicación", "total": canales.get("APK", 0)},
                {"nombre": "Navegador móvil", "total": canales.get("MOVIL", 0)},
                {"nombre": "Computador", "total": canales.get("ESCRITORIO", 0)},
            ],
        }

    registros_pantalla = enriquecer_registros_actividad_legacy(registros[:250])
    return render(request, "gestion/actividad.html", {
        "registros": registros_pantalla,
        "torneo_seleccionado": torneo,
        "usuarios": usuarios,
        "acciones": acciones,
        "usuario_id": usuario_id,
        "accion": accion,
        "fecha_desde": fecha_desde,
        "fecha_hasta": fecha_hasta,
        "busqueda": busqueda,
        "visitas_publicas": visitas_publicas,
        "puede_descargar_auditoria": request.user.is_superuser,
        "es_auditoria_delegado": es_delegado and not request.user.is_superuser,
        "volver_actividad_url": reverse("delegado_mis_equipos") if es_delegado and not request.user.is_superuser else reverse("gestion_panel"),
    })


@login_required
@user_passes_test(es_editor_torneo)
def gestion_validaciones(request):
    if not puede_gestionar_torneo(request, torneo_actual(request), "validar"):
        return denegar_permiso_torneo()
    if not tabla_disponible("torneos_solicitudvalidacion"):
        messages.error(request, "La tabla de validaciones todavia no esta creada. Espera que Render termine de aplicar las migraciones.")
        return redirect("gestion_panel")
    estado = (request.GET.get("estado") or "PENDIENTE").strip().upper()
    if estado not in {"PENDIENTE", "VALIDADO", "RECHAZADO", ""}:
        estado = "PENDIENTE"
    solicitudes = solicitudes_validacion_para_usuario(request.user, estado or None)
    return render(request, "gestion/validaciones.html", {
        "solicitudes": solicitudes[:300],
        "estado": estado,
        "estados": SolicitudValidacion.ESTADOS,
    })


@login_required
@user_passes_test(es_editor_torneo)
@require_POST
def gestion_validacion_resolver(request, solicitud_id):
    if not tabla_disponible("torneos_solicitudvalidacion"):
        messages.error(request, "La tabla de validaciones todavia no esta creada.")
        return redirect("gestion_panel")
    solicitud = get_object_or_404(SolicitudValidacion.objects.select_related("torneo", "partido"), id=solicitud_id)
    if not puede_gestionar_torneo(request, solicitud.torneo, "validar"):
        return denegar_permiso_torneo()

    accion = request.POST.get("accion")
    if accion == "validar":
        solicitud.estado = "VALIDADO"
        if solicitud.tipo == "ESTADISTICAS" and solicitud.partido_id:
            _validar_estadisticas_partido(solicitud.partido, request.user)
    elif accion == "rechazar":
        solicitud.estado = "RECHAZADO"
    else:
        messages.error(request, "Accion no valida.")
        return redirect("gestion_validaciones")

    solicitud.resuelto_por = request.user
    solicitud.resuelto_en = timezone.now()
    solicitud.save(update_fields=["estado", "resuelto_por", "resuelto_en"])
    registrar_actividad(
        request,
        f"VALIDACION_{solicitud.estado}",
        solicitud,
        torneo=solicitud.torneo,
        descripcion=f"{solicitud.get_estado_display()}: {solicitud.titulo}.",
        datos={"solicitud_id": solicitud.id, "tipo": solicitud.tipo},
    )
    messages.success(request, f"Solicitud {solicitud.get_estado_display().lower()}: {solicitud.titulo}.")
    return redirect(request.POST.get("next") or "gestion_validaciones")


@login_required
@user_passes_test(puede_gestionar_organizadores)
def gestion_organizadores(request):
    if not tabla_disponible("torneos_organizador"):
        messages.error(request, "La tabla de organizadores todavia no esta creada. Espera que Render termine de aplicar las migraciones.")
        return redirect("gestion_panel")

    organizadores = Organizador.objects.order_by("nombre")

    return render(request, "gestion/organizadores.html", {
        "organizadores": organizadores,
    })


@login_required
@user_passes_test(puede_gestionar_organizadores)
def gestion_organizador_nuevo(request):
    form = OrganizadorForm(request.POST or None, request.FILES or None)

    if request.method == "POST" and form.is_valid():
        organizador = form.save()
        registrar_actividad(request, "CREAR", organizador, descripcion=f"Creo organizador {organizador.nombre}.")
        messages.success(request, "Organizador creado correctamente.")
        return redirect("gestion_organizadores")

    return render(request, "gestion/formulario.html", {
        "titulo": "Nuevo organizador",
        "form": form,
        "volver_url": "gestion_organizadores",
    })


@login_required
@user_passes_test(puede_gestionar_organizadores)
def gestion_organizador_editar(request, organizador_id):
    organizador = get_object_or_404(Organizador, id=organizador_id)
    form = OrganizadorForm(request.POST or None, request.FILES or None, instance=organizador)

    if request.method == "POST" and form.is_valid():
        organizador = form.save()
        registrar_actividad(request, "EDITAR", organizador, descripcion=f"Actualizo organizador {organizador.nombre}.")
        messages.success(request, "Organizador actualizado correctamente.")
        return redirect("gestion_organizadores")

    return render(request, "gestion/formulario.html", {
        "titulo": f"Editar organizador: {organizador.nombre}",
        "form": form,
        "volver_url": "gestion_organizadores",
    })


@login_required
@user_passes_test(puede_gestionar_organizadores)
def gestion_organizador_admins(request, organizador_id):
    organizador = get_object_or_404(Organizador, id=organizador_id)
    asignaciones = AdminOrganizador.objects.select_related("usuario").filter(organizador=organizador)
    form = AdminOrganizadorForm()
    crear_form = CrearAdminOrganizadorForm()

    if request.method == "POST":
        accion = request.POST.get("accion")
        if accion == "crear_admin":
            crear_form = CrearAdminOrganizadorForm(request.POST)
            if crear_form.is_valid():
                usuario = crear_form.save_user()
                asignacion = AdminOrganizador.objects.create(
                    organizador=organizador,
                    usuario=usuario,
                    puede_editar=crear_form.cleaned_data["puede_editar"],
                    puede_validar=crear_form.cleaned_data["puede_validar"],
                    puede_programar=crear_form.cleaned_data["puede_programar"],
                    puede_descargar_planillas=crear_form.cleaned_data["puede_descargar_planillas"],
                    activo=crear_form.cleaned_data["activo"],
                )
                registrar_actividad(
                    request,
                    "CREAR_ADMIN_ORGANIZADOR",
                    torneo=None,
                    descripcion=f"Creo admin {usuario.username} y lo asigno al organizador {organizador.nombre}.",
                    datos={"organizador": organizador.nombre, "usuario": usuario.username},
                )
                messages.success(request, f"Admin creado y asignado: {usuario.username}.")
                return redirect("gestion_organizador_admins", organizador_id=organizador.id)
        else:
            form = AdminOrganizadorForm(request.POST)
            if form.is_valid():
                asignacion = form.save(commit=False)
                asignacion.organizador = organizador
                existente = AdminOrganizador.objects.filter(organizador=organizador, usuario=asignacion.usuario).first()

                if existente:
                    existente.puede_editar = asignacion.puede_editar
                    existente.puede_validar = asignacion.puede_validar
                    existente.puede_programar = asignacion.puede_programar
                    existente.puede_descargar_planillas = asignacion.puede_descargar_planillas
                    existente.activo = asignacion.activo
                    existente.save()
                    asignacion = existente
                    mensaje = "Admin actualizado correctamente."
                else:
                    asignacion.save()
                    mensaje = "Admin asignado correctamente."

                registrar_actividad(
                    request,
                    "ASIGNAR_ADMIN_ORGANIZADOR",
                    torneo=None,
                    descripcion=f"Asigno admin {asignacion.usuario.username} al organizador {organizador.nombre}.",
                    datos={
                        "organizador": organizador.nombre,
                        "usuario": asignacion.usuario.username,
                        "puede_editar": asignacion.puede_editar,
                        "puede_validar": asignacion.puede_validar,
                        "puede_programar": asignacion.puede_programar,
                        "puede_descargar_planillas": asignacion.puede_descargar_planillas,
                        "activo": asignacion.activo,
                    },
                )
                messages.success(request, mensaje)
                return redirect("gestion_organizador_admins", organizador_id=organizador.id)

    return render(request, "gestion/organizador_admins.html", {
        "organizador": organizador,
        "asignaciones": asignaciones,
        "form": form,
        "crear_form": crear_form,
        "torneos": organizador.torneos.order_by("-fecha_inicio", "nombre"),
    })


@login_required
@user_passes_test(puede_gestionar_organizadores)
@require_POST
def gestion_organizador_admin_eliminar(request, asignacion_id):
    asignacion = get_object_or_404(AdminOrganizador.objects.select_related("organizador", "usuario"), id=asignacion_id)
    organizador = asignacion.organizador
    usuario = asignacion.usuario.username
    registrar_actividad(
        request,
        "QUITAR_ADMIN_ORGANIZADOR",
        torneo=None,
        descripcion=f"Quito admin {usuario} del organizador {organizador.nombre}.",
        datos={"organizador": organizador.nombre, "usuario": usuario},
    )
    asignacion.delete()
    messages.success(request, f"Admin retirado: {usuario}.")
    return redirect("gestion_organizador_admins", organizador_id=organizador.id)


@login_required
@user_passes_test(es_editor_torneo)
def gestion_torneos(request):
    if usuario_solo_descarga_planillas(request.user, torneo_actual(request)):
        return denegar_permiso_torneo()
    torneos = list(torneos_para_usuario(request))
    for torneo in torneos:
        torneo.podios_archivo = podios_torneo(torneo) if torneo.estado == "ARCHIVADO" else []

    return render(request, "gestion/torneos.html", {
        "torneos": torneos,
        "torneo_seleccionado": torneo_actual(request),
    })


@login_required
@user_passes_test(es_superadmin)
def gestion_torneo_nuevo(request):
    form = TorneoForm(request.POST or None, request.FILES or None)

    if request.method == "POST" and form.is_valid():
        torneo = form.save(commit=False)
        aplicar_imagenes_torneo_cloudinary(torneo, request.FILES)
        torneo.save()
        request.session["torneo_id"] = torneo.id
        registrar_actividad(request, "CREAR", torneo, descripcion=f"Creo torneo {torneo.nombre}.")
        messages.success(request, "Torneo creado correctamente.")
        return redirect("gestion_torneos")

    return render(request, "gestion/formulario.html", {
        "titulo": "Nuevo torneo",
        "form": form,
        "volver_url": "gestion_torneos",
    })


@login_required
@user_passes_test(es_editor_torneo)
def gestion_torneo_editar(request, torneo_id):
    torneo = get_object_or_404(torneos_para_usuario(request), id=torneo_id)
    if not puede_gestionar_torneo(request, torneo, "editar"):
        return denegar_permiso_torneo()
    form = TorneoForm(request.POST or None, request.FILES or None, instance=torneo)

    if request.method == "POST" and form.is_valid():
        torneo = form.save(commit=False)
        aplicar_imagenes_torneo_cloudinary(torneo, request.FILES)
        torneo.save()
        request.session["torneo_id"] = torneo.id
        registrar_actividad(request, "EDITAR", torneo, descripcion=f"Actualizo torneo {torneo.nombre}.")
        messages.success(request, "Torneo actualizado correctamente.")
        return redirect("gestion_torneos")

    return render(request, "gestion/formulario.html", {
        "titulo": f"Editar torneo: {torneo.nombre}",
        "form": form,
        "volver_url": "gestion_torneos",
    })


@login_required
@user_passes_test(es_superadmin)
def gestion_torneo_admins(request, torneo_id):
    torneo = get_object_or_404(Torneo, id=torneo_id)
    asignaciones = AdminTorneo.objects.select_related("usuario").filter(torneo=torneo)
    form = AdminTorneoForm(request.POST or None)

    if request.method == "POST" and form.is_valid():
        asignacion = form.save(commit=False)
        asignacion.torneo = torneo
        existente = AdminTorneo.objects.filter(torneo=torneo, usuario=asignacion.usuario).first()

        if existente:
            existente.puede_editar = asignacion.puede_editar
            existente.puede_validar = asignacion.puede_validar
            existente.puede_programar = asignacion.puede_programar
            existente.puede_descargar_planillas = asignacion.puede_descargar_planillas
            existente.activo = asignacion.activo
            existente.save()
            asignacion = existente
            mensaje = "Admin actualizado correctamente."
        else:
            asignacion.save()
            mensaje = "Admin asignado correctamente."

        registrar_actividad(
            request,
            "ASIGNAR_ADMIN",
            torneo,
            descripcion=f"Asigno admin {asignacion.usuario.username} al torneo {torneo.nombre}.",
            datos={
                "usuario": asignacion.usuario.username,
                "puede_editar": asignacion.puede_editar,
                "puede_validar": asignacion.puede_validar,
                "puede_programar": asignacion.puede_programar,
                "puede_descargar_planillas": asignacion.puede_descargar_planillas,
                "activo": asignacion.activo,
            },
        )
        messages.success(request, mensaje)
        return redirect("gestion_torneo_admins", torneo_id=torneo.id)

    return render(request, "gestion/torneo_admins.html", {
        "torneo": torneo,
        "asignaciones": asignaciones,
        "form": form,
    })


@login_required
@user_passes_test(es_superadmin)
@require_POST
def gestion_torneo_admin_eliminar(request, asignacion_id):
    asignacion = get_object_or_404(AdminTorneo.objects.select_related("torneo", "usuario"), id=asignacion_id)
    torneo = asignacion.torneo
    usuario = asignacion.usuario.username
    registrar_actividad(request, "QUITAR_ADMIN", torneo, descripcion=f"Quito admin {usuario} del torneo {torneo.nombre}.")
    asignacion.delete()
    messages.success(request, f"Admin retirado: {usuario}.")
    return redirect("gestion_torneo_admins", torneo_id=torneo.id)


@login_required
@user_passes_test(es_editor_torneo)
@require_POST
def gestion_torneo_activar(request, torneo_id):
    torneo = get_object_or_404(torneos_para_usuario(request), id=torneo_id)
    request.session["torneo_id"] = torneo.id
    messages.success(request, f"Ahora estás gestionando: {torneo.nombre}.")
    return redirect("gestion_torneos")


@login_required
@user_passes_test(es_editor_torneo)
@require_POST
def gestion_torneo_visibilidad(request, torneo_id):
    torneo = get_object_or_404(torneos_para_usuario(request), id=torneo_id)
    if not puede_gestionar_torneo(request, torneo, "editar"):
        return denegar_permiso_torneo()
    torneo.visible_publico = not torneo.visible_publico
    torneo.save(update_fields=["visible_publico"])
    estado = "visible para el público" if torneo.visible_publico else "oculto para el público"
    registrar_actividad(
        request,
        "CAMBIAR_VISIBILIDAD_TORNEO",
        torneo,
        descripcion=f"Marcó el torneo {torneo.nombre} como {estado}.",
    )
    messages.success(request, f"{torneo.nombre}: {estado}.")
    return redirect("gestion_torneos")


@login_required
@user_passes_test(es_editor_torneo)
@require_POST
def gestion_torneo_finalizar(request, torneo_id):
    torneo = get_object_or_404(torneos_para_usuario(request), id=torneo_id)
    if not puede_gestionar_torneo(request, torneo, "editar"):
        return denegar_permiso_torneo()
    if Partido.objects.filter(categoria__torneo=torneo, estado="EN_JUEGO").exists():
        messages.error(request, "No puedes finalizar el torneo mientras haya partidos en vivo.")
        return redirect("gestion_torneos")

    torneo.estado = "FINALIZADO"
    if not torneo.fecha_fin:
        torneo.fecha_fin = timezone.localdate()
    torneo.save(update_fields=["estado", "fecha_fin"])
    registrar_actividad(request, "FINALIZAR_TORNEO", torneo, descripcion=f"Finalizo torneo {torneo.nombre}.")
    messages.success(request, f"Torneo marcado como finalizado: {torneo.nombre}.")
    return redirect("gestion_torneos")


@login_required
@user_passes_test(es_editor_torneo)
@require_POST
def gestion_torneo_archivar(request, torneo_id):
    torneo = get_object_or_404(torneos_para_usuario(request), id=torneo_id)
    if not puede_gestionar_torneo(request, torneo, "editar"):
        return denegar_permiso_torneo()
    if torneo.estado != "FINALIZADO":
        messages.error(request, "Primero debes marcar el torneo como finalizado.")
        return redirect("gestion_torneos")
    podios = podios_torneo(torneo)
    categorias_con_equipos = Categoria.objects.filter(
        torneo=torneo,
        equipos__isnull=False,
    ).distinct()
    categorias_con_podio = {podio.categoria.id for podio in podios}
    categorias_pendientes = [
        categoria.nombre
        for categoria in categorias_con_equipos
        if categoria.id not in categorias_con_podio
    ]
    if not podios:
        messages.error(request, "No se puede archivar: falta una final cerrada que defina campeón y subcampeón.")
        return redirect("gestion_torneos")
    if categorias_pendientes:
        messages.error(
            request,
            "No se puede archivar: falta definir campeón y subcampeón en "
            + ", ".join(categorias_pendientes)
            + ".",
        )
        return redirect("gestion_torneos")

    torneo.estado = "ARCHIVADO"
    torneo.save(update_fields=["estado"])
    if request.session.get("torneo_id") == torneo.id:
        request.session.pop("torneo_id", None)
    registrar_actividad(request, "ARCHIVAR_TORNEO", torneo, descripcion=f"Archivo torneo {torneo.nombre}.")
    messages.success(request, f"Torneo archivado: {torneo.nombre}.")
    return redirect("gestion_torneos")


@login_required
@user_passes_test(es_editor_torneo)
@require_POST
def gestion_torneo_desarchivar(request, torneo_id):
    torneo = get_object_or_404(torneos_para_usuario(request), id=torneo_id)
    if not puede_gestionar_torneo(request, torneo, "editar"):
        return denegar_permiso_torneo()
    torneo.estado = "FINALIZADO"
    torneo.save(update_fields=["estado"])
    registrar_actividad(request, "DESARCHIVAR_TORNEO", torneo, descripcion=f"Desarchivo torneo {torneo.nombre}.")
    messages.success(request, f"Torneo restaurado como finalizado: {torneo.nombre}.")
    return redirect("gestion_torneos")


@login_required
@user_passes_test(es_superadmin)
@require_POST
def gestion_torneo_eliminar(request, torneo_id):
    torneo = get_object_or_404(torneos_para_usuario(request), id=torneo_id)
    nombre = torneo.nombre
    equipos = Equipo.objects.filter(categoria__torneo=torneo).prefetch_related("jugadores")
    instancias_con_imagenes = [torneo]
    for equipo in equipos:
        instancias_con_imagenes.append(equipo)
        instancias_con_imagenes.extend(equipo.jugadores.all())
    imagenes = nombres_imagenes_instancias(instancias_con_imagenes)
    if request.session.get("torneo_id") == torneo.id:
        request.session.pop("torneo_id", None)
    registrar_actividad(request, "ELIMINAR", torneo, descripcion=f"Elimino torneo {nombre}.")
    torneo.delete()
    programar_limpieza_imagenes(imagenes)
    messages.success(request, f"Torneo eliminado: {nombre}.")
    return redirect("gestion_torneos")


@login_required
@user_passes_test(es_editor_torneo)
def gestion_categorias(request):
    torneo = torneo_actual(request)
    if usuario_solo_descarga_planillas(request.user, torneo):
        return denegar_permiso_torneo()
    categorias = Categoria.objects.select_related("torneo").prefetch_related("reglas_edad").order_by("nombre")
    if torneo:
        categorias = categorias.filter(torneo=torneo)

    return render(request, "gestion/categorias.html", {
        "categorias": categorias,
        "torneo_seleccionado": torneo,
    })


@login_required
@user_passes_test(es_editor_torneo)
def gestion_categoria_nueva(request):
    torneo = torneo_actual(request)
    if not puede_gestionar_torneo(request, torneo, "editar"):
        return denegar_permiso_torneo()
    categoria = Categoria(torneo=torneo)
    reglas_iniciales = [
        {"etiqueta": "+40", "edad_minima": 40, "edad_maxima": 44, "minimo_titulares": 0, "maximo_titulares": 4, "orden": 1, "activa": True},
        {"etiqueta": "+45", "edad_minima": 45, "edad_maxima": 49, "minimo_titulares": 4, "orden": 2, "activa": True},
        {"etiqueta": "+50", "edad_minima": 50, "minimo_titulares": 3, "orden": 3, "activa": True},
    ]
    form = CategoriaForm(request.POST or None, instance=categoria)
    reglas_formset = ReglaEdadCategoriaFormSet(
        None,
        instance=categoria,
        prefix="reglas",
        initial=reglas_iniciales,
    )

    if request.method == "POST" and form.is_valid():
        categoria = form.save(commit=False)
        categoria.torneo = torneo
        categoria.save()
        reglas_formset = ReglaEdadCategoriaFormSet(request.POST, instance=categoria, prefix="reglas")
        if not reglas_formset.is_valid():
            categoria.delete()
            return render(request, "gestion/categoria_formulario.html", {
                "titulo": "Nueva categorÃ­a",
                "form": form,
                "reglas_formset": reglas_formset,
                "volver_url": "gestion_categorias",
            })
        reglas_formset.save()
        registrar_actividad(request, "CREAR", categoria, descripcion=f"Creo categoria {categoria.nombre}.")
        messages.success(request, "Categoría creada correctamente.")
        return redirect("gestion_categorias")

    return render(request, "gestion/categoria_formulario.html", {
        "titulo": "Nueva categoría",
        "form": form,
        "reglas_formset": reglas_formset,
        "volver_url": "gestion_categorias",
    })


@login_required
@user_passes_test(es_editor_torneo)
def gestion_categoria_editar(request, categoria_id):
    torneo = torneo_actual(request)
    if not puede_gestionar_torneo(request, torneo, "editar"):
        return denegar_permiso_torneo()
    categorias = Categoria.objects.select_related("torneo")
    if torneo:
        categorias = categorias.filter(torneo=torneo)
    categoria = get_object_or_404(categorias, id=categoria_id)
    form = CategoriaForm(request.POST or None, instance=categoria)
    reglas_formset = ReglaEdadCategoriaFormSet(
        request.POST or None,
        instance=categoria,
        prefix="reglas",
    )

    if request.method == "POST" and form.is_valid() and reglas_formset.is_valid():
        categoria = form.save(commit=False)
        if torneo:
            categoria.torneo = torneo
        categoria.save()
        reglas_formset.instance = categoria
        reglas_formset.save()
        registrar_actividad(request, "EDITAR", categoria, descripcion=f"Actualizo categoria {categoria.nombre}.")
        messages.success(request, "Categoría actualizada correctamente.")
        return redirect("gestion_categorias")

    return render(request, "gestion/categoria_formulario.html", {
        "titulo": f"Editar categoría: {categoria.nombre}",
        "form": form,
        "reglas_formset": reglas_formset,
        "volver_url": "gestion_categorias",
    })


@login_required
@user_passes_test(es_editor_torneo)
@require_POST
def gestion_categoria_eliminar(request, categoria_id):
    torneo = torneo_actual(request)
    if not puede_gestionar_torneo(request, torneo, "editar"):
        return denegar_permiso_torneo()
    categorias = Categoria.objects.select_related("torneo")
    if torneo:
        categorias = categorias.filter(torneo=torneo)
    categoria = get_object_or_404(categorias, id=categoria_id)
    nombre = categoria.nombre
    registrar_actividad(request, "ELIMINAR", categoria, descripcion=f"Elimino categoria {nombre}.")
    categoria.delete()
    messages.success(request, f"Categoria eliminada: {nombre}.")
    return redirect("gestion_categorias")


@login_required
@user_passes_test(es_editor_torneo)
def gestion_documentos(request):
    torneo = torneo_actual(request)
    if usuario_solo_descarga_planillas(request.user, torneo):
        return denegar_permiso_torneo()
    documentos = Documento.objects.select_related("categoria").order_by("tipo", "categoria__nombre", "-creado_en", "titulo")
    categorias = Categoria.objects.none()
    if torneo:
        documentos = documentos.filter(torneo=torneo)
        categorias = Categoria.objects.filter(torneo=torneo).order_by("nombre")
    else:
        documentos = documentos.none()
    tipo = request.GET.get("tipo", "").strip()
    categoria_id = request.GET.get("categoria", "").strip()

    if tipo:
        documentos = documentos.filter(tipo=tipo)
    if categoria_id == "general":
        documentos = documentos.filter(categoria__isnull=True)
    elif categoria_id.isdigit():
        documentos = documentos.filter(categoria_id=categoria_id)

    return render(request, "gestion/documentos.html", {
        "documentos": documentos,
        "tipo": tipo,
        "categoria_id": categoria_id,
        "categorias": categorias,
        "tipos": Documento.TIPOS,
    })


@login_required
@user_passes_test(es_editor_torneo)
def gestion_documento_nuevo(request):
    torneo = torneo_actual(request)
    if not puede_gestionar_torneo(request, torneo, "editar"):
        return denegar_permiso_torneo()
    if request.method == "POST" and request.POST.get("tipo") == "PLANILLA_JUEGO":
        messages.info(request, "Las planillas de juego se cargan desde el formulario especializado.")
        return redirect("gestion_planilla_juego_nueva")
    form = DocumentoForm(request.POST or None, request.FILES or None, initial={"torneo": torneo}, torneo=torneo)

    if request.method == "POST" and form.is_valid():
        documento = form.save(commit=False)
        if not documento.torneo:
            documento.torneo = torneo
        try:
            documento.archivo = subir_documento_torneo(
                form.cleaned_data["archivo_subido"],
                documento.tipo,
            )
        except DocumentoStorageError as exc:
            form.add_error("archivo_subido", str(exc))
            messages.error(request, "El documento no se guardó. Verifica el almacenamiento e intenta nuevamente.")
        else:
            documento.save()
            registrar_actividad(request, "CREAR", documento, descripcion=f"Creo documento {documento.titulo}.")
            messages.success(request, "Documento creado correctamente.")
            return redirect("gestion_documentos")

    return render(request, "gestion/formulario.html", {
        "titulo": "Nuevo documento",
        "form": form,
        "volver_url": "gestion_documentos",
    })


@login_required
@user_passes_test(es_editor_torneo)
def gestion_documento_editar(request, documento_id):
    torneo = torneo_actual(request)
    documentos = Documento.objects.all()
    if torneo:
        documentos = documentos.filter(torneo=torneo)
    else:
        documentos = documentos.none()
    documento = get_object_or_404(documentos, id=documento_id)
    if not puede_gestionar_torneo(request, documento.torneo or torneo, "editar"):
        return denegar_permiso_torneo()
    form = DocumentoForm(request.POST or None, request.FILES or None, instance=documento, torneo=torneo)

    if request.method == "POST" and form.is_valid():
        documento = form.save(commit=False)
        archivo_subido = form.cleaned_data.get("archivo_subido")

        if archivo_subido:
            try:
                documento.archivo = subir_documento_torneo(archivo_subido, documento.tipo)
            except DocumentoStorageError as exc:
                form.add_error("archivo_subido", str(exc))
                messages.error(request, "El documento no se modificó porque el archivo no pudo cargarse.")

        if not form.errors:
            documento.save()
            registrar_actividad(request, "EDITAR", documento, descripcion=f"Actualizo documento {documento.titulo}.")
            messages.success(request, "Documento actualizado correctamente.")
            return redirect("gestion_documentos")

    return render(request, "gestion/formulario.html", {
        "titulo": f"Editar documento: {documento.titulo}",
        "form": form,
        "volver_url": "gestion_documentos",
    })


def _planillas_juego_para_usuario(user, torneo=None):
    documentos = Documento.objects.select_related(
        "torneo",
        "categoria",
        "partido",
        "equipo_local",
        "equipo_visitante",
        "cargado_por",
    ).filter(tipo="PLANILLA_JUEGO")

    if torneo:
        documentos = documentos.filter(torneo=torneo)

    orden = ("categoria__nombre", "numero_fecha", "fecha_partido", "hora_partido", "equipo_local__nombre", "equipo_visitante__nombre", "-creado_en")

    if es_editor_torneo(user):
        return documentos.order_by(*orden)

    return documentos.filter(
        Q(cargado_por=user) | Q(partido__planilleros=user)
    ).distinct().order_by(*orden)


def ordenar_partidos_gestion(partidos):
    return partidos.annotate(
        _prioridad_gestion=Case(
            When(estado="EN_JUEGO", then=Value(0)),
            When(estado__in=["PROGRAMADO", "APLAZADO", "SUSPENDIDO"], then=Value(1)),
            default=Value(2),
            output_field=IntegerField(),
        ),
        _fecha_futura=Case(
            When(estado__in=["PROGRAMADO", "APLAZADO", "SUSPENDIDO"], then=F("fecha")),
            default=Value(None),
            output_field=DateField(),
        ),
        _hora_futura=Case(
            When(estado__in=["PROGRAMADO", "APLAZADO", "SUSPENDIDO"], then=F("hora")),
            default=Value(None),
            output_field=TimeField(),
        ),
    ).order_by(
        "_prioridad_gestion",
        F("_fecha_futura").asc(nulls_last=True),
        F("_hora_futura").asc(nulls_last=True),
        F("fecha").desc(nulls_last=True),
        F("hora").desc(nulls_last=True),
        "-id",
    )


def clave_orden_partido_gestion(partido):
    listo_para_planilla = (
        partido.estado == "PROGRAMADO"
        and partido.estado_programacion != "SUGERIDA"
        and bool(partido.cancha)
    )
    prioridad = 0 if listo_para_planilla else (
        1 if partido.estado == "EN_JUEGO" else (
            2 if partido.estado in ["PROGRAMADO", "APLAZADO", "SUSPENDIDO"] else 3
        )
    )
    return (
        prioridad,
        clave_orden_fecha_fixture(partido.numero_fecha),
        partido.fecha or date.max,
        partido.hora or time.max,
        partido.id,
    )


def _partidos_planillas_para_usuario(user, torneo=None):
    partidos = Partido.objects.select_related(
        "categoria",
        "categoria__torneo",
        "equipo_local",
        "equipo_visitante",
    )

    if torneo:
        partidos = partidos.filter(categoria__torneo=torneo)

    if es_editor_torneo(user):
        return ordenar_partidos_gestion(partidos)

    return ordenar_partidos_gestion(partidos.filter(planilleros=user))


def _agrupar_planillas_juego(documentos):
    categorias = {}

    for documento in documentos:
        categoria_id = documento.categoria_id or 0
        if categoria_id not in categorias:
            categorias[categoria_id] = SimpleNamespace(
                nombre=documento.categoria.nombre if documento.categoria else "Sin categoria",
                fechas={},
            )
        categoria = categorias[categoria_id]

        fecha_nombre = etiqueta_fecha(documento.numero_fecha) or "Sin fecha fixture"
        if fecha_nombre not in categoria.fechas:
            categoria.fechas[fecha_nombre] = SimpleNamespace(
                nombre=fecha_nombre,
                partidos={},
            )
        fecha = categoria.fechas[fecha_nombre]

        partido_key = documento.partido_id or f"manual-{documento.equipo_local_id}-{documento.equipo_visitante_id}-{documento.fecha_partido}"
        if partido_key not in fecha.partidos:
            fecha.partidos[partido_key] = SimpleNamespace(
                partido=documento.partido,
                equipo_local=documento.equipo_local,
                equipo_visitante=documento.equipo_visitante,
                fecha_partido=documento.fecha_partido,
                hora_partido=documento.hora_partido,
                documentos=[],
            )
        fecha.partidos[partido_key].documentos.append(documento)

    return [
        SimpleNamespace(
            nombre=categoria.nombre,
            fechas=[
                SimpleNamespace(nombre=fecha.nombre, partidos=list(fecha.partidos.values()))
                for fecha in categoria.fechas.values()
            ],
        )
        for categoria in categorias.values()
    ]


def _agrupar_partidos_planillas(partidos, documentos):
    documentos_por_partido = defaultdict(list)
    for documento in documentos:
        documentos_por_partido[documento.partido_id].append(documento)

    categorias = {}
    for partido in partidos:
        categoria_id = partido.categoria_id or 0
        if categoria_id not in categorias:
            categorias[categoria_id] = SimpleNamespace(
                nombre=partido.categoria.nombre if partido.categoria else "Sin categoria",
                fechas={},
            )
        categoria = categorias[categoria_id]

        fecha_nombre = etiqueta_fecha(partido.numero_fecha) or "Sin fecha fixture"
        if fecha_nombre not in categoria.fechas:
            categoria.fechas[fecha_nombre] = SimpleNamespace(nombre=fecha_nombre, partidos={})
        fecha = categoria.fechas[fecha_nombre]

        fecha.partidos[partido.id] = SimpleNamespace(
            partido=partido,
            equipo_local=partido.equipo_local,
            equipo_visitante=partido.equipo_visitante,
            fecha_partido=partido.fecha,
            hora_partido=partido.hora,
            documentos=documentos_por_partido.get(partido.id, []),
        )

    return [
        SimpleNamespace(
            nombre=categoria.nombre,
            fechas=[
                SimpleNamespace(nombre=fecha.nombre, partidos=list(fecha.partidos.values()))
                for fecha in categoria.fechas.values()
            ],
        )
        for categoria in categorias.values()
    ]


@login_required
@user_passes_test(puede_cargar_planillas_juego)
def gestion_planillas_juego(request):
    torneo = torneo_actual(request) if es_editor_torneo(request.user) else None
    documentos_base = _planillas_juego_para_usuario(request.user, torneo)
    partidos_base = _partidos_planillas_para_usuario(request.user, torneo)
    categoria_id = request.GET.get("categoria", "").strip()
    numero_fecha = request.GET.get("fecha", "").strip()
    partido_id = request.GET.get("partido", "").strip()
    partidos_resultado = partidos_base

    if categoria_id:
        partidos_resultado = partidos_resultado.filter(categoria_id=categoria_id)
    if numero_fecha:
        partidos_resultado = partidos_resultado.filter(numero_fecha=numero_fecha)
    if partido_id:
        partidos_resultado = partidos_resultado.filter(id=partido_id)

    documentos = documentos_base.filter(partido__in=partidos_resultado)
    categorias = Categoria.objects.filter(partido__in=partidos_base).distinct().order_by("nombre")
    fechas = sorted(
        set(
            partidos_base.exclude(numero_fecha__isnull=True)
            .exclude(numero_fecha="")
            .values_list("numero_fecha", flat=True)
        ),
        key=clave_orden_fecha_fixture,
    )
    partidos = partidos_base
    if categoria_id:
        partidos = partidos.filter(categoria_id=categoria_id)
    if numero_fecha:
        partidos = partidos.filter(numero_fecha=numero_fecha)
    partidos = sorted(list(partidos.distinct()), key=clave_orden_partido_gestion)
    partidos_resultado_ordenados = sorted(
        list(partidos_resultado[:500]),
        key=clave_orden_partido_gestion,
    )

    return render(request, "gestion/planillas_juego.html", {
        "grupos_planillas": _agrupar_partidos_planillas(partidos_resultado_ordenados, documentos),
        "categorias": categorias,
        "fechas": fechas,
        "partidos": partidos,
        "categoria_id": categoria_id,
        "numero_fecha": numero_fecha,
        "partido_id": partido_id,
        "torneo_seleccionado": torneo,
        "es_editor": es_editor_torneo(request.user),
        "volver_panel_url": reverse("planillero_mis_partidos") if es_planillero_asignado(request.user) else reverse("panel"),
        "volver_panel_text": "Mis partidos" if es_planillero_asignado(request.user) else "Volver al panel",
    })


@login_required
@user_passes_test(puede_cargar_planillas_juego)
def gestion_planilla_juego_nueva(request):
    torneo = torneo_actual(request) if es_editor_torneo(request.user) else None
    initial = {}
    if request.method == "GET" and request.GET.get("partido"):
        initial["partido"] = request.GET.get("partido")
    form = PlanillaJuegoUploadForm(
        request.POST or None,
        request.FILES or None,
        initial=initial,
        user=request.user,
        torneo=torneo,
    )
    partidos_formulario = [
        {
            "id": partido.id,
            "categoria": partido.categoria_id,
            "categoria_nombre": partido.categoria.nombre,
            "numero_fecha": partido.numero_fecha or "",
            "equipo_local": partido.equipo_local_id,
            "equipo_local_nombre": partido.equipo_local.nombre,
            "equipo_visitante": partido.equipo_visitante_id,
            "equipo_visitante_nombre": partido.equipo_visitante.nombre,
            "fecha": partido.fecha.isoformat(),
            "hora": partido.hora.strftime("%H:%M"),
            "label": (
                f"{partido.categoria.nombre} - {etiqueta_fecha(partido.numero_fecha) or 'Sin fecha'} - "
                f"{partido.equipo_local.nombre} vs {partido.equipo_visitante.nombre} - "
                f"{partido.fecha.strftime('%d/%m/%Y')} {formatear_hora_12(partido.hora)}"
            ),
        }
        for partido in form.fields["partido"].queryset
    ]
    equipos_formulario = [
        {
            "id": equipo.id,
            "categoria": equipo.categoria_id,
            "nombre": equipo.nombre,
        }
        for equipo in form.fields["equipo_local"].queryset
    ]

    if request.method == "POST" and form.is_valid():
        categoria = form.cleaned_data["categoria"]
        equipo_local = form.cleaned_data["equipo_local"]
        equipo_visitante = form.cleaned_data["equipo_visitante"]
        numero_fecha = form.cleaned_data.get("numero_fecha") or (form.partido.numero_fecha if form.partido else "")
        fecha_partido = form.cleaned_data["fecha_partido"]
        hora_partido = form.cleaned_data["hora_partido"]
        archivos = form.cleaned_data["imagenes"]
        creados = 0

        for archivo in archivos:
            titulo = f"Planilla {categoria.nombre} - {etiqueta_fecha(numero_fecha) or 'Sin fecha'} - {equipo_local.nombre} vs {equipo_visitante.nombre}"
            documento = Documento.objects.create(
                tipo="PLANILLA_JUEGO",
                torneo=categoria.torneo,
                categoria=categoria,
                partido=form.partido,
                equipo_local=equipo_local,
                equipo_visitante=equipo_visitante,
                titulo=titulo,
                descripcion=f"Cargada por {request.user.get_username()}",
                archivo=subir_documento_torneo(archivo, "PLANILLA_JUEGO"),
                numero_fecha=numero_fecha,
                fecha_partido=fecha_partido,
                hora_partido=hora_partido,
                cargado_por=request.user,
                activo=True,
            )
            registrar_actividad(
                request,
                "CARGAR_PLANILLA_JUEGO",
                documento,
                torneo=categoria.torneo,
                descripcion=f"Cargo planilla de juego de {equipo_local.nombre} vs {equipo_visitante.nombre}.",
                datos={
                    "categoria": categoria.nombre,
                    "numero_fecha": numero_fecha,
                    "fecha_partido": fecha_partido.isoformat(),
                    "hora_partido": hora_partido.strftime("%H:%M"),
                    "partido_id": form.partido.id if form.partido else None,
                },
            )
            creados += 1

        messages.success(request, f"Planilla cargada correctamente: {creados} archivo(s).")
        query = urlencode({
            "categoria": categoria.id,
            "fecha": numero_fecha,
            "partido": form.partido.id if form.partido else "",
        })
        return redirect(f"{reverse('gestion_planillas_juego')}?{query}")

    return render(request, "gestion/planilla_juego_form.html", {
        "titulo": "Cargar planilla de juego",
        "form": form,
        "partidos_formulario": partidos_formulario,
        "equipos_formulario": equipos_formulario,
        "torneo_seleccionado": torneo,
        "es_editor": es_editor_torneo(request.user),
        "volver_panel_url": reverse("planillero_mis_partidos") if es_planillero_asignado(request.user) else reverse("panel"),
        "volver_panel_text": "Mis partidos" if es_planillero_asignado(request.user) else "Volver al panel",
    })


@login_required
@user_passes_test(lambda user: es_planillero_asignado(user) or es_editor_torneo(user))
def planillero_mis_partidos(request):
    es_admin_cobros = es_editor_torneo(request.user)
    if es_admin_cobros:
        torneos = Torneo.objects.filter(id__in=[
            torneo.id for torneo in torneos_para_usuario(request)
            if puede_gestionar_torneo(request, torneo, "editar")
        ]).order_by("-fecha_inicio", "nombre")
        torneo_id = request.GET.get("torneo") or request.session.get("torneo_id")
        torneo = torneos.filter(id=torneo_id).first() if torneo_id else None
        if not torneo:
            torneo = torneos.filter(estado="ACTIVO").first() or torneos.first()
        partidos_base = Partido.objects.all()
    else:
        torneo, torneos = torneo_actual_planillero(request)
        partidos_base = request.user.partidos_planillero.all()
    partidos = partidos_base.select_related(
        "categoria",
        "categoria__torneo",
        "equipo_local",
        "equipo_visitante",
    ).prefetch_related(
        Prefetch(
            "documentos_planilla",
            queryset=Documento.objects.filter(tipo="PLANILLA_JUEGO"),
            to_attr="planillas_juego_cargadas",
        )
    )

    if torneo:
        partidos = partidos.filter(categoria__torneo=torneo)
    else:
        partidos = partidos.none()

    estado = request.GET.get("estado", "").strip()
    if estado:
        partidos = partidos.filter(estado=estado)

    partidos = partidos.order_by("id")

    categorias = {}
    for partido in partidos:
        item = SimpleNamespace(
            partido=partido,
            puede_editar=puede_diligenciar_partido(request.user, partido),
            planillas_count=len(getattr(partido, "planillas_juego_cargadas", [])),
        )
        if partido.categoria_id not in categorias:
            categorias[partido.categoria_id] = SimpleNamespace(
                categoria=partido.categoria, partidos=[],
            )
        categorias[partido.categoria_id].partidos.append(item)

    orden_fases = {"GRUPOS": 0, "CUARTOS": 1, "SEMIFINAL": 2, "TERCER_PUESTO": 3, "FINAL": 4}

    def clave_partido(item):
        partido = item.partido
        numero_fixture = re.search(r"\d+", partido.numero_fecha or "")
        return (
            orden_fases.get(partido.fase, 0),
            int(numero_fixture.group()) if numero_fixture else -1,
            partido.fecha,
            partido.hora,
            partido.id,
        )

    grupos_categorias = list(categorias.values())
    for grupo in grupos_categorias:
        grupo.partidos.sort(key=clave_partido, reverse=True)
        fechas = {}
        for item in grupo.partidos:
            partido = item.partido
            clave_fecha = (partido.fase, partido.numero_fecha or "")
            if clave_fecha not in fechas:
                fechas[clave_fecha] = SimpleNamespace(
                    etiqueta=partido.numero_fecha or "Sin fecha fixture", partidos=[],
                )
            fechas[clave_fecha].partidos.append(item)
        grupo.fechas = list(fechas.values())
    grupos_categorias.sort(
        key=lambda grupo: (clave_partido(grupo.partidos[0]), grupo.categoria.nombre.casefold()),
        reverse=True,
    )

    return render(request, "gestion/planillero_mis_partidos.html", {
        "grupos_categorias": grupos_categorias,
        "torneo": torneo,
        "torneos": torneos,
        "estado": estado,
        "estados": Partido.ESTADOS,
        "es_admin_cobros": es_admin_cobros,
        "volver_panel_url": reverse("planillero_mis_partidos"),
        "volver_panel_text": "Mis partidos",
    })


def generar_fixture_grupo(equipos):
    equipos = list(equipos)

    if len(equipos) % 2:
        equipos.append(None)

    total = len(equipos)
    rondas = total - 1
    mitad = total // 2
    calendario = []

    for numero_fecha in range(1, rondas + 1):
        partidos_fecha = []

        for i in range(mitad):
            local = equipos[i]
            visitante = equipos[total - 1 - i]

            if local and visitante:
                if numero_fecha % 2 == 0:
                    local, visitante = visitante, local

                partidos_fecha.append((local, visitante))

        calendario.append(partidos_fecha)
        equipos = [equipos[0]] + [equipos[-1]] + equipos[1:-1]

    return calendario


def distribuir_equipos_en_grupos(equipos, cabezas, cantidad_grupos):
    grupos = {chr(65 + i): [] for i in range(cantidad_grupos)}
    usados = set()

    for indice, cabeza in enumerate(cabezas):
        if cabeza and cabeza.id not in usados:
            grupos[chr(65 + indice)].append(cabeza)
            usados.add(cabeza.id)

    restantes = [equipo for equipo in equipos if equipo.id not in usados]

    for equipo in restantes:
        grupo_destino = min(grupos, key=lambda nombre: len(grupos[nombre]))
        grupos[grupo_destino].append(equipo)

    return grupos


def armar_grupos_desde_formulario(equipos, cabezas, request_post, cantidad_grupos):
    grupos = {chr(65 + i): [] for i in range(cantidad_grupos)}
    equipos_por_id = {str(equipo.id): equipo for equipo in equipos}
    usados = set()

    for indice, cabeza in enumerate(cabezas):
        if cabeza and cabeza.id not in usados:
            grupos[chr(65 + indice)].append(cabeza)
            usados.add(cabeza.id)

    for indice in range(cantidad_grupos):
        grupo_nombre = chr(65 + indice)

        for equipo_id in request_post.getlist(f"equipos_grupo_{indice}"):
            equipo = equipos_por_id.get(equipo_id)

            if equipo and equipo.id not in usados:
                grupos[grupo_nombre].append(equipo)
                usados.add(equipo.id)

    sin_asignar = [equipo for equipo in equipos if equipo.id not in usados]

    return grupos, sin_asignar


FRANJAS_PROGRAMACION_FIXTURE = [
    ("SAB_16", "Sabado 4:00 pm", 5, time(16, 0)),
    ("SAB_18", "Sabado 6:00 pm", 5, time(18, 0)),
    ("DOM_08", "Domingo 8:00 am", 6, time(8, 0)),
    ("DOM_10", "Domingo 10:00 am", 6, time(10, 0)),
    ("DOM_14", "Domingo 2:00 pm", 6, time(14, 0)),
    ("DOM_16", "Domingo 4:00 pm", 6, time(16, 0)),
]


def fecha_desde_texto(valor):
    try:
        return datetime.strptime((valor or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


def canchas_desde_texto(valor):
    canchas = []
    for linea in (valor or "").splitlines():
        cancha = linea.strip()
        if cancha and cancha not in canchas:
            canchas.append(cancha)
    return canchas


def siguiente_dia_semana(fecha_base, dia_semana):
    diferencia = (dia_semana - fecha_base.weekday()) % 7
    return fecha_base + timedelta(days=diferencia)


def cupos_programacion_fixture(fecha_inicio, canchas, franjas, cantidad_partidos):
    if not fecha_inicio or not canchas or not franjas:
        return []

    cupos = []
    sabado_base = siguiente_dia_semana(fecha_inicio, 5)
    semanas = 0

    while len(cupos) < cantidad_partidos and semanas < 30:
        inicio_semana = sabado_base + timedelta(days=semanas * 7)
        for codigo, etiqueta, dia_semana, hora in franjas:
            fecha_cupo = siguiente_dia_semana(inicio_semana, dia_semana)
            for cancha in canchas:
                cupos.append({
                    "fecha": fecha_cupo,
                    "hora": hora,
                    "cancha": cancha,
                    "franja": codigo,
                    "etiqueta": etiqueta,
                })
        semanas += 1

    return cupos[:cantidad_partidos]


def elegir_cupo_balanceado(local, visitante, cupos, usados, conteos, equipos_ids, cancha_obligatoria):
    mejor_indice = None
    mejor_puntaje = None

    for indice, cupo in enumerate(cupos):
        if indice in usados:
            continue

        local_id = local.id
        visitante_id = visitante.id
        cancha = cupo["cancha"]
        franja = cupo["franja"]
        es_obligatoria = cancha_obligatoria and cancha.lower() == cancha_obligatoria.lower()

        conteo_cancha_local = conteos["cancha"].get(local_id, 0)
        conteo_cancha_visitante = conteos["cancha"].get(visitante_id, 0)
        conteo_franja_local = conteos["franjas"].setdefault(local_id, {}).get(franja, 0)
        conteo_franja_visitante = conteos["franjas"].setdefault(visitante_id, {}).get(franja, 0)
        conteo_fecha_local = conteos["fechas"].setdefault(local_id, {}).get(cupo["fecha"], 0)
        conteo_fecha_visitante = conteos["fechas"].setdefault(visitante_id, {}).get(cupo["fecha"], 0)

        puntaje = 0
        if es_obligatoria:
            puntaje += (conteo_cancha_local + conteo_cancha_visitante) * 40
        else:
            pendientes = sum(1 for equipo_id in equipos_ids if conteos["cancha"].get(equipo_id, 0) == 0)
            if pendientes:
                if conteo_cancha_local == 0:
                    puntaje += 12
                if conteo_cancha_visitante == 0:
                    puntaje += 12

        puntaje += (conteo_franja_local + conteo_franja_visitante) * 12
        puntaje += (conteo_fecha_local + conteo_fecha_visitante) * 25

        if mejor_puntaje is None or puntaje < mejor_puntaje:
            mejor_puntaje = puntaje
            mejor_indice = indice

    return mejor_indice


def resumen_equidad_programacion(conteos, equipos_por_id, franjas):
    resumen = []
    for equipo_id, equipo in sorted(equipos_por_id.items(), key=lambda item: item[1].nombre):
        resumen.append({
            "equipo": equipo,
            "cancha_obligatoria": conteos["cancha"].get(equipo_id, 0),
            "franjas": [
                (etiqueta, conteos["franjas"].setdefault(equipo_id, {}).get(codigo, 0))
                for codigo, etiqueta, _, _ in franjas
            ],
        })
    return resumen


@login_required
@user_passes_test(es_editor_torneo)
def gestion_generar_fixture(request):
    torneo = torneo_actual(request)
    if not puede_gestionar_torneo(request, torneo, "programar"):
        return denegar_permiso_torneo()
    categorias = Categoria.objects.order_by("nombre")
    if torneo:
        categorias = categorias.filter(torneo=torneo)
    categoria = None
    equipos = Equipo.objects.none()
    cantidad_grupos = 2
    tipo_fixture = request.GET.get("tipo_fixture") or request.POST.get("tipo_fixture") or "GRUPOS"
    if tipo_fixture not in {"GRUPOS", "MATA_MATA_IDA_VUELTA"}:
        tipo_fixture = "GRUPOS"
    ida_vuelta = (request.GET.get("ida_vuelta") or request.POST.get("ida_vuelta")) in {"1", "on", "true"}
    grupos_generados = None
    resumen_programacion = None
    advertencias_programacion = []

    categoria_id = request.GET.get("categoria") or request.POST.get("categoria")

    if categoria_id:
        categoria = categorias.filter(id=categoria_id).first()

    if categoria:
        equipos = Equipo.objects.filter(categoria=categoria, activo=True).order_by("nombre")

    cantidad_grupos_valor = request.GET.get("grupos") or request.POST.get("grupos")

    if cantidad_grupos_valor:
        try:
            cantidad_grupos = max(1, min(8, int(cantidad_grupos_valor)))
        except ValueError:
            cantidad_grupos = 2

    letras_grupos = [chr(65 + i) for i in range(cantidad_grupos)]
    parejas_mata_mata = list(range((equipos.count() if categoria else 0) // 2))

    if request.method == "POST" and categoria:
        reemplazar = request.POST.get("reemplazar") == "on"
        generar_programacion = request.POST.get("generar_programacion") == "on"
        fecha_inicio_programacion = fecha_desde_texto(request.POST.get("fecha_inicio_programacion"))
        canchas_programacion = (
            canchas_desde_texto(request.POST.get("canchas_programacion"))
            or torneo.lista_canchas()
            or ["Principal"]
        )
        cancha_obligatoria = (request.POST.get("cancha_obligatoria") or canchas_programacion[0]).strip()
        franjas_seleccionadas = request.POST.getlist("franjas_programacion")
        franjas_programacion = [
            franja for franja in FRANJAS_PROGRAMACION_FIXTURE
            if not franjas_seleccionadas or franja[0] in franjas_seleccionadas
        ]
        existentes = Partido.objects.filter(categoria=categoria, fase="GRUPOS").exists()

        if existentes and not reemplazar:
            messages.error(request, "Esta categoría ya tiene partidos de grupos. Marca reemplazar fixture para generarlo de nuevo.")
            return redirect(f"{request.path}?categoria={categoria.id}&grupos={cantidad_grupos}&tipo_fixture={tipo_fixture}")

        partidos_a_crear = []

        if tipo_fixture == "MATA_MATA_IDA_VUELTA":
            equipos_mata_mata = list(equipos)

            if len(equipos_mata_mata) < 8:
                messages.error(request, "El torneo mata-mata necesita minimo 8 equipos activos para poder formar los cuartos.")
                return redirect(f"{request.path}?categoria={categoria.id}&grupos={cantidad_grupos}&tipo_fixture={tipo_fixture}")

            if len(equipos_mata_mata) % 2 != 0:
                messages.error(request, "El torneo mata-mata por parejas ida y vuelta necesita un numero par de equipos.")
                return redirect(f"{request.path}?categoria={categoria.id}&grupos={cantidad_grupos}&tipo_fixture={tipo_fixture}")

            hay_sorteo_manual, parejas_manuales, error_sorteo_manual = parejas_mata_mata_desde_formulario(equipos_mata_mata, request.POST)
            if error_sorteo_manual:
                messages.error(request, error_sorteo_manual)
                return redirect(f"{request.path}?categoria={categoria.id}&grupos={cantidad_grupos}&tipo_fixture={tipo_fixture}")

            if hay_sorteo_manual:
                partidos_a_crear = crear_partidos_mata_mata_desde_parejas(parejas_manuales)
            else:
                partidos_a_crear = crear_partidos_mata_mata_ida_vuelta(categoria, equipos_mata_mata)

            grupos_generados = {}
            for grupo_nombre, _, local, visitante in partidos_a_crear:
                grupos_generados.setdefault(grupo_nombre, [])
                if local not in grupos_generados[grupo_nombre]:
                    grupos_generados[grupo_nombre].append(local)
                if visitante not in grupos_generados[grupo_nombre]:
                    grupos_generados[grupo_nombre].append(visitante)
        else:
            cabezas = []

            for indice in range(cantidad_grupos):
                cabeza_id = request.POST.get(f"cabeza_{indice}")
                cabeza = equipos.filter(id=cabeza_id).first() if cabeza_id else None
                cabezas.append(cabeza)

            grupos_generados, sin_asignar = armar_grupos_desde_formulario(equipos, cabezas, request.POST, cantidad_grupos)

            if sin_asignar:
                nombres_sin_asignar = ", ".join(equipo.nombre for equipo in sin_asignar)
                messages.error(request, f"Faltan equipos por asignar a un grupo: {nombres_sin_asignar}.")
                return redirect(f"{request.path}?categoria={categoria.id}&grupos={cantidad_grupos}&tipo_fixture={tipo_fixture}")

            grupos_vacios = [nombre for nombre, equipos_grupo in grupos_generados.items() if len(equipos_grupo) < 2]

            if grupos_vacios:
                messages.error(request, f"Cada grupo debe tener al menos 2 equipos. Revisa: {', '.join(grupos_vacios)}.")
                return redirect(f"{request.path}?categoria={categoria.id}&grupos={cantidad_grupos}&tipo_fixture={tipo_fixture}")

            for grupo_nombre, equipos_grupo in grupos_generados.items():
                calendario = generar_fixture_grupo(equipos_grupo)

                for indice_fecha, partidos_fecha in enumerate(calendario, start=1):
                    for local, visitante in partidos_fecha:
                        partidos_a_crear.append((grupo_nombre, indice_fecha, local, visitante))

                if ida_vuelta:
                    cantidad_fechas_ida = len(calendario)
                    for indice_fecha, partidos_fecha in enumerate(
                        calendario, start=cantidad_fechas_ida + 1,
                    ):
                        for local, visitante in partidos_fecha:
                            partidos_a_crear.append((grupo_nombre, indice_fecha, visitante, local))

        if reemplazar:
            Partido.objects.filter(categoria=categoria, fase="GRUPOS").delete()

        creados = 0

        cupos = []
        conteos = {"cancha": {}, "franjas": {}, "fechas": {}}
        usados = set()
        equipos_por_id = {equipo.id: equipo for equipo in equipos}
        if generar_programacion:
            if not fecha_inicio_programacion:
                messages.error(request, "Para generar programacion automatica debes indicar la fecha de inicio.")
                return redirect(f"{request.path}?categoria={categoria.id}&grupos={cantidad_grupos}&tipo_fixture={tipo_fixture}")

            cupos = cupos_programacion_fixture(
                fecha_inicio_programacion,
                canchas_programacion,
                franjas_programacion,
                len(partidos_a_crear),
            )

            if len(cupos) < len(partidos_a_crear):
                advertencias_programacion.append(
                    "No hay suficientes cupos configurados; algunos partidos quedaran sin fecha/hora/cancha balanceada."
                )

        for grupo_nombre, indice_fecha, local, visitante in partidos_a_crear:
            defaults = {
                "fecha": date.today(),
                "hora": time(0, 0),
                "estado": "PROGRAMADO",
                "cancha": "",
                "estado_programacion": "MANUAL",
            }

            if generar_programacion and cupos:
                indice_cupo = elegir_cupo_balanceado(
                    local,
                    visitante,
                    cupos,
                    usados,
                    conteos,
                    equipos_por_id.keys(),
                    cancha_obligatoria,
                )

                if indice_cupo is not None:
                    usados.add(indice_cupo)
                    cupo = cupos[indice_cupo]
                    defaults.update({
                        "fecha": cupo["fecha"],
                        "hora": cupo["hora"],
                        "cancha": cupo["cancha"],
                        "estado_programacion": "SUGERIDA",
                    })

                    for equipo_id in [local.id, visitante.id]:
                        conteos["franjas"].setdefault(equipo_id, {})
                        conteos["fechas"].setdefault(equipo_id, {})
                        conteos["franjas"][equipo_id][cupo["franja"]] = conteos["franjas"][equipo_id].get(cupo["franja"], 0) + 1
                        conteos["fechas"][equipo_id][cupo["fecha"]] = conteos["fechas"][equipo_id].get(cupo["fecha"], 0) + 1
                        if cancha_obligatoria and cupo["cancha"].lower() == cancha_obligatoria.lower():
                            conteos["cancha"][equipo_id] = conteos["cancha"].get(equipo_id, 0) + 1

            _, creado = Partido.objects.get_or_create(
                categoria=categoria,
                fase="GRUPOS",
                grupo=grupo_nombre,
                numero_fecha=str(indice_fecha),
                equipo_local=local,
                equipo_visitante=visitante,
                defaults=defaults,
            )

            if creado:
                creados += 1

        if generar_programacion:
            resumen_programacion = resumen_equidad_programacion(conteos, equipos_por_id, franjas_programacion)
            sin_cancha_obligatoria = [
                item["equipo"].nombre
                for item in resumen_programacion
                if item["cancha_obligatoria"] == 0
            ]
            if sin_cancha_obligatoria:
                advertencias_programacion.append(
                    f"Equipos pendientes por jugar en {cancha_obligatoria}: {', '.join(sin_cancha_obligatoria)}."
                )

            if advertencias_programacion:
                for advertencia in advertencias_programacion:
                    messages.warning(request, advertencia)
            else:
                messages.success(request, "Programacion automatica balanceada sin alertas de equidad.")

        messages.success(request, f"Fixture generado para {categoria.nombre}. Partidos creados: {creados}.")
        registrar_actividad(
            request,
            "GENERAR_FIXTURE",
            categoria,
            descripcion=f"Genero fixture para {categoria.nombre}. Partidos creados: {creados}.",
            datos={
                "partidos_creados": creados,
                "grupos": cantidad_grupos,
                "programacion_automatica": generar_programacion,
                "cancha_obligatoria": cancha_obligatoria if generar_programacion else "",
                "tipo_fixture": tipo_fixture,
                "ida_vuelta": ida_vuelta,
            },
        )

    return render(request, "gestion/generar_fixture.html", {
        "categorias": categorias,
        "categoria": categoria,
        "equipos": equipos,
        "cantidad_grupos": cantidad_grupos,
        "tipo_fixture": tipo_fixture,
        "ida_vuelta": ida_vuelta,
        "letras_grupos": letras_grupos,
        "parejas_mata_mata": parejas_mata_mata,
        "grupos_generados": grupos_generados,
        "franjas_programacion": FRANJAS_PROGRAMACION_FIXTURE,
        "canchas_torneo": torneo.lista_canchas() if torneo else [],
        "resumen_programacion": resumen_programacion,
    })


@login_required
@user_passes_test(es_editor_torneo)
def gestion_equipos(request):
    torneo = torneo_actual(request)
    if usuario_solo_descarga_planillas(request.user, torneo):
        return denegar_permiso_torneo()
    categorias = Categoria.objects.order_by("nombre")
    equipos = equipos_gestion_filtrados(torneo, request.GET.get("q", ""), request.GET.get("categoria", ""))
    if torneo:
        categorias = categorias.filter(torneo=torneo)
    q = request.GET.get("q", "").strip()
    categoria_id = request.GET.get("categoria", "").strip()

    return render(request, "gestion/equipos.html", {
        "equipos": equipos,
        "categorias": categorias,
        "q": q,
        "categoria_id": categoria_id,
    })


def equipos_gestion_filtrados(torneo, q="", categoria_id=""):
    equipos = Equipo.objects.select_related("categoria").order_by("categoria__nombre", "nombre")
    if torneo:
        equipos = equipos.filter(categoria__torneo=torneo)
    q = (q or "").strip()
    categoria_id = (categoria_id or "").strip()
    if q:
        equipos = equipos.filter(nombre__icontains=q)
    if categoria_id:
        equipos = equipos.filter(categoria_id=categoria_id)
    return equipos


def equipos_gestionables_para_usuario(request):
    equipos = Equipo.objects.select_related("categoria", "categoria__torneo").order_by("categoria__nombre", "nombre")
    if request.user.is_superuser:
        return equipos
    return equipos.filter(categoria__torneo__in=torneos_para_usuario(request)).distinct()


def username_delegado_equipo(equipo, usuario_actual=None):
    nombre_equipo = (slugify(equipo.nombre) or f"equipo-{equipo.id}").replace("-", "")
    base = f"admin-{nombre_equipo}"[:140].strip("-") or f"admin-equipo-{equipo.id}"
    username = base
    contador = 2
    existentes = User.objects.all()
    if usuario_actual and usuario_actual.pk:
        existentes = existentes.exclude(pk=usuario_actual.pk)
    while existentes.filter(username__iexact=username).exists():
        sufijo = f"-{contador}"
        username = f"{base[:150 - len(sufijo)]}{sufijo}"
        contador += 1
    return username


@login_required
@user_passes_test(es_editor_torneo)
@require_POST
def gestion_equipos_acceso_delegado_masivo(request):
    torneo = torneo_actual(request)
    if not puede_gestionar_torneo(request, torneo, "editar"):
        return denegar_permiso_torneo()

    acceso_hasta_texto = (request.POST.get("acceso_delegado_hasta") or "").strip()
    q = request.POST.get("q", "")
    categoria_id = request.POST.get("categoria", "")

    if not acceso_hasta_texto:
        messages.error(request, "Selecciona la fecha/hora de vencimiento.")
        return redirect(f"{reverse('gestion_equipos')}?q={quote(q)}&categoria={quote(categoria_id)}")

    acceso_hasta = parse_datetime(acceso_hasta_texto)
    if not acceso_hasta:
        messages.error(request, "La fecha/hora de vencimiento no es valida.")
        return redirect(f"{reverse('gestion_equipos')}?q={quote(q)}&categoria={quote(categoria_id)}")
    if timezone.is_naive(acceso_hasta):
        acceso_hasta = timezone.make_aware(acceso_hasta, timezone.get_current_timezone())

    equipos = equipos_gestion_filtrados(torneo, q, categoria_id).filter(responsable__isnull=False)
    cantidad = equipos.update(acceso_delegado_hasta=acceso_hasta)

    registrar_actividad(
        request,
        "ACCESO_DELEGADO_MASIVO",
        torneo=torneo,
        descripcion=f"Actualizo vencimiento de acceso delegado para {cantidad} equipo(s) hasta {timezone.localtime(acceso_hasta).strftime('%d/%m/%Y %H:%M')}.",
        datos={
            "equipos": cantidad,
            "categoria_id": categoria_id,
            "q": q,
            "acceso_delegado_hasta": acceso_hasta.isoformat(),
        },
    )
    messages.success(request, f"Fecha de acceso delegado actualizada para {cantidad} equipo(s) con responsable asignado.")
    return redirect(f"{reverse('gestion_equipos')}?q={quote(q)}&categoria={quote(categoria_id)}")


@login_required
@user_passes_test(es_editor_torneo)
@require_POST
def gestion_equipos_crear_delegados_masivo(request):
    torneo = torneo_actual(request)
    if not puede_gestionar_torneo(request, torneo, "editar"):
        return denegar_permiso_torneo()

    password_temporal = request.POST.get("password_temporal") or ""
    acceso_hasta_texto = (request.POST.get("acceso_delegado_hasta") or "").strip()
    q = request.POST.get("q", "")
    categoria_id = request.POST.get("categoria", "")

    if len(password_temporal) < 8:
        messages.error(request, "La contrasena temporal debe tener minimo 8 caracteres.")
        return redirect(f"{reverse('gestion_equipos')}?q={quote(q)}&categoria={quote(categoria_id)}")

    acceso_hasta = None
    if acceso_hasta_texto:
        acceso_hasta = parse_datetime(acceso_hasta_texto)
        if not acceso_hasta:
            messages.error(request, "La fecha/hora de vencimiento no es valida.")
            return redirect(f"{reverse('gestion_equipos')}?q={quote(q)}&categoria={quote(categoria_id)}")
        if timezone.is_naive(acceso_hasta):
            acceso_hasta = timezone.make_aware(acceso_hasta, timezone.get_current_timezone())

    equipos = equipos_gestion_filtrados(torneo, q, categoria_id).filter(responsable__isnull=True)
    creados = []
    for equipo in equipos:
        username = username_delegado_equipo(equipo)
        usuario = User.objects.create_user(
            username=username,
            password=password_temporal,
            first_name=equipo.nombre[:150],
        )
        equipo.responsable = usuario
        if acceso_hasta:
            equipo.acceso_delegado_hasta = acceso_hasta
        equipo.save(update_fields=["responsable", "acceso_delegado_hasta"])
        creados.append(username)

    registrar_actividad(
        request,
        "CREAR_DELEGADOS_MASIVO",
        torneo=torneo,
        descripcion=f"Creo usuarios delegados para {len(creados)} equipo(s).",
        datos={
            "usuarios": creados,
            "categoria_id": categoria_id,
            "q": q,
            "acceso_delegado_hasta": acceso_hasta.isoformat() if acceso_hasta else "",
        },
    )
    if creados:
        messages.success(request, f"Usuarios delegados creados: {len(creados)}. Contrasena temporal aplicada.")
        messages.info(request, "Usuarios: " + ", ".join(creados[:20]))
        if len(creados) > 20:
            messages.info(request, f"Y {len(creados) - 20} usuario(s) mas.")
    else:
        messages.warning(request, "No se crearon usuarios: los equipos visibles ya tienen delegado responsable.")
    return redirect(f"{reverse('gestion_equipos')}?q={quote(q)}&categoria={quote(categoria_id)}")


@login_required
@user_passes_test(es_editor_torneo)
@require_POST
def gestion_equipos_renombrar_delegados_masivo(request):
    torneo = torneo_actual(request)
    if not puede_gestionar_torneo(request, torneo, "editar"):
        return denegar_permiso_torneo()

    q = request.POST.get("q", "")
    categoria_id = request.POST.get("categoria", "")
    equipos = equipos_gestion_filtrados(torneo, q, categoria_id).filter(responsable__isnull=False).select_related("responsable")
    cambios = []

    for equipo in equipos:
        usuario = equipo.responsable
        username_nuevo = username_delegado_equipo(equipo, usuario_actual=usuario)
        if usuario.username == username_nuevo:
            continue
        username_anterior = usuario.username
        usuario.username = username_nuevo
        usuario.save(update_fields=["username"])
        cambios.append({"equipo": equipo.nombre, "antes": username_anterior, "despues": username_nuevo})

    registrar_actividad(
        request,
        "RENOMBRAR_DELEGADOS_MASIVO",
        torneo=torneo,
        descripcion=f"Renombro usuarios delegados para {len(cambios)} equipo(s).",
        datos={
            "cambios": cambios,
            "categoria_id": categoria_id,
            "q": q,
        },
    )
    if cambios:
        messages.success(request, f"Usuarios delegados renombrados: {len(cambios)}.")
        resumen = ", ".join(f"{item['antes']} -> {item['despues']}" for item in cambios[:10])
        messages.info(request, resumen)
        if len(cambios) > 10:
            messages.info(request, f"Y {len(cambios) - 10} cambio(s) mas.")
    else:
        messages.warning(request, "No hubo usuarios para renombrar en los equipos visibles.")
    return redirect(f"{reverse('gestion_equipos')}?q={quote(q)}&categoria={quote(categoria_id)}")


@login_required
@user_passes_test(es_editor_torneo)
@require_POST
def gestion_equipos_permisos_delegados_masivo(request):
    torneo = torneo_actual(request)
    if not puede_gestionar_torneo(request, torneo, "editar"):
        return denegar_permiso_torneo()

    q = request.POST.get("q", "")
    categoria_id = request.POST.get("categoria", "")
    opciones_validas = {"MANTENER", "HABILITAR", "DESHABILITAR"}
    editar = (request.POST.get("permiso_editar") or "MANTENER").upper()
    fotos = (request.POST.get("permiso_fotos") or "MANTENER").upper()
    if editar not in opciones_validas or fotos not in opciones_validas:
        messages.error(request, "Selecciona opciones válidas para los permisos.")
        return redirect(f"{reverse('gestion_equipos')}?q={quote(q)}&categoria={quote(categoria_id)}")
    if editar == "MANTENER" and fotos == "MANTENER":
        messages.warning(request, "No seleccionaste ningún cambio de permisos.")
        return redirect(f"{reverse('gestion_equipos')}?q={quote(q)}&categoria={quote(categoria_id)}")

    equipos = equipos_gestion_filtrados(torneo, q, categoria_id).filter(responsable__isnull=False)
    cambios = {}
    if editar != "MANTENER":
        cambios["delegado_puede_editar_equipo"] = editar == "HABILITAR"
    if fotos != "MANTENER":
        cambios["delegado_puede_cargar_fotos_jugadores"] = fotos == "HABILITAR"

    cantidad = equipos.update(**cambios)
    registrar_actividad(
        request,
        "PERMISOS_DELEGADOS_MASIVO",
        torneo=torneo,
        descripcion=f"Actualizó permisos de delegados para {cantidad} equipo(s).",
        datos={
            "equipos": cantidad,
            "categoria_id": categoria_id,
            "q": q,
            "permiso_editar": editar,
            "permiso_fotos": fotos,
        },
    )
    messages.success(request, f"Permisos actualizados para {cantidad} equipo(s) con delegado asignado.")
    return redirect(f"{reverse('gestion_equipos')}?q={quote(q)}&categoria={quote(categoria_id)}")


@login_required
@user_passes_test(es_editor_torneo)
def gestion_equipo_nuevo(request):
    torneo = torneo_actual(request)
    if not puede_gestionar_torneo(request, torneo, "editar"):
        return denegar_permiso_torneo()
    form = EquipoForm(request.POST or None, request.FILES or None, torneo=torneo)

    if request.method == "POST" and form.is_valid():
        equipo = form.save(commit=False)
        aplicar_imagen_cloudinary(
            equipo,
            "escudo",
            request.POST.get("imagen_cloudinary"),
            request.FILES.get("escudo"),
        )
        equipo.save()
        form.save_m2m()
        registrar_actividad(request, "CREAR", equipo, descripcion=f"Creo equipo {equipo.nombre}.")
        messages.success(request, "Equipo creado correctamente.")
        return redirect("gestion_equipo_editar", equipo_id=equipo.id)

    return render(request, "gestion/formulario.html", {
        "titulo": "Nuevo equipo",
        "form": form,
        "volver_url": "gestion_equipos",
        "cloudinary_images": listar_imagenes_cloudinary(torneo=torneo),
        "cloudinary_label": "Seleccionar escudo existente de Cloudinary",
        "agrupar_cuerpo_tecnico": True,
    })


@login_required
@user_passes_test(es_editor_torneo)
def gestion_equipo_editar(request, equipo_id):
    equipo = get_object_or_404(equipos_gestionables_para_usuario(request), id=equipo_id)
    torneo_equipo = equipo.categoria.torneo if equipo.categoria_id else None
    if not puede_gestionar_torneo(request, torneo_equipo, "editar"):
        return denegar_permiso_torneo()
    form = EquipoForm(request.POST or None, request.FILES or None, instance=equipo, torneo=torneo_equipo)
    jugadores = equipo.jugadores.order_by("dorsal", "nombres")

    if request.method == "POST" and form.is_valid():
        equipo = form.save(commit=False)
        aplicar_imagen_cloudinary(
            equipo,
            "escudo",
            request.POST.get("imagen_cloudinary"),
            request.FILES.get("escudo"),
        )
        equipo.save()
        form.save_m2m()
        registrar_actividad(request, "EDITAR", equipo, descripcion=f"Actualizo equipo {equipo.nombre}.")
        messages.success(request, "Equipo actualizado correctamente.")
        return redirect("gestion_equipo_editar", equipo_id=equipo.id)

    return render(request, "gestion/equipo_formulario.html", {
        "titulo": f"Editar equipo: {equipo.nombre}",
        "form": form,
        "equipo": equipo,
        "jugadores": jugadores,
        "estados_jugador": Jugador.ESTADOS,
        "volver_url": "gestion_equipos",
        "cloudinary_images": listar_imagenes_cloudinary(torneo=torneo_equipo),
        "cloudinary_label": "Seleccionar escudo existente de Cloudinary",
        "agrupar_cuerpo_tecnico": True,
    })


@login_required
@user_passes_test(es_editor_torneo)
def gestion_equipo_reinscribir(request, equipo_id):
    equipo = get_object_or_404(Equipo.objects.select_related("categoria", "categoria__torneo"), id=equipo_id)
    if not puede_gestionar_torneo(request, equipo.categoria.torneo if equipo.categoria_id else None, "editar"):
        return denegar_permiso_torneo()

    jugadores = list(equipo.jugadores.order_by("estado", "dorsal", "nombres"))
    form = EquipoReinscripcionForm(
        request.POST or None,
        user=request.user,
        equipo_origen=equipo,
    )

    if request.method == "POST" and form.is_valid():
        categoria_destino = form.cleaned_data["categoria_destino"]
        if not puede_gestionar_torneo(request, categoria_destino.torneo, "editar"):
            return denegar_permiso_torneo()

        seleccionados = set(request.POST.getlist("jugadores"))
        incluir_retirados = form.cleaned_data["copiar_jugadores_retirados"]
        jugadores_a_copiar = [
            jugador for jugador in jugadores
            if str(jugador.id) in seleccionados and (incluir_retirados or jugador.estado != "RETIRADO")
        ]

        with transaction.atomic():
            nuevo_equipo = Equipo.objects.create(
                nombre=equipo.nombre,
                categoria=categoria_destino,
                responsable=equipo.responsable if form.cleaned_data["conservar_delegado"] else None,
                acceso_delegado_hasta=equipo.acceso_delegado_hasta if form.cleaned_data["conservar_acceso_delegado"] else None,
                delegado=equipo.delegado,
                foto_delegado=equipo.foto_delegado,
                administrador_app=equipo.administrador_app,
                telefono_administrador_app=equipo.telefono_administrador_app,
                foto_administrador_app=equipo.foto_administrador_app,
                telefono=equipo.telefono,
                director_tecnico=equipo.director_tecnico,
                foto_director_tecnico=equipo.foto_director_tecnico,
                telefono_dt=equipo.telefono_dt,
                asistente_tecnico=equipo.asistente_tecnico,
                foto_asistente_tecnico=equipo.foto_asistente_tecnico,
                telefono_at=equipo.telefono_at,
                escudo=equipo.escudo,
                activo=True,
            )
            copiados = 0
            omitidos = []
            for jugador in jugadores_a_copiar:
                nuevo_jugador = Jugador(
                    equipo=nuevo_equipo,
                    dorsal=jugador.dorsal,
                    nombres=jugador.nombres,
                    cedula=jugador.cedula,
                    fecha_nacimiento=jugador.fecha_nacimiento,
                    telefono=jugador.telefono,
                    estado="ACTIVO" if jugador.estado == "RETIRADO" else jugador.estado,
                    foto=jugador.foto,
                    es_foraneo=jugador.es_foraneo,
                )
                try:
                    nuevo_jugador.save()
                    copiados += 1
                except Exception as exc:
                    omitidos.append(f"{jugador.nombres}: {exc}")

        registrar_actividad(
            request,
            "REINSCRIBIR_EQUIPO",
            nuevo_equipo,
            torneo=categoria_destino.torneo,
            descripcion=f"Reinscribio {equipo.nombre} desde {equipo.categoria.nombre} hacia {categoria_destino.nombre}. Jugadores copiados: {copiados}.",
            datos={
                "equipo_origen_id": equipo.id,
                "equipo_nuevo_id": nuevo_equipo.id,
                "categoria_destino_id": categoria_destino.id,
                "jugadores_copiados": copiados,
                "omitidos": omitidos[:20],
            },
        )
        messages.success(request, f"Equipo reinscrito en {categoria_destino.nombre}. Jugadores copiados: {copiados}.")
        for error in omitidos[:5]:
            messages.warning(request, f"Omitido: {error}")
        if len(omitidos) > 5:
            messages.warning(request, f"Hay {len(omitidos) - 5} jugador(es) omitidos adicionales.")
        return redirect("gestion_equipo_editar", equipo_id=nuevo_equipo.id)

    return render(request, "gestion/equipo_reinscribir.html", {
        "titulo": f"Reinscribir equipo: {equipo.nombre}",
        "equipo": equipo,
        "form": form,
        "jugadores": jugadores,
        "volver_url": "gestion_equipos",
    })


@login_required
@user_passes_test(es_editor_torneo)
@require_POST
def gestion_equipo_jugadores_guardar(request, equipo_id):
    equipo = get_object_or_404(equipos_gestionables_para_usuario(request), id=equipo_id)
    torneo_equipo = equipo.categoria.torneo if equipo.categoria_id else None
    if not puede_gestionar_torneo(request, torneo_equipo, "editar"):
        return denegar_permiso_torneo()

    jugadores = list(equipo.jugadores.all())
    errores = []
    actualizados = 0

    for jugador in jugadores:
        prefijo = f"jugador_{jugador.id}_"
        nombres = (request.POST.get(prefijo + "nombres") or "").strip()
        cedula = (request.POST.get(prefijo + "cedula") or "").strip()
        fecha_nacimiento = (request.POST.get(prefijo + "fecha_nacimiento") or "").strip()
        estado = request.POST.get(prefijo + "estado") or "ACTIVO"

        if not nombres or not cedula or not fecha_nacimiento:
            errores.append(f"{jugador.nombres}: nombre, cedula y fecha son obligatorios.")
            continue

        identidad_nueva = (cedula, str(fecha_nacimiento))
        identidad_actual = (jugador.cedula, jugador.fecha_nacimiento.isoformat())
        politica = politica_reemplazo_jugador(jugador)
        if politica["controlada"] and not politica["permitido_normal"] and identidad_nueva != identidad_actual:
            errores.append(f"{jugador.nombres}: identidad bloqueada; usa Reemplazar.")
            continue

        jugador.dorsal = request.POST.get(prefijo + "dorsal") or None
        jugador.nombres = normalizar_nombre_persona(nombres)
        jugador.cedula = cedula
        jugador.fecha_nacimiento = fecha_nacimiento
        jugador.estado = estado
        jugador.es_foraneo = request.POST.get(prefijo + "es_foraneo") == "on"

        try:
            jugador.save()
            actualizados += 1
        except Exception as exc:
            errores.append(f"{nombres}: {exc}")

    nuevo_nombre = (request.POST.get("nuevo_nombres") or "").strip()
    nuevo_cedula = (request.POST.get("nuevo_cedula") or "").strip()
    nuevo_fecha = (request.POST.get("nuevo_fecha_nacimiento") or "").strip()
    if nuevo_nombre or nuevo_cedula or nuevo_fecha:
        if not nuevo_nombre or not nuevo_cedula or not nuevo_fecha:
            errores.append("Para agregar jugador nuevo debes llenar nombre, cedula y fecha de nacimiento.")
        elif equipo.categoria.controlar_reemplazos_jugadores and tercera_fecha_iniciada(equipo):
            errores.append("El equipo ya inició su tercer partido. Solo se agregan jugadores mediante reemplazo por fuerza mayor.")
        else:
            nuevo = Jugador(
                equipo=equipo,
                dorsal=request.POST.get("nuevo_dorsal") or None,
                nombres=normalizar_nombre_persona(nuevo_nombre),
                cedula=nuevo_cedula,
                fecha_nacimiento=nuevo_fecha,
                estado=request.POST.get("nuevo_estado") or "ACTIVO",
                es_foraneo=request.POST.get("nuevo_es_foraneo") == "on",
            )
            try:
                nuevo.save()
                registrar_actividad(request, "CREAR", nuevo, descripcion=f"Agrego jugador {nuevo.nombres} al equipo {equipo.nombre}.")
                messages.success(request, f"Jugador agregado: {nuevo.nombres}.")
            except Exception as exc:
                errores.append(f"No se pudo agregar {nuevo_nombre}: {exc}")

    if actualizados:
        registrar_actividad(
            request,
            "EDITAR_PLANTILLA",
            equipo,
            descripcion=f"Actualizo plantilla de {equipo.nombre}. Jugadores actualizados: {actualizados}.",
            datos={"actualizados": actualizados},
        )
        messages.success(request, f"Plantilla actualizada: {actualizados} jugador(es).")
    for error in errores[:8]:
        messages.error(request, error)
    if len(errores) > 8:
        messages.error(request, f"Hay {len(errores) - 8} errores adicionales.")

    return redirect("gestion_equipo_editar", equipo_id=equipo.id)


@login_required
@user_passes_test(es_editor_torneo)
@require_POST
def gestion_equipo_eliminar(request, equipo_id):
    equipo = get_object_or_404(equipos_gestionables_para_usuario(request), id=equipo_id)
    torneo_equipo = equipo.categoria.torneo if equipo.categoria_id else None
    if not puede_gestionar_torneo(request, torneo_equipo, "editar"):
        return denegar_permiso_torneo()
    nombre = equipo.nombre
    registrar_actividad(request, "ELIMINAR", equipo, descripcion=f"Elimino equipo {nombre}.")
    imagenes = nombres_imagenes_instancias([equipo, *equipo.jugadores.all()])
    equipo.delete()
    programar_limpieza_imagenes(imagenes)
    messages.success(request, f"Equipo eliminado: {nombre}.")
    return redirect("gestion_equipos")


ESTADOS_PARTIDO_JUGADO = {"EN_JUEGO", "FINALIZADO", "SUSPENDIDO"}


def jugador_ya_piso_cancha(jugador):
    partidos_jugados = Q(partido__estado__in=ESTADOS_PARTIDO_JUGADO)
    return (
        AlineacionPartido.objects.filter(partidos_jugados, jugador=jugador, rol="TITULAR").exists()
        or SustitucionPartido.objects.filter(jugador_entra=jugador).exists()
        or Gol.objects.filter(jugador=jugador).exists()
        or Tarjeta.objects.filter(jugador=jugador).exists()
    )


def tercera_fecha_iniciada(equipo):
    """Bloquea tras iniciar el tercer partido propio, aunque haya descansos en el fixture."""
    partidos = Partido.objects.filter(
        categoria=equipo.categoria,
        fase="GRUPOS",
    ).filter(Q(equipo_local=equipo) | Q(equipo_visitante=equipo))
    return partidos.filter(
        Q(estado__in=ESTADOS_PARTIDO_JUGADO) | Q(inicio_en_vivo__isnull=False)
    ).count() >= 3


def cupos_inscripcion_ocupados(equipo):
    """Cuenta cupos históricos; un reemplazo formal conserva un único cupo."""
    salientes_reemplazados = ReemplazoJugador.objects.filter(
        equipo=equipo,
    ).values_list("jugador_saliente_id", flat=True)
    return Jugador.objects.filter(equipo=equipo).exclude(
        id__in=salientes_reemplazados,
    ).count()


def limite_inscripcion_equipo(equipo):
    torneo = equipo.categoria.torneo if equipo and equipo.categoria_id else None
    if torneo and "COPA SAN JORGE" in limpiar_texto_excel(torneo.nombre).upper():
        return None
    return 30


def fase_final_iniciada(categoria):
    return Partido.objects.filter(categoria=categoria).exclude(fase="GRUPOS").filter(
        Q(estado__in=ESTADOS_PARTIDO_JUGADO) | Q(inicio_en_vivo__isnull=False)
    ).exists()


def politica_reemplazo_jugador(jugador):
    categoria = jugador.equipo.categoria
    if not categoria.controlar_reemplazos_jugadores:
        return {"controlada": False, "permitido_normal": True, "requiere_fuerza_mayor": False, "bloqueado": False}
    if fase_final_iniciada(categoria):
        return {"controlada": True, "permitido_normal": False, "requiere_fuerza_mayor": False, "bloqueado": True}
    requiere_fuerza = tercera_fecha_iniciada(jugador.equipo) or jugador_ya_piso_cancha(jugador)
    return {
        "controlada": True,
        "permitido_normal": not requiere_fuerza,
        "requiere_fuerza_mayor": requiere_fuerza,
        "bloqueado": False,
    }


@login_required
@user_passes_test(es_editor_torneo)
def gestion_jugadores(request):
    torneo = torneo_actual(request)
    if usuario_solo_descarga_planillas(request.user, torneo):
        return denegar_permiso_torneo()
    categorias = Categoria.objects.order_by("nombre")
    equipos = Equipo.objects.select_related("categoria").order_by("categoria__nombre", "nombre")
    jugadores = Jugador.objects.select_related("equipo", "equipo__categoria").order_by(
        "equipo__categoria__nombre",
        "equipo__nombre",
        "dorsal",
        "nombres",
    )
    reemplazos = ReemplazoJugador.objects.select_related(
        "equipo", "categoria", "jugador_saliente", "jugador_entrante", "autorizado_por"
    )
    if torneo:
        categorias = categorias.filter(torneo=torneo)
        equipos = equipos.filter(categoria__torneo=torneo)
        jugadores = jugadores.filter(equipo__categoria__torneo=torneo)
        reemplazos = reemplazos.filter(categoria__torneo=torneo)
    q = request.GET.get("q", "").strip()
    categoria_id = request.GET.get("categoria", "").strip()
    equipo_id = request.GET.get("equipo", "").strip()

    if q:
        jugadores = jugadores.filter(Q(nombres__icontains=q) | Q(cedula__icontains=q))

    if categoria_id:
        jugadores = jugadores.filter(equipo__categoria_id=categoria_id)
        reemplazos = reemplazos.filter(categoria_id=categoria_id)

    if equipo_id:
        jugadores = jugadores.filter(equipo_id=equipo_id)
        reemplazos = reemplazos.filter(equipo_id=equipo_id)

    return render(request, "gestion/jugadores.html", {
        "jugadores": jugadores,
        "categorias": categorias,
        "equipos": equipos,
        "q": q,
        "categoria_id": categoria_id,
        "equipo_id": equipo_id,
        "filtros_url": request.get_full_path(),
        "reemplazos": reemplazos[:50],
    })


@login_required
@user_passes_test(es_editor_torneo)
def descargar_jugadores_inscritos(request):
    """Descarga los jugadores que continúan inscritos, agrupados por equipo."""
    torneo = torneo_actual(request)
    if usuario_solo_descarga_planillas(request.user, torneo):
        return denegar_permiso_torneo()

    categoria_id = request.GET.get("categoria", "").strip()
    equipo_id = request.GET.get("equipo", "").strip()
    jugadores = Jugador.objects.select_related(
        "equipo", "equipo__categoria", "equipo__categoria__torneo"
    ).exclude(estado="RETIRADO").order_by(
        "equipo__categoria__nombre", "equipo__nombre", "dorsal", "nombres"
    )
    if torneo:
        jugadores = jugadores.filter(equipo__categoria__torneo=torneo)
    if categoria_id:
        jugadores = jugadores.filter(equipo__categoria_id=categoria_id)
    if equipo_id:
        jugadores = jugadores.filter(equipo_id=equipo_id)

    libro = Workbook()
    hoja = libro.active
    hoja.title = "Jugadores inscritos"
    encabezados = [
        "#", "Categoría", "Equipo", "Dorsal", "Jugador", "Cédula",
        "Fecha de nacimiento", "Teléfono", "Estado", "Foráneo",
    ]
    hoja.append(encabezados)
    for celda in hoja[1]:
        celda.font = Font(bold=True, color="FFFFFF")
        celda.fill = PatternFill("solid", fgColor="0B7A3E")

    consecutivos = defaultdict(int)
    for jugador in jugadores:
        consecutivos[jugador.equipo_id] += 1
        hoja.append([
            consecutivos[jugador.equipo_id],
            jugador.equipo.categoria.nombre,
            jugador.equipo.nombre,
            jugador.dorsal or "",
            jugador.nombres,
            jugador.cedula,
            jugador.fecha_nacimiento.strftime("%d/%m/%Y"),
            jugador.telefono or "",
            jugador.get_estado_display(),
            "SÍ" if jugador.es_foraneo else "NO",
        ])

    hoja.freeze_panes = "A2"
    hoja.auto_filter.ref = hoja.dimensions
    for columna, ancho in {
        "A": 7, "B": 22, "C": 28, "D": 10, "E": 36,
        "F": 18, "G": 22, "H": 18, "I": 15, "J": 12,
    }.items():
        hoja.column_dimensions[columna].width = ancho

    salida = BytesIO()
    libro.save(salida)
    salida.seek(0)
    contenido = salida.getvalue()
    nombre_archivo = "JUGADORES_INSCRITOS"
    if equipo_id:
        equipos_nombre = Equipo.objects.filter(id=equipo_id)
        if torneo:
            equipos_nombre = equipos_nombre.filter(categoria__torneo=torneo)
        equipo = equipos_nombre.first()
        if equipo:
            nombre_archivo += f"_{slugify(equipo.nombre).replace('-', '_').upper()}"
    nombre_archivo += ".xlsx"
    content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    if request.GET.get("app") == "1":
        parametros_archivo = request.GET.copy()
        parametros_archivo.pop("app", None)
        parametros_archivo.pop("volver", None)
        archivo_url = request.build_absolute_uri(reverse("descargar_jugadores_inscritos"))
        if parametros_archivo:
            archivo_url = f"{archivo_url}?{parametros_archivo.urlencode()}"
        return respuesta_archivo_descarga_app(
            request,
            contenido,
            nombre_archivo,
            content_type,
            request.GET.get("volver") or reverse("gestion_jugadores"),
            archivo_url,
        )

    respuesta = HttpResponse(contenido, content_type=content_type)
    respuesta["Content-Disposition"] = f'attachment; filename="{nombre_archivo}"'
    return respuesta


@login_required
@user_passes_test(es_editor_torneo)
def gestion_jugador_reemplazar(request, jugador_id):
    torneo = torneo_actual(request)
    if not puede_gestionar_torneo(request, torneo, "editar"):
        return denegar_permiso_torneo()
    jugadores = Jugador.objects.select_related("equipo", "equipo__categoria")
    if torneo:
        jugadores = jugadores.filter(equipo__categoria__torneo=torneo)
    jugador = get_object_or_404(jugadores, id=jugador_id, estado="ACTIVO")
    politica = politica_reemplazo_jugador(jugador)
    volver_url = url_retorno_gestion(request, "gestion_jugadores")

    if not politica["controlada"]:
        messages.error(request, "Activa primero el control de reemplazos en la categoría.")
        return redirect(volver_url)
    if politica["bloqueado"]:
        messages.error(request, "La primera fase ya terminó. No se permiten reemplazos en fases finales.")
        return redirect(volver_url)

    form = ReemplazoJugadorForm(
        request.POST or None,
        request.FILES or None,
        fuerza_mayor=politica["requiere_fuerza_mayor"],
    )
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            nuevo = Jugador(
                equipo=jugador.equipo,
                nombres=form.cleaned_data["nombres"],
                cedula=form.cleaned_data["cedula"],
                fecha_nacimiento=form.cleaned_data["fecha_nacimiento"],
                dorsal=form.cleaned_data.get("dorsal"),
                telefono=form.cleaned_data.get("telefono"),
                es_foraneo=form.cleaned_data.get("es_foraneo", False),
                foto=form.cleaned_data.get("foto"),
            )
            try:
                nuevo.full_clean()
            except Exception as exc:
                form.add_error(None, str(exc))
            else:
                nuevo.save()
                jugador.estado = "RETIRADO"
                jugador.save(update_fields=["estado"])
                reemplazo = ReemplazoJugador.objects.create(
                    categoria=jugador.equipo.categoria,
                    equipo=jugador.equipo,
                    jugador_saliente=jugador,
                    jugador_entrante=nuevo,
                    es_fuerza_mayor=politica["requiere_fuerza_mayor"],
                    motivo=form.cleaned_data.get("motivo") or "",
                    justificacion=form.cleaned_data.get("justificacion") or "",
                    soporte=form.cleaned_data.get("soporte"),
                    autorizado_por=request.user,
                )
                registrar_actividad(
                    request,
                    "REEMPLAZAR_JUGADOR",
                    nuevo,
                    descripcion=(
                        f"Reemplazó a {jugador.nombres} por {nuevo.nombres} en {jugador.equipo.nombre}. "
                        + ("Fuerza mayor soportada." if reemplazo.es_fuerza_mayor else "Antes del tercer partido, sin participación previa.")
                    ),
                    datos={"saliente_id": jugador.id, "entrante_id": nuevo.id, "fuerza_mayor": reemplazo.es_fuerza_mayor},
                )
                messages.success(request, f"Reemplazo registrado: {jugador.nombres} por {nuevo.nombres}.")
                return redirect(volver_url)

    return render(request, "gestion/reemplazar_jugador.html", {
        "jugador": jugador,
        "form": form,
        "requiere_fuerza_mayor": politica["requiere_fuerza_mayor"],
        "volver_href": volver_url,
    })


@login_required
@user_passes_test(es_editor_torneo)
def gestion_jugador_nuevo(request):
    torneo = torneo_actual(request)
    if not puede_gestionar_torneo(request, torneo, "editar"):
        return denegar_permiso_torneo()
    ingreso_excepcional = request.GET.get("excepcional") == "1" or bool(
        request.POST.get("ingreso_excepcional_admin")
    )
    form = JugadorForm(
        request.POST or None,
        request.FILES or None,
        torneo=torneo,
        permitir_ingreso_excepcional=ingreso_excepcional,
        initial={"ingreso_excepcional_admin": ingreso_excepcional},
    )
    volver_url = url_retorno_gestion(request, "gestion_jugadores")

    if request.method == "POST" and form.is_valid():
        equipo_destino = form.cleaned_data.get("equipo")
        bloqueado_por_fecha = bool(
            equipo_destino
            and equipo_destino.categoria.controlar_reemplazos_jugadores
            and tercera_fecha_iniciada(equipo_destino)
        )
        if bloqueado_por_fecha and fase_final_iniciada(equipo_destino.categoria):
            form.add_error("equipo", "La primera fase terminó. No se permiten ingresos excepcionales.")
        elif bloqueado_por_fecha and not ingreso_excepcional:
            form.add_error(
                "equipo",
                "Este equipo ya inició su tercer partido. Usa Ingreso excepcional si la omisión fue causada por el administrador de la app.",
            )
        limite_jugadores = limite_inscripcion_equipo(equipo_destino) if equipo_destino else 30
        if limite_jugadores is not None and equipo_destino and cupos_inscripcion_ocupados(equipo_destino) >= limite_jugadores:
            form.add_error(
                "equipo",
                f"El equipo ya ocupó sus {limite_jugadores} cupos históricos. La fuerza mayor no amplía el límite.",
            )
        if form.errors:
            return render(request, "gestion/formulario.html", {
                "titulo": "Ingreso excepcional" if ingreso_excepcional else "Nuevo jugador",
                "form": form, "volver_url": "gestion_jugadores",
                "volver_href": volver_url, "cloudinary_images": listar_imagenes_cloudinary(torneo=torneo),
                "cloudinary_label": "Seleccionar foto existente de Cloudinary",
                "mensaje_ingreso_excepcional": ingreso_excepcional,
            })
        jugador = form.save(commit=False)
        aplicar_imagen_cloudinary(
            jugador,
            "foto",
            request.POST.get("imagen_cloudinary"),
            request.FILES.get("foto"),
        )
        jugador.save()
        form.save_m2m()
        if ingreso_excepcional:
            soporte = form.cleaned_data["soporte_excepcional"]
            extension = os.path.splitext(soporte.name or "")[1].lower()
            ruta_soporte = default_storage.save(
                f"ingresos_excepcionales/{timezone.now():%Y/%m}/{uuid.uuid4().hex}{extension}",
                soporte,
            )
            url_soporte = default_storage.url(ruta_soporte)
            justificacion = form.cleaned_data["justificacion_excepcional"].strip()
            SolicitudValidacion.objects.create(
                tipo="JUGADOR",
                estado="VALIDADO",
                torneo=torneo,
                equipo=equipo_destino,
                jugador=jugador,
                creado_por=request.user,
                resuelto_por=request.user,
                resuelto_en=timezone.now(),
                titulo=f"Ingreso excepcional: {jugador.nombres}",
                descripcion=justificacion,
                datos={
                    "causa": "ERROR_ADMIN_APP",
                    "responsabilidad_equipo": False,
                    "soporte": url_soporte,
                },
            )
            registrar_actividad(
                request,
                "INGRESO_EXCEPCIONAL_JUGADOR",
                jugador,
                descripcion=f"Autorizó ingreso excepcional de {jugador.nombres} por error del administrador de la app.",
                datos={"causa": "ERROR_ADMIN_APP", "soporte": url_soporte},
            )
            messages.success(request, "Jugador inscrito excepcionalmente con soporte y auditoría.")
        else:
            registrar_actividad(request, "CREAR", jugador, descripcion=f"Creó jugador {jugador.nombres}.")
            messages.success(request, "Jugador creado correctamente.")
        return redirect(f"{reverse('gestion_jugador_editar', args=[jugador.id])}?volver={quote(volver_url, safe='')}")

    return render(request, "gestion/formulario.html", {
        "titulo": "Ingreso excepcional" if ingreso_excepcional else "Nuevo jugador",
        "form": form,
        "volver_url": "gestion_jugadores",
        "volver_href": volver_url,
        "cloudinary_images": listar_imagenes_cloudinary(torneo=torneo),
        "cloudinary_label": "Seleccionar foto existente de Cloudinary",
        "mensaje_ingreso_excepcional": ingreso_excepcional,
    })


@login_required
@user_passes_test(es_editor_torneo)
def gestion_jugador_editar(request, jugador_id):
    torneo = torneo_actual(request)
    if not puede_gestionar_torneo(request, torneo, "editar"):
        return denegar_permiso_torneo()
    jugadores = Jugador.objects.select_related("equipo", "equipo__categoria")
    if torneo:
        jugadores = jugadores.filter(equipo__categoria__torneo=torneo)
    jugador = get_object_or_404(jugadores, id=jugador_id)
    volver_url = url_retorno_gestion(request, "gestion_jugadores")
    form = JugadorForm(request.POST or None, request.FILES or None, instance=jugador, torneo=torneo)

    identidad_original = (jugador.equipo_id, jugador.cedula, jugador.fecha_nacimiento)
    if request.method == "POST" and form.is_valid():
        equipo_nuevo = form.cleaned_data.get("equipo")
        identidad_nueva = (
            equipo_nuevo.id if equipo_nuevo else None,
            form.cleaned_data.get("cedula"),
            form.cleaned_data.get("fecha_nacimiento"),
        )
        politica = politica_reemplazo_jugador(jugador)
        if politica["controlada"] and not politica["permitido_normal"] and identidad_nueva != identidad_original:
            form.add_error(None, "La identidad del jugador está bloqueada. Usa la opción Reemplazar.")
            return render(request, "gestion/formulario.html", {
                "titulo": f"Editar jugador: {jugador.nombres}", "form": form,
                "volver_url": "gestion_jugadores", "volver_href": volver_url,
                "cloudinary_images": listar_imagenes_cloudinary(torneo=torneo),
                "cloudinary_label": "Seleccionar foto existente de Cloudinary",
            })
        jugador = form.save(commit=False)
        aplicar_imagen_cloudinary(
            jugador,
            "foto",
            request.POST.get("imagen_cloudinary"),
            request.FILES.get("foto"),
        )
        jugador.save()
        form.save_m2m()
        registrar_actividad(request, "EDITAR", jugador, descripcion=f"Actualizo jugador {jugador.nombres}.")
        messages.success(request, "Jugador actualizado correctamente.")
        return redirect(volver_url)

    return render(request, "gestion/formulario.html", {
        "titulo": f"Editar jugador: {jugador.nombres}",
        "form": form,
        "volver_url": "gestion_jugadores",
        "volver_href": volver_url,
        "cloudinary_images": listar_imagenes_cloudinary(torneo=torneo),
        "cloudinary_label": "Seleccionar foto existente de Cloudinary",
    })


@login_required
@user_passes_test(es_editor_torneo)
@require_POST
def gestion_jugador_eliminar(request, jugador_id):
    torneo = torneo_actual(request)
    if not puede_gestionar_torneo(request, torneo, "editar"):
        return denegar_permiso_torneo()
    jugadores = Jugador.objects.select_related("equipo", "equipo__categoria")
    if torneo:
        jugadores = jugadores.filter(equipo__categoria__torneo=torneo)
    jugador = get_object_or_404(jugadores, id=jugador_id)
    volver_url = url_retorno_gestion(request, "gestion_jugadores")
    politica = politica_reemplazo_jugador(jugador)
    if politica["controlada"] and not politica["permitido_normal"]:
        messages.error(
            request,
            "No se puede eliminar este jugador. Usa Reemplazar para tramitar la fuerza mayor y conservar su historial.",
        )
        return redirect(volver_url)
    nombre = jugador.nombres
    if jugador_ya_piso_cancha(jugador):
        messages.error(
            request,
            "No se puede eliminar este jugador porque ya pisó cancha. Usa Reemplazar para conservar su historial.",
        )
        return redirect(volver_url)
    registrar_actividad(request, "ELIMINAR", jugador, descripcion=f"Eliminó al jugador {nombre} sin participación.")
    imagenes = nombres_imagenes_instancias([jugador])
    jugador.delete()
    programar_limpieza_imagenes(imagenes)
    messages.success(request, f"Jugador eliminado: {nombre}.")
    return redirect(volver_url)


@login_required
@user_passes_test(es_editor_torneo)
def gestion_importar_planilla(request):
    torneo = torneo_actual(request)
    if not puede_gestionar_torneo(request, torneo, "editar"):
        return denegar_permiso_torneo()

    if request.method == "POST":
        archivo = request.FILES.get("archivo_excel")

        if not archivo:
            messages.error(request, "Selecciona un archivo Excel.")
            return redirect("gestion_importar_planilla")

        try:
            workbook = load_workbook(archivo, data_only=True)
            hoja = obtener_hoja_planilla_excel(workbook)

            categoria_nombre = limpiar_texto_excel(hoja["D3"].value)
            equipo_nombre = limpiar_texto_excel(hoja["I3"].value)
            delegado = limpiar_texto_excel(hoja["D4"].value)
            telefono_delegado = limpiar_cedula_excel(hoja["I4"].value)
            ultima_fila_jugadores, integrantes, formato_con_cuerpo_tecnico = estructura_planilla_inscripcion(hoja)
            dt = integrantes.get("DT", {})
            at = integrantes.get("AT", {})
            ac = integrantes.get("AC", {})
            director_tecnico = dt.get("nombre", "")
            cedula_dt = dt.get("cedula", "")
            telefono_dt = dt.get("telefono", "")
            asistente_tecnico = at.get("nombre", "")
            cedula_at = at.get("cedula", "")
            telefono_at = at.get("telefono", "")
            auxiliar_campo = ac.get("nombre", "")
            cedula_ac = ac.get("cedula", "")
            telefono_ac = ac.get("telefono", "")
            administrador_app = "" if formato_con_cuerpo_tecnico else limpiar_texto_excel(hoja["C41"].value)
            telefono_administrador_app = "" if formato_con_cuerpo_tecnico else limpiar_cedula_excel(hoja["H41"].value)

            if not categoria_nombre:
                messages.error(request, "No se encontró la categoría en la celda D3.")
                return redirect("gestion_importar_planilla")

            if not equipo_nombre:
                messages.error(request, "No se encontró el equipo en la celda I3.")
                return redirect("gestion_importar_planilla")

            categorias = Categoria.objects.filter(nombre__iexact=categoria_nombre)
            if torneo:
                categorias = categorias.filter(torneo=torneo)
            categoria = categorias.first()

            if not categoria:
                messages.error(request, f"No existe la categoría: {categoria_nombre}. Créala primero.")
                return redirect("gestion_importar_planilla")

            equipo, _ = Equipo.objects.get_or_create(
                nombre=equipo_nombre.upper(),
                categoria=categoria,
                defaults={"activo": True},
            )

            equipo.delegado = delegado.upper() if delegado else equipo.delegado
            equipo.telefono = telefono_delegado or equipo.telefono
            equipo.director_tecnico = director_tecnico.upper() if director_tecnico else equipo.director_tecnico
            equipo.cedula_dt = cedula_dt or equipo.cedula_dt
            equipo.telefono_dt = telefono_dt or equipo.telefono_dt
            equipo.asistente_tecnico = asistente_tecnico.upper() if asistente_tecnico else equipo.asistente_tecnico
            equipo.cedula_at = cedula_at or equipo.cedula_at
            equipo.telefono_at = telefono_at or equipo.telefono_at
            if categoria.torneo and categoria.torneo.habilitar_auxiliar_campo:
                equipo.auxiliar_campo = auxiliar_campo.upper() if auxiliar_campo else equipo.auxiliar_campo
                equipo.cedula_ac = cedula_ac or equipo.cedula_ac
                equipo.telefono_ac = telefono_ac or equipo.telefono_ac
            equipo.administrador_app = administrador_app.upper() if administrador_app else equipo.administrador_app
            equipo.telefono_administrador_app = telefono_administrador_app or equipo.telefono_administrador_app
            equipo.activo = True
            equipo.save()

            creados = 0
            actualizados = 0
            omitidos = 0
            eliminados = 0
            errores = []
            cedulas_importadas = set()
            planilla_inicial_pendiente = not Jugador.objects.filter(equipo=equipo).exists()
            bloquear_altas_por_fecha_tres = (
                categoria.controlar_reemplazos_jugadores
                and tercera_fecha_iniciada(equipo)
                and not planilla_inicial_pendiente
            )
            es_copa_san_jorge = bool(
                categoria.torneo_id
                and "COPA SAN JORGE" in limpiar_texto_excel(categoria.torneo.nombre).upper()
            )
            limite_jugadores = None if (formato_con_cuerpo_tecnico and es_copa_san_jorge) else 30
            cedulas_en_planilla = {
                clave_documento_jugador(hoja[f"H{fila}"].value)
                for fila in range(8, ultima_fila_jugadores + 1)
                if clave_documento_jugador(hoja[f"H{fila}"].value)
            }
            jugadores_por_cedula = defaultdict(list)
            jugadores_otra_equipo_por_cedula = defaultdict(list)
            for registrado in Jugador.objects.select_related("equipo").filter(equipo__categoria=categoria):
                clave = clave_documento_jugador(registrado.cedula)
                if registrado.equipo_id == equipo.id:
                    jugadores_por_cedula[clave].append(registrado)
                else:
                    jugadores_otra_equipo_por_cedula[clave].append(registrado)
            candidatos_eliminar = list(
                Jugador.objects.select_related("equipo", "equipo__categoria").filter(
                    equipo=equipo, estado="ACTIVO"
                )
            )
            candidatos_eliminar = [
                candidato for candidato in candidatos_eliminar
                if clave_documento_jugador(candidato.cedula) not in cedulas_en_planilla
            ]
            bloqueados_planilla = []
            eliminables_planilla = []
            for candidato in candidatos_eliminar:
                politica = politica_reemplazo_jugador(candidato)
                if politica["controlada"] and not politica["permitido_normal"]:
                    bloqueados_planilla.append(candidato)
                else:
                    eliminables_planilla.append(candidato)
            cupos_ocupados = cupos_inscripcion_ocupados(equipo)
            cupos_proyectados = cupos_ocupados - len(eliminables_planilla)
            cupos_disponibles = max(0, limite_jugadores - cupos_proyectados) if limite_jugadores is not None else None

            for fila in range(8, ultima_fila_jugadores + 1):
                nombre = limpiar_texto_excel(hoja[f"C{fila}"].value)
                dorsal = limpiar_entero_excel(hoja[f"D{fila}"].value)
                dia = hoja[f"E{fila}"].value
                mes = hoja[f"F{fila}"].value
                anio = hoja[f"G{fila}"].value
                cedula = clave_documento_jugador(hoja[f"H{fila}"].value)

                if not nombre and not cedula:
                    continue

                if not nombre:
                    omitidos += 1
                    errores.append(f"Fila {fila}: falta el nombre del jugador.")
                    continue

                if not cedula:
                    omitidos += 1
                    errores.append(f"Fila {fila}: falta la cédula de {nombre}.")
                    continue

                fecha_nacimiento = construir_fecha_excel(dia, mes, anio)

                if not fecha_nacimiento:
                    omitidos += 1
                    errores.append(f"Fila {fila}: fecha de nacimiento inválida para {nombre}.")
                    continue

                coincidencias_equipo = jugadores_por_cedula[cedula]
                if len(coincidencias_equipo) > 1:
                    omitidos += 1
                    errores.append(
                        f"Fila {fila}: {nombre} tiene varias inscripciones con la misma cédula "
                        "en este equipo. Revisa esos registros antes de importar."
                    )
                    continue
                jugador_existente_equipo = coincidencias_equipo[0] if coincidencias_equipo else None
                if jugador_existente_equipo and jugador_existente_equipo.estado == "RETIRADO":
                    cedulas_importadas.add(cedula)
                    omitidos += 1
                    errores.append(
                        f"Fila {fila}: {jugador_existente_equipo.nombres} permanece retirado. "
                        "La importación no reactiva jugadores retirados."
                    )
                    continue
                if bloquear_altas_por_fecha_tres and not jugador_existente_equipo:
                    omitidos += 1
                    errores.append(
                        f"Fila {fila}: {nombre} no fue agregado porque {equipo.nombre} ya inició su tercer partido. "
                        "Los nuevos ingresos deben tramitarse mediante reemplazo por fuerza mayor."
                    )
                    continue

                if jugador_existente_equipo and jugador_ya_piso_cancha(jugador_existente_equipo):
                    cedulas_importadas.add(cedula)
                    if fecha_nacimiento != jugador_existente_equipo.fecha_nacimiento:
                        omitidos += 1
                        errores.append(
                            f"Fila {fila}: no se modificó la fecha de nacimiento de {jugador_existente_equipo.nombres} "
                            "porque ya pisó cancha."
                        )
                        continue
                    jugador_existente_equipo.dorsal = dorsal
                    jugador_existente_equipo.nombres = normalizar_nombre_persona(nombre)
                    jugador_existente_equipo.save(update_fields=["dorsal", "nombres"])
                    actualizados += 1
                    continue

                jugador_misma_categoria = next(iter(jugadores_otra_equipo_por_cedula[cedula]), None)
                if jugador_misma_categoria:
                    omitidos += 1
                    errores.append(
                        f"Fila {fila}: {nombre} ya esta inscrito en {jugador_misma_categoria.equipo.nombre} "
                        f"para {categoria.nombre}."
                    )
                    continue

                requiere_cupo = not jugador_existente_equipo or jugador_existente_equipo.estado != "ACTIVO"
                if requiere_cupo and cupos_disponibles is not None and cupos_disponibles <= 0:
                    omitidos += 1
                    errores.append(
                        f"Fila {fila}: {nombre} no fue inscrito por falta de cupo. "
                        f"Este formato permite máximo {limite_jugadores} jugadores activos."
                    )
                    continue

                if jugador_existente_equipo:
                    jugador_existente_equipo.dorsal = dorsal
                    jugador_existente_equipo.nombres = normalizar_nombre_persona(nombre)
                    jugador_existente_equipo.fecha_nacimiento = fecha_nacimiento
                    jugador_existente_equipo.estado = "ACTIVO"
                    jugador_existente_equipo.save(update_fields=[
                        "dorsal", "nombres", "fecha_nacimiento", "estado",
                    ])
                    creado = False
                else:
                    nuevo = Jugador.objects.create(
                        equipo=equipo, cedula=cedula, dorsal=dorsal,
                        nombres=normalizar_nombre_persona(nombre),
                        fecha_nacimiento=fecha_nacimiento,
                    )
                    jugadores_por_cedula[cedula].append(nuevo)
                    creado = True
                cedulas_importadas.add(cedula)

                if creado:
                    creados += 1
                else:
                    actualizados += 1
                if requiere_cupo and cupos_disponibles is not None:
                    cupos_disponibles -= 1

            if cedulas_importadas:
                for candidato in eliminables_planilla:
                    cantidad, _ = Jugador.objects.filter(id=candidato.id).delete()
                    eliminados += cantidad
                for candidato in bloqueados_planilla:
                    if jugador_ya_piso_cancha(candidato):
                        motivo_bloqueo = "ya pisó cancha"
                    else:
                        motivo_bloqueo = "la plantilla quedó protegida después del tercer partido del equipo"
                    errores.append(
                        f"{candidato.nombres} no se retiró porque {motivo_bloqueo}. "
                        "Permanece ocupando un cupo."
                    )

            messages.success(
                request,
                f"Planilla importada: {equipo.nombre} / {categoria.nombre}. Nuevos: {creados}. Actualizados: {actualizados}. Eliminados: {eliminados}. Omitidos: {omitidos}.",
            )
            registrar_actividad(
                request,
                "IMPORTAR_PLANILLA",
                equipo,
                descripcion=f"Importo planilla de {equipo.nombre}. Nuevos: {creados}. Actualizados: {actualizados}. Eliminados: {eliminados}. Omitidos: {omitidos}.",
                datos={"creados": creados, "actualizados": actualizados, "eliminados": eliminados, "omitidos": omitidos},
            )

            for error in errores[:50]:
                messages.warning(request, error)

            if len(errores) > 50:
                messages.warning(request, f"Hay {len(errores) - 50} advertencias adicionales.")

            return redirect("gestion_jugadores")

        except Exception as exc:
            messages.error(request, f"No se pudo importar la planilla: {exc}")
            return redirect("gestion_importar_planilla")

    return render(request, "gestion/importar_planilla.html")


@login_required
@user_passes_test(es_editor_torneo)
def gestion_partidos(request):
    torneo = torneo_actual(request)
    permisos = permisos_torneo_usuario(request.user, torneo)
    puede_editar = bool(permisos and permisos.puede_editar)
    puede_programar = bool(permisos and permisos.puede_programar)
    puede_validar = bool(permisos and permisos.puede_validar)
    puede_descargar_planillas = bool(permisos and getattr(permisos, "puede_descargar_planillas", False))
    categorias = Categoria.objects.order_by("nombre")
    if torneo:
        categorias = categorias.filter(torneo=torneo)

    partidos = ordenar_partidos_gestion(
        Partido.objects.select_related("categoria", "equipo_local", "equipo_visitante").prefetch_related("planilleros")
    )
    if torneo:
        partidos = partidos.filter(categoria__torneo=torneo)

    fechas_fixture = sorted(
        {
            valor.strip()
            for valor in partidos.exclude(numero_fecha__isnull=True)
            .exclude(numero_fecha="")
            .values_list("numero_fecha", flat=True)
            if valor and valor.strip()
        },
        key=clave_orden_fecha_fixture,
    )

    q = request.GET.get("q", "").strip()
    categoria_id = request.GET.get("categoria", "").strip()
    estado = request.GET.get("estado", "").strip()
    fecha_fixture = request.GET.get("fecha_fixture", "").strip()

    if q:
        partidos = partidos.filter(
            Q(equipo_local__nombre__icontains=q) |
            Q(equipo_visitante__nombre__icontains=q) |
            Q(cancha__icontains=q)
        )
    if categoria_id:
        partidos = partidos.filter(categoria_id=categoria_id)
    if estado:
        partidos = partidos.filter(estado=estado)
    if fecha_fixture:
        partidos = partidos.filter(numero_fecha=fecha_fixture)

    partidos = list(partidos)
    partidos.sort(key=clave_orden_partido_gestion)

    categoria_ids = {partido.categoria_id for partido in partidos}
    grupos_por_categoria = defaultdict(set)
    for cat_id, grupo in Partido.objects.filter(
        categoria_id__in=categoria_ids,
    ).exclude(
        grupo__isnull=True,
    ).exclude(
        grupo="",
    ).values_list("categoria_id", "grupo"):
        grupos_por_categoria[cat_id].add(grupo.strip().upper())
    for partido in partidos:
        partido.mostrar_grupo_gestion = len(grupos_por_categoria[partido.categoria_id]) > 1

    return render(request, "gestion/partidos.html", {
        "partidos": partidos,
        "categorias": categorias,
        "estados": Partido.ESTADOS,
        "q": q,
        "categoria_id": categoria_id,
        "estado": estado,
        "fecha_fixture": fecha_fixture,
        "fechas_fixture": fechas_fixture,
        "puede_editar": puede_editar,
        "puede_programar": puede_programar,
        "puede_validar": puede_validar,
        "puede_descargar_planillas": puede_descargar_planillas,
        "planilleros_disponibles": User.objects.filter(is_active=True, is_staff=False).order_by("first_name", "last_name", "username"),
    })


FRANJAS_PARTIDOS = (
    (5, 16, "Sáb 4 p. m."), (5, 18, "Sáb 6 p. m."), (5, 20, "Sáb 8 p. m."),
    (6, 8, "Dom 8 a. m."), (6, 10, "Dom 10 a. m."), (6, 12, "Dom 12 m."),
    (6, 14, "Dom 2 p. m."), (6, 16, "Dom 4 p. m."), (6, 18, "Dom 6 p. m."),
    (1, 18, "Mar 6 p. m."), (1, 20, "Mar 8 p. m."),
    (2, 18, "Mié 6 p. m."), (2, 20, "Mié 8 p. m."),
)


@login_required
@user_passes_test(es_editor_torneo)
def gestion_franjas_partidos(request):
    torneo = torneo_actual(request)
    permisos = permisos_torneo_usuario(request.user, torneo)
    if not permisos or not (permisos.puede_editar or permisos.puede_programar or permisos.puede_validar):
        return denegar_permiso_torneo()

    categorias = Categoria.objects.filter(torneo=torneo).order_by("nombre") if torneo else Categoria.objects.order_by("nombre")
    equipos = Equipo.objects.select_related("categoria").filter(categoria__in=categorias).order_by("categoria__nombre", "nombre")
    categoria_id = request.GET.get("categoria", "").strip()
    equipo_id = request.GET.get("equipo", "").strip()
    if categoria_id:
        equipos = equipos.filter(categoria_id=categoria_id)

    partidos = Partido.objects.select_related("equipo_local", "equipo_visitante").filter(categoria__in=categorias).filter(
        Q(estado__in=("EN_JUEGO", "FINALIZADO", "DECIDIDO_COMITE"))
        | Q(segundos_acumulados__gt=0)
        | Q(inicio_en_vivo__isnull=False)
    )
    if categoria_id:
        partidos = partidos.filter(categoria_id=categoria_id)

    horas_por_dia = defaultdict(list)
    for dia, hora, _ in FRANJAS_PARTIDOS:
        horas_por_dia[dia].append(hora)
    conteos = defaultdict(lambda: defaultdict(int))
    otros = defaultdict(list)
    for partido in partidos:
        dia = partido.fecha.weekday() if partido.fecha else None
        hora_franja = max((hora for hora in horas_por_dia[dia] if partido.hora and hora <= partido.hora.hour), default=None)
        if hora_franja is not None:
            clave = (dia, hora_franja)
            conteos[partido.equipo_local_id][clave] += 1
            conteos[partido.equipo_visitante_id][clave] += 1
        else:
            horario = f"{partido.fecha.strftime('%d/%m/%Y')} {formatear_hora_12(partido.hora)}" if partido.fecha and partido.hora else "Sin horario"
            otros[partido.equipo_local_id].append(f"{horario} vs {partido.equipo_visitante.nombre}")
            otros[partido.equipo_visitante_id].append(f"{horario} vs {partido.equipo_local.nombre}")

    equipos_filas = equipos.filter(id=equipo_id) if equipo_id else equipos
    filas = []
    for equipo in equipos_filas:
        cantidades = [conteos[equipo.id][(dia, hora)] for dia, hora, _ in FRANJAS_PARTIDOS]
        filas.append({
            "equipo": equipo, "cantidades": cantidades,
            "otros": otros[equipo.id], "total": sum(cantidades) + len(otros[equipo.id]),
        })

    if request.GET.get("descargar") == "1":
        libro = Workbook()
        hoja = libro.active
        hoja.title = "Horarios jugados"
        hoja.append(["Categoría", "Equipo", *[etiqueta for _, _, etiqueta in FRANJAS_PARTIDOS], "Otros horarios", "Total"])
        for celda in hoja[1]:
            celda.font = Font(bold=True, color="FFFFFF")
            celda.fill = PatternFill("solid", fgColor="0B7A3E")
        for fila in filas:
            hoja.append([
                fila["equipo"].categoria.nombre, fila["equipo"].nombre,
                *fila["cantidades"], len(fila["otros"]), fila["total"],
            ])
            for celda in hoja[hoja.max_row][2:2 + len(FRANJAS_PARTIDOS)]:
                if celda.value == 1:
                    celda.fill = PatternFill("solid", fgColor="14532D")
                    celda.font = Font(bold=True, color="FFFFFF")
        hoja.freeze_panes = "C2"
        hoja.auto_filter.ref = hoja.dimensions
        hoja.column_dimensions["A"].width = 24
        hoja.column_dimensions["B"].width = 32
        for columna in hoja.iter_cols(min_col=3, max_col=hoja.max_column):
            hoja.column_dimensions[columna[0].column_letter].width = 17

        detalle = libro.create_sheet("Otros horarios")
        detalle.append(["Categoría", "Equipo", "Partido y horario registrado"])
        for celda in detalle[1]:
            celda.font = Font(bold=True, color="FFFFFF")
            celda.fill = PatternFill("solid", fgColor="0B7A3E")
        for fila in filas:
            for partido in fila["otros"]:
                detalle.append([fila["equipo"].categoria.nombre, fila["equipo"].nombre, partido])
        for letra, ancho in {"A": 24, "B": 32, "C": 62}.items():
            detalle.column_dimensions[letra].width = ancho
        detalle.freeze_panes = "A2"

        salida = BytesIO()
        libro.save(salida)
        contenido = salida.getvalue()
        nombre_torneo = slugify(torneo.nombre).replace("-", "_").upper() if torneo else "TODOS"
        nombre_archivo = f"HORARIOS_JUGADOS_{nombre_torneo}.xlsx"
        content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        if request.GET.get("app") == "1":
            parametros_archivo = request.GET.copy()
            parametros_archivo.pop("app", None)
            parametros_archivo.pop("volver", None)
            archivo_url = request.build_absolute_uri(reverse("gestion_franjas_partidos"))
            if parametros_archivo:
                archivo_url += f"?{parametros_archivo.urlencode()}"
            return respuesta_archivo_descarga_app(
                request, contenido, nombre_archivo, content_type,
                request.GET.get("volver") or reverse("gestion_franjas_partidos"), archivo_url,
            )
        respuesta = HttpResponse(contenido, content_type=content_type)
        respuesta["Content-Disposition"] = f'attachment; filename="{nombre_archivo}"'
        return respuesta

    return render(request, "gestion/franjas_partidos.html", {
        "torneo": torneo, "categorias": categorias, "equipos": equipos,
        "categoria_id": categoria_id, "equipo_id": equipo_id,
        "franjas": [etiqueta for _, _, etiqueta in FRANJAS_PARTIDOS], "filas": filas,
    })


def construir_reporte_jugadores_cancha(torneo, categoria_id="", equipo_id="", incluir_sin_participar=False):
    """Agrupa la evidencia de participación real de cada jugador por partido."""
    jugadores_qs = Jugador.objects.select_related("equipo", "equipo__categoria")
    if torneo:
        jugadores_qs = jugadores_qs.filter(equipo__categoria__torneo=torneo)
    if categoria_id:
        jugadores_qs = jugadores_qs.filter(equipo__categoria_id=categoria_id)
    if equipo_id:
        jugadores_qs = jugadores_qs.filter(equipo_id=equipo_id)

    partidos = Partido.objects.filter(estado__in=ESTADOS_PARTIDO_JUGADO)
    if torneo:
        partidos = partidos.filter(categoria__torneo=torneo)
    if categoria_id:
        partidos = partidos.filter(categoria_id=categoria_id)
    if equipo_id:
        partidos = partidos.filter(Q(equipo_local_id=equipo_id) | Q(equipo_visitante_id=equipo_id))
    partidos = partidos.select_related("categoria", "equipo_local", "equipo_visitante")
    partidos_por_id = {partido.id: partido for partido in partidos}
    if not partidos_por_id and not incluir_sin_participar:
        return []

    participaciones = defaultdict(lambda: defaultdict(set))
    ids_partidos = list(partidos_por_id)

    for alineacion in AlineacionPartido.objects.filter(
        partido_id__in=ids_partidos, rol="TITULAR"
    ).select_related("jugador", "equipo"):
        participaciones[alineacion.jugador_id][alineacion.partido_id].add("Titular")

    for sustitucion in SustitucionPartido.objects.filter(
        partido_id__in=ids_partidos
    ).select_related("jugador_entra", "equipo"):
        participaciones[sustitucion.jugador_entra_id][sustitucion.partido_id].add("Ingresó")

    for modelo, etiqueta in ((Gol, "Gol"), (Tarjeta, "Tarjeta")):
        for evento in modelo.objects.filter(partido_id__in=ids_partidos).only("partido_id", "jugador_id"):
            if evento.jugador_id:
                participaciones[evento.jugador_id][evento.partido_id].add(etiqueta)

    if not incluir_sin_participar:
        jugadores_qs = jugadores_qs.filter(id__in=participaciones)
    jugadores = {jugador.id: jugador for jugador in jugadores_qs}
    filas = []
    for jugador_id, jugador in jugadores.items():
        partidos_jugador = participaciones.get(jugador_id, {})
        detalles = []
        for partido_id, evidencias in partidos_jugador.items():
            partido = partidos_por_id[partido_id]
            detalles.append({
                "partido": partido,
                "orden": (partido.fecha, partido.hora, partido.id),
                "fecha_fixture": etiqueta_fecha(partido.numero_fecha) if partido.numero_fecha else partido.get_fase_display(),
                "fecha": partido.fecha,
                "rival": (
                    partido.equipo_visitante.nombre
                    if partido.equipo_local_id == jugador.equipo_id
                    else partido.equipo_local.nombre
                ),
                "evidencia": ", ".join(sorted(evidencias)),
            })
        detalles.sort(key=lambda item: item["orden"])
        filas.append({
            "jugador": jugador,
            "categoria": jugador.equipo.categoria,
            "equipo": jugador.equipo,
            "partidos": detalles,
            "total_partidos": len(detalles),
            "piso_cancha": bool(detalles),
            "primera_participacion": detalles[0]["fecha"] if detalles else None,
            "ultima_participacion": detalles[-1]["fecha"] if detalles else None,
        })
    return sorted(
        filas,
        key=lambda fila: (
            fila["categoria"].nombre.casefold(),
            fila["equipo"].nombre.casefold(),
            fila["jugador"].nombres.casefold(),
        ),
    )


@login_required
@user_passes_test(es_editor_torneo)
def gestion_jugadores_cancha(request):
    torneo = torneo_actual(request)
    categoria_id = request.GET.get("categoria", "").strip()
    equipo_id = request.GET.get("equipo", "").strip()
    categorias = Categoria.objects.order_by("nombre")
    equipos = Equipo.objects.select_related("categoria").order_by("categoria__nombre", "nombre")
    if torneo:
        categorias = categorias.filter(torneo=torneo)
        equipos = equipos.filter(categoria__torneo=torneo)
    if categoria_id:
        equipos = equipos.filter(categoria_id=categoria_id)
    return render(request, "gestion/jugadores_cancha.html", {
        "filas": construir_reporte_jugadores_cancha(torneo, categoria_id, equipo_id),
        "categorias": categorias,
        "equipos": equipos,
        "categoria_id": categoria_id,
        "equipo_id": equipo_id,
    })


@login_required
@user_passes_test(es_editor_torneo)
def descargar_jugadores_cancha(request):
    torneo = torneo_actual(request)
    categoria_id = request.GET.get("categoria", "").strip()
    equipo_id = request.GET.get("equipo", "").strip()
    filas = construir_reporte_jugadores_cancha(
        torneo, categoria_id, equipo_id, incluir_sin_participar=True
    )
    libro = Workbook()
    hoja = libro.active
    hoja.title = "Participación cancha"
    hoja.append(["Categoría", "Equipo", "Dorsal", "Jugador", "Cédula", "Pisó cancha", "Partidos", "Primera participación", "Última participación", "Detalle"])
    for celda in hoja[1]:
        celda.font = Font(bold=True, color="FFFFFF")
        celda.fill = PatternFill("solid", fgColor="0B7A3E")
    for fila in filas:
        detalle = " | ".join(
            f'{item["fecha_fixture"]} - {item["fecha"].strftime("%d/%m/%Y")} vs {item["rival"]} ({item["evidencia"]})'
            for item in fila["partidos"]
        )
        hoja.append([
            fila["categoria"].nombre,
            fila["equipo"].nombre,
            fila["jugador"].dorsal or "",
            fila["jugador"].nombres,
            fila["jugador"].cedula,
            "SÍ" if fila["piso_cancha"] else "NO",
            fila["total_partidos"],
            fila["primera_participacion"].strftime("%d/%m/%Y") if fila["primera_participacion"] else "",
            fila["ultima_participacion"].strftime("%d/%m/%Y") if fila["ultima_participacion"] else "",
            detalle,
        ])
    for columna, ancho in {"A": 22, "B": 26, "C": 10, "D": 34, "E": 18, "F": 14, "G": 12, "H": 20, "I": 20, "J": 70}.items():
        hoja.column_dimensions[columna].width = ancho
    salida = BytesIO()
    libro.save(salida)
    salida.seek(0)
    contenido = salida.getvalue()
    nombre_archivo = "PARTICIPACION_JUGADORES_EN_CANCHA.xlsx"
    content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    if request.GET.get("app") == "1":
        parametros_archivo = request.GET.copy()
        parametros_archivo.pop("app", None)
        parametros_archivo.pop("volver", None)
        archivo_url = request.build_absolute_uri(reverse("descargar_jugadores_cancha"))
        if parametros_archivo:
            archivo_url = f"{archivo_url}?{parametros_archivo.urlencode()}"
        return respuesta_archivo_descarga_app(
            request,
            contenido,
            nombre_archivo,
            content_type,
            request.GET.get("volver") or reverse("gestion_jugadores_cancha"),
            archivo_url,
        )
    respuesta = HttpResponse(
        contenido,
        content_type=content_type,
    )
    respuesta["Content-Disposition"] = f'attachment; filename="{nombre_archivo}"'
    return respuesta


@login_required
@user_passes_test(es_editor_torneo)
@require_POST
def gestion_partidos_asignar_planillero(request):
    torneo = torneo_actual(request)
    if not puede_gestionar_torneo(request, torneo, "programar"):
        return denegar_permiso_torneo()
    partido_ids = request.POST.getlist("partidos")
    planillero_id = request.POST.get("planillero")
    accion = request.POST.get("accion", "asignar")
    if accion not in {"asignar", "quitar"}:
        messages.error(request, "Acción de planillero no válida.")
        return redirect("gestion_partidos")
    if not partido_ids or not planillero_id:
        messages.error(request, "Selecciona un planillero y al menos un partido.")
        return redirect("gestion_partidos")
    planillero = get_object_or_404(User, id=planillero_id, is_active=True, is_staff=False)
    partidos = Partido.objects.select_related("categoria", "equipo_local", "equipo_visitante").filter(id__in=partido_ids)
    if torneo:
        partidos = partidos.filter(categoria__torneo=torneo)
    modificados = 0
    for partido in partidos:
        estaba_asignado = partido.planilleros.filter(id=planillero.id).exists()
        if accion == "asignar" and not estaba_asignado:
            partido.planilleros.add(planillero)
            modificados += 1
            registrar_actividad(request, "ASIGNAR_PLANILLERO", partido, descripcion=f"Asignó a {planillero.get_full_name() or planillero.username} como planillero de {partido}.")
        elif accion == "quitar" and estaba_asignado:
            partido.planilleros.remove(planillero)
            modificados += 1
            registrar_actividad(request, "QUITAR_PLANILLERO", partido, descripcion=f"Quitó a {planillero.get_full_name() or planillero.username} como planillero de {partido}.")
    verbo = "retirado de" if accion == "quitar" else "asignado a"
    messages.success(request, f"Planillero {verbo} {modificados} partido(s).")
    siguiente = (request.POST.get("next") or "").strip()
    if siguiente and url_has_allowed_host_and_scheme(siguiente, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(siguiente)
    return redirect("gestion_partidos")


@login_required
@user_passes_test(es_editor_torneo)
def gestion_partido_nuevo(request):
    torneo = torneo_actual(request)
    if not puede_gestionar_torneo(request, torneo, "programar"):
        return denegar_permiso_torneo()
    form = PartidoProgramacionForm(request.POST or None, torneo=torneo)

    if request.method == "POST" and form.is_valid():
        partido = form.save()
        from django.utils import timezone

        if partido.estado == "EN_JUEGO" and not partido.inicio_en_vivo:
            partido.inicio_en_vivo = timezone.now()
            partido.save()
        registrar_actividad(request, "CREAR", partido, descripcion=f"Creo partido {partido.equipo_local} vs {partido.equipo_visitante}.")
        messages.success(request, "Partido creado correctamente.")
        return redirect("gestion_partido_editar", partido_id=partido.id)
        
    return render(request, "gestion/formulario.html", {
        "titulo": "Nuevo partido",
        "form": form,
        "volver_url": "gestion_partidos",
    })


@login_required
@user_passes_test(es_editor_torneo)
def gestion_partido_editar(request, partido_id):
    torneo = torneo_actual(request)
    if not puede_gestionar_torneo(request, torneo, "programar"):
        return denegar_permiso_torneo()
    volver_url = url_retorno_gestion(request, "gestion_partidos")
    partidos = Partido.objects.select_related("categoria", "equipo_local", "equipo_visitante")
    if torneo:
        partidos = partidos.filter(categoria__torneo=torneo)
    partido = get_object_or_404(partidos, id=partido_id)
    form = PartidoProgramacionForm(request.POST or None, instance=partido, torneo=torneo)

    if request.method == "POST" and form.is_valid():
        partido = form.save()
        if partido.estado_programacion == "SUGERIDA":
            partido.estado_programacion = "OFICIAL"
            partido.save(update_fields=["estado_programacion"])
        registrar_actividad(request, "PROGRAMAR", partido, descripcion=f"Programo partido {partido.equipo_local} vs {partido.equipo_visitante}.")
        messages.success(request, "Programacion actualizada correctamente.")
        return redirect(volver_url)

    return render(request, "gestion/formulario.html", {
        "titulo": f"Programar partido: {partido.equipo_local} vs {partido.equipo_visitante}",
        "form": form,
        "volver_url": "gestion_partidos",
        "volver_href": volver_url,
    })


@login_required
@user_passes_test(es_editor_torneo)
@require_POST
def gestion_partido_confirmar_programacion(request, partido_id):
    torneo = torneo_actual(request)
    if not puede_gestionar_torneo(request, torneo, "programar"):
        return denegar_permiso_torneo()
    partidos = Partido.objects.select_related("categoria", "equipo_local", "equipo_visitante")
    if torneo:
        partidos = partidos.filter(categoria__torneo=torneo)
    partido = get_object_or_404(partidos, id=partido_id)
    partido.estado_programacion = "OFICIAL"
    partido.save(update_fields=["estado_programacion"])
    registrar_actividad(
        request,
        "CONFIRMAR_PROGRAMACION",
        partido,
        descripcion=f"Confirmo programacion de {partido.equipo_local} vs {partido.equipo_visitante}.",
    )
    messages.success(request, f"Programacion oficial: {partido.equipo_local} vs {partido.equipo_visitante}.")
    return redirect(request.POST.get("next") or "gestion_partidos")


@login_required
@user_passes_test(es_editor_torneo)
@require_POST
def gestion_partido_eliminar(request, partido_id):
    torneo = torneo_actual(request)
    if not puede_gestionar_torneo(request, torneo, "programar"):
        return denegar_permiso_torneo()
    partidos = Partido.objects.select_related("categoria", "equipo_local", "equipo_visitante")
    if torneo:
        partidos = partidos.filter(categoria__torneo=torneo)
    partido = get_object_or_404(partidos, id=partido_id)
    descripcion = f"Elimino partido {partido.equipo_local} vs {partido.equipo_visitante}."
    datos = {
        "partido_id": partido.id,
        "categoria": partido.categoria.nombre if partido.categoria_id else "",
        "equipo_local": partido.equipo_local.nombre if partido.equipo_local_id else "",
        "equipo_visitante": partido.equipo_visitante.nombre if partido.equipo_visitante_id else "",
        "fecha": partido.fecha.isoformat() if partido.fecha else "",
        "hora": partido.hora.isoformat() if partido.hora else "",
        "estado": partido.estado,
        "numero_fecha": partido.numero_fecha or "",
        "grupo": partido.grupo or "",
        "fase": partido.fase,
    }
    registrar_actividad(request, "ELIMINAR", partido, descripcion=descripcion, datos=datos)
    partido.delete()
    messages.success(request, "Partido eliminado correctamente.")
    return redirect(request.POST.get("next") or "gestion_partidos")


@login_required
@user_passes_test(es_editor_torneo)
@require_POST
def gestion_partido_validar_estadisticas(request, partido_id):
    torneo = torneo_actual(request)
    if not puede_gestionar_torneo(request, torneo, "validar"):
        return denegar_permiso_torneo()
    partidos = Partido.objects.select_related("categoria", "equipo_local", "equipo_visitante")
    if torneo:
        partidos = partidos.filter(categoria__torneo=torneo)
    partido = get_object_or_404(partidos, id=partido_id)
    _validar_estadisticas_partido(partido, request.user)
    registrar_actividad(request, "VALIDAR_ESTADISTICAS", partido, descripcion=f"Valido estadisticas de {partido.equipo_local} vs {partido.equipo_visitante}.")
    messages.success(request, f"Estadisticas validadas: {partido.equipo_local} vs {partido.equipo_visitante}.")
    return redirect(request.POST.get("next") or "gestion_partidos")


@login_required
@user_passes_test(es_editor_torneo)
def gestion_importar_partidos(request):
    torneo = torneo_actual(request)
    if not puede_gestionar_torneo(request, torneo, "programar"):
        return denegar_permiso_torneo()

    if request.method == "POST":
        archivo = request.FILES.get("archivo_excel")

        if not archivo:
            messages.error(request, "Selecciona un archivo Excel.")
            return redirect("gestion_importar_partidos")

        try:
            workbook = load_workbook(archivo, data_only=True)
            hoja = workbook.active
            encabezados = {}

            for indice, celda in enumerate(hoja[1]):
                if celda.value:
                    encabezados[normalizar_encabezado_excel(celda.value)] = indice

            creados = 0
            actualizados = 0
            omitidos = 0
            errores = []
            planilleros_asignados = 0
            tiene_columna_planillero = encabezado_existe(
                encabezados,
                "planillero",
                "planilleros",
                "planillero_asignado",
                "planilleros_asignados",
                "usuario_planillero",
                "usuarios_planilleros",
            )

            for numero_fila, row in enumerate(hoja.iter_rows(min_row=2), start=2):
                categoria_nombre = limpiar_texto_excel(valor_por_encabezado(row, encabezados, "categoria", "categoría"))
                local_nombre = limpiar_texto_excel(valor_por_encabezado(row, encabezados, "equipo_local", "local", "equipo local"))
                visitante_nombre = limpiar_texto_excel(valor_por_encabezado(row, encabezados, "equipo_visitante", "visitante", "equipo visitante"))

                if not categoria_nombre and not local_nombre and not visitante_nombre:
                    continue

                if not categoria_nombre or not local_nombre or not visitante_nombre:
                    omitidos += 1
                    errores.append(f"Fila {numero_fila}: falta categoría, local o visitante.")
                    continue

                categorias = Categoria.objects.filter(nombre__iexact=categoria_nombre)
                if torneo:
                    categorias = categorias.filter(torneo=torneo)
                categoria = categorias.first()

                if not categoria:
                    omitidos += 1
                    errores.append(f"Fila {numero_fila}: no existe la categoría {categoria_nombre}.")
                    continue

                local = Equipo.objects.filter(nombre__iexact=local_nombre, categoria=categoria).first()
                visitante = Equipo.objects.filter(nombre__iexact=visitante_nombre, categoria=categoria).first()

                if not local:
                    omitidos += 1
                    errores.append(f"Fila {numero_fila}: no existe el equipo local {local_nombre} en {categoria.nombre}.")
                    continue

                if not visitante:
                    omitidos += 1
                    errores.append(f"Fila {numero_fila}: no existe el equipo visitante {visitante_nombre} en {categoria.nombre}.")
                    continue

                numero_fecha = limpiar_texto_excel(valor_por_encabezado(row, encabezados, "numero_fecha", "fecha fixture", "jornada")) or "1"
                grupo = limpiar_texto_excel(valor_por_encabezado(row, encabezados, "grupo")) or "SIN GRUPO"
                fase = limpiar_texto_excel(valor_por_encabezado(row, encabezados, "fase")) or "GRUPOS"
                cancha = limpiar_texto_excel(valor_por_encabezado(row, encabezados, "cancha"))
                estado = limpiar_texto_excel(valor_por_encabezado(row, encabezados, "estado")) or "PROGRAMADO"
                fecha_partido = construir_fecha_partido_excel(valor_por_encabezado(row, encabezados, "fecha", "fecha_partido", "dia", "día", "fecha calendario"))
                hora_partido = construir_hora_partido_excel(valor_por_encabezado(row, encabezados, "hora"))
                goles_local = limpiar_entero_excel(valor_por_encabezado(row, encabezados, "goles_local", "gl")) or 0
                goles_visitante = limpiar_entero_excel(valor_por_encabezado(row, encabezados, "goles_visitante", "gv")) or 0
                planilleros_excel = valor_por_encabezado(
                    row,
                    encabezados,
                    "planillero",
                    "planilleros",
                    "planillero_asignado",
                    "planilleros_asignados",
                    "usuario_planillero",
                    "usuarios_planilleros",
                )

                if fase not in dict(Partido.FASES):
                    fase = fase.upper().replace(" ", "_")

                if fase not in dict(Partido.FASES):
                    fase = "GRUPOS"

                if estado not in dict(Partido.ESTADOS):
                    estado = estado.upper().replace(" ", "_")

                if estado not in dict(Partido.ESTADOS):
                    estado = "PROGRAMADO"

                partido, creado = Partido.objects.update_or_create(
                    categoria=categoria,
                    fase=fase,
                    numero_fecha=numero_fecha,
                    equipo_local=local,
                    equipo_visitante=visitante,
                    defaults={
                        "fecha": fecha_partido or date.today(),
                        "hora": hora_partido or time(0, 0),
                        "estado": estado,
                        "estado_programacion": "MANUAL",
                        "grupo": grupo,
                        "cancha": cancha,
                        "goles_local": goles_local,
                        "goles_visitante": goles_visitante,
                    },
                )

                if creado:
                    creados += 1
                else:
                    actualizados += 1

                if tiene_columna_planillero and limpiar_texto_excel(planilleros_excel):
                    planilleros, planilleros_no_encontrados = buscar_planilleros_excel(planilleros_excel)
                    if planilleros:
                        partido.planilleros.set(planilleros)
                        planilleros_asignados += len(planilleros)
                    if planilleros_no_encontrados:
                        errores.append(
                            f"Fila {numero_fila}: planillero(s) no encontrado(s): {', '.join(planilleros_no_encontrados)}."
                        )

            messages.success(
                request,
                (
                    f"Partidos importados. Nuevos: {creados}. Actualizados: {actualizados}. "
                    f"Omitidos: {omitidos}. Planilleros asignados: {planilleros_asignados}."
                ),
            )
            registrar_actividad(
                request,
                "IMPORTAR_PARTIDOS",
                torneo=torneo,
                descripcion=(
                    f"Importo partidos. Nuevos: {creados}. Actualizados: {actualizados}. "
                    f"Omitidos: {omitidos}. Planilleros asignados: {planilleros_asignados}."
                ),
                datos={
                    "creados": creados,
                    "actualizados": actualizados,
                    "omitidos": omitidos,
                    "planilleros_asignados": planilleros_asignados,
                },
            )

            for error in errores[:50]:
                messages.warning(request, error)

            if len(errores) > 50:
                messages.warning(request, f"Hay {len(errores) - 50} advertencias adicionales.")

            return redirect("gestion_partidos")

        except Exception as exc:
            messages.error(request, f"No se pudo importar el archivo: {exc}")
            return redirect("gestion_importar_partidos")

    return render(request, "gestion/importar_partidos.html")


def _revision_partido_live(partido):
    datos = [
        partido.estado,
        partido.goles_local,
        partido.goles_visitante,
        partido.goles_local_penales,
        partido.goles_visitante_penales,
        partido.periodo_en_vivo,
        partido.cronometro_pausado,
        partido.segundos_acumulados,
        partido.inicio_en_vivo.isoformat() if partido.inicio_en_vivo else "",
        tuple(Gol.objects.filter(partido=partido).order_by("id").values_list(
            "id", "equipo_id", "jugador_id", "cantidad", "minuto", "es_penal", "es_autogol",
        )),
        tuple(Tarjeta.objects.filter(partido=partido).order_by("id").values_list(
            "id", "equipo_id", "jugador_id", "tipo", "minuto",
        )),
        tuple(SustitucionPartido.objects.filter(partido=partido).order_by("id").values_list(
            "id", "equipo_id", "jugador_sale_id", "jugador_entra_id", "minuto",
        )),
        tuple(AlineacionPartido.objects.filter(partido=partido).order_by("id").values_list(
            "id", "equipo_id", "jugador_id", "rol", "posicion_cancha",
        )),
        tuple(CobroPenal.objects.filter(partido=partido).order_by("id").values_list(
            "id", "equipo_id", "jugador_id", "orden", "convertido",
        )),
    ]
    return hashlib.sha256(repr(datos).encode("utf-8")).hexdigest()


def revision_partido_live(request, partido_id):
    partidos = Partido.objects.select_related("categoria__torneo")
    if not request.user.is_authenticated:
        partidos = partidos.filter(categoria__torneo__visible_publico=True)
    partido = get_object_or_404(partidos, id=partido_id)
    revision = _revision_partido_live(partido)
    etag = f'"{revision}"'
    if request.GET.get("revision") == revision:
        respuesta = HttpResponse(status=204)
        respuesta["ETag"] = etag
        respuesta["Cache-Control"] = "private, no-cache, max-age=0"
        return respuesta
    respuesta = JsonResponse({
        "revision": revision,
        "estado": partido.estado,
    })
    respuesta["ETag"] = etag
    respuesta["Cache-Control"] = "private, no-cache, max-age=0"
    return respuesta


@login_required
@user_passes_test(es_editor_torneo)
@require_POST
def gestion_planilla_juego_eliminar(request, documento_id):
    torneo = torneo_actual(request)
    documento = get_object_or_404(
        Documento.objects.select_related("torneo", "partido").filter(tipo="PLANILLA_JUEGO"),
        id=documento_id,
    )
    if not torneo or documento.torneo_id != torneo.id or not usuario_puede_editar_torneo(request.user, documento.torneo):
        return HttpResponseForbidden("No tienes permiso para eliminar esta planilla.")

    archivo = documento.archivo
    titulo = documento.titulo
    partido_id = documento.partido_id or ""
    registrar_actividad(
        request,
        "ELIMINAR_PLANILLA_JUEGO",
        documento,
        torneo=documento.torneo,
        descripcion=f"Elimino la planilla de juego {titulo}.",
    )
    documento.delete()
    eliminar_documento_almacenamiento(archivo)
    messages.success(request, "Planilla eliminada correctamente. Ya puedes cargar la planilla correcta.")
    return redirect(f"{reverse('gestion_planillas_juego')}?{urlencode({'partido': partido_id})}")


def partido_live(request, partido_id):
    partidos = Partido.objects.select_related(
            "categoria",
            "categoria__torneo",
            "equipo_local",
            "equipo_visitante"
        )
    if not request.user.is_authenticated:
        partidos = partidos.filter(categoria__torneo__visible_publico=True)
    partido = get_object_or_404(partidos, id=partido_id)
    volver_url = request.GET.get("volver", "").strip()
    if volver_url and not url_has_allowed_host_and_scheme(
        volver_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        volver_url = ""
    if not volver_url:
        volver_url = f"{reverse('panel')}?torneo={partido.categoria.torneo_id}"

    goles = Gol.objects.filter(partido=partido).select_related("jugador", "equipo").order_by("minuto", "creado_en", "id")
    tarjetas = Tarjeta.objects.filter(partido=partido).select_related("jugador", "equipo").order_by("minuto", "creado_en", "id")
    tarjetas_cuerpo_tecnico = TarjetaCuerpoTecnico.objects.filter(partido=partido).select_related("equipo").order_by("minuto", "creado_en", "id")
    alineaciones = AlineacionPartido.objects.filter(partido=partido).select_related("jugador", "equipo").order_by("equipo__nombre", "rol", "jugador__nombres")
    sustituciones = SustitucionPartido.objects.filter(partido=partido).select_related("equipo", "jugador_sale", "jugador_entra").order_by("minuto", "creado_en", "id")
    cobros_penales = list(
        CobroPenal.objects.filter(partido=partido)
        .select_related("equipo", "jugador")
        .order_by("orden", "id")
    )
    for cobro in cobros_penales:
        cobro.jugador_resumen = nombre_resumen_jugador(cobro.jugador)
    sustituciones_local = sorted(
        (cambio for cambio in sustituciones if cambio.equipo_id == partido.equipo_local_id),
        key=lambda cambio: (cambio.minuto is not None, cambio.minuto or -1, cambio.creado_en or timezone.now(), cambio.id),
        reverse=True,
    )
    sustituciones_visitante = sorted(
        (cambio for cambio in sustituciones if cambio.equipo_id == partido.equipo_visitante_id),
        key=lambda cambio: (cambio.minuto is not None, cambio.minuto or -1, cambio.creado_en or timezone.now(), cambio.id),
        reverse=True,
    )
    for cambio in sustituciones:
        cambio.jugador_entra_corto = nombre_corto_jugador(cambio.jugador_entra)
        cambio.jugador_sale_corto = nombre_corto_jugador(cambio.jugador_sale)
        cambio.jugador_entra_edad = etiqueta_edad_jugador(cambio.jugador_entra, partido.categoria, partido.fecha)
        cambio.jugador_sale_edad = etiqueta_edad_jugador(cambio.jugador_sale, partido.categoria, partido.fecha)
        cambio.jugador_entra_foto = foto_jugador_url(cambio.jugador_entra)
        cambio.jugador_sale_foto = foto_jugador_url(cambio.jugador_sale)
        cambio.jugador_entra_iniciales = iniciales_jugador(cambio.jugador_entra)
        cambio.jugador_sale_iniciales = iniciales_jugador(cambio.jugador_sale)

    eventos_por_jugador = defaultdict(dict)

    def agregar_evento_jugador(jugador_id, tipo, titulo, cantidad=1):
        if not jugador_id:
            return
        eventos = eventos_por_jugador[jugador_id]
        if tipo in eventos:
            eventos[tipo].cantidad += cantidad
        else:
            eventos[tipo] = SimpleNamespace(
                tipo=tipo,
                titulo=titulo,
                cantidad=cantidad,
            )

    for gol in goles:
        if not gol.jugador_id:
            continue
        cantidad = max(gol.cantidad or 1, 1)
        es_autogol = bool(
            getattr(gol, "autogol", False)
            or getattr(gol, "es_autogol", False)
            or getattr(gol, "tipo", "") == "AUTOGOL"
        )
        es_penal = bool(getattr(gol, "es_penal", False))
        if es_autogol:
            tipo_gol = "autogol"
            titulo_gol = "Autogol"
        elif es_penal:
            tipo_gol = "penal"
            titulo_gol = "Gol de penal"
        else:
            tipo_gol = "gol"
            titulo_gol = "Gol"
        agregar_evento_jugador(gol.jugador_id, tipo_gol, titulo_gol, cantidad)

    for tarjeta in tarjetas:
        if not tarjeta.jugador_id:
            continue
        agregar_evento_jugador(
            tarjeta.jugador_id,
            "roja" if tarjeta.tipo == "ROJA" else "amarilla",
            tarjeta.get_tipo_display(),
        )

    for sustitucion in sustituciones:
        agregar_evento_jugador(sustitucion.jugador_sale_id, "sale", "Sustituido")
        agregar_evento_jugador(sustitucion.jugador_entra_id, "entra", "Ingreso")

    orden_ingreso_suplente = {}
    for indice, sustitucion in enumerate(sustituciones, start=1):
        orden_ingreso_suplente.setdefault(sustitucion.jugador_entra_id, indice)

    alineaciones_local = []
    alineaciones_visitante = []
    suplentes_local = []
    suplentes_visitante = []
    no_disponibles_local = []
    no_disponibles_visitante = []

    def item_alineacion_live(jugador, rol, posicion="", orden_ingreso=9999):
        return SimpleNamespace(
            jugador=jugador,
            nombre=jugador.nombres,
            nombre_corto=nombre_corto_jugador(jugador),
            dorsal=jugador.dorsal,
            rol=rol,
            posicion=posicion,
            foto=foto_jugador_url(jugador),
            iniciales=iniciales_jugador(jugador),
            etiqueta_edad=etiqueta_edad_jugador(jugador, partido.categoria, partido.fecha),
            eventos=list(eventos_por_jugador.get(jugador.id, {}).values()),
            orden_ingreso=orden_ingreso,
        )

    jugadores_con_alineacion = set()
    for alineacion in alineaciones:
        jugador = alineacion.jugador
        jugadores_con_alineacion.add(jugador.id)
        item = item_alineacion_live(
            jugador,
            alineacion.rol,
            alineacion.posicion_cancha,
            orden_ingreso_suplente.get(jugador.id, 9999),
        )
        if alineacion.equipo_id == partido.equipo_local_id:
            if alineacion.rol == "SUPLENTE":
                suplentes_local.append(item)
            elif alineacion.rol == "NO_DISPONIBLE":
                no_disponibles_local.append(item)
            else:
                alineaciones_local.append(item)
        elif alineacion.equipo_id == partido.equipo_visitante_id:
            if alineacion.rol == "SUPLENTE":
                suplentes_visitante.append(item)
            elif alineacion.rol == "NO_DISPONIBLE":
                no_disponibles_visitante.append(item)
            else:
                alineaciones_visitante.append(item)

    # Una sustitucion registrada demuestra que el jugador participo como
    # suplente, aunque no hubiera sido marcado manualmente en la alineacion.
    # Los titulares iniciales conservan su rol porque ya estan incluidos arriba.
    for sustitucion in sustituciones:
        jugador = sustitucion.jugador_entra
        if jugador.id in jugadores_con_alineacion:
            continue
        jugadores_con_alineacion.add(jugador.id)
        item = item_alineacion_live(
            jugador,
            "SUPLENTE",
            orden_ingreso=orden_ingreso_suplente.get(jugador.id, 9999),
        )
        if sustitucion.equipo_id == partido.equipo_local_id:
            suplentes_local.append(item)
        elif sustitucion.equipo_id == partido.equipo_visitante_id:
            suplentes_visitante.append(item)

    alineaciones_local = _ordenar_titulares_cancha(alineaciones_local)
    alineaciones_visitante = _ordenar_titulares_cancha(alineaciones_visitante)
    suplentes_local = sorted(suplentes_local, key=lambda item: (item.orden_ingreso, item.nombre_corto))
    suplentes_visitante = sorted(suplentes_visitante, key=lambda item: (item.orden_ingreso, item.nombre_corto))

    eventos_live = []
    orden = 0
    for gol in goles:
        orden += 1
        if gol.es_autogol:
            tipo_evento = "autogol"
            detalle_gol = "Autogol"
        elif gol.es_penal:
            tipo_evento = "gol"
            detalle_gol = "Gol de penal"
        else:
            tipo_evento = "gol"
            detalle_gol = f"{gol.cantidad} gol(es)" if gol.cantidad > 1 else "Gol"
        eventos_live.append(SimpleNamespace(
            tipo=tipo_evento,
            icono="\u26bd",
            minuto=gol.minuto,
            equipo_id=gol.equipo_id,
            texto=nombre_resumen_jugador(gol.jugador),
            detalle=detalle_gol,
            creado_en=gol.creado_en,
            orden=gol.id,
        ))

    for tarjeta in tarjetas:
        orden += 1
        eventos_live.append(SimpleNamespace(
            tipo="tarjeta",
            icono="🟥" if tarjeta.tipo == "ROJA" else "🟨",
            minuto=tarjeta.minuto,
            equipo_id=tarjeta.equipo_id,
            texto=nombre_resumen_jugador(tarjeta.jugador),
            detalle=tarjeta.get_tipo_display(),
            creado_en=tarjeta.creado_en,
            orden=tarjeta.id,
        ))

    for tarjeta in tarjetas_cuerpo_tecnico:
        eventos_live.append(SimpleNamespace(
            tipo="tarjeta",
            icono="🟥" if tarjeta.tipo == "ROJA" else "🟨",
            minuto=tarjeta.minuto,
            equipo_id=tarjeta.equipo_id,
            texto=f"{tarjeta.cargo_visible} {tarjeta.nombre}",
            detalle=tarjeta.equipo.nombre,
            creado_en=tarjeta.creado_en,
            orden=tarjeta.id,
        ))

    for sustitucion in sustituciones:
        orden += 1
        eventos_live.append(SimpleNamespace(
            tipo="sustitucion",
            icono="🔁",
            minuto=sustitucion.minuto,
            equipo_id=sustitucion.equipo_id,
            texto=nombre_resumen_jugador(sustitucion.jugador_entra),
            detalle=f"Sale {nombre_resumen_jugador(sustitucion.jugador_sale)}",
            jugador_entra=nombre_resumen_jugador(sustitucion.jugador_entra),
            jugador_sale=nombre_resumen_jugador(sustitucion.jugador_sale),
            creado_en=sustitucion.creado_en,
            orden=sustitucion.id,
        ))

    eventos_live = sorted(
        eventos_live,
        key=_clave_orden_evento_resumen,
        reverse=True,
    )
    eventos_live_grupos = _agrupar_eventos_resumen_live(eventos_live)

    respuesta = render(request, "partido_live.html", {
        "partido": partido,
        "escudo_local": escudo_url(partido.equipo_local),
        "escudo_visitante": escudo_url(partido.equipo_visitante),
        "fecha_inicio_live": partido.fecha.strftime("%Y-%m-%d") if partido.fecha else "",
        "hora_inicio_live": partido.hora.strftime("%H:%M") if partido.hora else "",
        "goles": goles,
        "tarjetas": tarjetas,
        "sustituciones": sustituciones,
        "sustituciones_local": sustituciones_local,
        "sustituciones_visitante": sustituciones_visitante,
        "alineaciones_local": alineaciones_local,
        "alineaciones_visitante": alineaciones_visitante,
        "suplentes_local": suplentes_local,
        "suplentes_visitante": suplentes_visitante,
        "no_disponibles_local": no_disponibles_local,
        "no_disponibles_visitante": no_disponibles_visitante,
        "cuerpo_tecnico_local": cuerpo_tecnico_live(partido.equipo_local),
        "cuerpo_tecnico_visitante": cuerpo_tecnico_live(partido.equipo_visitante),
        "eventos_live": eventos_live,
        "eventos_live_grupos": eventos_live_grupos,
        "cobros_penales": cobros_penales,
        "segundos_vivos": segundos_vivos_partido(partido),
        "volver_url": volver_url,
        "delegado_alineacion_url": url_alineacion_delegado_si_aplica(request.user, partido),
        "puede_diligenciar_partido": puede_diligenciar_partido(request.user, partido),
        "ganador_local": bool(partido.fase != "GRUPOS" and ganador_partido(partido) == partido.equipo_local),
        "ganador_visitante": bool(partido.fase != "GRUPOS" and ganador_partido(partido) == partido.equipo_visitante),
        "revision_live": _revision_partido_live(partido),
        "sin_puntos_ambos": partido_quedo_sin_puntos_ambos(partido),
    })
    respuesta["Cache-Control"] = "private, no-store, max-age=0"
    return respuesta
def _pausar_cronometro(partido):
    if partido.inicio_en_vivo:
        diferencia = timezone.now() - partido.inicio_en_vivo
        partido.segundos_acumulados += int(diferencia.total_seconds())

    partido.inicio_en_vivo = None
    partido.cronometro_pausado = True
    partido.save()


def _tanda_penales_definida(partido, cobros=None):
    cobros = list(cobros if cobros is not None else partido.cobros_penales.all())
    if not cobros:
        return (partido.goles_local_penales or 0) != (partido.goles_visitante_penales or 0)
    local = sum(1 for cobro in cobros if cobro.equipo_id == partido.equipo_local_id and cobro.convertido)
    visitante = sum(1 for cobro in cobros if cobro.equipo_id == partido.equipo_visitante_id and cobro.convertido)
    cantidad_local = sum(1 for cobro in cobros if cobro.equipo_id == partido.equipo_local_id)
    cantidad_visitante = len(cobros) - cantidad_local
    restantes_local = max(0, 5 - cantidad_local)
    restantes_visitante = max(0, 5 - cantidad_visitante)
    if (cantidad_local < 5 or cantidad_visitante < 5) and (
        local > visitante + restantes_visitante or visitante > local + restantes_local
    ):
        return True
    return cantidad_local == cantidad_visitante and cantidad_local >= 5 and local != visitante


def _equipo_turno_tanda(partido, cantidad_cobros):
    equipo_inicial = partido.equipo_inicia_penales
    if equipo_inicial_id := partido.equipo_inicia_penales_id:
        if equipo_inicial_id not in {partido.equipo_local_id, partido.equipo_visitante_id}:
            equipo_inicial = partido.equipo_local
    else:
        equipo_inicial = partido.equipo_local
    equipo_segundo = (
        partido.equipo_visitante
        if equipo_inicial.id == partido.equipo_local_id
        else partido.equipo_local
    )
    return equipo_inicial if cantidad_cobros % 2 == 0 else equipo_segundo


def _cobradores_disponibles_tanda(partido, equipo, cobros=None):
    """No permite repetir hasta que todos los jugadores que terminaron en cancha hayan cobrado."""
    ids_en_cancha = jugadores_actuales_en_cancha(partido, equipo)
    jugadores = list(
        Jugador.objects.filter(id__in=ids_en_cancha, equipo=equipo, estado="ACTIVO").order_by("nombres")
    )
    if not jugadores:
        return []
    cobros = list(cobros if cobros is not None else partido.cobros_penales.all())
    conteos = {jugador.id: 0 for jugador in jugadores}
    for cobro in cobros:
        if cobro.equipo_id == equipo.id and cobro.jugador_id in conteos:
            conteos[cobro.jugador_id] += 1
    ciclo_actual = min(conteos.values())
    return [jugador for jugador in jugadores if conteos[jugador.id] == ciclo_actual]


def _secuencia_cobradores_valida(partido, cobros, cobro_editado_id=None, jugador_nuevo_id=None):
    elegibles_por_equipo = {
        partido.equipo_local_id: set(jugadores_actuales_en_cancha(partido, partido.equipo_local)),
        partido.equipo_visitante_id: set(jugadores_actuales_en_cancha(partido, partido.equipo_visitante)),
    }
    return _secuencia_cobradores_valida_con_elegibles(
        cobros, elegibles_por_equipo, cobro_editado_id, jugador_nuevo_id
    )


def _secuencia_cobradores_valida_con_elegibles(
    cobros, elegibles_por_equipo, cobro_editado_id=None, jugador_nuevo_id=None
):
    for equipo_id, elegibles_originales in elegibles_por_equipo.items():
        elegibles = set(elegibles_originales)
        if not elegibles:
            return False
        conteos = {jugador_id: 0 for jugador_id in elegibles}
        cobros_equipo = [cobro for cobro in cobros if cobro.equipo_id == equipo_id]
        for cobro in cobros_equipo:
            jugador_id = jugador_nuevo_id if cobro.id == cobro_editado_id else cobro.jugador_id
            if jugador_id not in conteos or conteos[jugador_id] != min(conteos.values()):
                return False
            conteos[jugador_id] += 1
    return True


def _actualizar_marcador_tanda(partido):
    partido.goles_local_penales = partido.cobros_penales.filter(
        equipo=partido.equipo_local, convertido=True
    ).count()
    partido.goles_visitante_penales = partido.cobros_penales.filter(
        equipo=partido.equipo_visitante, convertido=True
    ).count()
    partido.save(update_fields=["goles_local_penales", "goles_visitante_penales"])


@login_required
@require_POST
def preparar_tanda_penales(request, partido_id):
    partido = get_object_or_404(Partido, id=partido_id)
    if not puede_diligenciar_partido(request.user, partido) or (partido.estado == "FINALIZADO" and not es_editor_torneo(request.user)):
        return denegar_partido_no_autorizado()
    if partido.fase not in FASES_ELIMINATORIAS:
        messages.error(request, "Los penales solo estan disponibles en fases finales.")
    elif partido.goles_local != partido.goles_visitante:
        messages.error(request, "El periodo de penales solo se activa si el partido termino empatado.")
    else:
        _pausar_cronometro(partido)
        partido.estado = "EN_JUEGO"
        partido.periodo_en_vivo = "PEN"
        partido.save(update_fields=["estado", "periodo_en_vivo"])
        messages.success(request, "Cronometro detenido. Selecciona el equipo que cobrara primero.")
    return redirect(f"{reverse('editor_partido_movil', args=[partido.id])}#cronometro-penales")


@login_required
@require_POST
def iniciar_tanda_penales(request, partido_id):
    partido = get_object_or_404(Partido, id=partido_id)
    if not puede_diligenciar_partido(request.user, partido) or (partido.estado == "FINALIZADO" and not es_editor_torneo(request.user)):
        return denegar_partido_no_autorizado()
    if partido.fase not in FASES_ELIMINATORIAS:
        messages.error(request, "La tanda de penales solo esta disponible en fases finales.")
    elif partido.goles_local != partido.goles_visitante:
        messages.error(request, "Solo se puede iniciar la tanda cuando el partido esta empatado.")
    elif partido.cobros_penales.exists():
        messages.error(request, "No se puede cambiar el equipo inicial porque la tanda ya tiene cobros registrados.")
    else:
        equipo_inicial_id = request.POST.get("equipo_inicia_penales")
        equipos_validos = {partido.equipo_local_id, partido.equipo_visitante_id}
        try:
            equipo_inicial_id = int(equipo_inicial_id)
        except (TypeError, ValueError):
            equipo_inicial_id = partido.equipo_local_id
        if equipo_inicial_id not in equipos_validos:
            equipo_inicial_id = partido.equipo_local_id
        _pausar_cronometro(partido)
        partido.estado = "EN_JUEGO"
        partido.periodo_en_vivo = "PEN"
        partido.equipo_inicia_penales_id = equipo_inicial_id
        partido.save(update_fields=["estado", "periodo_en_vivo", "equipo_inicia_penales"])
        messages.success(request, f"Tanda iniciada. Cobra primero: {partido.equipo_inicia_penales.nombre}.")
    return redirect(f"{reverse('editor_partido_movil', args=[partido.id])}#cronometro-penales")


@login_required
@require_POST
def cambiar_equipo_inicia_penales(request, partido_id):
    partido = get_object_or_404(Partido, id=partido_id)
    if not puede_diligenciar_partido(request.user, partido):
        return denegar_partido_no_autorizado()
    if partido.periodo_en_vivo != "PEN" or not partido.equipo_inicia_penales_id:
        messages.error(request, "Primero debes activar la tanda de penales.")
        return redirect(f"{reverse('editor_partido_movil', args=[partido.id])}#cronometro-penales")
    if partido.cobros_penales.exists():
        messages.error(
            request,
            "Para cambiar el equipo inicial, deshaz primero los cobros registrados. Asi no se altera el orden de la tanda.",
        )
        return redirect(f"{reverse('editor_partido_movil', args=[partido.id])}#cronometro-penales")

    equipos_validos = {partido.equipo_local_id, partido.equipo_visitante_id}
    try:
        equipo_inicial_id = int(request.POST.get("equipo_inicia_penales"))
    except (TypeError, ValueError):
        equipo_inicial_id = None
    if equipo_inicial_id not in equipos_validos:
        messages.error(request, "Selecciona uno de los equipos del partido.")
    elif equipo_inicial_id == partido.equipo_inicia_penales_id:
        messages.info(request, "Ese equipo ya estaba seleccionado para cobrar primero.")
    else:
        anterior = partido.equipo_inicia_penales.nombre
        partido.equipo_inicia_penales_id = equipo_inicial_id
        partido.save(update_fields=["equipo_inicia_penales"])
        registrar_actividad(
            request,
            "CAMBIAR_EQUIPO_INICIAL_PENALES",
            partido,
            torneo=partido.categoria.torneo if partido.categoria_id else None,
            descripcion=f"Cambio el equipo inicial de penales: {anterior} por {partido.equipo_inicia_penales.nombre}.",
        )
        messages.success(request, f"Ahora cobra primero: {partido.equipo_inicia_penales.nombre}.")
    return redirect(f"{reverse('editor_partido_movil', args=[partido.id])}#cronometro-penales")


@login_required
@require_POST
def registrar_cobro_penal(request, partido_id):
    partido = get_object_or_404(Partido, id=partido_id)
    if not puede_diligenciar_partido(request.user, partido):
        return denegar_partido_no_autorizado()
    cobros = list(partido.cobros_penales.order_by("orden", "id"))
    if partido.periodo_en_vivo != "PEN" or _tanda_penales_definida(partido, cobros):
        messages.error(request, "La tanda no esta activa o ya tiene un ganador.")
        return redirect(f"{reverse('editor_partido_movil', args=[partido.id])}#cronometro-penales")
    equipo = _equipo_turno_tanda(partido, len(cobros))
    jugador = get_object_or_404(Jugador, id=request.POST.get("jugador"), equipo=equipo, estado="ACTIVO")
    cobradores_disponibles = _cobradores_disponibles_tanda(partido, equipo, cobros)
    habilitado = jugador.id in {cobrador.id for cobrador in cobradores_disponibles}
    if not habilitado:
        messages.error(
            request,
            "Ese jugador no puede repetir todavia. Primero deben cobrar los demas jugadores que finalizaron en cancha.",
        )
    else:
        CobroPenal.objects.create(
            partido=partido,
            equipo=equipo,
            jugador=jugador,
            orden=len(cobros) + 1,
            convertido=request.POST.get("resultado") == "GOL",
        )
        _actualizar_marcador_tanda(partido)
        messages.success(request, "Cobro registrado. La tabla de goleadores no se modifica.")
    return redirect(f"{reverse('editor_partido_movil', args=[partido.id])}#cronometro-penales")


@login_required
@require_POST
def deshacer_cobro_penal(request, partido_id):
    partido = get_object_or_404(Partido, id=partido_id)
    if not puede_diligenciar_partido(request.user, partido):
        return denegar_partido_no_autorizado()
    ultimo = partido.cobros_penales.order_by("-orden", "-id").first()
    if ultimo:
        ultimo.delete()
        _actualizar_marcador_tanda(partido)
        messages.success(request, "Ultimo cobro eliminado.")
    return redirect(f"{reverse('editor_partido_movil', args=[partido.id])}#cronometro-penales")


@login_required
@require_POST
def modificar_cobrador_penal(request, cobro_id):
    cobro = get_object_or_404(CobroPenal.objects.select_related("partido", "equipo"), id=cobro_id)
    partido = cobro.partido
    if not puede_diligenciar_partido(request.user, partido):
        return denegar_partido_no_autorizado()
    jugador = get_object_or_404(
        Jugador,
        id=request.POST.get("jugador"),
        equipo=cobro.equipo,
        estado="ACTIVO",
    )
    cobros = list(partido.cobros_penales.order_by("orden", "id"))
    if not _secuencia_cobradores_valida(partido, cobros, cobro.id, jugador.id):
        messages.error(request, "Ese cambio rompe el orden de cobradores o repite un jugador antes de tiempo.")
    else:
        cobro.jugador = jugador
        cobro.save(update_fields=["jugador"])
        messages.success(request, f"Cobrador del penal #{cobro.orden} corregido. Se conserva su resultado.")
    return redirect(f"{reverse('editor_partido_movil', args=[partido.id])}#cronometro-penales")


@login_required
def cronometro_primer_tiempo(request, partido_id):
    partido = get_object_or_404(Partido, id=partido_id)
    if not puede_diligenciar_partido(request.user, partido) or (partido.estado == "FINALIZADO" and not es_editor_torneo(request.user)):
        return denegar_partido_no_autorizado()
    partido.estado = "EN_JUEGO"
    partido.periodo_en_vivo = "PT"
    partido.cronometro_pausado = False

    if not partido.inicio_en_vivo:
        partido.inicio_en_vivo = timezone.now()

    partido.save()
    return redirect("editor_partido_movil", partido_id=partido.id)


@login_required
def cronometro_entretiempo(request, partido_id):
    partido = get_object_or_404(Partido, id=partido_id)
    if not puede_diligenciar_partido(request.user, partido) or (partido.estado == "FINALIZADO" and not es_editor_torneo(request.user)):
        return denegar_partido_no_autorizado()
    _pausar_cronometro(partido)
    partido.periodo_en_vivo = "ET"
    partido.save()
    return redirect("editor_partido_movil", partido_id=partido.id)


@login_required
def cronometro_segundo_tiempo(request, partido_id):
    partido = get_object_or_404(Partido, id=partido_id)
    if not puede_diligenciar_partido(request.user, partido) or (partido.estado == "FINALIZADO" and not es_editor_torneo(request.user)):
        return denegar_partido_no_autorizado()

    # Pulsar nuevamente el botón 2T no debe reemplazar el instante desde el
    # que ya viene corriendo el segundo tiempo.
    if (
        partido.periodo_en_vivo == "ST"
        and partido.estado == "EN_JUEGO"
        and partido.inicio_en_vivo
        and not partido.cronometro_pausado
    ):
        return redirect("editor_partido_movil", partido_id=partido.id)

    # Si se llega directamente desde un reloj activo, conserva primero lo
    # transcurrido. El segundo tiempo siempre continúa desde 45:00 como mínimo.
    if partido.inicio_en_vivo and not partido.cronometro_pausado:
        _pausar_cronometro(partido)
    partido.segundos_acumulados = max(partido.segundos_acumulados or 0, 45 * 60)
    partido.estado = "EN_JUEGO"
    partido.periodo_en_vivo = "ST"
    partido.cronometro_pausado = False
    partido.inicio_en_vivo = timezone.now()
    partido.save(update_fields=[
        "segundos_acumulados",
        "estado",
        "periodo_en_vivo",
        "cronometro_pausado",
        "inicio_en_vivo",
    ])
    actualizar_incidencia_regla_edad(partido, partido.equipo_local, request=request, permitir_crear=True)
    actualizar_incidencia_regla_edad(partido, partido.equipo_visitante, request=request, permitir_crear=True)
    return redirect("editor_partido_movil", partido_id=partido.id)


@login_required
def cronometro_pausar(request, partido_id):
    partido = get_object_or_404(Partido, id=partido_id)
    if not puede_diligenciar_partido(request.user, partido) or (partido.estado == "FINALIZADO" and not es_editor_torneo(request.user)):
        return denegar_partido_no_autorizado()
    _pausar_cronometro(partido)
    return redirect("editor_partido_movil", partido_id=partido.id)


@login_required
def cronometro_reanudar(request, partido_id):
    partido = get_object_or_404(Partido, id=partido_id)
    if not puede_diligenciar_partido(request.user, partido) or (partido.estado == "FINALIZADO" and not es_editor_torneo(request.user)):
        return denegar_partido_no_autorizado()
    partido.estado = "EN_JUEGO"
    partido.cronometro_pausado = False
    partido.inicio_en_vivo = timezone.now()
    # No tocar el periodo, el tiempo acumulado, el marcador ni las
    # incidencias guardadas durante la suspension.
    partido.save(update_fields=["estado", "cronometro_pausado", "inicio_en_vivo"])
    return redirect("editor_partido_movil", partido_id=partido.id)


@login_required
def cronometro_suspender(request, partido_id):
    partido = get_object_or_404(Partido, id=partido_id)
    if not puede_diligenciar_partido(request.user, partido) or (partido.estado == "FINALIZADO" and not es_editor_torneo(request.user)):
        return denegar_partido_no_autorizado()
    _pausar_cronometro(partido)
    partido.estado = "SUSPENDIDO"
    partido.save()
    return redirect("editor_partido_movil", partido_id=partido.id)


@login_required
def cronometro_finalizar(request, partido_id):
    partido = get_object_or_404(Partido, id=partido_id)
    if not puede_diligenciar_partido(request.user, partido):
        return denegar_partido_no_autorizado()
    if partido.fase in FASES_ELIMINATORIAS and partido.goles_local == partido.goles_visitante:
        if not _tanda_penales_definida(partido):
            messages.error(request, "El empate debe definirse en la tanda de penales antes de finalizar.")
            return redirect(f"{reverse('editor_partido_movil', args=[partido.id])}#cronometro-penales")
    _pausar_cronometro(partido)
    partido.estado = "FINALIZADO"
    partido.periodo_en_vivo = "FIN"
    partido.save()
    return redirect("editor_partido_movil", partido_id=partido.id)


@login_required
@require_POST
def enviar_informacion_partido(request, partido_id):
    with transaction.atomic():
        partido = get_object_or_404(Partido.objects.select_for_update(), id=partido_id)
        if not partido.planilleros.filter(id=request.user.id).exists() or partido.informacion_enviada_en:
            return denegar_partido_no_autorizado()
        if partido.estado != "FINALIZADO":
            messages.error(request, "Primero finaliza el partido antes de enviar la información.")
            return redirect("editor_partido_movil", partido_id=partido.id)
        partido.informacion_enviada_en = timezone.now()
        partido.informacion_enviada_por = request.user
        partido.save(update_fields=["informacion_enviada_en", "informacion_enviada_por"])
    messages.success(request, "Información enviada. El resultado sigue visible y la edición quedó cerrada.")
    return redirect("partido_live", partido_id=partido.id)


def partidos_para_planillas(torneo, categoria_id=None):
    partidos = Partido.objects.select_related(
        "categoria",
        "categoria__torneo",
        "equipo_local",
        "equipo_visitante",
    ).prefetch_related(
        "equipo_local__jugadores",
        "equipo_visitante__jugadores",
    ).filter(
        estado="PROGRAMADO",
        estado_programacion__in=["MANUAL", "OFICIAL"],
    ).exclude(
        cancha__isnull=True,
    ).exclude(
        cancha__exact="",
    ).order_by("fecha", "hora", "categoria__nombre", "fase", "numero_fecha", "equipo_local__nombre")
    if torneo:
        partidos = partidos.filter(categoria__torneo=torneo)
    if categoria_id:
        partidos = partidos.filter(categoria_id=categoria_id)
    return partidos


def respuesta_pdf_planilla(partido):
    contenido = generar_planilla_juego_pdf(
        partido,
        _no_disponibles_planilla(partido),
    )
    response = HttpResponse(contenido, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{nombre_archivo_planilla(partido)}"'
    return response


def _no_disponibles_planilla(partido):
    no_disponibles = {
        jugador_id: "NO DISPONIBLE"
        for jugador_id in foraneos_no_habilitados_fase_final(partido)
    }
    for jugador_id, sancion in _jugadores_sancionados_por_tarjetas(partido).items():
        no_disponibles[jugador_id] = f"SUSPENDIDO: {sancion['motivo'].upper()}"
    return no_disponibles


def respuesta_archivo_descarga_app(request, contenido, nombre_archivo, content_type, volver_url, archivo_url):
    data_url = f"data:{content_type};base64,{base64.b64encode(contenido).decode('ascii')}"
    return render(request, "descargas/archivo_descarga.html", {
        "data_url": data_url,
        "nombre_archivo": nombre_archivo,
        "content_type": content_type,
        "volver_url": volver_url,
        "archivo_url": archivo_url,
    })


@login_required
@user_passes_test(es_editor_torneo)
def descargar_planilla_juego_partido(request, partido_id):
    partido = get_object_or_404(
        partidos_para_planillas(None),
        id=partido_id,
    )
    if not puede_gestionar_torneo(request, partido.categoria.torneo if partido.categoria_id else None, "descargar_planillas"):
        return denegar_permiso_torneo()
    if request.GET.get("app") == "1":
        return respuesta_archivo_descarga_app(
            request,
            generar_planilla_juego_pdf(
                partido,
                _no_disponibles_planilla(partido),
            ),
            nombre_archivo_planilla(partido),
            "application/pdf",
            request.GET.get("volver") or reverse("gestion_partidos"),
            request.build_absolute_uri(reverse("descargar_planilla_juego_partido", args=[partido.id])),
        )
    return respuesta_pdf_planilla(partido)


def generar_zip_planillas(partidos):
    buffer = BytesIO()
    usados = set()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archivo_zip:
        for partido in partidos:
            nombre = nombre_archivo_planilla(partido)
            if nombre in usados:
                base, ext = nombre.rsplit(".", 1)
                nombre = f"{base}-{partido.id}.{ext}"
            usados.add(nombre)
            archivo_zip.writestr(
                nombre,
                generar_planilla_juego_pdf(
                    partido,
                    _no_disponibles_planilla(partido),
                ),
            )
    buffer.seek(0)
    return buffer.getvalue()


def respuesta_zip_planillas(partidos, nombre_zip):
    response = HttpResponse(generar_zip_planillas(partidos), content_type="application/zip")
    response["Content-Disposition"] = f'attachment; filename="{nombre_zip}"'
    return response


@login_required
@user_passes_test(es_editor_torneo)
def descargar_planillas_juego_categoria(request, categoria_id):
    torneo = torneo_actual(request)
    categoria = get_object_or_404(Categoria, id=categoria_id)
    if not puede_gestionar_torneo(request, categoria.torneo, "descargar_planillas"):
        return HttpResponseForbidden("No tienes permiso para esta categoria.")
    partidos = list(partidos_para_planillas(torneo, categoria_id=categoria.id))
    if not partidos:
        messages.warning(request, "No hay partidos para generar planillas en esta categoria.")
        return redirect("gestion_partidos")
    nombre_zip = f"PLANILLAS_{limpiar_nombre(categoria.nombre)}.zip"
    if request.GET.get("app") == "1":
        return respuesta_archivo_descarga_app(
            request,
            generar_zip_planillas(partidos),
            nombre_zip,
            "application/zip",
            request.GET.get("volver") or reverse("gestion_partidos"),
            request.build_absolute_uri(reverse("descargar_planillas_juego_categoria", args=[categoria.id])),
        )
    return respuesta_zip_planillas(partidos, nombre_zip)


@login_required
@user_passes_test(es_editor_torneo)
def descargar_planillas_juego_torneo(request):
    torneo = torneo_actual(request)
    if not puede_gestionar_torneo(request, torneo, "descargar_planillas"):
        return denegar_permiso_torneo()
    partidos = list(partidos_para_planillas(torneo))
    if not partidos:
        messages.warning(request, "No hay partidos para generar planillas.")
        return redirect("gestion_partidos")
    nombre_base = limpiar_nombre(torneo.nombre) if torneo else "TORNEO"
    nombre_zip = f"PLANILLAS_{nombre_base}.zip"
    if request.GET.get("app") == "1":
        return respuesta_archivo_descarga_app(
            request,
            generar_zip_planillas(partidos),
            nombre_zip,
            "application/zip",
            request.GET.get("volver") or reverse("gestion_partidos"),
            request.build_absolute_uri(reverse("descargar_planillas_juego_torneo")),
        )
    return respuesta_zip_planillas(partidos, nombre_zip)
