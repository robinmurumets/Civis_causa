"""
sources.py — de dónde salen las organizaciones (fase 1: extracción).

Cada fuente es una función que devuelve una lista de dicts. Añadir una fuente
nueva es escribir una función más y registrarla en SOURCES.

IMPORTANTE — elegir bien las fuentes:
  PERMITIDO: Registros públicos, directorios sectoriales, portales de datos abiertos,
    webs corporativas propias. Información publicada deliberadamente.
  PROHIBIDO: LinkedIn y similares: prohibido por sus condiciones de uso y con riesgo
    legal añadido. No se incluye ningún adaptador para ellos a propósito.
"""
import csv
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urljoin, urlencode, urlparse

from bs4 import BeautifulSoup

import categorise
import geo
import storage
from config import (DATA_DIR, GOOGLE_SEARCH_API_KEY, GOOGLE_SEARCH_CX,
                    BRAVE_SEARCH_API_KEY, is_generic_mailbox)
from fetcher import get
from discover import find_contact_email


# ── Consulta con ubicación ───────────────────────────────────────────────────

def _industry_hint(industry: str) -> str:
    """Un par de palabras propias del sector, sacadas de la MISMA lista de
    categorías que usa categorise.py (CATEGORIES) — así se sesga la búsqueda
    hacia el sector correcto con la misma taxonomía que se usa para agrupar
    los resultados después, en vez de inventar una lista de sectores nueva.

    Se coge solo el primer término del hint de cada categoría ("law firms,
    solicitors, notaries..." -> "law firms"): sirve para la query de un
    buscador, no hace falta la lista entera.
    """
    industry = (industry or "").strip()
    if not industry or industry not in categorise.CATEGORIES:
        return ""
    return categorise.CATEGORIES[industry].split(",")[0].strip()


def build_query(what: str, city: str = "", country: str = "", industry: str = "") -> str:
    """Monta la consulta de búsqueda a partir de qué se busca, de qué sector y dónde.

    La ciudad siempre entra en el texto: es la señal más fuerte y la que la
    gente pone al buscar de verdad ("despachos de abogados Sevilla"). El país
    solo se añade si no hay ciudad, porque cuando ya hay ciudad no aporta y
    encima ensucia la consulta mezclando idiomas; para acotar por país ya se
    manda el código ISO a la API, que es más fiable que la palabra.

    `industry` es opcional y se añade a mayores de `what` (que sigue
    funcionando igual, en texto libre): sesga los resultados hacia el sector
    elegido desde la propia búsqueda, en vez de solo filtrar después.
    """
    parts = [what.strip()]
    hint = _industry_hint(industry)
    if hint and hint.lower() not in what.lower():
        parts.append(hint)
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


# ── Limpieza del nombre de organización ──────────────────────────────────────
# Las fuentes basadas en resultados de búsqueda (Google/Brave) usan el
# <title> de la página como nombre de la organización. En páginas de
# directorio, redes sociales, Wikipedia o resultados de búsqueda de otro
# buscador, ese título no es el nombre de la organización sino el del portal
# que la lista. Aquí se quita lo obviamente sobrante y se marca lo que no da
# confianza, en vez de guardarlo tal cual como si fuera fiable.

# Sufijos al final del título que delatan un agregador, no la propia web.
_TITLE_SUFFIX_PATTERNS = [
    r"\s*[-–|]\s*LinkedIn$",
    r"\s*[-–|]\s*Wikipedia.*$",
    r"\s*[-–|]\s*Facebook$",
    r"\s*[-–|]\s*Yelp$",
    r"\s*[-–|]\s*Glassdoor.*$",
    r"\s*[-–|]\s*Indeed(\.com)?$",
    r"\s*[-–|]\s*Trustpilot$",
    r"\s*[-–|]\s*Yellow ?Pages$",
    r"\s*[-–|]\s*P[aá]ginas Amarillas$",
    r"\s*[-–|]\s*Directory$",
    r"\s*[-–|]\s*Directorio$",
    r"\s*[-–|]\s*Google Maps$",
]

