"""
notion_outreach.py — base de datos de seguimiento de campañas en Notion.

Crea (una sola vez) una base de datos con las columnas adecuadas para ver el
estado de cada contacto, y después mantiene sincronizado ese estado:
Contactado → Sin respuesta → Respondió / Baja.
"""
import json
import urllib.request
import urllib.error

from config import NOTION_TOKEN, NOTION_PARENT_PAGE_ID, NOTION_OUTREACH_DB_ID
import storage

API = "https://api.notion.com/v1"


def _headers():
    return {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Content-Type": "application/json",
        "Notion-Version": "2022-06-28",
    }


def _request(method: str, url: str, payload: dict | None = None):
    data = json.dumps(payload).encode() if payload else None
    req = urllib.request.Request(url, data=data, headers=_headers(), method=method)
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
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


# ── Estados del embudo ───────────────────────────────────────────────────────
STATUS_OPTIONS = [
    {"name": "New",          "color": "default"},
    {"name": "Contacted",    "color": "blue"},
    {"name": "Following up", "color": "purple"},
    {"name": "Replied",      "color": "green"},
    {"name": "No reply",     "color": "gray"},
    {"name": "Bounced",      "color": "orange"},
    {"name": "Unsubscribed", "color": "red"},
]

# Columnas añadidas después de que ya hubiera bases de seguimiento creadas.
# Se declaran aparte porque hay que añadirlas también a las bases existentes;
# ver _ensure_properties(). "Tipo de trabajo" es select para poder agrupar el
# tablero por él, que es justo para lo que sirve.
LATER_PROPERTIES = {
    "Tipo de trabajo": {"select": {}},
    "País":            {"select": {}},
    "Ciudad":          {"rich_text": {}},
}


def create_outreach_database(parent_page_id: str = "") -> str | None:
    """Crea la base de datos de seguimiento. Devuelve su ID.

    Necesitas el ID de una página de Notion donde crearla, y esa página debe
    estar compartida con tu integración (••• → Connections).
    """
    parent = parent_page_id or NOTION_PARENT_PAGE_ID
    if not NOTION_TOKEN:
        print("Falta NOTION_TOKEN en .env")
        return None
    if not parent:
        print("Falta NOTION_PARENT_PAGE_ID en .env (ID de la página donde crearla)")
        return None

    schema = {
        "Organización":  {"title": {}},
        "Email":         {"email": {}},
        "Estado":        {"select": {"options": STATUS_OPTIONS}},
        "Etapa":         {"number": {}},          # 1=carta1, 2=seg1, 3=seg2
        "Último contacto": {"date": {}},
        "Respondió":     {"date": {}},
        "Sector":        {"rich_text": {}},
        "Ubicación":     {"rich_text": {}},
        "Web":           {"url": {}},
        "Fuente":        {"rich_text": {}},
        "Relevancia":    {"rich_text": {}},
        "Notas":         {"rich_text": {}},
        **LATER_PROPERTIES,
    }

    payload = {
        "parent": {"type": "page_id", "page_id": parent},
        "title": [{"type": "text", "text": {"content": "Prospección — Seguimiento de campañas"}}],
        "description": [{"type": "text", "text": {
            "content": "Estado de cada organización contactada. Se actualiza automáticamente desde el sistema de prospección."
        }}],
        "properties": schema,
    }

    data, err = _request("POST", f"{API}/databases", payload)
    if err:
        print(f"No se pudo crear la base de datos: {err}")
        return None

    db_id = data.get("id", "").replace("-", "")
    print("OK: Base de datos creada en Notion")
    print(f"  ID: {db_id}")
    print(f"  URL: {data.get('url','')}")
    print("\n  Añade esta línea a tu .env:")
    print(f"  NOTION_OUTREACH_DB_ID={db_id}")
    return db_id


# ── Sincronización ───────────────────────────────────────────────────────────

