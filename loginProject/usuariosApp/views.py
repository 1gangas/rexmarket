import hmac
import json
import logging
import math
import uuid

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
from django.db import transaction
from django.db.models import Avg, Count, DurationField, ExpressionWrapper, F, Q, Sum, Max
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse_lazy
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.timezone import now, timedelta
from django.views import View
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.views.generic import CreateView, DetailView
from webpush import send_user_notification

from usuariosApp.forms import ComentarioForm, CustomUserCreationForm, ProductoForm
from usuariosApp.models import (
    AuditoriaAdmin, Comentario, Conversation, Favorito, Message, MessageReport,
    PagoComision, Pedido, Perfil, Producto, Reporte, ReporteComentario,
    Sede, VerificationCode
)
from usuariosApp.moderation import analyze_message
from usuariosApp.transbank_service import (
    confirmar_transaccion_webpay, es_modo_simulacion, iniciar_transaccion_webpay
)

logger = logging.getLogger(__name__)

TIEMPO_EXPIRACION_SOLICITUD_SEGUNDOS = 3600  # 1 hora


# ==============================================================================
# HELPERS DE EXPIRACIÓN, RESERVA Y CASCADA DE CONCURRENCIA
# ==============================================================================

def _verificar_expiracion_pedidos(producto=None, conversacion=None):
    """
    Caduca automáticamente solicitudes en estado 'solicitado' que superen 1 hora
    sin respuesta y notifica a los chats afectados.
    """
    limite = timezone.now() - timedelta(seconds=TIEMPO_EXPIRACION_SOLICITUD_SEGUNDOS)
    qs = Pedido.objects.filter(
        estado='solicitado',
        fecha_creacion__lte=limite
    ).select_related('conversacion__producto', 'vendedor', 'comprador')

    if conversacion is not None:
        qs = qs.filter(conversacion=conversacion)
    elif producto is not None:
        qs = qs.filter(conversacion__producto=producto)

    expirados = list(qs)
    if not expirados:
        return 0

    channel_layer = get_channel_layer()
    for ped in expirados:
        ped.estado = 'expirado'
        ped.save(update_fields=['estado', 'fecha_actualizacion'])

        conv = ped.conversacion
        prod = getattr(conv, 'producto', None)
        if prod and not prod.vendido:
            tiene_acuerdo_activo = Pedido.objects.filter(
                conversacion__producto=prod,
                estado__in=['acordado', 'en_camino', 'en_sitio', 'enviado']
            ).exists()
            if not tiene_acuerdo_activo:
                prod.liberar_reserva()

        if conv:
            msg_texto = "⌛ La propuesta de entrega expiró automáticamente tras 1 hora sin respuesta. El artículo vuelve a estar libre para coordinar."
            Message.objects.create(
                conversation=conv,
                sender=ped.vendedor,
                content=msg_texto
            )
            try:
                async_to_sync(channel_layer.group_send)(
                    f'chat_{conv.id}',
                    {
                        'type': 'chat_update',
                        'sender_id': 0
                    }
                )
            except Exception as e:
                logger.warning(f"Error notificando expiración WS en chat {conv.id}: {e}")

    return len(expirados)


