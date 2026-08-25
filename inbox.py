"""
inbox.py — detección automática de respuestas por IMAP.

Revisa el buzón, cruza los remitentes con la base de prospectos y actualiza
el estado. Además detecta solicitudes de baja en el texto de la respuesta y
las aplica al instante, que es una obligación legal (RGPD art. 21).

No borra ni mueve nada del buzón: solo lee.
"""
import email
import imaplib
import re
from email.header import decode_header, make_header
from datetime import datetime

from config import (
    IMAP_HOST, IMAP_PORT, IMAP_USER, IMAP_PASS, IMAP_FOLDER,
    UNSUBSCRIBE_KEYWORDS, REDIRECT_KEYWORDS, NON_CONTACT_LOCALPARTS,
    BLOCKED_DOMAINS, ORG_EMAIL, SMTP_USER,
)
import storage

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

# Dónde empieza el texto citado de nuestro propio correo. Todo lo que va a
# partir de aquí lo escribimos nosotros, así que no se mira al buscar el
# contacto al que nos derivan: si no, se "encontraría" nuestra propia
# dirección o la del pie legal en cada respuesta.
QUOTE_MARKERS = re.compile(
    r"^\s*(>|-{2,}\s*mensaje original|-{2,}\s*original message|"
    r"El .{0,120}escribi[oó]:|On .{0,120}wrote:|De:\s|From:\s|_{5,}|—$)",
    re.IGNORECASE | re.MULTILINE)


