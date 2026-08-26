"""
webhook_handler.py — todo lo que el proveedor de correo nos empuja por HTTP.

Tres rutas, un solo servidor:

  POST /mailgun/inbound   una RESPUESTA de un prospecto, reenviada por una
                          Inbound Route de Mailgun. Sustituye al sondeo IMAP:
                          antes había que ir a mirar el buzón cada tantas horas,
                          ahora el correo llega en el momento. Lo que se hace
                          con él no ha cambiado — se lo pasa tal cual a
                          inbox.process_inbound.

  POST /mailgun/events    entregas, rebotes y quejas de Mailgun. Es lo mismo que
                          hacía el webhook de Brevo, para la vía nueva: sin esto
                          el envío se migraría a Mailgun pero los rebotes
                          dejarían de suprimir direcciones, que es justo la
                          protección que hace falta para no quemar el dominio.

  POST /brevo (o /)       lo de siempre, de Brevo. Se mantiene entero porque
                          Brevo sigue siendo la vía de respaldo (ver
                          EMAIL_TRANSPORT en config.py).

Para qué sirven los eventos de entrega: un correo a una dirección que ya no
existe acabaría igual que uno que nadie contestó — "No reply" a los 21 días.
Son dos cosas muy distintas: una es que no les interesó, la otra es que el
correo nunca llegó a ninguna parte. Con esto, un rebote permanente queda
marcado como "Bounced" y la dirección deja de recibir nada.

Se levanta con:
    python main.py webhook --port 8080
    python webhook_handler.py --port 8080

CONFIGURACIÓN MANUAL, FUERA DEL CÓDIGO — sin esto no llega nada:
  · En Mailgun, Receiving > Create Route: "forward" a
        https://TU-DOMINIO-PUBLICO/mailgun/inbound
    Es lo que hace que las respuestas de los prospectos lleguen aquí. El
    dominio de MAILGUN_DOMAIN necesita además sus registros MX apuntando a
    Mailgun, o no recibirá correo ninguno.
  · En Mailgun, Send > Webhooks: la URL
        https://TU-DOMINIO-PUBLICO/mailgun/events
    para delivered, permanent_fail, temporary_fail, complained y unsubscribed.
  · MAILGUN_WEBHOOK_SIGNING_KEY en el .env, copiada de Mailgun. Sin ella se
    rechaza TODO lo que llegue por las dos rutas de Mailgun: un correo entrante
    puede dar de baja a un contacto, así que no se acepta sin comprobar quién
    lo manda.
Los pasos completos, con el orden y los registros DNS, están en el README.

El servidor es el de la librería estándar a propósito: esto recibe unos pocos
avisos al día y no merece meter una dependencia web en el proyecto.
"""
import argparse
import json
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse, parse_qs

from config import (
    BREVO_WEBHOOK_SECRET, WEBHOOK_PORT, MAILGUN_WEBHOOK_SIGNING_KEY,
)
import inbox
import mailgun
import storage

# Tope de lo que se lee de una petición. Un correo entrante con adjuntos puede
# ser grande —Mailgun admite hasta 25 MB—, pero sin un tope cualquiera podría
# tumbar el proceso mandando un cuerpo infinito.
MAX_BODY_BYTES = 30 * 1024 * 1024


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


# ── Mailgun: eventos de entrega ──────────────────────────────────────────────
# Mailgun nombra las cosas distinto que Brevo, pero dice lo mismo. En vez de
# duplicar handle_event() con otro vocabulario, se traduce el evento de Mailgun
# al de Brevo y se pasa por la MISMA función: así las reglas de qué se suprime
# y qué no viven en un único sitio y no se pueden separar con el tiempo.

MAILGUN_EVENT_NAMES = {
    "rejected": "blocked",        # Mailgun se negó a enviarlo
    "complained": "spam",         # el destinatario le dio a "esto es spam"
    "unsubscribed": "unsubscribed",
    "delivered": "delivered",
    "accepted": "request",        # aceptado en la cola, aún no entregado
    "opened": "opened",
    "clicked": "click",
}


def mailgun_event_to_brevo(event_data: dict) -> dict:
    """Traduce un "event-data" de Mailgun al vocabulario que ya entiende
    handle_event(). Devuelve {} si el evento no trae de qué tirar.

    El caso que importa es "failed": Mailgun lo usa tanto para el rebote
    definitivo como para el temporal, y la diferencia está en "severity". Es
    justo la distinción que decide si se suprime una dirección o si sólo se
    anota, así que se mira con cuidado: ante la duda, temporal —anotar de más
    no hace daño, suprimir de más deja fuera a una organización para siempre.
    """
    if not isinstance(event_data, dict):
        return {}

    crudo = str(event_data.get("event") or "").strip().lower()
    if not crudo:
        return {}

    if crudo == "failed":
        severidad = str(event_data.get("severity") or "").strip().lower()
        nombre = "hard_bounce" if severidad == "permanent" else "soft_bounce"
    else:
        nombre = MAILGUN_EVENT_NAMES.get(crudo, crudo)

    # El Message-ID viaja dentro de las cabeceras del mensaje original, sin los
    # ángulos que sí lleva el id que devolvió la API al enviar. Da igual:
    # storage.normalise_message_id los quita de los dos lados antes de comparar.
    cabeceras = (event_data.get("message") or {}).get("headers") or {}
    message_id = cabeceras.get("message-id") or event_data.get("message-id") or ""

    estado = event_data.get("delivery-status") or {}
    motivo = (estado.get("message") or estado.get("description")
              or event_data.get("reason") or "")

    return {"event": nombre, "message-id": str(message_id), "reason": str(motivo)}