def _cancelar_otras_propuestas_al_reservar(producto, conversacion_acordada, vendedor):
    """
    Al aprobar una entrega y reservar el stock, rechaza solicitudes pendientes en otros
    chats del mismo producto y avisa a esos compradores.
    """
    if not producto:
        return

    otras_convs = Conversation.objects.filter(producto=producto).exclude(id=conversacion_acordada.id)
    channel_layer = get_channel_layer()

    for otra_conv in otras_convs:
        pendientes = Pedido.objects.filter(conversacion=otra_conv, estado='solicitado')
        if pendientes.exists():
            pendientes.update(estado='rechazado', fecha_actualizacion=timezone.now())

        msg_texto = (
            "⏳ Aviso automático: El vendedor acaba de reservar este producto con otro estudiante. "
            "Si esa entrega no se concreta, volverá a quedar disponible."
        )
        Message.objects.create(
            conversation=otra_conv,
            sender=vendedor,
            content=msg_texto
        )

        receptor = otra_conv.participants.exclude(id=vendedor.id).first()
        if receptor:
            try:
                async_to_sync(channel_layer.group_send)(
                    f'notificaciones_{receptor.id}',
                    {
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
                )
            except Exception as e:
                logger.warning(f"Error enviando notificación de reserva a {receptor.id}: {e}")

        try:
            async_to_sync(channel_layer.group_send)(
                f'chat_{otra_conv.id}',
                {
                    'type': 'chat_update',
                    'sender_id': vendedor.id
                }
            )
        except Exception as e:
            logger.warning(f"Error emitiendo chat_update de reserva en {otra_conv.id}: {e}")


def _notificar_liberacion_reserva_otros_chats(producto, conversacion_origen, vendedor):
    """
    Si una reserva se cae (por inasistencia o anulación administrativa), avisa a los
    demás chats abiertos por ese artículo que volvió a estar disponible.
    """
    if not producto or producto.vendido or producto.reservado:
        return

    otras_convs = Conversation.objects.filter(producto=producto)
    if conversacion_origen:
        otras_convs = otras_convs.exclude(id=conversacion_origen.id)

    channel_layer = get_channel_layer()
    for otra_conv in otras_convs:
        msg_texto = "🔔 Aviso automático: Este producto volvió a estar disponible para coordinar compra."
        Message.objects.create(
            conversation=otra_conv,
            sender=vendedor,
            content=msg_texto
        )
        try:
            async_to_sync(channel_layer.group_send)(
                f'chat_{otra_conv.id}',
                {
                    'type': 'chat_update',
                    'sender_id': vendedor.id
                }
            )
        except Exception as e:
            logger.warning(f"Error emitiendo chat_update de liberación en {otra_conv.id}: {e}")


def _notificar_cierre_cascada_otros_chats(producto, conversacion_ganadora, vendedor):
    """
    Cuando un producto se marca como vendido, cierra propuestas pendientes y notifica
    en cascada a todos los demás chats abiertos por ese producto.
    """
    if not producto:
        return

    otras_convs = Conversation.objects.filter(producto=producto)
    if conversacion_ganadora:
        otras_convs = otras_convs.exclude(id=conversacion_ganadora.id)

    channel_layer = get_channel_layer()
    for otra_conv in otras_convs:
        Pedido.objects.filter(
            conversacion=otra_conv,
            estado='solicitado'
        ).update(estado='rechazado', fecha_actualizacion=timezone.now())

        msg_texto = "🔒 Aviso automático: Este artículo ya fue vendido y dejó de estar disponible."
        Message.objects.create(
            conversation=otra_conv,
            sender=vendedor,
            content=msg_texto
        )

        receptor = otra_conv.participants.exclude(id=vendedor.id).first()
        if receptor:
            try:
                async_to_sync(channel_layer.group_send)(
                    f'notificaciones_{receptor.id}',
                    {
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
                )
            except Exception as e:
                logger.warning(f"Error enviando notificación de venta en cascada a {receptor.id}: {e}")

        try:
            async_to_sync(channel_layer.group_send)(
                f'chat_{otra_conv.id}',
                {
                    'type': 'chat_update',
                    'sender_id': vendedor.id
                }
            )
        except Exception as e:
            logger.warning(f"Error emitiendo chat_update de venta en cascada en {otra_conv.id}: {e}")


# ==============================================================================
# AUTENTICACIÓN Y REGISTRO SEGURO
# ==============================================================================

class SignUpView(CreateView):
    form_class = CustomUserCreationForm
    template_name = "registration/signup.html"
    success_url = reverse_lazy("verify_email")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        sedes = list(Sede.objects.filter(activa=True).values('id', 'nombre', 'region', 'comuna'))
        context['sedes_json'] = json.dumps(sedes)
        return context

    def form_valid(self, form):
        user = form.save(commit=False)
        user.is_active = False
        user.save()

        sede_seleccionada = form.cleaned_data.get('sede')
        perfil, _ = Perfil.objects.get_or_create(usuario=user)
        perfil.sede = sede_seleccionada
        if sede_seleccionada:
            perfil.comuna = sede_seleccionada.comuna
        perfil.save()

        verification_code = uuid.uuid4().hex[:6].upper()
        VerificationCode.objects.update_or_create(
            user=user,
            defaults={'code': verification_code, 'is_verified': False}
        )

        self.request.session['pending_user_id'] = user.id

        from_email = getattr(settings, 'DEFAULT_FROM_EMAIL', 'oficialrexmarket@gmail.com')
        try:
            send_mail(
                'Verifica tu correo institucional - RexMarket',
                f'Hola {user.first_name},\n\nTu código de verificación es: {verification_code}\n\nIngresa este código para activar tu cuenta en RexMarket.',
                from_email,
                [user.email],
                fail_silently=True,
            )
        except Exception as e:
            logger.error(f"Error enviando correo de verificación: {e}")

        messages.success(self.request, 'Te hemos enviado un código de verificación a tu correo institucional.')
        return redirect(self.success_url)


class VerifyEmailView(View):
    def get(self, request):
        if 'pending_user_id' not in request.session:
            messages.info(request, 'Ingresa con tu cuenta o regístrate para continuar.')
            return redirect('signup')
        return render(request, 'registration/verify_email.html')

    def post(self, request):
        user_id = request.session.get('pending_user_id')
        if not user_id:
            messages.error(request, 'La sesión de registro ha expirado. Por favor, regístrate nuevamente.')
            return redirect('signup')

        user = get_object_or_404(User, id=user_id)
        entered_code = request.POST.get('verification_code', '').strip().upper()

        verification_record = VerificationCode.objects.filter(user=user).first()
        if verification_record and verification_record.code.upper() == entered_code:
            verification_record.is_verified = True
            verification_record.save()

            user.is_active = True
            user.save()

            if 'pending_user_id' in request.session:
                del request.session['pending_user_id']

            messages.success(request, '¡Tu cuenta ha sido activada con éxito! Ya puedes iniciar sesión.')
            return redirect('login')

        messages.error(request, 'El código ingresado no es válido. Inténtalo de nuevo.')
        return render(request, 'registration/verify_email.html')


def login_register_view(request):
    if request.user.is_authenticated:
        return redirect('home')

    login_form = AuthenticationForm()

    if request.method == "POST":
        rut_ingresado = request.POST.get('username', '').strip()

        if rut_ingresado:
            usuario = User.objects.filter(username__iexact=rut_ingresado).first()
            if usuario and not usuario.is_active:
                messages.error(
                    request,
                    "Tu cuenta se encuentra suspendida o pendiente de verificación. "
                    "Para apelar o resolver dudas, escribe a: oficialrexmarket@gmail.com"
                )
                form_limpio = AuthenticationForm(initial={'username': rut_ingresado})
                return render(request, 'registration/login.html', {
                    'form': form_limpio,
                    'login_form': form_limpio
                })

        login_form = AuthenticationForm(request, data=request.POST)
        if login_form.is_valid():
            user = login_form.get_user()
            login(request, user)
            messages.success(request, f'¡Bienvenido de nuevo, {user.first_name or user.username}!')
            next_url = request.GET.get('next', '')
            if not url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
                next_url = 'home'
            return redirect(next_url)

    return render(request, 'registration/login.html', {
        'form': login_form,
        'login_form': login_form
    })


class ProfileView(LoginRequiredMixin, DetailView):
    model = User
    template_name = 'registration/profile.html'
    context_object_name = 'user'

    def get_object(self):
        return self.request.user

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        usuario = self.request.user
        _verificar_expiracion_pedidos()

        context['mis_productos'] = Producto.objects.filter(
            vendedor=usuario
        ).select_related('sede').order_by('-id')

        mis_compras = Pedido.objects.filter(
            comprador=usuario
        ).select_related('conversacion__producto', 'vendedor').order_by('-id')

        mis_ventas = Pedido.objects.filter(
            vendedor=usuario
        ).select_related('conversacion__producto', 'comprador').order_by('-id')

        estados_en_curso = ['solicitado', 'acordado', 'en_camino', 'en_sitio', 'enviado']
        pedidos_activos_count = (
            mis_compras.filter(estado__in=estados_en_curso).count()
            + mis_ventas.filter(estado__in=estados_en_curso).count()
        )

        context['mis_compras'] = mis_compras
        context['mis_ventas'] = mis_ventas
        context['pedidos_activos_count'] = pedidos_activos_count
        return context


class DeleteAccountView(LoginRequiredMixin, View):
    def post(self, request, *args, **kwargs):
        user = request.user
        logout(request)
        user.delete()
        messages.success(request, 'Tu cuenta y datos asociados han sido eliminados correctamente.')
        return redirect('home')


# ==============================================================================
# PRODUCTOS, CATÁLOGO Y PAGOS TRANSBANK (2%)
# ==============================================================================

def lista_productos(request):
    _verificar_expiracion_pedidos()

    query = request.GET.get('q', '').strip()
    categoria_seleccionada = request.GET.get('categoria', '').strip()
    ordenar_por = request.GET.get('ordenar_por', '').strip()
    sede_seleccionada = request.GET.get('sede', '').strip()

    hace_una_semana = now() - timedelta(days=7)

    productos = Producto.objects.filter(
        activo=True,
        comision_pagada=True
    ).filter(
        Q(vendido=False) | Q(vendido=True, fecha_vendido__gte=hace_una_semana)
    ).annotate(
        valoracion_promedio=Avg('comentarios__valoracion')
    ).select_related('vendedor', 'sede').prefetch_related('favoritos')

    if sede_seleccionada:
        productos = productos.filter(sede_id=sede_seleccionada)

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
    elif ordenar_por == 'precio_asc':
        productos = sorted(productos, key=lambda p: (p.vendido, p.reservado, p.precio_numerico))
    elif ordenar_por == 'precio_desc':
        productos = sorted(productos, key=lambda p: (p.vendido, p.reservado, -p.precio_numerico))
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
        favoritos_ids = set(request.user.favoritos.values_list('producto_id', flat=True))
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
        vendido=False,
        reservado=False,
        destacado_hasta__gte=now(),
        tipo_destacado=7
    ).select_related('sede').order_by('-destacado_hasta')[:6]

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


@login_required
def publicar_producto(request):
    perfil_usuario = getattr(request.user, 'perfil', None)
    initial_data = {}
    if perfil_usuario and perfil_usuario.sede:
        initial_data['sede'] = perfil_usuario.sede

    if request.method == "POST":
        form = ProductoForm(request.POST, request.FILES)
        if form.is_valid():
            producto = form.save(commit=False)
            producto.vendedor = request.user
            producto.activo = False
            producto.comision_pagada = False
            producto.save()

            monto_producto = producto.precio_numerico
            monto_comision = max(10, round(monto_producto * 0.02))
            buy_order = f"RXM-{producto.id}-{uuid.uuid4().hex[:8].upper()}"

            pago = PagoComision.objects.create(
                producto=producto,
                vendedor=request.user,
                monto_producto=monto_producto,
                monto_comision=monto_comision,
                buy_order=buy_order,
                estado='pendiente'
            )

            url_webpay, token_ws = iniciar_transaccion_webpay(request, pago)
            pago.token_ws = token_ws
            pago.save()

            return redirect(url_webpay)
    else:
        form = ProductoForm(initial=initial_data)

    return render(request, 'publicar_producto.html', {'form': form})


@login_required
def reintentar_pago_comision(request, producto_id):
    """Permite al vendedor retomar el pago de comisión del 2% de un producto pendiente."""
    producto = get_object_or_404(Producto, id=producto_id, vendedor=request.user)

    if producto.comision_pagada:
        messages.info(request, 'La comisión de este producto ya fue pagada.')
        return redirect('detalle_producto', producto_id=producto.id)

    monto_producto = producto.precio_numerico
    monto_comision = max(10, round(monto_producto * 0.02))
    buy_order = f"RXM-{producto.id}-{uuid.uuid4().hex[:8].upper()}"

    pago, _ = PagoComision.objects.update_or_create(
        producto=producto,
        defaults={
            'vendedor': request.user,
            'monto_producto': monto_producto,
            'monto_comision': monto_comision,
            'buy_order': buy_order,
            'estado': 'pendiente',
        }
    )

    url_webpay, token_ws = iniciar_transaccion_webpay(request, pago)
    pago.token_ws = token_ws
    pago.save()

    return redirect(url_webpay)


@login_required
def simulador_webpay(request, token_ws):
    """Pantalla que simula Webpay Plus hasta conectar las credenciales reales."""
    pago = get_object_or_404(PagoComision, token_ws=token_ws, vendedor=request.user)
    return render(request, 'checkout_transbank.html', {'pago': pago})


@csrf_exempt
def retorno_pago_comision(request):
    """Callback único tanto para el simulador como para Webpay Plus real."""
    if es_modo_simulacion() and request.method != 'POST':
        messages.error(request, 'Solicitud inválida en modo simulación.')
        return redirect('publicar_producto')

    token_ws = request.POST.get('token_ws') or request.GET.get('token_ws')
    resultado_simulado = request.POST.get('resultado_simulado', 'rechazado')

    if not token_ws:
        messages.error(request, 'La transacción en Webpay fue cancelada.')
        return redirect('profile')

    pago = get_object_or_404(PagoComision, token_ws=token_ws)

    if pago.estado == 'pagado':
        messages.info(request, 'Esta publicación ya se encuentra pagada y activa.')
        return redirect('detalle_producto', producto_id=pago.producto.id)

    resultado = confirmar_transaccion_webpay(token_ws, resultado_simulado=resultado_simulado)

    if resultado['aprobado']:
        pago.estado = 'pagado'
        pago.fecha_pago = now()
        pago.save()

        producto = pago.producto
        producto.comision_pagada = True
        producto.activo = True
        producto.save()

        messages.success(
            request,
            f'¡Pago de comisión (${pago.monto_comision}) aprobado por Webpay! Tu producto "{producto.nombre}" ya está publicado.'
        )
        return redirect('detalle_producto', producto_id=producto.id)

    pago.estado = 'rechazado'
    pago.save()
    messages.error(request, f'El pago en Webpay fue rechazado ({resultado["detalle"]}). Puedes reintentarlo desde tu perfil.')
    return redirect('profile')


@login_required
@require_POST
def marcar_producto_vendido(request, producto_id):
    """Permite al vendedor marcar su producto como vendido y notifica en cascada a los demás chats."""
    producto = get_object_or_404(Producto, id=producto_id, vendedor=request.user)
    if not producto.vendido:
        producto.marcar_como_vendido()
        _notificar_cierre_cascada_otros_chats(producto, None, request.user)
        messages.success(
            request,
            f'¡Felicidades! Marcaste "{producto.nombre}" como vendido. Seguirá visible como Vendido durante 7 días.'
        )
    return redirect('detalle_producto', producto_id=producto.id)


@login_required
def estadisticas_admin(request):
    """Dashboard de analítica de ventas, tiempos de rotación y comisiones Transbank."""
    if not request.user.is_staff and not request.user.is_superuser:
        raise PermissionDenied

    sede_id = request.GET.get('sede', '').strip()
    productos_qs = Producto.objects.filter(comision_pagada=True)
    pagos_qs = PagoComision.objects.filter(estado='pagado')

    if sede_id:
        productos_qs = productos_qs.filter(sede_id=sede_id)
        pagos_qs = pagos_qs.filter(producto__sede_id=sede_id)

    total_publicados = productos_qs.count()
    total_activos = productos_qs.filter(activo=True, vendido=False).count()
    total_vendidos = productos_qs.filter(vendido=True).count()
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

    ranking_sedes = Sede.objects.filter(activa=True).annotate(
        publicados=Count('productos', filter=Q(productos__comision_pagada=True)),
        vendidos=Count('productos', filter=Q(productos__comision_pagada=True, productos__vendido=True)),
        recaudado=Sum('productos__pago_comision__monto_comision', filter=Q(productos__pago_comision__estado='pagado'))
    ).filter(publicados__gt=0).order_by('-vendidos', '-publicados')

    top_categorias = productos_qs.filter(vendido=True).values('categoria').annotate(
        total=Count('id')
    ).order_by('-total')[:6]

    ultimas_comisiones = pagos_qs.select_related('producto__sede', 'vendedor').order_by('-fecha_pago')[:10]
    sedes_activas = Sede.objects.filter(activa=True)

    return render(request, 'reportes/estadisticas_admin.html', {
        'sedes_activas': sedes_activas,
        'sede_seleccionada': sede_id,
        'total_publicados': total_publicados,
        'total_activos': total_activos,
        'total_vendidos': total_vendidos,
        'tasa_conversion': tasa_conversion,
        'tiempo_promedio_texto': tiempo_promedio_texto,
        'total_comisiones': total_comisiones,
        'volumen_transado': volumen_transado,
        'ranking_sedes': ranking_sedes,
        'top_categorias': top_categorias,
        'ultimas_comisiones': ultimas_comisiones,
    })


@login_required
def editar_producto(request, pk):
    producto = get_object_or_404(Producto, pk=pk)

    if producto.vendedor != request.user and not request.user.is_superuser:
        messages.error(request, 'No tienes permiso para editar este producto.')
        return redirect('home')

    if producto.vendido and not request.user.is_superuser:
        messages.error(request, 'No puedes editar un producto que ya fue marcado como vendido.')
        return redirect('detalle_producto', producto_id=producto.id)

    precio_original = producto.precio

    if request.method == "POST":
        form = ProductoForm(request.POST, request.FILES, instance=producto)
        if 'precio' in form.fields:
            form.fields['precio'].disabled = True
        if form.is_valid():
            producto_editado = form.save(commit=False)
            producto_editado.precio = precio_original
            producto_editado.save()
            messages.success(request, f'¡El producto "{producto.nombre}" ha sido actualizado!')
            return redirect('detalle_producto', producto_id=producto.id)
    else:
        form = ProductoForm(instance=producto)
        if 'precio' in form.fields:
            form.fields['precio'].disabled = True
            form.fields['precio'].help_text = 'El precio no puede modificarse después de publicar el producto.'

    return render(request, 'editar_producto.html', {'form': form, 'producto': producto})


@login_required
def eliminar_producto(request, pk):
    producto = get_object_or_404(Producto, pk=pk)

    if producto.vendedor != request.user and not request.user.is_superuser:
        messages.error(request, 'No tienes permiso para eliminar este producto.')
        return redirect('home')

    if request.method == "POST":
        producto.activo = False
        producto.reservado = False
        producto.save()
        messages.success(request, f'El producto "{producto.nombre}" ha sido eliminado exitosamente.')

    return redirect('home')


def detalle_producto(request, producto_id):
    vendedor_attr = 'vendedor' if hasattr(Producto, 'vendedor') else 'usuario'
    base_producto = get_object_or_404(Producto, id=producto_id)
    _verificar_expiracion_pedidos(producto=base_producto)

    filter_kwargs = {f'producto__{vendedor_attr}': getattr(base_producto, vendedor_attr)}

    producto = get_object_or_404(
        Producto.objects.select_related(vendedor_attr, 'sede').annotate(
            valoracion_promedio=Avg('comentarios__valoracion')
        ),
        id=producto_id
    )

    vendedor_usuario = getattr(producto, vendedor_attr)

    reputacion = Comentario.objects.filter(
        **filter_kwargs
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
            estado__in=['acordado', 'en_camino', 'en_sitio', 'enviado']
        ).select_related('conversacion').first()
        if pedido_reserva:
            es_comprador_con_reserva = True
            conversacion_reserva = pedido_reserva.conversacion

    if request.method == 'POST' and 'comentario' in request.POST:
        if not request.user.is_authenticated:
            messages.error(request, "Debes iniciar sesión para publicar un comentario.")
            return redirect('login')

        form_comentario = ComentarioForm(request.POST)
        if form_comentario.is_valid():
            comentario = form_comentario.save(commit=False)
            comentario.usuario = request.user
            comentario.producto = producto
            comentario.save()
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
def destacar_producto(request, producto_id):
    producto = get_object_or_404(Producto, id=producto_id, vendedor=request.user)

    if request.method == 'POST':
        duracion = request.POST.get('duracion')
        precios = {'1': 490, '3': 1490, '7': 2990}

        if duracion in precios:
            dias = int(duracion)
            producto.destacado_hasta = now() + timedelta(days=dias)
            producto.tipo_destacado = dias
            producto.save()
            messages.success(request, f'¡Excelente! Tu producto "{producto.nombre}" estará destacado por {dias} días.')
        else:
            messages.error(request, 'La duración seleccionada no es válida.')

        return redirect('detalle_producto', producto_id=producto.id)

    return render(request, 'destacar.html', {'producto': producto})


@login_required
def toggle_favorito(request):
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            producto_id = data.get('producto_id')
            producto = Producto.objects.get(id=producto_id, activo=True)
            favorito, created = Favorito.objects.get_or_create(usuario=request.user, producto=producto)

            if not created:
                favorito.delete()
                return JsonResponse({'success': True, 'action': 'removed'})

            return JsonResponse({'success': True, 'action': 'added'})
        except Producto.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Producto no encontrado.'}, status=404)
        except Exception as e:
            return JsonResponse({'success': False, 'error': str(e)}, status=400)

    return JsonResponse({'success': False, 'error': 'Método no permitido.'}, status=405)


@login_required
def eliminar_comentario(request, comentario_id):
    comentario = get_object_or_404(Comentario, id=comentario_id)
    producto_id = comentario.producto.id

    if comentario.usuario != request.user and not request.user.is_superuser:
        messages.error(request, "No tienes permiso para eliminar este comentario.")
        return redirect('detalle_producto', producto_id=producto_id)

    if request.method == 'POST':
        comentario.delete()
        messages.success(request, "Comentario eliminado exitosamente.")

    return redirect('detalle_producto', producto_id=producto_id)


# ==============================================================================
# MENSAJERÍA Y CHAT EN TIEMPO REAL
# ==============================================================================

def calcular_distancia_metros(lat1, lon1, lat2, lon2):
    """Calcula la distancia en metros entre dos coordenadas GPS usando Haversine."""
    r = 6371000
    phi1 = math.radians(float(lat1))
    phi2 = math.radians(float(lat2))
    dphi = math.radians(float(lat2) - float(lat1))
    dlambda = math.radians(float(lon2) - float(lon1))
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _obtener_conversacion_autorizada(request, conversation_id, permitir_admin=False):
    conversation = get_object_or_404(Conversation, id=conversation_id)
    es_participante = conversation.participants.filter(id=request.user.id).exists()
    if es_participante:
        return conversation, False
    if permitir_admin and (request.user.is_staff or request.user.is_superuser):
        return conversation, True
    return None, False


def _notificar_evento_tracking(conversation, emisor, texto_mensaje):
    """Emite notificación en tiempo real (WebSocket + WebPush) al receptor en hitos de entrega."""
    receptor = conversation.participants.exclude(id=emisor.id).first()
    channel_layer = get_channel_layer()

    if receptor:
        nombre_emisor = emisor.first_name or emisor.username
        async_to_sync(channel_layer.group_send)(
            f'notificaciones_{receptor.id}',
            {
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
        )
        try:
            payload = {
                'head': f'🚚 Seguimiento RexMarket - {nombre_emisor}',
                'body': texto_mensaje,
                'url': f'/conversations/{conversation.id}/'
            }
            send_user_notification(user=receptor, payload=payload, ttl=1000)
        except Exception as e:
            logger.warning(f"Error enviando Push de tracking: {e}")

    async_to_sync(channel_layer.group_send)(
        f'chat_{conversation.id}',
        {
            'type': 'chat_update',
            'sender_id': emisor.id
        }
    )


@login_required
def inbox_redirect(request):
    return redirect('conversations_list')


@login_required
def conversations_list(request):
    conversations = (
        Conversation.objects.filter(participants=request.user)
        .exclude(hidden_by=request.user)
        .select_related('producto', 'producto__vendedor')
        .prefetch_related('participants', 'messages__sender')
        .annotate(ultima_actividad=Max('messages__timestamp'))
        .order_by(F('ultima_actividad').desc(nulls_last=True), '-created_at')
        .distinct()
    )

    chat_items = []
    for conversation in conversations:
        other_participant = conversation.participants.exclude(id=request.user.id).first()
        if other_participant:
            unread_count = (
                conversation.messages.filter(is_read=False)
                .exclude(sender=request.user)
                .count()
            )
            chat_items.append({
                'conversation': conversation,
                'contact': other_participant,
                'producto': conversation.producto,
                'unread_count': unread_count,
                'last_message': conversation.messages.last(),
            })

    return render(request, 'mensajeria/conversations_list.html', {
        'chat_items': chat_items,
    })


@login_required
def start_conversation(request, recipient_id):
    if recipient_id == request.user.id:
        messages.info(request, "No puedes iniciar una conversación contigo mismo.")
        return redirect('conversations_list')

    recipient = get_object_or_404(User, id=recipient_id)
    producto_id = request.GET.get('producto_id')
    producto = Producto.objects.filter(id=producto_id).first() if producto_id else None

    if producto:
        _verificar_expiracion_pedidos(producto=producto)

    qs = Conversation.objects.filter(participants=request.user).filter(participants=recipient)
    if producto:
        conversation = qs.filter(producto=producto).first()
    else:
        conversation = (
            qs.filter(Q(producto__isnull=True) | Q(producto__vendido=False))
            .order_by('-id')
            .first()
            or qs.order_by('-id').first()
        )

    if not conversation:
        if producto and (producto.vendido or producto.reservado):
            estado_txt = "vendido" if producto.vendido else "reservado por otro estudiante"
            messages.warning(request, f"Este producto ya se encuentra {estado_txt}.")
            return redirect('detalle_producto', producto_id=producto.id)
        conversation = Conversation.objects.create(producto=producto)
        conversation.participants.add(request.user, recipient)
    elif producto and not conversation.producto:
        conversation.producto = producto
        conversation.save()

    conversation.hidden_by.remove(request.user)
    return redirect('conversation_detail', conversation_id=conversation.id)


@login_required
def conversation_detail(request, conversation_id):
    conversation, es_auditoria_admin = _obtener_conversacion_autorizada(
        request, conversation_id, permitir_admin=True
    )
    if not conversation:
        messages.error(request, "No tienes acceso a esta conversación.")
        return redirect('conversations_list')

    _verificar_expiracion_pedidos(conversacion=conversation)

    participantes = list(conversation.participants.all())
    producto = conversation.producto

    if es_auditoria_admin:
        vendedor = producto.vendedor if producto else (participantes[0] if participantes else None)
        comprador = next((u for u in participantes if u != vendedor), participantes[-1] if participantes else None)
        other_participant = comprador or vendedor
    else:
        other_participant = conversation.participants.exclude(id=request.user.id).first()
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
    conversation, es_auditoria_admin = _obtener_conversacion_autorizada(
        request, conversation_id, permitir_admin=True
    )
    if not conversation:
        return JsonResponse({'error': 'No autorizado.'}, status=403)

    _verificar_expiracion_pedidos(conversacion=conversation)

    messages_qs = Message.objects.filter(
        conversation_id=conversation_id
    ).select_related('sender').order_by('timestamp')

    if not es_auditoria_admin:
        unread = messages_qs.exclude(sender=request.user).filter(is_read=False)
        if unread.exists():
            unread.update(is_read=True)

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

    pedido = Pedido.objects.filter(conversacion=conversation).last()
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
def send_message(request, conversation_id):
    if request.method != 'POST':
        return JsonResponse({'error': 'Método no permitido.'}, status=405)

    conversation, _ = _obtener_conversacion_autorizada(request, conversation_id)
    if not conversation:
        return JsonResponse({'error': 'No tienes permiso en esta conversación.'}, status=403)

    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'JSON inválido.'}, status=400)

    content = data.get('content', '').strip()
    if not content:
        return JsonResponse({'error': 'El mensaje no puede estar vacío.'}, status=400)

    analysis = analyze_message(content)
    is_red = analysis.get('is_red', False)
    is_yellow = analysis.get('is_yellow', False)
    reason = analysis.get('reason', 'Moderación automática')

    admin_user = User.objects.filter(is_superuser=True).first() or request.user

    if is_red:
        message_draft = Message.objects.create(
            sender=request.user,
            content=content,
            conversation=conversation
        )
        MessageReport.objects.create(
            message=message_draft,
            reporter=admin_user,
            reason=f"🔴 [IA ROJA]: {reason}",
            tipo_alerta='ROJA',
            resolved=False
        )

        channel_layer = get_channel_layer()
        async_to_sync(channel_layer.group_send)(
            f"notificaciones_{request.user.id}",
            {
                "type": "send_notification",
                "data": {
                    "type": "user_banned",
                    "message": "Tu cuenta ha sido suspendida por incumplir las normas de la comunidad."
                }
            }
        )

        request.user.is_active = False
        request.user.save()
        logout(request)

        return JsonResponse({
            'banned': True,
            'message': 'Tu cuenta ha sido suspendida por violar las normas de convivencia.'
        }, status=403)

    message = Message.objects.create(
        sender=request.user,
        content=content,
        conversation=conversation
    )

    conversation.hidden_by.clear()

    receptor = conversation.participants.exclude(id=request.user.id).first()
    channel_layer = get_channel_layer()

    if receptor:
        async_to_sync(channel_layer.group_send)(
            f'notificaciones_{receptor.id}',
            {
                'type': 'send_notification',
                'data': {
                    'type': 'nueva_notificacion',
                    'latest_message': {
                        'id': message.id,
                        'sender': request.user.first_name or request.user.username,
                        'content': message.content,
                        'conversation_id': conversation.id
                    }
                }
            }
        )

        try:
            nombre_emisor = request.user.first_name or request.user.username
            payload = {
                'head': f'💬 {nombre_emisor} en RexMarket',
                'body': message.content,
                'url': f'/conversations/{conversation.id}/'
            }
            send_user_notification(user=receptor, payload=payload, ttl=1000)
        except Exception as e:
            logger.warning(f"Error enviando notificación Push en vista: {e}")

    async_to_sync(channel_layer.group_send)(
        f'chat_{conversation.id}',
        {
            'type': 'chat_update',
            'sender_id': request.user.id
        }
    )

    if is_yellow:
        MessageReport.objects.create(
            message=message,
            reporter=admin_user,
            reason=f"🟡 [IA AMARILLA]: {reason}",
            tipo_alerta='AMARILLA',
            resolved=False
        )

    return JsonResponse({'message': 'Mensaje enviado correctamente.'})


