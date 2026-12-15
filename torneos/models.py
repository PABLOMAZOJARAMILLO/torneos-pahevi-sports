import os
import re
import uuid

from django.db import models
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.utils import timezone


def limpiar_ruta_cloudinary(valor):
    valor = str(valor or "").strip().upper()
    valor = re.sub(r'[\\/*?:"<>|#%&{}$!@+=`~]', '', valor)
    valor = re.sub(r'\s+', '_', valor)
    return valor or "SIN_NOMBRE"


def normalizar_nombre_persona(valor):
    """Mayúscula inicial por palabra y espacios uniformes para nombres."""
    texto = re.sub(r"\s+", " ", str(valor or "").strip())
    return texto.lower().title()


def extension_archivo(nombre_archivo):
    _, extension = os.path.splitext(nombre_archivo or "")
    return extension.lower() or ".jpg"


def ruta_escudo_equipo(instance, filename):
    categoria = limpiar_ruta_cloudinary(getattr(instance.categoria, "nombre", "SIN_CATEGORIA"))
    equipo = limpiar_ruta_cloudinary(instance.nombre)
    sufijo = uuid.uuid4().hex[:12]
    return f"equipos/{categoria}/{equipo}/escudo_{sufijo}{extension_archivo(filename)}"


def ruta_foto_jugador(instance, filename):
    equipo = instance.equipo
    categoria = limpiar_ruta_cloudinary(getattr(equipo.categoria, "nombre", "SIN_CATEGORIA"))
    equipo_nombre = limpiar_ruta_cloudinary(getattr(equipo, "nombre", "SIN_EQUIPO"))
    jugador = limpiar_ruta_cloudinary(instance.cedula or instance.nombres)
    return f"jugadores/{categoria}/{equipo_nombre}/{jugador}{extension_archivo(filename)}"


def ruta_foto_cuerpo_tecnico(instance, filename):
    categoria = limpiar_ruta_cloudinary(getattr(instance.categoria, "nombre", "SIN_CATEGORIA"))
    equipo = limpiar_ruta_cloudinary(instance.nombre)
    sufijo = uuid.uuid4().hex[:12]
    return f"equipos/{categoria}/{equipo}/cuerpo_tecnico_{sufijo}{extension_archivo(filename)}"


def ruta_documento(instance, filename):
    tipo = limpiar_ruta_cloudinary(instance.tipo)
    titulo = limpiar_ruta_cloudinary(instance.titulo)
    return f"documentos/{tipo}/{titulo}{extension_archivo(filename)}"


def ruta_logo_portada_torneo(instance, filename):
    torneo = limpiar_ruta_cloudinary(instance.nombre)
    return f"torneos/{torneo}/logo_portada{extension_archivo(filename)}"


def ruta_logo_izquierdo_torneo(instance, filename):
    torneo = limpiar_ruta_cloudinary(instance.nombre)
    return f"torneos/{torneo}/logo_izquierdo{extension_archivo(filename)}"


def ruta_imagen_central_torneo(instance, filename):
    torneo = limpiar_ruta_cloudinary(instance.nombre)
    return f"torneos/{torneo}/imagen_central{extension_archivo(filename)}"


def ruta_logo_derecho_torneo(instance, filename):
    torneo = limpiar_ruta_cloudinary(instance.nombre)
    return f"torneos/{torneo}/logo_derecho{extension_archivo(filename)}"


def ruta_logo_organizador(instance, filename):
    organizador = limpiar_ruta_cloudinary(instance.nombre)
    return f"organizadores/{organizador}/logo{extension_archivo(filename)}"


def ruta_portada_organizador(instance, filename):
    organizador = limpiar_ruta_cloudinary(instance.nombre)
    return f"organizadores/{organizador}/portada{extension_archivo(filename)}"


class Organizador(models.Model):
    nombre = models.CharField(max_length=150, unique=True, verbose_name='Nombre del organizador')
    descripcion = models.TextField(blank=True, null=True, verbose_name='DescripciÃ³n')
    logo = models.ImageField(upload_to=ruta_logo_organizador, blank=True, null=True, verbose_name='Logo del organizador')
    portada = models.ImageField(upload_to=ruta_portada_organizador, blank=True, null=True, verbose_name='Portada del organizador')
    activo = models.BooleanField(default=True, verbose_name='Activo')
    creado_en = models.DateTimeField(auto_now_add=True, verbose_name='Creado en')

    class Meta:
        verbose_name = 'Organizador'
        verbose_name_plural = 'Organizadores'
        ordering = ['nombre']

    def __str__(self):
        return self.nombre


