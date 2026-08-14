"""
discover.py — encuentra el buzón de contacto de una organización.

Decisión legal clave: SOLO buscamos buzones genéricos de empresa
(info@, contacto@, rsc@...). Según el GDPR, info@empresa.com no identifica a
una persona física, por lo que no es dato personal y la exposición legal es
mucho menor que con correos nominales tipo nombre.apellido@empresa.com.

Además, solo se lee la web pública de la propia organización — la misma
información que publican deliberadamente para que les contacten.
"""
import re
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from config import GENERIC_MAILBOXES, BLOCKED_DOMAINS
from fetcher import get

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")

# Rutas adivinadas — se usan como último recurso, después de intentar
# seguir los enlaces reales de la propia web (ver _find_contact_links).
CONTACT_PATHS = [
    "/contacto", "/contacto/", "/contact", "/es/contacto",
    "/aviso-legal", "/legal", "/quienes-somos", "/sobre-nosotros",
]

# Palabras que delatan un enlace de contacto/legal real en la navegación o
# el pie de página, tanto en el texto visible como en la URL.
CONTACT_LINK_KEYWORDS = [
    "contacto", "contact", "contáctanos", "contactanos", "contáctenos",
    "contactenos", "escríbenos", "escribenos", "quienes somos",
    "quiénes somos", "sobre nosotros", "quiénes-somos", "quienes-somos",
    "sobre-nosotros", "aviso legal", "aviso-legal", "nosotros",
]

MAX_PAGES = 6  # tope de páginas a visitar por web, para no tardar de más


def _is_generic(email: str) -> bool:
    local = email.split("@", 1)[0].lower()
    # exacto o con separador: info@, info.es@, contacto-general@
    return any(local == g or local.startswith(g + ".") or local.startswith(g + "-")
               for g in GENERIC_MAILBOXES)


def _domain_ok(email: str, site_domain: str = "") -> bool:
    dom = email.split("@", 1)[1].lower()
    if dom in BLOCKED_DOMAINS:
        return False
    if any(dom.endswith(b) for b in (".png", ".jpg", ".gif", ".webp")):
        return False
    # si conocemos el dominio del sitio, el correo debe pertenecer a él
    if site_domain:
        base = site_domain.replace("www.", "")
        if base not in dom:
            return False
    return True


def _collect_emails(soup: BeautifulSoup, url: str, site_domain: str, candidates: dict):
    """Añade a `candidates` los correos válidos encontrados en esta página."""
    # 1) enlaces mailto: — la fuente más fiable
    for a in soup.select('a[href^="mailto:"]'):
        addr = a["href"][7:].split("?")[0].strip().lower()
        if EMAIL_RE.fullmatch(addr) and _domain_ok(addr, site_domain):
            candidates.setdefault(addr, url)

    # 2) correos en el texto visible
    for match in EMAIL_RE.findall(soup.get_text(" ")):
        addr = match.strip().lower()
        if _domain_ok(addr, site_domain):
            candidates.setdefault(addr, url)


def _find_contact_links(soup: BeautifulSoup, base_url: str, site_domain: str) -> list[str]:
    """Mira los enlaces reales de la página (navegación, pie) y devuelve los
    que parecen llevar a una página de contacto o legal — mucho más fiable
    que adivinar rutas fijas, porque cada web organiza esto de forma distinta.
    """
    found, seen = [], set()
    for a in soup.select("a[href]"):
        href = a["href"].strip()
        if not href or href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        text = a.get_text(" ", strip=True).lower()
        href_l = href.lower()
        if not any(kw in text or kw in href_l for kw in CONTACT_LINK_KEYWORDS):
            continue
        url = urljoin(base_url, href)
        if urlparse(url).netloc.lower().replace("www.", "") != site_domain:
            continue  # no seguimos enlaces fuera de la propia web
        if url not in seen:
            seen.add(url)
            found.append(url)
    return found


def find_contact_email(website: str) -> dict | None:
    """Busca un buzón genérico en la web de la organización.
    Devuelve {'email', 'found_on'} o None.

    Primero visita la portada y sigue sus propios enlaces reales de
    contacto/legal (más fiable, porque se adapta a cómo esté construida esa
    web en concreto); si eso no basta, adivina rutas habituales como último
    recurso.
    """
    if not website:
        return None
    if not website.startswith("http"):
        website = "https://" + website

    site_domain = urlparse(website).netloc.lower().replace("www.", "")
    candidates = {}
    visited = set()

    resp = get(website)
    if not resp:
        return None
    visited.add(website)
    soup = BeautifulSoup(resp.text, "lxml")
    _collect_emails(soup, website, site_domain, candidates)

    # enlaces reales encontrados en la portada, seguidos de las rutas
    # adivinadas como último recurso — en ese orden de prioridad
    to_visit = [u for u in _find_contact_links(soup, website, site_domain) if u not in visited]
    for path in CONTACT_PATHS:
        url = urljoin(website, path)
        if url not in visited and url not in to_visit:
            to_visit.append(url)

    for url in to_visit:
        if len(visited) >= MAX_PAGES or any(_is_generic(e) for e in candidates):
            break
        visited.add(url)
        resp = get(url)
        if not resp:
            continue
        soup = BeautifulSoup(resp.text, "lxml")
        _collect_emails(soup, url, site_domain, candidates)

    if not candidates:
        return None

    # preferimos genéricos, y dentro de ellos el orden de GENERIC_MAILBOXES
    generics = [e for e in candidates if _is_generic(e)]
    if generics:
        def rank(e):
            local = e.split("@")[0].lower()
            for i, g in enumerate(GENERIC_MAILBOXES):
                if local.startswith(g):
                    return i
            return 99
        best = sorted(generics, key=rank)[0]
        return {"email": best, "found_on": candidates[best], "generic": True}

    # No hay genérico. Devolvemos None a propósito: preferimos no contactar
    # antes que usar un correo nominal (dato personal, más exposición legal).
    return None