@login_required
def ocultar_conversacion(request, conversation_id):
    if request.method == 'POST':
        conversation, _ = _obtener_conversacion_autorizada(request, conversation_id)
        if conversation:
            conversation.hidden_by.add(request.user)
            messages.success(request, 'Conversación archivada/ocultada.')
    return redirect('conversations_list')


@login_required
def report_message(request, message_id):
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            reason = data.get('reason', 'Sin motivo especificado').strip()
            message = get_object_or_404(Message, id=message_id)

            if not message.conversation.participants.filter(id=request.user.id).exists():
                return JsonResponse({'error': 'No tienes acceso a este mensaje.'}, status=403)

            if MessageReport.objects.filter(message=message, reporter=request.user).exists():
                return JsonResponse({'error': 'Ya reportaste este mensaje anteriormente.'}, status=400)

            MessageReport.objects.create(
                message=message,
                reporter=request.user,
                reason=reason,
                tipo_alerta='AMARILLA'
            )
            return JsonResponse({'status': 'Denuncia enviada al equipo de administración exitosamente.'})
        except Exception as e:
            return JsonResponse({'error': str(e)}, status=400)

    return JsonResponse({'error': 'Método no permitido.'}, status=405)


@login_required
def contar_mensajes_no_leidos(request):
    mensajes_no_leidos = Message.objects.filter(
        conversation__participants=request.user,
        is_read=False
    ).exclude(sender=request.user)

    cantidad = mensajes_no_leidos.count()
    data = {'unread_count': cantidad}

    if cantidad > 0:
        ultimo = mensajes_no_leidos.order_by('-timestamp').first()
        if ultimo:
            data['latest_message'] = {
                'id': ultimo.id,
                'sender': ultimo.sender.first_name or ultimo.sender.username,
                'content': ultimo.content[:40] + ('...' if len(ultimo.content) > 40 else ''),
                'conversation_id': ultimo.conversation.id
            }

    return JsonResponse(data)