class Torneo(models.Model):
    ESTADOS = [
        ('ACTIVO', 'Activo'),
        ('FINALIZADO', 'Finalizado'),
        ('ARCHIVADO', 'Archivado'),
        ('SUSPENDIDO', 'Suspendido'),
    ]

    nombre = models.CharField(max_length=150, verbose_name='Nombre del torneo')
    organizador = models.ForeignKey(Organizador, on_delete=models.SET_NULL, blank=True, null=True, related_name='torneos', verbose_name='Organizador')
    descripcion = models.TextField(blank=True, null=True, verbose_name='Descripción')
    lema = models.CharField(max_length=180, blank=True, null=True, verbose_name='Lema')
    logo_portada = models.ImageField(upload_to=ruta_logo_portada_torneo, blank=True, null=True, verbose_name='Logo de portada')
    logo_izquierdo = models.ImageField(upload_to=ruta_logo_izquierdo_torneo, blank=True, null=True, verbose_name='Logo izquierdo del encabezado')
    imagen_central = models.ImageField(upload_to=ruta_imagen_central_torneo, blank=True, null=True, verbose_name='Imagen central del encabezado')
    logo_derecho = models.ImageField(upload_to=ruta_logo_derecho_torneo, blank=True, null=True, verbose_name='Logo derecho del encabezado')
    fecha_inicio = models.DateField(verbose_name='Fecha de inicio')
    fecha_fin = models.DateField(blank=True, null=True, verbose_name='Fecha de finalización')
    canchas_habilitadas = models.TextField(
        blank=True,
        verbose_name='Canchas habilitadas',
        help_text='Escribe una cancha por línea.',
    )
    estado = models.CharField(max_length=20, choices=ESTADOS, default='ACTIVO', verbose_name='Estado')
    visible_publico = models.BooleanField(
        default=True,
        verbose_name='Visible para el público',
        help_text='Desactiva esta opción para ocultar el torneo del portal y de los enlaces públicos.',
    )
    habilitar_auxiliar_campo = models.BooleanField(
        default=False,
        verbose_name='Este torneo utiliza auxiliares de campo',
        help_text='Activa esta opción para mostrar y permitir registrar el auxiliar de campo de cada equipo.',
    )
    torneo_anterior_sanciones = models.ForeignKey(
        'self', on_delete=models.SET_NULL, blank=True, null=True,
        related_name='torneos_que_heredan_sanciones',
        verbose_name='Torneo anterior para sanciones por expulsión',
        help_text='Las fechas pendientes por tarjetas rojas se cumplirán en este torneo, identificando al jugador por cédula.',
    )
    creado_en = models.DateTimeField(auto_now_add=True, verbose_name='Creado en')

    class Meta:
        verbose_name = 'Torneo'
        verbose_name_plural = 'Torneos'
        ordering = ['-fecha_inicio']

    def __str__(self):
        return self.nombre

    def lista_canchas(self):
        canchas = []
        nombres_normalizados = set()
        for linea in (self.canchas_habilitadas or "").replace(",", "\n").splitlines():
            cancha = linea.strip()
            normalizada = cancha.casefold()
            if cancha and normalizada not in nombres_normalizados:
                canchas.append(cancha)
                nombres_normalizados.add(normalizada)
        return canchas


class AdminTorneo(models.Model):
    usuario = models.ForeignKey(User, on_delete=models.CASCADE, related_name="torneos_administrados")
    torneo = models.ForeignKey(Torneo, on_delete=models.CASCADE, related_name="admins_asignados")
    puede_editar = models.BooleanField(default=True)
    puede_validar = models.BooleanField(default=True)
    puede_programar = models.BooleanField(default=True)
    puede_descargar_planillas = models.BooleanField(default=False, verbose_name="Puede descargar planillas")
    activo = models.BooleanField(default=True)
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Admin de torneo"
        verbose_name_plural = "Admins de torneo"
        unique_together = ("usuario", "torneo")
        ordering = ["torneo__nombre", "usuario__username"]

    def __str__(self):
        return f"{self.usuario} - {self.torneo}"


class AdminOrganizador(models.Model):
    usuario = models.ForeignKey(User, on_delete=models.CASCADE, related_name="organizadores_administrados")
    organizador = models.ForeignKey(Organizador, on_delete=models.CASCADE, related_name="admins_asignados")
    puede_editar = models.BooleanField(default=True)
    puede_validar = models.BooleanField(default=True)
    puede_programar = models.BooleanField(default=True)
    puede_descargar_planillas = models.BooleanField(default=False, verbose_name="Puede descargar planillas")
    activo = models.BooleanField(default=True)
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Admin de organizador"
        verbose_name_plural = "Admins de organizador"
        unique_together = ("usuario", "organizador")
        ordering = ["organizador__nombre", "usuario__username"]

    def __str__(self):
        return f"{self.usuario} - {self.organizador}"


class RegistroActividad(models.Model):
    usuario = models.ForeignKey(User, on_delete=models.SET_NULL, blank=True, null=True, related_name="actividad_admin")
    torneo = models.ForeignKey(Torneo, on_delete=models.SET_NULL, blank=True, null=True, related_name="actividad")
    accion = models.CharField(max_length=40)
    modelo = models.CharField(max_length=80, blank=True)
    objeto_id = models.PositiveIntegerField(blank=True, null=True)
    objeto_repr = models.CharField(max_length=255, blank=True)
    descripcion = models.TextField(blank=True)
    datos = models.JSONField(default=dict, blank=True)
    ip = models.GenericIPAddressField(blank=True, null=True)
    user_agent = models.CharField(max_length=300, blank=True)
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Registro de actividad"
        verbose_name_plural = "Registros de actividad"
        ordering = ["-creado_en"]
        indexes = [
            models.Index(fields=["usuario", "-creado_en"], name="actividad_usuario_fecha_idx"),
            models.Index(fields=["torneo", "-creado_en"], name="actividad_torneo_fecha_idx"),
            models.Index(fields=["accion", "-creado_en"], name="actividad_accion_fecha_idx"),
        ]

    def __str__(self):
        usuario = self.usuario.username if self.usuario_id else "Sistema"
        return f"{self.creado_en:%Y-%m-%d %H:%M} - {usuario} - {self.accion}"


