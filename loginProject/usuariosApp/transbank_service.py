import logging
import re
import uuid
from django.conf import settings
from django.urls import reverse
from transbank.common.integration_api_keys import IntegrationApiKeys
from transbank.common.integration_commerce_codes import IntegrationCommerceCodes
from transbank.common.integration_type import IntegrationType
from transbank.common.options import WebpayOptions
from transbank.webpay.webpay_plus.transaction import Transaction

logger = logging.getLogger(__name__)

SIM_TOKEN_RE = re.compile(r'^SIM-[0-9a-f]{24}$')


def es_modo_simulacion():
    """Retorna True solo si la simulación está explícitamente habilitada y producción está apagada."""
    if getattr(settings, 'TRANSBANK_PRODUCTION', False):
        return False
    return bool(getattr(settings, 'TRANSBANK_MODO_SIMULACION', False))


def _obtener_transaccion_tbk():
    es_prod = bool(getattr(settings, 'TRANSBANK_PRODUCTION', False))
    commerce_code = (getattr(settings, 'TRANSBANK_COMMERCE_CODE', '') or '').strip()
    api_key = (getattr(settings, 'TRANSBANK_API_KEY', '') or '').strip()

    if es_prod:
        if not commerce_code or not api_key:
            raise RuntimeError("Credenciales de producción de Transbank no configuradas.")
        if (
            commerce_code == IntegrationCommerceCodes.WEBPAY_PLUS
            or api_key == IntegrationApiKeys.WEBPAY
        ):
            raise RuntimeError("No se permiten credenciales de integración en modo producción.")
        env_type = IntegrationType.LIVE
    else:
        commerce_code = commerce_code or IntegrationCommerceCodes.WEBPAY_PLUS
        api_key = api_key or IntegrationApiKeys.WEBPAY
        env_type = IntegrationType.TEST

    return Transaction(WebpayOptions(commerce_code, api_key, env_type))


def iniciar_transaccion_webpay(request, pago_obj, return_view_name='retorno_pago_comision'):
    """
    Inicia una transacción en Webpay Plus (Integración Real o Simulada)
    tanto para comisiones de publicación como para planes de destacado VIP.
    Retorna (url_redireccion, token_ws).
    """
    return_url = request.build_absolute_uri(reverse(return_view_name))
    if getattr(settings, 'TRANSBANK_PRODUCTION', False) and return_url.startswith('http://'):
        return_url = 'https://' + return_url[len('http://'):]

    if es_modo_simulacion():
        token_simulado = f"SIM-{uuid.uuid4().hex[:24]}"
        url_simulador = reverse('simulador_webpay', kwargs={'token_ws': token_simulado})
        return url_simulador, token_simulado

    monto = getattr(pago_obj, 'monto_comision', None)
    if monto is None:
        monto = getattr(pago_obj, 'monto', None)
    if monto is None:
        raise ValueError("El objeto de pago no tiene un monto definido.")

    monto_entero = int(round(float(monto)))
    if monto_entero < 50:
        raise ValueError("El monto mínimo para operar con Webpay Plus es de $50 CLP.")

    buy_order = str(getattr(pago_obj, 'buy_order', '') or '').strip()[:26]
    if not buy_order:
        raise ValueError("El objeto de pago no posee un buy_order válido.")

    usuario_obj = getattr(pago_obj, 'vendedor', None) or getattr(pago_obj, 'usuario', None)
    if not usuario_obj or not getattr(usuario_obj, 'id', None):
        raise ValueError("El objeto de pago no posee un usuario asociado.")

    try:
        tx = _obtener_transaccion_tbk()
        response = tx.create(
            buy_order=buy_order,
            session_id=f"USR-{usuario_obj.id}"[:61],
            amount=monto_entero,
            return_url=return_url,
        )
        if not isinstance(response, dict) or not response.get('url') or not response.get('token'):
            raise ValueError("Respuesta incompleta de Webpay Plus al crear la transacción.")
        return response['url'], response['token']
    except Exception:
        logger.exception(f"Error iniciando transacción Webpay (buy_order={buy_order})")
        raise


def confirmar_transaccion_webpay(
    token_ws,
    resultado_simulado='aprobado',
    expected_buy_order=None,
    expected_amount=None,
    expected_session_id=None,
):
    """
    Confirma el pago cuando Webpay retorna al comercio.
    Retorna dict con {'aprobado': bool, 'detalle': str, 'authorization_code': str | None}.
    """
    token_limpio = str(token_ws or '').strip()
    if not token_limpio or len(token_limpio) > 128:
        return {
            'aprobado': False,
            'detalle': 'Token de transacción inválido o ausente.',
            'authorization_code': None,
        }

    if es_modo_simulacion():
        if not SIM_TOKEN_RE.match(token_limpio):
            return {
                'aprobado': False,
                'detalle': 'Token de simulación inválido.',
                'authorization_code': None,
            }
        if resultado_simulado == 'aprobado':
            return {
                'aprobado': True,
                'detalle': 'Pago aprobado en simulador Webpay Plus',
                'authorization_code': f"SIM-{uuid.uuid4().hex[:6].upper()}",
            }
        return {
            'aprobado': False,
            'detalle': 'Transacción rechazada o anulada por el usuario',
            'authorization_code': None,
        }

    try:
        tx = _obtener_transaccion_tbk()
        response = tx.commit(token=token_limpio)
        if not isinstance(response, dict):
            raise ValueError("Respuesta inesperada de Webpay Plus al confirmar la transacción.")

        status = response.get('status')
        response_code = response.get('response_code')
        buy_order_resp = response.get('buy_order')
        session_id_resp = response.get('session_id')
        amount_resp = response.get('amount')
        auth_code = response.get('authorization_code')

        codigo_ok = (response_code is not None and int(response_code) == 0)
        aprobado = (status == 'AUTHORIZED' and codigo_ok)

        if aprobado and expected_buy_order is not None:
            if str(buy_order_resp) != str(expected_buy_order).strip()[:26]:
                logger.error(
                    f"Discrepancia buy_order Webpay: esperado={expected_buy_order}, recibido={buy_order_resp}"
                )
                aprobado = False

        if aprobado and expected_session_id is not None:
            if str(session_id_resp) != str(expected_session_id).strip()[:61]:
                logger.error(
                    f"Discrepancia session_id Webpay: esperado={expected_session_id}, recibido={session_id_resp}"
                )
                aprobado = False

        if aprobado and expected_amount is not None:
            monto_resp_int = int(round(float(amount_resp))) if amount_resp is not None else 0
            monto_esp_int = int(round(float(expected_amount)))
            if monto_resp_int != monto_esp_int:
                logger.error(
                    f"Discrepancia monto Webpay: esperado={monto_esp_int}, recibido={amount_resp}"
                )
                aprobado = False

        logger.info(
            f"Webpay commit buy_order={buy_order_resp} status={status} code={response_code} auth={auth_code}"
        )
        return {
            'aprobado': aprobado,
            'detalle': f"Estado Webpay: {status} (Código {response_code})",
            'authorization_code': auth_code,
        }
    except Exception:
        logger.exception(f"Error al confirmar transacción en Transbank (token={token_limpio[:10]}...)")
        return {
            'aprobado': False,
            'detalle': 'Error de comunicación al validar la transacción con Transbank.',
            'authorization_code': None,
        }