"""
mailgun.py — cliente de la API de Mailgun: enviar, y verificar lo que entra.

Es la capa fina que habla con Mailgun y nada más. No sabe qué es un prospecto
ni qué reglas hay para escribirle: eso vive donde vivía (send.send_one para el
envío, inbox.py para las respuestas). Aquí sólo está lo propio del proveedor
—la forma del formulario, la autenticación, la firma— para que el día que haya
que cambiar de proveedor otra vez se cambie un fichero y no medio programa.

Tres cosas hace:

  send_message()      manda un correo de texto plano por la API HTTP y
                      devuelve (ok, message_id, error), exactamente la misma
                      forma que ya devolvía la vía de Brevo en send.py.

  verify_signature()  comprueba la firma HMAC con la que Mailgun sella TODO lo
                      que nos envía por webhook, tanto los eventos de entrega
                      como los correos entrantes.

  parse_inbound()     saca remitente, asunto y cuerpo del formulario que manda
                      una Inbound Route.

IMPORTANTE — configuración manual fuera del código: para que lleguen las
respuestas, el dominio de MAILGUN_DOMAIN necesita una **Inbound Route** dada de
alta a mano en el panel de Mailgun (Receiving > Create Route), apuntando a
    https://TU-DOMINIO-PUBLICO/mailgun/inbound
Sin esa ruta el envío funciona igual, pero las respuestas no llegan a ninguna
parte y los contactos que contesten acabarán marcados como "No reply". Los
pasos completos están en el README, sección "Detección de respuestas".
"""
import hashlib
import hmac
import time

import requests

from config import (
    MAILGUN_API_KEY, MAILGUN_DOMAIN, MAILGUN_API_BASE, MAILGUN_TIMEOUT,
    MAILGUN_WEBHOOK_SIGNING_KEY, MAILGUN_WEBHOOK_TOLERANCE, MAILGUN_REPLY_TO,
    ORG_NAME, ORG_EMAIL,
)


class MailgunNotConfigured(RuntimeError):
    """Falta la clave o el dominio. Lo traduce send.py a su propia
    TransportNotConfigured, que es la que corta el lote entero: no es un
    problema de este destinatario, al siguiente le pasaría lo mismo."""


# ── Envío ────────────────────────────────────────────────────────────────────

def messages_url() -> str:
    return f"{MAILGUN_API_BASE}/{MAILGUN_DOMAIN}/messages"


def is_configured() -> bool:
    return bool(MAILGUN_API_KEY and MAILGUN_DOMAIN)


def send_message(to_email: str, subject: str, body: str,
                 headers: dict | None = None) -> tuple[bool, str, str]:
    """Manda un correo de TEXTO PLANO. Devuelve (ok, message_id, error).

    Se manda sólo el campo "text", nunca "html", que es lo que redacta
    compose.py: un correo de primer contacto en texto plano se parece más a uno
    escrito a mano y pasa mejor los filtros que el mismo mensaje maquetado.
    Mailgun decide por su cuenta el tipo MIME a partir de qué campos van, así
    que basta con no mandar "html" para que salga text/plain igual que salía
    por Brevo y por SMTP.

    `headers` son cabeceras extra (las de baja en un clic, ver send.py). Van
    con el prefijo "h:", que es como la API de Mailgun acepta cabeceras
    arbitrarias.
    """
    if not is_configured():
        falta = "MAILGUN_API_KEY" if not MAILGUN_API_KEY else "MAILGUN_DOMAIN"
        raise MailgunNotConfigured(
            f"Falta {falta} en .env (o pon EMAIL_TRANSPORT=brevo / smtp "
            f"para enviar por otra vía)")

    # El From es siempre ORG_EMAIL: es la identidad legal del remitente y la
    # dirección que ve quien recibe. El Reply-To puede apuntar a Mailgun para
    # que las respuestas entren por el webhook (ver MAILGUN_REPLY_TO); si no se
    # configura, va a ORG_EMAIL igual que por las otras dos vías.
    data = {
        "from": f"{ORG_NAME} <{ORG_EMAIL}>",
        "to": to_email,
        "subject": subject,
        "text": body,
        "h:Reply-To": MAILGUN_REPLY_TO or ORG_EMAIL,
        # La etiqueta vuelve en los webhooks: sirve para distinguir de un
        # vistazo los eventos de esta campaña de los de cualquier otro correo
        # de la cuenta. Es el equivalente de "tags" en Brevo.
        "o:tag": "prospeccion",
    }
    for name, value in (headers or {}).items():
        data[f"h:{name}"] = value

    try:
        resp = requests.post(
            messages_url(),
            auth=("api", MAILGUN_API_KEY),
            data=data,
            timeout=MAILGUN_TIMEOUT,
        )
    except requests.RequestException as e:
        return False, "", f"no se pudo contactar con Mailgun: {e}"

    # 401/403 no es un problema de este destinatario sino de la configuración.
    # Ojo con el 401 despistado: una cuenta de la región europea contra
    # api.mailgun.net responde 401 aunque la clave sea correcta, de ahí el aviso.
    if resp.status_code in (401, 403):
        raise MailgunNotConfigured(
            f"Mailgun rechazó la clave (HTTP {resp.status_code}) en "
            f"{MAILGUN_API_BASE}. Si la cuenta es de la región UE, "
            f"MAILGUN_API_BASE debe ser https://api.eu.mailgun.net/v3. "
            f"Respuesta: {resp.text[:200]}")

    # El dominio no existe o no es de esta cuenta: tampoco es cosa del
    # destinatario, y con 40 correos por delante conviene parar en el primero.
    if resp.status_code == 404:
        raise MailgunNotConfigured(
            f"Mailgun no conoce el dominio '{MAILGUN_DOMAIN}' (HTTP 404). "
            f"Revisa MAILGUN_DOMAIN y que el dominio esté verificado.")

    if resp.status_code not in (200, 201, 202):
        return False, "", f"Mailgun devolvió HTTP {resp.status_code}: {resp.text[:200]}"

    try:
        data_resp = resp.json()
    except ValueError:
        return False, "", f"Mailgun devolvió algo que no es JSON: {resp.text[:200]}"

    # Aceptado = viene "id", que es el Message-ID entre ángulos. Sin él no hay
    # forma de casar el webhook después, así que se trata como fallo aunque el
    # HTTP fuera 200. storage.normalise_message_id le quita los ángulos, que es
    # como vuelve luego en los eventos.
    message_id = str(data_resp.get("id") or "")
    if not message_id:
        return False, "", f"Mailgun aceptó pero no devolvió id: {str(data_resp)[:200]}"

    return True, message_id, ""


