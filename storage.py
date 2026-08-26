"""
storage.py — base de datos local (SQLite, sin coste, sin servidor).

Guarda el rastro de auditoría que exige el GDPR: de dónde salió cada contacto,
cuándo, con qué justificación y qué se le ha enviado. Si un destinatario
pregunta "¿de dónde habéis sacado mi correo?", la respuesta está aquí.
"""
import sqlite3
from datetime import datetime
from contextlib import contextmanager
from urllib.parse import urlparse

import geo
from config import DB_PATH, is_generic_mailbox


SCHEMA = """
CREATE TABLE IF NOT EXISTS prospects (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    organisation    TEXT NOT NULL,
    domain          TEXT,
    email           TEXT UNIQUE,
    sector          TEXT,
    location        TEXT,              -- texto legible: "Barcelona, Spain"
    country         TEXT,              -- país canónico, para filtrar (ver geo.py)
    city            TEXT,              -- ciudad, para filtrar
    category        TEXT,              -- tipo de actividad (ver categorise.py)
    size_hint       TEXT,
    website         TEXT,
    -- Rastro de auditoría exigido por GDPR Art. 14
    source_name     TEXT NOT NULL,      -- p.ej. "AEF - directorio de fundaciones"
    source_url      TEXT,
    collected_at    TEXT NOT NULL,
    lawful_basis    TEXT NOT NULL DEFAULT 'Art. 6(1)(f) interés legítimo - B2B',
    relevance_note  TEXT,               -- POR QUÉ es relevante para esta organización
    -- Estado
    status          TEXT DEFAULT 'New',
    stage           INTEGER DEFAULT 0,  -- 0=sin contactar, 1=carta1, 2=seg1, 3=seg2
    contact_stage   TEXT,               -- vía de escalado; NULL = correo directo (ver CONTACT_STAGES)
    last_contacted  TEXT,
    replied_at      TEXT,
    notion_page_id  TEXT,
    notes           TEXT
);

CREATE TABLE IF NOT EXISTS sends (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    prospect_id   INTEGER NOT NULL,
    email         TEXT NOT NULL,
    stage         INTEGER NOT NULL,
    subject       TEXT,
    body          TEXT,
    sent_at       TEXT NOT NULL,
    -- OJO: `status` dice si LOGRAMOS entregar el correo al proveedor
    -- ('sent' / 'error'), y es lo que cuenta sends_today() para el tope
    -- diario. Lo que pase después (entregado, rebotado, marcado como spam)
    -- va en delivery_status, que se rellena por webhook. Son dos cosas
    -- distintas a propósito: un rebote de ayer no puede "devolver" cupo de
    -- envío de hoy.
    status        TEXT DEFAULT 'sent',
    error         TEXT,
    provider            TEXT,   -- "brevo" | "smtp"
    provider_message_id TEXT,   -- id del proveedor, para casar los webhooks
    delivery_status     TEXT,   -- delivered / hard_bounce / spam… (ver webhook_handler.py)
    delivery_detail     TEXT,   -- motivo que da el proveedor, si lo da
    delivery_updated_at TEXT,
    FOREIGN KEY (prospect_id) REFERENCES prospects(id)
);

-- Lista de exclusión: quien pide la baja NUNCA vuelve a recibir nada.
CREATE TABLE IF NOT EXISTS suppression (
    email       TEXT PRIMARY KEY,
    reason      TEXT,
    added_at    TEXT NOT NULL
);

-- Listas de correo: agrupaciones manuales de prospectos (p.ej. para una
-- campaña concreta), independientes del status/stage de envío.
CREATE TABLE IF NOT EXISTS lists (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT UNIQUE NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS list_members (
    list_id     INTEGER NOT NULL,
    prospect_id INTEGER NOT NULL,
    added_at    TEXT NOT NULL,
    UNIQUE (list_id, prospect_id),
    FOREIGN KEY (list_id) REFERENCES lists(id),
    FOREIGN KEY (prospect_id) REFERENCES prospects(id)
);

-- Ajustes de la aplicación editables desde el panel, en pares clave/valor.
-- Es configuración, no datos: sobrevive a reset-data (ver RESETTABLE_TABLES)
-- porque vaciar la base para empezar en producción no debe deshacer lo que
-- alguien haya escrito, por ejemplo, en la guía de estilo de los correos.
-- Una clave que no existe todavía no es un error: get_setting devuelve su
-- valor por defecto, que es el que vive en el código.
CREATE TABLE IF NOT EXISTS settings (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- Estadísticas de cada búsqueda/importación: el embudo detectados -> webs
-- resueltas -> correos encontrados -> correos válidos, y cuánto tardó.
-- Puramente informativo — nada aquí condiciona el resto del sistema.
CREATE TABLE IF NOT EXISTS extraction_runs (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    run_at              TEXT NOT NULL,
    source_type         TEXT NOT NULL,   -- "search" | "scrape" | "csv_import"
    query_or_filename   TEXT,
    detected            INTEGER DEFAULT 0,
    websites_resolved   INTEGER DEFAULT 0,
    emails_found        INTEGER DEFAULT 0,
    emails_valid        INTEGER DEFAULT 0,
    duration_seconds    REAL
);

CREATE INDEX IF NOT EXISTS idx_prospects_status ON prospects(status);
CREATE INDEX IF NOT EXISTS idx_prospects_stage  ON prospects(stage);
CREATE INDEX IF NOT EXISTS idx_sends_prospect   ON sends(prospect_id);
CREATE INDEX IF NOT EXISTS idx_list_members_list     ON list_members(list_id);
CREATE INDEX IF NOT EXISTS idx_list_members_prospect ON list_members(prospect_id);
CREATE INDEX IF NOT EXISTS idx_extraction_runs_run_at ON extraction_runs(run_at);
"""