def _decode(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return str(value)


def _body_text(msg) -> str:
    """Extrae el texto plano del mensaje."""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                try:
                    charset = part.get_content_charset() or "utf-8"
                    return part.get_payload(decode=True).decode(charset, errors="replace")
                except Exception:
                    continue
        return ""
    try:
        charset = msg.get_content_charset() or "utf-8"
        return msg.get_payload(decode=True).decode(charset, errors="replace")
    except Exception:
        return ""


def _sender_email(msg) -> str:
    raw = _decode(msg.get("From", ""))
    match = re.search(r"[\w.+-]+@[\w.-]+\.\w+", raw)
    return match.group(0).lower() if match else ""


def _is_unsubscribe_request(subject: str, body: str) -> bool:
    """¿La respuesta pide la baja? Se mira el asunto y el inicio del cuerpo."""
    text = (subject + " " + body[:400]).lower()
    return any(kw in text for kw in UNSUBSCRIBE_KEYWORDS)


def _is_autoreply(msg, subject: str) -> bool:
    """Descarta respuestas automáticas (vacaciones, no-reply, rebotes)."""
    if msg.get("Auto-Submitted", "").lower() not in ("", "no"):
        return True
    if msg.get("X-Autoreply") or msg.get("X-Autorespond"):
        return True
    if msg.get("Precedence", "").lower() in ("bulk", "auto_reply", "junk"):
        return True
    auto_words = [
        "out of office", "fuera de la oficina", "ausente", "vacaciones",
        "respuesta automática", "automatic reply", "no-reply", "mailer-daemon",
        "undeliverable", "no se ha podido entregar", "delivery status",
    ]
    s = subject.lower()
    return any(w in s for w in auto_words)


# ── Derivación a la persona adecuada ─────────────────────────────────────────
# Cuando solo teníamos un buzón genérico, el primer correo pregunta a quién hay
# que dirigirse (contact_stage = "awaiting_redirect"). La respuesta a esa
# pregunta suele traer el contacto bueno: aquí se saca del texto y el prospecto
# pasa a "escalated", listo para recibir ya la carta de presentación de verdad.
# Ver storage.CONTACT_STAGES y compose.SYSTEM_PROMPT_REDIRECT.

def _new_text(body: str) -> str:
    """Solo lo que ha escrito quien responde, sin nuestro correo citado debajo."""
    match = QUOTE_MARKERS.search(body)
    return body[:match.start()] if match else body


def _mentions_redirect(text: str) -> bool:
    """¿El texto suena a "te paso con…", "escribe a…", "quien lleva esto es…"?"""
    low = text.lower()
    return any(kw in low for kw in REDIRECT_KEYWORDS)


def _prospect_domain(prospect: dict) -> str:
    email_addr = (prospect.get("email") or "").lower()
    if "@" in email_addr:
        return email_addr.split("@", 1)[1]
    return (prospect.get("domain") or "").lower().replace("www.", "")


def _usable_contact(candidate: str, prospect: dict) -> bool:
    """¿Se puede usar esa dirección como contacto nuevo?

    Aquí es donde se respetan las reglas de siempre: no se escribe a quien
    pidió la baja ni a un buzón personal de los dominios bloqueados, y una
    dirección de sistema (no-reply@, postmaster@) no es una persona.
    """
    if "@" not in candidate:
        return False
    local, _, domain = candidate.partition("@")
    if candidate == (prospect.get("email") or "").lower():
        return False                       # es el buzón que ya teníamos
    if candidate in {ORG_EMAIL.lower(), (SMTP_USER or "").lower(),
                     (IMAP_USER or "").lower()}:
        return False                       # nuestra propia dirección
    if local in NON_CONTACT_LOCALPARTS:
        return False
    if domain in BLOCKED_DOMAINS:
        return False                       # buzón personal: el proyecto no los toca
    if storage.is_suppressed(candidate):
        return False                       # ya pidió no recibir nada
    return True


def _find_redirect_email(text: str, prospect: dict, sender: str = "") -> str:
    """La dirección a la que nos derivan, o "" si la respuesta no da ninguna.

    Solo se acepta una dirección si además hay motivo para creer que es una
    derivación: o es del mismo dominio de la organización, o el texto lo dice
    con palabras ("te paso con…"). Sin ese segundo filtro bastaría con que
    alguien citara un correo cualquiera en su firma para desviar la campaña
    hacia una dirección que nadie nos ha dado.
    """
    fresh = _new_text(text)
    org_domain = _prospect_domain(prospect)
    says_redirect = _mentions_redirect(fresh)

    # Quien responde va primero: si escribe una persona distinta del buzón
    # genérico al que preguntamos, esa persona ES la respuesta a la pregunta.
    candidates = []
    if sender:
        candidates.append(sender.lower())
    candidates.extend(m.lower().strip(".") for m in EMAIL_RE.findall(fresh))

    seen = set()
    for cand in candidates:
        if cand in seen:
            continue
        seen.add(cand)
        if not _usable_contact(cand, prospect):
            continue
        same_org = bool(org_domain) and cand.endswith("@" + org_domain)
        if same_org or says_redirect:
            return cand
    return ""


def _escalate(prospect: dict, new_email: str, subject: str) -> bool:
    """Guarda el contacto nominal y deja el prospecto listo para la carta.

    Devuelve False si no se pudo (ya hay otra ficha con ese correo), en cuyo
    caso quien llama lo trata como una respuesta normal.
    """
    old_email = (prospect.get("email") or "").lower()

    clash = storage.find_by_email(new_email)
    if clash and clash["id"] != prospect["id"]:
        # Ese correo ya es de otra ficha. Ni se duplica ni se pisa: se anota
        # para que alguien lo mire y se sigue por el camino normal.
        storage.update_prospect(
            prospect["id"],
            notes=f"Derivación a {new_email}, pero ya existe la ficha "
                  f"#{clash['id']} con ese correo — revisar a mano")
        print(f"      ⚠ {new_email} ya está en la ficha #{clash['id']}, no se cambia")
        return False

    # stage vuelve a 0 porque a ESTA persona todavía no se le ha escrito: le
    # toca la carta de presentación, no el seguimiento número tres. Lo enviado
    # al buzón genérico sigue registrado en la tabla `sends`, con su fecha y su
    # dirección, así que el rastro de auditoría no se pierde.
    storage.set_contact_stage(
        prospect["id"], "escalated",
        email=new_email,
        stage=0,
        status="New",
        last_contacted=None,
        notes=f"Derivado por {old_email} a {new_email} — {subject[:100]}",
    )
    # La copia en memoria se pone al día también: si en la misma pasada llega
    # otro mensaje del mismo remitente, ya no vuelve a tratarse como derivación.
    prospect.update(email=new_email, contact_stage="escalated", stage=0,
                    status="New", last_contacted=None)
    return True


def handle_reply(prospect: dict, sender: str, subject: str, body: str) -> str:
    """Aplica una respuesta a un prospecto y devuelve qué se hizo con ella:
    "baja", "escalado" o "respuesta".

    Está separado del bucle IMAP a propósito: así la decisión —que es la parte
    con reglas legales dentro— se puede ejecutar y comprobar sin buzón.
    """
    org = prospect.get("organisation", sender)

    # 1) ¿Pide la baja? Prioridad absoluta.
    if _is_unsubscribe_request(subject, body):
        storage.suppress(sender, "solicitó baja por respuesta al correo")
        storage.update_prospect(prospect["id"], status="Unsubscribed",
                                replied_at=storage.now(),
                                notes=f"BAJA solicitada: {subject[:120]}")
        print(f"  ⊘ BAJA — {org} ({sender}) → suprimido")
        return "baja"

    # 2) ¿Es la respuesta a "¿con quién hablo?" y trae un contacto?
    if (prospect.get("contact_stage") or "") == "awaiting_redirect":
        old_email = prospect.get("email")   # _escalate lo cambia; se guarda para el aviso
        new_email = _find_redirect_email(body, prospect, sender)
        if new_email and _escalate(prospect, new_email, subject):
            print(f"  → DERIVACIÓN — {org}: {old_email} → {new_email}")
            print(f"      pendiente de carta de presentación al contacto nuevo")
            return "escalado"
        if _mentions_redirect(_new_text(body)):
            # Hablan de reenviar pero no dan dirección utilizable. No se
            # inventa nada: se trata como respuesta normal y se avisa.
            print(f"      ↪ menciona un reenvío pero sin correo aprovechable — revisar")

    # 3) Respuesta normal
    storage.update_prospect(prospect["id"], status="Replied",
                            replied_at=storage.now(),
                            notes=f"Respondió: {subject[:120]}")
    print(f"  ✓ RESPUESTA — {org} ({sender})")
    print(f"      asunto: {subject[:70]}")
    return "respuesta"


def check_replies(mark_seen: bool = False, limit: int = 200) -> dict:
    """Revisa el buzón y actualiza estados.

    Devuelve un resumen:
    {respuestas, derivaciones, bajas, no_reconocidos, revisados}
    """
    if not all([IMAP_HOST, IMAP_USER, IMAP_PASS]):
        print("IMAP no configurado (IMAP_HOST / IMAP_USER / IMAP_PASS en .env)")
        return {}

    storage.init_db()

    # Mapa correo -> prospecto, solo de los que ya hemos contactado
    contacted = {p["email"]: p for p in storage.get_prospects() if (p.get("stage") or 0) > 0}
    if not contacted:
        print("Todavía no hay contactos enviados, nada que cruzar")
        return {}

    # Mapa dominio -> prospecto, solo para los que están esperando que les
    # digan con quién hablar. A esa pregunta lo normal es que conteste la
    # propia persona desde SU dirección, que no es la que teníamos: sin esto
    # su respuesta se contaría como "no reconocida" y se perdería justo el
    # contacto que estábamos buscando. Se limita a esa vía para no cruzar por
    # dominio correos de campañas que no lo han pedido.
    awaiting = {}
    for p in contacted.values():
        if (p.get("contact_stage") or "") == "awaiting_redirect":
            awaiting.setdefault(_prospect_domain(p), p)

    print(f"Conectando a {IMAP_HOST}…")
    try:
        server = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT)
        server.login(IMAP_USER, IMAP_PASS)
        server.select(IMAP_FOLDER)
    except Exception as e:
        print(f"Error de conexión IMAP: {e}")
        return {}

    # Solo mensajes no leídos, para no reprocesar todo el buzón cada vez
    status, data = server.search(None, "UNSEEN")
    if status != "OK":
        print("No se pudo leer el buzón")
        server.logout()
        return {}

    ids = data[0].split()[-limit:]
    print(f"{len(ids)} mensajes sin leer que revisar\n")

    replies = unsubs = unknown = escalated = 0

    for msg_id in ids:
        # BODY.PEEK no marca como leído; BODY sí
        fetch_cmd = "(RFC822)" if mark_seen else "(BODY.PEEK[])"
        status, msg_data = server.fetch(msg_id, fetch_cmd)
        if status != "OK" or not msg_data or not msg_data[0]:
            continue

        msg = email.message_from_bytes(msg_data[0][1])
        sender = _sender_email(msg)
        subject = _decode(msg.get("Subject", ""))

        if not sender:
            continue

        prospect = contacted.get(sender)
        if not prospect and "@" in sender:
            # Escribe alguien de la casa desde su propia dirección, a un
            # prospecto que justo esperaba saber con quién hablar.
            prospect = awaiting.get(sender.split("@", 1)[1])
        if not prospect:
            unknown += 1
            continue

        body = _body_text(msg)

        if _is_autoreply(msg, subject):
            print(f"  ↩ respuesta automática de {sender}, se ignora")
            continue

        # El dominio se lee ANTES: al escalar cambia el correo del prospecto,
        # y con él la clave con la que entró en el mapa.
        domain_before = _prospect_domain(prospect)

        outcome = handle_reply(prospect, sender, subject, body)
        if outcome == "baja":
            unsubs += 1
            awaiting.pop(domain_before, None)
        elif outcome == "escalado":
            escalated += 1
            awaiting.pop(domain_before, None)
        else:
            replies += 1

    server.logout()

    summary = {
        "respuestas": replies,
        "derivaciones": escalated,
        "bajas": unsubs,
        "no_reconocidos": unknown,
        "revisados": len(ids),
    }
    print(f"\n{summary}")
    return summary


def mark_no_reply(days: int = 21) -> int:
    """Marca como 'No reply' los contactos que agotaron los seguimientos
    y llevan X días en silencio. Da una foto realista del embudo."""
    from datetime import timedelta
    from config import MAX_FOLLOWUPS

    storage.init_db()
    changed = 0
    for p in storage.get_prospects():
        stage = int(p.get("stage") or 0)
        if stage <= MAX_FOLLOWUPS:
            continue                      # aún quedan seguimientos por enviar
        # "Bounced" queda fuera a propósito: el correo no llegó nunca, así que
        # llamarlo "no contestaron" seria contar mal el embudo. Ver webhook_handler.py.
        if p.get("replied_at") or p.get("status") in ("Replied", "Unsubscribed",
                                                      "No reply", "Bounced"):
            continue
        last = p.get("last_contacted")
        if not last:
            continue
        try:
            last_dt = datetime.fromisoformat(last)
        except ValueError:
            continue
        if datetime.utcnow() - last_dt >= timedelta(days=days):
            storage.update_prospect(p["id"], status="No reply")
            changed += 1
    print(f"{changed} contactos marcados como 'No reply'")
    return changed
