"""
send.py — envío de correo con límites de seguridad.

El correo sale por la API de Mailgun, por la de Brevo o por SMTP, según
EMAIL_TRANSPORT. Cambia CÓMO viaja el mensaje, nada más: las reglas de a quién
se escribe y cuándo son las mismas para las tres vías, porque se comprueban en
send_one() antes de elegir transporte.

Por qué una API y no SMTP a secas: devuelve un identificador por mensaje y
después avisa por webhook de si se entregó, rebotó o lo marcaron como spam. Por
SMTP eso no llega, así que un correo a una dirección que ya no existe se
quedaba indistinguible de uno que nadie contestó. Ver webhook_handler.py.

Mailgun es además la vía por la que vuelven las RESPUESTAS (Inbound Routes),
que antes se buscaban sondeando un buzón por IMAP; por eso es la preferida
cuando EMAIL_TRANSPORT vale "auto". Brevo se queda entero, sin tocar, para
poder volver a él con sólo cambiar el ajuste.

Protecciones que NO se pueden desactivar por accidente:
  · Modo simulación por defecto (hay que pasar --send explícitamente)
  · Tope diario de correos
  · Pausa mínima entre envíos
  · Comprobación de lista de bajas antes de CADA envío
  · No se reescribe a un buzón genérico cuya vía ya se dio por agotada
  · Cabecera List-Unsubscribe (RFC 8058) además del enlace en el cuerpo
"""
import smtplib
import time
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate, make_msgid

import requests

from config import (
    SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS,
    ORG_NAME, ORG_EMAIL, UNSUBSCRIBE_URL,
    MAX_EMAILS_PER_DAY, MIN_SECONDS_BETWEEN_EMAILS, MAX_FOLLOWUPS, DEMO_MODE,
    EMAIL_TRANSPORT, BREVO_API_KEY, BREVO_API_URL, BREVO_TIMEOUT,
    MAILGUN_API_KEY, MAILGUN_DOMAIN,
)
import mailgun
import storage


class SendLimitReached(Exception):
    pass


def _next_contact_stage(current: str | None, stage_sent: int) -> str | None:
    """Por dónde sigue la vía de escalado después de enviar este correo.

    Vive aquí, y no en quien lanza el envío, por lo mismo que la lista de
    bajas: es el punto por el que pasa TODO envío —la línea de comandos, el
    panel, `daily`— y así ninguno de esos caminos puede dejar el estado a
    medias. Un prospecto con correo directo tiene current a None y sale por la
    primera línea sin tocarse. Ver storage.CONTACT_STAGES.
    """
    if not current:
        return None                        # correo directo: esta vía no le aplica

    if current == "generic_outreach":
        return "awaiting_redirect"         # preguntado; a ver si contestan quién es

    if current == "awaiting_redirect":
        # Si este era el último seguimiento permitido, el buzón genérico no ha
        # dado nada y se cierra la vía: no se vuelve a escribir por ahí.
        return "awaiting_redirect" if stage_sent <= MAX_FOLLOWUPS else "channel_exhausted"

    if current == "escalated":
        return "followup_pending"          # ya tiene la carta; ahora, seguimientos

    return current                         # followup_pending / channel_exhausted


# ── Transporte ───────────────────────────────────────────────────────────────
# Las dos vías reciben lo mismo (destinatario, asunto, cuerpo) y devuelven lo
# mismo: (se_envió, id_del_mensaje, error). Así send_one no sabe ni le importa
# por dónde ha salido, y las comprobaciones de seguridad son las mismas para
# las dos porque están antes de este punto.

class TransportNotConfigured(RuntimeError):
    """Falta la clave o las credenciales. No es culpa del destinatario: se
    corta el lote entero en vez de apuntar 40 fallos idénticos."""


# Un valor explícito manda aunque falte la clave: así el fallo sale claro
# ("falta MAILGUN_API_KEY") en vez de irse callando por otra vía y que alguien
# descubra tres días después que la campaña salió por donde no debía.
EXPLICIT_TRANSPORTS = ("mailgun", "brevo", "smtp")


def active_transport() -> str:
    """"mailgun", "brevo" o "smtp", según EMAIL_TRANSPORT y lo que haya puesto.

    En "auto" manda Mailgun: es la vía a la que se está migrando y la única que
    además recibe las respuestas. Brevo queda de segunda —sigue funcionando tal
    cual si aún hay clave suya y no de Mailgun— y el SMTP de siempre, de última.
    """
    if EMAIL_TRANSPORT in EXPLICIT_TRANSPORTS:
        return EMAIL_TRANSPORT
    if MAILGUN_API_KEY and MAILGUN_DOMAIN:
        return "mailgun"
    if BREVO_API_KEY:
        return "brevo"
    return "smtp"