# Columnas añadidas después de que existieran bases de datos en uso. CREATE
# TABLE IF NOT EXISTS no toca una tabla ya creada, así que hay que añadirlas
# a mano; ver _migrate().
ADDED_COLUMNS = {
    "country": "TEXT",
    "city": "TEXT",
    "category": "TEXT",
    "tags": "TEXT",  # etiquetas manuales, separadas por comas — ver set_tags()
    "email_confidence": "TEXT",  # "found" (visto en la web) vs "guessed" (info@dominio sin confirmar en página) — ver discover.find_contact_email
    "name_needs_review": "INTEGER DEFAULT 0",  # 1 = el nombre puede venir de un título de agregador — ver sources.clean_organisation_name
    "contact_stage": "TEXT",  # vía de escalado para buzones genéricos — ver CONTACT_STAGES
    "target_role": "TEXT",  # qué relación se busca en esta organización — ver TARGET_ROLES
    "manual_reason": "TEXT",  # por qué quedó pendiente de gestión manual — ver STATUS_MANUAL
}

# Lo mismo, para la tabla de envíos: se añadieron al pasar de SMTP a la API de
# Brevo, que devuelve un identificador por mensaje y luego avisa por webhook de
# lo que ha pasado con él. Ver send.py y webhook_handler.py.
ADDED_SEND_COLUMNS = {
    "provider": "TEXT",
    "provider_message_id": "TEXT",
    "delivery_status": "TEXT",
    "delivery_detail": "TEXT",
    "delivery_updated_at": "TEXT",
}

