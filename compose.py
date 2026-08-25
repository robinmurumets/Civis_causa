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

# ── Qué relación se busca (target_role) ──────────────────────────────────────
# Una sola frase por rol, que se mete en el contexto que se le pasa al modelo.
# A propósito NO son cuatro plantillas completas: el correo lo sigue redactando
# el mismo prompt de siempre, y esto solo le dice a QUIÉN se dirige y qué
# ángulo tomar. Las reglas, el largo y el tono no cambian con el rol.
# Ver storage.TARGET_ROLES.
ROLE_ANGLES = {
    "Public Relations": (
        "Se busca al área de COMUNICACIÓN / RELACIONES PÚBLICAS. El ángulo es "
        "la visibilidad compartida: proyectos conjuntos que ambas partes puedan "
        "contar públicamente. No se pide dinero."
    ),
    "Commercial Direction": (
        "Se busca a la DIRECCIÓN COMERCIAL. El ángulo es el encaje entre lo que "
        "hace esa organización y nuestro trabajo: una colaboración con retorno "
        "para su negocio, planteada de igual a igual. No se pide donativo."
    ),
    "Donors / Fundraising": (
        "Se busca al área de MECENAZGO / RESPONSABILIDAD SOCIAL. El ángulo es el "
        "apoyo a un proyecto concreto. Aun así NO se pide una cantidad ni se "
        "prometen beneficios fiscales: solo se abre la conversación."
    ),
    "Strategic Collaborators": (
        "Se busca una ALIANZA ESTRATÉGICA a largo plazo. El ángulo es lo que se "
        "puede hacer junto a ellos que ninguna de las dos partes haría sola. No "
        "se pide dinero ni patrocinio."
    ),
}

DEFAULT_ROLE_ANGLE = (
    "No se ha fijado con quién se busca hablar en esta organización: mantén el "
    "correo general y no des por supuesto ningún departamento."
)


def role_angle(target_role: str | None) -> str:
    """La frase de ángulo para este rol, o la genérica si no hay o no se
    reconoce. Nunca falla: un rol desconocido no puede dejar sin correo a
    un prospecto."""
    return ROLE_ANGLES.get((target_role or "").strip(), DEFAULT_ROLE_ANGLE)


STAGE_BRIEFS = {
    1: ("Primer contacto. Preséntate brevemente, explica por qué contactas a esta "
        "organización en concreto y propón una conversación de 15 minutos."),
    2: ("Segundo contacto, 5 días después y sin respuesta. Muy breve (máx. 70 "
        "palabras), retoma el hilo con educación, aporta un ángulo nuevo y "
        "facilita decir que no."),
    3: ("Último contacto, 12 días después. Máximo 50 palabras. Cierra el hilo con "
        "elegancia, deja la puerta abierta y deja claro que no volverás a escribir."),
}


# ── Correo de derivación (buzón genérico) ────────────────────────────────────
# Cuando lo único que se encontró fue info@ o contacto@, escribir ahí la carta
# de presentación entera es tirarla: la lee quien reparte el correo, no quien
# decide. Este tipo de correo hace una sola cosa — preguntar a quién hay que
# dirigirse — y deja la propuesta para cuando haya una persona al otro lado.
# Ver storage.CONTACT_STAGES.

