"""
compose.py — redacción de correos con OpenAI (fase 4 del proceso).

Dos garantías importantes:
  1. El pie legal se añade EN CÓDIGO, no lo escribe el modelo. Así nunca puede
     faltar la identificación del remitente, la dirección física ni la baja,
     que son obligatorios (LSSI-CE art. 20 y GDPR art. 21).
  2. Cada correo se personaliza con el motivo real de relevancia, porque la
     AEPD no protege los envíos masivos genéricos bajo interés legítimo.
"""
import json

from config import (
    ORG_NAME, ORG_EMAIL, ORG_ADDRESS,
    ORG_REG, ORG_WEBSITE, PRIVACY_URL, UNSUBSCRIBE_URL,
)
from llm import call_json

SYSTEM_PROMPT = """Eres el responsable de alianzas de Civis Causa, un movimiento
ciudadano humanista sin ánimo de lucro que trabaja por la democratización de la
justicia y otros pilares sociales en España.

Escribes correos de primer contacto a organizaciones (B2B) para explorar
colaboraciones, patrocinios o alianzas.

REGLAS:
- Español de España, tono profesional, cercano y sobrio. Nada de lenguaje
  comercial agresivo ni superlativos vacíos.
- Máximo 130 palabras el cuerpo del correo.
- Menciona de forma concreta POR QUÉ contactas a esa organización en particular.
- Una sola llamada a la acción, suave: proponer una conversación breve.
- No inventes datos, cifras, logros ni programas que no se te hayan dado.
- No prometas beneficios fiscales ni resultados concretos.
- No escribas saludos tipo "Estimado/a Sr./Sra." si no sabes el nombre: usa
  un saludo dirigido a la organización.
- NO incluyas pie de firma, dirección postal ni enlace de baja: eso se añade
  automáticamente después.

Devuelve SOLO un objeto JSON válido con esta forma exacta:
{"subject": "...", "body": "..."}"""

STAGE_BRIEFS = {
    1: ("Primer contacto. Preséntate brevemente, explica por qué contactas a esta "
        "organización en concreto y propón una conversación de 15 minutos."),
    2: ("Segundo contacto, 5 días después y sin respuesta. Muy breve (máx. 70 "
        "palabras), retoma el hilo con educación, aporta un ángulo nuevo y "
        "facilita decir que no."),
    3: ("Último contacto, 12 días después. Máximo 50 palabras. Cierra el hilo con "
        "elegancia, deja la puerta abierta y deja claro que no volverás a escribir."),
}


def _legal_footer() -> str:
    """Pie obligatorio. Se añade siempre, en código, nunca opcional."""
    return f"""
—
{ORG_NAME}
{ORG_REG}
{ORG_ADDRESS}
{ORG_WEBSITE} · {ORG_EMAIL}

Este es un correo comercial dirigido a una organización. Tratamos tus datos
bajo interés legítimo (art. 6.1.f RGPD) para contactar con entidades cuya
actividad es relevante para nuestro proyecto.
Política de privacidad: {PRIVACY_URL}
Si no deseas recibir más comunicaciones, responde con la palabra BAJA o visita
{UNSUBSCRIBE_URL} — te eliminaremos de inmediato y de forma permanente."""


def compose_email(prospect: dict, stage: int = 1) -> dict:
    """Genera {subject, body} ya con el pie legal incorporado."""
    brief = STAGE_BRIEFS.get(stage, STAGE_BRIEFS[1])

    context = f"""ORGANIZACIÓN DESTINATARIA
Nombre: {prospect.get('organisation', '')}
Sector: {prospect.get('sector', '') or prospect.get('category', '') or 'no especificado'}
Ubicación: {prospect.get('location', '') or 'España'}
Web: {prospect.get('website', '') or 'no disponible'}

MOTIVO DE RELEVANCIA (úsalo para personalizar):
{prospect.get('relevance_note', 'Organización identificada en fuente pública sectorial.')}

TIPO DE CORREO: {brief}"""

    raw = call_json([
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": context},
    ])

    try:
        parsed = json.loads(raw)
        subject = str(parsed.get("subject", "")).strip()
        body = str(parsed.get("body", "")).strip()
    except json.JSONDecodeError:
        raise RuntimeError(f"El modelo no devolvió JSON válido: {raw[:200]}")

    if not subject or not body:
        raise RuntimeError("El modelo devolvió asunto o cuerpo vacío")

    # El pie legal se añade aquí, siempre. No es negociable ni opcional.
    return {"subject": subject, "body": body + "\n" + _legal_footer()}


def preview(prospect: dict, stage: int = 1) -> str:
    e = compose_email(prospect, stage)
    return f"Para: {prospect.get('email')}\nAsunto: {e['subject']}\n\n{e['body']}"