# Índices que no pueden ir en SCHEMA porque son de columnas añadidas después:
# executescript(SCHEMA) corre ANTES de la migración, y en una base antigua la
# columna todavía no existe. Se crean al final de init_db().
POST_MIGRATION_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_sends_provider_msg ON sends(provider_message_id);
"""


# ── Vía de escalado (contact_stage) ──────────────────────────────────────────
# `stage` (entero) cuenta CUÁNTOS correos se han enviado. `contact_stage`
# (texto) es algo distinto: por QUÉ canal vamos, cuando lo único que se
# encontró fue un buzón genérico (info@, contacto@) y no una persona.
#
#   generic_outreach   pendiente de escribir al buzón genérico preguntando
#                      quién es la persona adecuada
#   awaiting_redirect  ya preguntado, esperando que nos den un nombre
#   escalated          nos han dado un contacto nominal; toca la carta de
#                      presentación de verdad, ya a esa persona
#   followup_pending   carta de presentación enviada al contacto nominal;
#                      a partir de aquí, seguimientos normales
#   channel_exhausted  se agotaron los seguimientos al buzón genérico sin
#                      obtener contacto: no se escribe más por esta vía
#
# NULL significa "correo profesional directo desde el principio": esos
# prospectos no entran en esta vía y siguen el circuito de siempre.
CONTACT_STAGES = (
    "generic_outreach",
    "awaiting_redirect",
    "escalated",
    "followup_pending",
    "channel_exhausted",
)


# ── Tipo de relación buscada (target_role) ───────────────────────────────────
# Eje distinto de `category`: `category` dice A QUÉ SE DEDICA la organización
# (Law, Medical…), y esto dice QUÉ RELACIÓN buscamos con ella. Una misma
# fundación puede interesar como donante o como colaborador estratégico, y el
# correo que toca escribir no es el mismo. Ver compose.ROLE_ANGLES.
TARGET_ROLES = (
    "Public Relations",
    "Commercial Direction",
    "Donors / Fundraising",
    "Strategic Collaborators",
)


# ── Prospectos sin contacto accesible (status) ───────────────────────────────
# La regla es que NUNCA se descarta en silencio una organización que se ha
# detectado. Si no se le encuentra un buzón corporativo, entra igual con este
# status: queda identificada y a la vista, esperando que una persona busque el
# contacto a mano. Es un estado terminal del circuito automático — estos
# prospectos no entran nunca en una cola de envío (ver get_prospects(sendable)).
#
# OJO: esto es SOLO para "no se encontró ningún buzón". El caso de "solo hay
# correos nominales (nombre.apellido@)" sigue descartándose por completo y no
# llega hasta aquí: es una exigencia legal (RGPD), no una carencia del sistema.
STATUS_MANUAL = "Manual follow-up required"

# Motivos por los que un prospecto puede quedar en STATUS_MANUAL. Texto corto,
# se enseña tal cual en el panel.
MANUAL_NO_EMAIL = "No corporate email found on the organisation's website"
MANUAL_RESTRICTED = "Only reachable on a restricted platform (LinkedIn, Instagram…)"
MANUAL_NO_WEBSITE = "No website to search for a contact"
MANUAL_NOT_SEARCHED = "Not searched yet — was over this run's website limit"
MANUAL_NAMED_PERSON = "The only address supplied was a named person's — discarded (GDPR)"


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _migrate(conn):
    """Pone al día una base de datos creada con una versión anterior."""
    have = {r[1] for r in conn.execute("PRAGMA table_info(prospects)")}
    added = [c for c in ADDED_COLUMNS if c not in have]
    for col in added:
        conn.execute(f"ALTER TABLE prospects ADD COLUMN {col} {ADDED_COLUMNS[col]}")

    have_sends = {r[1] for r in conn.execute("PRAGMA table_info(sends)")}
    for col, decl in ADDED_SEND_COLUMNS.items():
        if col not in have_sends:
            conn.execute(f"ALTER TABLE sends ADD COLUMN {col} {decl}")

    if "country" in added or "city" in added:
        # Los registros antiguos solo tienen `location` ("Madrid, España").
        # Lo separamos ahora para que se puedan filtrar como el resto.
        rows = conn.execute(
            "SELECT id, location FROM prospects WHERE country IS NULL OR country = ''"
        ).fetchall()
        for row in rows:
            city, country = geo.split_location(row["location"] or "")
            if city or country:
                conn.execute("UPDATE prospects SET city = ?, country = ? WHERE id = ?",
                             (city, country, row["id"]))

    if "name_needs_review" in added:
        # Columna nueva: los registros que ya había no se re-procesan (no se
        # vuelve a visitar su web ni se cambia el nombre guardado), pero sí se
        # marcan para revisión manual los que ya parecían poco fiables con la
        # misma heurística que ahora se aplica a las extracciones nuevas.
        import sources  # import diferido: evita cargar sus dependencias si no hace falta migrar
        rows = conn.execute("SELECT id, organisation, website FROM prospects").fetchall()
        for row in rows:
            _, needs_review = sources.clean_organisation_name(
                row["organisation"] or "", website=row["website"] or "")
            if needs_review:
                conn.execute("UPDATE prospects SET name_needs_review = 1 WHERE id = ?",
                             (row["id"],))

    if "contact_stage" in added:
        # Solo entran en la vía de escalado los que TODAVÍA no se han
        # contactado (stage 0) y cuyo correo es un buzón genérico. A los que
        # ya tienen una secuencia en marcha no se les cambia el guion a mitad
        # de camino: se quedan en NULL y terminan como empezaron. Y los que
        # tienen correo directo nunca entran, que es justo lo que distingue
        # esta vía.
        rows = conn.execute(
            "SELECT id, email FROM prospects WHERE COALESCE(stage, 0) = 0"
        ).fetchall()
        for row in rows:
            if is_generic_mailbox(row["email"] or ""):
                conn.execute(
                    "UPDATE prospects SET contact_stage = 'generic_outreach' WHERE id = ?",
                    (row["id"],))


def init_db():
    with get_db() as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.executescript(POST_MIGRATION_INDEXES)


def now():
    return datetime.utcnow().isoformat(timespec="seconds")


# ── Prospects ────────────────────────────────────────────────────────────────

def _geo_fields(rec: dict) -> tuple[str, str, str]:
    """(ciudad, país, ubicación legible) a partir de lo que traiga el registro.

    Acepta las dos formas: quien busca por país/ciudad las pasa sueltas, y un
    CSV normalmente solo trae `location`. Se rellena lo que falte a partir de
    lo que haya, para que la columna de filtro nunca quede vacía por el camino
    de entrada elegido.
    """
    city = str(rec.get("city", "") or "").strip()
    country = geo.canonical_country(rec.get("country", "")) or str(rec.get("country", "") or "").strip()
    location = str(rec.get("location", "") or "").strip()

    if location and not (city or country):
        city, country = geo.split_location(location)
    if not location:
        location = geo.format_location(city, country)
    return city, country, location


def domain_of(url_or_email: str) -> str:
    """El dominio de una web o de un correo, normalizado y sin www.

    Sirve para las dos cosas porque se usa para compararlas entre sí: si el
    buzón que hemos encontrado no es del dominio de la web de la organización,
    es que viene de otro sitio y no se puede dar por bueno sin mirarlo.
    """
    value = (url_or_email or "").strip().lower()
    if not value:
        return ""
    if "@" in value:
        return value.rsplit("@", 1)[1].strip().strip("/")
    if "://" not in value:
        value = "https://" + value
    return urlparse(value).netloc.split(":")[0].replace("www.", "").strip()


def _needs_review(rec: dict) -> bool:
    """¿Hay que mirar esta ficha a mano antes de fiarse de ella?

    Se respeta lo que ya venga marcado desde la fuente (ver
    sources.clean_organisation_name, que juzga el NOMBRE), y aquí se añade lo
    que solo se puede ver con la ficha entera delante: que el buzón no sea del
    dominio de la propia organización.

    El caso que motivó esto: un resultado de búsqueda que era el titular de un
    reportaje ("Un paseo por siete fundaciones privadas en Barcelona"), cuya
    web era la de la revista y cuyo buzón era un info@ ADIVINADO en el dominio
    de esa revista. Ninguna de las dos señales por separado bastaba; el nombre
    lo detecta sources.clean_organisation_name y el buzón, esto.
    """
    if rec.get("name_needs_review"):
        return True

    email, website = rec.get("email", ""), rec.get("website", "")
    if not email or not website:
        return False

    email_domain, site_domain = domain_of(email), domain_of(website)
    if not email_domain or not site_domain:
        return False

    # Se acepta el subdominio en cualquiera de los dos sentidos: el buzón de
    # "fundacion.example.org" suele ser "@example.org", y al revés también.
    if email_domain == site_domain:
        return False
    if email_domain.endswith("." + site_domain) or site_domain.endswith("." + email_domain):
        return False
    return True


def add_prospect(rec: dict) -> int | None:
    """Inserta un prospecto. Devuelve el id, o None si ya existía.

    Una organización SIN buzón no se descarta: entra con status STATUS_MANUAL
    para que quede identificada y a la vista de quien pueda buscar el contacto
    a mano. Lo que sí se descarta, y sigue igual, es el registro cuyo único
    correo es nominal (nombre.apellido@): eso lo filtran quienes extraen —
    discover.py no devuelve nunca un correo no genérico — y es una exigencia
    del RGPD, no una carencia.
    """
    email = (rec.get("email") or "").lower().strip()
    if email and is_suppressed(email):
        return None

    city, country, location = _geo_fields(rec)
    domain = rec.get("domain") or domain_of(rec.get("website", ""))

    # Sin buzón no hay UNIQUE que valga: el correo se guarda a NULL (SQLite
    # permite tantos NULL como quiera en una columna UNIQUE, pero un solo "")
    # y la deduplicación pasa a ser por dominio, que es lo único que
    # identifica a esa organización mientras no tenga contacto.
    if not email:
        if domain and _has_domain(domain):
            return None
        status = STATUS_MANUAL
        manual_reason = rec.get("manual_reason") or MANUAL_NO_EMAIL
    else:
        # Esta organización ya estaba fichada sin contacto y ahora sí lo hay
        # (otra búsqueda, un CSV, o alguien que lo encontró a mano). Se
        # completa la ficha que ya existe en vez de crear una segunda: si no,
        # el panel enseñaría dos veces la misma organización, una pendiente de
        # gestión manual para siempre y otra en el circuito normal.
        pending = _find_manual_by_domain(domain) if domain else None
        if pending:
            update_prospect(
                pending["id"],
                email=email,
                status="New",
                manual_reason=None,
                email_confidence=rec.get("email_confidence") or "found",
                source_url=rec.get("source_url") or pending.get("source_url") or "",
                contact_stage="generic_outreach" if is_generic_mailbox(email) else None,
                name_needs_review=1 if _needs_review(rec) else 0,
            )
            return pending["id"]
        status = "New"
        manual_reason = None

    with get_db() as conn:
        try:
            cur = conn.execute(
                """INSERT INTO prospects
                   (organisation, domain, email, sector, location, country, city,
                    category, size_hint,
                    website, source_name, source_url, collected_at, relevance_note,
                    status, email_confidence, name_needs_review, contact_stage,
                    target_role, manual_reason)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    rec.get("organisation", ""),
                    domain,
                    email or None,
                    rec.get("sector", ""),
                    location,
                    country,
                    city,
                    rec.get("category", ""),
                    rec.get("size_hint", ""),
                    rec.get("website", ""),
                    rec.get("source_name", "desconocido"),
                    rec.get("source_url", ""),
                    now(),
                    rec.get("relevance_note", ""),
                    status,
                    # "found" = visto tal cual en la web; "guessed" = info@dominio
                    # construido y solo confirmado por DNS MX (ver discover.py).
                    (rec.get("email_confidence") or "found") if email else "",
                    1 if _needs_review(rec) else 0,
                    # Si lo único que hay es un buzón genérico, el prospecto
                    # entra en la vía de escalado: primero se pregunta al buzón
                    # quién es la persona adecuada. Con correo directo va NULL
                    # y el circuito es el de siempre. Ver CONTACT_STAGES. Sin
                    # buzón no entra en ninguna vía: no hay a dónde escribir.
                    "generic_outreach" if is_generic_mailbox(email) else None,
                    rec.get("target_role") or None,
                    manual_reason,
                ),
            )
            return cur.lastrowid
        except sqlite3.IntegrityError:
            return None  # email duplicado


