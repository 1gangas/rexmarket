import json
import logging
import re
from asgiref.sync import async_to_sync, sync_to_async
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from channels.layers import get_channel_layer
from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from webpush import send_user_notification

from .models import (
    Conversation, Message, MessageReport, Pedido, Perfil, Producto
)
from .moderation import analyze_message

logger = logging.getLogger(__name__)
evaluate_ai = sync_to_async(analyze_message, thread_sensitive=False)

MAX_PAYLOAD_BYTES_WS = 8192
MAX_LONGITUD_MENSAJE_WS = 2000
RATE_LIMIT_MENSAJES_WS = 15
RATE_LIMIT_VENTANA_SEGUNDOS = 10

INVISIBLE_UNICODE_RE = re.compile(r'[\u00ad\u200b-\u200f\u2060\ufeff]')
PREFIJOS_MENSAJE_RESERVADOS = ('🚶', '📍', '🛡️', '✅', '⌛', '📦', '🚚', '⚠️', '🚫', '❌', '🤝', '💳', '🔒')
ESTADOS_PEDIDO_EN_CURSO_WS = ['solicitado', 'propuesto', 'acordado', 'en_camino', 'en_sitio', 'enviado']


class ChatConsumer(AsyncWebsocketConsumer):

    # --------------------------------------------------------
    # CONEXIÓN Y DESCONEXIÓN CON CONTROL DE ACCESO
    # --------------------------------------------------------
    async def connect(self):
        user = self.scope.get('user')
        if not user or not user.is_authenticated or not await self.usuario_esta_activo(user.id):
            await self.close()
            return

        self.conversation_id = self.scope['url_route']['kwargs']['conversation_id']
        self.es_participante = await self.is_user_participant(self.conversation_id, user.id)
        self.es_auditor = not self.es_participante and (user.is_staff or user.is_superuser)

        if not self.es_participante and not self.es_auditor:
            await self.close()
            return

        self.room_group_name = f'chat_{self.conversation_id}'

        await self.channel_layer.group_add(
            self.room_group_name,
            self.channel_name
        )
        await self.accept()

        if self.es_participante:
            await self.channel_layer.group_send(
                self.room_group_name,
                {
                    'type': 'user_status',
                    'status': 'En línea',
                    'user_id': user.id,
                    'is_new': True
                }
            )

    async def disconnect(self, close_code):
        user = self.scope.get('user')
        if user and user.is_authenticated and getattr(self, 'es_participante', False) and hasattr(self, 'room_group_name'):
            await self.channel_layer.group_send(
                self.room_group_name,
                {
                    'type': 'user_status',
                    'status': 'Desconectado',
                    'user_id': user.id,
                    'is_new': False
                }
            )
        if hasattr(self, 'room_group_name'):
            await self.channel_layer.group_discard(
                self.room_group_name,
                self.channel_name
            )

    # --------------------------------------------------------
    # MÉTODOS AUXILIARES EN BASE DE DATOS
    # --------------------------------------------------------
    @database_sync_to_async
    def is_user_participant(self, conversation_id, user_id):
        try:
            return Conversation.objects.filter(
                id=conversation_id,
                participants__id=user_id
            ).exists()
        except Exception:
            return False

    @database_sync_to_async
    def usuario_esta_activo(self, user_id):
        usuario = User.objects.select_related('perfil').filter(id=user_id, is_active=True).first()
        if not usuario:
            return False
        perfil = getattr(usuario, 'perfil', None)
        return not bool(perfil and perfil.esta_baneado)

    @database_sync_to_async
    def verificar_rate_limit(self, user_id):
        key = f"ws_chat_rl_{user_id}"
        if cache.add(key, 1, timeout=RATE_LIMIT_VENTANA_SEGUNDOS):
            return True
        try:
            actual = cache.incr(key)
        except ValueError:
            cache.set(key, 1, timeout=RATE_LIMIT_VENTANA_SEGUNDOS)
            return True
        return actual <= RATE_LIMIT_MENSAJES_WS

    @database_sync_to_async
    def guardar_mensaje_y_reportar_opcional(self, user_id, texto, analysis=None, tipo=None, bloqueado=False):
        """
        Persiste el mensaje una única vez y, si corresponde, crea el MessageReport
        asociado (el signal post_save se encarga de notificar a admin_reportes).
        """
        try:
            with transaction.atomic():
                usuario = User.objects.get(id=user_id)
                conv = Conversation.objects.get(id=self.conversation_id)
                msg = Message.objects.create(
                    conversation=conv,
                    sender=usuario,
                    content=texto,
                    bloqueado_moderacion=bloqueado
                )

                if not bloqueado:
                    conv.hidden_by.clear()

                if analysis and tipo in ('ROJA', 'AMARILLA'):
                    denunciante = (
                        User.objects.filter(is_superuser=True, is_active=True).order_by('id').first()
                        or usuario
                    )
                    MessageReport.objects.create(
                        message=msg,
                        reporter=denunciante,
                        reason=analysis.get('reason', f'Alerta {tipo}'),
                        tipo_alerta=tipo,
                        origen_deteccion=analysis.get('origen_deteccion', 'IA_ROBERTUITO'),
                        termino_detectado=analysis.get('termino_detectado'),
                        confianza_ia=analysis.get('confianza_ia'),
                        resolved=False
                    )

                receptor = conv.participants.filter(is_active=True).exclude(id=usuario.id).first()
                return {
                    'message_id': msg.id,
                    'sender_name': usuario.first_name or usuario.username,
                    'receptor_id': receptor.id if receptor else None,
                }
        except Exception as e:
            logger.error(f"Error guardando mensaje/reporte por WebSocket: {e}")
            return None

    @database_sync_to_async
    def banear_usuario(self, user_id, razon="Alerta Roja en chat"):
        """
        Suspende la cuenta respetando la jerarquía de bloqueo Producto -> Pedido -> User -> Perfil,
        cancela coordinaciones activas, libera reservas de terceros y desactiva publicaciones propias.
        """
        eventos_ws = []
        with transaction.atomic():
            pedidos_cand = list(
                Pedido.objects.filter(
                    Q(comprador_id=user_id) | Q(vendedor_id=user_id),
                    estado__in=ESTADOS_PEDIDO_EN_CURSO_WS
                ).values_list('id', 'conversacion__producto_id')
            )
            productos_vendedor_ids = list(
                Producto.objects.filter(vendedor_id=user_id, vendido=False).values_list('id', flat=True)
            )

            pedido_ids = sorted({pid for pid, _ in pedidos_cand})
            producto_ids = sorted(
                {prid for _, prid in pedidos_cand if prid is not None} | set(productos_vendedor_ids)
            )

            productos_lock = {
                p.id: p
                for p in Producto.objects.select_for_update().filter(id__in=producto_ids).order_by('id')
            } if producto_ids else {}

            pedidos_lock = list(
                Pedido.objects.select_for_update()
                .filter(id__in=pedido_ids, estado__in=ESTADOS_PEDIDO_EN_CURSO_WS)
                .select_related('conversacion', 'comprador', 'vendedor')
                .order_by('id')
            ) if pedido_ids else []

            usuario = User.objects.select_for_update().filter(id=user_id).first()
            if not usuario or usuario.is_staff or usuario.is_superuser:
                return

            ahora_txt = timezone.localtime().strftime('%d/%m/%Y %H:%M')
            for ped in pedidos_lock:
                ped.estado = 'cancelado_admin'
                ped.token_qr = None
                ped.resolucion_admin = (
                    f"[{ahora_txt}] Sistema: Cancelado automáticamente por suspensión de cuenta ({usuario.username})."
                )
                ped.save(update_fields=['estado', 'token_qr', 'resolucion_admin', 'fecha_actualizacion'])

                cache.delete_many([
                    f"pedido_en_camino_{ped.id}_{ped.comprador_id}",
                    f"pedido_en_camino_{ped.id}_{ped.vendedor_id}",
                ])

                conv = ped.conversacion
                prod_lock = productos_lock.get(getattr(conv, 'producto_id', None))
                if prod_lock and not prod_lock.vendido:
                    if prod_lock.vendedor_id == usuario.id:
                        prod_lock.activo = False
                        prod_lock.reservado = False
                        prod_lock.save(update_fields=['activo', 'reservado'])
                    else:
                        prod_lock.liberar_reserva()
                        if prod_lock.activo and not prod_lock.cancelado:
                            otras_convs = (
                                Conversation.objects.filter(producto=prod_lock)
                                .exclude(id=conv.id)
                                .prefetch_related('participants', 'hidden_by')
                            )
                            for otra_conv in otras_convs:
                                participantes = list(otra_conv.participants.all())
                                ocultos_ids = {u.id for u in otra_conv.hidden_by.all()}
                                receptor_otro = next(
                                    (u for u in participantes if u.is_active and u.id != ped.vendedor_id),
                                    None
                                )
                                if receptor_otro and receptor_otro.id not in ocultos_ids:
                                    msg_disp = "🛡️ [Sistema] Este producto volvió a estar disponible para coordinar compra."
                                    Message.objects.create(
                                        conversation=otra_conv,
                                        sender=ped.vendedor,
                                        content=msg_disp
                                    )
                                    eventos_ws.append((
                                        f'chat_{otra_conv.id}',
                                        {'type': 'chat_update', 'sender_id': ped.vendedor_id}
                                    ))

                if conv:
                    emisor_msg = ped.vendedor if ped.vendedor_id != usuario.id else ped.comprador
                    receptor = ped.comprador if ped.comprador_id != usuario.id else ped.vendedor
                    msg_texto = (
                        "🛡️ [Sistema] Esta coordinación fue cancelada automáticamente porque "
                        "la cuenta de la contraparte fue suspendida."
                    )
                    Message.objects.create(conversation=conv, sender=emisor_msg, content=msg_texto)
                    eventos_ws.append((f'chat_{conv.id}', {'type': 'chat_update', 'sender_id': emisor_msg.id}))
                    if receptor and receptor.is_active:
                        eventos_ws.append((
                            f'notificaciones_{receptor.id}',
                            {
                                'type': 'send_notification',
                                'data': {
                                    'type': 'nueva_notificacion',
                                    'latest_message': {
                                        'id': 0,
                                        'sender': emisor_msg.first_name or emisor_msg.username,
                                        'content': msg_texto,
                                        'conversation_id': conv.id,
                                    }
                                }
                            }
                        ))

            for prod in productos_lock.values():
                if prod.vendedor_id == usuario.id and not prod.vendido and (prod.activo or prod.reservado):
                    prod.activo = False
                    prod.reservado = False
                    prod.save(update_fields=['activo', 'reservado'])

            perfil, _ = Perfil.objects.get_or_create(usuario=usuario)
            perfil_lock = Perfil.objects.select_for_update().get(pk=perfil.pk)
            if not perfil_lock.esta_baneado:
                perfil_lock.suspender_por_moderacion(motivo=razon)
            if usuario.is_active:
                usuario.is_active = False
                usuario.save(update_fields=['is_active'])

        if eventos_ws:
            channel_layer = get_channel_layer()
            for grupo, payload in eventos_ws:
                try:
                    async_to_sync(channel_layer.group_send)(grupo, payload)
                except Exception as e:
                    logger.warning(f"Error emitiendo evento WS tras baneo ({grupo}): {e}")

    async def invalidar_sesion_http(self):
        session = self.scope.get('session')
        if session:
            try:
                await database_sync_to_async(session.flush)()
            except Exception as e:
                logger.warning(f"No se pudo vaciar sesión HTTP tras baneo por WS: {e}")

    @database_sync_to_async
    def update_unread_messages(self):
        user = self.scope.get('user')
        if user and user.is_authenticated:
            Message.objects.filter(
                conversation_id=self.conversation_id
            ).exclude(
                sender_id=user.id
            ).filter(is_read=False, bloqueado_moderacion=False).update(is_read=True)

    @database_sync_to_async
    def enviar_notificacion_push(self, emisor, texto_mensaje):
        try:
            conv = Conversation.objects.get(id=self.conversation_id)
            receptor = conv.participants.filter(is_active=True).exclude(id=emisor.id).first()

            if receptor:
                nombre_emisor = emisor.first_name if emisor.first_name else emisor.username
                payload = {
                    'head': f'💬 {nombre_emisor} en RexMarket',
                    'body': texto_mensaje,
                    'url': f'/conversations/{self.conversation_id}/'
                }
                send_user_notification(user=receptor, payload=payload, ttl=1000)
        except Exception as e:
            logger.error(f"Error enviando notificación Push por WebSocket: {e}")

    # --------------------------------------------------------
    # RECEPCIÓN Y TRANSMISIÓN DE MENSAJES
    # --------------------------------------------------------
    async def receive(self, text_data):
        if getattr(self, 'es_auditor', False):
            return

        user = self.scope.get('user')
        if not user or not user.is_authenticated:
            return

        if not text_data or len(text_data) > MAX_PAYLOAD_BYTES_WS:
            return

        try:
            text_data_json = json.loads(text_data)
        except Exception:
            return

        if not isinstance(text_data_json, dict):
            return

        action = text_data_json.get('action')
        raw_message = text_data_json.get('message')

        if action == 'actualizar_chat':
            await self.channel_layer.group_send(
                self.room_group_name,
                {
                    'type': 'chat_update',
                    'sender_id': user.id
                }
            )
            return

        if action == 'mark_as_read':
            await self.update_unread_messages()
            await self.channel_layer.group_send(
                self.room_group_name,
                {
                    'type': 'messages_read',
                    'user_id': user.id
                }
            )
            return
        elif action == 'reply_status':
            await self.channel_layer.group_send(
                self.room_group_name,
                {'type': 'user_status', 'status': 'En línea', 'user_id': user.id, 'is_new': False}
            )
            return
        elif action == 'ping':
            await self.channel_layer.group_send(
                self.room_group_name,
                {'type': 'user_status', 'status': 'ping', 'user_id': user.id, 'is_new': False}
            )
            return

        if raw_message is not None:
            if not isinstance(raw_message, str):
                return

            message = INVISIBLE_UNICODE_RE.sub('', raw_message).strip()
            if not message:
                return

            if len(message) > MAX_LONGITUD_MENSAJE_WS:
                await self.send(text_data=json.dumps({
                    'type': 'error',
                    'message': f'El mensaje excede el límite máximo de {MAX_LONGITUD_MENSAJE_WS} caracteres.'
                }))
                return

            if message.startswith(PREFIJOS_MENSAJE_RESERVADOS):
                await self.send(text_data=json.dumps({
                    'type': 'error',
                    'message': 'Este texto está reservado para notificaciones automáticas del sistema.'
                }))
                return

            if not await self.usuario_esta_activo(user.id):
                await self.close()
                return

            if not await self.verificar_rate_limit(user.id):
                await self.send(text_data=json.dumps({
                    'type': 'error',
                    'message': 'Estás enviando mensajes demasiado rápido. Espera unos segundos.'
                }))
                return

            analysis = await evaluate_ai(message)
            if analysis.get('reason') == 'Evento técnico ignorado':
                return

            is_red = analysis.get('is_red', False)
            is_yellow = analysis.get('is_yellow', False)

            if is_red:
                await self.guardar_mensaje_y_reportar_opcional(
                    user.id,
                    message,
                    analysis=analysis,
                    tipo='ROJA',
                    bloqueado=True
                )
                if user.is_staff or user.is_superuser:
                    await self.send(text_data=json.dumps({
                        'type': 'error',
                        'message': 'Tu mensaje fue bloqueado por el filtro de moderación automática.'
                    }))
                    return

                await self.banear_usuario(user.id, analysis.get('reason', 'Alerta Roja'))
                await self.invalidar_sesion_http()

                await self.channel_layer.group_send(
                    f"notificaciones_{user.id}",
                    {
                        "type": "send_notification",
                        "data": {
                            "type": "user_banned",
                            "message": "Tu cuenta ha sido suspendida por incumplir las normas de la comunidad."
                        }
                    }
                )
                try:
                    await self.send(text_data=json.dumps({
                        'type': 'error',
                        'message': 'Tu cuenta ha sido suspendida por incumplir las normas de la comunidad.'
                    }))
                except Exception:
                    pass
                await self.close()
                return

            info_guardado = await self.guardar_mensaje_y_reportar_opcional(
                user.id,
                message,
                analysis=analysis if is_yellow else None,
                tipo='AMARILLA' if is_yellow else None,
                bloqueado=False
            )
            if not info_guardado:
                return

            await self.enviar_notificacion_push(user, message)

            if info_guardado.get('receptor_id'):
                await self.channel_layer.group_send(
                    f"notificaciones_{info_guardado['receptor_id']}",
                    {
                        'type': 'send_notification',
                        'data': {
                            'type': 'nueva_notificacion',
                            'latest_message': {
                                'id': info_guardado['message_id'],
                                'sender': info_guardado['sender_name'],
                                'content': message,
                                'conversation_id': self.conversation_id
                            }
                        }
                    }
                )

            await self.channel_layer.group_send(
                self.room_group_name,
                {
                    'type': 'chat_message',
                    'message': message,
                    'is_yellow': is_yellow,
                    'sender_id': user.id
                }
            )

    # --------------------------------------------------------
    # ENVÍO DE EVENTOS AL NAVEGADOR
    # --------------------------------------------------------
    async def chat_message(self, event):
        await self.send(text_data=json.dumps({
            'type': 'chat_message',
            'message': event['message'],
            'is_yellow': event.get('is_yellow', False),
            'sender_id': event.get('sender_id')
        }))

    async def chat_update(self, event):
        await self.send(text_data=json.dumps({
            'type': 'chat_update',
            'sender_id': event.get('sender_id')
        }))

    async def user_status(self, event):
        await self.send(text_data=json.dumps({
            'type': 'status',
            'status': event['status'],
            'user_id': event['user_id'],
            'is_new': event.get('is_new', False)
        }))

    async def messages_read(self, event):
        await self.send(text_data=json.dumps({
            'type': 'messages_read',
            'user_id': event['user_id']
        }))


