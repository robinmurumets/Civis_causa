"""
send.py — envío por SMTP con límites de seguridad.

Protecciones que NO se pueden desactivar por accidente:
  · Modo simulación por defecto (hay que pasar --send explícitamente)
  · Tope diario de correos
  · Pausa mínima entre envíos
  · Comprobación de lista de bajas antes de CADA envío
  · Cabecera List-Unsubscribe (RFC 8058) además del enlace en el cuerpo
"""
import smtplib
import time
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate, make_msgid

from config import (
    SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS,
    ORG_NAME, ORG_EMAIL, UNSUBSCRIBE_URL,
    MAX_EMAILS_PER_DAY, MIN_SECONDS_BETWEEN_EMAILS, DEMO_MODE,
)
import storage


class SendLimitReached(Exception):
    pass


def _build_message(to_email: str, subject: str, body: str):
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = formataddr((ORG_NAME, ORG_EMAIL))
    msg["To"] = to_email
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid()
    msg["Reply-To"] = ORG_EMAIL
    # Baja en un clic — obligatorio de facto para buena reputación de envío
    msg["List-Unsubscribe"] = f"<{UNSUBSCRIBE_URL}>, <mailto:{ORG_EMAIL}?subject=BAJA>"
    msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    msg["Auto-Submitted"] = "auto-generated"
    return msg


def send_one(prospect: dict, subject: str, body: str, dry_run: bool = True) -> bool:
    email = (prospect.get("email") or "").lower().strip()
    pid = prospect.get("id")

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
        print(f"  ⊘ {email} está en la lista de bajas, se omite")
        return False

    # 2) Tope diario
    if storage.sends_today() >= MAX_EMAILS_PER_DAY:
        raise SendLimitReached(
            f"Alcanzado el tope diario de {MAX_EMAILS_PER_DAY} correos")

    if dry_run:
        print(f"  [SIMULACIÓN] enviaría a {email} — «{subject}»")
        return True

    if not all([SMTP_HOST, SMTP_USER, SMTP_PASS]):
        raise RuntimeError("Faltan credenciales SMTP en .env")

    msg = _build_message(email, subject, body)
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as server:
            server.starttls()
            server.login(SMTP_USER, SMTP_PASS)
            server.send_message(msg)
        storage.log_send(pid, email, prospect.get("stage", 0) + 1, subject, body, "sent")
        print(f"  ✓ enviado a {email}")
        return True
    except Exception as e:
        storage.log_send(pid, email, prospect.get("stage", 0) + 1,
                         subject, body, "error", str(e))
        print(f"  ✗ error con {email}: {e}")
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
            print(f"  ✗ no se pudo redactar: {e}")
            failed += 1
            continue

        try:
            ok = send_one(p, email_content["subject"], email_content["body"], dry_run)
        except SendLimitReached as e:
            print(f"\n⚠ {e}. Continúa mañana.")
            break

        if ok:
            sent += 1
            if not dry_run:
                storage.update_prospect(
                    p["id"], stage=stage, status="Contacted",
                    last_contacted=storage.now())
        else:
            skipped += 1

        # Pausa entre envíos (no en simulación, para poder revisar rápido)
        if not dry_run and i < len(prospects) - 1:
            time.sleep(MIN_SECONDS_BETWEEN_EMAILS)

    return {"enviados": sent, "fallidos": failed, "omitidos": skipped}