def _has_domain(domain: str) -> bool:
    """¿Tenemos ya una ficha de este dominio? Deduplica a los que no tienen
    correo, que no pueden apoyarse en el UNIQUE de la columna `email`."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT 1 FROM prospects WHERE domain = ? LIMIT 1", (domain,)
        ).fetchone()
    return row is not None


def _find_manual_by_domain(domain: str) -> dict | None:
    """La ficha sin contacto de este dominio, si la hay. Ver add_prospect."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM prospects WHERE domain = ? AND status = ? "
            "AND (email IS NULL OR email = '') LIMIT 1",
            (domain, STATUS_MANUAL),
        ).fetchone()
    return dict(row) if row else None


def get_prospects(status=None, stage=None, limit=None,
                  country=None, city=None, category=None, contact_stage=None,
                  target_role=None, sendable=False):
    """Prospectos, opcionalmente filtrados.

    country se normaliza ("españa" y "Spain" son el mismo país) y city se
    compara sin distinguir mayúsculas, que es como la escribe la gente.

    contact_stage acepta además el valor especial "direct", que selecciona los
    que NO van por la vía de escalado (columna NULL): los que ya tenían un
    correo profesional directo. Ver CONTACT_STAGES.

    sendable=True deja fuera a quien no se le puede escribir: sin buzón o
    pendiente de gestión manual (ver STATUS_MANUAL). Lo usa todo lo que arma
    una cola de envío, para que un prospecto registrado sin contacto no acabe
    nunca en un lote — está en el sistema para que se le vea, no para
    escribirle.
    """
    q = "SELECT * FROM prospects WHERE 1=1"
    params = []
    if sendable:
        q += " AND email IS NOT NULL AND email != '' AND status != ?"
        params.append(STATUS_MANUAL)
    if status:
        q += " AND status = ?"
        params.append(status)
    if target_role:
        q += " AND target_role = ?"
        params.append(target_role)
    if stage is not None:
        q += " AND stage = ?"
        params.append(stage)
    if contact_stage == "direct":
        q += " AND contact_stage IS NULL"
    elif contact_stage:
        q += " AND contact_stage = ?"
        params.append(contact_stage)
    if country:
        q += " AND country = ?"
        params.append(geo.canonical_country(country) or country)
    if city:
        q += " AND LOWER(city) = ?"
        params.append(city.strip().lower())
    if category:
        q += " AND category = ?"
        params.append(category)
    q += " ORDER BY id ASC"
    if limit:
        q += f" LIMIT {int(limit)}"
    with get_db() as conn:
        return [dict(r) for r in conn.execute(q, params).fetchall()]