# ── Firma de los webhooks ────────────────────────────────────────────────────
# Mailgun firma todo lo que manda con HMAC-SHA256 sobre timestamp+token usando
# la clave de firma. Es lo que sustituye al token en la URL que se usa con
# Brevo, y es bastante mejor: el token viajaba en claro en cada petición.

def verify_signature(timestamp: str, token: str, signature: str) -> tuple[bool, str]:
    """¿Viene de verdad de Mailgun? Devuelve (válida, motivo_si_no).

    Falla cerrado a propósito: sin MAILGUN_WEBHOOK_SIGNING_KEY configurada NO
    se acepta nada. Un webhook de entrada puede dar de baja a un contacto o
    cambiarle la dirección de contacto (ver inbox.handle_reply), así que aceptar
    sin comprobar sería dejar esa puerta abierta a quien diera con la URL.
    """
    if not MAILGUN_WEBHOOK_SIGNING_KEY:
        return False, ("MAILGUN_WEBHOOK_SIGNING_KEY no está configurada: "
                       "no se puede comprobar la firma y no se acepta nada")
    if not (timestamp and token and signature):
        return False, "petición sin firma (faltan timestamp, token o signature)"

    # Ventana de tiempo: una petición legítima interceptada deja de servir al
    # rato, en vez de valer para siempre.
    try:
        edad = abs(time.time() - int(timestamp))
    except (TypeError, ValueError):
        return False, "la marca de tiempo de la firma no es un número"
    if edad > MAILGUN_WEBHOOK_TOLERANCE:
        return False, f"firma caducada ({int(edad)}s de antigüedad)"

    esperada = hmac.new(
        key=MAILGUN_WEBHOOK_SIGNING_KEY.encode("utf-8"),
        msg=f"{timestamp}{token}".encode("utf-8"),
        digestmod=hashlib.sha256,
    ).hexdigest()

    # compare_digest y no ==: comparar cadenas se para en el primer byte
    # distinto, y ese detalle basta para adivinar una firma a base de intentos.
    if not hmac.compare_digest(esperada, str(signature).strip()):
        return False, "firma inválida"
    return True, ""


# ── Correo entrante (Inbound Routes) ─────────────────────────────────────────

def parse_inbound(fields: dict) -> dict:
    """Saca de un formulario de Inbound Route lo que necesita inbox.py.

    Mailgun manda el correo ya desmontado —remitente, asunto, cuerpo en texto
    plano y las cabeceras originales—, así que aquí no hay que analizar MIME
    ninguno: eso ya lo hizo él. Devuelve:

        {sender, subject, body, recipient, headers}

    `body` sale de "body-plain", el cuerpo completo tal cual llegó. Se prefiere
    a "stripped-text" (que es lo mismo pero sin la parte citada) porque quitar
    la cita es justo lo que ya hace inbox._new_text, con sus propias marcas, y
    tener el texto entero permite además buscar la baja en todo el mensaje.
    """
    def campo(*nombres: str) -> str:
        for n in nombres:
            v = fields.get(n)
            if v:
                return str(v).strip()
        return ""

    # "sender" es la dirección del sobre (Return-Path) y "from" la cabecera con
    # el nombre delante. Se prefiere "sender" porque ya viene limpia.
    sender = campo("sender", "From", "from").lower()
    if "<" in sender and ">" in sender:
        sender = sender[sender.index("<") + 1:sender.index(">")].strip()

    return {
        "sender": sender,
        "subject": campo("Subject", "subject"),
        "body": campo("body-plain", "stripped-text"),
        "recipient": campo("recipient", "To", "to").lower(),
        "headers": _inbound_headers(fields),
    }


def _inbound_headers(fields: dict) -> dict:
    """Las cabeceras originales del correo, en un diccionario en minúsculas.

    Las usa inbox._is_autoreply para reconocer una respuesta automática
    (Auto-Submitted, Precedence, X-Autoreply…). Mailgun las manda dos veces:
    sueltas como campos del formulario, y todas juntas en "message-headers"
    como una lista JSON de pares. Se leen las dos, porque cuál llega depende de
    cómo esté montada la ruta.
    """
    import json

    headers = {}
    crudo = fields.get("message-headers")
    if crudo:
        try:
            for par in json.loads(crudo):
                if isinstance(par, (list, tuple)) and len(par) == 2:
                    headers[str(par[0]).strip().lower()] = str(par[1]).strip()
        except (ValueError, TypeError):
            pass

    # Los campos sueltos no pisan lo que ya viniera en message-headers.
    for nombre in ("Auto-Submitted", "Precedence", "X-Autoreply", "X-Autorespond",
                   "In-Reply-To", "References", "Message-Id", "Return-Path"):
        valor = fields.get(nombre) or fields.get(nombre.lower())
        if valor:
            headers.setdefault(nombre.lower(), str(valor).strip())
    return headers
