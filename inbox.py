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
    UNSUBSCRIBE_KEYWORDS,
)
import storage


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


def check_replies(mark_seen: bool = False, limit: int = 200) -> dict:
    """Revisa el buzón y actualiza estados.

    Devuelve un resumen: {respuestas, bajas, no_reconocidos, revisados}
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

    replies = unsubs = unknown = 0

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
        if not prospect:
            unknown += 1
            continue

        body = _body_text(msg)

        if _is_autoreply(msg, subject):
            print(f"  ↩ respuesta automática de {sender}, se ignora")
            continue

        org = prospect.get("organisation", sender)

        # 1) ¿Pide la baja? Prioridad absoluta.
        if _is_unsubscribe_request(subject, body):
            storage.suppress(sender, "solicitó baja por respuesta al correo")
            storage.update_prospect(prospect["id"], status="Unsubscribed",
                                    replied_at=storage.now(),
                                    notes=f"BAJA solicitada: {subject[:120]}")
            unsubs += 1
            print(f"  ⊘ BAJA — {org} ({sender}) → suprimido")
            continue

        # 2) Respuesta normal
        storage.update_prospect(prospect["id"], status="Replied",
                                replied_at=storage.now(),
                                notes=f"Respondió: {subject[:120]}")
        replies += 1
        print(f"  ✓ RESPUESTA — {org} ({sender})")
        print(f"      asunto: {subject[:70]}")

    server.logout()

    summary = {
        "respuestas": replies,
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
        if p.get("replied_at") or p.get("status") in ("Replied", "Unsubscribed", "No reply"):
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
