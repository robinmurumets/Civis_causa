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

# ── Credenciales ─────────────────────────────────────────────────────────────
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")

SMTP_HOST = os.getenv("SMTP_HOST", "")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASS = os.getenv("SMTP_PASS", "")

# ── Cómo se transmite el correo ──────────────────────────────────────────────
# Brevo (API HTTP) es la vía principal: devuelve un identificador por mensaje y
# luego avisa por webhook de si se entregó, rebotó o lo marcaron como spam, que
# es información que por SMTP no llega. El SMTP de siempre se queda como
# alternativa, para cuando la clave o el webhook aún no estén listos.
#
#   auto  (por defecto) — Brevo si hay BREVO_API_KEY; si no, SMTP
#   brevo — obliga a usar la API; falla claro si falta la clave
#   smtp  — obliga a usar SMTP, aunque haya clave de Brevo
#
# El valor "auto" existe para que quien ya tenía esto funcionando por SMTP siga
# enviando igual tras actualizar, sin tocar su .env.
EMAIL_TRANSPORT = os.getenv("EMAIL_TRANSPORT", "auto").strip().lower()

BREVO_API_KEY = os.getenv("BREVO_API_KEY", "")
BREVO_API_URL = os.getenv("BREVO_API_URL", "https://api.brevo.com/v3/smtp/email")
BREVO_TIMEOUT = int(os.getenv("BREVO_TIMEOUT", "30"))

# Brevo no firma sus webhooks. Si se pone un valor aquí, webhook_handler.py
# exige que la URL que se registre en Brevo lo lleve (…/brevo?token=EL_VALOR) y
# rechaza lo que llegue sin él: sin esto, cualquiera que descubra la URL podría
# marcar contactos como rebotados.
BREVO_WEBHOOK_SECRET = os.getenv("BREVO_WEBHOOK_SECRET", "")
WEBHOOK_PORT = int(os.getenv("WEBHOOK_PORT", "8080"))

# IMAP — para detectar respuestas automáticamente
IMAP_HOST = os.getenv("IMAP_HOST", "")
IMAP_PORT = int(os.getenv("IMAP_PORT", "993"))
IMAP_USER = os.getenv("IMAP_USER", "") or SMTP_USER
IMAP_PASS = os.getenv("IMAP_PASS", "") or SMTP_PASS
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