def handle_mailgun_events(data: dict) -> list[str]:
    """Procesa el cuerpo JSON de un webhook de eventos de Mailgun."""
    event_data = data.get("event-data") or data.get("event_data")
    if not isinstance(event_data, dict):
        return ["ignorado: webhook de Mailgun sin event-data"]

    traducido = mailgun_event_to_brevo(event_data)
    if not traducido:
        return ["ignorado: evento de Mailgun sin tipo"]
    try:
        return [handle_event(traducido)]
    except Exception as e:
        return [f"error procesando el evento de Mailgun: {e}"]


# ── Mailgun: correo entrante (las respuestas) ────────────────────────────────

def handle_mailgun_inbound(fields: dict) -> list[str]:
    """Procesa una respuesta que acaba de llegar por una Inbound Route.

    Aquí no hay ninguna regla: se desmonta el formulario (mailgun.parse_inbound)
    y se le entrega a inbox.process_inbound, que es quien decide —igual que
    decidía cuando el correo venía del sondeo IMAP— si eso es una baja, una
    derivación o una respuesta normal.
    """
    correo = mailgun.parse_inbound(fields)
    if not correo["sender"]:
        return ["ignorado: correo entrante sin remitente"]

    try:
        resultado = inbox.process_inbound(
            correo["sender"], correo["subject"], correo["body"], correo["headers"])
    except Exception as e:
        # Que una respuesta rara no tumbe el servidor ni haga que Mailgun la
        # reintente en bucle: queda dicho en el registro y se sigue.
        return [f"error procesando la respuesta de {correo['sender']}: {e}"]

    return [resultado["detail"]]


# ── Servidor ─────────────────────────────────────────────────────────────────

def parse_form(raw: bytes, content_type: str) -> dict:
    """Convierte el cuerpo de una petición en un diccionario de campos.

    Las Inbound Routes mandan multipart/form-data cuando el correo trae
    adjuntos y application/x-www-form-urlencoded cuando no, así que hay que
    entender las dos. El multipart se desmonta con la librería `email` de la
    biblioteca estándar y no con `cgi`, que era lo cómodo pero desapareció de
    Python en la 3.13.

    Los adjuntos se descartan a propósito: de una respuesta sólo se lee el
    texto, y guardar ficheros que manda cualquiera desde fuera es un problema
    que este programa no necesita tener.
    """
    ctype = (content_type or "").strip()
    base = ctype.split(";", 1)[0].strip().lower()

    if base == "application/x-www-form-urlencoded":
        texto = raw.decode("utf-8", errors="replace")
        return {k: v[0] for k, v in parse_qs(texto, keep_blank_values=True).items()}

    if base == "multipart/form-data":
        crlf = chr(13) + chr(10)
        cabecera = (f"Content-Type: {ctype}{crlf}"
                    f"MIME-Version: 1.0{crlf}{crlf}").encode("utf-8")
        mensaje = BytesParser().parsebytes(cabecera + raw)
        campos = {}
        for parte in mensaje.walk():
            if parte.get_content_maintype() == "multipart":
                continue
            if parte.get_filename():
                continue                   # adjunto: no se lee
            nombre = parte.get_param("name", header="content-disposition")
            if not nombre:
                continue
            datos = parte.get_payload(decode=True) or b""
            charset = parte.get_content_charset() or "utf-8"
            campos[str(nombre)] = datos.decode(charset, errors="replace")
        return campos

    return {}



