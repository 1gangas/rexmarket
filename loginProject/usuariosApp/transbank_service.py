import uuid
from django.conf import settings
from django.urls import reverse


def es_modo_simulacion():
    return getattr(settings, 'TRANSBANK_MODO_SIMULACION', True)


def iniciar_transaccion_webpay(request, pago_comision):
    """
    Inicia una transacción en Webpay Plus (Real o Simulada).
    Retorna (url_redireccion, token_ws).
    """
    return_url = request.build_absolute_uri(reverse('retorno_pago_comision'))

    if es_modo_simulacion():
        token_simulado = f"SIM-{uuid.uuid4().hex[:24]}"
        url_simulador = reverse('simulador_webpay', kwargs={'token_ws': token_simulado})
        return url_simulador, token_simulado

    # --- BLOQUE LISTO PARA API REAL DE TRANSBANK (transbank-sdk) ---
    from transbank.webpay.webpay_plus.transaction import Transaction
    from transbank.common.options import WebpayOptions
    from transbank.common.integration_commerce_codes import IntegrationCommerceCodes
    from transbank.common.integration_api_keys import IntegrationApiKeys
    from transbank.common.integration_type import IntegrationType

    commerce_code = getattr(settings, 'TRANSBANK_COMMERCE_CODE', IntegrationCommerceCodes.WEBPAY_PLUS)
    api_key = getattr(settings, 'TRANSBANK_API_KEY', IntegrationApiKeys.WEBPAY)
    env_type = IntegrationType.LIVE if getattr(settings, 'TRANSBANK_PRODUCTION', False) else IntegrationType.TEST

    tx = Transaction(WebpayOptions(commerce_code, api_key, env_type))
    response = tx.create(
        buy_order=pago_comision.buy_order,
        session_id=f"USR-{pago_comision.vendedor.id}",
        amount=pago_comision.monto_comision,
        return_url=return_url
    )
    return response['url'], response['token']


def confirmar_transaccion_webpay(token_ws, resultado_simulado='aprobado'):
    """
    Confirma el pago cuando Webpay (o el simulador) retorna al comercio.
    Retorna dict con {'aprobado': bool, 'detalle': str}.
    """
    if es_modo_simulacion():
        if resultado_simulado == 'aprobado':
            return {'aprobado': True, 'detalle': 'Pago aprobado en simulador Webpay Plus'}
        return {'aprobado': False, 'detalle': 'Transacción rechazada o anulada por el usuario'}

    # --- BLOQUE LISTO PARA CONFIRMACIÓN REAL DE TRANSBANK ---
    from transbank.webpay.webpay_plus.transaction import Transaction
    from transbank.common.options import WebpayOptions
    from transbank.common.integration_commerce_codes import IntegrationCommerceCodes
    from transbank.common.integration_api_keys import IntegrationApiKeys
    from transbank.common.integration_type import IntegrationType

    commerce_code = getattr(settings, 'TRANSBANK_COMMERCE_CODE', IntegrationCommerceCodes.WEBPAY_PLUS)
    api_key = getattr(settings, 'TRANSBANK_API_KEY', IntegrationApiKeys.WEBPAY)
    env_type = IntegrationType.LIVE if getattr(settings, 'TRANSBANK_PRODUCTION', False) else IntegrationType.TEST

    tx = Transaction(WebpayOptions(commerce_code, api_key, env_type))
    response = tx.commit(token=token_ws)
    aprobado = response.get('status') == 'AUTHORIZED' and response.get('response_code') == 0
    return {
        'aprobado': aprobado,
        'detalle': f"Estado Webpay: {response.get('status')} (Código {response.get('response_code')})"
    }