# El título entero es una página de resultados, no una organización.
_QUERY_PAGE_PATTERNS = [
    r"^b[uú]squeda de\b",
    r"^resultados? (de|para)\b",
    r"^search results? for\b",
    r"^search for\b",
]

# Dominios agregadores: si el resultado apunta aquí, el título casi nunca es
# el nombre real de la organización, sea cual sea su forma.
_AGGREGATOR_DOMAINS = [
    "linkedin.com", "wikipedia.org", "facebook.com", "yelp.com",
    "glassdoor.", "indeed.com", "trustpilot.com", "yellowpages.com",
    "paginasamarillas.es", "maps.google.",
]

# Plataformas donde la organización puede estar, pero donde no se puede sacar
# un buzón corporativo: exigen sesión, prohíben el scraping en robots.txt, o
# ambas. No se intenta siquiera visitarlas — se registra la organización y se
# marca para que una persona busque el contacto por ahí a mano.
# Ver enrich_with_emails y storage.MANUAL_RESTRICTED.
_RESTRICTED_PLATFORMS = [
    "linkedin.com", "instagram.com", "facebook.com", "fb.com",
    "twitter.com", "x.com", "tiktok.com", "youtube.com", "threads.net",
]

# El título no es un nombre de organización sino el titular de un artículo,
# un ranking o una guía. Sale mucho en los resultados de búsqueda: la página
# habla DE organizaciones, no ES una organización. Sin esto, un titular entra
# como si fuera una empresa y, si además el dominio de la revista tiene un
# info@ que resuelve por DNS, entra con un buzón que no es de nadie.
_EDITORIAL_TITLE_PATTERNS = [
    r"^(un|una|unos|unas)\s+\w+\s+(por|de|en|a|con|para)\b",  # "Un paseo por siete fundaciones…"
    r"\btop\s*\d+\b",
    r"\b(los|las)\s+\d+\s+mejores\b",
    r"^\d+\s+(mejores|cosas|razones|claves|pasos|consejos)\b",
    r"\bmejores\b[^.]*\b(19|20)\d{2}\b",                      # "Mejores Abogados de Madrid 2026"
    # "Mejores Galerías de Arte y Museos en Bilbao" — el mismo titular de
    # ranking pero sin año ni número delante, que es como sale la mitad de
    # las veces. Se pide la construcción entera ("mejores … en/de …") y no
    # la palabra suelta, para no marcar a un "Los Mejores Vinos S.L.".
    r"\bmejores\b[^|]*\b(en|de|para)\b",
    r"^(gu[ií]a|ranking|listado|lista|dossier|informe)\b",
    # …y las mismas palabras cuando van DETRÁS de un separador, que es donde
    # las pone media web: "Museos y Galerías en Bilbao | Guía". El ^ de la
    # línea de arriba no las ve ahí. Se exige espacio antes del separador
    # para no partir un apellido compuesto ("Pérez-Llorca").
    r"\s[|—–-]\s*(gu[ií]a|ranking|listado|lista|directorio|"
    r"dossier|informe|blog|magazine|revista)\b",
    r"^(qu[eé]|c[oó]mo|por qu[eé]|cu[aá]l|cu[aá]ndo|d[oó]nde)\b",
    r"^(descubre|conoce|todo lo que|as[ií] es|esto es)\b",
    r"\b(reportaje|magazine|revista|peri[oó]dico|noticias?|blog)\b",
]

# Por encima de esto, un título deja de parecer un nombre y empieza a parecer
# una frase. Se deja alto a propósito: los nombres largos de verdad existen
# ("Colegio Oficial de Ingenieros Industriales de Madrid" son 7 palabras), y
# vale más dejar pasar un titular que marcar para revisión media base de datos.
_MAX_NAME_WORDS = 10