class VisitaPublicaDiaria(models.Model):
    CANALES = [
        ("APK", "Aplicación"),
        ("MOVIL", "Navegador móvil"),
        ("ESCRITORIO", "Computador"),
    ]

    fecha = models.DateField()
    torneo = models.ForeignKey(
        Torneo,
        on_delete=models.CASCADE,
        related_name="visitas_publicas_diarias",
        blank=True,
        null=True,
    )
    visitante_hash = models.CharField(max_length=64)
    canal = models.CharField(max_length=20, choices=CANALES)
    primera_visita = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Visita pública diaria"
        verbose_name_plural = "Visitas públicas diarias"
        constraints = [
            models.UniqueConstraint(
                fields=["fecha", "torneo", "visitante_hash"],
                name="visita_publica_unica_dia_torneo",
            ),
        ]
        indexes = [
            models.Index(fields=["fecha", "torneo"], name="visita_fecha_torneo_idx"),
            models.Index(fields=["fecha", "canal"], name="visita_fecha_canal_idx"),
        ]

    def __str__(self):
        return f"{self.fecha} - {self.get_canal_display()}"


class SolicitudValidacion(models.Model):
    TIPOS = [
        ("ESTADISTICAS", "Estadisticas de partido"),
        ("EQUIPO", "Edicion de equipo"),
        ("JUGADOR", "Edicion de jugador"),
        ("ALINEACION", "Validacion de alineacion"),
    ]
    ESTADOS = [
        ("PENDIENTE", "Pendiente"),
        ("VALIDADO", "Validado"),
        ("RECHAZADO", "Rechazado"),
    ]

    tipo = models.CharField(max_length=30, choices=TIPOS)
    estado = models.CharField(max_length=20, choices=ESTADOS, default="PENDIENTE")
    torneo = models.ForeignKey("Torneo", on_delete=models.CASCADE, blank=True, null=True, related_name="solicitudes_validacion")
    partido = models.ForeignKey("Partido", on_delete=models.CASCADE, blank=True, null=True, related_name="solicitudes_validacion")
    equipo = models.ForeignKey("Equipo", on_delete=models.CASCADE, blank=True, null=True, related_name="solicitudes_validacion")
    jugador = models.ForeignKey("Jugador", on_delete=models.SET_NULL, blank=True, null=True, related_name="solicitudes_validacion")
    creado_por = models.ForeignKey(User, on_delete=models.SET_NULL, blank=True, null=True, related_name="solicitudes_validacion_creadas")
    titulo = models.CharField(max_length=180)
    descripcion = models.TextField(blank=True)
    datos = models.JSONField(default=dict, blank=True)
    creado_en = models.DateTimeField(auto_now_add=True)
    resuelto_por = models.ForeignKey(User, on_delete=models.SET_NULL, blank=True, null=True, related_name="solicitudes_validacion_resueltas")
    resuelto_en = models.DateTimeField(blank=True, null=True)

    class Meta:
        verbose_name = "Solicitud de validacion"
        verbose_name_plural = "Solicitudes de validacion"
        ordering = ["-creado_en"]
        indexes = [
            models.Index(fields=["estado", "tipo"]),
            models.Index(fields=["torneo", "estado"]),
        ]

    def __str__(self):
        return f"{self.get_tipo_display()} - {self.titulo}"


class Categoria(models.Model):
    nombre = models.CharField(max_length=100, verbose_name='Nombre de la categoría')
    descripcion = models.TextField(blank=True, null=True, verbose_name='Descripción')
    edad_minima = models.IntegerField(verbose_name='Edad mínima')
    edad_maxima = models.IntegerField(verbose_name='Edad máxima')
    torneo = models.ForeignKey(Torneo, on_delete=models.CASCADE, related_name='categorias', blank=True, null=True)
    controlar_foraneos = models.BooleanField(default=False, verbose_name='Controlar foráneos')
    porcentaje_minimo_foraneos = models.PositiveIntegerField(default=50, verbose_name='Porcentaje mínimo fase 1 foráneos')
    controlar_reemplazos_jugadores = models.BooleanField(
        default=False,
        verbose_name="Bloquear reemplazos de jugadores desde la tercera fecha",
    )

    class Meta:
        verbose_name = 'Categoría'
        verbose_name_plural = 'Categorías'

    def __str__(self):
        if self.torneo:
            return f"{self.nombre} - {self.torneo.nombre}"
        return self.nombre


class ReglaEdadCategoria(models.Model):
    categoria = models.ForeignKey(Categoria, on_delete=models.CASCADE, related_name='reglas_edad')
    etiqueta = models.CharField(max_length=20, verbose_name='Etiqueta')
    edad_minima = models.PositiveIntegerField(verbose_name='Edad minima')
    edad_maxima = models.PositiveIntegerField(blank=True, null=True, verbose_name='Edad maxima')
    minimo_titulares = models.PositiveIntegerField(default=0, verbose_name='Minimo en cancha')
    maximo_titulares = models.PositiveIntegerField(blank=True, null=True, verbose_name='Maximo en cancha')
    orden = models.PositiveIntegerField(default=0)
    activa = models.BooleanField(default=True)

    class Meta:
        verbose_name = 'Regla de edad'
        verbose_name_plural = 'Reglas de edad'
        ordering = ['categoria__nombre', 'orden', 'edad_minima']

    def __str__(self):
        maximo = self.edad_maxima if self.edad_maxima is not None else '+'
        return f"{self.categoria.nombre} - {self.etiqueta} ({self.edad_minima}-{maximo})"

    def clean(self):
        super().clean()
        if self.edad_maxima is not None and self.edad_maxima < self.edad_minima:
            raise ValidationError({"edad_maxima": "La edad maxima no puede ser menor que la edad minima."})

    def coincide_con_edad(self, edad):
        if edad is None or edad < self.edad_minima:
            return False
        return self.edad_maxima is None or edad <= self.edad_maxima


