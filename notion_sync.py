"""
notion_sync.py — envía los prospectos a la misma base de datos de Notion.

Reutiliza el enfoque del plugin de WordPress: lee el esquema real de la base
de datos y se adapta a los nombres de columna que existan, en vez de asumirlos.
"""
import json
import urllib.request
import urllib.error

from config import NOTION_TOKEN, NOTION_DB_ID
import storage

API = "https://api.notion.com/v1"
HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Content-Type": "application/json",
    "Notion-Version": "2022-06-28",
}

ALIASES = {
    "organisation": ["Name", "Nombre", "Organisation", "Organización"],
    "email":        ["Email", "Correo", "Correo electrónico"],
    "sector":       ["Sector", "Industry", "Sector / Industria"],
    "location":     ["Location", "Ubicación"],
    "category":     ["Tipo de trabajo", "Type of work", "Categoría", "Category", "Tipo"],
    "country":      ["País", "Country", "Pais"],
    "city":         ["Ciudad", "City"],
    "status":       ["Status", "Estado", "Stage", "Etapa"],
    "source_name":  ["Source", "Origen", "Fuente"],
    "website":      ["Website", "Web", "Sitio web"],
    "relevance_note": ["Notes", "Notas", "Relevancia"],
}


def _request(method: str, url: str, payload: dict | None = None):
    data = json.dumps(payload).encode() if payload else None
    req = urllib.request.Request(url, data=data, headers=HEADERS, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read()), None
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        try:
            msg = json.loads(body).get("message", body)
        except Exception:
            msg = body
        return None, msg
    except Exception as e:
        return None, str(e)


_schema_cache = None


def get_schema(force=False):
    global _schema_cache
    if _schema_cache is not None and not force:
        return _schema_cache
    if not NOTION_TOKEN or not NOTION_DB_ID:
        return None
    data, err = _request("GET", f"{API}/databases/{NOTION_DB_ID}")
    if err:
        print(f"Notion: no se pudo leer el esquema — {err}")
        return None
    _schema_cache = {k: v.get("type") for k, v in data.get("properties", {}).items()}
    return _schema_cache


def _resolve(field: str, schema: dict) -> str | None:
    for cand in ALIASES.get(field, []):
        if cand in schema:
            return cand
    for cand in ALIASES.get(field, []):
        for real in schema:
            if real.lower() == cand.lower():
                return real
    return None


def _format(ptype: str, value: str):
    value = str(value).strip()
    if not value:
        return None
    if ptype == "title":
        return {"title": [{"text": {"content": value[:1900]}}]}
    if ptype == "rich_text":
        return {"rich_text": [{"text": {"content": value[:1900]}}]}
    if ptype == "email":
        return {"email": value}
    if ptype == "url":
        if not value.startswith("http"):
            value = "https://" + value
        return {"url": value[:300]}
    if ptype == "select":
        return {"select": {"name": value[:90]}}
    if ptype == "status":
        return {"status": {"name": value[:90]}}
    if ptype == "multi_select":
        parts = [p.strip() for p in value.split(",") if p.strip()]
        return {"multi_select": [{"name": p[:90]} for p in parts]} if parts else None
    if ptype == "number":
        try:
            return {"number": float(value)}
        except ValueError:
            return None
    return {"rich_text": [{"text": {"content": value[:1900]}}]}


def push_prospect(prospect: dict) -> str | None:
    """Crea la fila en Notion. Devuelve el page_id."""
    schema = get_schema()
    if not schema:
        return None

    props = {}
    # título
    for name, ptype in schema.items():
        if ptype == "title":
            props[name] = _format("title", prospect.get("organisation", "Sin nombre"))
            break

    mapping = {
        "email": prospect.get("email", ""),
        "sector": prospect.get("sector", ""),
        "location": prospect.get("location", ""),
        "category": prospect.get("category", ""),
        "country": prospect.get("country", ""),
        "city": prospect.get("city", ""),
        "status": "New",
        "source_name": prospect.get("source_name", ""),
        "website": prospect.get("website", ""),
        "relevance_note": prospect.get("relevance_note", ""),
    }
    for field, value in mapping.items():
        prop = _resolve(field, schema)
        if not prop:
            continue
        formatted = _format(schema[prop], value)
        if formatted:
            props[prop] = formatted

    data, err = _request("POST", f"{API}/pages", {
        "parent": {"database_id": NOTION_DB_ID},
        "properties": props,
    })
    if err:
        print(f"  Notion: error — {err}")
        return None
    return data.get("id")


def sync_all(limit: int | None = None) -> int:
    """Envía a Notion los prospectos que aún no tienen page_id."""
    if not NOTION_TOKEN or not NOTION_DB_ID:
        print("Notion no configurado (NOTION_TOKEN / NOTION_DB_ID)")
        return 0

    rows = [p for p in storage.get_prospects() if not p.get("notion_page_id")]
    if limit:
        rows = rows[:limit]

    print(f"Sincronizando {len(rows)} prospectos con Notion…")
    ok = 0
    for p in rows:
        page_id = push_prospect(p)
        if page_id:
            storage.update_prospect(p["id"], notion_page_id=page_id)
            ok += 1
            print(f"  OK: {p['organisation'][:45]}")
    print(f"Sincronizados: {ok}/{len(rows)}")
    return ok