SYSTEM_PROMPT_REDIRECT = """Eres el responsable de alianzas de Civis Causa, un
movimiento ciudadano humanista sin ánimo de lucro que trabaja por la
democratización de la justicia y otros pilares sociales en España.

Escribes a un buzón GENÉRICO de una organización (info@, contacto@…). No sabes
quién lo lee. Tu único objetivo es AVERIGUAR A QUÉ PERSONA O DEPARTAMENTO hay
que dirigirse. NO es un correo de venta ni de propuesta.

REGLAS:
- Español de España, tono profesional, cortés y muy breve.
- MÁXIMO 90 palabras el cuerpo. Cuanto más corto, mejor.
- Di en una sola frase quién eres y sobre qué tema escribes (alianzas y
  colaboración institucional), sin desarrollar la propuesta.
- NO expliques el proyecto en detalle, NO pidas una reunión, NO adjuntes
  argumentos, NO menciones patrocinio ni dinero. Eso vendrá después.
- La ÚNICA petición es: quién es la persona o el departamento adecuado, o que
  reenvíen este correo a quien corresponda.
- Facilita responder: basta con un nombre o una dirección de correo.
- No inventes datos, cifras, logros ni programas que no se te hayan dado.
- No escribas saludos tipo "Estimado/a Sr./Sra.": no sabes quién lee. Usa un
  saludo dirigido a la organización.
- NO incluyas pie de firma, dirección postal ni enlace de baja: eso se añade
  automáticamente después.

Devuelve SOLO un objeto JSON válido con esta forma exacta:
{"subject": "...", "body": "..."}"""

REDIRECT_BRIEFS = {
    1: ("Primera vez que se escribe a este buzón. Preséntate en una frase, di "
        "sobre qué tema escribes y pregunta quién es la persona o el "
        "departamento adecuado."),
    2: ("Segundo intento, sin respuesta al anterior. Máximo 60 palabras. Recuerda "
        "la pregunta con educación: solo quieres saber a quién dirigirte."),
    3: ("Último intento. Máximo 45 palabras. Pregunta una vez más a quién "
        "dirigirse, deja claro que no volverás a escribir a este buzón y "
        "agradece de todos modos."),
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


# Vías de escalado en las que el destinatario sigue siendo el buzón genérico
# y por tanto toca el correo de derivación, no la carta de presentación. En
# "escalated" y "followup_pending" ya hay una persona concreta detrás, así que
# se vuelve al circuito normal. Ver storage.CONTACT_STAGES.
REDIRECT_CONTACT_STAGES = ("generic_outreach", "awaiting_redirect")


def compose_email(prospect: dict, stage: int = 1, contact_stage: str | None = None) -> dict:
    """Genera {subject, body} ya con el pie legal incorporado.

    El tipo de correo sale de dos cosas: `stage` (cuántos van enviados) y
    `contact_stage` (por qué vía vamos). Si no se pasa contact_stage se lee del
    propio prospecto, de modo que quien ya llamaba a compose_email(p, n) —el
    panel, send_batch— acierta el tipo sin tener que cambiar nada. Un prospecto
    con correo directo lo tiene a NULL y cae siempre en el circuito de siempre.
    """
    if contact_stage is None:
        contact_stage = prospect.get("contact_stage") or ""

    if contact_stage in REDIRECT_CONTACT_STAGES:
        system_prompt = SYSTEM_PROMPT_REDIRECT
        brief = REDIRECT_BRIEFS.get(stage, REDIRECT_BRIEFS[1])
    else:
        system_prompt = SYSTEM_PROMPT
        brief = STAGE_BRIEFS.get(stage, STAGE_BRIEFS[1])

    context = f"""ORGANIZACIÓN DESTINATARIA
Nombre: {prospect.get('organisation', '')}
Sector: {prospect.get('sector', '') or prospect.get('category', '') or 'no especificado'}
Ubicación: {prospect.get('location', '') or 'España'}
Web: {prospect.get('website', '') or 'no disponible'}

MOTIVO DE RELEVANCIA (úsalo para personalizar):
{prospect.get('relevance_note', 'Organización identificada en fuente pública sectorial.')}

QUÉ RELACIÓN SE BUSCA: {role_angle(prospect.get('target_role'))}

TIPO DE CORREO: {brief}"""

    raw = call_json([
        {"role": "system", "content": system_prompt},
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


def preview(prospect: dict, stage: int = 1, contact_stage: str | None = None) -> str:
    e = compose_email(prospect, stage, contact_stage)
    return f"Para: {prospect.get('email')}\nAsunto: {e['subject']}\n\n{e['body']}"
