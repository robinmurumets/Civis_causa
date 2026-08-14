"""
sources.py — de dónde salen las organizaciones (fase 1: extracción).

Cada fuente es una función que devuelve una lista de dicts. Añadir una fuente
nueva es escribir una función más y registrarla en SOURCES.

IMPORTANTE — elegir bien las fuentes:
  ✓ Registros públicos, directorios sectoriales, portales de datos abiertos,
    webs corporativas propias. Información publicada deliberadamente.
  ✗ LinkedIn y similares: prohibido por sus condiciones de uso y con riesgo
    legal añadido. No se incluye ningún adaptador para ellos a propósito.
"""
import csv
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urljoin, urlencode

from bs4 import BeautifulSoup

import geo
from config import DATA_DIR, GOOGLE_SEARCH_API_KEY, GOOGLE_SEARCH_CX, BRAVE_SEARCH_API_KEY
from fetcher import get
from discover import find_contact_email


# ── Consulta con ubicación ───────────────────────────────────────────────────

def build_query(what: str, city: str = "", country: str = "") -> str:
    """Monta la consulta de búsqueda a partir de qué se busca y dónde.

    La ciudad siempre entra en el texto: es la señal más fuerte y la que la
    gente pone al buscar de verdad ("despachos de abogados Sevilla"). El país
    solo se añade si no hay ciudad, porque cuando ya hay ciudad no aporta y
    encima ensucia la consulta mezclando idiomas; para acotar por país ya se
    manda el código ISO a la API, que es más fiable que la palabra.
    """
    parts = [what.strip()]
    if city.strip():
        parts.append(city.strip())
    elif country.strip():
        parts.append(geo.canonical_country(country) or country.strip())
    return " ".join(p for p in parts if p)


def _location_fields(city: str = "", country: str = "") -> dict:
    """Los campos de ubicación que se copian a cada resultado encontrado."""
    country = geo.canonical_country(country) or country.strip()
    return {
        "city": city.strip(),
        "country": country,
        "location": geo.format_location(city, country),
    }


# ── Fuente 1: CSV manual ─────────────────────────────────────────────────────
# La más práctica para empezar: exportas un directorio, o metes a mano las
# organizaciones que ya conocéis, y el sistema hace el resto.

