"""
discover.py — encuentra el buzón de contacto de una organización.

Decisión legal clave: SOLO buscamos buzones genéricos de empresa
(info@, contacto@, rsc@...). Según el GDPR, info@empresa.com no identifica a
una persona física, por lo que no es dato personal y la exposición legal es
mucho menor que con correos nominales tipo nombre.apellido@empresa.com.

Además, solo se lee la web pública de la propia organización — la misma
información que publican deliberadamente para que les contacten.
"""
import random
import re
import socket
import struct
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from config import GENERIC_MAILBOXES, BLOCKED_DOMAINS, is_generic_mailbox
from fetcher import get

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")

# Rutas adivinadas — se usan como último recurso, después de intentar
# seguir los enlaces reales de la propia web (ver _find_contact_links).
# Incluye páginas de privacidad/términos porque muchas webs solo ponen el
# buzón de contacto ahí (obligación legal) y no en una página "Contacto"
# dedicada; /impressum es la página legal obligatoria en sitios alemanes
# (Impressumspflicht) — casi siempre lleva el correo de la empresa.
CONTACT_PATHS = [
    "/contacto", "/contacto/", "/contact", "/es/contacto",
    "/aviso-legal", "/legal", "/quienes-somos", "/sobre-nosotros",
    "/privacy", "/privacidad", "/politica-de-privacidad",
    "/terms", "/terminos", "/impressum",
]

# Palabras que delatan un enlace de contacto/legal real en la navegación o
# el pie de página, tanto en el texto visible como en la URL.
CONTACT_LINK_KEYWORDS = [
    "contacto", "contact", "contáctanos", "contactanos", "contáctenos",
    "contactenos", "escríbenos", "escribenos", "quienes somos",
    "quiénes somos", "sobre nosotros", "quiénes-somos", "quienes-somos",
    "sobre-nosotros", "aviso legal", "aviso-legal", "nosotros",
    "privacidad", "privacy", "política de privacidad", "politica de privacidad",
    "términos", "terminos", "terms", "impressum", "datenschutz",
]

MAX_PAGES = 6  # tope de páginas a visitar por web, para no tardar de más


# La regla vive en config.py, junto a la propia lista de buzones: aquí se
# usa al extraer correos de una web, y storage/inbox la usan para decidir la
# vía de escalado (contact_stage). Una sola definición para las tres.
_is_generic = is_generic_mailbox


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


def _extract_site_name(soup: BeautifulSoup) -> str | None:
    """Nombre del sitio según sus propios metadatos — más fiable que el título
    de un resultado de búsqueda, que en agregadores es el nombre del portal
    y en la propia web suele llevar eslóganes o palabras clave de SEO además
    del nombre real.
    """
    meta = soup.find("meta", attrs={"property": "og:site_name"})
    if meta and (meta.get("content") or "").strip():
        return meta["content"].strip()[:200]
    h1 = soup.find("h1")
    if h1:
        text = h1.get_text(strip=True)
        if text and 2 <= len(text) <= 80:
            return text[:200]
    return None


def _collect_emails(soup: BeautifulSoup, url: str, site_domain: str, candidates: dict):
    """Añade a `candidates` los correos válidos encontrados en esta página."""
    # 1) enlaces mailto: — la fuente más fiable
    for a in soup.select('a[href^="mailto:"]'):
        addr = a["href"][7:].split("?")[0].strip().lower()
        if EMAIL_RE.fullmatch(addr) and _domain_ok(addr, site_domain):
            candidates.setdefault(addr, url)

    # 2) correos en el texto visible — soup.get_text() recorre TODO el árbol
    # ya parseado (cabecera, cuerpo, <footer>, <nav>...), no solo lo que se
    # ve sin hacer scroll: no hay "arriba del pliegue" porque no renderizamos
    # la página, solo leemos el HTML que devuelve el servidor. Muchas webs
    # solo ponen el buzón en el pie, y ya queda cubierto por este mismo paso.
    for match in EMAIL_RE.findall(soup.get_text(" ")):
        addr = match.strip().lower()
        if _domain_ok(addr, site_domain):
            candidates.setdefault(addr, url)


# Resolutores DNS públicos usados para la consulta MX cruda — no dependemos
# de la configuración local del sistema (poco fiable de forma portable,
# sobre todo en Windows, que no tiene /etc/resolv.conf). Dos resolutores
# con timeout corto cada uno, para no perder un candidato válido solo
# porque uno de los dos esté caído.
_DNS_SERVERS = ["8.8.8.8", "1.1.1.1"]
_DNS_TIMEOUT = 1.5  # segundos por resolutor — 3s como máximo entre los dos

_mx_cache: dict[str, bool] = {}  # por dominio, dura lo que dure el proceso


def _build_mx_query(domain: str, query_id: int) -> bytes:
    """Construye a mano el paquete de una consulta DNS tipo MX — sin
    dependencias externas (ni dnspython ni comandos del sistema), solo
    socket + struct de la librería estándar."""
    header = struct.pack(">HHHHHH", query_id, 0x0100, 1, 0, 0, 0)
    labels = [label for label in domain.split(".") if label]
    question = b"".join(bytes([len(label)]) + label.encode("ascii") for label in labels)
    question += b"\x00" + struct.pack(">HH", 15, 1)  # QTYPE=MX, QCLASS=IN
    return header + question