class NotificationConsumer(AsyncWebsocketConsumer):
    @database_sync_to_async
    def _cuenta_habilitada(self, user_id):
        usuario = User.objects.select_related('perfil').filter(id=user_id, is_active=True).first()
        if not usuario:
            return False
        perfil = getattr(usuario, 'perfil', None)
        return not bool(perfil and perfil.esta_baneado)

    async def connect(self):
        user = self.scope.get('user')
        if user and user.is_authenticated and await self._cuenta_habilitada(user.id):
            self.room_group_name = f"notificaciones_{user.id}"
            await self.channel_layer.group_add(
                self.room_group_name,
                self.channel_name
            )
            await self.accept()
        else:
            await self.close()

    async def disconnect(self, close_code):
        user = self.scope.get('user')
        if user and user.is_authenticated and hasattr(self, 'room_group_name'):
            await self.channel_layer.group_discard(
                self.room_group_name,
                self.channel_name
            )

    async def send_notification(self, event):
        data = event['data']
        await self.send(text_data=json.dumps(data))
        if isinstance(data, dict) and data.get('type') == 'user_banned':
            await self.close()


class AdminReportesConsumer(AsyncWebsocketConsumer):
    @database_sync_to_async
    def _es_admin_habilitado(self, user_id):
        usuario = User.objects.select_related('perfil').filter(id=user_id, is_active=True).first()
        if not usuario or not (usuario.is_staff or usuario.is_superuser):
            return False
        perfil = getattr(usuario, 'perfil', None)
        return not bool(perfil and perfil.esta_baneado)

    async def connect(self):
        self.user = self.scope.get("user")

        if self.user and self.user.is_authenticated and await self._es_admin_habilitado(self.user.id):
            self.group_name = "admin_reportes"
            await self.channel_layer.group_add(self.group_name, self.channel_name)
            await self.accept()
        else:
            await self.close()

    async def disconnect(self, close_code):
        if hasattr(self, 'group_name'):
            await self.channel_layer.group_discard(self.group_name, self.channel_name)

    async def nuevo_reporte(self, event):
        await self.send(text_data=json.dumps({
            'tipo': 'NUEVO_REPORTE',
            'categoria': event.get('categoria', 'MENSAJE'),
            'reporte': event['reporte_data']
        }))

    async def reporte_resuelto(self, event):
        await self.send(text_data=json.dumps({
            'tipo': 'REPORTE_RESUELTO',
            'categoria': event.get('categoria', 'MENSAJE'),
            'reporte_id': event['reporte_id']
        }))