class Documento(models.Model):
    TIPOS = [
        ("REGLAMENTO", "Reglamento"),
        ("RESOLUCION", "Resolución"),
        ("DEMANDA", "Demanda"),
        ("COMUNICADO", "Comunicado"),
        ("PLANILLA_JUEGO", "Planilla de juego"),
        ("OTRO", "Otro"),
    ]

    tipo = models.CharField(max_length=20, choices=TIPOS, verbose_name="Tipo")
    torneo = models.ForeignKey(Torneo, on_delete=models.CASCADE, related_name="documentos", blank=True, null=True)
    categoria = models.ForeignKey("Categoria", on_delete=models.SET_NULL, related_name="documentos_planilla", blank=True, null=True)
    partido = models.ForeignKey("Partido", on_delete=models.SET_NULL, related_name="documentos_planilla", blank=True, null=True)
    equipo_local = models.ForeignKey("Equipo", on_delete=models.SET_NULL, related_name="documentos_planilla_local", blank=True, null=True)
    equipo_visitante = models.ForeignKey("Equipo", on_delete=models.SET_NULL, related_name="documentos_planilla_visitante", blank=True, null=True)
    titulo = models.CharField(max_length=180, verbose_name="Título")
    descripcion = models.TextField(blank=True, null=True, verbose_name="Descripción")
    archivo = models.URLField(max_length=600, verbose_name="Archivo")
    numero_fecha = models.CharField(max_length=50, blank=True, null=True, verbose_name="Fecha del fixture")
    fecha_partido = models.DateField(blank=True, null=True, verbose_name="Fecha jugada")
    hora_partido = models.TimeField(blank=True, null=True, verbose_name="Hora jugada")
    cargado_por = models.ForeignKey(User, on_delete=models.SET_NULL, related_name="documentos_planilla_cargados", blank=True, null=True)
    activo = models.BooleanField(default=True, verbose_name="Activo")
    creado_en = models.DateTimeField(auto_now_add=True, verbose_name="Creado en")

    class Meta:
        verbose_name = "Documento"
        verbose_name_plural = "Documentos"
        ordering = ["tipo", "-creado_en", "titulo"]

    def __str__(self):
        return f"{self.get_tipo_display()} - {self.titulo}"


class Equipo(models.Model):
    nombre = models.CharField(max_length=120, verbose_name='Nombre del equipo')
    categoria = models.ForeignKey(Categoria, on_delete=models.CASCADE, related_name='equipos')
    responsable = models.ForeignKey(User, on_delete=models.SET_NULL, blank=True, null=True, related_name='equipos_asignados', verbose_name='Usuario responsable')
    acceso_delegado_hasta = models.DateTimeField(blank=True, null=True, verbose_name='Acceso delegado hasta')
    delegado_puede_editar_equipo = models.BooleanField(default=True, verbose_name='Delegado puede editar equipo y jugadores')
    delegado_puede_cargar_fotos_jugadores = models.BooleanField(default=True, verbose_name='Delegado puede cargar fotos de jugadores')
    delegado = models.CharField(max_length=120, blank=True, null=True, verbose_name='Delegado')
    foto_delegado = models.ImageField(upload_to=ruta_foto_cuerpo_tecnico, blank=True, null=True, verbose_name='Foto delegado')
    administrador_app = models.CharField(max_length=150, blank=True, null=True, verbose_name='Admin App')
    telefono_administrador_app = models.CharField(max_length=30, blank=True, null=True, verbose_name='Celular Admin App')
    foto_administrador_app = models.ImageField(upload_to=ruta_foto_cuerpo_tecnico, blank=True, null=True, verbose_name='Foto Admin App')
    telefono = models.CharField(max_length=30, blank=True, null=True, verbose_name='Celular delegado')
    director_tecnico = models.CharField(max_length=150, blank=True, null=True, verbose_name='Director técnico')
    cedula_dt = models.CharField(max_length=30, blank=True, null=True, verbose_name='Cédula DT')
    foto_director_tecnico = models.ImageField(upload_to=ruta_foto_cuerpo_tecnico, blank=True, null=True, verbose_name='Foto director técnico')
    telefono_dt = models.CharField(max_length=30, blank=True, null=True, verbose_name='Celular DT')
    asistente_tecnico = models.CharField(max_length=150, blank=True, null=True, verbose_name='Asistente técnico')
    cedula_at = models.CharField(max_length=30, blank=True, null=True, verbose_name='Cédula AT')
    foto_asistente_tecnico = models.ImageField(upload_to=ruta_foto_cuerpo_tecnico, blank=True, null=True, verbose_name='Foto asistente técnico')
    telefono_at = models.CharField(max_length=30, blank=True, null=True, verbose_name='Celular AT')
    auxiliar_campo = models.CharField(max_length=150, blank=True, null=True, verbose_name='Auxiliar de campo (AC)')
    cedula_ac = models.CharField(max_length=30, blank=True, null=True, verbose_name='Cédula AC')
    telefono_ac = models.CharField(max_length=30, blank=True, null=True, verbose_name='Celular AC')
    escudo = models.ImageField(upload_to=ruta_escudo_equipo, blank=True, null=True, verbose_name='Escudo')
    activo = models.BooleanField(default=True, verbose_name='Activo')

    class Meta:
        verbose_name = 'Equipo'
        verbose_name_plural = 'Equipos'
        ordering = ['nombre']

    def __str__(self):
        return self.nombre

    def acceso_delegado_vigente(self):
        return bool(
            self.responsable_id
            and self.acceso_delegado_hasta
            and self.acceso_delegado_hasta >= timezone.now()
        )