# ==============================================================================
# REPORTES Y ADMINISTRACIÓN
# ==============================================================================

def _notificar_admin_reporte(categoria, reporte_data):
    """Envía en tiempo real nuevos reportes al panel de administración vía Channels."""
    try:
        channel_layer = get_channel_layer()
        async_to_sync(channel_layer.group_send)(
            "admin_reportes",
            {
                "type": "nuevo_reporte",
                "categoria": categoria,
                "reporte_data": reporte_data,
            }
        )
    except Exception as e:
        logger.warning(f"No se pudo emitir notificación WebSocket de reporte ({categoria}): {e}")


def _notificar_admin_reporte_cerrado(categoria, reporte_id):
    """Notifica a los administradores conectados que un reporte fue resuelto o eliminado."""
    try:
        channel_layer = get_channel_layer()
        async_to_sync(channel_layer.group_send)(
            "admin_reportes",
            {
                "type": "reporte_resuelto",
                "categoria": categoria,
                "reporte_id": reporte_id,
            }
        )
    except Exception as e:
        logger.warning(f"No se pudo emitir cierre de reporte ({categoria}): {e}")


@login_required
def reportar_producto(request, producto_id):
    if request.method == 'POST':
        producto = get_object_or_404(Producto.objects.select_related('vendedor', 'sede'), id=producto_id)
        motivo = request.POST.get('motivo', '').strip()

        if len(motivo) < 5:
            return JsonResponse({
                'success': False,
                'message': 'El motivo del reporte debe tener al menos 5 caracteres.'
            }, status=400)

        if Reporte.objects.filter(producto=producto, usuario=request.user).exists():
            return JsonResponse({
                'success': False,
                'message': 'Ya enviaste un reporte para este producto.'
            }, status=400)

        reporte = Reporte.objects.create(
            producto=producto,
            usuario=request.user,
            motivo=motivo
        )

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

    return JsonResponse({'success': False, 'message': 'Método no permitido.'}, status=405)


