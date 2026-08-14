"""
storage.py — base de datos local (SQLite, sin coste, sin servidor).

Guarda el rastro de auditoría que exige el GDPR: de dónde salió cada contacto,
cuándo, con qué justificación y qué se le ha enviado. Si un destinatario
pregunta "¿de dónde habéis sacado mi correo?", la respuesta está aquí.
"""
import sqlite3
from datetime import datetime
from contextlib import contextmanager

import geo
from config import DB_PATH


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
    status        TEXT DEFAULT 'sent',
    error         TEXT,
    FOREIGN KEY (prospect_id) REFERENCES prospects(id)
);

-- Lista de exclusión: quien pide la baja NUNCA vuelve a recibir nada.
CREATE TABLE IF NOT EXISTS suppression (
    email       TEXT PRIMARY KEY,
    reason      TEXT,
    added_at    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_prospects_status ON prospects(status);
CREATE INDEX IF NOT EXISTS idx_prospects_stage  ON prospects(stage);
CREATE INDEX IF NOT EXISTS idx_sends_prospect   ON sends(prospect_id);
"""

# Columnas añadidas después de que existieran bases de datos en uso. CREATE
# TABLE IF NOT EXISTS no toca una tabla ya creada, así que hay que añadirlas
# a mano; ver _migrate().
ADDED_COLUMNS = {
    "country": "TEXT",
    "city": "TEXT",
    "category": "TEXT",
}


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


def init_db():
    with get_db() as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)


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


def add_prospect(rec: dict) -> int | None:
    """Inserta un prospecto. Devuelve el id, o None si ya existía."""
    if not rec.get("email"):
        return None
    if is_suppressed(rec["email"]):
        return None

    city, country, location = _geo_fields(rec)

    with get_db() as conn:
        try:
            cur = conn.execute(
                """INSERT INTO prospects
                   (organisation, domain, email, sector, location, country, city,
                    category, size_hint,
                    website, source_name, source_url, collected_at, relevance_note,
                    status)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    rec.get("organisation", ""),
                    rec.get("domain", ""),
                    rec.get("email", "").lower().strip(),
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
                    "New",
                ),
            )
            return cur.lastrowid
        except sqlite3.IntegrityError:
            return None  # email duplicado


def get_prospects(status=None, stage=None, limit=None,
                  country=None, city=None, category=None):
    """Prospectos, opcionalmente filtrados.

    country se normaliza ("españa" y "Spain" son el mismo país) y city se
    compara sin distinguir mayúsculas, que es como la escribe la gente.
    """
    q = "SELECT * FROM prospects WHERE 1=1"
    params = []
    if status:
        q += " AND status = ?"
        params.append(status)
    if stage is not None:
        q += " AND stage = ?"
        params.append(stage)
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


def distinct_values(column: str) -> list[str]:
    """Valores presentes en una columna — para llenar los desplegables de filtro."""
    if column not in ("country", "city", "category", "sector", "status"):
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


# ── Envíos ───────────────────────────────────────────────────────────────────

def log_send(prospect_id, email, stage, subject, body, status="sent", error=None):
    with get_db() as conn:
        conn.execute(
            """INSERT INTO sends (prospect_id, email, stage, subject, body, sent_at, status, error)
               VALUES (?,?,?,?,?,?,?,?)""",
            (prospect_id, email, stage, subject, body, now(), status, error),
        )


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


def stats() -> dict:
    with get_db() as conn:
        def one(q, *p):
            r = conn.execute(q, p).fetchone()
            return r[0] if r else 0
        return {
            "prospectos_total": one("SELECT COUNT(*) FROM prospects"),
            "sin_contactar": one("SELECT COUNT(*) FROM prospects WHERE stage=0"),
            "contactados": one("SELECT COUNT(*) FROM prospects WHERE stage>0"),
            "respondieron": one("SELECT COUNT(*) FROM prospects WHERE replied_at IS NOT NULL"),
            "bajas": one("SELECT COUNT(*) FROM suppression"),
            "envios_hoy": sends_today(),
        }