class Jugador(models.Model):
    ESTADOS = [
        ('ACTIVO', 'Activo'),
        ('SUSPENDIDO', 'Suspendido'),
        ('RETIRADO', 'Retirado'),
    ]

    equipo = models.ForeignKey(Equipo, on_delete=models.CASCADE, related_name='jugadores')
    dorsal = models.PositiveIntegerField(blank=True, null=True, verbose_name='Dorsal')
    nombres = models.CharField(max_length=150, verbose_name='Nombres y apellidos')
    cedula = models.CharField(max_length=30, verbose_name='Cédula')
    fecha_nacimiento = models.DateField(verbose_name='Fecha de nacimiento')
    telefono = models.CharField(max_length=30, blank=True, null=True, verbose_name='Teléfono')
    estado = models.CharField(max_length=20, choices=ESTADOS, default='ACTIVO', verbose_name='Estado')
    foto = models.ImageField(upload_to=ruta_foto_jugador, blank=True, null=True, verbose_name='Foto')
    es_foraneo = models.BooleanField(default=False, verbose_name='Foráneo')

    class Meta:
        verbose_name = 'Jugador'
        verbose_name_plural = 'Jugadores'
        ordering = ['nombres']
        constraints = [
            models.UniqueConstraint(fields=['equipo', 'cedula'], name='jugador_unico_por_equipo_cedula')
        ]

    def clean(self):
        super().clean()
        if not self.cedula or not self.equipo_id:
            return

        categoria_id = getattr(self.equipo, "categoria_id", None)
        if not categoria_id:
            return

        duplicado = Jugador.objects.filter(
            cedula=self.cedula,
            equipo__categoria_id=categoria_id,
        ).exclude(pk=self.pk).first()

        if duplicado:
            raise ValidationError({
                "cedula": (
                    f"Esta cedula ya esta registrada en {duplicado.equipo.nombre} "
                    f"para la categoria {duplicado.equipo.categoria.nombre}."
                )
            })

    def save(self, *args, **kwargs):
        self.nombres = normalizar_nombre_persona(self.nombres)
        self.clean()
        return super().save(*args, **kwargs)

    def __str__(self):
        return self.nombres


class ReemplazoJugador(models.Model):
    MOTIVOS = [
        ("LESION", "Lesión"),
        ("ENFERMEDAD", "Enfermedad"),
        ("FALLECIMIENTO", "Fallecimiento"),
        ("OTRO", "Otra fuerza mayor"),
    ]

    categoria = models.ForeignKey(Categoria, on_delete=models.PROTECT, related_name="reemplazos_jugadores")
    equipo = models.ForeignKey(Equipo, on_delete=models.PROTECT, related_name="reemplazos_jugadores")
    jugador_saliente = models.ForeignKey(Jugador, on_delete=models.PROTECT, related_name="reemplazos_como_saliente")
    jugador_entrante = models.ForeignKey(Jugador, on_delete=models.PROTECT, related_name="reemplazos_como_entrante")
    es_fuerza_mayor = models.BooleanField(default=False)
    motivo = models.CharField(max_length=20, choices=MOTIVOS, blank=True)
    justificacion = models.TextField(blank=True)
    soporte = models.FileField(upload_to="reemplazos_jugadores/%Y/%m/", blank=True, null=True)
    autorizado_por = models.ForeignKey(User, on_delete=models.PROTECT, related_name="reemplazos_jugadores_autorizados")
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-creado_en"]
        verbose_name = "Reemplazo de jugador"
        verbose_name_plural = "Reemplazos de jugadores"


