import functools
import hmac
import ipaddress
import json
import logging
import math
import re
import secrets
import uuid
from collections import defaultdict
from datetime import timedelta

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.core.mail import send_mail
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import (
    Avg, BigIntegerField, Case, Count, DurationField, ExpressionWrapper, F, Max,
    OuterRef, ProtectedError, Q, Subquery, Sum, Value, When
)
from django.db.models.functions import Cast, NullIf, Replace, Trim
from django.http import JsonResponse
from django.middleware.csrf import CsrfViewMiddleware
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_POST
from django.views.generic import CreateView, DetailView
from webpush import send_user_notification

from usuariosApp.forms import ComentarioForm, CustomUserCreationForm, ProductoForm
from usuariosApp.models import (
    ApelacionSuspension, AuditoriaAdmin, Comentario, Conversation, Favorito,
    Message, MessageReport, PagoComision, PagoDestacado, Pedido, Perfil,
    Producto, Reporte, ReporteComentario, Sede, SolicitudEliminacionCuenta,
    VerificationCode
)
from usuariosApp.moderation import analyze_message
from usuariosApp.transbank_service import (
    confirmar_transaccion_webpay, es_modo_simulacion, iniciar_transaccion_webpay
)

logger = logging.getLogger(__name__)

# ==============================================================================
# CONSTANTES DE SEGURIDAD, TIEMPOS Y MÁQUINA DE ESTADOS
# ==============================================================================

TIEMPO_EXPIRACION_SOLICITUD_SEGUNDOS = 3600       # 1 hora para responder propuesta
TIEMPO_EXPIRACION_ACORDADO_SEGUNDOS = 3 * 86400   # 72 horas para avanzar desde acordado
TIEMPO_AUTO_COMPLETAR_ENVIO_SEGUNDOS = 7 * 86400  # 7 días para cierre automático de envío despachado
TIEMPO_ESPERA_INASISTENCIA_SEGUNDOS = 600         # 10 minutos de espera mínima en campus
RADIO_MAXIMO_CHECKIN_METROS = 150                 # Geocerca máxima en punto de encuentro
MAX_LONGITUD_MENSAJE_CHAT = 2000
MAX_INTENTOS_QR = 8                               # Límite de intentos fallidos de escaneo QR

ESTADOS_PEDIDO_EN_CURSO = ['solicitado', 'propuesto', 'acordado', 'en_camino', 'en_sitio', 'enviado']
ESTADOS_PEDIDO_COMPROMETIDO = ['acordado', 'en_camino', 'en_sitio', 'enviado']
ESTADOS_PEDIDO_CANCELABLES_USUARIO = ['solicitado', 'propuesto', 'acordado', 'en_camino']
ESTADOS_PEDIDO_CERRADOS = ['completado', 'cancelado_inasistencia', 'rechazado', 'expirado', 'cancelado_admin']

TRANSICIONES_TRACKING_VALIDAS = {
    'acordado': ('en_camino',),
    'en_camino': ('en_camino', 'en_sitio'),
    'en_sitio': ('en_sitio',),
}

VERIFICATION_CODE_TTL_MINUTES = 15
VERIFICATION_RESEND_COOLDOWN_SECONDS = 30
VERIFICATION_MAX_RESENDS = 3
VERIFICATION_MAX_ATTEMPTS = 5

LOGIN_MAX_ATTEMPTS = 6
LOGIN_LOCKOUT_SECONDS = 600  # 10 minutos

BUY_ORDER_COMISION_RE = re.compile(r'^RXM-\d+-[A-F0-9]{8}$')
BUY_ORDER_DESTACADO_RE = re.compile(r'^RXM-DST-\d+-[137]D-[A-F0-9]{8}$')
INVISIBLE_UNICODE_RE = re.compile(r'[\u00ad\u200b-\u200f\u2060\ufeff]')

MENSAJE_TRACKING_CAMINO = '🚶 Voy en camino al punto de encuentro.'
MENSAJE_TRACKING_SITIO = '📍 Llegué al punto de encuentro pactado.'
PREFIJOS_MENSAJE_RESERVADOS = ('🚶', '📍', '🛡️', '✅', '⌛', '📦', '🚚', '⚠️', '🚫', '❌', '🤝', '💳', '🔒')


# ==============================================================================
# UTILIDADES DE SEGURIDAD, RED, AUDITORÍA Y GEOLOCALIZACIÓN
# ==============================================================================

def _validar_ip(ip_raw):
    """Valida que la cadena corresponda a una dirección IPv4 o IPv6 válida."""
    if not ip_raw:
        return None
    try:
        return str(ipaddress.ip_address(ip_raw.strip()))
    except ValueError:
        return None


def _obtener_ip_cliente(request):
    """
    Obtiene y valida la IP real del cliente confiando en cabeceras de proxy/CDN únicamente
    cuando REMOTE_ADDR pertenece a los proxies de confianza configurados.
    """
    if not request:
        return None
    remote_addr = (request.META.get('REMOTE_ADDR') or '').strip()
    trusted_proxies = getattr(settings, 'TRUSTED_PROXY_IPS', {'127.0.0.1', '::1'})

    if remote_addr in trusted_proxies:
        cf_connecting_ip = _validar_ip(request.META.get('HTTP_CF_CONNECTING_IP', ''))
        if cf_connecting_ip:
            return cf_connecting_ip
        x_real_ip = _validar_ip(request.META.get('HTTP_X_REAL_IP', ''))
        if x_real_ip:
            return x_real_ip
        x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR', '').strip()
        if x_forwarded_for:
            partes = [p.strip() for p in x_forwarded_for.split(',') if p.strip()]
            if partes:
                ip_xff = _validar_ip(partes[-1])
                if ip_xff:
                    return ip_xff
    return _validar_ip(remote_addr)


def _incrementar_rate_limit(cache_key, limite, timeout_segundos):
    """
    Incrementa de forma atómica un contador de rate-limiting en caché.
    Retorna (excedido: bool, intentos_actuales: int).
    """
    if cache.add(cache_key, 1, timeout=timeout_segundos):
        return (1 > limite), 1
    try:
        actual = cache.incr(cache_key)
    except ValueError:
        cache.set(cache_key, 1, timeout=timeout_segundos)
        actual = 1
    return (actual > limite), actual


def _limpiar_texto_invisible(texto):
    """Elimina caracteres Unicode invisibles/de control de formato y recorta espacios."""
    if texto is None:
        return ''
    return INVISIBLE_UNICODE_RE.sub('', str(texto)).strip()


def _sanitizar_detalle_rechazo(detalle_raw):
    """Evita exponer mensajes técnicos o excepciones crudas del SDK de Transbank al usuario final."""
    fallback = 'Transacción rechazada o anulada'
    if not detalle_raw or not isinstance(detalle_raw, str):
        return fallback
    texto = _limpiar_texto_invisible(detalle_raw)
    if not texto or len(texto) > 80:
        return fallback
    marcadores_tecnicos = (
        'traceback', 'exception', 'error:', 'http://', 'https://',
        'file "', 'line ', '{', '}', '[', ']', '<', '>', '\\', '/'
    )
    texto_lower = texto.lower()
    if any(m in texto_lower for m in marcadores_tecnicos):
        return fallback
    if not re.match(r'^[A-Za-z0-9ÁÉÍÓÚáéíóúÑñÜü .,;:()\-]+$', texto):
        return fallback
    return texto


def _registrar_auditoria(request, accion, detalle, usuario_afectado=None, es_sistema=False):
    """Registra de forma inmutable cualquier intervención administrativa o sanción automática."""
    try:
        AuditoriaAdmin.objects.create(
            administrador=None if es_sistema else (request.user if request and request.user.is_authenticated else None),
            usuario_afectado=usuario_afectado,
            accion=accion,
            detalle=detalle,
            ip_origen=_obtener_ip_cliente(request) if request else None,
        )
    except Exception:
        logger.exception("Error registrando auditoría (%s)", accion)


def _usuario_esta_baneado(user):
    """Comprueba de forma segura si el usuario posee suspensión/baneo activo en su perfil."""
    if not user or not user.is_authenticated:
        return False
    perfil = getattr(user, 'perfil', None)
    return bool(perfil and getattr(perfil, 'esta_baneado', False))


def _usuario_habilitado_operar(user, request=None):
    """
    Verifica que la cuenta esté activa, no sea staff/admin y no posea baneo en Perfil.
    Cuando se provee `request` y el usuario está suspendido/baneado, ejecuta `logout(request)`
    y retorna un `JsonResponse` HTTP 403 indicando la suspensión.
    """
    if not user or not user.is_authenticated:
        return False
    if not user.is_active or _usuario_esta_baneado(user):
        if request is not None:
            logout(request)
            return JsonResponse(
                {'ok': False, 'banned': True, 'error': 'Tu cuenta ha sido suspendida.'},
                status=403
            )
        return False
    if user.is_staff or user.is_superuser:
        return False
    return True


def _sesion_usuario_activa(request):
    """Valida que la sesión autenticada siga activa y sin suspensión/baneo (incluye staff)."""
    user = getattr(request, 'user', None)
    if not user or not user.is_authenticated:
        return False
    if not user.is_active or _usuario_esta_baneado(user):
        return False
    return True


def _requerir_sesion_activa(view_func):
    """Decorador que valida sesión activa/no baneada ejecutando logout si la cuenta fue suspendida."""
    @functools.wraps(view_func)
    def _wrapped_view(request, *args, **kwargs):
        if not _sesion_usuario_activa(request):
            if request.user.is_authenticated:
                logout(request)
            accepts_json = (
                request.headers.get('x-requested-with') == 'XMLHttpRequest'
                or 'application/json' in (request.headers.get('accept') or '')
            )
            if accepts_json:
                return JsonResponse(
                    {'banned': True, 'error': 'Tu cuenta se encuentra suspendida o inactiva.'},
                    status=403
                )
            messages.error(request, 'Tu cuenta se encuentra suspendida o inactiva.')
            return redirect('login')
        return view_func(request, *args, **kwargs)
    return _wrapped_view


def _validar_csrf_manual(request):
    """Valida token CSRF manualmente en callbacks @csrf_exempt cuando operan en modo simulación."""
    middleware = CsrfViewMiddleware(lambda r: None)
    return middleware.process_view(request, None, (), {})


def _parsear_json_body(request):
    """Parsea el cuerpo JSON de forma segura garantizando que sea un diccionario."""
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict):
            return None
        return data
    except (json.JSONDecodeError, ValueError, TypeError):
        return None


def _parsear_coordenadas(lat_raw, lng_raw):
    """
    Valida y convierte coordenadas GPS verificando tipo float, descartando NaN, Inf,
    el punto nulo (0.0, 0.0) y rangos fuera de [-90, 90] / [-180, 180].
    """
    if isinstance(lat_raw, bool) or isinstance(lng_raw, bool):
        return None, None
    try:
        lat = float(lat_raw)
        lng = float(lng_raw)
    except (TypeError, ValueError):
        return None, None
    if math.isnan(lat) or math.isnan(lng) or math.isinf(lat) or math.isinf(lng):
        return None, None
    if lat == 0.0 and lng == 0.0:
        return None, None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
        return None, None
    return lat, lng


def _parsear_coordenadas_gps(lat_raw, lng_raw):
    """Alias compatible hacia _parsear_coordenadas."""
    return _parsear_coordenadas(lat_raw, lng_raw)


def _anonimizar_y_desactivar_usuario(usuario):
    """
    Fallback seguro de anonimización si existen restricciones referenciales (ProtectedError)
    en registros contables o historial de pedidos de terceros.
    """
    sufijo = uuid.uuid4().hex[:10]
    usuario.is_active = False
    usuario.username = f"eliminado_{usuario.id}_{sufijo}"
    usuario.email = f"eliminado_{usuario.id}_{sufijo}@anonimo.rexmarket.local"
    usuario.first_name = "Usuario"
    usuario.last_name = "Eliminado"
    usuario.set_unusable_password()
    usuario.save(update_fields=[
        'is_active', 'username', 'email', 'first_name', 'last_name', 'password'
    ])

    perfil = getattr(usuario, 'perfil', None)
    if perfil:
        perfil.esta_baneado = True
        perfil.comuna = ""
        perfil.save(update_fields=['esta_baneado', 'comuna'])


def calcular_distancia_metros(lat1, lon1, lat2, lon2):
    """Calcula la distancia geodésica en metros entre dos coordenadas GPS mediante Haversine."""
    radio_tierra_m = 6371000.0
    phi1 = math.radians(float(lat1))
    phi2 = math.radians(float(lat2))
    dphi = math.radians(float(lat2) - float(lat1))
    dlambda = math.radians(float(lon2) - float(lon1))
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * radio_tierra_m * math.atan2(math.sqrt(a), math.sqrt(1 - a))

def _obtener_radio_checkin_pedido(pedido) -> int:
    sede = None
    if getattr(pedido, "conversacion_id", None) and pedido.conversacion.producto:
        sede = pedido.conversacion.producto.sede
    if sede is None:
        perfil_vendedor = getattr(pedido.vendedor, "perfil", None)
        sede = getattr(perfil_vendedor, "sede", None)
    return (
        getattr(sede, "radio_permitido_metros", None)
        or RADIO_MAXIMO_CHECKIN_METROS
    )


def _despachar_eventos_ws(eventos):
    """
    Despacha eventos WebSocket/WebPush fuera de transacciones DB (vía transaction.on_commit)
    para evitar lecturas sucias en clientes y retención de locks en MariaDB.
    """
    if not eventos:
        return
    channel_layer = get_channel_layer()
    for ev in eventos:
        tipo = ev.get('kind')
        if tipo == 'ws_group':
            try:
                async_to_sync(channel_layer.group_send)(ev['group'], ev['payload'])
            except Exception as e:
                logger.warning("Error emitiendo evento WS (%s): %s", ev.get('group'), e)
        elif tipo == 'webpush':
            try:
                send_user_notification(user=ev['user'], payload=ev['payload'], ttl=ev.get('ttl', 1000))
            except Exception as e:
                logger.warning("Error enviando WebPush a usuario %s: %s", getattr(ev.get('user'), 'id', '?'), e)


def _ejecutar_post_commit(eventos):
    """Programa el despacho de eventos en tiempo real al confirmar la transacción actual."""
    if not eventos:
        return
    transaction.on_commit(lambda: _despachar_eventos_ws(eventos))


# ==============================================================================
# HELPERS DE EXPIRACIÓN, RESERVA Y CASCADA DE CONCURRENCIA
# Jerarquía estricta de bloqueo: Producto -> Pedido -> User -> Perfil
# ==============================================================================

def _prebloquear_compromisos_usuario(usuario_id, extra_producto_ids=None, extra_pedido_ids=None):
    """
    Pre-bloquea en orden estricto Producto -> Pedido todos los compromisos activos
    de un usuario antes de adquirir locks sobre User y Perfil (previene deadlocks).
    Debe llamarse dentro de transaction.atomic().
    """
    pedidos_cand = list(
        Pedido.objects.filter(
            Q(comprador_id=usuario_id) | Q(vendedor_id=usuario_id),
            estado__in=ESTADOS_PEDIDO_EN_CURSO
        ).values_list('id', 'conversacion__producto_id')
    )
    productos_vendedor_ids = list(
        Producto.objects.filter(vendedor_id=usuario_id, vendido=False).values_list('id', flat=True)
    )
    producto_ids = sorted(
        {prid for _, prid in pedidos_cand if prid is not None}
        | set(productos_vendedor_ids)
        | set(extra_producto_ids or ())
    )
    pedido_ids = sorted(
        {pid for pid, _ in pedidos_cand}
        | set(extra_pedido_ids or ())
    )

    if producto_ids:
        list(Producto.objects.select_for_update().filter(id__in=producto_ids).order_by('id'))
    if pedido_ids:
        list(Pedido.objects.select_for_update().filter(id__in=pedido_ids).order_by('id'))


def _verificar_expiracion_pedidos(producto=None, conversacion=None, usuario=None):
    """
    1) Caduca automáticamente solicitudes en estado 'solicitado' / 'propuesto' que superen
       1 hora sin respuesta y libera reservas huérfanas.
    2) Caduca automáticamente coordinaciones en estado 'acordado' que superen 72 horas sin avanzar,
       limpiando token_qr y liberando la reserva del artículo.
    3) Auto-completa envíos en estado 'enviado' tras 7 días desde el despacho, marcando el producto
       como vendido y cerrando en cascada los demás chats.
    Respeta siempre el orden de bloqueo Producto -> Pedido.
    """
    es_global = (producto is None and conversacion is None and usuario is None)
    if es_global and not cache.add('rxm_exp_global_lock', 1, timeout=15):
        return 0

    ahora = timezone.now()
    limite_solicitado = ahora - timedelta(seconds=TIEMPO_EXPIRACION_SOLICITUD_SEGUNDOS)
    limite_acordado = ahora - timedelta(seconds=TIEMPO_EXPIRACION_ACORDADO_SEGUNDOS)
    limite_envio = ahora - timedelta(seconds=TIEMPO_AUTO_COMPLETAR_ENVIO_SEGUNDOS)
    eventos_ws = []

    solicitados_qs = Pedido.objects.filter(
        estado__in=['solicitado', 'propuesto'],
        fecha_creacion__lte=limite_solicitado
    )
    acordados_qs = Pedido.objects.filter(
        estado='acordado',
        fecha_actualizacion__lte=limite_acordado
    )
    envios_qs = Pedido.objects.filter(
        tipo_entrega='envio',
        estado='enviado',
        fecha_actualizacion__lte=limite_envio
    )

    if conversacion is not None:
        solicitados_qs = solicitados_qs.filter(conversacion=conversacion)
        acordados_qs = acordados_qs.filter(conversacion=conversacion)
        envios_qs = envios_qs.filter(conversacion=conversacion)
    elif producto is not None:
        solicitados_qs = solicitados_qs.filter(conversacion__producto=producto)
        acordados_qs = acordados_qs.filter(conversacion__producto=producto)
        envios_qs = envios_qs.filter(conversacion__producto=producto)
    elif usuario is not None:
        filtro_usuario = Q(comprador=usuario) | Q(vendedor=usuario)
        solicitados_qs = solicitados_qs.filter(filtro_usuario)
        acordados_qs = acordados_qs.filter(filtro_usuario)
        envios_qs = envios_qs.filter(filtro_usuario)

    candidatos_sol = list(solicitados_qs.values_list('id', 'conversacion__producto_id'))
    candidatos_aco = list(acordados_qs.values_list('id', 'conversacion__producto_id'))
    candidatos_env = list(envios_qs.values_list('id', 'conversacion__producto_id'))

    if not candidatos_sol and not candidatos_aco and not candidatos_env:
        return 0

    sol_ids = sorted({cid for cid, _ in candidatos_sol})
    aco_ids = sorted({cid for cid, _ in candidatos_aco})
    env_ids = sorted({cid for cid, _ in candidatos_env})
    producto_ids = sorted(
        {pid for _, pid in candidatos_sol if pid is not None}
        | {pid for _, pid in candidatos_aco if pid is not None}
        | {pid for _, pid in candidatos_env if pid is not None}
    )

    procesados = 0
    with transaction.atomic():
        productos_lock = {
            p.id: p
            for p in Producto.objects.select_for_update().filter(id__in=producto_ids).order_by('id')
        }

        expirados = []
        if sol_ids:
            expirados = list(
                Pedido.objects.select_for_update()
                .filter(
                    id__in=sol_ids,
                    estado__in=['solicitado', 'propuesto'],
                    fecha_creacion__lte=limite_solicitado
                )
                .select_related('conversacion', 'vendedor', 'comprador')
                .order_by('id')
            )

        acordados_vencidos = []
        if aco_ids:
            acordados_vencidos = list(
                Pedido.objects.select_for_update()
                .filter(id__in=aco_ids, estado='acordado', fecha_actualizacion__lte=limite_acordado)
                .select_related('conversacion', 'vendedor', 'comprador')
                .order_by('id')
            )

        envios_vencidos = []
        if env_ids:
            envios_vencidos = list(
                Pedido.objects.select_for_update()
                .filter(
                    id__in=env_ids,
                    tipo_entrega='envio',
                    estado='enviado',
                    fecha_actualizacion__lte=limite_envio
                )
                .select_related('conversacion', 'vendedor', 'comprador')
                .order_by('id')
            )

        if not expirados and not acordados_vencidos and not envios_vencidos:
            return 0

        for ped in expirados:
            ped.estado = 'expirado'
            ped.token_qr = None
            ped.save(update_fields=['estado', 'token_qr', 'fecha_actualizacion'])
            procesados += 1

            conv = ped.conversacion
            prod_id = getattr(conv, 'producto_id', None)
            prod_lock = productos_lock.get(prod_id)
            if prod_lock and not prod_lock.vendido:
                tiene_acuerdo_activo = Pedido.objects.filter(
                    conversacion__producto=prod_lock,
                    estado__in=ESTADOS_PEDIDO_COMPROMETIDO
                ).exists()
                if not tiene_acuerdo_activo and prod_lock.reservado:
                    prod_lock.liberar_reserva()

            if conv:
                msg_texto = (
                    "🛡️ [Sistema] La propuesta de entrega expiró automáticamente tras 1 hora sin respuesta. "
                    "El artículo vuelve a estar libre para coordinar."
                )
                Message.objects.create(
                    conversation=conv,
                    sender=ped.vendedor,
                    content=msg_texto
                )
                eventos_ws.append({
                    'kind': 'ws_group',
                    'group': f'chat_{conv.id}',
                    'payload': {'type': 'chat_update', 'sender_id': 0}
                })

        for ped in acordados_vencidos:
            ped.estado = 'expirado'
            ped.token_qr = None
            ped.save(update_fields=['estado', 'token_qr', 'fecha_actualizacion'])
            procesados += 1

            conv = ped.conversacion
            prod_id = getattr(conv, 'producto_id', None)
            prod_lock = productos_lock.get(prod_id)
            if prod_lock and not prod_lock.vendido:
                tiene_acuerdo_activo = Pedido.objects.filter(
                    conversacion__producto=prod_lock,
                    estado__in=ESTADOS_PEDIDO_COMPROMETIDO
                ).exists()
                if not tiene_acuerdo_activo and prod_lock.reservado:
                    prod_lock.liberar_reserva()
                    _notificar_liberacion_reserva_otros_chats(prod_lock, conv, ped.vendedor)

            if conv:
                msg_aco = (
                    "🛡️ [Sistema] La coordinación acordada expiró automáticamente tras 72 horas sin movimiento. "
                    "La reserva fue liberada y el artículo vuelve a estar disponible."
                )
                Message.objects.create(
                    conversation=conv,
                    sender=ped.vendedor,
                    content=msg_aco
                )
                eventos_ws.append({
                    'kind': 'ws_group',
                    'group': f'chat_{conv.id}',
                    'payload': {'type': 'chat_update', 'sender_id': 0}
                })

        for ped in envios_vencidos:
            ped.estado = 'completado'
            ped.save(update_fields=['estado', 'fecha_actualizacion'])
            procesados += 1

            conv = ped.conversacion
            prod_id = getattr(conv, 'producto_id', None)
            prod_lock = productos_lock.get(prod_id)
            if prod_lock and not prod_lock.vendido:
                prod_lock.marcar_como_vendido()
                _notificar_cierre_cascada_otros_chats(
                    prod_lock,
                    conv,
                    ped.vendedor,
                    texto_personalizado="🛡️ [Sistema] Este artículo ya fue vendido y dejó de estar disponible."
                )

            if conv:
                msg_envio = (
                    "🛡️ [Sistema] Entrega confirmada automáticamente tras 7 días desde el despacho del envío. "
                    "Transacción completada."
                )
                Message.objects.create(
                    conversation=conv,
                    sender=ped.vendedor,
                    content=msg_envio
                )
                eventos_ws.append({
                    'kind': 'ws_group',
                    'group': f'chat_{conv.id}',
                    'payload': {'type': 'chat_update', 'sender_id': 0}
                })

        _ejecutar_post_commit(eventos_ws)

    return procesados


def _construir_eventos_notificacion_chat(otra_conv, receptor, vendedor, msg_texto, incluir_push_campana=True):
    """Construye los payloads WebSocket para notificar cambios de estado en chats paralelos."""
    eventos = []
    if incluir_push_campana and receptor:
        eventos.append({
            'kind': 'ws_group',
            'group': f'notificaciones_{receptor.id}',
            'payload': {
                'type': 'send_notification',
                'data': {
                    'type': 'nueva_notificacion',
                    'latest_message': {
                        'id': 0,
                        'sender': vendedor.first_name or vendedor.username,
                        'content': msg_texto,
                        'conversation_id': otra_conv.id
                    }
                }
            }
        })
    eventos.append({
        'kind': 'ws_group',
        'group': f'chat_{otra_conv.id}',
        'payload': {
            'type': 'chat_update',
            'sender_id': vendedor.id
        }
    })
    return eventos


def _cancelar_otras_propuestas_al_reservar(producto, conversacion_acordada, vendedor):
    """
    Al aprobar una entrega y reservar el artículo, rechaza solicitudes pendientes en otros
    chats del mismo producto y programa notificaciones post-commit.
    """
    if not producto:
        return

    otras_convs = (
        Conversation.objects.filter(producto=producto)
        .exclude(id=conversacion_acordada.id)
        .prefetch_related('participants', 'hidden_by')
    )
    eventos_ws = []

    for otra_conv in otras_convs:
        pendientes = Pedido.objects.select_for_update().filter(
            conversacion=otra_conv,
            estado__in=['solicitado', 'propuesto']
        )
        tenia_propuesta = pendientes.exists()
        if tenia_propuesta:
            pendientes.update(estado='rechazado', token_qr=None, fecha_actualizacion=timezone.now())

        participantes = list(otra_conv.participants.all())
        ocultos_ids = {u.id for u in otra_conv.hidden_by.all()}
        receptor = next((u for u in participantes if u.is_active and u.id != vendedor.id), None)
        if not receptor:
            continue

        if not tenia_propuesta and receptor.id in ocultos_ids:
            continue

        msg_texto = (
            "🛡️ [Sistema] El vendedor acaba de reservar este producto con otro estudiante, "
            "por lo que otras propuestas pendientes quedaron canceladas. "
            "Si esa entrega no se concreta, volverá a quedar disponible."
        )
        Message.objects.create(
            conversation=otra_conv,
            sender=vendedor,
            content=msg_texto
        )
        eventos_ws.extend(_construir_eventos_notificacion_chat(
            otra_conv, receptor, vendedor, msg_texto, incluir_push_campana=True
        ))

    _ejecutar_post_commit(eventos_ws)


def _notificar_liberacion_reserva_otros_chats(producto, conversacion_origen, vendedor):
    """
    Si una reserva se cae (por inasistencia, cancelación o anulación), avisa a los
    demás chats activos por ese artículo que volvió a estar disponible.
    """
    if not producto or producto.vendido or producto.reservado or producto.cancelado or not producto.activo:
        return

    otras_convs = (
        Conversation.objects.filter(producto=producto)
        .prefetch_related('participants', 'hidden_by')
    )
    if conversacion_origen:
        otras_convs = otras_convs.exclude(id=conversacion_origen.id)

    eventos_ws = []
    for otra_conv in otras_convs:
        participantes = list(otra_conv.participants.all())
        ocultos_ids = {u.id for u in otra_conv.hidden_by.all()}
        receptor = next((u for u in participantes if u.is_active and u.id != vendedor.id), None)
        if not receptor or receptor.id in ocultos_ids:
            continue

        msg_texto = "🛡️ [Sistema] Este producto volvió a estar disponible para coordinar compra."
        Message.objects.create(
            conversation=otra_conv,
            sender=vendedor,
            content=msg_texto
        )
        eventos_ws.extend(_construir_eventos_notificacion_chat(
            otra_conv, receptor, vendedor, msg_texto, incluir_push_campana=False
        ))

    _ejecutar_post_commit(eventos_ws)


