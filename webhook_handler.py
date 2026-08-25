"""
webhook_handler.py — recibe los avisos de Brevo sobre lo que pasa con cada correo.

Brevo avisa por HTTP de si un mensaje se entregó, rebotó, lo marcaron como spam
o el buzón lo bloqueó. Ese aviso trae el mismo identificador que devolvió la API
al enviarlo (ver send.py), así que se puede casar con el envío exacto y, por él,
con el prospecto.

Para qué sirve: hasta ahora un correo a una dirección que ya no existe acababa
igual que uno que nadie contestó — "No reply" a los 21 días. Son dos cosas muy
distintas: una es que no les interesó, la otra es que el correo nunca llegó a
ninguna parte. Con esto, un rebote permanente queda marcado como "Bounced" y la
dirección deja de recibir nada.

Se levanta con:
    python main.py webhook --port 8080
    python webhook_handler.py --port 8080

y en Brevo se registra la URL pública que apunte aquí. Si hay
BREVO_WEBHOOK_SECRET configurado, la URL debe llevarlo:
    https://tu-dominio/brevo?token=EL_SECRETO

El servidor es el de la librería estándar a propósito: esto recibe unos pocos
avisos al día y no merece meter una dependencia web en el proyecto.
"""
import argparse
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse, parse_qs

from config import BREVO_WEBHOOK_SECRET, WEBHOOK_PORT
import storage


# ── Qué significa cada evento ────────────────────────────────────────────────
# Brevo manda muchos tipos. Aquí solo importan los que cambian lo que se puede
# hacer con esa dirección; el resto se apunta en el envío y ya está.
#
#   TERMINAL      la dirección no sirve o no nos quiere: se deja de escribir.
#   INFORMATIVO   se anota en el envío, pero el prospecto sigue su curso.

# Rebote permanente o bloqueo: el correo no llegará nunca. Se suprime la
# dirección — insistir con un buzón que rebota estropea la reputación de
# envío y hace que los correos buenos acaben en spam.
HARD_EVENTS = {
    "hard_bounce": ("Bounced", "rebote permanente"),
    "invalid_email": ("Bounced", "dirección inválida"),
    "blocked": ("Bounced", "bloqueado por el destinatario"),
    "error": ("Bounced", "error permanente del proveedor"),
}

# Quejas y bajas: es una negativa explícita. Manda igual que una respuesta con
# la palabra BAJA (RGPD art. 21), así que se atiende igual de rápido.
OPTOUT_EVENTS = {
    "spam": ("Unsubscribed", "marcado como spam por el destinatario"),
    "unsubscribed": ("Unsubscribed", "baja desde el enlace del correo"),
    "list_addition": (None, ""),   # ruido de Brevo, no aplica aquí
}

# Todo lo demás (delivered, soft_bounce, opened, click, deferred…) se guarda en
# el envío y no toca al prospecto. Un soft_bounce es temporal —buzón lleno, por
# ejemplo— y no justifica cerrar la puerta a esa organización.
INFORMATIVE_EVENTS = {
    "delivered", "soft_bounce", "deferred", "opened", "unique_opened",
    "click", "proxy_open", "request",
}

# Estados del prospecto que no se pisan pase lo que pase: si ya contestó o ya
# pidió la baja, eso vale más que cualquier evento técnico posterior.
PROTECTED_STATUSES = {"Replied", "Unsubscribed"}


def _event_name(event: dict) -> str:
    return str(event.get("event") or event.get("type") or "").strip().lower()


def _message_id(event: dict) -> str:
    """El id del mensaje, mire Brevo como lo mire.

    Los webhooks transaccionales lo mandan como "message-id", pero según el
    tipo de evento y la versión aparece también como "messageId". Se prueban
    todas las formas antes de rendirse.
    """
    for key in ("message-id", "messageId", "message_id"):
        if event.get(key):
            return str(event[key])
    return ""


def handle_event(event: dict) -> str:
    """Aplica un evento de Brevo. Devuelve una línea explicando qué se hizo.

    Está separado del servidor a propósito: es la parte con reglas dentro y se
    puede ejecutar tal cual, sin levantar nada ni exponer un puerto.
    """
    name = _event_name(event)
    if not name:
        return "ignorado: evento sin tipo"

    message_id = _message_id(event)
    if not message_id:
        return f"ignorado: evento {name} sin identificador de mensaje"

    send = storage.find_send_by_message_id(message_id)
    if not send:
        # Puede ser un correo de la cuenta de Brevo que no salió de aquí.
        return f"ignorado: {name} de un mensaje que no es nuestro ({message_id[:60]})"

    reason = str(event.get("reason") or event.get("error") or "")[:200]

    # Lo primero, siempre: dejar constancia en el envío. Aunque el evento no
    # cambie nada del prospecto, queda el rastro de qué pasó con ese correo.
    storage.update_send_delivery(send["id"], name, reason)

    # Por id, no por dirección: si el prospecto se escaló a un contacto
    # nominal después de este envío (ver inbox.py), su correo actual ya no es
    # el de la fila de `sends` y por dirección no se encontraría.
    prospect = storage.get_prospect(send["prospect_id"])
    if not prospect:
        return f"{name}: anotado en el envío #{send['id']} (el prospecto ya no está)"

    org = prospect.get("organisation") or send["email"]

    if name in HARD_EVENTS:
        return _apply_terminal(prospect, send, org, name, reason, HARD_EVENTS[name])

    if name in OPTOUT_EVENTS and OPTOUT_EVENTS[name][0]:
        return _apply_terminal(prospect, send, org, name, reason, OPTOUT_EVENTS[name])

    if name in INFORMATIVE_EVENTS or name in OPTOUT_EVENTS:
        return f"{name}: anotado en el envío #{send['id']} — {org}"

    return f"{name}: evento desconocido, anotado en el envío #{send['id']} — {org}"