class Partido(models.Model):
    ESTADOS = [
        ('PROGRAMADO', 'Programado'),
        ('EN_JUEGO', 'En juego'),
        ('FINALIZADO', 'Finalizado'),
        ('APLAZADO', 'Aplazado'),
        ('SUSPENDIDO', 'Suspendido'),
        ('WO', 'W.O.'),
        ('DECIDIDO_COMITE', 'Decidido por comité'),
    ]

    FASES = [
        ('GRUPOS', 'Fase de grupos'),
        ('CUARTOS', 'Cuartos de final'),
        ('SEMIFINAL', 'Semifinal'),
        ('FINAL', 'Final'),
        ('TERCER_PUESTO', 'Tercer puesto'),
    ]

    ESTADOS_PROGRAMACION = [
        ("MANUAL", "Manual"),
        ("SUGERIDA", "Sugerida"),
        ("OFICIAL", "Oficial"),
    ]

    categoria = models.ForeignKey(Categoria, on_delete=models.CASCADE)
    equipo_local = models.ForeignKey(Equipo, on_delete=models.CASCADE, related_name='partidos_local')
    equipo_visitante = models.ForeignKey(Equipo, on_delete=models.CASCADE, related_name='partidos_visitante')
    planilleros = models.ManyToManyField(User, blank=True, related_name='partidos_planillero', verbose_name='Planilleros autorizados')
    fecha = models.DateField()
    hora = models.TimeField()
    goles_local = models.IntegerField(default=0)
    goles_visitante = models.IntegerField(default=0)
    estado = models.CharField(max_length=30, choices=ESTADOS, default='PROGRAMADO')
    informacion_enviada_en = models.DateTimeField(blank=True, null=True, verbose_name='Información enviada en')
    informacion_enviada_por = models.ForeignKey(
        User, on_delete=models.SET_NULL, blank=True, null=True,
        related_name='partidos_informacion_enviada', verbose_name='Información enviada por',
    )
    estadisticas_validadas = models.BooleanField(default=True, verbose_name='Estadísticas validadas')
    estadisticas_validadas_en = models.DateTimeField(blank=True, null=True, verbose_name='Estadísticas validadas en')
    estadisticas_validadas_por = models.ForeignKey(User, on_delete=models.SET_NULL, blank=True, null=True, related_name='partidos_estadisticas_validadas', verbose_name='Estadísticas validadas por')
    inicio_en_vivo = models.DateTimeField(blank=True, null=True, verbose_name="Inicio real en vivo")
    observaciones = models.TextField(blank=True, null=True)
    enlace_transmision = models.URLField(
        max_length=500,
        blank=True,
        default="",
        verbose_name="Enlace de transmisión",
        help_text="Enlace externo de YouTube, Facebook u otra plataforma.",
    )
    numero_fecha = models.CharField(max_length=50, blank=True, null=True, verbose_name='Fecha del fixture')
    grupo = models.CharField(max_length=20, blank=True, null=True, verbose_name='Grupo')
    cancha = models.CharField(max_length=100, blank=True, null=True, verbose_name='Cancha')
    estado_programacion = models.CharField(max_length=20, choices=ESTADOS_PROGRAMACION, default="MANUAL", verbose_name="Estado de programacion")
    fase = models.CharField(max_length=20, choices=FASES, default='GRUPOS', verbose_name='Fase')
    ajuste_puntos_local = models.IntegerField(default=0, verbose_name='Ajuste puntos local')
    ajuste_puntos_visitante = models.IntegerField(default=0, verbose_name='Ajuste puntos visitante')
    observacion_comite = models.TextField(blank=True, null=True, verbose_name='Observación del comité')
    goles_local_penales = models.IntegerField(default=0, blank=True, null=True)
    goles_visitante_penales = models.IntegerField(default=0, blank=True, null=True)
    equipo_inicia_penales = models.ForeignKey(
        Equipo,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="tandas_penales_iniciadas",
        verbose_name="Equipo que inicia la tanda",
    )
    siguiente_partido = models.ForeignKey('self', on_delete=models.SET_NULL, blank=True, null=True, related_name='partidos_origen', verbose_name='Partido siguiente')
    slot_siguiente = models.CharField(max_length=20, choices=(('LOCAL', 'Local'), ('VISITANTE', 'Visitante')), blank=True, null=True, verbose_name='Entra como')
    inicio_en_vivo = models.DateTimeField(blank=True, null=True, verbose_name="Inicio real en vivo")
    cronometro_pausado = models.BooleanField(default=False, verbose_name="Cronómetro pausado")   
    segundos_acumulados = models.PositiveIntegerField(default=0, verbose_name="Segundos acumulados")
    PERIODOS_PARTIDO = [
    ("PT", "Primer tiempo"),
    ("ET", "Entretiempo"),
    ("ST", "Segundo tiempo"),
    ("PEN", "Tanda de penales"),
    ("FIN", "Finalizado"),
    ]   
    inicio_en_vivo = models.DateTimeField(blank=True, null=True)
    cronometro_pausado = models.BooleanField(default=False)
    segundos_acumulados = models.PositiveIntegerField(default=0)
    periodo_en_vivo = models.CharField(
    max_length=5,
    choices=PERIODOS_PARTIDO,
    default="PT",
    blank=True)
    periodo_en_vivo = models.CharField(max_length=5, choices=PERIODOS_PARTIDO, default="PT", blank=True)

    class Meta:
        verbose_name = 'Partido'
        verbose_name_plural = 'Partidos'
        ordering = ['categoria__nombre', 'grupo', 'numero_fecha', 'fecha', 'hora']

    def __str__(self):
        return f"{self.equipo_local} vs {self.equipo_visitante}"