def from_csv(path: str | Path) -> list[dict]:
    """Lee un CSV con columnas: organisation, website, sector, location.
    También acepta `city` y `country` sueltas; si no vienen, se deducen de
    `location`. El correo se descubre automáticamente si no está en el fichero."""
    path = Path(path)
    if not path.exists():
        print(f"No existe el fichero {path}")
        return []

    out = []
    with open(path, encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            location = (row.get("location") or row.get("ubicacion") or "").strip()
            city = (row.get("city") or row.get("ciudad") or "").strip()
            country = (row.get("country") or row.get("pais") or row.get("país") or "").strip()
            if location and not (city or country):
                city, country = geo.split_location(location)

            rec = {
                "organisation": (row.get("organisation") or row.get("nombre") or "").strip(),
                "website": (row.get("website") or row.get("web") or "").strip(),
                "sector": (row.get("sector") or "").strip(),
                # Si el CSV ya trae la categoría se respeta y no se vuelve a
                # pedir al modelo; categorise() solo rellena las que faltan.
                "category": (row.get("category") or row.get("categoria") or "").strip(),
                "city": city,
                "country": geo.canonical_country(country) or country,
                "location": location or geo.format_location(city, country),
                "email": (row.get("email") or "").strip().lower(),
                "source_name": row.get("source_name") or f"CSV: {path.name}",
                "source_url": row.get("source_url", ""),
            }
            if rec["organisation"]:
                out.append(rec)
    print(f"CSV: {len(out)} organizaciones leídas de {path.name}")
    return out


# ── Fuente 2: directorio web genérico ────────────────────────────────────────
# Adaptador configurable para directorios sectoriales públicos.

def from_directory(list_url: str, source_name: str,
                   item_selector: str, name_selector: str = "",
                   link_selector: str = "a", max_items: int = 50) -> list[dict]:
    """Extrae organizaciones de una página de directorio público.

    item_selector : selector CSS de cada ficha (p.ej. '.directory-item')
    name_selector : selector del nombre dentro de la ficha ('' = texto completo)
    link_selector : selector del enlace a la web de la organización
    """
    resp = get(list_url)
    if not resp:
        return []

    soup = BeautifulSoup(resp.text, "lxml")
    items = soup.select(item_selector)[:max_items]
    print(f"{source_name}: {len(items)} fichas encontradas")

    out = []
    for it in items:
        name_el = it.select_one(name_selector) if name_selector else it
        name = name_el.get_text(strip=True) if name_el else ""
        if not name:
            continue

        website = ""
        link = it.select_one(link_selector)
        if link and link.get("href"):
            href = link["href"]
            website = href if href.startswith("http") else urljoin(list_url, href)

        out.append({
            "organisation": name[:200],
            "website": website,
            "sector": "",
            "location": "España",
            "source_name": source_name,
            "source_url": list_url,
        })
    return out


# ── Fuente 3: Google Custom Search ───────────────────────────────────────────
# Encuentra webs candidatas para una búsqueda concreta (p.ej. "fundación
# cultural Madrid contacto"). Devuelve solo webs públicas normales — nunca
# LinkedIn ni perfiles personales — y NO incluye correo: el buzón se busca
# después, en la propia web de la organización, igual que con cualquier otra
# fuente.

def from_google_search(query: str, num: int = 10,
                       city: str = "", country: str = "") -> list[dict]:
    """Busca organizaciones con la Custom Search API de Google.

    Requiere GOOGLE_SEARCH_API_KEY y GOOGLE_SEARCH_CX en .env. Google limita
    esta API a un máximo de 10 resultados por petición.

    Si se indica país, se manda su código ISO en `cr` (restringe a webs de ese
    país) y en `gl` (sesga el ranking como si buscaras desde allí). Ciudad y
    país deben venir ya dentro de `query` — usa build_query() para montarla.
    """
    if not GOOGLE_SEARCH_API_KEY or not GOOGLE_SEARCH_CX:
        print("Falta GOOGLE_SEARCH_API_KEY o GOOGLE_SEARCH_CX en .env")
        return []

    num = max(1, min(num, 10))
    args = {
        "key": GOOGLE_SEARCH_API_KEY,
        "cx": GOOGLE_SEARCH_CX,
        "q": query,
        "num": num,
    }
    code = geo.country_code(country)
    if code:
        args["cr"] = f"country{code}"
        args["gl"] = code.lower()
    params = urlencode(args)
    url = f"https://www.googleapis.com/customsearch/v1?{params}"

    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        print(f"Google Search: error {e.code} — {body[:300]}")
        return []
    except Exception as e:
        print(f"Google Search: error — {e}")
        return []

    where = _location_fields(city, country)
    out = []
    for item in data.get("items", []):
        link = item.get("link", "")
        if not link:
            continue
        out.append({
            "organisation": item.get("title", "")[:200],
            "website": link,
            "sector": "",
            "notes": item.get("snippet", "")[:300],
            "source_name": f"Google Search: {query}",
            "source_url": link,
            **where,
        })
    print(f"Google Search «{query}»: {len(out)} resultados")
    return out


# ── Fuente 4: Brave Search ────────────────────────────────────────────────
# Misma idea que from_google_search: encuentra webs candidatas para una
# búsqueda concreta. Se usa como alternativa porque el alta de Google Custom
# Search puede quedar bloqueada por revisión de facturación en proyectos
# nuevos de Google Cloud; Brave no tiene ese problema.

def from_brave_search(query: str, num: int = 10,
                      city: str = "", country: str = "") -> list[dict]:
    """Busca organizaciones con la Brave Search API.

    Requiere BRAVE_SEARCH_API_KEY en .env. Brave permite hasta 20 resultados
    por petición; aquí se limita a 10 para mantener el mismo ritmo que el
    resto del sistema.

    Si se indica país se manda su código ISO en `country`, que es como Brave
    acota geográficamente. Ciudad y país deben venir ya dentro de `query` —
    usa build_query() para montarla.
    """
    if not BRAVE_SEARCH_API_KEY:
        print("Falta BRAVE_SEARCH_API_KEY en .env")
        return []

    num = max(1, min(num, 10))
    args = {"q": query, "count": num}
    code = geo.country_code(country)
    if code:
        args["country"] = code
    params = urlencode(args)
    url = f"https://api.search.brave.com/res/v1/web/search?{params}"
    req = urllib.request.Request(url, headers={
        "Accept": "application/json",
        "X-Subscription-Token": BRAVE_SEARCH_API_KEY,
    })

    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        print(f"Brave Search: error {e.code} — {body[:300]}")
        return []
    except Exception as e:
        print(f"Brave Search: error — {e}")
        return []

    where = _location_fields(city, country)
    out = []
    for item in data.get("web", {}).get("results", []):
        link = item.get("url", "")
        if not link:
            continue
        out.append({
            "organisation": item.get("title", "")[:200],
            "website": link,
            "sector": "",
            # Brave resalta los términos buscados con <strong>; fuera etiquetas
            "notes": re.sub(r"<[^>]+>", "", item.get("description", ""))[:300],
            "source_name": f"Brave Search: {query}",
            "source_url": link,
            **where,
        })
    print(f"Brave Search «{query}»: {len(out)} resultados")
    return out


# ── Buscar organizaciones por tipo y ubicación ───────────────────────────────

def search_organisations(what: str, city: str = "", country: str = "",
                         num: int = 10) -> list[dict]:
    """Punto de entrada único de la búsqueda: qué buscas y dónde.

    Elige el buscador disponible (Brave primero, Google si no) para que quien
    llama no tenga que saber cuál está configurado.
    """
    query = build_query(what, city, country)
    if not query:
        print("No hay nada que buscar")
        return []

    if BRAVE_SEARCH_API_KEY:
        return from_brave_search(query, num, city=city, country=country)
    if GOOGLE_SEARCH_API_KEY and GOOGLE_SEARCH_CX:
        return from_google_search(query, num, city=city, country=country)

    print("No hay buscador configurado — añade BRAVE_SEARCH_API_KEY "
          "(o las claves de Google) al .env")
    return []


# ── Enriquecimiento: buscar el buzón de contacto ─────────────────────────────

def enrich_with_emails(records: list[dict], limit: int | None = None) -> list[dict]:
    """Visita la web de cada organización y busca un buzón genérico.
    Las que no tengan uno se descartan (no usamos correos nominales)."""
    todo = [r for r in records if not r.get("email") and r.get("website")]
    if limit:
        todo = todo[:limit]

    print(f"Buscando buzón de contacto en {len(todo)} webs…")
    found = 0
    for i, rec in enumerate(todo, 1):
        print(f"  [{i}/{len(todo)}] {rec['organisation'][:45]}")
        result = find_contact_email(rec["website"])
        if result:
            rec["email"] = result["email"]
            rec["source_url"] = result["found_on"]
            found += 1
            print(f"      ✓ {result['email']}")
        else:
            print("      – sin buzón genérico, se descarta")

    print(f"\nEncontrados {found} buzones de {len(todo)} webs visitadas")
    return [r for r in records if r.get("email")]


SOURCES = {
    "csv": from_csv,
    "directory": from_directory,
    "google_search": from_google_search,
    "brave_search": from_brave_search,
    "search": search_organisations,
}