def clean_organisation_name(title: str, query: str = "", website: str = "") -> tuple[str, bool]:
    """(nombre_limpio, name_needs_review) a partir del título de un resultado.

    Quita sufijos de agregador conocidos; no garantiza que lo que quede sea
    correcto — solo lo obviamente sobrante. name_needs_review avisa cuando ni
    eso da confianza (dominio agregador, título = la propia búsqueda, o título
    vacío), para no guardar una suposición como si fuera un dato fiable.
    """
    name = (title or "").strip()
    if not name:
        return "", True

    # Quitar el sufijo deja el nombre limpio, pero también borra la pista de
    # dónde salió. Los doce sufijos son de plataformas ajenas (LinkedIn,
    # Páginas Amarillas, Directorio, Google Maps…): si el título traía uno, lo
    # que se encontró es una ficha en un tercero, no la web de la
    # organización. Se anota ANTES de borrarlo.
    listed_elsewhere = False
    for pattern in _TITLE_SUFFIX_PATTERNS:
        cleaned = re.sub(pattern, "", name, flags=re.IGNORECASE).strip()
        if cleaned != name:
            listed_elsewhere = True
            name = cleaned

    needs_review = listed_elsewhere
    domain = urlparse(website).netloc.lower() if website else ""
    if any(dom in domain for dom in _AGGREGATOR_DOMAINS):
        needs_review = True
    if any(re.match(p, name, flags=re.IGNORECASE) for p in _QUERY_PAGE_PATTERNS):
        needs_review = True
    if query and name.strip().lower() == query.strip().lower():
        needs_review = True
    # Titular de artículo, ranking o guía en vez de nombre de organización.
    # `search` y no `match`: "Abogados de Madrid — Top 10" lo lleva al final.
    # Se prueba sin la puntuación de apertura, porque los patrones anclados en
    # ^ no verían "¿Qué es una fundación…" con la interrogación delante.
    probe = name.lstrip("¿¡\"'«“‘ ")
    if any(re.search(p, probe, flags=re.IGNORECASE) for p in _EDITORIAL_TITLE_PATTERNS):
        needs_review = True
    # Una pregunta no es el nombre de nadie.
    if "¿" in name or name.rstrip().endswith("?"):
        needs_review = True
    if len(name.split()) > _MAX_NAME_WORDS:
        needs_review = True
    if not name:
        name = title.strip()
        needs_review = True

    return name[:200], needs_review


def is_restricted_platform(website: str) -> bool:
    """¿La "web" de esta organización es en realidad su perfil en una
    plataforma que no deja sacar un contacto? Ver _RESTRICTED_PLATFORMS."""
    domain = urlparse(website if "://" in (website or "") else f"https://{website or ''}").netloc.lower()
    return any(p in domain for p in _RESTRICTED_PLATFORMS)


# ── Fuente 1: CSV manual ─────────────────────────────────────────────────────
# La más práctica para empezar: exportas un directorio, o metes a mano las
# organizaciones que ya conocéis, y el sistema hace el resto.

def from_csv(path: str | Path) -> list[dict]:
    """Lee un CSV con columnas: organisation, website, sector, location.
    También acepta `city` y `country` sueltas; si no vienen, se deducen de
    `location`. El correo se descubre automáticamente si no está en el fichero.

    El correo que traiga el fichero pasa el MISMO filtro que los que se
    descubren solos: si es de una persona con nombre y apellido y no un buzón
    de la organización (info@, contacto@…), no se guarda. La organización sí
    se guarda, marcada para gestión manual — no se pierde, pero el dato
    personal no entra. Ver storage.MANUAL_NAMED_PERSON y config.is_generic_mailbox.
    """
    path = Path(path)
    if not path.exists():
        print(f"No existe el fichero {path}")
        return []

    out = []
    nominal = 0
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
                # Mismo criterio que la vía de descubrimiento: solo entran
                # buzones de la organización. Un correo nominal se descarta
                # aquí, antes de que llegue a la base de datos.
                if rec["email"] and not is_generic_mailbox(rec["email"]):
                    flag_manual_follow_up(rec, storage.MANUAL_NAMED_PERSON)
                    nominal += 1
                out.append(rec)
    print(f"CSV: {len(out)} organizaciones leídas de {path.name}")
    if nominal:
        print(f"  {nominal} traían un correo de persona con nombre: se ha "
              f"descartado el correo y quedan para gestión manual (RGPD)")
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