class WebhookHandler(BaseHTTPRequestHandler):
    """Un servidor, tres rutas. Cada proveedor se autentica a su manera:
    Brevo con un secreto compartido en la URL (no firma nada), Mailgun con una
    firma HMAC sobre cada petición. Ver _token_ok y _mailgun_firma_ok.
    """
    server_version = "CivisCausaWebhook/1.0"

    def _reply(self, code: int, text: str = "OK"):
        payload = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _leer_cuerpo(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return b""
        return self.rfile.read(min(length, MAX_BODY_BYTES))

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
            estado = ("firma de Mailgun ACTIVA" if MAILGUN_WEBHOOK_SIGNING_KEY
                      else "SIN clave de firma de Mailgun: /mailgun/* rechaza todo")
            self._reply(200, f"webhook de prospeccion en marcha — {estado}")
        else:
            self._reply(404, "no encontrado")

    def do_POST(self):
        ruta = urlparse(self.path).path.rstrip("/") or "/"

        if ruta == "/mailgun/inbound":
            self._post_mailgun_inbound()
        elif ruta in ("/mailgun/events", "/mailgun"):
            self._post_mailgun_events()
        else:
            # Cualquier otra ruta sigue siendo la de Brevo, incluida "/": la
            # URL que ya esté registrada allí sigue funcionando sin tocarla.
            self._post_brevo()

    # ── Brevo ────────────────────────────────────────────────────────────────
    def _post_brevo(self):
        if not self._token_ok():
            self.log_message("token invalido desde %s", self.client_address[0])
            self._reply(403, "token invalido")
            return

        resultados = handle_payload(self._leer_cuerpo())
        self._terminar(resultados)

    # ── Mailgun ──────────────────────────────────────────────────────────────
    def _mailgun_firma_ok(self, timestamp: str, token: str, signature: str) -> bool:
        valida, motivo = mailgun.verify_signature(timestamp, token, signature)
        if not valida:
            self.log_message("firma de Mailgun rechazada desde %s: %s",
                             self.client_address[0], motivo)
            # 403 y no 200: si la firma falla porque la clave está mal puesta,
            # que Mailgun reintente da margen a arreglarlo sin perder el aviso.
            # Si es una petición inventada, el reintento fallará igual.
            self._reply(403, f"firma rechazada: {motivo}")
        return valida

    def _post_mailgun_inbound(self):
        """Una respuesta de un prospecto, reenviada por una Inbound Route."""
        campos = parse_form(self._leer_cuerpo(),
                            self.headers.get("Content-Type", ""))
        if not campos:
            self._reply(400, "cuerpo vacío o en un formato que no se entiende")
            return

        if not self._mailgun_firma_ok(campos.get("timestamp", ""),
                                      campos.get("token", ""),
                                      campos.get("signature", "")):
            return

        self._terminar(handle_mailgun_inbound(campos))

    def _post_mailgun_events(self):
        """Entregas, rebotes y quejas. Llega en JSON, con la firma dentro."""
        raw = self._leer_cuerpo()
        try:
            data = json.loads(raw.decode("utf-8", errors="replace") or "{}")
        except json.JSONDecodeError:
            self._reply(400, "el cuerpo no es JSON")
            return
        if not isinstance(data, dict):
            self._reply(400, "el cuerpo no es un objeto JSON")
            return

        firma = data.get("signature") or {}
        if not self._mailgun_firma_ok(str(firma.get("timestamp", "")),
                                      str(firma.get("token", "")),
                                      str(firma.get("signature", ""))):
            return

        self._terminar(handle_mailgun_events(data))

    # ── Común ────────────────────────────────────────────────────────────────
    def _terminar(self, resultados: list[str]):
        for linea in resultados:
            print(f"  {linea}")
        # Siempre 200 una vez comprobada la firma: si se devuelve un error, el
        # proveedor reintenta lo mismo una y otra vez. Lo que no se ha podido
        # casar ya queda dicho en el registro de arriba.
        self._reply(200, "; ".join(resultados) or "sin eventos")

    def log_message(self, fmt, *args):
        print(f"[webhook] {fmt % args}")


# Nombre de antes, por si alguien lo importaba desde fuera.
BrevoWebhookHandler = WebhookHandler


def serve(port: int = 0, host: str = "0.0.0.0"):
    storage.init_db()
    port = port or WEBHOOK_PORT
    servidor = HTTPServer((host, port), WebhookHandler)

    print(f"Escuchando en http://{host}:{port}/")
    print(f"  POST /mailgun/inbound   respuestas de los prospectos (Inbound Route)")
    print(f"  POST /mailgun/events    entregas y rebotes de Mailgun")
    print(f"  POST /brevo             entregas y rebotes de Brevo (vía de respaldo)")
    if MAILGUN_WEBHOOK_SIGNING_KEY:
        print("  Mailgun: firma comprobada en cada peticion")
    else:
        print("  WARN: Mailgun: falta MAILGUN_WEBHOOK_SIGNING_KEY — se RECHAZA todo lo")
        print("    que llegue a /mailgun/*, incluidas las respuestas de verdad.")
    if not BREVO_WEBHOOK_SECRET:
        print("  WARN: Brevo: sin BREVO_WEBHOOK_SECRET, /brevo acepta lo que le manden.")
    print("  Recuerda: la Inbound Route y los registros MX se dan de alta A MANO")
    print("  en el panel de Mailgun. Ver README.")
    print("Ctrl-C para parar")
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        print("\nParado")
    finally:
        servidor.server_close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(
        description="Webhook: respuestas entrantes, entregas y rebotes")
    p.add_argument("--port", type=int, default=WEBHOOK_PORT)
    p.add_argument("--host", default="0.0.0.0")
    args = p.parse_args()
    serve(args.port, args.host)
