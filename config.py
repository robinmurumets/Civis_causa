"""
config.py — todos los ajustes en un solo sitio.

Copia .env.example a .env y rellena tus claves. Nunca subas .env a ningún repositorio.
"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
LOG_DIR = BASE_DIR / "logs"
DATA_DIR.mkdir(exist_ok=True)
LOG_DIR.mkdir(exist_ok=True)

DB_PATH = DATA_DIR / "prospects.db"


def _load_env():
    """Minimal .env loader so we don't need python-dotenv."""
    env_file = BASE_DIR / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


_load_env()

# Nota para el despliegue: en Streamlit Community Cloud no hay .env, las claves
# se pegan en el panel de Secrets — y no hace falta hacer nada especial aquí.
# Streamlit ya copia por su cuenta cada clave de secrets.toml a una variable de
# entorno, así que los os.getenv de abajo las encuentran igual que en local.
# (Comprobado: con PROBE_KEY en secrets.toml, os.environ["PROBE_KEY"] existe.)
# Hubo aquí un cargador propio que leía st.secrets: sobraba, y además tocaba
# Streamlit durante el import, lo que rompía st.set_page_config en app.py.

# ── Modo demostración ────────────────────────────────────────────────────────
# Con DEMO_MODE=true el envío real de correo queda BLOQUEADO en el código, no
# solo escondido en la interfaz (ver send.send_one). Es para poder enseñar el
# sistema a alguien de fuera sin que un clic mal dado escriba a una
# organización real, cosa que no tiene marcha atrás.
DEMO_MODE = os.getenv("DEMO_MODE", "").strip().lower() in ("1", "true", "yes", "si", "sí")

# Cargar solos los datos de MUESTRA es otra decisión, y va aparte a propósito.
#
# Antes bastaba DEMO_MODE para que app.py sembrara el CSV de muestra al
# arrancar con la base vacía. Eso hacía que una instalación real pudiera
# llenarse de organizaciones inventadas (dominios example.*) sin que nadie lo
# pidiera: basta con que DEMO_MODE quedara puesto de una prueba anterior, o que
# viniera de un secrets.toml copiado. Y como sólo siembra cuando la base está
# vacía, aparecería justo después de vaciarla para pasar a producción.
#
# Ahora hace falta pedirlo: DEMO_SEED=true. DEMO_MODE sigue haciendo lo suyo
# —bloquear el envío real—, que es una protección y conviene dejarla suelta.
DEMO_SEED = os.getenv("DEMO_SEED", "").strip().lower() in ("1", "true", "yes", "si", "sí")

# ── Credenciales ─────────────────────────────────────────────────────────────
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")

SMTP_HOST = os.getenv("SMTP_HOST", "")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASS = os.getenv("SMTP_PASS", "")

# ── Cómo se transmite el correo ──────────────────────────────────────────────
# Mailgun (API HTTP) es la vía principal. Como Brevo, devuelve un identificador
# por mensaje y avisa por webhook de si se entregó, rebotó o lo marcaron como
# spam —información que por SMTP no llega—, y además recibe las RESPUESTAS por
# webhook (Inbound Routes), que es lo que antes hacía el sondeo IMAP.
#
#   auto    (por defecto) — Mailgun si hay clave; si no Brevo; si no, SMTP
#   mailgun — obliga a usar la API de Mailgun; falla claro si falta la clave
#   brevo   — obliga a usar la API de Brevo (vía anterior, se conserva)
#   smtp    — obliga a usar SMTP, aunque haya claves de API
#
# Brevo sigue entero a propósito: si Mailgun diera problemas basta con poner
# EMAIL_TRANSPORT=brevo y el envío vuelve por donde iba, sin tocar código.
EMAIL_TRANSPORT = os.getenv("EMAIL_TRANSPORT", "auto").strip().lower()

# ── Mailgun ──────────────────────────────────────────────────────────────────
# MAILGUN_DOMAIN es el dominio de envío dado de alta en Mailgun (por ejemplo
# mg.civiscausa.org), no el dominio de la web.
MAILGUN_API_KEY = os.getenv("MAILGUN_API_KEY", "")
MAILGUN_DOMAIN = os.getenv("MAILGUN_DOMAIN", "")
# Región de la cuenta. Una cuenta creada en la región europea NO responde en
# api.mailgun.net: devuelve 401 con la clave correcta, que es un error difícil
# de leer. Para la UE: https://api.eu.mailgun.net/v3
MAILGUN_API_BASE = os.getenv("MAILGUN_API_BASE", "https://api.mailgun.net/v3").rstrip("/")
MAILGUN_TIMEOUT = int(os.getenv("MAILGUN_TIMEOUT", "30"))

# Clave de firma de los webhooks (Mailgun: Settings > Webhooks > HTTP webhook
# signing key). NO es la clave de la API. Mailgun firma con ella tanto los
# eventos de entrega como los correos entrantes de las Inbound Routes, y
# webhook_handler.py rechaza lo que no venga firmado: sin esto, cualquiera que
# diera con la URL podría inventarse una respuesta —incluida una baja— o marcar
# contactos como rebotados.
MAILGUN_WEBHOOK_SIGNING_KEY = os.getenv("MAILGUN_WEBHOOK_SIGNING_KEY", "")