class Gol(models.Model):
    partido = models.ForeignKey(Partido, on_delete=models.CASCADE, related_name='goles')
    jugador = models.ForeignKey(Jugador, on_delete=models.CASCADE, related_name='goles_registrados')
    equipo = models.ForeignKey(Equipo, on_delete=models.CASCADE)
    cantidad = models.PositiveIntegerField(default=1)
    es_autogol = models.BooleanField(default=False, verbose_name='Autogol')
    es_penal = models.BooleanField(default=False, verbose_name='Gol de penal')
    minuto = models.PositiveIntegerField(blank=True, null=True, verbose_name='Minuto')
    creado_en = models.DateTimeField(auto_now_add=True, blank=True, null=True, verbose_name='Creado en')

    class Meta:
        verbose_name = 'Gol'
        verbose_name_plural = 'Goles'

    def __str__(self):
        return f"{self.jugador} - {self.cantidad} gol(es)"


class CobroPenal(models.Model):
    partido = models.ForeignKey(Partido, on_delete=models.CASCADE, related_name="cobros_penales")
    equipo = models.ForeignKey(Equipo, on_delete=models.CASCADE, related_name="cobros_penales")
    jugador = models.ForeignKey(Jugador, on_delete=models.CASCADE, related_name="cobros_penales")
    orden = models.PositiveIntegerField()
    convertido = models.BooleanField(default=False)
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["orden", "id"]
        constraints = [
            models.UniqueConstraint(fields=["partido", "orden"], name="cobro_penal_orden_unico_partido"),
        ]

    def __str__(self):
        resultado = "gol" if self.convertido else "fallo"
        return f"{self.partido} - {self.jugador} ({resultado})"


class Tarjeta(models.Model):
    TIPOS = [('AMARILLA', 'Amarilla'), ('ROJA', 'Roja')]
    ORIGENES_ROJA = [('DIRECTA', 'Roja directa'), ('DOBLE_AMARILLA', 'Roja por doble amarilla')]
    partido = models.ForeignKey(Partido, on_delete=models.CASCADE, related_name='tarjetas')
    jugador = models.ForeignKey(Jugador, on_delete=models.CASCADE, related_name='tarjetas_recibidas')
    equipo = models.ForeignKey(Equipo, on_delete=models.CASCADE)
    tipo = models.CharField(max_length=20, choices=TIPOS)
    origen_roja = models.CharField(max_length=20, choices=ORIGENES_ROJA, default='DIRECTA', blank=True)
    minuto = models.PositiveIntegerField(blank=True, null=True, verbose_name='Minuto')
    creado_en = models.DateTimeField(auto_now_add=True, blank=True, null=True, verbose_name='Creado en')

    class Meta:
        verbose_name = 'Tarjeta'
        verbose_name_plural = 'Tarjetas'

    def __str__(self):
        return f"{self.jugador} - {self.tipo}"


class TarjetaCuerpoTecnico(models.Model):
    TIPOS = Tarjeta.TIPOS
    CARGOS = [
        ("DT", "DT"), ("AT", "AT"), ("AC", "AC"),
        ("DELEGADO", "Delegado"), ("ADMIN_APP", "Admin App"), ("OTRO", "Otro integrante"),
    ]
    partido = models.ForeignKey(Partido, on_delete=models.CASCADE, related_name="tarjetas_cuerpo_tecnico")
    equipo = models.ForeignKey(Equipo, on_delete=models.CASCADE)
    cargo = models.CharField(max_length=20, choices=CARGOS)
    cargo_detalle = models.CharField(max_length=80, blank=True)
    nombre = models.CharField(max_length=150)
    tipo = models.CharField(max_length=20, choices=Tarjeta.TIPOS)
    minuto = models.PositiveIntegerField(blank=True, null=True)
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Tarjeta del cuerpo técnico"
        verbose_name_plural = "Tarjetas del cuerpo técnico"

    @property
    def cargo_visible(self):
        return self.cargo_detalle if self.cargo == "OTRO" else self.get_cargo_display()


class EventoPartido(models.Model):
    TIPO_EVENTO = [('GOL', 'Gol'), ('A', 'Amarilla'), ('R', 'Roja')]
    partido = models.ForeignKey(Partido, on_delete=models.CASCADE, related_name='eventos')
    jugador = models.ForeignKey(Jugador, on_delete=models.CASCADE, related_name='eventos')
    equipo = models.ForeignKey(Equipo, on_delete=models.CASCADE, related_name='eventos')
    tipo = models.CharField(max_length=10, choices=TIPO_EVENTO)

    class Meta:
        verbose_name = 'Evento del partido'
        verbose_name_plural = 'Eventos del partido'

    def __str__(self):
        return f"{self.jugador} - {self.tipo}"