def get_prospect(prospect_id: int) -> dict | None:
    """Un prospecto por su id."""
    with get_db() as conn:
        row = conn.execute("SELECT * FROM prospects WHERE id = ?",
                           (prospect_id,)).fetchone()
    return dict(row) if row else None


def find_by_email(email: str) -> dict | None:
    """El prospecto que tiene ese correo, o None. El correo es UNIQUE, así que
    sirve para comprobar antes de reasignarlo que no choca con otra ficha."""
    with get_db() as conn:
        row = conn.execute("SELECT * FROM prospects WHERE email = ?",
                           ((email or "").lower().strip(),)).fetchone()
    return dict(row) if row else None


def find_cached_matches(country: str = "", category: str = "", limit: int = 20) -> list[dict]:
    """Prospectos que YA tenemos y podrían servir para una búsqueda nueva,
    antes de lanzar otra ronda de scraping que repetiría trabajo.

    country se compara exacto (normalizado, como en get_prospects). category
    se compara "contiene" (no exacto) contra category Y sector, sin distinguir
    mayúsculas: así sirve tanto si viene una categoría cerrada ("Law") como
    las palabras sueltas de una búsqueda nueva ("despachos de abogados").
    """
    q = "SELECT * FROM prospects WHERE 1=1"
    params = []
    if country:
        q += " AND country = ?"
        params.append(geo.canonical_country(country) or country)
    if category:
        q += " AND (LOWER(category) LIKE ? OR LOWER(sector) LIKE ?)"
        needle = f"%{category.strip().lower()}%"
        params.extend([needle, needle])
    q += " ORDER BY collected_at DESC"
    if limit:
        q += f" LIMIT {int(limit)}"
    with get_db() as conn:
        return [dict(r) for r in conn.execute(q, params).fetchall()]


def distinct_values(column: str) -> list[str]:
    """Valores presentes en una columna — para llenar los desplegables de filtro."""
    if column not in ("country", "city", "category", "sector", "status", "target_role"):
        raise ValueError(f"columna no filtrable: {column}")
    with get_db() as conn:
        rows = conn.execute(
            f"SELECT DISTINCT {column} v FROM prospects "
            f"WHERE {column} IS NOT NULL AND {column} != '' ORDER BY v"
        ).fetchall()
    return [r["v"] for r in rows]


def update_prospect(pid: int, **fields):
    if not fields:
        return
    sets = ", ".join(f"{k} = ?" for k in fields)
    with get_db() as conn:
        conn.execute(f"UPDATE prospects SET {sets} WHERE id = ?",
                     [*fields.values(), pid])


# ── Vía de escalado ──────────────────────────────────────────────────────────
# Lectura y escritura de contact_stage. Se pasa siempre por aquí en vez de
# hacer update_prospect(contact_stage=...) a pelo, para que un valor mal
# escrito salte en el momento y no se descubra tres semanas después viendo
# que a alguien no se le ha escrito nunca.

def get_contact_stage(prospect_id: int) -> str | None:
    """La vía de escalado de un prospecto, o None si va por correo directo."""
    with get_db() as conn:
        row = conn.execute("SELECT contact_stage FROM prospects WHERE id = ?",
                           (prospect_id,)).fetchone()
    return row["contact_stage"] if row else None


def set_contact_stage(prospect_id: int, contact_stage: str | None, **fields):
    """Cambia la vía de escalado de un prospecto.

    Acepta campos extra (email, status, notes…) para que un cambio de vía y
    lo que lo acompaña se escriban de una vez: al escalar, por ejemplo, el
    correo nuevo y el contact_stage tienen que moverse juntos o ninguno.
    """
    if contact_stage is not None and contact_stage not in CONTACT_STAGES:
        raise ValueError(
            f"contact_stage no válido: {contact_stage!r} "
            f"(esperado uno de {', '.join(CONTACT_STAGES)}, o None)")
    update_prospect(prospect_id, contact_stage=contact_stage, **fields)