# ── Fuente 2b: red de Cámaras de Comercio de España ──────────────────────────
# Ejemplo real de directorio público investigado y confirmado: HTML servido
# por el servidor (Drupal + Geolocation), sin login, sin JavaScript necesario,
# y no bloqueado por robots.txt. Cada cámara es en sí misma un prospecto
# válido — categorise.py ya incluye "chambers of commerce" dentro de la
# categoría Government. No se usa from_directory() porque la página mezcla
# cámaras nacionales ("Madrid - ESPAÑA") con las bilaterales de España en el
# extranjero ("Londres - Reino Unido"), y from_directory() da por hecho que
# todo el directorio es de un único país.
#
# Se investigó también el directorio de la AEF (Asociación Española de
# Fundaciones, fundaciones.org/buscador-fundaciones/): la página carga sin
# resultados ("Mostrando 0 resultados") y los rellena por AJAX al pulsar
# Buscar, no hay HTML servido con los datos. No es un login ni un bloqueo de
# scraping deliberado, pero sí un directorio que necesita ejecutar JavaScript
# para ver nada — este proyecto solo hace peticiones HTTP simples (ver
# fetcher.py), así que se deja fuera en vez de añadir un navegador headless
# solo para esto.

def from_camaras_espana(max_items: int = 150) -> list[dict]:
    """Directorio público de la red de Cámaras de Comercio de España:
    cámaras nacionales y las bilaterales en el exterior (camara.es/red-global).
    """
    list_url = "https://www.camara.es/red-global"
    resp = get(list_url)
    if not resp:
        return []

    soup = BeautifulSoup(resp.text, "lxml")
    cards = soup.select("div.geolocation-location")[:max_items]
    print(f"Cámaras de Comercio de España: {len(cards)} fichas encontradas")

    out = []
    for card in cards:
        # Cada ficha trae, en este orden: dirección, "Ciudad - País", teléfono,
        # web propia, enlace "Más info" — visto a mano sobre el HTML real.
        name_el = card.select_one("span.field-content > div:nth-of-type(2)")
        link_el = card.select_one("span.field-content > div:nth-of-type(4) a")
        if not name_el:
            continue
        label = name_el.get_text(strip=True)  # p.ej. "Lisboa - Portugal"
        href = link_el.get("href", "") if link_el else ""
        if not href.startswith("http"):
            continue  # sin web propia, no hay nada que visitar después

        city, _, country = label.rpartition(" - ")
        country = geo.canonical_country(country) or country.strip()
        city = city.strip()

        out.append({
            "organisation": f"Cámara de Comercio de España — {label}",
            "website": href,
            "sector": "Cámara de comercio",
            "city": city,
            "country": country,
            "location": geo.format_location(city, country),
            "source_name": "Cámaras de Comercio de España (red-global)",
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
                       city: str = "", country: str = "", industry: str = "") -> list[dict]:
    """Busca organizaciones con la Custom Search API de Google.

    Requiere GOOGLE_SEARCH_API_KEY y GOOGLE_SEARCH_CX en .env. Google limita
    esta API a un máximo de 10 resultados por petición.

    Si se indica país, se manda su código ISO en `cr` (restringe a webs de ese
    país) y en `gl` (sesga el ranking como si buscaras desde allí). Ciudad y
    país deben venir ya dentro de `query` — usa build_query() para montarla.

    `industry` (opcional, una de categorise.CATEGORY_NAMES) añade a la
    consulta un par de palabras propias del sector si `query` no las trae ya
    — normalmente ya vienen si `query` se montó con build_query(industry=...),
    pero esto deja la función igual de útil llamada directamente.
    """
    if not GOOGLE_SEARCH_API_KEY or not GOOGLE_SEARCH_CX:
        print("Falta GOOGLE_SEARCH_API_KEY o GOOGLE_SEARCH_CX en .env")
        return []

    hint = _industry_hint(industry)
    if hint and hint.lower() not in query.lower():
        query = f"{query} {hint}"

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
        name, needs_review = clean_organisation_name(item.get("title", ""), query=query, website=link)
        out.append({
            "organisation": name,
            "website": link,
            "sector": "",
            "notes": item.get("snippet", "")[:300],
            "source_name": f"Google Search: {query}",
            "source_url": link,
            "name_needs_review": needs_review,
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
                      city: str = "", country: str = "", industry: str = "") -> list[dict]:
    """Busca organizaciones con la Brave Search API.

    Requiere BRAVE_SEARCH_API_KEY en .env. Brave permite hasta 20 resultados
    por petición; aquí se limita a 10 para mantener el mismo ritmo que el
    resto del sistema.

    Si se indica país se manda su código ISO en `country`, que es como Brave
    acota geográficamente. Ciudad y país deben venir ya dentro de `query` —
    usa build_query() para montarla.

    `industry` (opcional, una de categorise.CATEGORY_NAMES) añade a la
    consulta un par de palabras propias del sector si `query` no las trae ya
    — ver la misma nota en from_google_search.
    """
    if not BRAVE_SEARCH_API_KEY:
        print("Falta BRAVE_SEARCH_API_KEY en .env")
        return []

    hint = _industry_hint(industry)
    if hint and hint.lower() not in query.lower():
        query = f"{query} {hint}"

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
        name, needs_review = clean_organisation_name(item.get("title", ""), query=query, website=link)
        out.append({
            "organisation": name,
            "website": link,
            "sector": "",
            # Brave resalta los términos buscados con <strong>; fuera etiquetas
            "notes": re.sub(r"<[^>]+>", "", item.get("description", ""))[:300],
            "source_name": f"Brave Search: {query}",
            "source_url": link,
            "name_needs_review": needs_review,
            **where,
        })
    print(f"Brave Search «{query}»: {len(out)} resultados")
    return out


# ── Buscar organizaciones por tipo y ubicación ───────────────────────────────

def search_organisations(what: str, city: str = "", country: str = "",
                         num: int = 10, industry: str = "") -> list[dict]:
    """Punto de entrada único de la búsqueda: qué buscas, de qué sector y dónde.

    Elige el buscador disponible (Brave primero, Google si no) para que quien
    llama no tenga que saber cuál está configurado. `industry` es opcional
    (una de categorise.CATEGORY_NAMES) y sesga la consulta hacia ese sector
    — ver build_query().
    """
    query = build_query(what, city, country, industry)
    if not query:
        print("No hay nada que buscar")
        return []

    if BRAVE_SEARCH_API_KEY:
        return from_brave_search(query, num, city=city, country=country, industry=industry)
    if GOOGLE_SEARCH_API_KEY and GOOGLE_SEARCH_CX:
        return from_google_search(query, num, city=city, country=country, industry=industry)

    print("No hay buscador configurado — añade BRAVE_SEARCH_API_KEY "
          "(o las claves de Google) al .env")
    return []


# ── Enriquecimiento: buscar el buzón de contacto ─────────────────────────────

def flag_manual_follow_up(rec: dict, reason: str) -> dict:
    """Marca un registro como "identificado, pendiente de contacto manual".

    Es la única salida para una organización a la que no se le encuentra
    buzón: NUNCA se descarta. El registro se queda sin `email`, y con eso
    storage.add_prospect lo guarda con status STATUS_MANUAL y lo deja fuera de
    cualquier cola de envío. Ver storage.add_prospect y STATUS_MANUAL.
    """
    rec["email"] = ""
    rec["email_confidence"] = ""
    rec["manual_reason"] = reason
    return rec


def enrich_with_emails(records: list[dict], limit: int | None = None,
                       stats: dict | None = None) -> list[dict]:
    """Visita la web de cada organización y busca un buzón genérico.

    Devuelve TODOS los registros, no solo los que tienen buzón. A la que no se
    le encuentra uno se le pone `manual_reason` y entra igual en el sistema
    como "pendiente de contacto manual" (ver flag_manual_follow_up): que no
    hayamos sabido encontrar su correo no es motivo para perder de vista una
    organización que ya habíamos detectado.

    Lo que sí sigue quedando fuera es el correo NOMINAL
    (nombre.apellido@empresa.com): discover.find_contact_email no devuelve más
    que buzones genéricos, así que un registro con solo correos de persona
    llega aquí como "sin buzón" y se queda pendiente de gestión manual, nunca
    con el correo de la persona guardado. Es una exigencia del RGPD.

    Si se pasa `stats` (un dict vacío), se rellena con los contadores del
    embudo de esta pasada — websites_resolved, emails_found, emails_valid —
    para storage.log_extraction_run(). No cambia lo que devuelve la función.
    """
    pending = [r for r in records if not r.get("email")]

    # Sin web no hay dónde mirar, y una plataforma restringida (LinkedIn,
    # Instagram…) no se visita siquiera: lo prohíben sus condiciones y su
    # robots.txt. En los dos casos la organización queda registrada y marcada,
    # que es exactamente lo que se pide — nunca se bloquea el circuito.
    todo = []
    for rec in pending:
        if not rec.get("website"):
            flag_manual_follow_up(rec, storage.MANUAL_NO_WEBSITE)
        elif is_restricted_platform(rec["website"]):
            flag_manual_follow_up(rec, storage.MANUAL_RESTRICTED)
            print(f"  MANUAL: {rec.get('organisation', '?')[:45]}: solo en plataforma "
                  f"restringida, se registra para gestión manual")
        else:
            todo.append(rec)

    if limit:
        # Los que se quedan fuera del límite no es que no tengan buzón: es que
        # no se ha mirado. Se dice así, para que quien lo revise sepa que aquí
        # basta con volver a lanzar la búsqueda.
        for rec in todo[limit:]:
            flag_manual_follow_up(rec, storage.MANUAL_NOT_SEARCHED)
        todo = todo[:limit]

    print(f"Buscando buzón de contacto en {len(todo)} webs…")
    found = resolved = with_candidates = 0
    for i, rec in enumerate(todo, 1):
        print(f"  [{i}/{len(todo)}] {rec['organisation'][:45]}")
        site_stats = {}
        result = find_contact_email(rec["website"], stats=site_stats)
        if site_stats.get("resolved"):
            resolved += 1
        if site_stats.get("emails_found", 0) > 0:
            with_candidates += 1
        if result:
            rec["email"] = result["email"]
            rec["source_url"] = result["found_on"]
            rec["email_confidence"] = result.get("email_confidence", "found")
            rec.pop("manual_reason", None)
            if rec.get("name_needs_review"):
                # Ya visitamos la web para el correo: aprovechamos para
                # intentar un nombre mejor que el título del resultado de
                # búsqueda, en vez de dejarlo tal cual marcado para revisar.
                if result.get("site_name"):
                    rec["organisation"] = result["site_name"]
                    rec["name_needs_review"] = False
                else:
                    domain = urlparse(rec["website"]).netloc.lower().replace("www.", "")
                    if domain:
                        # Último recurso, y sigue sin ser fiable del todo
                        # (un dominio no es siempre el nombre de la empresa)
                        # — se deja name_needs_review=True a propósito.
                        rec["organisation"] = domain.split(".")[0].replace("-", " ").title()
            found += 1
            tag = " (adivinado, confirmado por DNS)" if rec["email_confidence"] == "guessed" else ""
            print(f"      OK: {result['email']}{tag}")
        else:
            flag_manual_follow_up(rec, storage.MANUAL_NO_EMAIL)
            print("      MANUAL: sin buzón genérico — se registra para gestión manual")

    manual = len([r for r in records if not r.get("email")])
    print(f"\nEncontrados {found} buzones de {len(todo)} webs visitadas")
    if manual:
        print(f"{manual} organizaciones quedan registradas para gestión manual")
    if stats is not None:
        stats["websites_resolved"] = resolved
        stats["emails_found"] = with_candidates
        stats["emails_valid"] = found
    return records


SOURCES = {
    "csv": from_csv,
    "directory": from_directory,
    "camaras_espana": from_camaras_espana,
    "google_search": from_google_search,
    "brave_search": from_brave_search,
    "search": search_organisations,
}