def _notificar_cierre_cascada_otros_chats(producto, conversacion_ganadora, vendedor, texto_personalizado=None):
    """
    Cuando un producto se marca como vendido o eliminado, cierra propuestas pendientes
    y notifica en cascada a los demás chats abiertos por ese producto.
    """
    if not producto:
        return

    otras_convs = (
        Conversation.objects.filter(producto=producto)
        .prefetch_related('participants', 'hidden_by')
    )
    if conversacion_ganadora:
        otras_convs = otras_convs.exclude(id=conversacion_ganadora.id)

    eventos_ws = []
    msg_texto = texto_personalizado or "🛡️ [Sistema] Este artículo ya fue vendido y dejó de estar disponible."

    for otra_conv in otras_convs:
        pendientes = Pedido.objects.select_for_update().filter(
            conversacion=otra_conv,
            estado__in=['solicitado', 'propuesto']
        )
        tenia_propuesta = pendientes.exists()
        if tenia_propuesta:
            pendientes.update(estado='rechazado', token_qr=None, fecha_actualizacion=timezone.now())

        participantes = list(otra_conv.participants.all())
        ocultos_ids = {u.id for u in otra_conv.hidden_by.all()}
        receptor = next((u for u in participantes if u.is_active and u.id != vendedor.id), None)
        if not receptor:
            continue

        if not tenia_propuesta and receptor.id in ocultos_ids:
            continue

        Message.objects.create(
            conversation=otra_conv,
            sender=vendedor,
            content=msg_texto
        )
        eventos_ws.extend(_construir_eventos_notificacion_chat(
            otra_conv, receptor, vendedor, msg_texto, incluir_push_campana=True
        ))

    _ejecutar_post_commit(eventos_ws)


def _liberar_compromisos_por_suspension(usuario_suspendido, actor=None):
    """
    Cuando una cuenta es suspendida o dada de baja, cancela sus pedidos activos en curso,
    libera las reservas de compradores inocentes, desactiva publicaciones no vendidas
    del sancionado y notifica a las contrapartes.
    Debe invocarse dentro de transaction.atomic() respetando el orden Producto -> Pedido.
    """
    if not usuario_suspendido:
        return 0

    pedidos_candidatos = list(
        Pedido.objects.filter(
            Q(comprador=usuario_suspendido) | Q(vendedor=usuario_suspendido),
            estado__in=ESTADOS_PEDIDO_EN_CURSO
        ).values_list('id', 'conversacion__producto_id')
    )
    productos_vendedor_ids = list(
        Producto.objects.filter(vendedor=usuario_suspendido, vendido=False).values_list('id', flat=True)
    )

    pedido_ids = sorted({pid for pid, _ in pedidos_candidatos})
    producto_ids = sorted({prid for _, prid in pedidos_candidatos if prid is not None} | set(productos_vendedor_ids))

    productos_lock = {}
    if producto_ids:
        productos_lock = {
            p.id: p
            for p in Producto.objects.select_for_update().filter(id__in=producto_ids).order_by('id')
        }

    pedidos_lock = []
    if pedido_ids:
        pedidos_lock = list(
            Pedido.objects.select_for_update()
            .filter(id__in=pedido_ids, estado__in=ESTADOS_PEDIDO_EN_CURSO)
            .select_related('conversacion', 'comprador', 'vendedor')
            .order_by('id')
        )

    eventos_ws = []
    ahora_txt = timezone.localtime().strftime('%d/%m/%Y %H:%M')

    for ped in pedidos_lock:
        ped.estado = 'cancelado_admin'
        ped.token_qr = None
        ped.resolucion_admin = (
            f"[{ahora_txt}] Sistema: Cancelado automáticamente por suspensión o baja de cuenta ({usuario_suspendido.username})."
        )
        ped.save(update_fields=['estado', 'token_qr', 'resolucion_admin', 'fecha_actualizacion'])

        cache.delete_many([
            f"pedido_en_camino_{ped.id}_{ped.comprador_id}",
            f"pedido_en_camino_{ped.id}_{ped.vendedor_id}",
        ])

        conv = ped.conversacion
        prod_lock = productos_lock.get(getattr(conv, 'producto_id', None))
        if prod_lock and not prod_lock.vendido:
            if prod_lock.vendedor_id == usuario_suspendido.id:
                prod_lock.reservado = False
                prod_lock.activo = False
                prod_lock.save(update_fields=['reservado', 'activo'])
            else:
                prod_lock.liberar_reserva()
                _notificar_liberacion_reserva_otros_chats(prod_lock, conv, ped.vendedor)

        if conv:
            emisor_msg = actor if (actor and actor.is_authenticated) else (
                ped.vendedor if ped.vendedor_id != usuario_suspendido.id else ped.comprador
            )
            receptor = ped.comprador if ped.comprador_id != usuario_suspendido.id else ped.vendedor
            msg_texto = (
                "🛡️ [Sistema] Esta coordinación fue cancelada automáticamente porque "
                "la cuenta de la contraparte fue suspendida o dada de baja."
            )
            Message.objects.create(
                conversation=conv,
                sender=emisor_msg,
                content=msg_texto
            )
            if receptor and receptor.is_active:
                eventos_ws.extend(_construir_eventos_notificacion_chat(
                    conv, receptor, emisor_msg, msg_texto, incluir_push_campana=True
                ))

    for prod in productos_lock.values():
        if prod.vendedor_id == usuario_suspendido.id and not prod.vendido and (prod.activo or prod.reservado):
            prod.activo = False
            prod.reservado = False
            prod.save(update_fields=['activo', 'reservado'])

    _ejecutar_post_commit(eventos_ws)
    return len(pedidos_lock)


# ==============================================================================
# AUTENTICACIÓN, VERIFICACIÓN INSTITUCIONAL Y REGISTRO SEGURO
# ==============================================================================

def _generar_codigo_verificacion():
    """Genera un código alfanumérico de 6 caracteres criptográficamente seguro (sin caracteres confusos)."""
    alfabeto = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alfabeto) for _ in range(6))


def _enviar_correo_verificacion(user, codigo):
    from_email = settings.DEFAULT_FROM_EMAIL
    try:
        send_mail(
            'Verifica tu correo institucional - RexMarket',
            (
                f'Hola {user.first_name},\n\n'
                f'Tu código de verificación es: {codigo}\n\n'
                f'Este código es válido por {VERIFICATION_CODE_TTL_MINUTES} minutos. '
                f'Ingrésalo en la pantalla de verificación para activar tu cuenta en RexMarket.'
            ),
            from_email,
            [user.email],
            fail_silently=False,
        )
        return True
    except Exception:
        logger.exception("Error enviando correo de verificación a %s", user.email)
        return False