def count_by_contact_stage() -> dict:
    """Cuántos prospectos hay en cada vía de escalado, para el panel de estado."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT contact_stage, COUNT(*) c FROM prospects "
            "WHERE contact_stage IS NOT NULL GROUP BY contact_stage"
        ).fetchall()
    return {r["contact_stage"]: r["c"] for r in rows}


# ── Tipo de relación buscada ─────────────────────────────────────────────────

def set_target_role(prospect_id: int, target_role: str | None, **fields):
    """Cambia el tipo de relación que se busca con esta organización.

    Se valida igual que contact_stage y por el mismo motivo: un valor mal
    escrito no daría error en SQLite, simplemente dejaría al prospecto fuera
    de todos los filtros sin que nadie se entere.
    """
    if target_role is not None and target_role not in TARGET_ROLES:
        raise ValueError(
            f"target_role no válido: {target_role!r} "
            f"(esperado uno de {', '.join(TARGET_ROLES)}, o None)")
    update_prospect(prospect_id, target_role=target_role, **fields)


def count_by_target_role() -> dict:
    """Cuántos prospectos hay buscando cada tipo de relación."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT target_role, COUNT(*) c FROM prospects "
            "WHERE target_role IS NOT NULL AND target_role != '' GROUP BY target_role"
        ).fetchall()
    return {r["target_role"]: r["c"] for r in rows}


def delete_prospect(prospect_id: int):
    """Borra un prospecto y sus envíos asociados.

    No toca `suppression`: si la persona pidió la baja, esa constancia debe
    quedarse aunque se borre su ficha, para que no se le vuelva a contactar.
    """
    with get_db() as conn:
        conn.execute("DELETE FROM sends WHERE prospect_id = ?", (prospect_id,))
        conn.execute("DELETE FROM list_members WHERE prospect_id = ?", (prospect_id,))
        conn.execute("DELETE FROM prospects WHERE id = ?", (prospect_id,))


# ── Etiquetas manuales ───────────────────────────────────────────────────────
# Distintas de `category` (que pone la IA sola): estas las escribe una persona,
# para agrupar prospectos como le convenga a ella. Se guardan como texto
# separado por comas, igual que los campos multi_select al sincronizar con
# Notion (ver notion_sync.py).

def set_tags(prospect_id: int, tags_list: list[str]):
    """Reemplaza las etiquetas de un prospecto por las de tags_list."""
    cleaned = sorted({t.strip() for t in tags_list if t and t.strip()})
    update_prospect(prospect_id, tags=", ".join(cleaned))


def get_all_tags() -> list[str]:
    """Etiquetas distintas usadas en algún prospecto, para el desplegable de filtro."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT DISTINCT tags FROM prospects WHERE tags IS NOT NULL AND tags != ''"
        ).fetchall()
    tags = set()
    for row in rows:
        tags.update(t.strip() for t in row["tags"].split(",") if t.strip())
    return sorted(tags)


# ── Estadísticas de extracción ───────────────────────────────────────────────
# Un registro por cada búsqueda/scrape/importación, con el embudo completo:
# detectados -> webs resueltas -> correos encontrados -> correos válidos.

def log_extraction_run(source_type: str, query_or_filename: str = "",
                       detected: int = 0, websites_resolved: int = 0,
                       emails_found: int = 0, emails_valid: int = 0,
                       duration_seconds: float = 0.0) -> int:
    with get_db() as conn:
        cur = conn.execute(
            """INSERT INTO extraction_runs
               (run_at, source_type, query_or_filename, detected,
                websites_resolved, emails_found, emails_valid, duration_seconds)
               VALUES (?,?,?,?,?,?,?,?)""",
            (now(), source_type, query_or_filename, detected,
             websites_resolved, emails_found, emails_valid, duration_seconds),
        )
        return cur.lastrowid


def get_extraction_runs(limit: int = 20) -> list[dict]:
    """Las ejecuciones más recientes primero."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM extraction_runs ORDER BY run_at DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    return [dict(r) for r in rows]


# ── Envíos ───────────────────────────────────────────────────────────────────

def normalise_message_id(message_id: str) -> str:
    """Deja el id del proveedor en una forma comparable.

    La API de Brevo devuelve el id entre ángulos —<2026…@smtp-relay.mailin.fr>—
    y luego el webhook manda unas veces con ángulos y otras sin ellos. Si no se
    normaliza, el evento no casa con su envío y el rebote se pierde.
    """
    return (message_id or "").strip().strip("<>").strip().lower()


def log_send(prospect_id, email, stage, subject, body, status="sent", error=None,
             provider=None, provider_message_id=None) -> int:
    """Registra un envío y devuelve el id de la fila.

    provider_message_id es el identificador que devuelve el proveedor; es lo
    que permite casar después un webhook de rebote con este envío concreto.
    """
    with get_db() as conn:
        cur = conn.execute(
            """INSERT INTO sends (prospect_id, email, stage, subject, body, sent_at,
                                  status, error, provider, provider_message_id)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (prospect_id, email, stage, subject, body, now(), status, error,
             provider, normalise_message_id(provider_message_id) or None),
        )
        return cur.lastrowid


def find_send_by_message_id(message_id: str) -> dict | None:
    """El envío al que corresponde un id de proveedor, o None si no es nuestro.

    Si por lo que sea hubiera más de uno, se devuelve el más reciente.
    """
    key = normalise_message_id(message_id)
    if not key:
        return None
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM sends WHERE provider_message_id = ? "
            "ORDER BY sent_at DESC LIMIT 1", (key,)).fetchone()
    return dict(row) if row else None


def update_send_delivery(send_id: int, delivery_status: str, detail: str = ""):
    """Anota lo que el proveedor dice que ha pasado con un envío.

    No toca `status` ni `sent_at`: el envío se hizo igual, y el tope diario se
    cuenta con esos campos. Aquí solo se apunta el destino final del mensaje.
    """
    with get_db() as conn:
        conn.execute(
            "UPDATE sends SET delivery_status = ?, delivery_detail = ?, "
            "delivery_updated_at = ? WHERE id = ?",
            (delivery_status, (detail or "")[:300], now(), send_id))


def get_sends_for_prospect(prospect_id: int) -> list[dict]:
    """Historial de envíos de un prospecto, el más reciente primero."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM sends WHERE prospect_id = ? ORDER BY sent_at DESC",
            (prospect_id,)).fetchall()
    return [dict(r) for r in rows]