def _apply_terminal(prospect: dict, send: dict, org: str, name: str,
                    reason: str, mapping: tuple) -> str:
    """Marca el prospecto y saca la dirección de circulación."""
    status, motivo = mapping
    email = send["email"]

    if prospect.get("status") in PROTECTED_STATUSES:
        return (f"{name}: {org} ya está como '{prospect['status']}', "
                f"no se cambia (anotado en el envío #{send['id']})")

    # La lista de bajas es la que consulta send_one antes de CADA envío, así
    # que es lo que de verdad impide que se vuelva a escribir. Va primero.
    storage.suppress(email, f"{motivo} (webhook de Brevo: {name})")

    # suppress() deja el estado en 'Unsubscribed'; si lo que hubo fue un
    # rebote se corrige aquí, porque no es lo mismo que alguien se dé de baja
    # a que su buzón no exista. Esa diferencia es justo la que faltaba.
    nota = f"{motivo}" + (f": {reason}" if reason else "")
    storage.update_prospect(prospect["id"], status=status, notes=nota[:300])

    return f"{name}: {org} ({email}) -> {status} y suprimido — {nota[:80]}"


def handle_payload(raw: bytes | str) -> list[str]:
    """Procesa el cuerpo de una petición. Brevo manda un evento suelto, pero
    admite también una lista, así que se aceptan las dos formas."""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    try:
        data = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return ["ignorado: el cuerpo no es JSON"]

    events = data if isinstance(data, list) else [data]
    results = []
    for event in events:
        if not isinstance(event, dict):
            results.append("ignorado: evento que no es un objeto")
            continue
        try:
            results.append(handle_event(event))
        except Exception as e:
            # Un evento roto no puede tumbar el servidor ni impedir que se
            # procesen los demás del mismo lote.
            results.append(f"error procesando el evento: {e}")
    return results


# ── Servidor ─────────────────────────────────────────────────────────────────

class BrevoWebhookHandler(BaseHTTPRequestHandler):
    server_version = "CivisCausaWebhook/1.0"

    def _reply(self, code: int, text: str = "OK"):
        payload = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _token_ok(self) -> bool:
        """Brevo no firma sus avisos, así que el secreto compartido en la URL
        es lo único que separa un evento real de uno inventado por cualquiera
        que dé con la dirección."""
        if not BREVO_WEBHOOK_SECRET:
            return True
        query = parse_qs(urlparse(self.path).query)
        enviado = (query.get("token") or [""])[0]
        cabecera = self.headers.get("X-Webhook-Token", "")
        return BREVO_WEBHOOK_SECRET in (enviado, cabecera)

    def do_GET(self):
        # Para comprobar a ojo que el servicio está vivo desde el navegador.
        if urlparse(self.path).path in ("/health", "/"):
            self._reply(200, "webhook de prospeccion en marcha")
        else:
            self._reply(404, "no encontrado")

    def do_POST(self):
        if not self._token_ok():
            self.log_message("token invalido desde %s", self.client_address[0])
            self._reply(403, "token invalido")
            return

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length else b""

        resultados = handle_payload(raw)
        for linea in resultados:
            print(f"  {linea}")

        # Siempre 200 mientras se haya podido leer: si se devuelve un error,
        # Brevo reintenta el mismo evento una y otra vez. Lo que no se ha
        # podido casar ya queda dicho en el registro de arriba.
        self._reply(200, "; ".join(resultados) or "sin eventos")

    def log_message(self, fmt, *args):
        print(f"[webhook] {fmt % args}")


def serve(port: int = 0, host: str = "0.0.0.0"):
    storage.init_db()
    port = port or WEBHOOK_PORT
    servidor = HTTPServer((host, port), BrevoWebhookHandler)
    aviso = "con token" if BREVO_WEBHOOK_SECRET else "SIN token (pon BREVO_WEBHOOK_SECRET)"
    print(f"Escuchando avisos de Brevo en http://{host}:{port}/  [{aviso}]")
    print("Ctrl-C para parar")
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        print("\nParado")
    finally:
        servidor.server_close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Webhook de entregas y rebotes (Brevo)")
    p.add_argument("--port", type=int, default=WEBHOOK_PORT)
    p.add_argument("--host", default="0.0.0.0")
    args = p.parse_args()
    serve(args.port, args.host)