class SignUpView(CreateView):
    form_class = CustomUserCreationForm
    template_name = "registration/signup.html"
    success_url = reverse_lazy("verify_email")

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            return redirect('home')
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        # Prevención de Account Squatting: libera cuentas inactivas no baneadas cuyo código expiró o no existe
        rut_raw = request.POST.get('username', '').strip()
        email_raw = request.POST.get('email', '').strip().lower()
        rut_norm = _formatear_rut_login(rut_raw) if rut_raw else ''

        filtros = Q()
        if rut_norm:
            filtros |= Q(username__iexact=rut_norm)
        if rut_raw and rut_raw != rut_norm:
            filtros |= Q(username__iexact=rut_raw)
        if email_raw:
            filtros |= Q(email__iexact=email_raw)

        if filtros:
            with transaction.atomic():
                candidatos = list(
                    User.objects.select_for_update()
                    .select_related('perfil')
                    .filter(filtros, is_active=False, is_staff=False, is_superuser=False)
                    .order_by('id')
                )
                for cand in candidatos:
                    perfil_cand = getattr(cand, 'perfil', None)
                    if perfil_cand and perfil_cand.esta_baneado:
                        continue
                    verif = VerificationCode.objects.select_for_update().filter(user=cand).first()
                    if verif is None or (not verif.is_verified and verif.is_expired):
                        try:
                            with transaction.atomic():
                                cand.delete()
                        except ProtectedError:
                            pass

        return super().post(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        sedes = list(Sede.objects.filter(activa=True).values('id', 'nombre', 'region', 'comuna'))
        context['sedes_json'] = json.dumps(sedes)
        return context

    def form_valid(self, form):
        ip_cliente = _obtener_ip_cliente(self.request) or 'anon'
        excedido, _ = _incrementar_rate_limit(f"signup_rl_{ip_cliente}", limite=5, timeout_segundos=600)
        if excedido:
            messages.error(self.request, 'Demasiados intentos de registro desde tu red. Intenta en 10 minutos.')
            return self.form_invalid(form)

        try:
            with transaction.atomic():
                user = form.save(commit=False)
                user.is_active = False
                user.save()

                sede_seleccionada = form.cleaned_data.get('sede')
                perfil, _ = Perfil.objects.get_or_create(usuario=user)
                perfil.sede = sede_seleccionada
                if sede_seleccionada:
                    perfil.comuna = sede_seleccionada.comuna
                perfil.save()

                ahora = timezone.now()
                verification_code = _generar_codigo_verificacion()
                VerificationCode.objects.update_or_create(
                    user=user,
                    defaults={
                        'code': verification_code,
                        'is_verified': False,
                        'created_at': ahora,
                        'expires_at': ahora + timedelta(minutes=VERIFICATION_CODE_TTL_MINUTES),
                        'failed_attempts': 0,
                        'resend_count': 0,
                        'last_sent_at': ahora,
                    }
                )
        except IntegrityError:
            form.add_error('username', 'Este RUT o correo electrónico ya fue registrado.')
            return self.form_invalid(form)

        self.request.session['pending_user_id'] = user.id
        enviado = _enviar_correo_verificacion(user, verification_code)

        if enviado:
            messages.success(
                self.request,
                f'Te enviamos un código de verificación a {user.email}. Tienes {VERIFICATION_CODE_TTL_MINUTES} minutos para ingresarlo.'
            )
        else:
            messages.warning(
                self.request,
                'Tu cuenta fue creada, pero hubo un problema enviando el correo. Usa el botón "Reenviar" en unos segundos.'
            )
        return redirect(self.success_url)


class VerifyEmailView(View):
    def _get_context(self, user, record):
        cooldown = record.seconds_until_resend(VERIFICATION_RESEND_COOLDOWN_SECONDS) if record else 0
        segundos_expiracion = 0
        if record and record.expires_at:
            segundos_expiracion = max(0, int((record.expires_at - timezone.now()).total_seconds()))

        return {
            'user_email': user.email,
            'cooldown_seconds': cooldown,
            'segundos_expiracion': segundos_expiracion,
            'resends_remaining': max(0, VERIFICATION_MAX_RESENDS - (record.resend_count if record else 0)),
        }

    def get(self, request):
        user_id = request.session.get('pending_user_id')
        if not user_id:
            messages.info(request, 'Ingresa con tu cuenta o regístrate para continuar.')
            return redirect('signup')

        user = User.objects.select_related('perfil').filter(id=user_id, is_active=False).first()
        if not user:
            request.session.pop('pending_user_id', None)
            return redirect('login')

        if getattr(user, 'perfil', None) and user.perfil.esta_baneado:
            request.session.pop('pending_user_id', None)
            messages.error(request, 'Esta cuenta se encuentra suspendida por administración.')
            return redirect('login')

        record = VerificationCode.objects.filter(user=user).first()
        return render(request, 'registration/verify_email.html', self._get_context(user, record))

    def post(self, request):
        user_id = request.session.get('pending_user_id')
        if not user_id:
            messages.error(request, 'La sesión de registro ha expirado. Por favor, regístrate nuevamente.')
            return redirect('signup')

        ip_cliente = _obtener_ip_cliente(request) or 'anon'
        excedido_ip, _ = _incrementar_rate_limit(f"verify_rl_ip_{ip_cliente}", limite=20, timeout_segundos=600)
        excedido_usr, _ = _incrementar_rate_limit(f"verify_rl_usr_{user_id}", limite=10, timeout_segundos=600)
        if excedido_ip or excedido_usr:
            messages.error(request, 'Demasiados intentos de verificación en poco tiempo. Espera unos minutos.')
            user_tmp = User.objects.select_related('perfil').filter(id=user_id, is_active=False).first()
            if user_tmp:
                record_tmp = VerificationCode.objects.filter(user=user_tmp).first()
                return render(request, 'registration/verify_email.html', self._get_context(user_tmp, record_tmp))
            return redirect('signup')

        entered_code = request.POST.get('verification_code', '').strip().upper()

        with transaction.atomic():
            user = get_object_or_404(User.objects.select_for_update().select_related('perfil'), id=user_id)
            if user.is_active:
                request.session.pop('pending_user_id', None)
                return redirect('login')

            if getattr(user, 'perfil', None) and user.perfil.esta_baneado:
                request.session.pop('pending_user_id', None)
                messages.error(request, 'Esta cuenta se encuentra suspendida y no puede activarse.')
                return redirect('login')

            record = VerificationCode.objects.select_for_update().filter(user=user).first()

            if not record:
                messages.error(request, 'No existe un código activo. Solicita un reenvío.')
                return render(request, 'registration/verify_email.html', self._get_context(user, record))

            if record.failed_attempts >= VERIFICATION_MAX_ATTEMPTS:
                messages.error(
                    request,
                    'Superaste el máximo de intentos fallidos. Presiona "Reenviar" para generar un código nuevo.'
                )
                return render(request, 'registration/verify_email.html', self._get_context(user, record))

            if record.is_expired:
                messages.error(
                    request,
                    'El código ha expirado (superó los 15 minutos). Solicita uno nuevo con el botón "Reenviar".'
                )
                return render(request, 'registration/verify_email.html', self._get_context(user, record))

            if entered_code and hmac.compare_digest(record.code.upper(), entered_code):
                record.is_verified = True
                record.save(update_fields=['is_verified'])

                user.is_active = True
                user.save(update_fields=['is_active'])

                request.session.pop('pending_user_id', None)
                messages.success(request, '¡Tu cuenta ha sido activada con éxito! Ya puedes iniciar sesión.')
                return redirect('login')

            record.failed_attempts += 1
            record.save(update_fields=['failed_attempts'])
            restantes = VERIFICATION_MAX_ATTEMPTS - record.failed_attempts

        if restantes > 0:
            messages.error(request, f'Código incorrecto. Te quedan {restantes} intento(s) antes de que se bloquee.')
        else:
            messages.error(request, 'Código bloqueado por demasiados intentos fallidos. Solicita un nuevo código.')

        return render(request, 'registration/verify_email.html', self._get_context(user, record))


@require_POST
def resend_verification_code(request):
    """Endpoint AJAX para invalidar el código previo y enviar uno nuevo con cooldown de 30s."""
    user_id = request.session.get('pending_user_id')
    if not user_id:
        return JsonResponse({
            'success': False,
            'message': 'Tu sesión de registro expiró. Vuelve a registrarte.'
        }, status=401)

    user = User.objects.select_related('perfil').filter(id=user_id, is_active=False).first()
    if not user:
        return JsonResponse({
            'success': False,
            'message': 'Esta cuenta ya fue verificada o no existe.'
        }, status=400)

    if getattr(user, 'perfil', None) and user.perfil.esta_baneado:
        request.session.pop('pending_user_id', None)
        return JsonResponse({
            'success': False,
            'message': 'Esta cuenta se encuentra suspendida por administración.'
        }, status=403)

    with transaction.atomic():
        record, _ = VerificationCode.objects.select_for_update().get_or_create(
            user=user,
            defaults={'code': _generar_codigo_verificacion()}
        )

        wait_seconds = record.seconds_until_resend(VERIFICATION_RESEND_COOLDOWN_SECONDS)
        if wait_seconds > 0:
            return JsonResponse({
                'success': False,
                'cooldown': wait_seconds,
                'message': f'Debes esperar {wait_seconds} segundos antes de solicitar otro código.'
            }, status=429)

        if record.resend_count >= VERIFICATION_MAX_RESENDS:
            return JsonResponse({
                'success': False,
                'resends_remaining': 0,
                'message': 'Alcanzaste el límite máximo de 3 reenvíos. Si tienes problemas con tu correo institucional, contacta a soporte.'
            }, status=429)

        ahora = timezone.now()
        nuevo_codigo = _generar_codigo_verificacion()
        record.code = nuevo_codigo
        record.created_at = ahora
        record.expires_at = ahora + timedelta(minutes=VERIFICATION_CODE_TTL_MINUTES)
        record.failed_attempts = 0
        record.resend_count += 1
        record.last_sent_at = ahora
        record.save()
        restantes = max(0, VERIFICATION_MAX_RESENDS - record.resend_count)

    enviado = _enviar_correo_verificacion(user, nuevo_codigo)
    if not enviado:
        return JsonResponse({
            'success': False,
            'message': 'Hubo un problema al enviar el correo. Intenta nuevamente en unos segundos.'
        }, status=500)

    return JsonResponse({
        'success': True,
        'cooldown': VERIFICATION_RESEND_COOLDOWN_SECONDS,
        'segundos_expiracion': VERIFICATION_CODE_TTL_MINUTES * 60,
        'resends_remaining': restantes,
        'message': f'¡Nuevo código enviado a {user.email}! Válido por 15 minutos.'
    })


def _formatear_rut_login(rut_raw: str) -> str:
    limpio = rut_raw.upper().replace(".", "").replace("-", "").strip()
    if len(limpio) >= 2:
        return f"{limpio[:-1]}-{limpio[-1]}"
    return rut_raw.strip()


@require_http_methods(["GET", "POST"])
def login_register_view(request):
    if request.user.is_authenticated:
        if not _sesion_usuario_activa(request):
            logout(request)
        else:
            return redirect('home')

    login_form = AuthenticationForm()
    usuario_suspendido = None
    apelacion_pendiente = None

    if request.method == "POST":
        rut_ingresado = request.POST.get('username', '').strip()
        password_ingresada = request.POST.get('password', '')
        rut_normalizado = _formatear_rut_login(rut_ingresado)
        ip_cliente = _obtener_ip_cliente(request) or 'anon'

        rl_ip_key = f"login_rl_ip_{ip_cliente}"
        rl_rut_key = f"login_rl_rut_{ip_cliente}_{rut_normalizado.lower()}"

        # Umbral amplio por IP para evitar bloqueos masivos bajo NAT universitario, estricto por (IP, RUT)
        if cache.get(rl_ip_key, 0) >= LOGIN_MAX_ATTEMPTS * 6 or cache.get(rl_rut_key, 0) >= LOGIN_MAX_ATTEMPTS:
            messages.error(
                request,
                'Demasiados intentos fallidos de inicio de sesión. Por seguridad, espera 10 minutos antes de reintentar.'
            )
            return render(request, 'registration/login.html', {
                'form': login_form,
                'login_form': login_form,
                'usuario_suspendido': None,
                'apelacion_pendiente': None,
            })

        post_data = request.POST.copy()
        post_data['username'] = rut_normalizado
        login_form = AuthenticationForm(request, data=post_data)

        if login_form.is_valid():
            user = login_form.get_user()
            if _usuario_esta_baneado(user):
                if user.is_active:
                    user.is_active = False
                    user.save(update_fields=['is_active'])
                _incrementar_rate_limit(rl_ip_key, LOGIN_MAX_ATTEMPTS * 6, LOGIN_LOCKOUT_SECONDS)
                _incrementar_rate_limit(rl_rut_key, LOGIN_MAX_ATTEMPTS, LOGIN_LOCKOUT_SECONDS)
                messages.error(request, 'Tu cuenta se encuentra suspendida por administración.')
                return redirect('login')

            cache.delete(rl_rut_key)
            login(request, user)
            messages.success(request, f'¡Bienvenido de nuevo, {user.first_name or user.username}!')
            next_url = request.POST.get('next') or request.GET.get('next', '')
            if not url_has_allowed_host_and_scheme(
                next_url,
                allowed_hosts={request.get_host()},
                require_https=request.is_secure()
            ):
                next_url = 'home'
            return redirect(next_url)

        if rut_ingresado and password_ingresada:
            usuario = (
                User.objects.select_related('perfil').filter(username__iexact=rut_normalizado).first()
                or User.objects.select_related('perfil').filter(username__iexact=rut_ingresado).first()
            )
            if usuario and not usuario.is_active and usuario.check_password(password_ingresada):
                verificacion = VerificationCode.objects.filter(user=usuario, is_verified=False).first()
                perfil_usuario = getattr(usuario, 'perfil', None)
                esta_baneado = bool(perfil_usuario and perfil_usuario.esta_baneado)
                if verificacion and not esta_baneado:
                    cache.delete(rl_rut_key)
                    request.session['pending_user_id'] = usuario.id
                    messages.warning(
                        request,
                        "Tu cuenta aún no ha sido activada. Ingresa el código enviado a tu correo institucional."
                    )
                    return redirect('verify_email')

                _incrementar_rate_limit(rl_ip_key, LOGIN_MAX_ATTEMPTS * 6, LOGIN_LOCKOUT_SECONDS)
                _incrementar_rate_limit(rl_rut_key, LOGIN_MAX_ATTEMPTS, LOGIN_LOCKOUT_SECONDS)

                usuario_suspendido = usuario
                apelacion_pendiente = ApelacionSuspension.objects.filter(
                    usuario=usuario,
                    estado='pendiente'
                ).first()

                form_limpio = AuthenticationForm(initial={'username': usuario.username})
                return render(request, 'registration/login.html', {
                    'form': form_limpio,
                    'login_form': form_limpio,
                    'usuario_suspendido': usuario_suspendido,
                    'apelacion_pendiente': apelacion_pendiente,
                })

        _incrementar_rate_limit(rl_ip_key, LOGIN_MAX_ATTEMPTS * 6, LOGIN_LOCKOUT_SECONDS)
        _incrementar_rate_limit(rl_rut_key, LOGIN_MAX_ATTEMPTS, LOGIN_LOCKOUT_SECONDS)

    return render(request, 'registration/login.html', {
        'form': login_form,
        'login_form': login_form,
        'usuario_suspendido': usuario_suspendido,
        'apelacion_pendiente': apelacion_pendiente,
    })


@require_http_methods(["GET", "POST"])
def solicitar_apelacion_view(request):
    """Permite a un estudiante suspendido enviar una solicitud formal de revisión/desbaneo."""
    if request.user.is_authenticated:
        if not _sesion_usuario_activa(request):
            logout(request)
        else:
            return redirect('home')

    rut_inicial = request.GET.get('rut', '').strip()

    if request.method == 'POST':
        ip_cliente = _obtener_ip_cliente(request) or 'anon'
        excedido, _ = _incrementar_rate_limit(f"apelacion_rl_{ip_cliente}", limite=6, timeout_segundos=600)
        if excedido:
            messages.error(request, 'Demasiados intentos en poco tiempo. Espera 10 minutos antes de reintentar.')
            return redirect('login')

        rut_ingresado = _formatear_rut_login(request.POST.get('rut', ''))
        correo_ingresado = request.POST.get('email', '').strip().lower()
        motivo = _limpiar_texto_invisible(request.POST.get('motivo', ''))[:1500]

        if len(motivo) < 20:
            messages.error(request, 'Por favor detalla tu descargo en al menos 20 caracteres.')
            return render(request, 'registration/solicitar_apelacion.html', {
                'rut_inicial': rut_ingresado,
                'email_inicial': correo_ingresado,
                'motivo_inicial': motivo,
            })

        usuario = User.objects.select_related('perfil').filter(
            username__iexact=rut_ingresado,
            email__iexact=correo_ingresado
        ).first()

        if not usuario:
            messages.error(request, 'No encontramos una cuenta que coincida con ese RUT y correo institucional.')
            return render(request, 'registration/solicitar_apelacion.html', {
                'rut_inicial': rut_ingresado,
                'email_inicial': correo_ingresado,
                'motivo_inicial': motivo,
            })

        if usuario.is_active:
            messages.info(request, 'Tu cuenta se encuentra activa. Ya puedes iniciar sesión normalmente.')
            return redirect('login')

        perfil_usuario = getattr(usuario, 'perfil', None)
        pendiente_verificacion = VerificationCode.objects.filter(user=usuario, is_verified=False).exists()
        if pendiente_verificacion and not (perfil_usuario and perfil_usuario.esta_baneado):
            request.session['pending_user_id'] = usuario.id
            messages.warning(
                request,
                'Tu cuenta no está suspendida, aún falta verificar el código enviado a tu correo institucional.'
            )
            return redirect('verify_email')

        if not (perfil_usuario and perfil_usuario.esta_baneado):
            messages.error(request, 'Tu cuenta no registra una suspensión apelable. Contacta a soporte.')
            return redirect('login')

        with transaction.atomic():
            if ApelacionSuspension.objects.select_for_update().filter(usuario=usuario, estado='pendiente').exists():
                messages.warning(request, 'Ya tienes una solicitud de apelación pendiente de revisión por el administrador.')
                return redirect('login')

            apelacion = ApelacionSuspension.objects.create(
                usuario=usuario,
                motivo_estudiante=motivo,
                estado='pendiente'
            )

        fecha_local = timezone.localtime(apelacion.fecha_creacion)
        _notificar_admin_reporte('APELACION', {
            'id': apelacion.id,
            'usuario_rut': usuario.username,
            'usuario_nombre': f"{usuario.first_name} {usuario.last_name}".strip() or usuario.username,
            'motivo': apelacion.motivo_estudiante,
            'fecha_display': fecha_local.strftime('%d/%m/%Y %H:%M'),
        })

        messages.success(
            request,
            'Tu solicitud de apelación fue enviada al equipo de administración. Recibirás una respuesta en tu correo institucional.'
        )
        return redirect('login')

    return render(request, 'registration/solicitar_apelacion.html', {
        'rut_inicial': rut_inicial
    })


class ProfileView(LoginRequiredMixin, DetailView):
    model = User
    template_name = 'registration/profile.html'
    context_object_name = 'user'

    def get_object(self):
        return self.request.user

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            if not _sesion_usuario_activa(request):
                logout(request)
                messages.error(request, 'Tu cuenta se encuentra suspendida o inactiva.')
                return redirect('login')
            if request.user.is_staff or request.user.is_superuser:
                return redirect('gestion_usuarios')
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        usuario = self.request.user
        _verificar_expiracion_pedidos(usuario=usuario)

        context['mis_productos'] = Producto.objects.filter(
            vendedor=usuario
        ).select_related('sede').order_by('-id')

        mis_compras = list(
            Pedido.objects.filter(comprador=usuario)
            .select_related('conversacion__producto', 'vendedor')
            .order_by('-id')
        )

        mis_ventas = list(
            Pedido.objects.filter(vendedor=usuario)
            .select_related('conversacion__producto', 'comprador')
            .order_by('-id')
        )

        pedidos_activos_count = (
            sum(1 for p in mis_compras if p.estado in ESTADOS_PEDIDO_EN_CURSO)
            + sum(1 for p in mis_ventas if p.estado in ESTADOS_PEDIDO_EN_CURSO)
        )

        solicitud_eliminacion = None
        if not usuario.is_staff and not usuario.is_superuser:
            solicitud_eliminacion = SolicitudEliminacionCuenta.objects.filter(
                usuario=usuario,
                estado='pendiente'
            ).first()

        context['mis_compras'] = mis_compras
        context['mis_ventas'] = mis_ventas
        context['pedidos_activos_count'] = pedidos_activos_count
        context['solicitud_eliminacion'] = solicitud_eliminacion
        return context


class DeleteAccountView(LoginRequiredMixin, View):
    """Registra una solicitud formal de eliminación de cuenta para revisión administrativa."""
    def post(self, request, *args, **kwargs):
        user = request.user

        if not _sesion_usuario_activa(request):
            logout(request)
            messages.error(request, 'Tu cuenta se encuentra suspendida.')
            return redirect('login')

        if user.is_staff or user.is_superuser:
            messages.error(request, 'Las cuentas de administración o staff no pueden solicitar eliminación.')
            return redirect('profile')

        password = request.POST.get('password', '')
        if not password or not user.check_password(password):
            messages.error(request, 'La contraseña ingresada es incorrecta.')
            return redirect('profile')

        motivo = _limpiar_texto_invisible(request.POST.get('motivo', ''))[:1000]
        if len(motivo) < 10:
            messages.error(request, 'Por favor indica el motivo de tu solicitud en al menos 10 caracteres.')
            return redirect('profile')

        with transaction.atomic():
            if SolicitudEliminacionCuenta.objects.select_for_update().filter(usuario=user, estado='pendiente').exists():
                messages.warning(request, 'Ya tienes una solicitud de eliminación pendiente de revisión.')
                return redirect('profile')

            tiene_compromisos = Pedido.objects.filter(
                Q(comprador=user) | Q(vendedor=user),
                estado__in=ESTADOS_PEDIDO_COMPROMETIDO
            ).exists()
            tiene_productos_reservados = Producto.objects.filter(
                vendedor=user,
                reservado=True,
                vendido=False
            ).exists()

            if tiene_compromisos or tiene_productos_reservados:
                messages.error(
                    request,
                    'No puedes solicitar la eliminación de tu cuenta mientras tengas entregas presenciales, reservas o envíos activos en curso.'
                )
                return redirect('profile')

            nombre_completo = f"{user.first_name} {user.last_name}".strip() or user.username
            solicitud = SolicitudEliminacionCuenta.objects.create(
                usuario=user,
                rut_snapshot=user.username,
                correo_snapshot=user.email,
                nombre_snapshot=nombre_completo,
                motivo=motivo,
                estado='pendiente'
            )

        _registrar_auditoria(
            request,
            accion='SOLICITUD_ELIMINACION',
            detalle=f"Solicitud de eliminación de cuenta #{solicitud.id} enviada por {user.username}. Motivo: {motivo}",
            usuario_afectado=user
        )

        fecha_local = timezone.localtime(solicitud.fecha_creacion)
        _notificar_admin_reporte('ELIMINACION', {
            'id': solicitud.id,
            'usuario_id': user.id,
            'usuario_rut': user.username,
            'usuario_nombre': nombre_completo,
            'sede_nombre': user.perfil.sede.nombre if getattr(user, 'perfil', None) and user.perfil.sede else 'Sin sede',
            'motivo': solicitud.motivo,
            'fecha_display': fecha_local.strftime('%d/%m/%Y %H:%M'),
            'perfil_url': reverse('ver_perfil_admin', args=[user.id]),
            'resolver_url': reverse('resolver_solicitud_eliminacion_admin', args=[solicitud.id]),
        })

        messages.success(
            request,
            'Tu solicitud de eliminación de cuenta fue enviada al equipo de administración. Te notificaremos por correo institucional cuando sea procesada.'
        )
        return redirect('profile')


@login_required
@_requerir_sesion_activa
@require_POST
def resolver_solicitud_eliminacion_admin(request, solicitud_id):
    """Permite al superusuario aprobar (eliminar/anonimizar cuenta) o rechazar una solicitud de baja."""
    if not request.user.is_superuser:
        raise PermissionDenied

    decision = request.POST.get('decision')
    if decision not in ('aprobar', 'rechazar'):
        messages.error(request, 'Decisión administrativa inválida.')
        return redirect('gestion_usuarios')

    respuesta = _limpiar_texto_invisible(request.POST.get('respuesta_admin', ''))[:1000]
    if len(respuesta) < 8:
        messages.error(request, 'Debes escribir una resolución de al menos 8 caracteres.')
        return redirect('gestion_usuarios')

    rut_original_msg = ''
    correo_destino = ''
    nombre_destino = ''

    with transaction.atomic():
        solicitud = get_object_or_404(SolicitudEliminacionCuenta.objects.select_for_update(), id=solicitud_id)
        if solicitud.estado != 'pendiente':
            messages.info(request, 'Esta solicitud ya fue resuelta previamente.')
            return redirect('gestion_usuarios')

        usuario_target = solicitud.usuario
        solicitud.respuesta_admin = respuesta
        solicitud.revisado_por = request.user
        solicitud.fecha_resolucion = timezone.now()

        if decision == 'aprobar':
            rut_original_msg = solicitud.rut_snapshot
            correo_destino = solicitud.correo_snapshot
            nombre_destino = solicitud.nombre_snapshot

            fue_anonimizado = False
            if usuario_target:
                if usuario_target.id == request.user.id or usuario_target.is_superuser:
                    messages.error(request, 'No puedes eliminar una cuenta superadministradora.')
                    return redirect('gestion_usuarios')

                _prebloquear_compromisos_usuario(usuario_target.id)
                productos_vendedor = list(
                    Producto.objects.select_for_update()
                    .filter(vendedor=usuario_target, vendido=False)
                    .order_by('id')
                )
                usuario_lock = User.objects.select_for_update().get(id=usuario_target.id)
                tiene_compromisos = Pedido.objects.filter(
                    Q(comprador=usuario_lock) | Q(vendedor=usuario_lock),
                    estado__in=ESTADOS_PEDIDO_COMPROMETIDO
                ).exists()
                tiene_reservados = any(p.reservado and not p.vendido for p in productos_vendedor)
                if tiene_compromisos or tiene_reservados:
                    messages.error(
                        request,
                        f'El usuario {usuario_lock.username} tiene entregas, reservas o envíos activos. Anúlalos primero en el Monitor de Pedidos.'
                    )
                    return redirect('gestion_usuarios')

                _liberar_compromisos_por_suspension(usuario_lock, actor=request.user)
                Producto.objects.filter(vendedor=usuario_lock, vendido=False).update(
                    activo=False, reservado=False
                )

            solicitud.estado = 'aprobada'
            if usuario_target:
                try:
                    with transaction.atomic():
                        solicitud.usuario = None
                        solicitud.save()
                        usuario_target.delete()
                except ProtectedError:
                    fue_anonimizado = True
                    solicitud.usuario = usuario_target
                    solicitud.save()
                    _anonimizar_y_desactivar_usuario(usuario_target)
            else:
                solicitud.save()

            modo_txt = "anonimizada" if fue_anonimizado else "dada de baja"
            _registrar_auditoria(
                request,
                accion='ELIMINACION_USUARIO',
                detalle=(
                    f"Solicitud #{solicitud.id} APROBADA. Cuenta RUT {rut_original_msg} "
                    f"({correo_destino}) {modo_txt}. Resolución: {respuesta}"
                ),
                usuario_afectado=usuario_target if fue_anonimizado else None
            )

            solicitud.rut_snapshot = ''
            solicitud.correo_snapshot = ''
            solicitud.nombre_snapshot = 'Usuario eliminado'
            solicitud.save(update_fields=['rut_snapshot', 'correo_snapshot', 'nombre_snapshot'])
        else:
            solicitud.estado = 'rechazada'
            solicitud.save()

            _registrar_auditoria(
                request,
                accion='SOLICITUD_ELIMINACION_RECHAZADA',
                detalle=f"Solicitud #{solicitud.id} RECHAZADA para {solicitud.rut_snapshot}. Motivo: {respuesta}",
                usuario_afectado=usuario_target
            )

    _notificar_admin_reporte_cerrado('ELIMINACION', solicitud.id)

    if decision == 'aprobar':
        try:
            send_mail(
                'Cuenta Eliminada - RexMarket',
                (
                    f"Hola {nombre_destino},\n\n"
                    f"Tu solicitud de eliminación de cuenta (#{solicitud.id}) ha sido procesada y aprobada.\n"
                    f"Observación: {respuesta}\n\n"
                    f"Tus datos de acceso han sido eliminados de RexMarket."
                ),
                settings.DEFAULT_FROM_EMAIL,
                [correo_destino],
                fail_silently=True,
            )
        except Exception as e:
            logger.warning("No se pudo enviar correo de confirmación de eliminación: %s", e)

        messages.success(
            request,
            f'Solicitud #{solicitud.id} aprobada y cuenta {rut_original_msg} eliminada definitivamente.'
        )
    else:
        try:
            send_mail(
                'Resolución de Solicitud de Eliminación - RexMarket',
                (
                    f"Hola {solicitud.nombre_snapshot},\n\n"
                    f"Tu solicitud de eliminación de cuenta (#{solicitud.id}) ha sido rechazada por el equipo de administración.\n"
                    f"Motivo: {respuesta}\n\n"
                    f"Tu cuenta permanece activa."
                ),
                settings.DEFAULT_FROM_EMAIL,
                [solicitud.correo_snapshot],
                fail_silently=True,
            )
        except Exception as e:
            logger.warning("No se pudo enviar correo de rechazo de eliminación: %s", e)

        messages.warning(request, f'Solicitud #{solicitud.id} rechazada. Se notificó al estudiante.')

    return redirect('gestion_usuarios')


# ==============================================================================
# PRODUCTOS, CATÁLOGO, PAGOS TRANSBANK (2%) Y DESTACADOS VIP
# ==============================================================================

def lista_productos(request):
    if request.user.is_authenticated and not _sesion_usuario_activa(request):
        logout(request)

    _verificar_expiracion_pedidos()

    query = request.GET.get('q', '').strip()
    categoria_seleccionada = request.GET.get('categoria', '').strip()
    ordenar_por = request.GET.get('ordenar_por', '').strip()
    sede_seleccionada = request.GET.get('sede', '').strip()

    hace_una_semana = timezone.now() - timedelta(days=7)

    productos = Producto.objects.filter(
        activo=True,
        comision_pagada=True,
        cancelado=False
    ).filter(
        Q(vendido=False) | Q(vendido=True, fecha_vendido__gte=hace_una_semana)
    ).annotate(
        valoracion_promedio=Avg('comentarios__valoracion')
    ).select_related('vendedor', 'sede')

    if sede_seleccionada.isdigit():
        productos = productos.filter(sede_id=int(sede_seleccionada))

    if query:
        productos = productos.filter(
            Q(nombre__icontains=query) | Q(descripcion__icontains=query)
        )

    if categoria_seleccionada:
        if categoria_seleccionada == 'favoritos' and request.user.is_authenticated:
            productos = productos.filter(favoritos__usuario=request.user)
        elif categoria_seleccionada == 'mis_productos' and request.user.is_authenticated:
            productos = productos.filter(vendedor=request.user)
        elif categoria_seleccionada not in ('favoritos', 'mis_productos'):
            productos = productos.filter(categoria=categoria_seleccionada)

    if ordenar_por == 'valoracion':
        productos = productos.order_by('vendido', 'reservado', F('valoracion_promedio').desc(nulls_last=True))
    elif ordenar_por in ('precio_asc', 'precio_desc'):
        char_field = Producto._meta.get_field('nombre').__class__()
        precio_limpio = NullIf(
            Trim(
                Replace(
                    Replace(
                        Replace(
                            Replace(Cast('precio', output_field=char_field), Value('.'), Value('')),
                            Value(','), Value('')
                        ),
                        Value('$'), Value('')
                    ),
                    Value(' '), Value('')
                )
            ),
            Value('')
        )
        productos = productos.annotate(
            precio_limpio_str=precio_limpio
        ).annotate(
            precio_sql=Case(
                When(
                    precio_limpio_str__regex=r'^[0-9]+$',
                    then=Cast('precio_limpio_str', output_field=BigIntegerField())
                ),
                default=Value(0),
                output_field=BigIntegerField(),
            )
        )
        if ordenar_por == 'precio_asc':
            productos = productos.order_by('vendido', 'reservado', F('precio_sql').asc(nulls_last=True), '-id')
        else:
            productos = productos.order_by('vendido', 'reservado', F('precio_sql').desc(nulls_last=True), '-id')
    else:
        productos = productos.order_by(
            'vendido',
            'reservado',
            F('destacado_hasta').desc(nulls_last=True),
            '-id'
        )

    paginator = Paginator(productos, 21)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    if request.user.is_authenticated:
        page_ids = [p.id for p in page_obj]
        favoritos_ids = set(
            Favorito.objects.filter(usuario=request.user, producto_id__in=page_ids)
            .values_list('producto_id', flat=True)
        )
        for p in page_obj:
            p.es_favorito_usuario = p.id in favoritos_ids
    else:
        for p in page_obj:
            p.es_favorito_usuario = False

    categorias = list(Producto.CATEGORIAS) + [
        ('favoritos', 'Mis Favoritos'),
        ('mis_productos', 'Mis Productos')
    ]

    productos_vip = Producto.objects.filter(
        activo=True,
        comision_pagada=True,
        cancelado=False,
        vendido=False,
        reservado=False,
        destacado_hasta__gte=timezone.now(),
        tipo_destacado=7
    ).select_related('vendedor', 'sede').order_by('-destacado_hasta')[:6]

    sedes_activas = Sede.objects.filter(activa=True)

    return render(request, 'index.html', {
        'page_obj': page_obj,
        'query': query,
        'categorias': categorias,
        'categoria_seleccionada': categoria_seleccionada,
        'ordenar_por': ordenar_por,
        'sedes_activas': sedes_activas,
        'sede_seleccionada': sede_seleccionada,
        'user': request.user,
        'productos_vip': productos_vip
    })


def _procesar_inicio_webpay(request, pago, return_view_name, error_redirect, mensaje_error):
    """Helper centralizado para iniciar una transacción Webpay Plus fuera de atomic()."""
    try:
        url_webpay, token_ws = iniciar_transaccion_webpay(
            request, pago, return_view_name=return_view_name
        )
    except Exception:
        logger.exception("Error iniciando transacción Webpay (buy_order=%s)", getattr(pago, 'buy_order', '?'))
        pago.estado = 'rechazado'
        pago.save(update_fields=['estado'])
        messages.error(request, mensaje_error)
        return error_redirect()

    pago.token_ws = token_ws
    pago.save(update_fields=['token_ws'])

    if es_modo_simulacion():
        return redirect(url_webpay)

    return render(request, 'redirigir_webpay.html', {
        'url_webpay': url_webpay,
        'token_ws': token_ws,
        'pago': pago,
    })


@login_required
@require_http_methods(["GET", "POST"])
def publicar_producto(request):
    if not _usuario_habilitado_operar(request.user):
        if request.user.is_staff or request.user.is_superuser:
            messages.info(request, 'Las cuentas de administración no están habilitadas para publicar productos.')
            return redirect('gestion_usuarios')
        if request.user.is_authenticated and (not request.user.is_active or _usuario_esta_baneado(request.user)):
            logout(request)
        messages.error(request, 'Tu cuenta no se encuentra habilitada para publicar.')
        return redirect('home')

    perfil_usuario = getattr(request.user, 'perfil', None)
    sede_usuario = perfil_usuario.sede if perfil_usuario else None
    initial_data = {'sede': sede_usuario} if sede_usuario else {}

    if request.method == "POST":
        form = ProductoForm(request.POST, request.FILES, initial=initial_data)
        if sede_usuario and 'sede' in form.fields:
            form.fields['sede'].disabled = True

        if form.is_valid():
            precio_cand = Producto._parsear_monto_clp(form.cleaned_data.get('precio'))
            if precio_cand <= 0:
                form.add_error('precio', 'Ingresa un precio válido mayor a $0.')
                return render(request, 'publicar_producto.html', {'form': form})

            with transaction.atomic():
                producto = form.save(commit=False)
                producto.vendedor = request.user
                producto.nombre = _limpiar_texto_invisible(producto.nombre)
                producto.descripcion = _limpiar_texto_invisible(producto.descripcion)
                producto.precio = _limpiar_texto_invisible(producto.precio)
                if sede_usuario:
                    producto.sede = sede_usuario
                producto.activo = False
                producto.comision_pagada = False
                producto.save()

                monto_producto = producto.precio_numerico
                monto_comision = max(50, round(monto_producto * 0.02))
                buy_order = f"RXM-{producto.id}-{uuid.uuid4().hex[:8].upper()}"

                pago = PagoComision.objects.create(
                    producto=producto,
                    vendedor=request.user,
                    monto_producto=monto_producto,
                    monto_comision=monto_comision,
                    buy_order=buy_order,
                    estado='pendiente'
                )

            return _procesar_inicio_webpay(
                request=request,
                pago=pago,
                return_view_name='retorno_pago_comision',
                error_redirect=lambda: redirect('profile'),
                mensaje_error='No se pudo conectar con Webpay en este momento. Tu producto quedó guardado en tu perfil para reintentar el pago.'
            )
    else:
        form = ProductoForm(initial=initial_data)
        if sede_usuario and 'sede' in form.fields:
            form.fields['sede'].disabled = True
            form.fields['sede'].help_text = 'Asignada automáticamente según tu sede registrada.'

    return render(request, 'publicar_producto.html', {'form': form})


@login_required
@require_POST
def reintentar_pago_comision(request, producto_id):
    """Permite al vendedor retomar el pago de comisión del 2% (mínimo $50) únicamente vía POST."""
    if not _usuario_habilitado_operar(request.user):
        if request.user.is_authenticated and (not request.user.is_active or _usuario_esta_baneado(request.user)):
            logout(request)
        raise PermissionDenied

    producto_ref = get_object_or_404(Producto, id=producto_id, vendedor=request.user)
    if producto_ref.cancelado:
        messages.error(request, 'Esta publicación fue cancelada y no admite pagos.')
        return redirect('profile')

    if producto_ref.comision_pagada:
        messages.info(request, 'La comisión de este producto ya fue pagada.')
        return redirect('detalle_producto', producto_id=producto_ref.id)

    pagos_pendientes_token = list(
        PagoComision.objects.filter(
            producto=producto_ref,
            vendedor=request.user,
            estado='pendiente'
        ).exclude(token_ws__isnull=True).exclude(token_ws='').order_by('-id')
    )

    pagos_a_rechazar_ids = []
    pago_aprobado_previo = None
    resultado_aprobado_previo = None
    modo_sim = es_modo_simulacion()

    for p_pend in pagos_pendientes_token:
        try:
            res_prev = confirmar_transaccion_webpay(
                p_pend.token_ws,
                resultado_simulado='rechazado' if modo_sim else None,
                expected_buy_order=p_pend.buy_order,
                expected_amount=p_pend.monto_comision,
                expected_session_id=f"USR-{p_pend.vendedor_id}"
            )
        except Exception:
            logger.exception("Error verificando PagoComision pendiente previo (buy_order=%s)", p_pend.buy_order)
            messages.error(
                request,
                'No pudimos verificar un intento de pago anterior con Webpay. Intenta nuevamente en unos segundos.'
            )
            return redirect('profile')

        if res_prev.get('aprobado'):
            pago_aprobado_previo = p_pend
            resultado_aprobado_previo = res_prev
            break
        pagos_a_rechazar_ids.append(p_pend.id)

    with transaction.atomic():
        producto = get_object_or_404(
            Producto.objects.select_for_update(),
            id=producto_id,
            vendedor=request.user
        )

        if pago_aprobado_previo is not None:
            pago_prev_lock = PagoComision.objects.select_for_update().get(id=pago_aprobado_previo.id)
            if pago_prev_lock.estado == 'pendiente':
                pago_prev_lock.estado = 'pagado'
                pago_prev_lock.fecha_pago = timezone.now()
                pago_prev_lock.codigo_autorizacion = resultado_aprobado_previo.get('authorization_code')
                pago_prev_lock.save(update_fields=['estado', 'fecha_pago', 'codigo_autorizacion'])

                PagoComision.objects.filter(
                    producto=producto,
                    estado='pendiente'
                ).exclude(id=pago_prev_lock.id).update(estado='rechazado')

                vendedor_obj = User.objects.select_related('perfil').get(id=producto.vendedor_id)
                if producto.cancelado or not _usuario_habilitado_operar(vendedor_obj):
                    producto.comision_pagada = True
                    producto.activo = False
                    producto.save(update_fields=['comision_pagada', 'activo'])
                    messages.warning(
                        request,
                        'El pago fue registrado, pero la publicación no puede activarse porque fue cancelada o la cuenta está suspendida.'
                    )
                    return redirect('profile')

                if not producto.comision_pagada:
                    producto.comision_pagada = True
                    producto.activo = True
                    producto.save(update_fields=['comision_pagada', 'activo'])
                messages.success(
                    request,
                    f'Tu pago anterior (${pago_prev_lock.monto_comision}) ya figuraba aprobado en Webpay. Tu producto "{producto.nombre}" fue activado sin realizar un nuevo cobro.'
                )
                return redirect('detalle_producto', producto_id=producto.id)

        if pagos_a_rechazar_ids:
            PagoComision.objects.select_for_update().filter(
                id__in=pagos_a_rechazar_ids,
                estado='pendiente'
            ).update(estado='rechazado')

        if producto.cancelado:
            messages.error(request, 'Esta publicación fue cancelada y no admite pagos.')
            return redirect('profile')

        if producto.comision_pagada or PagoComision.objects.filter(producto=producto, estado='pagado').exists():
            if not producto.comision_pagada:
                producto.comision_pagada = True
                producto.activo = True
                producto.save(update_fields=['comision_pagada', 'activo'])
            messages.info(request, 'La comisión de este producto ya fue pagada.')
            return redirect('detalle_producto', producto_id=producto.id)

        monto_producto = producto.precio_numerico
        if monto_producto <= 0:
            messages.error(request, 'El precio del producto debe ser mayor a $0 para procesar el pago.')
            return redirect('profile')

        monto_comision = max(50, round(monto_producto * 0.02))
        buy_order = f"RXM-{producto.id}-{uuid.uuid4().hex[:8].upper()}"

        pago = PagoComision.objects.create(
            producto=producto,
            vendedor=request.user,
            monto_producto=monto_producto,
            monto_comision=monto_comision,
            buy_order=buy_order,
            estado='pendiente'
        )

    return _procesar_inicio_webpay(
        request=request,
        pago=pago,
        return_view_name='retorno_pago_comision',
        error_redirect=lambda: redirect('profile'),
        mensaje_error='No se pudo conectar con Webpay. Intenta nuevamente en unos segundos.'
    )


@login_required
@require_http_methods(["GET"])
def simulador_webpay(request, token_ws):
    """Pantalla que simula Webpay Plus tanto para comisiones de publicación como para planes destacados."""
    if not es_modo_simulacion():
        raise PermissionDenied

    if not _usuario_habilitado_operar(request.user):
        if request.user.is_authenticated and (not request.user.is_active or _usuario_esta_baneado(request.user)):
            logout(request)
        raise PermissionDenied

    pago = PagoComision.objects.filter(token_ws=token_ws, vendedor=request.user).first()
    es_destacado = False
    if not pago:
        pago = get_object_or_404(PagoDestacado, token_ws=token_ws, vendedor=request.user)
        es_destacado = True

    return render(request, 'checkout_transbank.html', {
        'pago': pago,
        'es_destacado': es_destacado,
    })


@csrf_exempt
@require_http_methods(["GET", "POST"])
def retorno_pago_comision(request):
    """Callback único tanto para el simulador como para Webpay Plus real (comisión 2%)."""
    modo_sim = es_modo_simulacion()
    if modo_sim:
        csrf_error = _validar_csrf_manual(request)
        if csrf_error is not None:
            return csrf_error
        if not _usuario_habilitado_operar(request.user) or request.method != 'POST':
            if request.user.is_authenticated and (not request.user.is_active or _usuario_esta_baneado(request.user)):
                logout(request)
            messages.error(request, 'Solicitud inválida en modo simulación.')
            return redirect('publicar_producto')

    token_ws = (request.POST.get('token_ws') or request.GET.get('token_ws') or '').strip()
    tbk_token = (request.POST.get('TBK_TOKEN') or request.GET.get('TBK_TOKEN') or '').strip()
    tbk_orden_compra = (request.POST.get('TBK_ORDEN_COMPRA') or request.GET.get('TBK_ORDEN_COMPRA') or '').strip()
    tbk_id_sesion = (request.POST.get('TBK_ID_SESION') or request.GET.get('TBK_ID_SESION') or '').strip()
    resultado_simulado = request.POST.get('resultado_simulado', 'rechazado') if modo_sim else None

    if tbk_token or not token_ws:
        if tbk_orden_compra and BUY_ORDER_COMISION_RE.match(tbk_orden_compra):
            with transaction.atomic():
                qs_cancel = PagoComision.objects.select_for_update().filter(
                    buy_order=tbk_orden_compra,
                    estado='pendiente'
                )
                if modo_sim or request.user.is_authenticated:
                    qs_cancel = qs_cancel.filter(vendedor=request.user)
                    if tbk_token:
                        qs_cancel = qs_cancel.filter(token_ws=tbk_token)
                elif tbk_token and tbk_id_sesion.startswith('USR-') and tbk_id_sesion[4:].isdigit():
                    qs_cancel = qs_cancel.filter(
                        vendedor_id=int(tbk_id_sesion[4:]),
                        token_ws=tbk_token
                    )
                else:
                    qs_cancel = qs_cancel.none()

                qs_cancel.update(estado='rechazado')

        motivo = 'La transacción fue anulada en Webpay.' if tbk_token else 'La sesión de pago en Webpay expiró o fue cancelada.'
        messages.warning(request, f'{motivo} Puedes reintentar el pago desde tu perfil.')
        return redirect('profile')

    pago_inicial = get_object_or_404(PagoComision, token_ws=token_ws)

    if modo_sim and pago_inicial.vendedor_id != request.user.id:
        raise PermissionDenied

    if pago_inicial.estado == 'pagado':
        messages.info(request, 'Esta publicación ya se encuentra pagada y activa.')
        return redirect('detalle_producto', producto_id=pago_inicial.producto_id)

    if pago_inicial.estado != 'pendiente':
        messages.warning(request, 'Esta sesión de pago ya fue procesada anteriormente.')
        return redirect('profile')

    try:
        resultado = confirmar_transaccion_webpay(
            token_ws,
            resultado_simulado=resultado_simulado,
            expected_buy_order=pago_inicial.buy_order,
            expected_amount=pago_inicial.monto_comision,
            expected_session_id=f"USR-{pago_inicial.vendedor_id}"
        )
    except Exception:
        logger.exception("Excepción confirmando Webpay comisión (buy_order=%s)", pago_inicial.buy_order)
        messages.error(
            request,
            'Ocurrió un error de comunicación verificando tu pago con Transbank. Revisa el estado en tu perfil.'
        )
        return redirect('profile')

    with transaction.atomic():
        producto = Producto.objects.select_for_update().get(id=pago_inicial.producto_id)
        pago = get_object_or_404(PagoComision.objects.select_for_update(), id=pago_inicial.id)

        if pago.estado == 'pagado':
            messages.info(request, 'Esta publicación ya se encuentra pagada y activa.')
            return redirect('detalle_producto', producto_id=producto.id)

        if pago.estado != 'pendiente':
            messages.warning(request, 'Esta sesión de pago ya fue procesada anteriormente.')
            return redirect('profile')

        if resultado.get('aprobado'):
            ya_estaba_pagado = producto.comision_pagada
            pago.estado = 'pagado'
            pago.fecha_pago = timezone.now()
            pago.codigo_autorizacion = resultado.get('authorization_code')
            pago.save(update_fields=['estado', 'fecha_pago', 'codigo_autorizacion'])

            PagoComision.objects.filter(
                producto=producto,
                estado='pendiente'
            ).exclude(id=pago.id).update(estado='rechazado')

            vendedor_obj = User.objects.select_related('perfil').get(id=producto.vendedor_id)
            if producto.cancelado or producto.vendido or producto.reservado or not _usuario_habilitado_operar(vendedor_obj):
                producto.comision_pagada = True
                if producto.cancelado or not _usuario_habilitado_operar(vendedor_obj):
                    producto.activo = False
                producto.save(update_fields=['comision_pagada', 'activo'])
                if producto.cancelado or not _usuario_habilitado_operar(vendedor_obj):
                    messages.warning(
                        request,
                        'El pago fue registrado, pero la publicación no puede activarse porque fue cancelada o la cuenta está suspendida.'
                    )
                    return redirect('profile')

            propuestas_residuales = list(
                Pedido.objects.select_for_update()
                .filter(conversacion__producto=producto, estado__in=['solicitado', 'propuesto'])
                .select_related('conversacion', 'comprador')
                .order_by('id')
            )
            if propuestas_residuales:
                eventos_ws_pago = []
                for ped_res in propuestas_residuales:
                    ped_res.estado = 'rechazado'
                    ped_res.token_qr = None
                    ped_res.save(update_fields=['estado', 'token_qr', 'fecha_actualizacion'])
                    if ped_res.conversacion:
                        msg_res = "🛡️ [Sistema] La propuesta pendiente fue cancelada al confirmarse la publicación del artículo."
                        Message.objects.create(
                            conversation=ped_res.conversacion,
                            sender=vendedor_obj,
                            content=msg_res
                        )
                        eventos_ws_pago.extend(_construir_eventos_notificacion_chat(
                            ped_res.conversacion, ped_res.comprador, vendedor_obj, msg_res, incluir_push_campana=True
                        ))
                _ejecutar_post_commit(eventos_ws_pago)

            if not ya_estaba_pagado:
                producto.comision_pagada = True
                producto.activo = True
                producto.save(update_fields=['comision_pagada', 'activo'])
                messages.success(
                    request,
                    f'¡Pago de comisión (${pago.monto_comision}) aprobado por Webpay! Tu producto "{producto.nombre}" ya está publicado.'
                )
            else:
                messages.info(request, 'Esta publicación ya se encontraba pagada y activa.')

            return redirect('detalle_producto', producto_id=producto.id)

        pago.estado = 'rechazado'
        pago.save(update_fields=['estado'])

    detalle_raw = resultado.get('detalle')
    logger.warning("Pago comisión rechazado (buy_order=%s): %s", pago_inicial.buy_order, detalle_raw)
    detalle_rechazo = _sanitizar_detalle_rechazo(detalle_raw)
    messages.error(request, f'El pago en Webpay fue rechazado ({detalle_rechazo}). Puedes reintentarlo desde tu perfil.')
    return redirect('profile')


@login_required
@require_http_methods(["GET", "POST"])
def destacar_producto(request, producto_id):
    """Inicia el cobro por Webpay Plus para destacar un producto activo (1, 3 o 7 días)."""
    if not _usuario_habilitado_operar(request.user):
        if request.user.is_authenticated and (not request.user.is_active or _usuario_esta_baneado(request.user)):
            logout(request)
        raise PermissionDenied

    producto = get_object_or_404(Producto, id=producto_id, vendedor=request.user)

    if not producto.comision_pagada or not producto.activo or producto.cancelado:
        messages.error(request, 'Debes completar el pago de publicación antes de destacar este producto.')
        return redirect('detalle_producto', producto_id=producto.id)

    if producto.vendido or producto.reservado:
        messages.error(request, 'No puedes destacar un producto que ya fue reservado o vendido.')
        return redirect('detalle_producto', producto_id=producto.id)

    if request.method == 'POST':
        duracion = str(request.POST.get('duracion', '')).strip()
        precios = {'1': 490, '3': 1490, '7': 2990}

        if duracion not in precios:
            messages.error(request, 'La duración seleccionada no es válida.')
            return redirect('destacar_producto', producto_id=producto.id)

        dias = int(duracion)
        monto = precios[duracion]

        pagos_pendientes_token = list(
            PagoDestacado.objects.filter(
                producto=producto,
                vendedor=request.user,
                estado='pendiente'
            ).exclude(token_ws__isnull=True).exclude(token_ws='').order_by('-id')
        )

        pagos_a_rechazar_ids = []
        pago_aprobado_previo = None
        resultado_aprobado_previo = None
        modo_sim = es_modo_simulacion()

        for p_pend in pagos_pendientes_token:
            try:
                res_prev = confirmar_transaccion_webpay(
                    p_pend.token_ws,
                    resultado_simulado='rechazado' if modo_sim else None,
                    expected_buy_order=p_pend.buy_order,
                    expected_amount=p_pend.monto,
                    expected_session_id=f"USR-{p_pend.vendedor_id}"
                )
            except Exception:
                logger.exception("Error verificando PagoDestacado pendiente previo (buy_order=%s)", p_pend.buy_order)
                messages.error(
                    request,
                    'No pudimos verificar un intento de pago anterior con Webpay. Intenta nuevamente en unos segundos.'
                )
                return redirect('destacar_producto', producto_id=producto.id)

            if res_prev.get('aprobado'):
                pago_aprobado_previo = p_pend
                resultado_aprobado_previo = res_prev
                break
            pagos_a_rechazar_ids.append(p_pend.id)

        with transaction.atomic():
            prod_lock = get_object_or_404(Producto.objects.select_for_update(), id=producto.id, vendedor=request.user)

            if pago_aprobado_previo is not None:
                pago_prev_lock = PagoDestacado.objects.select_for_update().get(id=pago_aprobado_previo.id)
                if pago_prev_lock.estado == 'pendiente':
                    ahora = timezone.now()
                    pago_prev_lock.estado = 'pagado'
                    pago_prev_lock.fecha_pago = ahora
                    pago_prev_lock.codigo_autorizacion = resultado_aprobado_previo.get('authorization_code')
                    pago_prev_lock.save(update_fields=['estado', 'fecha_pago', 'codigo_autorizacion'])

                    PagoDestacado.objects.filter(
                        producto=prod_lock,
                        vendedor=request.user,
                        estado='pendiente'
                    ).exclude(id=pago_prev_lock.id).update(estado='rechazado')

                    vendedor_obj = User.objects.select_related('perfil').get(id=prod_lock.vendedor_id)
                    if (
                        not prod_lock.activo
                        or not prod_lock.comision_pagada
                        or prod_lock.cancelado
                        or prod_lock.vendido
                        or prod_lock.reservado
                        or not _usuario_habilitado_operar(vendedor_obj)
                    ):
                        messages.warning(
                            request,
                            'El pago previo fue recibido, pero el destacado no pudo aplicarse porque el producto ya no está disponible o la cuenta está suspendida.'
                        )
                        return redirect('profile')

                    tiene_destacado_vigente = bool(prod_lock.destacado_hasta and prod_lock.destacado_hasta > ahora)
                    base_tiempo = prod_lock.destacado_hasta if tiene_destacado_vigente else ahora
                    prod_lock.destacado_hasta = base_tiempo + timedelta(days=pago_prev_lock.dias)
                    prod_lock.tipo_destacado = (
                        max(prod_lock.tipo_destacado or 0, pago_prev_lock.dias)
                        if tiene_destacado_vigente
                        else pago_prev_lock.dias
                    )
                    prod_lock.save(update_fields=['destacado_hasta', 'tipo_destacado'])

                    messages.success(
                        request,
                        f'Tu pago anterior (${pago_prev_lock.monto}) ya figuraba aprobado en Webpay. Tu producto "{prod_lock.nombre}" fue destacado por {pago_prev_lock.dias} día(s) sin realizar un nuevo cobro.'
                    )
                    return redirect('detalle_producto', producto_id=prod_lock.id)

            if pagos_a_rechazar_ids:
                PagoDestacado.objects.select_for_update().filter(
                    id__in=pagos_a_rechazar_ids,
                    estado='pendiente'
                ).update(estado='rechazado')

            if not prod_lock.comision_pagada or not prod_lock.activo or prod_lock.cancelado or prod_lock.vendido or prod_lock.reservado:
                messages.error(request, 'El estado actual de este producto no permite destacarlo.')
                return redirect('detalle_producto', producto_id=prod_lock.id)

            buy_order = f"RXM-DST-{prod_lock.id}-{dias}D-{uuid.uuid4().hex[:8].upper()}"
            pago_dest = PagoDestacado.objects.create(
                producto=prod_lock,
                vendedor=request.user,
                dias=dias,
                monto=monto,
                buy_order=buy_order,
                estado='pendiente'
            )

        return _procesar_inicio_webpay(
            request=request,
            pago=pago_dest,
            return_view_name='retorno_pago_destacado',
            error_redirect=lambda: redirect('destacar_producto', producto_id=producto.id),
            mensaje_error='No se pudo conectar con Webpay en este momento. Intenta nuevamente.'
        )

    return render(request, 'destacar.html', {
        'producto': producto,
        'now': timezone.now(),
    })


@csrf_exempt
@require_http_methods(["GET", "POST"])
def retorno_pago_destacado(request):
    """Callback único de Webpay Plus / simulador para activar planes de destacado VIP."""
    modo_sim = es_modo_simulacion()
    if modo_sim:
        csrf_error = _validar_csrf_manual(request)
        if csrf_error is not None:
            return csrf_error
        if not _usuario_habilitado_operar(request.user) or request.method != 'POST':
            if request.user.is_authenticated and (not request.user.is_active or _usuario_esta_baneado(request.user)):
                logout(request)
            messages.error(request, 'Solicitud inválida en modo simulación.')
            return redirect('home')

    token_ws = (request.POST.get('token_ws') or request.GET.get('token_ws') or '').strip()
    tbk_token = (request.POST.get('TBK_TOKEN') or request.GET.get('TBK_TOKEN') or '').strip()
    tbk_orden_compra = (request.POST.get('TBK_ORDEN_COMPRA') or request.GET.get('TBK_ORDEN_COMPRA') or '').strip()
    tbk_id_sesion = (request.POST.get('TBK_ID_SESION') or request.GET.get('TBK_ID_SESION') or '').strip()
    resultado_simulado = request.POST.get('resultado_simulado', 'rechazado') if modo_sim else None

    if tbk_token or not token_ws:
        producto_id_redir = None
        if tbk_orden_compra and BUY_ORDER_DESTACADO_RE.match(tbk_orden_compra):
            with transaction.atomic():
                qs_cancel = PagoDestacado.objects.select_for_update().filter(
                    buy_order=tbk_orden_compra,
                    estado='pendiente'
                )
                if modo_sim or request.user.is_authenticated:
                    qs_cancel = qs_cancel.filter(vendedor=request.user)
                    if tbk_token:
                        qs_cancel = qs_cancel.filter(token_ws=tbk_token)
                elif tbk_token and tbk_id_sesion.startswith('USR-') and tbk_id_sesion[4:].isdigit():
                    qs_cancel = qs_cancel.filter(
                        vendedor_id=int(tbk_id_sesion[4:]),
                        token_ws=tbk_token
                    )
                else:
                    qs_cancel = qs_cancel.none()

                pago_cancelado = qs_cancel.first()
                if pago_cancelado:
                    producto_id_redir = pago_cancelado.producto_id
                    pago_cancelado.estado = 'rechazado'
                    pago_cancelado.save(update_fields=['estado'])

        motivo = 'El pago del destacado fue anulado en Webpay.' if tbk_token else 'La sesión de pago en Webpay expiró o fue cancelada.'
        messages.warning(request, motivo)
        if producto_id_redir:
            return redirect('detalle_producto', producto_id=producto_id_redir)
        return redirect('home')

    pago_inicial = get_object_or_404(PagoDestacado, token_ws=token_ws)

    if modo_sim and pago_inicial.vendedor_id != request.user.id:
        raise PermissionDenied

    if pago_inicial.estado == 'pagado':
        messages.info(request, 'Este plan de destacado ya fue aplicado a tu publicación.')
        return redirect('detalle_producto', producto_id=pago_inicial.producto_id)

    if pago_inicial.estado != 'pendiente':
        messages.warning(request, 'Esta transacción ya fue procesada anteriormente.')
        return redirect('detalle_producto', producto_id=pago_inicial.producto_id)

    try:
        resultado = confirmar_transaccion_webpay(
            token_ws,
            resultado_simulado=resultado_simulado,
            expected_buy_order=pago_inicial.buy_order,
            expected_amount=pago_inicial.monto,
            expected_session_id=f"USR-{pago_inicial.vendedor_id}"
        )
    except Exception:
        logger.exception("Excepción confirmando Webpay destacado (buy_order=%s)", pago_inicial.buy_order)
        messages.error(
            request,
            'Ocurrió un error de comunicación verificando el pago con Transbank. Revisa tu publicación en unos instantes.'
        )
        return redirect('detalle_producto', producto_id=pago_inicial.producto_id)

    with transaction.atomic():
        producto = Producto.objects.select_for_update().get(id=pago_inicial.producto_id)
        pago = get_object_or_404(PagoDestacado.objects.select_for_update(), id=pago_inicial.id)

        if pago.estado == 'pagado':
            messages.info(request, 'Este plan de destacado ya fue aplicado a tu publicación.')
            return redirect('detalle_producto', producto_id=producto.id)

        if pago.estado != 'pendiente':
            messages.warning(request, 'Esta transacción ya fue procesada anteriormente.')
            return redirect('detalle_producto', producto_id=producto.id)

        if resultado.get('aprobado'):
            ahora = timezone.now()
            pago.estado = 'pagado'
            pago.fecha_pago = ahora
            pago.codigo_autorizacion = resultado.get('authorization_code')
            pago.save(update_fields=['estado', 'fecha_pago', 'codigo_autorizacion'])

            vendedor_obj = User.objects.select_related('perfil').get(id=producto.vendedor_id)
            if (
                not producto.activo
                or not producto.comision_pagada
                or producto.cancelado
                or producto.vendido
                or producto.reservado
                or not _usuario_habilitado_operar(vendedor_obj)
            ):
                messages.warning(
                    request,
                    'El pago fue recibido, pero el destacado no pudo aplicarse porque el producto ya no está disponible o la cuenta está suspendida.'
                )
                return redirect('profile')

            tiene_destacado_vigente = bool(producto.destacado_hasta and producto.destacado_hasta > ahora)
            base_tiempo = producto.destacado_hasta if tiene_destacado_vigente else ahora
            producto.destacado_hasta = base_tiempo + timedelta(days=pago.dias)
            producto.tipo_destacado = (
                max(producto.tipo_destacado or 0, pago.dias)
                if tiene_destacado_vigente
                else pago.dias
            )
            producto.save(update_fields=['destacado_hasta', 'tipo_destacado'])

            messages.success(
                request,
                f'¡Pago de ${pago.monto} aprobado! Tu producto "{producto.nombre}" estará destacado por {pago.dias} día(s).'
            )
            return redirect('detalle_producto', producto_id=producto.id)

        pago.estado = 'rechazado'
        pago.save(update_fields=['estado'])

    detalle_raw = resultado.get('detalle')
    logger.warning("Pago destacado rechazado (buy_order=%s): %s", pago_inicial.buy_order, detalle_raw)
    detalle_rechazo = _sanitizar_detalle_rechazo(detalle_raw)
    messages.error(request, f'El pago del destacado en Webpay fue rechazado ({detalle_rechazo}).')
    return redirect('detalle_producto', producto_id=pago_inicial.producto_id)


@login_required
@require_POST
def marcar_producto_vendido(request, producto_id):
    """Permite al vendedor marcar su producto como vendido solo si no hay pedidos activos en curso."""
    if not _usuario_habilitado_operar(request.user):
        if request.user.is_authenticated and (not request.user.is_active or _usuario_esta_baneado(request.user)):
            logout(request)
        raise PermissionDenied

    with transaction.atomic():
        producto = get_object_or_404(
            Producto.objects.select_for_update(),
            id=producto_id,
            vendedor=request.user
        )
        if producto.vendido:
            return redirect('detalle_producto', producto_id=producto.id)

        if not producto.activo or not producto.comision_pagada or producto.cancelado:
            messages.error(request, 'No puedes marcar como vendida una publicación inactiva o sin comisión pagada.')
            return redirect('detalle_producto', producto_id=producto.id)

        tiene_pedido_comprometido = Pedido.objects.select_for_update().filter(
            conversacion__producto=producto,
            estado__in=ESTADOS_PEDIDO_COMPROMETIDO
        ).exists()
        if tiene_pedido_comprometido or producto.reservado:
            messages.error(
                request,
                'Tienes una entrega o envío acordado en curso para este producto. Complétalo mediante QR/recepción o cancélalo antes.'
            )
            return redirect('detalle_producto', producto_id=producto.id)

        Pedido.objects.select_for_update().filter(
            conversacion__producto=producto,
            estado__in=['solicitado', 'propuesto']
        ).update(estado='rechazado', token_qr=None, fecha_actualizacion=timezone.now())

        producto.marcar_como_vendido()
        _notificar_cierre_cascada_otros_chats(producto, None, request.user)

    messages.success(
        request,
        f'¡Felicidades! Marcaste "{producto.nombre}" como vendido. Seguirá visible como Vendido durante 7 días.'
    )
    return redirect('detalle_producto', producto_id=producto.id)


@login_required
@_requerir_sesion_activa
def estadisticas_admin(request):
    """Dashboard de analítica de ventas, rotación, ranking por sede/categoría y recaudación Transbank."""
    if not request.user.is_staff and not request.user.is_superuser:
        raise PermissionDenied

    ahora = timezone.localtime(timezone.now())
    sede_id = request.GET.get('sede', '').strip()
    periodo = request.GET.get('periodo', 'todo').strip()
    mes_param = request.GET.get('mes', '').strip()
    anio_param = request.GET.get('anio', '').strip()

    fecha_inicio = None
    fecha_fin = None
    etiqueta_periodo = "Histórico Completo"

    meses_nombres = [
        "", "Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio",
        "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre"
    ]

    if mes_param.isdigit():
        mes_int = int(mes_param)
        anio_int = int(anio_param) if anio_param.isdigit() else ahora.year
        if 1 <= mes_int <= 12 and 2020 <= anio_int <= 2100:
            periodo = 'personalizado'
            anio_param = str(anio_int)
            fecha_inicio = ahora.replace(year=anio_int, month=mes_int, day=1, hour=0, minute=0, second=0, microsecond=0)
            if mes_int == 12:
                fecha_fin = fecha_inicio.replace(year=anio_int + 1, month=1) - timedelta(microseconds=1)
            else:
                fecha_fin = fecha_inicio.replace(month=mes_int + 1) - timedelta(microseconds=1)
            etiqueta_periodo = f"{meses_nombres[mes_int]} {anio_int}"
    elif anio_param.isdigit():
        anio_int = int(anio_param)
        if 2020 <= anio_int <= 2100:
            periodo = 'personalizado'
            fecha_inicio = ahora.replace(year=anio_int, month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
            fecha_fin = ahora.replace(year=anio_int, month=12, day=31, hour=23, minute=59, second=59, microsecond=999999)
            etiqueta_periodo = f"Año {anio_int}"
    elif periodo == 'semana':
        inicio_semana = ahora - timedelta(days=ahora.weekday())
        fecha_inicio = inicio_semana.replace(hour=0, minute=0, second=0, microsecond=0)
        etiqueta_periodo = "Esta Semana"
    elif periodo == 'mes':
        fecha_inicio = ahora.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        etiqueta_periodo = f"Este Mes ({meses_nombres[ahora.month]})"
    elif periodo == 'anio':
        fecha_inicio = ahora.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
        etiqueta_periodo = f"Año {ahora.year}"
    else:
        periodo = 'todo'

    productos_qs = Producto.objects.filter(comision_pagada=True)
    pagos_qs = PagoComision.objects.filter(estado='pagado')
    pagos_destacados_qs = PagoDestacado.objects.filter(estado='pagado')

    if sede_id.isdigit():
        sede_int = int(sede_id)
        productos_qs = productos_qs.filter(sede_id=sede_int)
        pagos_qs = pagos_qs.filter(producto__sede_id=sede_int)
        pagos_destacados_qs = pagos_destacados_qs.filter(producto__sede_id=sede_int)

    if fecha_inicio:
        productos_qs = productos_qs.filter(fecha_creacion__gte=fecha_inicio)
        pagos_qs = pagos_qs.filter(fecha_pago__gte=fecha_inicio)
        pagos_destacados_qs = pagos_destacados_qs.filter(fecha_pago__gte=fecha_inicio)
    if fecha_fin:
        productos_qs = productos_qs.filter(fecha_creacion__lte=fecha_fin)
        pagos_qs = pagos_qs.filter(fecha_pago__lte=fecha_fin)
        pagos_destacados_qs = pagos_destacados_qs.filter(fecha_pago__lte=fecha_fin)

    resumen_productos = productos_qs.aggregate(
        total_publicados=Count('id'),
        total_activos=Count('id', filter=Q(activo=True, vendido=False)),
        total_vendidos=Count('id', filter=Q(vendido=True)),
    )
    total_publicados = resumen_productos['total_publicados'] or 0
    total_activos = resumen_productos['total_activos'] or 0
    total_vendidos = resumen_productos['total_vendidos'] or 0
    tasa_conversion = round((total_vendidos / total_publicados) * 100, 1) if total_publicados > 0 else 0

    vendidos_con_fechas = productos_qs.filter(
        vendido=True,
        fecha_vendido__isnull=False,
        fecha_creacion__isnull=False
    ).annotate(
        duracion_venta=ExpressionWrapper(
            F('fecha_vendido') - F('fecha_creacion'),
            output_field=DurationField()
        )
    )

    promedio_td = vendidos_con_fechas.aggregate(promedio=Avg('duracion_venta'))['promedio']
    if promedio_td:
        total_horas = int(promedio_td.total_seconds() // 3600)
        dias = total_horas // 24
        horas = total_horas % 24
        if dias > 0:
            tiempo_promedio_texto = f"{dias} d {horas} h"
        else:
            minutos = int((promedio_td.total_seconds() % 3600) // 60)
            tiempo_promedio_texto = f"{horas} h {minutos} min"
    else:
        tiempo_promedio_texto = "Sin ventas aún"

    resumen_pagos = pagos_qs.aggregate(
        total_comisiones=Sum('monto_comision'),
        volumen_transado=Sum('monto_producto'),
        cantidad_transacciones=Count('id')
    )
    total_comisiones = resumen_pagos['total_comisiones'] or 0
    volumen_transado = resumen_pagos['volumen_transado'] or 0
    cantidad_tx = resumen_pagos['cantidad_transacciones'] or 0
    ticket_promedio_comision = round(total_comisiones / cantidad_tx) if cantidad_tx > 0 else 0

    resumen_destacados = pagos_destacados_qs.aggregate(
        total_destacados=Sum('monto'),
        cantidad_destacados=Count('id')
    )
    total_destacados = resumen_destacados['total_destacados'] or 0
    cantidad_destacados = resumen_destacados['cantidad_destacados'] or 0
    ingresos_totales_plataforma = total_comisiones + total_destacados

    # CORRECCIÓN: usar 'pagos_comision' (related_name definido en PagoComision)
    filtro_prod_q = Q(productos__comision_pagada=True)
    filtro_pago_q = Q(productos__pagos_comision__estado='pagado')
    filtro_cat_pago_q = Q(pagos_comision__estado='pagado')
    if fecha_inicio:
        filtro_prod_q &= Q(productos__fecha_creacion__gte=fecha_inicio)
        filtro_pago_q &= Q(productos__pagos_comision__fecha_pago__gte=fecha_inicio)
        filtro_cat_pago_q &= Q(pagos_comision__fecha_pago__gte=fecha_inicio)
    if fecha_fin:
        filtro_prod_q &= Q(productos__fecha_creacion__lte=fecha_fin)
        filtro_pago_q &= Q(productos__pagos_comision__fecha_pago__lte=fecha_fin)
        filtro_cat_pago_q &= Q(pagos_comision__fecha_pago__lte=fecha_fin)

    ranking_sedes_qs = Sede.objects.filter(activa=True).annotate(
        publicados=Count('productos', filter=filtro_prod_q, distinct=True),
        vendidos=Count('productos', filter=filtro_prod_q & Q(productos__vendido=True), distinct=True),
        activos=Count('productos', filter=filtro_prod_q & Q(productos__activo=True, productos__vendido=False), distinct=True),
        volumen=Sum('productos__pagos_comision__monto_producto', filter=filtro_pago_q),
        recaudado=Sum('productos__pagos_comision__monto_comision', filter=filtro_pago_q),
    ).filter(Q(publicados__gt=0) | Q(recaudado__gt=0)).order_by('-vendidos', '-recaudado')

    ranking_sedes = []
    for s in ranking_sedes_qs:
        s.tasa_conversion = round((s.vendidos / s.publicados) * 100, 1) if s.publicados > 0 else 0.0
        ranking_sedes.append(s)

    categorias_dict = dict(getattr(Producto._meta.get_field('categoria'), 'choices', None) or [])
    categorias_qs = productos_qs.values('categoria').annotate(
        publicados=Count('id', distinct=True),
        vendidos=Count('id', filter=Q(vendido=True), distinct=True),
        activos=Count('id', filter=Q(activo=True, vendido=False), distinct=True),
        recaudado=Sum('pagos_comision__monto_comision', filter=filtro_cat_pago_q),
        volumen=Sum('pagos_comision__monto_producto', filter=filtro_cat_pago_q),
    ).order_by('-vendidos', '-publicados')

    ranking_categorias = []
    for cat in categorias_qs:
        raw_cat = cat['categoria'] or 'Sin categoría'
        cat['nombre_legible'] = categorias_dict.get(raw_cat, raw_cat)
        cat['tasa_conversion'] = round((cat['vendidos'] / cat['publicados']) * 100, 1) if cat['publicados'] > 0 else 0.0
        ranking_categorias.append(cat)

    agrupar_por_dia = periodo in ('semana', 'mes') or bool(mes_param)
    formato_clave = '%d/%m' if agrupar_por_dia else '%m/%Y'

    serie_comisiones = defaultdict(int)
    serie_ventas = defaultdict(int)

    for fecha_pago, monto in pagos_qs.filter(fecha_pago__isnull=False).values_list('fecha_pago', 'monto_comision'):
        clave = timezone.localtime(fecha_pago).strftime(formato_clave)
        serie_comisiones[clave] += int(monto or 0)

    for fecha_vendido in productos_qs.filter(vendido=True, fecha_vendido__isnull=False).values_list('fecha_vendido', flat=True):
        clave = timezone.localtime(fecha_vendido).strftime(formato_clave)
        serie_ventas[clave] += 1

    claves_ordenadas = sorted(
        set(list(serie_comisiones.keys()) + list(serie_ventas.keys())),
        key=lambda x: tuple(reversed(x.split('/')))
    )

    chart_data = {
        'labels': claves_ordenadas,
        'comisiones': [serie_comisiones[k] for k in claves_ordenadas],
        'ventas': [serie_ventas[k] for k in claves_ordenadas],
        'cat_labels': [c['nombre_legible'] for c in ranking_categorias[:6]],
        'cat_vendidos': [c['vendidos'] for c in ranking_categorias[:6]],
    }

    ultimas_comisiones = pagos_qs.select_related('producto__sede', 'vendedor').order_by('-fecha_pago')[:100]
    sedes_activas = Sede.objects.filter(activa=True).order_by('nombre')
    anios_disponibles = list(range(2025, ahora.year + 1))

    return render(request, 'reportes/estadisticas_admin.html', {
        'sedes_activas': sedes_activas,
        'sede_seleccionada': sede_id,
        'periodo_seleccionado': periodo,
        'mes_seleccionado': mes_param,
        'anio_seleccionado': anio_param,
        'etiqueta_periodo': etiqueta_periodo,
        'anios_disponibles': anios_disponibles,
        'meses_opciones': [(str(i), meses_nombres[i]) for i in range(1, 13)],
        'total_publicados': total_publicados,
        'total_activos': total_activos,
        'total_vendidos': total_vendidos,
        'tasa_conversion': tasa_conversion,
        'tiempo_promedio_texto': tiempo_promedio_texto,
        'total_comisiones': total_comisiones,
        'total_destacados': total_destacados,
        'cantidad_destacados': cantidad_destacados,
        'ingresos_totales_plataforma': ingresos_totales_plataforma,
        'volumen_transado': volumen_transado,
        'ticket_promedio_comision': ticket_promedio_comision,
        'ranking_sedes': ranking_sedes,
        'ranking_categorias': ranking_categorias,
        'ultimas_comisiones': ultimas_comisiones,
        'chart_data': chart_data,
    })

@login_required
@require_http_methods(["GET", "POST"])
def editar_producto(request, pk):
    producto = get_object_or_404(Producto, pk=pk)

    if producto.vendedor != request.user and not request.user.is_superuser:
        messages.error(request, 'No tienes permiso para editar este producto.')
        return redirect('home')

    if not request.user.is_superuser and not _usuario_habilitado_operar(request.user):
        if request.user.is_authenticated and (not request.user.is_active or _usuario_esta_baneado(request.user)):
            logout(request)
        messages.error(request, 'Tu cuenta no se encuentra habilitada para editar publicaciones.')
        return redirect('home')

    tiene_propuesta_activa = Pedido.objects.filter(
        conversacion__producto=producto,
        estado__in=ESTADOS_PEDIDO_EN_CURSO
    ).exists()

    if (
        producto.vendido
        or producto.reservado
        or producto.cancelado
        or (not producto.activo and producto.comision_pagada)
        or tiene_propuesta_activa
    ) and not request.user.is_superuser:
        messages.error(
            request,
            'No puedes editar un producto mientras tenga una propuesta pendiente, esté reservado, vendido, desactivado o cancelado.'
        )
        return redirect('detalle_producto', producto_id=producto.id)

    precio_original = producto.precio
    precio_actual_num = producto.precio_numerico
    sede_original = producto.sede

    if request.method == "POST":
        with transaction.atomic():
            prod_lock = get_object_or_404(Producto.objects.select_for_update(), pk=pk)
            if prod_lock.vendedor != request.user and not request.user.is_superuser:
                raise PermissionDenied

            tiene_propuesta_lock = Pedido.objects.select_for_update().filter(
                conversacion__producto=prod_lock,
                estado__in=ESTADOS_PEDIDO_EN_CURSO
            ).exists()

            if (
                prod_lock.vendido
                or prod_lock.reservado
                or prod_lock.cancelado
                or (not prod_lock.activo and prod_lock.comision_pagada)
                or tiene_propuesta_lock
            ) and not request.user.is_superuser:
                messages.error(
                    request,
                    'El producto tiene una coordinación activa o fue cerrado; ya no puede modificarse.'
                )
                return redirect('detalle_producto', producto_id=prod_lock.id)

            precio_original = prod_lock.precio
            precio_actual_num = prod_lock.precio_numerico
            sede_original = prod_lock.sede

            form = ProductoForm(request.POST, request.FILES, instance=prod_lock)
            if 'sede' in form.fields:
                form.fields['sede'].disabled = True

            if form.is_valid():
                producto_editado = form.save(commit=False)
                producto_editado.nombre = _limpiar_texto_invisible(producto_editado.nombre)
                producto_editado.descripcion = _limpiar_texto_invisible(producto_editado.descripcion)
                producto_editado.precio = _limpiar_texto_invisible(producto_editado.precio)
                producto_editado.sede = sede_original
                nuevo_precio_num = Producto._parsear_monto_clp(producto_editado.precio)

                if nuevo_precio_num <= 0:
                    form.add_error('precio', 'Ingresa un precio válido mayor a $0.')
                elif nuevo_precio_num > precio_actual_num:
                    form.add_error(
                        'precio',
                        f'Solo puedes mantener o rebajar el precio actual (${precio_original}). No está permitido subirlo.'
                    )
                else:
                    if nuevo_precio_num < precio_actual_num:
                        if not prod_lock.precio_anterior:
                            producto_editado.precio_anterior = precio_original
                        messages.success(
                            request,
                            f'¡Precio rebajado! "{prod_lock.nombre}" ahora aparece con etiqueta de oferta.'
                        )
                    else:
                        producto_editado.precio = precio_original
                        messages.success(request, f'¡El producto "{prod_lock.nombre}" ha sido actualizado!')

                    producto_editado.save()
                    return redirect('detalle_producto', producto_id=prod_lock.id)
    else:
        form = ProductoForm(instance=producto)
        if 'precio' in form.fields:
            form.fields['precio'].help_text = (
                f'Precio actual: ${precio_original}. Solo puedes rebajarlo (no está permitido subirlo).'
            )
        if 'sede' in form.fields:
            form.fields['sede'].disabled = True
            form.fields['sede'].help_text = 'La sede de entrega no puede modificarse después de publicar el producto.'

    return render(request, 'editar_producto.html', {
        'form': form,
        'producto': producto,
        'precio_original': precio_original,
        'precio_actual_num': precio_actual_num,
    })


@login_required
@require_POST
def eliminar_producto(request, pk):
    producto = get_object_or_404(Producto, pk=pk)

    if producto.vendedor != request.user and not request.user.is_superuser:
        messages.error(request, 'No tienes permiso para eliminar este producto.')
        return redirect('home')

    if not request.user.is_superuser and not _usuario_habilitado_operar(request.user):
        if request.user.is_authenticated and (not request.user.is_active or _usuario_esta_baneado(request.user)):
            logout(request)
        messages.error(request, 'Tu cuenta no se encuentra habilitada para eliminar publicaciones.')
        return redirect('home')

    with transaction.atomic():
        prod_lock = Producto.objects.select_for_update().get(id=producto.id)
        if prod_lock.vendedor != request.user and not request.user.is_superuser:
            raise PermissionDenied

        if prod_lock.vendido and not request.user.is_superuser:
            messages.error(request, 'No puedes eliminar un producto que ya fue vendido.')
            return redirect('detalle_producto', producto_id=prod_lock.id)

        pedidos_comprometidos = list(
            Pedido.objects.select_for_update().filter(
                conversacion__producto=prod_lock,
                estado__in=ESTADOS_PEDIDO_COMPROMETIDO
            ).select_related('conversacion')
        )
        if (pedidos_comprometidos or prod_lock.reservado) and not request.user.is_superuser:
            messages.error(
                request,
                'No puedes eliminar este producto mientras exista una reserva o envío activo en curso.'
            )
            return redirect('detalle_producto', producto_id=prod_lock.id)

        for ped in pedidos_comprometidos:
            ped.estado = 'cancelado_admin'
            ped.token_qr = None
            ped.resolucion_admin = (
                f"[{timezone.localtime():%d/%m/%Y %H:%M}] {request.user.username}: "
                f"Publicación eliminada por superusuario."
            )
            ped.save(update_fields=['estado', 'token_qr', 'resolucion_admin', 'fecha_actualizacion'])
            cache.delete_many([
                f"pedido_en_camino_{ped.id}_{ped.comprador_id}",
                f"pedido_en_camino_{ped.id}_{ped.vendedor_id}",
            ])
            if ped.conversacion:
                msg_cierre = "🛡️ [Sistema] El pedido en curso fue anulado porque la publicación fue retirada por administración."
                Message.objects.create(conversation=ped.conversacion, sender=request.user, content=msg_cierre)
                _notificar_evento_tracking(ped.conversacion, request.user, msg_cierre, usar_on_commit=True)

        prod_lock.activo = False
        prod_lock.reservado = False
        prod_lock.cancelado = True
        prod_lock.save(update_fields=['activo', 'reservado', 'cancelado'])

        _notificar_cierre_cascada_otros_chats(
            prod_lock,
            None,
            prod_lock.vendedor,
            texto_personalizado="🛡️ [Sistema] Esta publicación fue eliminada y dejó de estar disponible."
        )

        if request.user.is_superuser and prod_lock.vendedor != request.user:
            _registrar_auditoria(
                request,
                accion='ELIMINACION_PRODUCTO_ADMIN',
                detalle=f"Publicación #{prod_lock.id} ('{prod_lock.nombre}') desactivada/eliminada por superusuario.",
                usuario_afectado=prod_lock.vendedor
            )

    messages.success(request, f'El producto "{producto.nombre}" ha sido eliminado exitosamente.')
    return redirect('home')


def _moderar_y_sancionar_comentario(request, texto_comentario, contexto_origen):
    """
    Evalúa el comentario con el filtro léxico + RoBERTuito (`analyze_message`).
    Retorna (estado, motivo):
      - ('OK', '')
      - ('AMARILLA', motivo)
      - ('ROJA_SUSPENDIDO', motivo)
      - ('ROJA_STAFF', motivo)
    """
    analysis = analyze_message(texto_comentario)
    is_red = analysis.get('is_red', False)
    is_yellow = analysis.get('is_yellow', False)
    reason = analysis.get('reason', 'Contenido inapropiado detectado')

    if is_red:
        if request.user.is_staff or request.user.is_superuser:
            _registrar_auditoria(
                request=request,
                accion='MODERACION_MENSAJE_STAFF',
                detalle=(
                    f"Comentario de staff bloqueado por IA Roja en {contexto_origen}. "
                    f"Motivo: {reason}. Texto: \"{texto_comentario[:200]}\""
                ),
                usuario_afectado=request.user,
                es_sistema=True
            )
            return 'ROJA_STAFF', reason

        admin_user = User.objects.filter(is_superuser=True, is_active=True).order_by('id').first()
        with transaction.atomic():
            _prebloquear_compromisos_usuario(request.user.id)
            _liberar_compromisos_por_suspension(request.user, actor=admin_user)

            user_lock = User.objects.select_for_update().get(pk=request.user.pk)
            perfil, _ = Perfil.objects.get_or_create(usuario=user_lock)
            perfil_lock = Perfil.objects.select_for_update().get(pk=perfil.pk)

            if not perfil_lock.esta_baneado:
                perfil_lock.suspender_por_moderacion(
                    motivo=f"Comentario ofensivo bloqueado en {contexto_origen}: {reason}"
                )
            if user_lock.is_active:
                user_lock.is_active = False
                user_lock.save(update_fields=['is_active'])

        _registrar_auditoria(
            request=request,
            accion='SUSPENSION_AUTOMATICA_IA',
            detalle=(
                f"Comentario bloqueado por IA Roja en {contexto_origen}. "
                f"Motivo: {reason}. Texto capturado: \"{texto_comentario[:200]}\""
            ),
            usuario_afectado=request.user,
            es_sistema=True
        )
        _despachar_eventos_ws([{
            'kind': 'ws_group',
            'group': f"notificaciones_{request.user.id}",
            'payload': {
                "type": "send_notification",
                "data": {
                    "type": "user_banned",
                    "message": "Tu cuenta ha sido suspendida por incumplir las normas de la comunidad."
                }
            }
        }])
        logout(request)
        return 'ROJA_SUSPENDIDO', reason

    if is_yellow:
        return 'AMARILLA', reason

    return 'OK', ''


@require_http_methods(["GET", "POST"])
def detalle_producto(request, producto_id):
    if request.user.is_authenticated and not _sesion_usuario_activa(request):
        logout(request)

    qs_producto = Producto.objects.select_related('vendedor', 'sede').annotate(
        valoracion_promedio=Avg('comentarios__valoracion')
    )
    producto = get_object_or_404(qs_producto, id=producto_id)
    if _verificar_expiracion_pedidos(producto=producto) > 0:
        producto = get_object_or_404(qs_producto, id=producto_id)

    vendedor_usuario = producto.vendedor
    es_staff = request.user.is_authenticated and (request.user.is_staff or request.user.is_superuser)
    es_dueno = request.user.is_authenticated and request.user == vendedor_usuario
    tiene_pedido_previo = (
        request.user.is_authenticated
        and Pedido.objects.filter(
            conversacion__producto=producto,
            comprador=request.user,
            estado='completado'
        ).exists()
    )

    if (not producto.activo or not producto.comision_pagada or producto.cancelado) and not (es_dueno or es_staff or tiene_pedido_previo):
        messages.warning(request, 'Esta publicación no se encuentra disponible.')
        return redirect('home')

    reputacion = Comentario.objects.filter(
        producto__vendedor=vendedor_usuario
    ).aggregate(promedio=Avg('valoracion'))['promedio']

    reputacion_vendedor = float(reputacion) if reputacion is not None else 0.0
    promedio_producto = float(producto.valoracion_promedio) if producto.valoracion_promedio is not None else 0.0

    comentarios = producto.comentarios.select_related('usuario').all().order_by('-fecha_creacion')
    form_comentario = ComentarioForm()

    es_comprador_con_reserva = False
    conversacion_reserva = None
    if request.user.is_authenticated and producto.reservado:
        pedido_reserva = Pedido.objects.filter(
            conversacion__producto=producto,
            comprador=request.user,
            estado__in=ESTADOS_PEDIDO_COMPROMETIDO
        ).select_related('conversacion').order_by('-id').first()
        if pedido_reserva:
            es_comprador_con_reserva = True
            conversacion_reserva = pedido_reserva.conversacion

    if request.method == 'POST' and 'comentario' in request.POST:
        if not request.user.is_authenticated:
            messages.error(request, "Debes iniciar sesión para publicar un comentario.")
            return redirect('login')

        if not _usuario_habilitado_operar(request.user):
            if request.user.is_authenticated and (not request.user.is_active or _usuario_esta_baneado(request.user)):
                logout(request)
            messages.error(request, "Tu cuenta no está habilitada para publicar valoraciones.")
            return redirect('detalle_producto', producto_id=producto.id)

        if vendedor_usuario == request.user:
            messages.error(request, "No puedes valorar ni comentar como comprador tu propia publicación.")
            return redirect('detalle_producto', producto_id=producto.id)

        form_comentario = ComentarioForm(request.POST)
        if form_comentario.is_valid():
            texto_limpio = _limpiar_texto_invisible(form_comentario.cleaned_data.get('comentario', ''))
            if not texto_limpio:
                messages.error(request, "El comentario no contiene texto válido.")
                return redirect('detalle_producto', producto_id=producto.id)

            estado_mod, motivo_mod = _moderar_y_sancionar_comentario(
                request,
                texto_limpio,
                contexto_origen=f"ficha de '{producto.nombre}' (#{producto.id})"
            )
            if estado_mod == 'ROJA_SUSPENDIDO':
                messages.error(
                    request,
                    "Tu comentario infringió gravemente las normas de convivencia (insultos, amenazas o acoso). "
                    "Tu cuenta ha sido suspendida automáticamente."
                )
                return redirect('login')
            if estado_mod == 'ROJA_STAFF':
                messages.warning(request, f"Comentario bloqueado por moderación automática ({motivo_mod}).")
                return redirect('detalle_producto', producto_id=producto.id)
            if estado_mod == 'AMARILLA':
                messages.warning(
                    request,
                    f"Tu comentario no pudo publicarse porque contiene lenguaje inapropiado ({motivo_mod}). "
                    "Por favor redáctalo con respeto."
                )
                return redirect('detalle_producto', producto_id=producto.id)

            with transaction.atomic():
                pedido_completado = Pedido.objects.select_for_update().filter(
                    conversacion__producto=producto,
                    comprador=request.user,
                    estado='completado'
                ).order_by('-id').first()

                if not pedido_completado:
                    messages.error(
                        request,
                        "Solo los estudiantes que completaron la compra de este artículo pueden publicar una valoración."
                    )
                    return redirect('detalle_producto', producto_id=producto.id)

                if Comentario.objects.filter(pedido=pedido_completado, usuario=request.user).exists():
                    messages.warning(request, "Ya enviaste tu valoración para esta compra.")
                    return redirect('detalle_producto', producto_id=producto.id)

                try:
                    comentario = form_comentario.save(commit=False)
                    comentario.comentario = texto_limpio
                    comentario.usuario = request.user
                    comentario.producto = producto
                    comentario.pedido = pedido_completado
                    comentario.save()
                except IntegrityError:
                    messages.warning(request, "Ya enviaste tu valoración para esta compra.")
                    return redirect('detalle_producto', producto_id=producto.id)

            messages.success(request, "¡Tu valoración y comentario fueron publicados exitosamente!")
            return redirect('detalle_producto', producto_id=producto.id)

    return render(request, 'detalle_producto.html', {
        'producto': producto,
        'vendedor_usuario': vendedor_usuario,
        'promedio_producto': promedio_producto,
        'reputacion_vendedor': reputacion_vendedor,
        'comentarios': comentarios,
        'form_comentario': form_comentario,
        'es_comprador_con_reserva': es_comprador_con_reserva,
        'conversacion_reserva': conversacion_reserva,
    })


@login_required
@require_POST
def toggle_favorito(request):
    estado_usr = _usuario_habilitado_operar(request.user, request=request)
    if isinstance(estado_usr, JsonResponse):
        return estado_usr
    if not estado_usr:
        return JsonResponse({'success': False, 'error': 'Cuenta no habilitada.'}, status=403)

    excedido, _ = _incrementar_rate_limit(f"favorito_rl_{request.user.id}", limite=30, timeout_segundos=60)
    if excedido:
        return JsonResponse({'success': False, 'error': 'Estás realizando demasiadas acciones seguidas.'}, status=429)

    data = _parsear_json_body(request)
    if not data:
        return JsonResponse({'success': False, 'error': 'Solicitud inválida.'}, status=400)
    try:
        producto_id = int(data.get('producto_id'))
    except (TypeError, ValueError):
        return JsonResponse({'success': False, 'error': 'ID de producto inválido.'}, status=400)

    producto = Producto.objects.filter(
        id=producto_id, activo=True, comision_pagada=True, cancelado=False
    ).first()
    if not producto:
        return JsonResponse({'success': False, 'error': 'Producto no encontrado.'}, status=404)

    try:
        favorito, created = Favorito.objects.get_or_create(usuario=request.user, producto=producto)
    except IntegrityError:
        return JsonResponse({'success': True, 'action': 'added'})

    if not created:
        favorito.delete()
        return JsonResponse({'success': True, 'action': 'removed'})

    return JsonResponse({'success': True, 'action': 'added'})

@login_required
@require_POST
def eliminar_comentario(request, comentario_id):
    if not _sesion_usuario_activa(request):
        logout(request)
        messages.error(request, "Tu cuenta se encuentra suspendida.")
        return redirect('login')

    comentario = get_object_or_404(Comentario.objects.select_related('producto', 'usuario'), id=comentario_id)
    producto_id = comentario.producto.id

    if not (request.user.is_staff or request.user.is_superuser):
        messages.error(request, "Solo un administrador o moderador puede eliminar comentarios.")
        return redirect('detalle_producto', producto_id=producto_id)

    texto_respaldo = (comentario.comentario or "")[:200]
    _registrar_auditoria(
        request,
        accion='REPORTE_COM_DESCARTADO',
        detalle=(
            f"Comentario #{comentario.id} eliminado por moderación en '{comentario.producto.nombre}'. "
            f"Contenido respaldado: \"{texto_respaldo}\""
        ),
        usuario_afectado=comentario.usuario
    )

    reportes_ids = list(comentario.reportes.values_list('id', flat=True))
    comentario.delete()

    for rep_id in reportes_ids:
        _notificar_admin_reporte_cerrado('COMENTARIO', rep_id)

    messages.success(request, "Comentario eliminado por moderación y respaldado en bitácora.")
    if request.POST.get('origen') == 'panel_admin':
        return redirect('reportes_comentarios')
    return redirect('detalle_producto', producto_id=producto_id)


# ==============================================================================
# MENSAJERÍA Y CHAT EN TIEMPO REAL
# ==============================================================================

def _obtener_conversacion_autorizada(request, conversation_id, permitir_admin=False):
    conversation = get_object_or_404(Conversation.objects.select_related('producto'), id=conversation_id)
    es_participante = conversation.participants.filter(id=request.user.id).exists()
    if es_participante:
        return conversation, False
    if permitir_admin and (request.user.is_staff or request.user.is_superuser):
        return conversation, True
    return None, False


def _notificar_evento_tracking(conversation, emisor, texto_mensaje, usar_on_commit=False):
    """Emite notificación en tiempo real (WebSocket + WebPush) al receptor en hitos de entrega."""
    receptor = conversation.participants.filter(is_active=True).exclude(id=emisor.id).first()
    eventos = []

    if receptor:
        nombre_emisor = emisor.first_name or emisor.username
        eventos.append({
            'kind': 'ws_group',
            'group': f'notificaciones_{receptor.id}',
            'payload': {
                'type': 'send_notification',
                'data': {
                    'type': 'nueva_notificacion',
                    'latest_message': {
                        'id': 0,
                        'sender': nombre_emisor,
                        'content': texto_mensaje,
                        'conversation_id': conversation.id
                    }
                }
            }
        })
        eventos.append({
            'kind': 'webpush',
            'user': receptor,
            'payload': {
                'head': f'🚚 Seguimiento RexMarket - {nombre_emisor}',
                'body': texto_mensaje,
                'url': f'/conversations/{conversation.id}/'
            },
            'ttl': 1000
        })

    eventos.append({
        'kind': 'ws_group',
        'group': f'chat_{conversation.id}',
        'payload': {
            'type': 'chat_update',
            'sender_id': emisor.id
        }
    })

    if usar_on_commit:
        _ejecutar_post_commit(eventos)
    else:
        _despachar_eventos_ws(eventos)


@login_required
def inbox_redirect(request):
    return redirect('conversations_list')


@login_required
def conversations_list(request):
    if not _sesion_usuario_activa(request):
        logout(request)
        messages.error(request, 'Tu cuenta se encuentra suspendida.')
        return redirect('login')

    last_msg_subquery = (
        Message.objects.filter(
            conversation=OuterRef('pk'),
            bloqueado_moderacion=False
        )
        .order_by('-timestamp', '-id')
        .values('id')[:1]
    )

    conversations = list(
        Conversation.objects.filter(participants=request.user)
        .exclude(hidden_by=request.user)
        .select_related('producto', 'producto__vendedor')
        .prefetch_related('participants')
        .annotate(
            ultima_actividad=Max(
                'messages__timestamp',
                filter=Q(messages__bloqueado_moderacion=False)
            ),
            unread_count_ann=Count(
                'messages',
                filter=Q(
                    messages__bloqueado_moderacion=False,
                    messages__is_read=False
                ) & ~Q(messages__sender=request.user),
                distinct=True
            ),
            last_msg_id=Subquery(last_msg_subquery)
        )
        .order_by(F('ultima_actividad').desc(nulls_last=True), '-created_at')
        .distinct()
    )

    last_msg_ids = [c.last_msg_id for c in conversations if c.last_msg_id]
    last_messages_map = {
        m.id: m
        for m in Message.objects.filter(id__in=last_msg_ids).select_related('sender')
    }

    chat_items = []
    for conversation in conversations:
        other_participant = next(
            (u for u in conversation.participants.all() if u.id != request.user.id),
            None
        )
        if other_participant:
            chat_items.append({
                'conversation': conversation,
                'contact': other_participant,
                'producto': conversation.producto,
                'unread_count': conversation.unread_count_ann or 0,
                'last_message': last_messages_map.get(conversation.last_msg_id),
            })

    return render(request, 'mensajeria/conversations_list.html', {
        'chat_items': chat_items,
    })


@login_required
@require_POST
def start_conversation(request, recipient_id):
    if not _usuario_habilitado_operar(request.user):
        if request.user.is_authenticated and (not request.user.is_active or _usuario_esta_baneado(request.user)):
            logout(request)
        messages.error(request, "Tu cuenta no está habilitada para iniciar conversaciones comerciales.")
        return redirect('home')

    if recipient_id == request.user.id:
        messages.info(request, "No puedes iniciar una conversación contigo mismo.")
        return redirect('conversations_list')

    recipient = get_object_or_404(User.objects.select_related('perfil'), id=recipient_id)
    if not _usuario_habilitado_operar(recipient):
        messages.warning(request, "No puedes iniciar una conversación con esta cuenta.")
        return redirect('home')

    producto_id = (request.POST.get('producto_id') or request.GET.get('producto_id') or '').strip()
    if not producto_id.isdigit():
        messages.error(request, "Debes seleccionar una publicación válida para iniciar una conversación.")
        return redirect('home')

    producto = Producto.objects.filter(id=int(producto_id)).first()
    if not producto:
        messages.error(request, "La publicación solicitada no existe.")
        return redirect('home')

    if request.user != producto.vendedor and recipient != producto.vendedor:
        messages.error(request, "La conversación sobre este artículo debe incluir directamente al vendedor.")
        return redirect('detalle_producto', producto_id=producto.id)

    if not producto.activo or not producto.comision_pagada or producto.cancelado:
        messages.warning(request, "Esta publicación no se encuentra disponible.")
        return redirect('home')

    _verificar_expiracion_pedidos(producto=producto)

    with transaction.atomic():
        prod_lock = Producto.objects.select_for_update().get(id=producto.id)

        conversation = (
            Conversation.objects.select_for_update()
            .filter(participants=request.user)
            .filter(participants=recipient)
            .filter(producto=prod_lock)
            .order_by('-id')
            .first()
        )

        if not conversation:
            if (
                prod_lock.vendido
                or prod_lock.reservado
                or prod_lock.cancelado
                or not prod_lock.activo
                or not prod_lock.comision_pagada
            ):
                estado_txt = "vendido" if prod_lock.vendido else "reservado o no disponible"
                messages.warning(request, f"Este producto ya se encuentra {estado_txt}.")
                return redirect('detalle_producto', producto_id=prod_lock.id)
            conversation = Conversation.objects.create(producto=prod_lock)
            conversation.participants.add(request.user, recipient)

        conversation.hidden_by.remove(request.user)

    return redirect('conversation_detail', conversation_id=conversation.id)


@login_required
def conversation_detail(request, conversation_id):
    if not _sesion_usuario_activa(request):
        logout(request)
        messages.error(request, "Tu cuenta se encuentra suspendida.")
        return redirect('login')

    conversation, es_auditoria_admin = _obtener_conversacion_autorizada(
        request, conversation_id, permitir_admin=True
    )
    if not conversation:
        messages.error(request, "No tienes acceso a esta conversación.")
        return redirect('conversations_list')

    _verificar_expiracion_pedidos(conversacion=conversation)

    participantes = list(conversation.participants.select_related('perfil__sede').all())
    producto = conversation.producto

    if es_auditoria_admin:
        vendedor = producto.vendedor if producto else (participantes[0] if participantes else None)
        comprador = next((u for u in participantes if u != vendedor), participantes[-1] if participantes else None)
        other_participant = comprador or vendedor
    else:
        other_participant = next((u for u in participantes if u.id != request.user.id), None)
        vendedor = producto.vendedor if producto else other_participant
        comprador = request.user if request.user != vendedor else other_participant

    sede_vendedor = (
        (producto.sede if producto and producto.sede else None)
        or (getattr(vendedor, 'perfil', None).sede if getattr(vendedor, 'perfil', None) else None)
    )
    sede_comprador = (
        getattr(comprador, 'perfil', None).sede if getattr(comprador, 'perfil', None) else None
    )

    sede_encuentro = sede_vendedor or sede_comprador or Sede.objects.filter(activa=True).first()
    es_misma_sede = True
    if sede_vendedor and sede_comprador and sede_vendedor.id != sede_comprador.id:
        es_misma_sede = False

    acepta_envio = producto.acepta_envio if producto else True

    return render(request, 'mensajeria/conversation_detail.html', {
        'conversation': conversation,
        'other_participant': other_participant,
        'participantes_chat': participantes,
        'es_auditoria_admin': es_auditoria_admin,
        'producto': producto,
        'sede_encuentro': sede_encuentro,
        'sede_vendedor': sede_vendedor,
        'sede_comprador': sede_comprador,
        'es_misma_sede': es_misma_sede,
        'acepta_envio': acepta_envio,
    })


@login_required
def get_conversation_messages(request, conversation_id):
    if not _sesion_usuario_activa(request):
        logout(request)
        return JsonResponse({'banned': True, 'error': 'Cuenta suspendida.'}, status=403)

    conversation, es_auditoria_admin = _obtener_conversacion_autorizada(
        request, conversation_id, permitir_admin=True
    )
    if not conversation:
        return JsonResponse({'error': 'No autorizado.'}, status=403)

    _verificar_expiracion_pedidos(conversacion=conversation)

    messages_qs = Message.objects.filter(
        conversation_id=conversation_id
    ).select_related('sender').order_by('timestamp', 'id')

    if not es_auditoria_admin:
        messages_qs = messages_qs.filter(bloqueado_moderacion=False)
        Message.objects.filter(
            conversation_id=conversation_id,
            bloqueado_moderacion=False,
            is_read=False
        ).exclude(sender=request.user).update(is_read=True)

    message_data = [
        {
            'id': msg.id,
            'sender': {
                'id': msg.sender.id,
                'first_name': msg.sender.first_name or msg.sender.username,
                'last_name': msg.sender.last_name or '',
            },
            'content': msg.content,
            'timestamp': msg.timestamp.strftime('%d/%m/%Y %H:%M'),
            'is_read': msg.is_read
        }
        for msg in messages_qs
    ]

    pedido = (
        Pedido.objects.filter(conversacion=conversation)
        .select_related('comprador', 'vendedor', 'propuesto_por', 'quien_llego_primero')
        .order_by('-id')
        .first()
    )
    user_id_serializacion = pedido.comprador.id if (es_auditoria_admin and pedido) else request.user.id
    producto = getattr(conversation, 'producto', None)

    return JsonResponse({
        'messages': message_data,
        'pedido': serializar_pedido(pedido, user_id_serializacion) if pedido else None,
        'producto_reservado': bool(producto.reservado) if producto else False,
        'producto_vendido': bool(producto.vendido) if producto else False,
        'es_auditoria_admin': es_auditoria_admin,
    })


@login_required
@require_POST
def send_message(request, conversation_id):
    if not request.user.is_active or _usuario_esta_baneado(request.user):
        logout(request)
        return JsonResponse({'banned': True, 'error': 'Cuenta suspendida.'}, status=403)

    conversation, _ = _obtener_conversacion_autorizada(request, conversation_id)
    if not conversation:
        return JsonResponse({'error': 'No tienes permiso en esta conversación.'}, status=403)

    excedido, _ = _incrementar_rate_limit(f"ws_chat_rl_{request.user.id}", limite=15, timeout_segundos=10)
    if excedido:
        return JsonResponse({'error': 'Estás enviando mensajes demasiado rápido.'}, status=429)

    data = _parsear_json_body(request)
    if not data:
        return JsonResponse({'error': 'JSON inválido.'}, status=400)

    content = _limpiar_texto_invisible(data.get('content', '')).strip()
    if not content:
        return JsonResponse({'error': 'El mensaje no puede estar vacío.'}, status=400)

    if len(content) > MAX_LONGITUD_MENSAJE_CHAT:
        return JsonResponse({
            'error': f'El mensaje excede el límite permitido de {MAX_LONGITUD_MENSAJE_CHAT} caracteres.'
        }, status=400)

    if content.startswith(PREFIJOS_MENSAJE_RESERVADOS):
        return JsonResponse({
            'error': 'Este texto está reservado para notificaciones automáticas del sistema.'
        }, status=400)

    analysis = analyze_message(content)
    is_red = analysis.get('is_red', False)
    is_yellow = analysis.get('is_yellow', False)
    reason = analysis.get('reason', 'Moderación automática')

    admin_user = User.objects.filter(is_superuser=True, is_active=True).order_by('id').first() or request.user

    if is_red:
        if request.user.is_staff or request.user.is_superuser:
            with transaction.atomic():
                message_draft = Message.objects.create(
                    sender=request.user,
                    content=content,
                    conversation=conversation,
                    bloqueado_moderacion=True
                )
                MessageReport.objects.create(
                    message=message_draft,
                    reporter=admin_user,
                    reason=f"🔴 [MODERACIÓN ROJA - STAFF]: {reason}",
                    tipo_alerta='ROJA',
                    origen_deteccion=analysis.get('origen_deteccion', 'IA_ROBERTUITO'),
                    termino_detectado=analysis.get('termino_detectado'),
                    confianza_ia=analysis.get('confianza_ia'),
                    resolved=False
                )
            _registrar_auditoria(
                request=request,
                accion='MODERACION_MENSAJE_STAFF',
                detalle=f"Mensaje bloqueado por IA Roja en chat #{conversation.id} enviado por cuenta staff ({request.user.username}). Motivo: {reason}",
                usuario_afectado=request.user,
                es_sistema=True
            )
            return JsonResponse({
                'banned': False,
                'error': 'Tu mensaje fue bloqueado por el filtro de moderación automática.',
                'message': 'Tu mensaje fue bloqueado por el filtro de moderación automática.'
            }, status=400)

        with transaction.atomic():
            _liberar_compromisos_por_suspension(request.user, actor=admin_user)

            user_lock = User.objects.select_for_update().get(pk=request.user.pk)
            perfil, _ = Perfil.objects.get_or_create(usuario=user_lock)
            perfil_lock = Perfil.objects.select_for_update().get(pk=perfil.pk)

            message_draft = Message.objects.create(
                sender=user_lock,
                content=content,
                conversation=conversation,
                bloqueado_moderacion=True
            )
            MessageReport.objects.create(
                message=message_draft,
                reporter=admin_user,
                reason=f"🔴 [MODERACIÓN ROJA]: {reason}",
                tipo_alerta='ROJA',
                origen_deteccion=analysis.get('origen_deteccion', 'IA_ROBERTUITO'),
                termino_detectado=analysis.get('termino_detectado'),
                confianza_ia=analysis.get('confianza_ia'),
                resolved=False
            )
            if not perfil_lock.esta_baneado:
                perfil_lock.suspender_por_moderacion(motivo=reason)
            if user_lock.is_active:
                user_lock.is_active = False
                user_lock.save(update_fields=['is_active'])

        _despachar_eventos_ws([{
            'kind': 'ws_group',
            'group': f"notificaciones_{request.user.id}",
            'payload': {
                "type": "send_notification",
                "data": {
                    "type": "user_banned",
                    "message": "Tu cuenta ha sido suspendida por incumplir las normas de la comunidad."
                }
            }
        }])

        logout(request)

        return JsonResponse({
            'banned': True,
            'message': 'Tu cuenta ha sido suspendida por violar las normas de convivencia.'
        }, status=403)

    with transaction.atomic():
        message = Message.objects.create(
            sender=request.user,
            content=content,
            conversation=conversation
        )
        conversation.hidden_by.clear()

        if is_yellow:
            MessageReport.objects.create(
                message=message,
                reporter=admin_user,
                reason=f"🟡 [IA AMARILLA]: {reason}",
                tipo_alerta='AMARILLA',
                origen_deteccion=analysis.get('origen_deteccion', 'IA_ROBERTUITO'),
                termino_detectado=analysis.get('termino_detectado'),
                confianza_ia=analysis.get('confianza_ia'),
                resolved=False
            )

    receptor = conversation.participants.filter(is_active=True).exclude(id=request.user.id).first()
    eventos = []

    if receptor:
        nombre_emisor = request.user.first_name or request.user.username
        eventos.append({
            'kind': 'ws_group',
            'group': f'notificaciones_{receptor.id}',
            'payload': {
                'type': 'send_notification',
                'data': {
                    'type': 'nueva_notificacion',
                    'latest_message': {
                        'id': message.id,
                        'sender': nombre_emisor,
                        'content': message.content,
                        'conversation_id': conversation.id
                    }
                }
            }
        })
        eventos.append({
            'kind': 'webpush',
            'user': receptor,
            'payload': {
                'head': f'💬 {nombre_emisor} en RexMarket',
                'body': message.content,
                'url': f'/conversations/{conversation.id}/'
            },
            'ttl': 1000
        })

    eventos.append({
        'kind': 'ws_group',
        'group': f'chat_{conversation.id}',
        'payload': {
            'type': 'chat_update',
            'sender_id': request.user.id
        }
    })
    _despachar_eventos_ws(eventos)

    return JsonResponse({'message': 'Mensaje enviado correctamente.'})


@login_required
@require_POST
def ocultar_conversacion(request, conversation_id):
    if not _sesion_usuario_activa(request):
        logout(request)
        return redirect('login')

    with transaction.atomic():
        conversation, _ = _obtener_conversacion_autorizada(request, conversation_id)
        if conversation:
            conv_lock = Conversation.objects.select_for_update().get(id=conversation.id)
            if not conv_lock.hidden_by.filter(id=request.user.id).exists():
                conv_lock.hidden_by.add(request.user)
                messages.success(request, 'Conversación archivada/ocultada.')
    return redirect('conversations_list')


@login_required
@require_POST
def report_message(request, message_id):
    estado_usr = _usuario_habilitado_operar(request.user, request=request)
    if isinstance(estado_usr, JsonResponse):
        return estado_usr
    if not estado_usr:
        return JsonResponse({'error': 'Tu cuenta no está habilitada para reportar mensajes.'}, status=403)

    excedido, _ = _incrementar_rate_limit(f"report_rl_{request.user.id}", limite=10, timeout_segundos=300)
    if excedido:
        return JsonResponse({'error': 'Has enviado demasiadas denuncias en poco tiempo. Espera unos minutos.'}, status=429)

    data = _parsear_json_body(request)
    if not data:
        return JsonResponse({'error': 'Solicitud inválida.'}, status=400)

    reason = _limpiar_texto_invisible(data.get('reason', ''))[:500]
    if len(reason) < 3:
        return JsonResponse({'error': 'Debes indicar un motivo válido de al menos 3 caracteres.'}, status=400)

    message = get_object_or_404(Message.objects.select_related('conversation', 'sender'), id=message_id, bloqueado_moderacion=False)

    if not message.conversation.participants.filter(id=request.user.id).exists():
        return JsonResponse({'error': 'No tienes acceso a este mensaje.'}, status=403)

    if message.sender == request.user:
        return JsonResponse({'error': 'No puedes reportar tus propios mensajes.'}, status=400)

    with transaction.atomic():
        if MessageReport.objects.select_for_update().filter(message=message, reporter=request.user).exists():
            return JsonResponse({'error': 'Ya reportaste este mensaje anteriormente.'}, status=400)

        MessageReport.objects.create(
            message=message,
            reporter=request.user,
            reason=reason,
            tipo_alerta='AMARILLA'
        )

    return JsonResponse({'status': 'Denuncia enviada al equipo de administración exitosamente.'})


@login_required
def contar_mensajes_no_leidos(request):
    if not _sesion_usuario_activa(request):
        logout(request)
        return JsonResponse({'unread_count': 0, 'banned': True}, status=403)

    mensajes_no_leidos = Message.objects.filter(
        conversation__participants=request.user,
        is_read=False,
        bloqueado_moderacion=False
    ).exclude(sender=request.user)

    ultimo = mensajes_no_leidos.select_related('sender').order_by('-timestamp', '-id').first()
    if not ultimo:
        return JsonResponse({'unread_count': 0})

    cantidad = mensajes_no_leidos.count()
    data = {
        'unread_count': cantidad,
        'latest_message': {
            'id': ultimo.id,
            'sender': ultimo.sender.first_name or ultimo.sender.username,
            'content': ultimo.content[:40] + ('...' if len(ultimo.content) > 40 else ''),
            'conversation_id': ultimo.conversation.id
        }
    }

    return JsonResponse(data)


# ==============================================================================
# REPORTES Y ADMINISTRACIÓN
# ==============================================================================

def _notificar_admin_reporte(categoria, reporte_data):
    """Envía en tiempo real nuevos reportes al panel de administración vía Channels."""
    _despachar_eventos_ws([{
        'kind': 'ws_group',
        'group': 'admin_reportes',
        'payload': {
            "type": "nuevo_reporte",
            "categoria": categoria,
            "reporte_data": reporte_data,
        }
    }])


def _notificar_admin_reporte_cerrado(categoria, reporte_id):
    """Notifica a los administradores conectados que un reporte fue resuelto o eliminado."""
    _despachar_eventos_ws([{
        'kind': 'ws_group',
        'group': 'admin_reportes',
        'payload': {
            "type": "reporte_resuelto",
            "categoria": categoria,
            "reporte_id": reporte_id,
        }
    }])


@login_required
@require_POST
def reportar_producto(request, producto_id):
    estado_usr = _usuario_habilitado_operar(request.user, request=request)
    if isinstance(estado_usr, JsonResponse):
        return estado_usr
    if not estado_usr:
        return JsonResponse({
            'success': False,
            'message': 'Tu cuenta no se encuentra habilitada para enviar reportes.'
        }, status=403)

    excedido, _ = _incrementar_rate_limit(f"report_rl_{request.user.id}", limite=10, timeout_segundos=300)
    if excedido:
        return JsonResponse({
            'success': False,
            'message': 'Has enviado demasiadas denuncias en poco tiempo. Espera unos minutos.'
        }, status=429)

    producto = get_object_or_404(Producto.objects.select_related('vendedor', 'sede'), id=producto_id)
    motivo = _limpiar_texto_invisible(request.POST.get('motivo', ''))[:600]

    if not producto.activo or not producto.comision_pagada or producto.cancelado:
        return JsonResponse({
            'success': False,
            'message': 'Esta publicación no se encuentra disponible para reportar.'
        }, status=400)

    if producto.vendedor == request.user:
        return JsonResponse({
            'success': False,
            'message': 'No puedes reportar tu propia publicación.'
        }, status=400)

    if len(motivo) < 5:
        return JsonResponse({
            'success': False,
            'message': 'El motivo del reporte debe tener al menos 5 caracteres.'
        }, status=400)

    try:
        with transaction.atomic():
            if Reporte.objects.select_for_update().filter(producto=producto, usuario=request.user).exists():
                return JsonResponse({
                    'success': False,
                    'message': 'Ya enviaste un reporte para este producto.'
                }, status=400)

            reporte = Reporte.objects.create(
                producto=producto,
                usuario=request.user,
                motivo=motivo
            )
    except IntegrityError:
        return JsonResponse({
            'success': False,
            'message': 'Ya enviaste un reporte para este producto.'
        }, status=400)

    fecha_local = timezone.localtime(reporte.fecha_reporte)
    _notificar_admin_reporte('PRODUCTO', {
        'id': reporte.id,
        'producto_id': producto.id,
        'producto_nombre': producto.nombre,
        'producto_precio': str(producto.precio),
        'producto_imagen': producto.imagen.url if producto.imagen else '',
        'producto_sede': producto.sede.nombre if producto.sede else 'Sin sede',
        'producto_vendido': producto.vendido,
        'producto_activo': producto.activo,
        'vendedor_id': producto.vendedor.id,
        'vendedor_name': f"{producto.vendedor.first_name} {producto.vendedor.last_name}".strip() or producto.vendedor.username,
        'vendedor_username': producto.vendedor.username,
        'reporter_name': f"{request.user.first_name} {request.user.last_name}".strip() or request.user.username,
        'reporter_username': request.user.username,
        'motivo': reporte.motivo,
        'fecha_display': fecha_local.strftime('%d/%m/%Y %H:%M'),
        'fecha_iso': fecha_local.strftime('%Y-%m-%d %H:%M:%S'),
    })

    return JsonResponse({
        'success': True,
        'message': 'El reporte ha sido enviado al equipo de administración.'
    })


@login_required
@_requerir_sesion_activa
def lista_reportes(request):
    if not request.user.is_staff and not request.user.is_superuser:
        raise PermissionDenied

    reportes = Reporte.objects.select_related('producto__vendedor', 'usuario').all().order_by('-fecha_reporte')
    return render(request, 'reportes/lista_reportes.html', {'reportes': reportes})


@login_required
@_requerir_sesion_activa
@require_POST
def eliminar_reporte(request, reporte_id):
    if not request.user.is_staff and not request.user.is_superuser:
        raise PermissionDenied

    reporte = get_object_or_404(Reporte.objects.select_related('producto__vendedor'), id=reporte_id)
    rep_id = reporte.id
    prod_nombre = reporte.producto.nombre
    vendedor_obj = reporte.producto.vendedor
    reporte.delete()
    _notificar_admin_reporte_cerrado('PRODUCTO', rep_id)
    _registrar_auditoria(
        request,
        accion='REPORTE_PROD_DESCARTADO',
        detalle=f"Reporte #{rep_id} sobre producto '{prod_nombre}' descartado/eliminado.",
        usuario_afectado=vendedor_obj
    )
    messages.success(request, 'El reporte ha sido eliminado correctamente.')
    return redirect('lista_reportes')


@login_required
@require_POST
def reportar_comentario(request, comentario_id):
    estado_usr = _usuario_habilitado_operar(request.user, request=request)
    if isinstance(estado_usr, JsonResponse):
        return estado_usr
    if not estado_usr:
        return JsonResponse({
            'success': False,
            'message': 'Tu cuenta no se encuentra habilitada para enviar reportes.'
        }, status=403)

    excedido, _ = _incrementar_rate_limit(f"report_rl_{request.user.id}", limite=10, timeout_segundos=300)
    if excedido:
        return JsonResponse({
            'success': False,
            'message': 'Has enviado demasiadas denuncias en poco tiempo. Espera unos minutos.'
        }, status=429)

    motivo = _limpiar_texto_invisible(request.POST.get('motivo', ''))[:600]
    if not motivo or len(motivo) < 5:
        return JsonResponse({
            'success': False,
            'message': 'El motivo debe tener al menos 5 caracteres.'
        }, status=400)

    comentario = get_object_or_404(Comentario.objects.select_related('producto', 'usuario'), id=comentario_id)
    if comentario.usuario == request.user:
        return JsonResponse({
            'success': False,
            'message': 'No puedes reportar tu propio comentario.'
        }, status=400)

    try:
        with transaction.atomic():
            if ReporteComentario.objects.select_for_update().filter(comentario=comentario, usuario=request.user).exists():
                return JsonResponse({
                    'success': False,
                    'message': 'Ya reportaste este comentario anteriormente.'
                }, status=400)

            reporte = ReporteComentario.objects.create(
                comentario=comentario,
                usuario=request.user,
                motivo=motivo
            )
    except IntegrityError:
        return JsonResponse({
            'success': False,
            'message': 'Ya reportaste este comentario anteriormente.'
        }, status=400)

    fecha_local = timezone.localtime(reporte.fecha_creacion)
    _notificar_admin_reporte('COMENTARIO', {
        'id': reporte.id,
        'comentario_id': comentario.id,
        'origen': 'Denuncia de usuario',
        'producto_id': comentario.producto.id,
        'producto_nombre': comentario.producto.nombre,
        'comentario_texto': comentario.comentario,
        'comentario_valoracion': comentario.valoracion,
        'autor_id': comentario.usuario.id,
        'autor_name': f"{comentario.usuario.first_name} {comentario.usuario.last_name}".strip() or comentario.usuario.username,
        'autor_username': comentario.usuario.username,
        'reporter_name': f"{request.user.first_name} {request.user.last_name}".strip() or request.user.username,
        'reporter_username': request.user.username,
        'motivo': reporte.motivo,
        'fecha_display': fecha_local.strftime('%d/%m/%Y %H:%M'),
        'fecha_iso': fecha_local.strftime('%Y-%m-%d %H:%M:%S'),
    })

    return JsonResponse({
        'success': True,
        'message': 'El comentario ha sido reportado con éxito.'
    })


@login_required
@_requerir_sesion_activa
def listar_reportes_comentarios(request):
    if not request.user.is_staff and not request.user.is_superuser:
        raise PermissionDenied

    reportes_comentarios = ReporteComentario.objects.select_related(
        'comentario__producto',
        'comentario__usuario',
        'usuario'
    ).all().order_by('-fecha_creacion')

    return render(request, 'reportes/reportes_cometario.html', {
        'reportes_comentarios': reportes_comentarios
    })


@login_required
@_requerir_sesion_activa
@require_POST
def eliminar_reporte_comentario(request, reporte_id):
    if not request.user.is_staff and not request.user.is_superuser:
        raise PermissionDenied

    reporte = get_object_or_404(ReporteComentario.objects.select_related('comentario__usuario', 'comentario__producto'), id=reporte_id)
    rep_id = reporte.id
    autor_com = reporte.comentario.usuario
    prod_nombre = reporte.comentario.producto.nombre
    reporte.delete()
    _notificar_admin_reporte_cerrado('COMENTARIO', rep_id)
    _registrar_auditoria(
        request,
        accion='REPORTE_COM_DESCARTADO',
        detalle=f"Reporte #{rep_id} sobre comentario en '{prod_nombre}' descartado/eliminado.",
        usuario_afectado=autor_com
    )
    messages.success(request, 'El reporte sobre el comentario ha sido eliminado.')
    return redirect('reportes_comentarios')


@login_required
@_requerir_sesion_activa
def lista_reportes_mensajes(request):
    if not request.user.is_staff and not request.user.is_superuser:
        raise PermissionDenied

    reportes_pendientes = MessageReport.objects.filter(resolved=False).select_related(
        'message__sender', 'message__conversation', 'reporter'
    ).order_by('-fecha_creacion')

    reportes_resueltos = MessageReport.objects.filter(resolved=True).select_related(
        'message__sender', 'message__conversation', 'reporter'
    ).order_by('-fecha_creacion')

    return render(request, 'reportes/reportes_mensajes.html', {
        'reportes_pendientes': reportes_pendientes,
        'reportes_resueltos': reportes_resueltos
    })


@login_required
@_requerir_sesion_activa
@require_POST
def resolver_reporte_mensaje(request, reporte_id):
    if not request.user.is_staff and not request.user.is_superuser:
        raise PermissionDenied

    reporte = get_object_or_404(MessageReport.objects.select_related('message__sender'), id=reporte_id)
    reporte.resolved = True
    reporte.save(update_fields=['resolved'])
    _notificar_admin_reporte_cerrado('MENSAJE', reporte.id)
    _registrar_auditoria(
        request,
        accion='REPORTE_MSG_RESUELTO',
        detalle=f"Reporte de mensaje #{reporte.id} marcado como resuelto.",
        usuario_afectado=reporte.message.sender
    )
    messages.success(request, 'El reporte ha sido marcado como resuelto.')
    return redirect('lista_reportes_mensajes')


@login_required
@_requerir_sesion_activa
@require_POST
def eliminar_reporte_mensaje(request, reporte_id):
    if not request.user.is_staff and not request.user.is_superuser:
        raise PermissionDenied

    reporte = get_object_or_404(MessageReport.objects.select_related('message__sender'), id=reporte_id)
    rep_id = reporte.id
    emisor = reporte.message.sender
    reporte.delete()
    _notificar_admin_reporte_cerrado('MENSAJE', rep_id)
    _registrar_auditoria(
        request,
        accion='REPORTE_MSG_ELIMINADO',
        detalle=f"Reporte de mensaje #{rep_id} eliminado definitivamente.",
        usuario_afectado=emisor
    )
    messages.success(request, 'El reporte ha sido eliminado definitivamente.')
    return redirect('lista_reportes_mensajes')


@login_required
@_requerir_sesion_activa
def gestion_usuarios(request):
    if not request.user.is_superuser:
        raise PermissionDenied

    usuarios_activos = (
        User.objects.filter(is_active=True)
        .exclude(id=request.user.id)
        .select_related('perfil__sede')
        .order_by('-date_joined')
    )
    usuarios_baneados = (
        User.objects.filter(is_active=False, perfil__esta_baneado=True)
        .select_related('perfil__sede')
        .order_by('-date_joined')
    )
    apelaciones_pendientes = ApelacionSuspension.objects.filter(estado='pendiente').select_related('usuario__perfil__sede')
    apelaciones_historial = ApelacionSuspension.objects.exclude(estado='pendiente').select_related('usuario', 'revisado_por').order_by('-fecha_resolucion')[:25]
    solicitudes_eliminacion = SolicitudEliminacionCuenta.objects.filter(estado='pendiente').select_related('usuario__perfil__sede')

    return render(request, 'reportes/gestion_usuarios.html', {
        'usuarios_activos': usuarios_activos,
        'usuarios_baneados': usuarios_baneados,
        'apelaciones_pendientes': apelaciones_pendientes,
        'apelaciones_historial': apelaciones_historial,
        'solicitudes_eliminacion': solicitudes_eliminacion,
    })


@login_required
@_requerir_sesion_activa
@require_POST
def resolver_apelacion_admin(request, apelacion_id):
    """Permite al superusuario aprobar (reactivar cuenta) o rechazar una apelación con respaldo en bitácora."""
    if not request.user.is_superuser:
        raise PermissionDenied

    decision = request.POST.get('decision')
    if decision not in ('aprobar', 'rechazar'):
        messages.error(request, 'Decisión de apelación inválida.')
        return redirect('gestion_usuarios')

    respuesta = _limpiar_texto_invisible(request.POST.get('respuesta_admin', ''))[:1000]
    if len(respuesta) < 8:
        messages.error(request, 'Debes escribir una resolución de al menos 8 caracteres.')
        return redirect('gestion_usuarios')

    with transaction.atomic():
        apelacion = get_object_or_404(ApelacionSuspension.objects.select_for_update(), id=apelacion_id)
        if apelacion.estado != 'pendiente':
            messages.info(request, 'Esta apelación ya fue resuelta previamente.')
            return redirect('gestion_usuarios')

        usuario_target = User.objects.select_for_update().get(id=apelacion.usuario_id)
        apelacion.respuesta_admin = respuesta
        apelacion.revisado_por = request.user
        apelacion.fecha_resolucion = timezone.now()

        if decision == 'aprobar':
            apelacion.estado = 'aprobada'
            apelacion.save()

            usuario_target.is_active = True
            usuario_target.save(update_fields=['is_active'])

            perfil, _ = Perfil.objects.get_or_create(usuario=usuario_target)
            perfil_lock = Perfil.objects.select_for_update().get(pk=perfil.pk)
            perfil_lock.esta_baneado = False
            if perfil_lock.advertencias >= 3:
                perfil_lock.advertencias = 2
            perfil_lock.save(update_fields=['esta_baneado', 'advertencias'])

            _registrar_auditoria(
                request,
                accion='REACTIVACION_USUARIO',
                detalle=f"Apelación #{apelacion.id} APROBADA para {usuario_target.username}. Resolución: {respuesta}",
                usuario_afectado=usuario_target
            )
            asunto = 'Apelación Aprobada - Cuenta Reactivada en RexMarket'
            cuerpo = (
                f"Hola {usuario_target.first_name or usuario_target.username},\n\n"
                f"Tu solicitud de apelación (#{apelacion.id}) ha sido APROBADA por el equipo de administración.\n"
                f"Observación: {respuesta}\n\n"
                f"Ya puedes volver a iniciar sesión en RexMarket."
            )
            messages.success(
                request,
                f'Apelación #{apelacion.id} aprobada. La cuenta {usuario_target.username} fue reactivada.'
            )
        else:
            apelacion.estado = 'rechazada'
            apelacion.save()

            _registrar_auditoria(
                request,
                accion='SUSPENSION_USUARIO',
                detalle=f"Apelación #{apelacion.id} RECHAZADA para {usuario_target.username}. Motivo: {respuesta}",
                usuario_afectado=usuario_target
            )
            asunto = 'Resolución de Apelación - RexMarket'
            cuerpo = (
                f"Hola {usuario_target.first_name or usuario_target.username},\n\n"
                f"Tras revisar los antecedentes en nuestra bitácora, tu solicitud de apelación (#{apelacion.id}) ha sido RECHAZADA.\n"
                f"Motivo: {respuesta}\n\n"
                f"La suspensión de tu cuenta se mantiene vigente."
            )
            messages.warning(request, f'Apelación #{apelacion.id} rechazada. Se notificó al estudiante.')

    _notificar_admin_reporte_cerrado('APELACION', apelacion.id)

    try:
        send_mail(
            asunto,
            cuerpo,
            settings.DEFAULT_FROM_EMAIL,
            [usuario_target.email],
            fail_silently=True,
        )
    except Exception as e:
        logger.warning("No se pudo enviar correo de resolución de apelación: %s", e)

    return redirect('gestion_usuarios')


@login_required
@_requerir_sesion_activa
def ver_perfil_admin(request, user_id):
    """Vista de alta seguridad: solo el superusuario puede consultar perfiles ajenos."""
    if not request.user.is_superuser:
        raise PermissionDenied

    usuario_target = get_object_or_404(User.objects.select_related('perfil__sede'), id=user_id)
    perfil, _ = Perfil.objects.get_or_create(usuario=usuario_target)
    productos_usuario = Producto.objects.filter(vendedor=usuario_target).select_related('sede').order_by('-id')

    return render(request, 'reportes/ver_perfil_admin.html', {
        'usuario_target': usuario_target,
        'perfil': perfil,
        'productos_usuario': productos_usuario
    })


@login_required
@_requerir_sesion_activa
@require_POST
def sumar_advertencia_admin(request, user_id):
    if not request.user.is_superuser:
        raise PermissionDenied

    motivo = _limpiar_texto_invisible(request.POST.get('motivo', ''))[:500] or "Incumplimiento de normas de convivencia / operación."

    with transaction.atomic():
        _prebloquear_compromisos_usuario(user_id)
        usuario_target = get_object_or_404(User.objects.select_for_update(), id=user_id)
        if usuario_target.id == request.user.id or usuario_target.is_superuser:
            messages.error(request, "No puedes advertir a una cuenta superadministradora.")
            return redirect('ver_perfil_admin', user_id=user_id)

        perfil, _ = Perfil.objects.get_or_create(usuario=usuario_target)
        perfil_lock = Perfil.objects.select_for_update().get(pk=perfil.pk)
        perfil_lock.agregar_advertencia(motivo=motivo)
        total_adv = perfil_lock.advertencias

        if perfil_lock.esta_baneado:
            if usuario_target.is_active:
                usuario_target.is_active = False
                usuario_target.save(update_fields=['is_active'])
            _liberar_compromisos_por_suspension(usuario_target, actor=request.user)

    _registrar_auditoria(
        request,
        accion='ADVERTENCIA_MANUAL',
        detalle=f"Se sumó advertencia a {usuario_target.username} (Total: {total_adv}/3). Motivo: {motivo}",
        usuario_afectado=usuario_target
    )

    messages.warning(
        request,
        f"Se ha registrado una advertencia a {usuario_target.username}. (Total: {total_adv}/3)"
    )
    return redirect('ver_perfil_admin', user_id=user_id)


@login_required
@_requerir_sesion_activa
@require_POST
def cambiar_estado_usuario(request, user_id):
    if not request.user.is_superuser:
        raise PermissionDenied

    motivo = _limpiar_texto_invisible(request.POST.get('motivo', ''))[:500]

    with transaction.atomic():
        _prebloquear_compromisos_usuario(user_id)
        usuario = get_object_or_404(User.objects.select_for_update(), id=user_id)
        if usuario.id == request.user.id or usuario.is_superuser:
            messages.error(request, 'No puedes suspender o modificar el estado de una cuenta superadministradora.')
            return redirect('gestion_usuarios')

        usuario.is_active = not usuario.is_active
        usuario.save(update_fields=['is_active'])

        perfil, _ = Perfil.objects.get_or_create(usuario=usuario)
        perfil_lock = Perfil.objects.select_for_update().get(pk=perfil.pk)
        perfil_lock.esta_baneado = not usuario.is_active
        if usuario.is_active and perfil_lock.advertencias >= 3:
            perfil_lock.advertencias = 2
        perfil_lock.save(update_fields=['esta_baneado', 'advertencias'])
        quedo_suspendido = not usuario.is_active

        if quedo_suspendido:
            _liberar_compromisos_por_suspension(usuario, actor=request.user)

    estado = "activado" if not quedo_suspendido else "suspendido/baneado"
    accion_cod = 'REACTIVACION_USUARIO' if not quedo_suspendido else 'SUSPENSION_USUARIO'
    motivo_final = motivo or f"Cambio manual de estado a {estado}."

    _registrar_auditoria(
        request,
        accion=accion_cod,
        detalle=f"Cuenta {usuario.username} ({usuario.email}) marcada como {estado}. Motivo: {motivo_final}",
        usuario_afectado=usuario
    )
    messages.success(request, f'El usuario {usuario.username} ha sido {estado}.')
    return redirect('gestion_usuarios')


@login_required
@_requerir_sesion_activa
@require_POST
def eliminar_usuario_definitivo(request, user_id):
    if not request.user.is_superuser:
        raise PermissionDenied

    with transaction.atomic():
        _prebloquear_compromisos_usuario(user_id)
        productos_vendedor = list(
            Producto.objects.select_for_update().filter(vendedor_id=user_id, vendido=False).order_by('id')
        )
        usuario = get_object_or_404(User.objects.select_for_update(), id=user_id)
        if usuario.id == request.user.id or usuario.is_superuser:
            messages.error(request, 'No puedes eliminar una cuenta superadministradora.')
            return redirect('gestion_usuarios')

        tiene_compromisos = Pedido.objects.filter(
            Q(comprador=usuario) | Q(vendedor=usuario),
            estado__in=ESTADOS_PEDIDO_COMPROMETIDO
        ).exists()
        tiene_productos_reservados = any(p.reservado and not p.vendido for p in productos_vendedor)

        if tiene_compromisos or tiene_productos_reservados:
            messages.error(
                request,
                f'El usuario {usuario.username} tiene entregas, reservas o envíos activos en curso. Anúlalos primero desde el Monitor de Pedidos.'
            )
            return redirect('gestion_usuarios')

        rut_eliminado = usuario.username
        correo_eliminado = usuario.email
        nombre_completo = f"{usuario.first_name} {usuario.last_name}".strip()

        _liberar_compromisos_por_suspension(usuario, actor=request.user)
        Producto.objects.filter(vendedor=usuario, vendido=False).update(
            activo=False, reservado=False
        )

        fue_anonimizado = False
        try:
            with transaction.atomic():
                usuario.delete()
        except ProtectedError:
            fue_anonimizado = True
            _anonimizar_y_desactivar_usuario(usuario)

        _registrar_auditoria(
            request,
            accion='ELIMINACION_USUARIO',
            detalle=(
                f"{'Anonimización por integridad referencial' if fue_anonimizado else 'Eliminación definitiva'} "
                f"de cuenta RUT {rut_eliminado} ({nombre_completo} - {correo_eliminado})."
            ),
            usuario_afectado=usuario if fue_anonimizado else None
        )

    messages.success(request, f'El usuario {rut_eliminado} fue eliminado definitivamente.')
    return redirect('gestion_usuarios')


@login_required
@_requerir_sesion_activa
def monitor_pedidos_admin(request):
    """Monitor central de entregas presenciales, envíos interregionales, inasistencias y disputas."""
    if not request.user.is_staff and not request.user.is_superuser:
        raise PermissionDenied

    _verificar_expiracion_pedidos()

    filtro_estado = request.GET.get('estado', '').strip()
    sede_id = request.GET.get('sede', '').strip()

    pedidos_qs = Pedido.objects.select_related(
        'conversacion__producto__sede',
        'comprador__perfil',
        'vendedor__perfil',
        'propuesto_por',
        'quien_llego_primero',
        'usuario_ausente'
    ).order_by('-id')

    if sede_id.isdigit():
        pedidos_qs = pedidos_qs.filter(conversacion__producto__sede_id=int(sede_id))

    if filtro_estado == 'activos':
        pedidos_qs = pedidos_qs.filter(estado__in=ESTADOS_PEDIDO_EN_CURSO)
    elif filtro_estado == 'completados':
        pedidos_qs = pedidos_qs.filter(estado='completado')
    elif filtro_estado == 'inasistencias':
        pedidos_qs = pedidos_qs.filter(estado='cancelado_inasistencia')
    elif filtro_estado == 'anulados':
        pedidos_qs = pedidos_qs.filter(estado='cancelado_admin')

    base_stats = Pedido.objects.all()
    if sede_id.isdigit():
        base_stats = base_stats.filter(conversacion__producto__sede_id=int(sede_id))

    stats = base_stats.aggregate(
        total=Count('id'),
        activos=Count('id', filter=Q(estado__in=ESTADOS_PEDIDO_EN_CURSO)),
        completados=Count('id', filter=Q(estado='completado')),
        inasistencias=Count('id', filter=Q(estado__in=['cancelado_inasistencia', 'cancelado_admin'])),
    )

    sedes_activas = Sede.objects.filter(activa=True)

    return render(request, 'reportes/monitor_pedidos.html', {
        'pedidos': pedidos_qs[:250],
        'stats': stats,
        'sedes_activas': sedes_activas,
        'sede_seleccionada': sede_id,
        'filtro_estado': filtro_estado,
    })


@login_required
@_requerir_sesion_activa
@require_POST
def intervenir_pedido_admin(request, pedido_id):
    """Permite al administrador anular un pedido en disputa/conflicto y liberar la reserva."""
    if not request.user.is_staff and not request.user.is_superuser:
        raise PermissionDenied

    motivo = _limpiar_texto_invisible(request.POST.get('motivo_resolucion', ''))[:800]
    sancionar_a = request.POST.get('sancionar_usuario', 'ninguno')

    if len(motivo) < 8:
        messages.error(request, 'Debes ingresar una resolución administrativa de al menos 8 caracteres.')
        return redirect('monitor_pedidos_admin')

    if sancionar_a not in ('ninguno', 'comprador', 'vendedor'):
        messages.error(request, 'Opción de sanción inválida.')
        return redirect('monitor_pedidos_admin')

    if sancionar_a != 'ninguno' and not request.user.is_superuser:
        messages.error(request, 'Solo un superusuario puede aplicar advertencias disciplinarias a usuarios.')
        return redirect('monitor_pedidos_admin')

    pedido_ref = get_object_or_404(Pedido.objects.select_related('conversacion__producto'), id=pedido_id)
    producto_ref = pedido_ref.conversacion.producto if pedido_ref.conversacion else None

    sancionado_id = None
    if sancionar_a == 'comprador':
        sancionado_id = pedido_ref.comprador_id
    elif sancionar_a == 'vendedor':
        sancionado_id = pedido_ref.vendedor_id

    usuario_sancionado = None
    with transaction.atomic():
        if sancionado_id:
            _prebloquear_compromisos_usuario(
                sancionado_id,
                extra_producto_ids=[producto_ref.id] if producto_ref else None,
                extra_pedido_ids=[pedido_id]
            )

        prod_lock = None
        if producto_ref:
            prod_lock = Producto.objects.select_for_update().get(id=producto_ref.id)

        pedido = get_object_or_404(Pedido.objects.select_for_update(), id=pedido_id)

        if pedido.estado in ESTADOS_PEDIDO_CERRADOS:
            messages.warning(request, f'El pedido #{pedido.id} ya se encuentra cerrado ({pedido.get_estado_display()}).')
            return redirect('monitor_pedidos_admin')

        estado_anterior = pedido.get_estado_display()
        pedido.estado = 'cancelado_admin'
        pedido.token_qr = None
        pedido.resolucion_admin = f"[{timezone.localtime():%d/%m/%Y %H:%M}] {request.user.username}: {motivo}"
        pedido.save()

        cache.delete_many([
            f"pedido_en_camino_{pedido.id}_{pedido.comprador_id}",
            f"pedido_en_camino_{pedido.id}_{pedido.vendedor_id}",
        ])

        if prod_lock and not prod_lock.vendido:
            prod_lock.liberar_reserva()
            _notificar_liberacion_reserva_otros_chats(prod_lock, pedido.conversacion, pedido.vendedor)

        texto_sancion = "Sin advertencia adicional."
        if sancionado_id:
            usuario_sancionado = User.objects.select_for_update().get(id=sancionado_id)
            perfil_sancionado, _ = Perfil.objects.get_or_create(usuario=usuario_sancionado)
            perfil_lock = Perfil.objects.select_for_update().get(pk=perfil_sancionado.pk)
            perfil_lock.agregar_advertencia(motivo=f"Intervención en Pedido #{pedido.id}: {motivo}")
            texto_sancion = f"Se sumó +1 advertencia a {usuario_sancionado.username} ({perfil_lock.advertencias}/3)."
            if perfil_lock.esta_baneado:
                if usuario_sancionado.is_active:
                    usuario_sancionado.is_active = False
                    usuario_sancionado.save(update_fields=['is_active'])
                _liberar_compromisos_por_suspension(usuario_sancionado, actor=request.user)

        producto_nombre = prod_lock.nombre if prod_lock else f"Pedido #{pedido.id}"
        msg_admin = f"🛡️ [Sistema] El pedido fue anulado por administración. Motivo: {motivo}"
        if pedido.conversacion:
            Message.objects.create(
                conversation=pedido.conversacion,
                sender=request.user,
                content=msg_admin
            )
            _notificar_evento_tracking(pedido.conversacion, request.user, msg_admin, usar_on_commit=True)

    _registrar_auditoria(
        request,
        accion='INTERVENCION_PEDIDO',
        detalle=(
            f"Pedido #{pedido.id} ({producto_nombre}) anulado desde estado '{estado_anterior}'. "
            f"Motivo: {motivo}. {texto_sancion}"
        ),
        usuario_afectado=usuario_sancionado
    )

    messages.success(request, f'Pedido #{pedido.id} anulado, reserva liberada y registrado en auditoría.')
    return redirect('monitor_pedidos_admin')


@login_required
@_requerir_sesion_activa
def bitacora_auditoria_admin(request):
    """Bitácora inmutable de intervenciones administrativas para respaldo ante apelaciones."""
    if not request.user.is_superuser:
        raise PermissionDenied

    accion_filtro = request.GET.get('accion', '').strip()
    registros = AuditoriaAdmin.objects.select_related('administrador', 'usuario_afectado').order_by('-id')

    if accion_filtro:
        registros = registros.filter(accion=accion_filtro)

    return render(request, 'reportes/bitacora_auditoria.html', {
        'registros': registros[:500],
        'acciones_choices': AuditoriaAdmin.ACCIONES,
        'accion_seleccionada': accion_filtro,
    })


# ==============================================================================
# ENTREGA PRESENCIAL (MAPA + QR EXCLUSIVO) Y ENVÍOS INTERREGIONALES
# ==============================================================================

def serializar_pedido(pedido, user_id=None):
    if not pedido:
        return None

    segundos_esperados = 0
    if pedido.fecha_llegada_sitio:
        segundos_esperados = max(0, int((timezone.now() - pedido.fecha_llegada_sitio).total_seconds()))

    segundos_restantes_expiracion = 0
    if pedido.estado in ('solicitado', 'propuesto') and pedido.fecha_creacion:
        transcurridos = (timezone.now() - pedido.fecha_creacion).total_seconds()
        segundos_restantes_expiracion = max(0, int(TIEMPO_EXPIRACION_SOLICITUD_SEGUNDOS - transcurridos))

    ya_valorado = False
    if pedido.estado in ('completado', 'cancelado_inasistencia'):
        ya_valorado = Comentario.objects.filter(
            pedido=pedido,
            usuario=pedido.comprador
        ).exists()

    es_comprador = (user_id == pedido.comprador.id)

    mostrar_qr = (
        es_comprador
        and pedido.tipo_entrega == 'presencial'
        and pedido.estado == 'en_sitio'
        and bool(pedido.comprador_en_sitio)
    )

    return {
        'id': pedido.id,
        'tipo_entrega': pedido.tipo_entrega,
        'lugar_nombre': pedido.lugar_nombre,
        'latitud': pedido.latitud,
        'longitud': pedido.longitud,
        'empresa_envio': pedido.empresa_envio,
        'codigo_seguimiento': pedido.codigo_seguimiento,
        'direccion_envio': pedido.direccion_envio,
        'estado': pedido.estado,
        'estado_display': pedido.get_estado_display(),
        'token_qr': pedido.token_qr if mostrar_qr else None,
        'comprador_id': pedido.comprador.id,
        'vendedor_id': pedido.vendedor.id,
        'propuesto_por_id': pedido.propuesto_por.id if pedido.propuesto_por else None,
        'quien_llego_primero_id': pedido.quien_llego_primero.id if pedido.quien_llego_primero else None,
        'comprador_en_sitio': bool(pedido.comprador_en_sitio),
        'vendedor_en_sitio': bool(pedido.vendedor_en_sitio),
        'segundos_esperados': segundos_esperados,
        'segundos_restantes_expiracion': segundos_restantes_expiracion,
        'ya_valorado': ya_valorado,
    }


@login_required
@require_POST
def verificar_expiracion_chat(request, conversation_id):
    """Endpoint ligero para refrescar cuando el contador de 1 hora llega a 0 en el cliente."""
    if not _sesion_usuario_activa(request):
        logout(request)
        return JsonResponse({'error': 'Cuenta suspendida.'}, status=403)

    conversation, _ = _obtener_conversacion_autorizada(request, conversation_id)
    if not conversation:
        return JsonResponse({'error': 'No autorizado.'}, status=403)

    _verificar_expiracion_pedidos(conversacion=conversation)
    pedido = (
        Pedido.objects.filter(conversacion=conversation)
        .select_related('comprador', 'vendedor', 'propuesto_por', 'quien_llego_primero')
        .order_by('-id')
        .first()
    )
    return JsonResponse({
        'status': 'ok',
        'pedido': serializar_pedido(pedido, request.user.id) if pedido else None
    })


@login_required
@require_POST
def crear_punto_entrega(request, conversation_id):
    """Crea propuesta de entrega presencial (con token QR único) o de envío interregional."""
    estado_usr = _usuario_habilitado_operar(request.user, request=request)
    if isinstance(estado_usr, JsonResponse):
        return estado_usr
    if not estado_usr:
        return JsonResponse({'error': 'Tu cuenta no está habilitada para coordinar entregas.'}, status=403)

    excedido, _ = _incrementar_rate_limit(f"crear_punto_rl_{request.user.id}", limite=10, timeout_segundos=300)
    if excedido:
        return JsonResponse({'error': 'Has enviado demasiadas propuestas en poco tiempo. Espera unos minutos.'}, status=429)

    conversation, _ = _obtener_conversacion_autorizada(request, conversation_id)
    if not conversation:
        return JsonResponse({'error': 'No tienes acceso a esta conversación.'}, status=403)

    producto = getattr(conversation, 'producto', None)
    if not producto:
        return JsonResponse({'error': 'Esta conversación no tiene un producto asociado para coordinar entrega.'}, status=400)

    _verificar_expiracion_pedidos(producto=producto)

    data = _parsear_json_body(request)
    if not data:
        return JsonResponse({'error': 'Formato JSON inválido.'}, status=400)

    vendedor = producto.vendedor
    comprador = conversation.participants.exclude(id=vendedor.id).first()
    if not comprador or comprador == vendedor or request.user not in (vendedor, comprador):
        return JsonResponse({'error': 'No se pudo identificar a los participantes de la venta.'}, status=400)

    if not (_usuario_habilitado_operar(vendedor) and _usuario_habilitado_operar(comprador)):
        return JsonResponse({'error': 'Uno de los participantes no tiene su cuenta habilitada.'}, status=403)

    tipo_entrega = str(data.get('tipo_entrega', 'presencial')).strip()
    if tipo_entrega not in ('presencial', 'envio'):
        return JsonResponse({'error': 'Tipo de entrega no válido.'}, status=400)

    if tipo_entrega == 'envio':
        if not producto.acepta_envio:
            return JsonResponse({'error': 'Este producto no acepta envíos a otras regiones.'}, status=400)

        empresa_envio = _limpiar_texto_invisible(data.get('empresa_envio', ''))[:100]
        direccion_envio = _limpiar_texto_invisible(data.get('direccion_envio', ''))[:255]

        if len(empresa_envio) < 2 or len(direccion_envio) < 6:
            return JsonResponse({
                'error': 'Debes indicar una empresa de transporte válida y la dirección o sucursal de destino completa.'
            }, status=400)

        with transaction.atomic():
            prod_lock = Producto.objects.select_for_update().get(id=producto.id)
            if not prod_lock.activo or not prod_lock.comision_pagada or prod_lock.cancelado:
                return JsonResponse({'error': 'Esta publicación no se encuentra activa.'}, status=409)
            if prod_lock.vendido:
                return JsonResponse({'error': 'Este producto ya fue vendido.'}, status=409)
            if prod_lock.reservado:
                return JsonResponse({'error': 'Este producto ya se encuentra reservado por otro comprador.'}, status=409)

            pedido_activo = Pedido.objects.select_for_update().filter(
                Q(conversacion=conversation) | Q(conversacion__producto=prod_lock, comprador=comprador),
                estado__in=ESTADOS_PEDIDO_EN_CURSO
            ).first()
            if pedido_activo:
                return JsonResponse({'error': 'Ya existe una coordinación de entrega activa para este producto.'}, status=409)

            pedido = Pedido.objects.create(
                conversacion=conversation,
                vendedor=vendedor,
                comprador=comprador,
                tipo_entrega='envio',
                lugar_nombre=f"Envío vía {empresa_envio}",
                empresa_envio=empresa_envio,
                direccion_envio=direccion_envio,
                propuesto_por=request.user,
                estado='solicitado'
            )

            msg_texto = f"📦 Propuso envío por {empresa_envio} hacia: {direccion_envio} (expira en 1 hora si no hay respuesta)"
            Message.objects.create(
                conversation=conversation,
                sender=request.user,
                content=msg_texto
            )
            _notificar_evento_tracking(conversation, request.user, msg_texto, usar_on_commit=True)

        return JsonResponse({'status': 'ok', 'pedido': serializar_pedido(pedido, request.user.id)})

    lugar_nombre = _limpiar_texto_invisible(data.get('lugar_nombre', ''))[:150]
    if len(lugar_nombre) < 3:
        return JsonResponse({'error': 'Debes escribir una referencia clara del punto de encuentro dentro de la sede.'}, status=400)

    lat, lng = _parsear_coordenadas(data.get('latitud'), data.get('longitud'))
    if lat is None or lng is None:
        return JsonResponse({'error': 'Coordenadas inválidas o fuera de rango en el mapa.'}, status=400)

    sede_obj = (
        producto.sede
        or (getattr(vendedor, 'perfil', None).sede if getattr(vendedor, 'perfil', None) else None)
    )
    if not sede_obj or sede_obj.latitud is None or sede_obj.longitud is None:
        return JsonResponse({
            'error': 'La sede asociada a este producto no posee coordenadas GPS configuradas para entregas presenciales.'
        }, status=400)

    distancia = calcular_distancia_metros(sede_obj.latitud, sede_obj.longitud, lat, lng)
    if not math.isfinite(distancia) or distancia > sede_obj.radio_permitido_metros:
        return JsonResponse({
            'error': (
                f'El punto elegido está a {int(distancia) if math.isfinite(distancia) else "?"}m de '
                f'{sede_obj.nombre}. Debe estar dentro del perímetro de {sede_obj.radio_permitido_metros}m.'
            )
        }, status=400)

    with transaction.atomic():
        prod_lock = Producto.objects.select_for_update().get(id=producto.id)
        if not prod_lock.activo or not prod_lock.comision_pagada or prod_lock.cancelado:
            return JsonResponse({'error': 'Esta publicación no se encuentra activa.'}, status=409)
        if prod_lock.vendido:
            return JsonResponse({'error': 'Este producto ya fue vendido.'}, status=409)
        if prod_lock.reservado:
            return JsonResponse({'error': 'Este producto ya se encuentra reservado por otro comprador.'}, status=409)

        pedido_activo = Pedido.objects.select_for_update().filter(
            Q(conversacion=conversation) | Q(conversacion__producto=prod_lock, comprador=comprador),
            estado__in=ESTADOS_PEDIDO_EN_CURSO
        ).first()
        if pedido_activo:
            return JsonResponse({'error': 'Ya existe una coordinación de entrega activa para este producto.'}, status=409)

        token_qr_unico = f"RXM-QR-{uuid.uuid4().hex}"
        pedido = Pedido.objects.create(
            conversacion=conversation,
            vendedor=vendedor,
            comprador=comprador,
            tipo_entrega='presencial',
            lugar_nombre=lugar_nombre,
            latitud=str(lat),
            longitud=str(lng),
            token_qr=token_qr_unico,
            propuesto_por=request.user,
            estado='solicitado'
        )

        msg_texto = (
            f"📍 Propuso punto de encuentro en {sede_obj.nombre}: "
            f"{pedido.lugar_nombre} (expira en 1 hora si no hay respuesta)"
        )
        Message.objects.create(
            conversation=conversation,
            sender=request.user,
            content=msg_texto
        )
        _notificar_evento_tracking(conversation, request.user, msg_texto, usar_on_commit=True)

    return JsonResponse({'status': 'ok', 'pedido': serializar_pedido(pedido, request.user.id)})


@login_required
@require_POST
def responder_solicitud_punto(request, conversation_id):
    """
    Permite a la contraparte aceptar o rechazar la propuesta de entrega.
    Al aceptar, bloquea atómicamente el artículo en estado 'Reservado' y cancela otras solicitudes.
    """
    estado_usr = _usuario_habilitado_operar(request.user, request=request)
    if isinstance(estado_usr, JsonResponse):
        return estado_usr
    if not estado_usr:
        return JsonResponse({'error': 'Tu cuenta no está habilitada para operar.'}, status=403)

    conversation, _ = _obtener_conversacion_autorizada(request, conversation_id)
    if not conversation:
        return JsonResponse({'error': 'No tienes acceso a esta conversación.'}, status=403)

    _verificar_expiracion_pedidos(conversacion=conversation)

    data = _parsear_json_body(request)
    if not data or 'aceptar' not in data or not isinstance(data.get('aceptar'), bool):
        return JsonResponse({'error': 'Debes indicar explícitamente si aceptas o rechazas la propuesta.'}, status=400)

    aceptar = data['aceptar']
    producto = getattr(conversation, 'producto', None)
    if not producto:
        return JsonResponse({'error': 'Esta conversación no tiene un producto asociado.'}, status=400)

    with transaction.atomic():
        prod_lock = Producto.objects.select_for_update().get(id=producto.id)

        pedido = Pedido.objects.select_for_update().filter(
            conversacion=conversation,
            estado__in=['solicitado', 'propuesto']
        ).order_by('-id').first()

        if not pedido:
            return JsonResponse({'error': 'La solicitud ya expiró o no tienes propuestas pendientes.'}, status=409)

        if request.user not in (pedido.comprador, pedido.vendedor):
            return JsonResponse({'error': 'No participas en este pedido.'}, status=403)

        if not pedido.propuesto_por or pedido.propuesto_por == request.user:
            return JsonResponse({'error': 'Solo la contraparte puede aceptar o rechazar tu propuesta.'}, status=400)

        if aceptar:
            if not (_usuario_habilitado_operar(pedido.comprador) and _usuario_habilitado_operar(pedido.vendedor)):
                return JsonResponse({'error': 'Uno de los participantes tiene su cuenta suspendida.'}, status=403)

            if (
                not prod_lock.activo
                or not prod_lock.comision_pagada
                or prod_lock.cancelado
                or prod_lock.vendido
                or prod_lock.reservado
            ):
                pedido.estado = 'rechazado'
                pedido.token_qr = None
                pedido.save(update_fields=['estado', 'token_qr', 'fecha_actualizacion'])
                msg_no_disp = "🛡️ [Sistema] La propuesta fue cancelada porque el producto ya fue reservado, vendido o dejó de estar disponible."
                Message.objects.create(conversation=conversation, sender=request.user, content=msg_no_disp)
                _notificar_evento_tracking(conversation, request.user, msg_no_disp, usar_on_commit=True)
                return JsonResponse({
                    'error': 'Este producto ya fue reservado, vendido o no está disponible.'
                }, status=409)

            prod_lock.reservar()

            pedido.estado = 'acordado'
            pedido.save(update_fields=['estado', 'fecha_actualizacion'])

            Pedido.objects.select_for_update().filter(
                conversacion=conversation,
                estado__in=['solicitado', 'propuesto']
            ).exclude(id=pedido.id).update(
                estado='rechazado',
                token_qr=None,
                fecha_actualizacion=timezone.now()
            )

            _cancelar_otras_propuestas_al_reservar(prod_lock, conversation, pedido.vendedor)

            msg_texto = f"✅ Aceptó el punto de encuentro en: {pedido.lugar_nombre} (Publicación marcada como Reservada)"
        else:
            pedido.estado = 'rechazado'
            pedido.token_qr = None
            pedido.save(update_fields=['estado', 'token_qr', 'fecha_actualizacion'])
            msg_texto = "❌ Rechazó la propuesta de entrega."

        Message.objects.create(
            conversation=conversation,
            sender=request.user,
            content=msg_texto
        )
        _notificar_evento_tracking(conversation, request.user, msg_texto, usar_on_commit=True)

    return JsonResponse({'status': 'ok', 'pedido': serializar_pedido(pedido, request.user.id)})


@login_required
@require_POST
def cancelar_pedido_acordado(request, conversation_id):
    """
    Permite a cualquiera de los dos participantes cancelar voluntariamente una propuesta
    o coordinación acordada antes de que alguno llegue al punto ('en_sitio') o sea despachado,
    liberando de inmediato la reserva del producto y avisando a los demás interesados.
    """
    estado_usr = _usuario_habilitado_operar(request.user, request=request)
    if isinstance(estado_usr, JsonResponse):
        return estado_usr
    if not estado_usr:
        return JsonResponse({'error': 'Tu cuenta no está habilitada para operar.'}, status=403)

    excedido, _ = _incrementar_rate_limit(f"cancelar_pedido_rl_{request.user.id}", limite=10, timeout_segundos=300)
    if excedido:
        return JsonResponse({'error': 'Has realizado demasiadas cancelaciones en poco tiempo. Espera unos minutos.'}, status=429)

    conversation, _ = _obtener_conversacion_autorizada(request, conversation_id)
    if not conversation:
        return JsonResponse({'error': 'No tienes acceso a esta conversación.'}, status=403)

    _verificar_expiracion_pedidos(conversacion=conversation)

    producto = getattr(conversation, 'producto', None)

    with transaction.atomic():
        prod_lock = None
        if producto:
            prod_lock = Producto.objects.select_for_update().get(id=producto.id)

        pedido = Pedido.objects.select_for_update().filter(
            conversacion=conversation,
            estado__in=ESTADOS_PEDIDO_CANCELABLES_USUARIO
        ).order_by('-id').first()

        if not pedido:
            return JsonResponse({
                'error': 'No existe una coordinación cancelable en este momento (si ya llegaste al punto, usa el reporte de espera).'
            }, status=409)

        if request.user not in (pedido.comprador, pedido.vendedor):
            return JsonResponse({'error': 'No participas en este pedido.'}, status=403)

        if pedido.comprador_en_sitio or pedido.vendedor_en_sitio:
            return JsonResponse({
                'error': 'Uno de los participantes ya confirmó llegada física al punto de encuentro.'
            }, status=409)

        estaba_acordado = pedido.estado in ('acordado', 'en_camino')
        es_proponente = (pedido.propuesto_por_id == request.user.id)
        pedido.estado = 'rechazado'
        pedido.token_qr = None
        pedido.save(update_fields=['estado', 'token_qr', 'fecha_actualizacion'])

        cache.delete_many([
            f"pedido_en_camino_{pedido.id}_{pedido.comprador_id}",
            f"pedido_en_camino_{pedido.id}_{pedido.vendedor_id}",
        ])

        if estaba_acordado and prod_lock and not prod_lock.vendido:
            prod_lock.liberar_reserva()
            _notificar_liberacion_reserva_otros_chats(prod_lock, conversation, pedido.vendedor)

        rol_txt = "El vendedor" if request.user == pedido.vendedor else "El comprador"
        if estaba_acordado:
            msg_texto = f"🚫 {rol_txt} canceló la coordinación de entrega antes de llegar al punto. El producto vuelve a estar disponible."
        elif es_proponente:
            msg_texto = f"🚫 {rol_txt} retiró la propuesta de entrega pendiente."
        else:
            msg_texto = f"❌ {rol_txt} rechazó la propuesta de entrega pendiente."

        Message.objects.create(
            conversation=conversation,
            sender=request.user,
            content=msg_texto
        )
        _notificar_evento_tracking(conversation, request.user, msg_texto, usar_on_commit=True)

    return JsonResponse({'status': 'ok', 'pedido': serializar_pedido(pedido, request.user.id)})


@login_required
@require_POST
def actualizar_estado_tracking(request, conversation_id):
    """
    Actualiza estados dinámicos (en_camino -> en_sitio) con bloqueo atómico,
    exigiendo secuencia obligatoria por participante y geocerca GPS en el punto acordado.
    """
    estado_usr = _usuario_habilitado_operar(request.user, request=request)
    if isinstance(estado_usr, JsonResponse):
        return estado_usr
    if not estado_usr:
        return JsonResponse({'error': 'Tu cuenta no está habilitada para operar.'}, status=403)

    conversation, _ = _obtener_conversacion_autorizada(request, conversation_id)
    if not conversation:
        return JsonResponse({'error': 'No tienes acceso a esta conversación.'}, status=403)

    data = _parsear_json_body(request)
    if not data:
        return JsonResponse({'error': 'Formato JSON inválido.'}, status=400)

    nuevo_estado = str(data.get('estado', '')).strip()
    if nuevo_estado not in ('en_camino', 'en_sitio'):
        return JsonResponse({'error': 'Transición de estado no permitida.'}, status=400)

    producto = getattr(conversation, 'producto', None)

    with transaction.atomic():
        if producto:
            prod_lock = Producto.objects.select_for_update().get(id=producto.id)
            if prod_lock.vendido or prod_lock.cancelado or not prod_lock.reservado:
                return JsonResponse({'error': 'La reserva de este producto ya no está vigente.'}, status=409)

        pedido = Pedido.objects.select_for_update().filter(
            conversacion=conversation,
            tipo_entrega='presencial'
        ).order_by('-id').first()

        if not pedido or pedido.estado not in ['acordado', 'en_camino', 'en_sitio']:
            return JsonResponse({'error': 'No existe una entrega presencial activa.'}, status=409)

        if request.user not in (pedido.comprador, pedido.vendedor):
            return JsonResponse({'error': 'No participas en este pedido.'}, status=403)

        excedido, _ = _incrementar_rate_limit(
            f"tracking_rl_{request.user.id}_{pedido.id}",
            limite=12,
            timeout_segundos=60
        )
        if excedido:
            return JsonResponse({'error': 'Demasiadas actualizaciones de seguimiento en poco tiempo.'}, status=429)

        if nuevo_estado not in TRANSICIONES_TRACKING_VALIDAS.get(pedido.estado, ()):
            return JsonResponse({'error': 'Transición de estado no permitida.'}, status=400)

        es_comprador = (request.user == pedido.comprador)
        user_camino_key = f"pedido_en_camino_{pedido.id}_{request.user.id}"

        if nuevo_estado == 'en_camino':
            ya_camino = bool(cache.get(user_camino_key))
            if ya_camino and pedido.estado in ('en_camino', 'en_sitio'):
                return JsonResponse({'status': 'ok', 'pedido': serializar_pedido(pedido, request.user.id)})
            cache.set(user_camino_key, True, timeout=86400)
            if pedido.estado == 'acordado':
                pedido.estado = 'en_camino'

        elif nuevo_estado == 'en_sitio':
            ya_en_sitio = pedido.comprador_en_sitio if es_comprador else pedido.vendedor_en_sitio
            if ya_en_sitio:
                return JsonResponse({'status': 'ok', 'pedido': serializar_pedido(pedido, request.user.id)})

            confirmo_camino = bool(cache.get(user_camino_key)) or Message.objects.filter(
                conversation=conversation,
                sender=request.user,
                content=MENSAJE_TRACKING_CAMINO,
                timestamp__gte=pedido.fecha_creacion
            ).exists()

            if not confirmo_camino:
                return JsonResponse({
                    'error': 'Debes confirmar primero que vas en camino ("Voy en camino") antes de marcar llegada al punto.'
                }, status=400)

            cache.set(user_camino_key, True, timeout=86400)

            lat_ped, lng_ped = _parsear_coordenadas(pedido.latitud, pedido.longitud)
            if lat_ped is None or lng_ped is None:
                return JsonResponse({
                    'error': 'El pedido no cuenta con coordenadas GPS válidas para el punto de encuentro.'
                }, status=400)

            if 'latitud' not in data or 'longitud' not in data:
                return JsonResponse({
                    'error': 'Debes activar tu ubicación GPS para confirmar llegada al punto de encuentro.'
                }, status=400)

            lat_usr, lng_usr = _parsear_coordenadas(data.get('latitud'), data.get('longitud'))
            if lat_usr is None or lng_usr is None:
                return JsonResponse({'error': 'Coordenadas GPS inválidas o fuera de rango.'}, status=400)

            radio_maximo = _obtener_radio_checkin_pedido(pedido)
            dist_punto = calcular_distancia_metros(lat_ped, lng_ped, lat_usr, lng_usr)
            if not math.isfinite(dist_punto) or dist_punto > radio_maximo:
                return JsonResponse({
                    'error': (
                        f'Aún estás a {int(dist_punto) if math.isfinite(dist_punto) else "?"}m del punto acordado. '
                        f'Acércate a menos de {radio_maximo}m antes de confirmar llegada.'
                    )
                }, status=400)

            if es_comprador:
                pedido.comprador_en_sitio = True
            else:
                pedido.vendedor_en_sitio = True

            pedido.estado = 'en_sitio'
            if not pedido.fecha_llegada_sitio:
                pedido.fecha_llegada_sitio = timezone.now()
                pedido.quien_llego_primero = request.user

        pedido.save()

        estado_textos = {
            'en_camino': MENSAJE_TRACKING_CAMINO,
            'en_sitio': MENSAJE_TRACKING_SITIO,
        }
        msg_texto = estado_textos[nuevo_estado]
        Message.objects.create(
            conversation=conversation,
            sender=request.user,
            content=msg_texto
        )
        _notificar_evento_tracking(conversation, request.user, msg_texto, usar_on_commit=True)

    return JsonResponse({'status': 'ok', 'pedido': serializar_pedido(pedido, request.user.id)})


@login_required
@require_POST
def reportar_inasistencia(request, conversation_id):
    """
    Maneja el vencimiento del tiempo de espera, libera la reserva del producto,
    registra la inasistencia en Perfil y deja constancia en AuditoriaAdmin para revisión manual.
    """
    estado_usr = _usuario_habilitado_operar(request.user, request=request)
    if isinstance(estado_usr, JsonResponse):
        return estado_usr
    if not estado_usr:
        return JsonResponse({'error': 'Tu cuenta no está habilitada para operar.'}, status=403)

    excedido, _ = _incrementar_rate_limit(f"inasistencia_rl_{request.user.id}", limite=5, timeout_segundos=300)
    if excedido:
        return JsonResponse({'error': 'Has enviado demasiados reportes de inasistencia en poco tiempo.'}, status=429)

    conversation, _ = _obtener_conversacion_autorizada(request, conversation_id)
    if not conversation:
        return JsonResponse({'error': 'No tienes acceso a esta conversación.'}, status=403)

    producto = getattr(conversation, 'producto', None)
    pedido_ref = Pedido.objects.filter(
        conversacion=conversation,
        tipo_entrega='presencial',
        estado='en_sitio'
    ).order_by('-id').first()
    otro_id_ref = None
    if pedido_ref:
        otro_id_ref = pedido_ref.vendedor_id if request.user.id == pedido_ref.comprador_id else pedido_ref.comprador_id

    total_inasistencias = 0
    usuario_ausente = None

    with transaction.atomic():
        if otro_id_ref:
            _prebloquear_compromisos_usuario(
                otro_id_ref,
                extra_producto_ids=[producto.id] if producto else None,
                extra_pedido_ids=[pedido_ref.id]
            )

        prod_lock = None
        if producto:
            prod_lock = Producto.objects.select_for_update().get(id=producto.id)

        pedido = Pedido.objects.select_for_update().filter(
            conversacion=conversation,
            tipo_entrega='presencial',
            estado='en_sitio'
        ).order_by('-id').first()

        if not pedido or not pedido.fecha_llegada_sitio:
            return JsonResponse({'error': 'No existe un registro de espera activo.'}, status=409)

        if pedido.quien_llego_primero != request.user:
            return JsonResponse({
                'error': 'Solo el usuario que llegó primero al punto de encuentro puede realizar esta acción.'
            }, status=403)

        otro_usuario_id = pedido.vendedor_id if request.user == pedido.comprador else pedido.comprador_id
        if pedido.comprador_en_sitio and pedido.vendedor_en_sitio:
            return JsonResponse({'error': 'Ambos participantes ya confirmaron llegada en el punto de encuentro.'}, status=409)

        segundos_esperados = (timezone.now() - pedido.fecha_llegada_sitio).total_seconds()
        if segundos_esperados < TIEMPO_ESPERA_INASISTENCIA_SEGUNDOS:
            faltantes = int(TIEMPO_ESPERA_INASISTENCIA_SEGUNDOS - segundos_esperados)
            minutos = faltantes // 60
            segs = faltantes % 60
            return JsonResponse({
                'error': (
                    f'Debes esperar al menos {TIEMPO_ESPERA_INASISTENCIA_SEGUNDOS // 60} minutos en el punto. '
                    f'Faltan {minutos}m {segs}s.'
                )
            }, status=400)

        usuario_ausente = User.objects.select_for_update().get(id=otro_usuario_id)
        pedido.estado = 'cancelado_inasistencia'
        pedido.token_qr = None
        pedido.usuario_ausente = usuario_ausente
        pedido.save()

        cache.delete_many([
            f"pedido_en_camino_{pedido.id}_{pedido.comprador_id}",
            f"pedido_en_camino_{pedido.id}_{pedido.vendedor_id}",
        ])

        if prod_lock and not prod_lock.vendido:
            prod_lock.liberar_reserva()
            _notificar_liberacion_reserva_otros_chats(prod_lock, conversation, pedido.vendedor)

        perfil_ausente, _ = Perfil.objects.get_or_create(usuario=usuario_ausente)
        perfil_lock = Perfil.objects.select_for_update().get(pk=perfil_ausente.pk)
        total_inasistencias = perfil_lock.registrar_inasistencia()

        if request.user == pedido.comprador:
            if prod_lock and not Comentario.objects.filter(pedido=pedido, usuario=request.user).exists():
                try:
                    Comentario.objects.create(
                        producto=prod_lock,
                        usuario=request.user,
                        pedido=pedido,
                        valoracion=1,
                        comentario=(
                            f"Transacción fallida por inasistencia: El vendedor "
                            f"({pedido.vendedor.first_name or pedido.vendedor.username}) no se presentó al punto."
                        )
                    )
                except IntegrityError:
                    pass
            msg_texto = "⚠️ Transacción cancelada por el comprador debido a inasistencia del vendedor (1★ asignada)."
        else:
            msg_texto = "⚠️ Transacción cancelada por el vendedor debido a inasistencia del comprador. El producto vuelve a estar disponible."

        Message.objects.create(
            conversation=conversation,
            sender=request.user,
            content=msg_texto
        )
        _notificar_evento_tracking(conversation, request.user, msg_texto, usar_on_commit=True)

    if usuario_ausente:
        _registrar_auditoria(
            request=request,
            accion='PENALIZACION_INASISTENCIA',
            detalle=(
                f"Inasistencia registrada para revisión manual: {usuario_ausente.username} "
                f"acumula {total_inasistencias} inasistencia(s) (Pedido #{pedido.id}, "
                f"reportado por {request.user.username})."
            ),
            usuario_afectado=usuario_ausente,
            es_sistema=True
        )

    return JsonResponse({'status': 'ok', 'pedido': serializar_pedido(pedido, request.user.id)})


@login_required
@require_POST
def validar_qr_entrega(request, conversation_id):
    """
    Valida exclusivamente mediante escaneo QR presencial cuando AMBOS participantes
    confirmaron llegada física al punto de encuentro, invalida el token (uso único),
    marca el producto como vendido y cierra en cascada los demás chats.
    """
    estado_usr = _usuario_habilitado_operar(request.user, request=request)
    if isinstance(estado_usr, JsonResponse):
        return estado_usr
    if not estado_usr:
        return JsonResponse({'valido': False, 'error': 'Tu cuenta no está habilitada para operar.'}, status=403)

    conversation, _ = _obtener_conversacion_autorizada(request, conversation_id)
    if not conversation:
        return JsonResponse({'valido': False, 'error': 'No tienes acceso a esta conversación.'}, status=403)

    data = _parsear_json_body(request)
    if not data:
        return JsonResponse({'valido': False, 'error': 'Formato JSON inválido.'}, status=400)

    qr_escaneado = str(data.get('qr_token', '')).strip()
    producto_pedido = getattr(conversation, 'producto', None)

    with transaction.atomic():
        prod_lock = None
        if producto_pedido:
            prod_lock = Producto.objects.select_for_update().get(id=producto_pedido.id)
            if prod_lock.vendido or prod_lock.cancelado:
                return JsonResponse({'valido': False, 'error': 'Este producto ya fue cerrado o vendido.'}, status=409)

        pedido = Pedido.objects.select_for_update().filter(
            conversacion=conversation,
            tipo_entrega='presencial',
            estado='en_sitio'
        ).order_by('-id').first()

        if not pedido:
            return JsonResponse({
                'valido': False,
                'error': 'Ambos deben confirmar llegada ("Llegué al punto") antes de escanear el código QR.'
            }, status=409)

        if request.user != pedido.vendedor:
            return JsonResponse({'valido': False, 'error': 'Solo el vendedor puede escanear y validar el código QR.'}, status=403)

        if not (pedido.comprador_en_sitio and pedido.vendedor_en_sitio):
            return JsonResponse({
                'valido': False,
                'error': 'Tanto el comprador como el vendedor deben haber confirmado "Llegué al punto" antes de validar el QR.'
            }, status=400)

        lat_ped, lng_ped = _parsear_coordenadas(pedido.latitud, pedido.longitud)
        if lat_ped is not None and lng_ped is not None:
            if 'latitud' not in data or 'longitud' not in data:
                return JsonResponse({
                    'valido': False,
                    'error': 'Debes mantener activa tu ubicación GPS en el punto de encuentro para validar el QR.'
                }, status=400)

            lat_scan, lng_scan = _parsear_coordenadas(data.get('latitud'), data.get('longitud'))
            if lat_scan is None or lng_scan is None:
                return JsonResponse({'valido': False, 'error': 'Coordenadas GPS inválidas al escanear QR.'}, status=400)

            radio_maximo = _obtener_radio_checkin_pedido(pedido)
            dist_scan = calcular_distancia_metros(lat_ped, lng_ped, lat_scan, lng_scan)
            if not math.isfinite(dist_scan) or dist_scan > radio_maximo:
                dist_txt = f"{int(dist_scan)}m" if math.isfinite(dist_scan) else "fuera de rango"
                return JsonResponse({
                    'valido': False,
                    'error': f'Debes permanecer dentro del punto de encuentro ({dist_txt}, máximo {radio_maximo}m) para validar el QR.'
                }, status=400)

        cache_key = f"qr_intentos_{pedido.id}_{request.user.id}"
        if cache.get(cache_key, 0) >= MAX_INTENTOS_QR:
            return JsonResponse({'valido': False, 'error': 'Demasiados intentos inválidos. Espera 10 minutos.'}, status=429)

        token_esperado = str(pedido.token_qr or '').strip()

        if qr_escaneado and token_esperado and hmac.compare_digest(qr_escaneado, token_esperado):
            cache.delete_many([
                cache_key,
                f"pedido_en_camino_{pedido.id}_{pedido.comprador_id}",
                f"pedido_en_camino_{pedido.id}_{pedido.vendedor_id}",
            ])
            pedido.estado = 'completado'
            pedido.token_qr = None
            pedido.save(update_fields=['estado', 'token_qr', 'fecha_actualizacion'])

            if prod_lock and not prod_lock.vendido:
                prod_lock.marcar_como_vendido()
                _notificar_cierre_cascada_otros_chats(prod_lock, conversation, request.user)

            msg_texto = "✅ ¡Código QR verificado en campus! Entrega presencial confirmada y transacción completada."
            Message.objects.create(
                conversation=conversation,
                sender=request.user,
                content=msg_texto
            )
            _notificar_evento_tracking(conversation, request.user, msg_texto, usar_on_commit=True)

            return JsonResponse({'valido': True, 'pedido': serializar_pedido(pedido, request.user.id)})

        _incrementar_rate_limit(cache_key, MAX_INTENTOS_QR, timeout_segundos=600)

    return JsonResponse({
        'valido': False,
        'error': 'El código QR escaneado no corresponde a este pedido activo.'
    }, status=400)


@login_required
@require_POST
def despachar_pedido_envio(request, conversation_id):
    """Permite al vendedor registrar el código de seguimiento de la encomienda tras acordar envío."""
    estado_usr = _usuario_habilitado_operar(request.user, request=request)
    if isinstance(estado_usr, JsonResponse):
        return estado_usr
    if not estado_usr:
        return JsonResponse({'error': 'Tu cuenta no está habilitada para operar.'}, status=403)

    conversation, _ = _obtener_conversacion_autorizada(request, conversation_id)
    if not conversation:
        return JsonResponse({'error': 'No tienes acceso a esta conversación.'}, status=403)

    data = _parsear_json_body(request)
    if not data:
        return JsonResponse({'error': 'Formato JSON inválido.'}, status=400)

    codigo = _limpiar_texto_invisible(data.get('codigo_seguimiento', ''))[:100]
    if len(codigo) < 4 or not re.match(r'^[A-Za-z0-9\-_./# ]+$', codigo):
        return JsonResponse({'error': 'Ingresa un código de seguimiento válido (mínimo 4 caracteres alfanuméricos).'}, status=400)

    producto_pedido = getattr(conversation, 'producto', None)

    with transaction.atomic():
        if producto_pedido:
            prod_lock = Producto.objects.select_for_update().get(id=producto_pedido.id)
            if prod_lock.vendido or prod_lock.cancelado or not prod_lock.reservado:
                return JsonResponse({'error': 'La reserva de este artículo no se encuentra activa.'}, status=409)

        pedido = Pedido.objects.select_for_update().filter(
            conversacion=conversation,
            tipo_entrega='envio',
            estado='acordado'
        ).order_by('-id').first()
        if not pedido:
            return JsonResponse({'error': 'No hay un envío acordado pendiente de despacho.'}, status=409)

        if request.user != pedido.vendedor:
            return JsonResponse({'error': 'Solo el vendedor puede registrar el código de despacho.'}, status=403)

        pedido.codigo_seguimiento = codigo
        pedido.estado = 'enviado'
        pedido.save(update_fields=['codigo_seguimiento', 'estado', 'fecha_actualizacion'])

        msg_texto = f"🚚 Paquete despachado por {pedido.empresa_envio}. Código de seguimiento: {codigo}"
        Message.objects.create(
            conversation=conversation,
            sender=request.user,
            content=msg_texto
        )
        _notificar_evento_tracking(conversation, request.user, msg_texto, usar_on_commit=True)

    return JsonResponse({'status': 'ok', 'pedido': serializar_pedido(pedido, request.user.id)})


@login_required
@require_POST
def confirmar_recepcion_envio(request, conversation_id):
    """Permite al comprador confirmar recepción del paquete despachado, marca vendido y cierra en cascada."""
    estado_usr = _usuario_habilitado_operar(request.user, request=request)
    if isinstance(estado_usr, JsonResponse):
        return estado_usr
    if not estado_usr:
        return JsonResponse({'error': 'Tu cuenta no está habilitada para operar.'}, status=403)

    conversation, _ = _obtener_conversacion_autorizada(request, conversation_id)
    if not conversation:
        return JsonResponse({'error': 'No tienes acceso a esta conversación.'}, status=403)

    _verificar_expiracion_pedidos(conversacion=conversation)

    producto_pedido = getattr(conversation, 'producto', None)

    with transaction.atomic():
        prod_lock = None
        if producto_pedido:
            prod_lock = Producto.objects.select_for_update().get(id=producto_pedido.id)
            if prod_lock.vendido or prod_lock.cancelado or not prod_lock.reservado:
                return JsonResponse({'error': 'Este artículo ya fue cerrado, vendido o su reserva no está activa.'}, status=409)

        pedido = Pedido.objects.select_for_update().filter(
            conversacion=conversation,
            tipo_entrega='envio',
            estado='enviado'
        ).order_by('-id').first()
        if not pedido:
            return JsonResponse({'error': 'No hay un envío en tránsito para confirmar.'}, status=409)

        if request.user != pedido.comprador:
            return JsonResponse({'error': 'Solo el comprador puede confirmar la recepción del paquete.'}, status=403)

        if not (pedido.codigo_seguimiento or '').strip():
            return JsonResponse({'error': 'El envío aún no registra código de despacho.'}, status=400)

        pedido.estado = 'completado'
        pedido.save(update_fields=['estado', 'fecha_actualizacion'])

        if prod_lock and not prod_lock.vendido:
            prod_lock.marcar_como_vendido()
            _notificar_cierre_cascada_otros_chats(prod_lock, conversation, pedido.vendedor)

        msg_texto = "✅ ¡El comprador confirmó la recepción del paquete! Transacción completada."
        Message.objects.create(
            conversation=conversation,
            sender=request.user,
            content=msg_texto
        )
        _notificar_evento_tracking(conversation, request.user, msg_texto, usar_on_commit=True)

    return JsonResponse({'status': 'ok', 'pedido': serializar_pedido(pedido, request.user.id)})


@login_required
@require_POST
def crear_comentario_valoracion(request, conversation_id):
    """Guarda la calificación (1-5 estrellas) y reseña del comprador tras la entrega exitosa."""
    estado_usr = _usuario_habilitado_operar(request.user, request=request)
    if isinstance(estado_usr, JsonResponse):
        return estado_usr
    if not estado_usr:
        return JsonResponse({'status': 'error', 'message': 'Tu cuenta no está habilitada para valorar.'}, status=403)

    conversation, _ = _obtener_conversacion_autorizada(request, conversation_id)
    if not conversation:
        return JsonResponse({'status': 'error', 'message': 'No tienes acceso a esta conversación.'}, status=403)

    data = _parsear_json_body(request)
    if not data:
        return JsonResponse({'status': 'error', 'message': 'Formato JSON inválido.'}, status=400)

    try:
        valoracion_num = int(data.get('valoracion'))
    except (TypeError, ValueError):
        return JsonResponse({'status': 'error', 'message': 'La valoración debe ser un número entero entre 1 y 5.'}, status=400)

    if not (1 <= valoracion_num <= 5):
        return JsonResponse({'status': 'error', 'message': 'La valoración debe estar entre 1 y 5 estrellas.'}, status=400)

    comentario_texto = _limpiar_texto_invisible(data.get('comentario', ''))[:1000]
    if not comentario_texto:
        comentario_texto = "¡Transacción completada exitosamente!"

    producto = getattr(conversation, 'producto', None)
    if not producto:
        return JsonResponse({'status': 'error', 'message': 'La conversación no posee un producto asociado.'}, status=400)

    estado_mod, motivo_mod = _moderar_y_sancionar_comentario(
        request,
        comentario_texto,
        contexto_origen=f"valoración de chat #{conversation.id} ('{producto.nombre}')"
    )
    if estado_mod == 'ROJA_SUSPENDIDO':
        return JsonResponse({
            'status': 'error',
            'banned': True,
            'message': 'Tu cuenta ha sido suspendida por publicar un comentario ofensivo o de acoso.'
        }, status=403)
    if estado_mod == 'ROJA_STAFF':
        return JsonResponse({
            'status': 'error',
            'message': f'Comentario bloqueado por moderación automática ({motivo_mod}).'
        }, status=400)
    if estado_mod == 'AMARILLA':
        return JsonResponse({
            'status': 'error',
            'message': f'Tu comentario contiene lenguaje inapropiado ({motivo_mod}). Por favor redáctalo con respeto.'
        }, status=400)

    with transaction.atomic():
        pedido = Pedido.objects.select_for_update().filter(
            conversacion=conversation,
            estado='completado'
        ).order_by('-id').first()
        if not pedido:
            return JsonResponse({'status': 'error', 'message': 'No existe un pedido completado en esta conversación.'}, status=400)

        if request.user != pedido.comprador:
            return JsonResponse({'status': 'error', 'message': 'Solo el comprador tiene permiso para valorar la entrega.'}, status=403)

        if Comentario.objects.filter(pedido=pedido, usuario=request.user).exists():
            return JsonResponse({'status': 'error', 'message': 'Ya enviaste una valoración para esta entrega.'}, status=400)

        try:
            nuevo_comentario = Comentario.objects.create(
                producto=producto,
                usuario=request.user,
                pedido=pedido,
                comentario=comentario_texto,
                valoracion=valoracion_num
            )
        except IntegrityError:
            return JsonResponse({'status': 'error', 'message': 'Ya enviaste una valoración para esta entrega.'}, status=400)

    return JsonResponse({
        'status': 'success',
        'message': '¡Gracias por tu valoración!',
        'comentario_id': nuevo_comentario.id
    })