def sends_today() -> int:
    today = datetime.utcnow().date().isoformat()
    with get_db() as conn:
        row = conn.execute(
            "SELECT COUNT(*) c FROM sends WHERE status='sent' AND sent_at LIKE ?",
            (f"{today}%",),
        ).fetchone()
        return row["c"] if row else 0


# ── Lista de exclusión (bajas) ───────────────────────────────────────────────

def suppress(email: str, reason: str = "solicitud de baja"):
    with get_db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO suppression (email, reason, added_at) VALUES (?,?,?)",
            (email.lower().strip(), reason, now()),
        )
        conn.execute("UPDATE prospects SET status='Unsubscribed' WHERE email = ?",
                     (email.lower().strip(),))


def is_suppressed(email: str) -> bool:
    with get_db() as conn:
        row = conn.execute("SELECT 1 FROM suppression WHERE email = ?",
                           (email.lower().strip(),)).fetchone()
        return row is not None


# ── Listas de correo ─────────────────────────────────────────────────────────

def create_list(name: str) -> int | None:
    """Crea una lista nueva. Devuelve el id, o None si el nombre ya existía."""
    name = name.strip()
    if not name:
        return None
    with get_db() as conn:
        try:
            cur = conn.execute(
                "INSERT INTO lists (name, created_at) VALUES (?, ?)",
                (name, now()),
            )
            return cur.lastrowid
        except sqlite3.IntegrityError:
            return None  # nombre duplicado


def get_lists() -> list[dict]:
    """Todas las listas, con el número de miembros de cada una."""
    with get_db() as conn:
        rows = conn.execute(
            """SELECT l.id, l.name, l.created_at, COUNT(m.prospect_id) AS member_count
               FROM lists l
               LEFT JOIN list_members m ON m.list_id = l.id
               GROUP BY l.id
               ORDER BY l.name"""
        ).fetchall()
    return [dict(r) for r in rows]


def add_to_list(list_id: int, prospect_id: int) -> bool:
    """Añade un prospecto a una lista. Devuelve False si ya estaba en ella."""
    with get_db() as conn:
        try:
            conn.execute(
                "INSERT INTO list_members (list_id, prospect_id, added_at) VALUES (?, ?, ?)",
                (list_id, prospect_id, now()),
            )
            return True
        except sqlite3.IntegrityError:
            return False  # ya estaba en la lista


def remove_from_list(list_id: int, prospect_id: int):
    with get_db() as conn:
        conn.execute(
            "DELETE FROM list_members WHERE list_id = ? AND prospect_id = ?",
            (list_id, prospect_id),
        )