# A dónde contesta la gente. Vacío = a ORG_EMAIL, que es lo que se ha hecho
# siempre y lo que sigue haciendo el resto de vías.
#
# Para qué existe: las respuestas sólo llegan al webhook si el correo de vuelta
# entra POR Mailgun, y para eso tiene que ir a una dirección de MAILGUN_DOMAIN.
# Con Reply-To en info@civiscausa.org, quien conteste escribe al buzón de la
# organización y el sistema no se entera de nada. Poniendo aquí, por ejemplo,
# respuestas@mg.civiscausa.org, las respuestas pasan por Mailgun y se detectan.
#
# ORG_EMAIL no se toca: es la identidad legal del remitente (va en el From, en
# el pie y en el mailto: de la baja) y tiene que seguir siendo una dirección
# que alguien lea de verdad.
MAILGUN_REPLY_TO = os.getenv("MAILGUN_REPLY_TO", "")
# Margen de tolerancia de la marca de tiempo de la firma, en segundos. Una
# firma válida capturada por el camino deja de servir pasado ese rato.
MAILGUN_WEBHOOK_TOLERANCE = int(os.getenv("MAILGUN_WEBHOOK_TOLERANCE", "900"))

BREVO_API_KEY = os.getenv("BREVO_API_KEY", "")
BREVO_API_URL = os.getenv("BREVO_API_URL", "https://api.brevo.com/v3/smtp/email")
BREVO_TIMEOUT = int(os.getenv("BREVO_TIMEOUT", "30"))

# Brevo no firma sus webhooks. Si se pone un valor aquí, webhook_handler.py
# exige que la URL que se registre en Brevo lo lleve (…/brevo?token=EL_VALOR) y
# rechaza lo que llegue sin él: sin esto, cualquiera que descubra la URL podría
# marcar contactos como rebotados.
BREVO_WEBHOOK_SECRET = os.getenv("BREVO_WEBHOOK_SECRET", "")
WEBHOOK_PORT = int(os.getenv("WEBHOOK_PORT", "8080"))

# IMAP — OBSOLETO. Las respuestas ya no se detectan sondeando un buzón, sino
# que llegan empujadas por las Inbound Routes de Mailgun (ver
# webhook_handler.py, ruta /mailgun/inbound). Ninguna parte del programa lee
# ya estas claves.
#
# Se dejan declaradas, y vacías, sólo para poder dar marcha atrás: si hubiera
# que recuperar el sondeo, el nombre de los ajustes sigue siendo el mismo y no
# hay que revisar dónde estaban. Ya no toman valor de SMTP_USER/SMTP_PASS,
# porque un valor heredado aquí haría creer que el IMAP está configurado.
IMAP_HOST = os.getenv("IMAP_HOST", "")
IMAP_PORT = int(os.getenv("IMAP_PORT", "993"))
IMAP_USER = os.getenv("IMAP_USER", "")
IMAP_PASS = os.getenv("IMAP_PASS", "")
IMAP_FOLDER = os.getenv("IMAP_FOLDER", "INBOX")

# Página padre de Notion donde crear la base de datos de seguimiento
NOTION_PARENT_PAGE_ID = os.getenv("NOTION_PARENT_PAGE_ID", "")
NOTION_OUTREACH_DB_ID = os.getenv("NOTION_OUTREACH_DB_ID", "")

NOTION_TOKEN = os.getenv("NOTION_TOKEN", "")
NOTION_DB_ID = os.getenv("NOTION_DB_ID", "")

# Google Custom Search — para encontrar webs de organizaciones automáticamente
GOOGLE_SEARCH_API_KEY = os.getenv("GOOGLE_SEARCH_API_KEY", "")
GOOGLE_SEARCH_CX = os.getenv("GOOGLE_SEARCH_CX", "")

# Brave Search — alternativa a Google Custom Search, mismo propósito
BRAVE_SEARCH_API_KEY = os.getenv("BRAVE_SEARCH_API_KEY", "")

# Apollo.io — segunda fuente de organizaciones, se suma al buscador web (ver
# apollo.py). Da nombre, dominio, sector y ubicación de empresas; el buzón de
# contacto lo sigue buscando discover.py en la propia web, como siempre.
# La clave se saca en Apollo: Settings > Integrations > API.
APOLLO_API_KEY = os.getenv("APOLLO_API_KEY", "")
APOLLO_TIMEOUT = int(os.getenv("APOLLO_TIMEOUT", "30"))