def _unsubscribe_headers() -> dict:
    """Cabeceras de baja en un clic (RFC 8058).

    Las comparten las dos vías a propósito: si solo las pusiera una, el correo
    saldría peor identificado según por dónde se enviara.
    """
    return {
        "List-Unsubscribe": f"<{UNSUBSCRIBE_URL}>, <mailto:{ORG_EMAIL}?subject=BAJA>",
        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
        "Auto-Submitted": "auto-generated",
    }


def _build_message(to_email: str, subject: str, body: str):
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = formataddr((ORG_NAME, ORG_EMAIL))
    msg["To"] = to_email
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid()
    msg["Reply-To"] = ORG_EMAIL
    for name, value in _unsubscribe_headers().items():
        msg[name] = value
    return msg


def _send_via_smtp(to_email: str, subject: str, body: str) -> tuple[bool, str, str]:
    """Vía de siempre. Devuelve (ok, message_id, error)."""
    if not all([SMTP_HOST, SMTP_USER, SMTP_PASS]):
        raise TransportNotConfigured("Faltan credenciales SMTP en .env")

    msg = _build_message(to_email, subject, body)
    # El Message-ID lo generamos nosotros: se guarda igual que el de Brevo,
    # para poder seguir el rastro de un correo concreto también por esta vía.
    message_id = msg["Message-ID"]
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as server:
            server.starttls()
            server.login(SMTP_USER, SMTP_PASS)
            server.send_message(msg)
        return True, message_id, ""
    except smtplib.SMTPAuthenticationError as e:
        raise TransportNotConfigured(f"SMTP rechazó las credenciales: {e}") from e
    except Exception as e:
        return False, "", str(e)


def _send_via_brevo(to_email: str, subject: str, body: str) -> tuple[bool, str, str]:
    """API transaccional de Brevo. Devuelve (ok, messageId, error).

    Se manda solo textContent, que es lo que redacta compose.py: un correo de
    primer contacto en texto plano se parece más a uno escrito a mano y pasa
    mejor los filtros que el mismo mensaje maquetado en HTML.
    """
    if not BREVO_API_KEY:
        raise TransportNotConfigured(
            "Falta BREVO_API_KEY en .env (o pon EMAIL_TRANSPORT=smtp para usar SMTP)")

    payload = {
        "sender": {"name": ORG_NAME, "email": ORG_EMAIL},
        "to": [{"email": to_email}],
        "replyTo": {"email": ORG_EMAIL, "name": ORG_NAME},
        "subject": subject,
        "textContent": body,
        "headers": _unsubscribe_headers(),
        # La etiqueta vuelve en el webhook: sirve para distinguir de un vistazo
        # los eventos de esta campaña de los de cualquier otro correo de la cuenta.
        "tags": ["prospeccion"],
    }
    try:
        resp = requests.post(
            BREVO_API_URL,
            json=payload,
            headers={"api-key": BREVO_API_KEY,
                     "accept": "application/json",
                     "content-type": "application/json"},
            timeout=BREVO_TIMEOUT,
        )
    except requests.RequestException as e:
        return False, "", f"no se pudo contactar con Brevo: {e}"

    # 401/403 no es un problema de este destinatario sino de la configuración:
    # se levanta para que el lote pare en el primero en vez de quemar la lista.
    if resp.status_code in (401, 403):
        raise TransportNotConfigured(
            f"Brevo rechazó la clave (HTTP {resp.status_code}): {resp.text[:200]}")

    if resp.status_code not in (200, 201, 202):
        return False, "", f"Brevo devolvió HTTP {resp.status_code}: {resp.text[:200]}"

    try:
        data = resp.json()
    except ValueError:
        return False, "", f"Brevo devolvió algo que no es JSON: {resp.text[:200]}"

    # Aceptado = viene messageId. Sin él no hay forma de casar el webhook
    # después, así que se trata como fallo aunque el HTTP fuera 201.
    message_id = data.get("messageId") or ""
    if not message_id and isinstance(data.get("messageIds"), list) and data["messageIds"]:
        message_id = data["messageIds"][0]
    if not message_id:
        return False, "", f"Brevo aceptó pero no devolvió messageId: {str(data)[:200]}"

    return True, str(message_id), ""


def _send_via_mailgun(to_email: str, subject: str, body: str) -> tuple[bool, str, str]:
    """API de Mailgun. Devuelve (ok, id, error), igual que las otras dos vías.

    Aquí sólo se adapta: quien habla con Mailgun es mailgun.py. Lo único propio
    de este sitio es traducir su excepción a TransportNotConfigured, que es la
    que send_batch entiende como "para el lote, esto no lo arregla el siguiente
    destinatario".

    Las cabeceras de baja son literalmente las mismas que usan Brevo y SMTP
    —salen de _unsubscribe_headers()—, así que el correo va igual de bien
    identificado salga por donde salga.
    """
    try:
        return mailgun.send_message(to_email, subject, body, _unsubscribe_headers())
    except mailgun.MailgunNotConfigured as e:
        raise TransportNotConfigured(str(e)) from e


_TRANSPORTS = {"mailgun": _send_via_mailgun, "brevo": _send_via_brevo,
               "smtp": _send_via_smtp}


