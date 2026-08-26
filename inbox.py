"""
inbox.py — qué hacer con una respuesta de un prospecto.

Cruza al remitente con la base de prospectos y actualiza el estado. Detecta
solicitudes de baja en el texto y las aplica al instante, que es una obligación
legal (RGPD art. 21), y reconoce las derivaciones ("te paso con…") para saltar
del buzón genérico a la persona que lleva el tema.

De dónde salen las respuestas: las empuja Mailgun. Cuando alguien contesta a un
correo nuestro, una **Inbound Route** de Mailgun manda ese correo por HTTP a
webhook_handler.py (ruta /mailgun/inbound), que lo desmonta y llama aquí a
process_inbound(). Antes esto se hacía al revés —sondeando un buzón por IMAP
cada tantas horas—, y ese camino se ha retirado: dependía de las credenciales
de una cuenta de correo concreta, y las respuestas tardaban en verse lo que
tardara en pasar el siguiente sondeo. Ahora llegan en el momento.

Lo que decide qué se hace con cada respuesta (handle_reply y compañía) no ha
cambiado con la mudanza: es la parte con reglas legales dentro, y sigue siendo
la misma, ejecutable y comprobable sin buzón y sin webhook.
"""
import re
from datetime import datetime

from config import (
    UNSUBSCRIBE_KEYWORDS, REDIRECT_KEYWORDS, NON_CONTACT_LOCALPARTS,
    BLOCKED_DOMAINS, ORG_EMAIL, SMTP_USER, MAILGUN_DOMAIN, MAILGUN_REPLY_TO,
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


def _is_unsubscribe_request(subject: str, body: str) -> bool:
    """¿La respuesta pide la baja? Se mira el asunto y el inicio del cuerpo."""
    text = (subject + " " + body[:400]).lower()
    return any(kw in text for kw in UNSUBSCRIBE_KEYWORDS)


def _is_autoreply(headers: dict, subject: str) -> bool:
    """Descarta respuestas automáticas (vacaciones, no-reply, rebotes).

    `headers` es un diccionario con los nombres en minúsculas, tal y como lo
    arma mailgun._inbound_headers. Antes se le pasaba el objeto de la librería
    `email` que salía del buzón IMAP; el criterio es exactamente el mismo, sólo
    cambia de dónde se leen las cabeceras.
    """
    headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    if headers.get("auto-submitted", "").lower() not in ("", "no"):
        return True
    if headers.get("x-autoreply") or headers.get("x-autorespond"):
        return True
    if headers.get("precedence", "").lower() in ("bulk", "auto_reply", "junk"):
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
                     (MAILGUN_REPLY_TO or "").lower()}:
        return False                       # nuestra propia dirección
    if MAILGUN_DOMAIN and domain == MAILGUN_DOMAIN.lower():
        return False                       # una dirección de nuestro propio
                                           # dominio de envío: es nuestra, no
                                           # un contacto de la organización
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
        print(f"      WARN: {new_email} ya está en la ficha #{clash['id']}, no se cambia")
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

    Está separado de por dónde llega el correo a propósito: así la decisión
    —que es la parte con reglas legales dentro— se puede ejecutar y comprobar
    sin webhook ninguno. Sobrevivió intacta al cambio de IMAP a Mailgun, que es
    justo la ventaja de tenerla aparte.
    """
    org = prospect.get("organisation", sender)

    # 1) ¿Pide la baja? Prioridad absoluta.
    if _is_unsubscribe_request(subject, body):
        storage.suppress(sender, "solicitó baja por respuesta al correo")
        storage.update_prospect(prospect["id"], status="Unsubscribed",
                                replied_at=storage.now(),
                                notes=f"BAJA solicitada: {subject[:120]}")
        print(f"  BAJA: {org} ({sender}) — suprimido")
        return "baja"

    # 2) ¿Es la respuesta a "¿con quién hablo?" y trae un contacto?
    if (prospect.get("contact_stage") or "") == "awaiting_redirect":
        old_email = prospect.get("email")   # _escalate lo cambia; se guarda para el aviso
        new_email = _find_redirect_email(body, prospect, sender)
        if new_email and _escalate(prospect, new_email, subject):
            print(f"  DERIVACION: {org}: {old_email} -> {new_email}")
            print(f"      pendiente de carta de presentación al contacto nuevo")
            return "escalado"
        if _mentions_redirect(_new_text(body)):
            # Hablan de reenviar pero no dan dirección utilizable. No se
            # inventa nada: se trata como respuesta normal y se avisa.
            print(f"      NOTA: menciona un reenvio pero sin correo aprovechable")

    # 3) Respuesta normal
    storage.update_prospect(prospect["id"], status="Replied",
                            replied_at=storage.now(),
                            notes=f"Respondió: {subject[:120]}")
    print(f"  RESPUESTA: {org} ({sender})")
    print(f"      asunto: {subject[:70]}")
    return "respuesta"


# ── Entrada: una respuesta que acaba de llegar ───────────────────────────────
# Aquí entra lo que empuja Mailgun. Antes, en su lugar, había un check_replies()
# que abría una conexión IMAP, buscaba los mensajes sin leer y los desmontaba
# uno a uno. Eso se ha retirado entero: la parte de "qué mensajes hay" la hace
# ahora Mailgun, y de este lado sólo queda "qué hago con éste".


def _find_prospect(sender: str) -> dict | None:
    """El prospecto al que corresponde un remitente, o None si no es de nadie.

    Dos formas de encontrarlo, en este orden:

    1. Por su dirección exacta, si es alguien a quien ya hemos escrito. El
       filtro de "ya contactado" (stage > 0) importa: sin él, una ficha recién
       importada a la que todavía no se ha escrito podría marcarse como
       "Replied" por un correo que no responde a nada nuestro.

    2. Por dominio, y sólo para los que están esperando que les digan con quién
       hablar (contact_stage = "awaiting_redirect"). A esa pregunta lo normal es
       que conteste la propia persona desde SU dirección, que no es la que
       teníamos: sin este segundo intento su respuesta se contaría como "no
       reconocida" y se perdería justo el contacto que buscábamos. Se limita a
       esa vía para no cruzar por dominio correos de campañas que no lo han
       pedido.
    """
    sender = (sender or "").lower().strip()
    if "@" not in sender:
        return None

    directo = storage.find_by_email(sender)
    if directo and int(directo.get("stage") or 0) > 0:
        return directo

    dominio = sender.split("@", 1)[1]
    for p in storage.get_prospects():
        if (p.get("contact_stage") or "") != "awaiting_redirect":
            continue
        if int(p.get("stage") or 0) <= 0:
            continue
        if _prospect_domain(p) == dominio:
            return p
    return None


def process_inbound(sender: str, subject: str, body: str,
                    headers: dict | None = None) -> dict:
    """Procesa UNA respuesta entrante y dice qué se hizo con ella.

    Es el punto de entrada del webhook de correo entrante de Mailgun, y el
    único sitio por el que entra una respuesta desde que se retiró el sondeo
    IMAP. Devuelve siempre un diccionario, nunca levanta por un mensaje raro:

        {"outcome": "baja" | "escalado" | "respuesta" | "automatica" |
                    "desconocido" | "invalido",
         "prospect_id": int | None,
         "organisation": str,
         "detail": str}

    Los outcomes que no son de las tres primeras clases no tocan nada de la
    base de datos. "desconocido" es lo normal cuando escribe alguien que no
    está en la campaña —la dirección del webhook es pública—, y por eso no se
    trata como un error.
    """
    storage.init_db()

    sender = (sender or "").lower().strip()
    subject = subject or ""
    body = body or ""

    if "@" not in sender:
        return {"outcome": "invalido", "prospect_id": None, "organisation": "",
                "detail": "mensaje entrante sin remitente utilizable"}

    # Las automáticas se descartan ANTES de buscar el prospecto: un aviso de
    # vacaciones no es una respuesta, y darle estado "Replied" a quien tiene el
    # autorresponder puesto falsearía el embudo entero.
    if _is_autoreply(headers or {}, subject):
        return {"outcome": "automatica", "prospect_id": None, "organisation": "",
                "detail": f"respuesta automática de {sender}, se ignora"}

    prospect = _find_prospect(sender)
    if not prospect:
        return {"outcome": "desconocido", "prospect_id": None, "organisation": "",
                "detail": f"{sender} no corresponde a ningún contacto de la campaña"}

    org = prospect.get("organisation") or sender
    outcome = handle_reply(prospect, sender, subject, body)
    return {"outcome": outcome, "prospect_id": prospect["id"],
            "organisation": org,
            "detail": f"{outcome} — {org} ({sender}): {subject[:70]}"}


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