# ── Identidad del remitente (OBLIGATORIO por ley) ─────────────────────────────
# LSSI-CE y GDPR exigen identificar claramente al remitente y su dirección física.
ORG_NAME = os.getenv("ORG_NAME", "Civis Causa")
ORG_EMAIL = os.getenv("ORG_EMAIL", "info@civiscausa.org")
ORG_ADDRESS = os.getenv("ORG_ADDRESS", "Hyldegards Tvaervej 47, 2920 Charlottenlund, Dinamarca")
ORG_REG = os.getenv("ORG_REG", "Organización sin ánimo de lucro — Registro UE: DK41840021")
ORG_WEBSITE = os.getenv("ORG_WEBSITE", "https://civiscausa.org")
PRIVACY_URL = os.getenv("PRIVACY_URL", "https://civiscausa.org/politica-de-privacidad/")
UNSUBSCRIBE_URL = os.getenv("UNSUBSCRIBE_URL", "https://civiscausa.org/baja/")

# ── Límites de envío (protege reputación y cumple "no blasting") ─────────────
# La AEPD ha señalado que los envíos masivos genéricos NO están protegidos por
# interés legítimo. Volumen bajo + mensaje relevante = defendible.
MAX_EMAILS_PER_DAY = int(os.getenv("MAX_EMAILS_PER_DAY", "40"))
MIN_SECONDS_BETWEEN_EMAILS = int(os.getenv("MIN_SECONDS_BETWEEN_EMAILS", "45"))
MAX_FOLLOWUPS = 2                     # Carta 1 + 2 seguimientos como máximo
FOLLOWUP_DAYS = [5, 12]               # días de espera antes de cada seguimiento

# ── Scraping educado ─────────────────────────────────────────────────────────
USER_AGENT = (
    f"CivisCausaBot/1.0 (+{ORG_WEBSITE}; contacto: {ORG_EMAIL}) "
    "Python-requests"
)
REQUEST_DELAY_SECONDS = 3.0           # pausa entre peticiones al mismo dominio
REQUEST_TIMEOUT = 20

# Solo buzones genéricos de empresa. NO son datos personales bajo GDPR,
# lo que reduce enormemente la exposición legal frente a correos nominales.
GENERIC_MAILBOXES = [
    "info", "contacto", "contact", "hola", "comunicacion", "comunicaciones",
    "rsc", "csr", "sostenibilidad", "fundacion", "prensa", "administracion",
]


def is_generic_mailbox(email: str) -> bool:
    """¿Es un buzón genérico (info@, contacto@…) y no una persona concreta?

    Vive aquí, junto a la lista, porque la usan tres sitios con propósitos
    distintos: discover.py al extraer correos de una web, storage.py al
    decidir si un prospecto entra en la vía de escalado (ver contact_stage)
    e inbox.py al valorar si una respuesta trae un contacto nominal nuevo.
    Una sola definición evita que esas tres lecturas se separen con el tiempo.
    """
    if not email or "@" not in email:
        return False
    local = email.split("@", 1)[0].strip().lower()
    # exacto o con separador: info@, info.es@, contacto-general@
    return any(local == g or local.startswith(g + ".") or local.startswith(g + "-")
               for g in GENERIC_MAILBOXES)


# Palabras que indican solicitud de baja en una respuesta.
# Se aplican de inmediato: el RGPD art. 21 exige atender la oposición sin demora.
UNSUBSCRIBE_KEYWORDS = [
    "baja", "darme de baja", "date de baja", "no deseo", "no quiero recibir",
    "eliminad", "eliminar mis datos", "borrad", "borrar mis datos",
    "unsubscribe", "remove me", "opt out", "opt-out", "stop",
    "no volváis a escribir", "no volvais a escribir", "cancelar suscripción",
]

# Palabras que indican que quien responde nos está derivando a otra persona
# ("te paso con…", "escribe a…"). Se usan en inbox.py junto con la búsqueda de
# una dirección de correo en el texto: ver _find_redirect_email.
REDIRECT_KEYWORDS = [
    "te paso", "le paso", "os paso", "paso tu correo", "paso el correo",
    "reenvío", "reenvio", "reenviando", "he reenviado", "lo reenvío",
    "traslado tu", "trasladamos tu", "derivo", "derivamos", "deriva",
    "puedes escribir a", "puede escribir a", "podéis escribir a",
    "escribe a", "escriba a", "escribid a", "dirígete a", "dirigete a",
    "diríjase a", "dirijase a", "ponte en contacto con", "contacta con",
    "la persona adecuada", "el responsable", "la responsable",
    "se encarga", "lleva este tema", "quien lleva",
    "forwarding", "forwarded", "please contact", "you can contact",
    "the right person", "in charge of", "reach out to",
]

# Buzones que nunca son un contacto válido aunque aparezcan en una respuesta
# (firmas automáticas, avisos del servidor). Se descartan al buscar la
# dirección a la que nos derivan.
NON_CONTACT_LOCALPARTS = {
    "no-reply", "noreply", "no_reply", "donotreply", "do-not-reply",
    "mailer-daemon", "postmaster", "bounce", "bounces", "abuse",
}

# Nunca contactar a estos dominios (buzones personales, no empresas)
BLOCKED_DOMAINS = {
    "gmail.com", "hotmail.com", "outlook.com", "yahoo.com", "yahoo.es",
    "icloud.com", "live.com", "protonmail.com", "gmx.com", "aol.com",
    "telefonica.net", "terra.es",
}