class AlineacionPartido(models.Model):
    ROLES = [
        ('TITULAR', 'Titular'),
        ('SUPLENTE', 'Suplente'),
        ('NO_DISPONIBLE', 'No disponible'),
    ]
    POSICIONES_CANCHA = [
        ('POR', 'Arquero'),
        ('LI', 'Lateral izquierdo'),
        ('DFC1', 'Central izquierdo'),
        ('DFC2', 'Central derecho'),
        ('LD', 'Lateral derecho'),
        ('MC1', 'Medio izquierdo'),
        ('MC2', 'Medio centro'),
        ('MC3', 'Medio derecho'),
        ('EI', 'Extremo izquierdo'),
        ('DC', 'Delantero centro'),
        ('ED', 'Extremo derecho'),
    ]
    ORDEN_POSICIONES_CANCHA = {codigo: indice for indice, (codigo, _) in enumerate(POSICIONES_CANCHA)}

    partido = models.ForeignKey(Partido, on_delete=models.CASCADE, related_name='alineaciones')
    equipo = models.ForeignKey(Equipo, on_delete=models.CASCADE, related_name='alineaciones_partido')
    jugador = models.ForeignKey(Jugador, on_delete=models.CASCADE, related_name='alineaciones_partido')
    rol = models.CharField(max_length=20, choices=ROLES, default='TITULAR')
    posicion_cancha = models.CharField(max_length=10, choices=POSICIONES_CANCHA, blank=True, default='', verbose_name='Posición en cancha')
    documento_validado = models.BooleanField(default=False, verbose_name='Documento validado')
    documento_validado_por = models.ForeignKey(User, on_delete=models.SET_NULL, blank=True, null=True, related_name='documentos_alineacion_validados')
    documento_validado_en = models.DateTimeField(blank=True, null=True, verbose_name='Documento validado en')

    class Meta:
        verbose_name = 'Alineación del partido'
        verbose_name_plural = 'Alineaciones del partido'
        unique_together = ('partido', 'jugador')
        ordering = ['equipo__nombre', 'rol', 'jugador__nombres']

    def __str__(self):
        return f"{self.partido} - {self.jugador} ({self.rol})"


class EntregaAlineacionPartido(models.Model):
    partido = models.ForeignKey(Partido, on_delete=models.CASCADE, related_name="alineaciones_definitivas")
    equipo = models.ForeignKey(Equipo, on_delete=models.CASCADE, related_name="alineaciones_definitivas")
    enviada_por = models.ForeignKey(User, on_delete=models.SET_NULL, blank=True, null=True, related_name="alineaciones_definitivas_enviadas")
    enviada_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Entrega definitiva de alineación"
        verbose_name_plural = "Entregas definitivas de alineación"
        constraints = [
            models.UniqueConstraint(fields=["partido", "equipo"], name="alineacion_definitiva_unica_equipo"),
        ]

    def __str__(self):
        return f"{self.partido} - {self.equipo}"


class SustitucionPartido(models.Model):
    partido = models.ForeignKey(Partido, on_delete=models.CASCADE, related_name='sustituciones')
    equipo = models.ForeignKey(Equipo, on_delete=models.CASCADE, related_name='sustituciones_partido')
    jugador_sale = models.ForeignKey(Jugador, on_delete=models.CASCADE, related_name='sustituciones_sale')
    jugador_entra = models.ForeignKey(Jugador, on_delete=models.CASCADE, related_name='sustituciones_entra')
    minuto = models.PositiveIntegerField(blank=True, null=True)
    observacion = models.CharField(max_length=150, blank=True, null=True)
    creado_en = models.DateTimeField(auto_now_add=True, blank=True, null=True, verbose_name='Creado en')

    class Meta:
        verbose_name = 'Sustitución del partido'
        verbose_name_plural = 'Sustituciones del partido'
        ordering = ['equipo__nombre', 'minuto', 'id']

    def __str__(self):
        return f"{self.partido} - Sale {self.jugador_sale} / Entra {self.jugador_entra}"


class AccionSinConexionPartido(models.Model):
    """Identificador persistente para no repetir anotaciones tras un reintento."""

    clave = models.UUIDField(unique=True)
    partido = models.ForeignKey(Partido, on_delete=models.CASCADE, related_name="acciones_sin_conexion")
    usuario = models.ForeignKey(User, on_delete=models.CASCADE, related_name="acciones_sin_conexion_partido")
    accion = models.CharField(max_length=80)
    creada_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["partido", "usuario"], name="accion_offline_part_usuario")]


class IncidenciaReglaEdad(models.Model):
    ESTADOS = [
        ("ABIERTA", "Abierta"),
        ("CORREGIDA", "Corregida"),
    ]

    partido = models.ForeignKey(Partido, on_delete=models.CASCADE, related_name="incidencias_reglas_edad")
    equipo = models.ForeignKey(Equipo, on_delete=models.CASCADE, related_name="incidencias_reglas_edad")
    sustitucion_inicio = models.ForeignKey(
        SustitucionPartido,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="incidencias_reglas_edad",
    )
    estado = models.CharField(max_length=15, choices=ESTADOS, default="ABIERTA")
    errores = models.JSONField(default=list, blank=True)
    segundo_inicio = models.PositiveIntegerField(default=0)
    minuto_inicio = models.PositiveIntegerField(default=0)
    periodo_inicio = models.CharField(max_length=5, blank=True)
    iniciada_en = models.DateTimeField(auto_now_add=True)
    segundo_fin = models.PositiveIntegerField(blank=True, null=True)
    minuto_fin = models.PositiveIntegerField(blank=True, null=True)
    finalizada_en = models.DateTimeField(blank=True, null=True)
    duracion_segundos = models.PositiveIntegerField(blank=True, null=True)
    confirmada = models.BooleanField(default=False)
    creada_por = models.ForeignKey(User, on_delete=models.SET_NULL, blank=True, null=True, related_name="incidencias_regla_edad_creadas")
    corregida_por = models.ForeignKey(User, on_delete=models.SET_NULL, blank=True, null=True, related_name="incidencias_regla_edad_corregidas")

    class Meta:
        ordering = ["-iniciada_en", "-id"]
        indexes = [
            models.Index(fields=["partido", "equipo", "estado"], name="inc_regla_part_eq_estado"),
        ]

    def __str__(self):
        return f"{self.partido} - {self.equipo} - {self.estado}"