def send_one(prospect: dict, subject: str, body: str, dry_run: bool = True) -> bool:
    email = (prospect.get("email") or "").lower().strip()
    pid = prospect.get("id")

    # Sin destinatario no hay envío que valga. Un prospecto registrado sin
    # buzón (status "Manual follow-up required") está en el sistema para que
    # una persona le busque el contacto, no para escribirle: espera a alguien,
    # no a un lote. Las colas ya lo dejan fuera con get_prospects(sendable=True),
    # pero eso protege a quien pasa por ellas; esto protege también a quien
    # llame aquí directamente desde un script o desde la consola.
    if not email:
        print(f"  SKIP: {prospect.get('organisation', '?')}: sin dirección de "
              f"correo, no se envía (pendiente de gestión manual)")
        return False

    # 0) Modo demostración: se fuerza la simulación pase lo que pase. Va aquí,
    # en el punto por el que pasa todo envío, y no en la interfaz: esconder el
    # botón evita el clic accidental, pero esto evita también el resto de
    # caminos (línea de comandos, `daily`, un script de alguien). Enviar un
    # correo no se puede deshacer, así que la puerta se cierra donde está la
    # cerradura.
    if DEMO_MODE and not dry_run:
        print(f"  [DEMO] envío real bloqueado — se simula el envío a {email}")
        dry_run = True

    # 1) Lista de bajas — se comprueba SIEMPRE, justo antes de enviar
    if storage.is_suppressed(email):
        print(f"  SKIP: {email} está en la lista de bajas, se omite")
        return False

    # 2) Vía agotada: se preguntó al buzón genérico todas las veces
    # permitidas y nunca dijeron con quién hablar. Igual que la lista de
    # bajas, se comprueba aquí y no solo al elegir a quién escribir.
    if (prospect.get("contact_stage") or "") == "channel_exhausted":
        print(f"  SKIP: {email}: agotada la vía del buzón genérico, se omite")
        return False

    # 3) Tope diario
    if storage.sends_today() >= MAX_EMAILS_PER_DAY:
        raise SendLimitReached(
            f"Alcanzado el tope diario de {MAX_EMAILS_PER_DAY} correos")

    if dry_run:
        print(f"  [SIMULACIÓN] enviaría a {email} por {active_transport()} — «{subject}»")
        return True

    # 4) Fuera ya de las reglas: solo queda cómo se transmite. Las dos vías
    # tienen exactamente los mismos filtros delante, los de arriba.
    transport = active_transport()
    ok, message_id, error = _TRANSPORTS[transport](email, subject, body)

    stage_sent = prospect.get("stage", 0) + 1
    if ok:
        storage.log_send(pid, email, stage_sent, subject, body, "sent",
                         provider=transport, provider_message_id=message_id)
        print(f"  OK: enviado a {email} [{transport}] id={storage.normalise_message_id(message_id)}")
        return True

    storage.log_send(pid, email, stage_sent, subject, body, "error", error,
                     provider=transport)
    print(f"  ERROR: {email} [{transport}]: {error}")
    return False


def send_batch(prospects: list[dict], composer, dry_run: bool = True) -> dict:
    """Envía a una lista de prospectos respetando las pausas."""
    sent = failed = skipped = 0

    for i, p in enumerate(prospects):
        stage = int(p.get("stage", 0)) + 1
        print(f"[{i+1}/{len(prospects)}] {p.get('organisation','?')} ({p.get('email')})")

        try:
            email_content = composer(p, stage)
        except Exception as e:
            print(f"  ERROR: no se pudo redactar el correo: {e}")
            failed += 1
            continue

        try:
            ok = send_one(p, email_content["subject"], email_content["body"], dry_run)
        except SendLimitReached as e:
            print(f"\nWARN: {e}. Continúa mañana.")
            break
        except TransportNotConfigured as e:
            # No es un problema de este destinatario: al siguiente le pasaría
            # lo mismo. Se para el lote y se dice qué falta.
            print(f"\nWARN: {e}")
            print("  Lote detenido: no se ha enviado nada más.")
            break

        if ok:
            sent += 1
            if not dry_run:
                done = {"stage": stage, "status": "Contacted",
                        "last_contacted": storage.now()}
                current = p.get("contact_stage") or None
                if current:
                    # Va por la vía del buzón genérico: el salto de estado se
                    # escribe junto al resto, en la misma operación.
                    nxt = _next_contact_stage(current, stage)
                    storage.set_contact_stage(p["id"], nxt, **done)
                    p["contact_stage"] = nxt
                else:
                    storage.update_prospect(p["id"], **done)
        else:
            skipped += 1

        # Pausa entre envíos (no en simulación, para poder revisar rápido)
        if not dry_run and i < len(prospects) - 1:
            time.sleep(MIN_SECONDS_BETWEEN_EMAILS)

    return {"enviados": sent, "fallidos": failed, "omitidos": skipped}