@login_required
def lista_reportes(request):
    if not request.user.is_staff and not request.user.is_superuser:
        raise PermissionDenied

    reportes = Reporte.objects.select_related('producto__vendedor', 'usuario').all().order_by('-fecha_reporte')
    return render(request, 'reportes/lista_reportes.html', {'reportes': reportes})


@login_required
def eliminar_reporte(request, reporte_id):
    if not request.user.is_staff and not request.user.is_superuser:
        raise PermissionDenied

    if request.method == 'POST':
        reporte = get_object_or_404(Reporte, id=reporte_id)
        rep_id = reporte.id
        reporte.delete()
        _notificar_admin_reporte_cerrado('PRODUCTO', rep_id)
        messages.success(request, 'El reporte ha sido eliminado correctamente.')

    return redirect('lista_reportes')


@login_required
def reportar_comentario(request, comentario_id):
    if request.method == 'POST':
        motivo = request.POST.get('motivo', '').strip()
        if not motivo or len(motivo) < 5:
            return JsonResponse({
                'success': False,
                'message': 'El motivo debe tener al menos 5 caracteres.'
            }, status=400)

        comentario = get_object_or_404(Comentario.objects.select_related('producto', 'usuario'), id=comentario_id)
        if ReporteComentario.objects.filter(comentario=comentario, usuario=request.user).exists():
            return JsonResponse({
                'success': False,
                'message': 'Ya reportaste este comentario anteriormente.'
            }, status=400)

        reporte = ReporteComentario.objects.create(
            comentario=comentario,
            usuario=request.user,
            motivo=motivo
        )

        fecha_local = timezone.localtime(reporte.fecha_creacion)
        _notificar_admin_reporte('COMENTARIO', {
            'id': reporte.id,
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

    return JsonResponse({'success': False, 'message': 'Método no permitido.'}, status=405)


@login_required
def listar_reportes_comentarios(request):
    if not request.user.is_staff and not request.user.is_superuser:
        raise PermissionDenied

    reportes_comentarios = ReporteComentario.objects.select_related(
        'comentario__producto', 'usuario'
    ).all().order_by('-fecha_creacion')

    return render(request, 'reportes/reportes_cometario.html', {
        'reportes_comentarios': reportes_comentarios
    })


@login_required
def eliminar_reporte_comentario(request, reporte_id):
    if not request.user.is_staff and not request.user.is_superuser:
        raise PermissionDenied

    if request.method == 'POST':
        reporte = get_object_or_404(ReporteComentario, id=reporte_id)
        rep_id = reporte.id
        reporte.delete()
        _notificar_admin_reporte_cerrado('COMENTARIO', rep_id)
        messages.success(request, 'El reporte sobre el comentario ha sido eliminado.')

    return redirect('reportes_comentarios')


@login_required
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
def resolver_reporte_mensaje(request, reporte_id):
    if not request.user.is_staff and not request.user.is_superuser:
        raise PermissionDenied

    if request.method == 'POST':
        reporte = get_object_or_404(MessageReport, id=reporte_id)
        reporte.resolved = True
        reporte.save()
        messages.success(request, 'El reporte ha sido marcado como resuelto.')

    return redirect('lista_reportes_mensajes')


@login_required
def eliminar_reporte_mensaje(request, reporte_id):
    if not request.user.is_staff and not request.user.is_superuser:
        raise PermissionDenied

    if request.method == 'POST':
        reporte = get_object_or_404(MessageReport, id=reporte_id)
        reporte.delete()
        messages.success(request, 'El reporte ha sido eliminado definitivamente.')

    return redirect('lista_reportes_mensajes')


@login_required
def gestion_usuarios(request):
    if not request.user.is_superuser:
        raise PermissionDenied

    usuarios_activos = User.objects.filter(is_active=True).exclude(id=request.user.id).select_related('perfil').order_by('-date_joined')
    usuarios_baneados = User.objects.filter(is_active=False).select_related('perfil').order_by('-date_joined')

    return render(request, 'reportes/gestion_usuarios.html', {
        'usuarios_activos': usuarios_activos,
        'usuarios_baneados': usuarios_baneados
    })


@login_required
def ver_perfil_admin(request, user_id):
    """Vista de alta seguridad: solo el superusuario puede consultar perfiles ajenos."""
    if not request.user.is_superuser:
        raise PermissionDenied

    usuario_target = get_object_or_404(User, id=user_id)
    perfil, _ = Perfil.objects.get_or_create(usuario=usuario_target)
    productos_usuario = Producto.objects.filter(vendedor=usuario_target).order_by('-id')

    return render(request, 'reportes/ver_perfil_admin.html', {
        'usuario_target': usuario_target,
        'perfil': perfil,
        'productos_usuario': productos_usuario
    })


@login_required
@require_POST
def sumar_advertencia_admin(request, user_id):
    if not request.user.is_superuser:
        raise PermissionDenied

    usuario_target = get_object_or_404(User, id=user_id)
    if usuario_target.id == request.user.id:
        messages.error(request, "No puedes advertirte a ti mismo.")
        return redirect('ver_perfil_admin', user_id=user_id)

    motivo = request.POST.get('motivo', '').strip() or "Incumplimiento de normas de convivencia / operación."
    perfil, _ = Perfil.objects.get_or_create(usuario=usuario_target)
    perfil.agregar_advertencia()

    _registrar_auditoria(
        request,
        accion='ADVERTENCIA_MANUAL',
        detalle=f"Se sumó advertencia a {usuario_target.username} (Total: {perfil.advertencias}/3). Motivo: {motivo}",
        usuario_afectado=usuario_target
    )

    messages.warning(request, f"Se ha registrado una advertencia a {usuario_target.username}. (Total: {perfil.advertencias}/3)")
    return redirect('ver_perfil_admin', user_id=user_id)


@login_required
def cambiar_estado_usuario(request, user_id):
    if not request.user.is_superuser:
        raise PermissionDenied

    if request.method == 'POST':
        usuario = get_object_or_404(User, id=user_id)
        if usuario.id != request.user.id:
            usuario.is_active = not usuario.is_active
            usuario.save()
            estado = "activado" if usuario.is_active else "suspendido/baneado"
            accion_cod = 'REACTIVACION_USUARIO' if usuario.is_active else 'SUSPENSION_USUARIO'
            motivo = request.POST.get('motivo', '').strip() or f"Cambio manual de estado a {estado}."

            _registrar_auditoria(
                request,
                accion=accion_cod,
                detalle=f"Cuenta {usuario.username} ({usuario.email}) marcada como {estado}. Motivo: {motivo}",
                usuario_afectado=usuario
            )
            messages.success(request, f'El usuario {usuario.username} ha sido {estado}.')

    return redirect('gestion_usuarios')


@login_required
def eliminar_usuario_definitivo(request, user_id):
    if not request.user.is_superuser:
        raise PermissionDenied

    if request.method == 'POST':
        usuario = get_object_or_404(User, id=user_id)
        if usuario.id != request.user.id:
            rut_eliminado = usuario.username
            correo_eliminado = usuario.email
            nombre_completo = f"{usuario.first_name} {usuario.last_name}".strip()

            _registrar_auditoria(
                request,
                accion='ELIMINACION_USUARIO',
                detalle=f"Eliminación definitiva de cuenta RUT {rut_eliminado} ({nombre_completo} - {correo_eliminado}).",
                usuario_afectado=None
            )
            usuario.delete()
            messages.success(request, f'El usuario {rut_eliminado} fue eliminado definitivamente.')

    return redirect('gestion_usuarios')


def _obtener_ip_cliente(request):
    x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
    if x_forwarded_for:
        return x_forwarded_for.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR')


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
    except Exception as e:
        logger.error(f"Error registrando auditoría ({accion}): {e}")


@login_required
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

    if sede_id:
        pedidos_qs = pedidos_qs.filter(conversacion__producto__sede_id=sede_id)

    if filtro_estado == 'activos':
        pedidos_qs = pedidos_qs.filter(estado__in=['solicitado', 'acordado', 'en_camino', 'en_sitio', 'enviado'])
    elif filtro_estado == 'completados':
        pedidos_qs = pedidos_qs.filter(estado='completado')
    elif filtro_estado == 'inasistencias':
        pedidos_qs = pedidos_qs.filter(estado='cancelado_inasistencia')
    elif filtro_estado == 'anulados':
        pedidos_qs = pedidos_qs.filter(estado='cancelado_admin')

    base_stats = Pedido.objects.all()
    if sede_id:
        base_stats = base_stats.filter(conversacion__producto__sede_id=sede_id)

    stats = {
        'total': base_stats.count(),
        'activos': base_stats.filter(estado__in=['solicitado', 'acordado', 'en_camino', 'en_sitio', 'enviado']).count(),
        'completados': base_stats.filter(estado='completado').count(),
        'inasistencias': base_stats.filter(estado__in=['cancelado_inasistencia', 'cancelado_admin']).count(),
    }

    sedes_activas = Sede.objects.filter(activa=True)

    return render(request, 'reportes/monitor_pedidos.html', {
        'pedidos': pedidos_qs,
        'stats': stats,
        'sedes_activas': sedes_activas,
        'sede_seleccionada': sede_id,
        'filtro_estado': filtro_estado,
    })


@login_required
@require_POST
def intervenir_pedido_admin(request, pedido_id):
    """Permite al administrador anular un pedido en disputa/conflicto y liberar la reserva."""
    if not request.user.is_staff and not request.user.is_superuser:
        raise PermissionDenied

    pedido = get_object_or_404(Pedido, id=pedido_id)
    motivo = request.POST.get('motivo_resolucion', '').strip()
    sancionar_a = request.POST.get('sancionar_usuario', 'ninguno')

    if len(motivo) < 8:
        messages.error(request, 'Debes ingresar una resolución administrativa de al menos 8 caracteres.')
        return redirect('monitor_pedidos_admin')

    estado_anterior = pedido.get_estado_display()
    pedido.estado = 'cancelado_admin'
    pedido.resolucion_admin = f"[{timezone.localtime():%d/%m/%Y %H:%M}] {request.user.username}: {motivo}"
    pedido.save()

    # Liberación en cascada de la reserva del producto si no ha sido vendido
    producto = pedido.conversacion.producto if pedido.conversacion else None
    if producto and not producto.vendido:
        producto.liberar_reserva()
        _notificar_liberacion_reserva_otros_chats(producto, pedido.conversacion, pedido.vendedor)

    usuario_sancionado = None
    texto_sancion = "Sin advertencia adicional."
    if sancionar_a == 'comprador':
        usuario_sancionado = pedido.comprador
    elif sancionar_a == 'vendedor':
        usuario_sancionado = pedido.vendedor

    if usuario_sancionado:
        perfil_sancionado, _ = Perfil.objects.get_or_create(usuario=usuario_sancionado)
        perfil_sancionado.agregar_advertencia()
        texto_sancion = f"Se sumó +1 advertencia a {usuario_sancionado.username} ({perfil_sancionado.advertencias}/3)."

    producto_nombre = producto.nombre if producto else f"Pedido #{pedido.id}"
    Message.objects.create(
        conversation=pedido.conversacion,
        sender=request.user,
        content=f"🛡️ [Resolución Administrativa]: El pedido fue anulado por administración. Motivo: {motivo}"
    )

    _registrar_auditoria(
        request,
        accion='INTERVENCION_PEDIDO',
        detalle=f"Pedido #{pedido.id} ({producto_nombre}) anulado desde estado '{estado_anterior}'. Motivo: {motivo}. {texto_sancion}",
        usuario_afectado=usuario_sancionado
    )

    messages.success(request, f'Pedido #{pedido.id} anulado, reserva liberada y registrado en auditoría.')
    return redirect('monitor_pedidos_admin')


@login_required
def bitacora_auditoria_admin(request):
    """Bitácora inmutable de intervenciones administrativas para respaldo ante apelaciones."""
    if not request.user.is_superuser:
        raise PermissionDenied

    accion_filtro = request.GET.get('accion', '').strip()
    registros = AuditoriaAdmin.objects.select_related('administrador', 'usuario_afectado').all()

    if accion_filtro:
        registros = registros.filter(accion=accion_filtro)

    return render(request, 'reportes/bitacora_auditoria.html', {
        'registros': registros,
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
        segundos_esperados = int((timezone.now() - pedido.fecha_llegada_sitio).total_seconds())

    segundos_restantes_expiracion = 0
    if pedido.estado == 'solicitado' and pedido.fecha_creacion:
        transcurridos = (timezone.now() - pedido.fecha_creacion).total_seconds()
        segundos_restantes_expiracion = max(0, int(TIEMPO_EXPIRACION_SOLICITUD_SEGUNDOS - transcurridos))

    ya_valorado = Comentario.objects.filter(
        pedido=pedido,
        usuario=pedido.comprador
    ).exists()

    # Solo el comprador recibe el token QR activo para proyectarlo en su pantalla
    es_comprador = (user_id == pedido.comprador.id)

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
        'token_qr': pedido.token_qr if es_comprador else None,
        'comprador_id': pedido.comprador.id,
        'vendedor_id': pedido.vendedor.id,
        'propuesto_por_id': pedido.propuesto_por.id if pedido.propuesto_por else None,
        'quien_llego_primero_id': pedido.quien_llego_primero.id if pedido.quien_llego_primero else None,
        'segundos_esperados': segundos_esperados,
        'segundos_restantes_expiracion': segundos_restantes_expiracion,
        'ya_valorado': ya_valorado,
    }


@login_required
@require_POST
def verificar_expiracion_chat(request, conversation_id):
    """Endpoint ligero para refrescar cuando el contador de 1 hora llega a 0 en el cliente."""
    conversation, _ = _obtener_conversacion_autorizada(request, conversation_id)
    if not conversation:
        return JsonResponse({'error': 'No autorizado.'}, status=403)

    _verificar_expiracion_pedidos(conversacion=conversation)
    pedido = Pedido.objects.filter(conversacion=conversation).last()
    return JsonResponse({
        'status': 'ok',
        'pedido': serializar_pedido(pedido, request.user.id) if pedido else None
    })


@login_required
@require_POST
def crear_punto_entrega(request, conversation_id):
    """Crea propuesta de entrega presencial (con token QR único) o de envío interregional."""
    conversation, _ = _obtener_conversacion_autorizada(request, conversation_id)
    if not conversation:
        return JsonResponse({'error': 'No tienes acceso a esta conversación.'}, status=403)

    producto = getattr(conversation, 'producto', None)
    if not producto:
        return JsonResponse({'error': 'Esta conversación no tiene un producto asociado para coordinar entrega.'}, status=400)

    _verificar_expiracion_pedidos(producto=producto)

    if producto.vendido:
        return JsonResponse({'error': 'Este producto ya fue vendido.'}, status=400)

    if producto.reservado:
        return JsonResponse({'error': 'Este producto ya se encuentra reservado por otro comprador.'}, status=400)

    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Formato JSON inválido.'}, status=400)

    pedido_activo = Pedido.objects.filter(
        conversacion=conversation,
        estado__in=['solicitado', 'acordado', 'en_camino', 'en_sitio', 'enviado']
    ).first()

    if pedido_activo:
        return JsonResponse({'error': 'Ya existe una coordinación de entrega activa.'}, status=400)

    vendedor = producto.vendedor
    comprador = conversation.participants.exclude(id=vendedor.id).first()
    if not comprador:
        return JsonResponse({'error': 'No se pudo identificar al comprador.'}, status=400)

    tipo_entrega = data.get('tipo_entrega', 'presencial')

    if tipo_entrega == 'envio':
        if not producto.acepta_envio:
            return JsonResponse({'error': 'Este producto no acepta envíos a otras regiones.'}, status=400)

        empresa_envio = data.get('empresa_envio', '').strip()
        direccion_envio = data.get('direccion_envio', '').strip()

        if not empresa_envio or not direccion_envio:
            return JsonResponse({'error': 'Debes indicar la empresa de transporte y la dirección o sucursal de destino.'}, status=400)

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
        _notificar_evento_tracking(conversation, request.user, msg_texto)
        return JsonResponse({'status': 'ok', 'pedido': serializar_pedido(pedido, request.user.id)})

    lugar_nombre = data.get('lugar_nombre', '').strip()
    if not lugar_nombre:
        return JsonResponse({'error': 'Debes escribir una referencia del punto de encuentro dentro de la sede.'}, status=400)

    try:
        lat = float(data.get('latitud'))
        lng = float(data.get('longitud'))
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Coordenadas inválidas en el mapa.'}, status=400)

    sede_obj = (
        producto.sede
        or (getattr(vendedor, 'perfil', None).sede if getattr(vendedor, 'perfil', None) else None)
    )
    if sede_obj:
        distancia = calcular_distancia_metros(sede_obj.latitud, sede_obj.longitud, lat, lng)
        if distancia > sede_obj.radio_permitido_metros:
            return JsonResponse({
                'error': f'El punto elegido está a {int(distancia)}m de {sede_obj.nombre}. Debe estar dentro del perímetro de {sede_obj.radio_permitido_metros}m.'
            }, status=400)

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

    msg_texto = f"📍 Propuso punto de encuentro en {sede_obj.nombre if sede_obj else 'Sede'}: {pedido.lugar_nombre} (expira en 1 hora si no hay respuesta)"
    Message.objects.create(
        conversation=conversation,
        sender=request.user,
        content=msg_texto
    )
    _notificar_evento_tracking(conversation, request.user, msg_texto)

    return JsonResponse({'status': 'ok', 'pedido': serializar_pedido(pedido, request.user.id)})


@login_required
@require_POST
def responder_solicitud_punto(request, conversation_id):
    """
    Permite a la contraparte aceptar o rechazar la propuesta de entrega.
    Al aceptar, bloquea atómicamente el stock en estado 'Reservado' y rechaza otras solicitudes.
    """
    conversation, _ = _obtener_conversacion_autorizada(request, conversation_id)
    if not conversation:
        return JsonResponse({'error': 'No tienes acceso a esta conversación.'}, status=403)

    _verificar_expiracion_pedidos(conversacion=conversation)

    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Formato JSON inválido.'}, status=400)

    aceptar = bool(data.get('aceptar', False))
    producto = getattr(conversation, 'producto', None)

    with transaction.atomic():
        pedido = Pedido.objects.select_for_update().filter(
            conversacion=conversation,
            estado='solicitado'
        ).last()

        if not pedido or pedido.propuesto_por == request.user:
            return JsonResponse({'error': 'La solicitud ya expiró o no tienes propuestas pendientes.'}, status=400)

        if aceptar:
            if producto:
                prod_lock = Producto.objects.select_for_update().get(id=producto.id)
                if prod_lock.vendido or prod_lock.reservado:
                    pedido.estado = 'rechazado'
                    pedido.save()
                    return JsonResponse({
                        'error': 'Este producto ya fue reservado o vendido a otro usuario.'
                    }, status=400)

                prod_lock.reservar()

            pedido.estado = 'acordado'
            pedido.save()

            if producto:
                _cancelar_otras_propuestas_al_reservar(producto, conversation, pedido.vendedor)

            msg_texto = f"✅ Aceptó el punto de encuentro en: {pedido.lugar_nombre} (Publicación marcada como Reservada)"
        else:
            pedido.estado = 'rechazado'
            pedido.save()
            msg_texto = "❌ Rechazó la propuesta de entrega."

    Message.objects.create(
        conversation=conversation,
        sender=request.user,
        content=msg_texto
    )
    _notificar_evento_tracking(conversation, request.user, msg_texto)

    return JsonResponse({'status': 'ok', 'pedido': serializar_pedido(pedido, request.user.id)})


@login_required
@require_POST
def actualizar_estado_tracking(request, conversation_id):
    """Actualiza los estados dinámicos (en_camino, en_sitio) bloqueando saltos directos a completado."""
    conversation, _ = _obtener_conversacion_autorizada(request, conversation_id)
    if not conversation:
        return JsonResponse({'error': 'No tienes acceso a esta conversación.'}, status=403)

    pedido = Pedido.objects.filter(conversacion=conversation, tipo_entrega='presencial').last()
    if not pedido or pedido.estado not in ['acordado', 'en_camino', 'en_sitio']:
        return JsonResponse({'error': 'No existe una entrega presencial activa.'}, status=400)

    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Formato JSON inválido.'}, status=400)

    nuevo_estado = data.get('estado')
    transiciones_validas = {
        'acordado': ['en_camino'],
        'en_camino': ['en_sitio'],
        'en_sitio': ['en_sitio'],
    }

    if nuevo_estado not in transiciones_validas.get(pedido.estado, []):
        return JsonResponse({'error': 'Transición de estado no permitida.'}, status=400)

    pedido.estado = nuevo_estado
    if nuevo_estado == 'en_sitio' and not pedido.fecha_llegada_sitio:
        pedido.fecha_llegada_sitio = timezone.now()
        pedido.quien_llego_primero = request.user

    pedido.save()

    estado_textos = {
        'en_camino': '🚶 Voy en camino al punto de encuentro.',
        'en_sitio': '📍 Llegué al punto de encuentro pactado.',
    }
    msg_texto = estado_textos[nuevo_estado]
    Message.objects.create(
        conversation=conversation,
        sender=request.user,
        content=msg_texto
    )
    _notificar_evento_tracking(conversation, request.user, msg_texto)

    return JsonResponse({'status': 'ok', 'pedido': serializar_pedido(pedido, request.user.id)})


@login_required
@require_POST
def reportar_inasistencia(request, conversation_id):
    """Maneja el vencimiento del tiempo de espera, libera la reserva del producto y sanciona reincidencia."""
    conversation, _ = _obtener_conversacion_autorizada(request, conversation_id)
    if not conversation:
        return JsonResponse({'error': 'No tienes acceso a esta conversación.'}, status=403)

    pedido = Pedido.objects.filter(conversacion=conversation, estado='en_sitio').last()
    if not pedido or not pedido.fecha_llegada_sitio:
        return JsonResponse({'error': 'No existe un registro de espera activo.'}, status=400)

    if pedido.quien_llego_primero != request.user:
        return JsonResponse({'error': 'Solo el usuario que llegó primero al punto de encuentro puede realizar esta acción.'}, status=403)

    segundos_esperados = (timezone.now() - pedido.fecha_llegada_sitio).total_seconds()
    if segundos_esperados < 30:
        faltantes = int(30 - segundos_esperados)
        return JsonResponse({'error': f'Debes esperar al menos 30 segundos. Faltan {faltantes} s.'}, status=400)

    usuario_ausente = pedido.vendedor if request.user == pedido.comprador else pedido.comprador
    pedido.estado = 'cancelado_inasistencia'
    pedido.usuario_ausente = usuario_ausente
    pedido.save()

    # Liberar reserva automáticamente para que el producto vuelva a estar disponible
    producto = getattr(conversation, 'producto', None)
    if producto and not producto.vendido:
        producto.liberar_reserva()
        _notificar_liberacion_reserva_otros_chats(producto, conversation, pedido.vendedor)

    perfil_ausente, _ = Perfil.objects.get_or_create(usuario=usuario_ausente)
    perfil_ausente.inasistencias += 1
    perfil_ausente.save()

    penalizado_auto = False
    if perfil_ausente.inasistencias >= 2 and perfil_ausente.inasistencias % 2 == 0:
        perfil_ausente.agregar_advertencia()
        penalizado_auto = True
        _registrar_auditoria(
            request=None,
            accion='PENALIZACION_INASISTENCIA',
            detalle=(
                f"Penalización automática: {usuario_ausente.username} acumuló {perfil_ausente.inasistencias} "
                f"inasistencias confirmadas (Pedido #{pedido.id}). Advertencias actuales: {perfil_ausente.advertencias}/3."
            ),
            usuario_afectado=usuario_ausente,
            es_sistema=True
        )

    if request.user == pedido.comprador:
        if producto and not Comentario.objects.filter(pedido=pedido, usuario=request.user).exists():
            Comentario.objects.create(
                producto=producto,
                usuario=request.user,
                pedido=pedido,
                valoracion=1,
                comentario=f"Transacción fallida por inasistencia: El vendedor ({pedido.vendedor.first_name or pedido.vendedor.username}) no se presentó al punto."
            )
        msg_texto = "⚠️ Transacción cancelada por el comprador debido a inasistencia del vendedor (1★ asignada)."
    else:
        msg_texto = "⚠️ Transacción cancelada por el vendedor debido a inasistencia del comprador. El producto vuelve a estar disponible."

    if penalizado_auto:
        msg_texto += f" El sistema aplicó +1 advertencia automática por reincidencia ({perfil_ausente.advertencias}/3)."

    Message.objects.create(
        conversation=conversation,
        sender=request.user,
        content=msg_texto
    )
    _notificar_evento_tracking(conversation, request.user, msg_texto)

    return JsonResponse({'status': 'ok', 'pedido': serializar_pedido(pedido, request.user.id)})


@login_required
@require_POST
def validar_qr_entrega(request, conversation_id):
    """
    Valida exclusivamente mediante escaneo QR presencial en campus, marca el producto
    como vendido y cierra en cascada los demás chats abiertos por el artículo.
    """
    conversation, _ = _obtener_conversacion_autorizada(request, conversation_id)
    if not conversation:
        return JsonResponse({'error': 'No tienes acceso a esta conversación.'}, status=403)

    pedido = Pedido.objects.filter(
        conversacion=conversation,
        tipo_entrega='presencial',
        estado='en_sitio'
    ).last()
    if not pedido:
        return JsonResponse({
            'valido': False,
            'error': 'Ambos deben confirmar llegada ("Llegué al punto") antes de escanear el código QR.'
        }, status=400)

    if request.user != pedido.vendedor:
        return JsonResponse({'valido': False, 'error': 'Solo el vendedor puede escanear y validar el código QR.'}, status=403)

    cache_key = f"qr_intentos_{pedido.id}_{request.user.id}"
    intentos = cache.get(cache_key, 0)
    if intentos >= 8:
        return JsonResponse({'valido': False, 'error': 'Demasiados intentos inválidos. Espera 10 minutos.'}, status=429)

    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'valido': False, 'error': 'Formato JSON inválido.'}, status=400)

    qr_escaneado = str(data.get('qr_token', '')).strip()
    token_esperado = str(pedido.token_qr or '').strip()

    if qr_escaneado and token_esperado and hmac.compare_digest(qr_escaneado, token_esperado):
        cache.delete(cache_key)
        pedido.estado = 'completado'
        pedido.save()

        producto_pedido = getattr(conversation, 'producto', None)
        if producto_pedido and not producto_pedido.vendido:
            producto_pedido.marcar_como_vendido()
            _notificar_cierre_cascada_otros_chats(producto_pedido, conversation, request.user)

        msg_texto = "✅ ¡Código QR verificado en campus! Entrega presencial confirmada y transacción completada."
        Message.objects.create(
            conversation=conversation,
            sender=request.user,
            content=msg_texto
        )
        _notificar_evento_tracking(conversation, request.user, msg_texto)

        return JsonResponse({'valido': True, 'pedido': serializar_pedido(pedido, request.user.id)})

    cache.set(cache_key, intentos + 1, timeout=600)
    return JsonResponse({
        'valido': False,
        'error': 'El código QR escaneado no corresponde a este pedido activo.'
    }, status=400)


@login_required
@require_POST
def despachar_pedido_envio(request, conversation_id):
    """Permite al vendedor registrar el código de seguimiento de la encomienda."""
    conversation, _ = _obtener_conversacion_autorizada(request, conversation_id)
    if not conversation:
        return JsonResponse({'error': 'No tienes acceso a esta conversación.'}, status=403)

    pedido = Pedido.objects.filter(conversacion=conversation, tipo_entrega='envio', estado='acordado').last()
    if not pedido:
        return JsonResponse({'error': 'No hay un envío acordado pendiente de despacho.'}, status=400)

    if request.user != pedido.vendedor:
        return JsonResponse({'error': 'Solo el vendedor puede registrar el código de despacho.'}, status=403)

    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Formato JSON inválido.'}, status=400)

    codigo = data.get('codigo_seguimiento', '').strip()
    if len(codigo) < 4:
        return JsonResponse({'error': 'Ingresa un código de seguimiento válido.'}, status=400)

    pedido.codigo_seguimiento = codigo
    pedido.estado = 'enviado'
    pedido.save()

    msg_texto = f"🚚 Paquete despachado por {pedido.empresa_envio}. Código de seguimiento: {codigo}"
    Message.objects.create(
        conversation=conversation,
        sender=request.user,
        content=msg_texto
    )
    _notificar_evento_tracking(conversation, request.user, msg_texto)

    return JsonResponse({'status': 'ok', 'pedido': serializar_pedido(pedido, request.user.id)})


@login_required
@require_POST
def confirmar_recepcion_envio(request, conversation_id):
    """Permite al comprador confirmar recepción del paquete, marca vendido y cierra en cascada."""
    conversation, _ = _obtener_conversacion_autorizada(request, conversation_id)
    if not conversation:
        return JsonResponse({'error': 'No tienes acceso a esta conversación.'}, status=403)

    pedido = Pedido.objects.filter(conversacion=conversation, tipo_entrega='envio', estado='enviado').last()
    if not pedido:
        return JsonResponse({'error': 'No hay un envío en tránsito para confirmar.'}, status=400)

    if request.user != pedido.comprador:
        return JsonResponse({'error': 'Solo el comprador puede confirmar la recepción del paquete.'}, status=403)

    pedido.estado = 'completado'
    pedido.save()

    producto_pedido = getattr(conversation, 'producto', None)
    if producto_pedido and not producto_pedido.vendido:
        producto_pedido.marcar_como_vendido()
        _notificar_cierre_cascada_otros_chats(producto_pedido, conversation, pedido.vendedor)

    msg_texto = "✅ ¡El comprador confirmó la recepción del paquete! Transacción completada."
    Message.objects.create(
        conversation=conversation,
        sender=request.user,
        content=msg_texto
    )
    _notificar_evento_tracking(conversation, request.user, msg_texto)

    return JsonResponse({'status': 'ok', 'pedido': serializar_pedido(pedido, request.user.id)})


@login_required
@require_POST
def crear_comentario_valoracion(request, conversation_id):
    """Guarda la calificación (1-5 estrellas) y reseña del comprador tras la entrega exitosa."""
    conversation, _ = _obtener_conversacion_autorizada(request, conversation_id)
    if not conversation:
        return JsonResponse({'status': 'error', 'message': 'No tienes acceso a esta conversación.'}, status=403)

    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'status': 'error', 'message': 'Formato JSON inválido.'}, status=400)

    pedido = Pedido.objects.filter(conversacion=conversation, estado='completado').last()
    if not pedido:
        return JsonResponse({'status': 'error', 'message': 'No existe un pedido completado en esta conversación.'}, status=400)

    if request.user != pedido.comprador:
        return JsonResponse({'status': 'error', 'message': 'Solo el comprador tiene permiso para valorar la entrega.'}, status=403)

    if Comentario.objects.filter(pedido=pedido, usuario=request.user).exists():
        return JsonResponse({'status': 'error', 'message': 'Ya enviaste una valoración para esta entrega.'}, status=400)

    try:
        valoracion_num = int(data.get('valoracion', 5))
    except (TypeError, ValueError):
        valoracion_num = 5
    valoracion_num = max(1, min(5, valoracion_num))

    comentario_texto = data.get('comentario', '').strip()
    if not comentario_texto:
        comentario_texto = "¡Transacción completada exitosamente!"

    producto = getattr(conversation, 'producto', None)
    if not producto:
        return JsonResponse({'status': 'error', 'message': 'La conversación no posee un producto asociado.'}, status=400)

    nuevo_comentario = Comentario.objects.create(
        producto=producto,
        usuario=request.user,
        pedido=pedido,
        comentario=comentario_texto,
        valoracion=valoracion_num
    )

    return JsonResponse({
        'status': 'success',
        'message': '¡Gracias por tu valoración!',
        'comentario_id': nuevo_comentario.id
    })