def get_list_members(list_id: int) -> list[dict]:
    """Prospectos de una lista, con sus datos completos."""
    with get_db() as conn:
        rows = conn.execute(
            """SELECT p.*, m.added_at AS added_to_list_at
               FROM list_members m
               JOIN prospects p ON p.id = m.prospect_id
               WHERE m.list_id = ?
               ORDER BY m.added_at DESC""",
            (list_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_lists_for_prospect(prospect_id: int) -> list[dict]:
    """Listas a las que pertenece un prospecto."""
    with get_db() as conn:
        rows = conn.execute(
            """SELECT l.id, l.name
               FROM lists l
               JOIN list_members m ON m.list_id = l.id
               WHERE m.prospect_id = ?
               ORDER BY l.name""",
            (prospect_id,),
        ).fetchall()
    return [dict(r) for r in rows]


# ── Ajustes de la aplicación ────────────────────────────────────────────────
# Pares clave/valor para lo que alguien tiene que poder cambiar sin tocar el
# código ni el .env. Hoy solo lo usa la guía de estilo de los correos
# (SETTING_EMAIL_STYLE_GUIDE), pero la forma sirve para lo que venga.
#
# Por qué en la base de datos y no en el .env: el .env lo edita quien tiene
# acceso al servidor, y esto tiene que poder cambiarlo quien solo entra al
# panel. Además cambia en caliente — no hay que reiniciar nada.

SETTING_EMAIL_STYLE_GUIDE = "email_style_guide"


def get_setting(key: str, default: str = "") -> str:
    """El valor guardado para esa clave, o `default` si nadie la ha tocado.

    Devolver el defecto cuando no hay fila es lo que permite que el valor de
    referencia viva en el código: mientras nadie edite nada, lo que manda es lo
    que dice el módulo que corresponda, y no una copia envejecida en la base.
    """
    init_db()
    with get_db() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    """Guarda un ajuste. Sobrescribe el anterior."""
    init_db()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
            "updated_at = excluded.updated_at",
            (key, value, now()))


def clear_setting(key: str) -> bool:
    """Borra el ajuste para que vuelva a mandar el valor por defecto del código.

    Es la vuelta atrás de verdad: no guarda una copia del texto original —que
    quedaría congelada si mañana cambia el defecto— sino que quita la fila y
    deja que get_setting devuelva otra vez lo que diga el código.
    """
    init_db()
    with get_db() as conn:
        cur = conn.execute("DELETE FROM settings WHERE key = ?", (key,))
        return cur.rowcount > 0


def setting_updated_at(key: str) -> str:
    """Cuándo se guardó por última vez, o "" si nunca se ha tocado."""
    init_db()
    with get_db() as conn:
        row = conn.execute("SELECT updated_at FROM settings WHERE key = ?",
                           (key,)).fetchone()
    return row["updated_at"] if row else ""


# ── Vaciado para pasar a producción ─────────────────────────────────────────

# Tablas que se vacían, en orden: primero las que apuntan a otras, para que no
# quede ninguna fila huérfana apuntando a un prospecto que ya no existe.
RESETTABLE_TABLES = ["list_members", "lists", "sends", "extraction_runs", "prospects"]

# `settings` tampoco está: son los ajustes que alguien ha escrito desde el
# panel (la guía de estilo, por ejemplo). Vaciar la base para empezar a
# trabajar en serio no tiene por qué borrar cómo se ha decidido que suenen los
# correos. Para volver al texto de fábrica está el botón "Restore default".
#
# `suppression` NO está en esa lista, y no es un olvido. Es la lista de quien
# pidió no volver a recibir nada: es la única tabla cuyo contenido protege a
# alguien de fuera en vez de describir nuestro trabajo. Borrarla haría que una
# baja atendida en su día dejara de constar, y la siguiente campaña volvería a
# escribir a esa dirección — exactamente lo que el RGPD art. 21 prohíbe.
# Sobrevive al vaciado a propósito, como ya sobrevive a delete_prospect().


def count_rows() -> dict:
    """Cuántas filas hay en cada tabla. Para poder enseñar el antes y el después."""
    init_db()
    conteos = {}
    with get_db() as conn:
        for tabla in RESETTABLE_TABLES + ["suppression", "settings"]:
            conteos[tabla] = conn.execute(f"SELECT COUNT(*) FROM {tabla}").fetchone()[0]
    return conteos


def reset_data(keep_suppression: bool = True) -> dict:
    """Deja la base vacía. Devuelve {tabla: filas_borradas}.

    Es un borrado de verdad: las filas dejan de existir, no se marcan como
    ocultas. La diferencia importa — un prospecto de prueba "oculto" seguiría
    contando para el tope diario de envíos y podría reaparecer en cualquier
    consulta que se escribiera después sin acordarse del filtro.

    keep_suppression=True (lo normal) conserva la lista de bajas. Ponerlo a
    False borra también constancia de quién pidió no ser contactado: sólo tiene
    sentido sobre una base de pruebas de usar y tirar, nunca sobre una que haya
    enviado correo de verdad.
    """
    init_db()
    tablas = list(RESETTABLE_TABLES)
    if not keep_suppression:
        tablas.append("suppression")

    borradas = {}
    with get_db() as conn:
        for tabla in tablas:
            borradas[tabla] = conn.execute(f"SELECT COUNT(*) FROM {tabla}").fetchone()[0]
            conn.execute(f"DELETE FROM {tabla}")
        # Los contadores AUTOINCREMENT se reinician para que la base nueva
        # empiece en el id 1 y no en el que dejaran los datos de prueba.
        conn.execute("DELETE FROM sqlite_sequence WHERE name IN (%s)"
                     % ",".join("?" * len(tablas)), tablas)

    # VACUUM va fuera de la transacción: SQLite no lo admite dentro de una.
    conn2 = sqlite3.connect(DB_PATH)
    try:
        conn2.execute("VACUUM")
    finally:
        conn2.close()

    return borradas


def stats() -> dict:
    with get_db() as conn:
        def one(q, *p):
            r = conn.execute(q, p).fetchone()
            return r[0] if r else 0
        return {
            "prospectos_total": one("SELECT COUNT(*) FROM prospects"),
            # "Sin contactar" son los que ESTÁN esperando un primer correo. Los
            # que no tienen buzón no esperan nada del sistema — esperan a una
            # persona — así que se cuentan aparte y no inflan esta cifra.
            "sin_contactar": one(
                "SELECT COUNT(*) FROM prospects WHERE stage=0 AND status != ? "
                "AND email IS NOT NULL AND email != ''", STATUS_MANUAL),
            "pendientes_manual": one(
                "SELECT COUNT(*) FROM prospects WHERE status = ?", STATUS_MANUAL),
            "contactados": one("SELECT COUNT(*) FROM prospects WHERE stage>0"),
            "respondieron": one("SELECT COUNT(*) FROM prospects WHERE replied_at IS NOT NULL"),
            # Vía de escalado: cuántos van por buzón genérico y cuántos de
            # esos ya han desembocado en una persona concreta.
            "via_buzon_generico": one(
                "SELECT COUNT(*) FROM prospects WHERE contact_stage IS NOT NULL"),
            "escalados_a_persona": one(
                "SELECT COUNT(*) FROM prospects WHERE contact_stage IN ('escalated','followup_pending')"),
            "bajas": one("SELECT COUNT(*) FROM suppression"),
            "envios_hoy": sends_today(),
        }