def _ensure_properties(db: str) -> set[str]:
    """Devuelve las columnas que tiene la base, añadiendo antes las que falten.

    Notion rechaza la página ENTERA si le mandas una propiedad que no existe.
    Como las bases creadas antes de esta versión no tienen las columnas nuevas,
    hay que mirar el esquema real y ampliarlo, no darlo por hecho.
    """
    data, err = _request("GET", f"{API}/databases/{db}")
    if err:
        print(f"  (no se pudo leer el esquema de Notion: {err})")
        return set()

    have = set(data.get("properties", {}))
    missing = {k: v for k, v in LATER_PROPERTIES.items() if k not in have}
    if not missing:
        return have

    _, err = _request("PATCH", f"{API}/databases/{db}", {"properties": missing})
    if err:
        # Sin permiso para cambiar el esquema seguimos sincronizando lo demás.
        print(f"  (no se pudieron añadir columnas nuevas a Notion: {err})")
        return have

    print(f"  columnas añadidas a Notion: {', '.join(missing)}")
    return have | set(missing)


def _props_from(p: dict, available: set[str] | None = None) -> dict:
    def rt(v):
        v = str(v or "").strip()
        return {"rich_text": [{"text": {"content": v[:1900]}}]} if v else None

    def sel(v):
        v = str(v or "").strip()
        return {"select": {"name": v[:90]}} if v else None

    def dt(v):
        return {"date": {"start": v}} if v else None

    props = {
        "Organización": {"title": [{"text": {"content": (p.get("organisation") or "Sin nombre")[:1900]}}]},
        "Etapa": {"number": int(p.get("stage") or 0)},
    }

    optional = {
        "Email": {"email": p["email"]} if p.get("email") else None,
        "Estado": sel(p.get("status")),
        "Último contacto": dt(p.get("last_contacted")),
        "Respondió": dt(p.get("replied_at")),
        "Sector": rt(p.get("sector")),
        "Ubicación": rt(p.get("location")),
        "Tipo de trabajo": sel(p.get("category")),
        "País": sel(p.get("country")),
        "Ciudad": rt(p.get("city")),
        "Fuente": rt(p.get("source_name")),
        "Relevancia": rt(p.get("relevance_note")),
        "Notas": rt(p.get("notes")),
    }
    if p.get("website"):
        url = p["website"]
        if not url.startswith("http"):
            url = "https://" + url
        optional["Web"] = {"url": url[:300]}

    props.update({k: v for k, v in optional.items() if v})
    if available:
        props = {k: v for k, v in props.items() if k in available}
    return props


def sync(db_id: str = "", limit: int | None = None) -> dict:
    """Crea o actualiza la fila de cada prospecto en la base de seguimiento."""
    db = db_id or NOTION_OUTREACH_DB_ID
    if not NOTION_TOKEN or not db:
        print("Falta NOTION_TOKEN o NOTION_OUTREACH_DB_ID en .env")
        print("Ejecuta primero: python main.py notion-create")
        return {}

    storage.init_db()
    rows = storage.get_prospects()
    if limit:
        rows = rows[:limit]

    available = _ensure_properties(db)

    created = updated = failed = 0
    print(f"Sincronizando {len(rows)} prospectos…")

    for p in rows:
        props = _props_from(p, available)
        page_id = p.get("notion_page_id")

        if page_id:
            _, err = _request("PATCH", f"{API}/pages/{page_id}", {"properties": props})
            if err:
                print(f"  ERROR: {p['organisation'][:40]}: {err}")
                failed += 1
            else:
                updated += 1
        else:
            data, err = _request("POST", f"{API}/pages", {
                "parent": {"database_id": db},
                "properties": props,
            })
            if err:
                print(f"  ERROR: {p['organisation'][:40]}: {err}")
                failed += 1
            else:
                storage.update_prospect(p["id"], notion_page_id=data.get("id"))
                created += 1

    result = {"creados": created, "actualizados": updated, "fallidos": failed}
    print(f"\n{result}")
    return result
