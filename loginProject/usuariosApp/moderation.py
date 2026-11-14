import json
import logging
import os
from groq import Groq

logger = logging.getLogger(__name__)

def get_groq_client():
    api_key = os.environ.get("GROQ_API_KEY")
    if not api_key:
        return None
    try:
        return Groq(api_key=api_key)
    except Exception as e:
        logger.error(f"Error inicializando cliente Groq: {e}")
        return None

def analyze_message(text: str) -> dict:
    if not text or not text.strip():
        return {'is_red': False, 'is_yellow': False, 'reason': 'empty'}

    texto_limpio = text.strip().lower()

    # Filtro técnico exclusivamente para no malgastar tokens en señales del sistema
    EVENTOS_SISTEMA = ['actualizar_chat', 'ping', 'reply_status', 'chat_update', 'refresh']
    if any(evento in texto_limpio for evento in EVENTOS_SISTEMA):
        return {'is_red': False, 'is_yellow': False, 'reason': 'Evento técnico ignorado'}

    client = get_groq_client()
    if not client:
        return {'is_red': False, 'is_yellow': False, 'reason': 'Moderador no configurado'}

    # PROMPT DE EVALUACIÓN SEMÁNTICA PARA LA IA
    system_prompt = """
    Eres el sistema de IA moderador de seguridad en tiempo real para el marketplace "RexMarket".
    Tu función es evaluar el mensaje enviado por un usuario y clasificar la agresión o intención del texto usando exclusivamente análisis de lenguaje natural.

    REGLAS ESTRICTAS DE EVALUACIÓN SEMÁNTICA:

    1. ALERTA ROJA (is_red = true, is_yellow = false):
       - Aplica cuando detectes CUALQUIER insulto personal, descalificación hacia la persona, trato despectivo hacia el usuario, garabatos dirigidos al interlocutor, amenazas o acoso.
       - Criterio clave: Si la agresión verbal o falta de respeto está dirigida al USUARIO/PERSONA (ej. llamarlo tonto, estúpido, engañador, o descalificarlo directamente), DEBE SER ALERTA ROJA.

    2. ALERTA AMARILLA (is_red = false, is_yellow = true):
       - Aplica ÚNICAMENTE si el mensaje expresa disconformidad, reclamo o molestia comercial respecto al PRODUCTO o al PRECIO, pero SIN faltar el respeto ni insultar al ser humano detrás.

    3. SIN ALERTA (is_red = false, is_yellow = false):
       - Mensajes neutros, saludos, preguntas sobre disponibilidad o negociaciones comerciales respetuosas.

    REGLA DE EXCLUSIVIDAD: Si 'is_red' es true, 'is_yellow' DEBE ser false.
    Responde ÚNICAMENTE con un JSON válido con esta estructura exacta:
    {"is_red": boolean, "is_yellow": boolean, "reason": "explicación del razonamiento de la IA"}
    """

    try:
        chat_completion = client.chat.completions.create(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": text}
            ],
            model="openai/gpt-oss-20b",
            response_format={"type": "json_object"},
            temperature=0.0
        )

        decision = json.loads(chat_completion.choices[0].message.content)
        return decision

    except Exception as e:
        logger.error(f"Error en IA moderadora: {e}")
        return {'is_red': False, 'is_yellow': False, 'reason': f"Error API: {e}"}