def mx_record_exists(domain: str) -> bool:
    """Comprueba por DNS si el dominio tiene al menos un registro MX
    (servidor de correo configurado para recibirlo). Consulta cruda por
    socket, sin dependencias externas, con timeout corto para no bloquear
    un lote entero por un dominio lento o que no responde.

    Cachea el resultado por dominio durante la ejecución: muchos correos
    descubiertos en una misma pasada comparten dominio.

    Devuelve False tanto si el DNS confirma que no hay MX (NXDOMAIN, sin
    respuestas) como si no se pudo completar la consulta (timeout, red) —
    si no podemos confirmar que el dominio recibe correo, no lo aceptamos.
    """
    domain = domain.lower()
    if domain in _mx_cache:
        return _mx_cache[domain]

    query_id = random.randint(0, 0xFFFF)
    try:
        packet = _build_mx_query(domain, query_id)
    except UnicodeEncodeError:
        _mx_cache[domain] = False
        return False

    result = False
    for server in _DNS_SERVERS:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(_DNS_TIMEOUT)
                sock.sendto(packet, (server, 53))
                data, _addr = sock.recvfrom(512)
            if len(data) < 12 or data[:2] != packet[:2]:
                continue  # respuesta que no corresponde a esta consulta
            rcode = data[3] & 0x0F
            ancount = struct.unpack(">H", data[6:8])[0]
            result = rcode == 0 and ancount > 0
            break
        except (socket.timeout, OSError):
            continue  # probamos el siguiente resolutor

    _mx_cache[domain] = result
    return result


def _validate_for_storage(email: str) -> bool:
    """Última comprobación antes de que un correo se guarde como prospecto:
    sintaxis (reutilizando EMAIL_RE, con fullmatch para exigir la cadena
    completa) + registro MX del dominio (mx_record_exists, arriba). Si
    falla cualquiera de las dos, se descarta el candidato — la organización
    se trata igual que si no se hubiera encontrado ningún correo — y se
    deja constancia en el log para que el fallo sea visible, no silencioso.
    """
    if not EMAIL_RE.fullmatch(email):
        print(f"      ✗ rejected: invalid syntax ({email})")
        return False
    domain = email.split("@", 1)[1]
    if not mx_record_exists(domain):
        print(f"      ✗ rejected: no MX record for {domain}")
        return False
    return True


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


def find_contact_email(website: str, stats: dict | None = None) -> dict | None:
    """Busca un buzón genérico en la web de la organización.
    Devuelve {'email', 'found_on', 'generic', 'email_confidence', 'site_name'}
    o None. 'site_name' es el nombre según og:site_name/<h1> de la portada
    (ver _extract_site_name), o None si no se pudo determinar así.

    Primero visita la portada y sigue sus propios enlaces reales de
    contacto/legal (más fiable, porque se adapta a cómo esté construida esa
    web en concreto); si eso no basta, adivina rutas habituales como último
    recurso. Cada candidato genérico pasa por _validate_for_storage (sintaxis
    + MX) antes de aceptarlo; si no queda ninguno, se prueba info@dominio
    como último recurso y también se exige la misma validación.

    email_confidence distingue "found" (visto tal cual en alguna página) de
    "guessed" (el patrón info@dominio, aceptado solo porque el DNS confirma
    que el dominio recibe correo).

    Si se pasa `stats` (un dict vacío), se rellena con 'resolved' (si la web
    respondió), 'emails_found' (candidatos en bruto vistos) y 'emails_valid'
    (1 si se devolvió un buzón, 0 si no) — para las estadísticas de
    extracción del dashboard (ver storage.log_extraction_run).
    """
    def _fill_stats(resolved: bool, found: int, valid: int):
        if stats is not None:
            stats["resolved"] = resolved
            stats["emails_found"] = found
            stats["emails_valid"] = valid

    if not website:
        _fill_stats(False, 0, 0)
        return None
    if not website.startswith("http"):
        website = "https://" + website

    site_domain = urlparse(website).netloc.lower().replace("www.", "")
    candidates = {}
    visited = set()

    resp = get(website)
    if not resp:
        _fill_stats(False, 0, 0)
        return None
    visited.add(website)
    soup = BeautifulSoup(resp.text, "lxml")
    site_name = _extract_site_name(soup)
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

    # preferimos genéricos, y dentro de ellos el orden de GENERIC_MAILBOXES.
    # Antes de aceptar uno pasa por _validate_for_storage (sintaxis + MX) —
    # si el primero no la supera, probamos el siguiente en vez de rendirnos
    # con un buzón que sabemos que es inválido o está muerto.
    generics = [e for e in candidates if _is_generic(e)]
    if generics:
        def rank(e):
            local = e.split("@")[0].lower()
            for i, g in enumerate(GENERIC_MAILBOXES):
                if local.startswith(g):
                    return i
            return 99
        for candidate in sorted(generics, key=rank):
            if not _validate_for_storage(candidate):
                continue
            _fill_stats(True, len(candidates), 1)
            return {"email": candidate, "found_on": candidates[candidate],
                    "generic": True, "email_confidence": "found", "site_name": site_name}

    # No hay genérico confirmado en ninguna página visitada — bien porque no
    # había ningún candidato (no hay dato personal de por medio: preferimos
    # no contactar antes que usar un correo nominal), bien porque todos los
    # genéricos encontrados fallaron la validación.
    #
    # Último recurso, gratis y sin proveedor externo: probamos el patrón más
    # habitual (info@dominio) y solo lo aceptamos si pasa la misma
    # validación — así no devolvemos una suposición a ciegas. Se marca
    # email_confidence="guessed" para que el resto del sistema (y más
    # adelante el dashboard) sepa que esto no se vio tal cual en la web.
    guess = f"info@{site_domain}"
    if _validate_for_storage(guess):
        _fill_stats(True, len(candidates), 1)
        return {"email": guess, "found_on": website, "generic": True,
                "email_confidence": "guessed", "site_name": site_name}

    _fill_stats(True, len(candidates), 0)
    return None
