"""
apollo.py — Apollo.io como SEGUNDA fuente de organizaciones (fase 1: extracción).

Se suma al buscador de sources.py, no lo sustituye: las dos vías producen
exactamente el mismo tipo de registro y siguen después el mismo camino
(enrich_with_emails -> categorise -> score -> storage.add_prospect).

QUÉ SE USA DE APOLLO Y QUÉ NO — y por qué
─────────────────────────────────────────
Apollo se usa SOLO para descubrir ORGANIZACIONES: nombre, dominio, web,
sector y ubicación. Los correos siguen saliendo de donde salían siempre, de
la propia web de la organización, con discover.find_contact_email(). Tres
razones, y las tres importan:

  1. Este sistema solo contacta buzones genéricos (info@, contacto@…), que no
     son datos personales bajo GDPR — ver config.is_generic_mailbox y el
     comentario que la acompaña. Lo que devuelven los endpoints de
     enriquecimiento de Apollo (people/match) son correos NOMINALES de
     personas concretas. Meterlos aquí cambiaría la base legal de todo el
     sistema, no solo de esos contactos.
  2. Los endpoints de búsqueda de Apollo NO devuelven correos de todas formas:
     People Search entrega `has_email` (un booleano) y el apellido ofuscado.
     El correo solo llega pagando enriquecimiento aparte.
  3. Enriquecer cuesta 1 crédito POR CORREO; buscar cuesta 1 crédito POR
     PÁGINA de hasta 100 resultados. Con el plan gratuito, la diferencia entre
     las dos cosas es el mes entero.

Así que de Apollo entra el "quién existe y dónde", y el buzón lo pone el
mismo código de siempre. Ningún dato personal de Apollo llega a la base.

RASTRO DE AUDITORÍA (GDPR Art. 14)
──────────────────────────────────
  source_name  "Apollo.io: <lo que se buscó>" — siempre empieza por
               SOURCE_NAME, así que de un vistazo (o con un LIKE 'Apollo.io%')
               se sabe qué contactos vinieron de aquí y cuáles del scraper.
  source_url   la ficha de la organización en Apollo. Ojo: cuando después
               pasa por sources.enrich_with_emails(), esta se sobrescribe con
               la página concreta donde se vio el buzón — que es lo correcto,
               es la misma regla que para el scraper, y el "vino de Apollo"
               ya queda dicho en source_name. El id de Apollo se guarda
               además en `notes` para poder volver a la ficha.
  collected_at / lawful_basis  los pone storage.add_prospect() igual que a
               cualquier otra fuente; aquí no se tocan a propósito, para que
               no haya dos sitios que decidan lo mismo.

QUÉ DEJA HACER EL PLAN GRATUITO (comprobado contra la API real)
──────────────────────────────────────────────────────────────
Los dos endpoints de BÚSQUEDA están cerrados en el plan gratuito. No es falta
de créditos ni de permisos de la clave: Apollo responde 403 con

    "The api/v1/mixed_companies/search API is not included in your Free plan
     and is not accessible, even with a master key."

…y lo mismo para mixed_people/api_search. Así que from_apollo_organisations()
y from_apollo_people() están escritas y funcionan, pero no devolverán nada
hasta que la cuenta sea de pago. Avisan con ese mensaje y no gastan crédito.

Lo que SÍ funciona en gratuito es organizations/enrich: dado un dominio,
devuelve nombre, sector, tamaño, ubicación y descripción. Eso no descubre
organizaciones nuevas, pero sí completa las que YA encuentra el scraper — ver
enrich_records(), que es la vía útil mientras la cuenta siga siendo gratuita.

CRÉDITOS (plan gratuito)
────────────────────────
Cada búsqueda gasta 1 crédito por página pedida. Este módulo lleva la cuenta
de lo gastado en la ejecución actual y consulta a Apollo el saldo mensual y
los límites de peticiones; ver print_usage(). El tope de páginas por búsqueda
(MAX_PAGES) existe para que una llamada mal puesta no se coma el mes.
"""
import json
import urllib.error
import urllib.request
from urllib.parse import urlencode, urlparse

import categorise
import geo
from config import APOLLO_API_KEY, APOLLO_TIMEOUT

# ── Endpoints ────────────────────────────────────────────────────────────────
# Se usan solo los de búsqueda. Los de enriquecimiento (people/match,
# people/bulk_match) quedan fuera a propósito: ver la cabecera del módulo.
API_BASE = "https://api.apollo.io/api/v1"
ORG_SEARCH_URL = f"{API_BASE}/mixed_companies/search"
PEOPLE_SEARCH_URL = f"{API_BASE}/mixed_people/api_search"
ORG_ENRICH_URL = f"{API_BASE}/organizations/enrich"
PROFILE_URL = f"{API_BASE}/users/api_profile"
USAGE_STATS_URL = f"{API_BASE}/usage_stats/api_usage_stats"

# Nombre de la fuente en el rastro de auditoría. Todo lo que entre por aquí
# lleva un source_name que empieza por esto.
SOURCE_NAME = "Apollo.io"

# Marca en `notes` de que a este dominio YA se le preguntó a Apollo, tanto si
# contestó como si no. Sin esto, un dominio que Apollo no conoce se queda sin
# `sector` y la siguiente pasada lo vuelve a elegir y a cobrar: 1 crédito cada
# vez, para siempre. Con el plan gratuito (poco más de cien créditos al mes)
# eso se come el cupo repitiendo las mismas consultas fallidas.
APOLLO_NOTE = f"{SOURCE_NAME}: sector y datos de empresa"
APOLLO_NOTE_MISS = f"{SOURCE_NAME}: sin datos"


def already_checked(rec: dict) -> bool:
    """¿Ya se le preguntó por este registro a Apollo en alguna pasada anterior?"""
    notes = rec.get("notes") or ""
    return APOLLO_NOTE in notes or APOLLO_NOTE_MISS in notes


def _add_note(rec: dict, note: str):
    if note not in (rec.get("notes") or ""):
        rec["notes"] = " · ".join(p for p in (rec.get("notes") or "", note) if p)[:300]


# Apollo admite hasta 100 por página; aquí se pide de 25 en 25 para que una
# búsqueda pequeña no gaste el crédito de una página de 100 a medio usar.
PER_PAGE = 25
MAX_PAGES = 4          # tope duro por búsqueda: 4 créditos como mucho
CREDITS_PER_PAGE = 1   # tarifa de los endpoints de búsqueda
CREDITS_PER_ENRICH = 1 # tarifa de organizations/enrich, por dominio consultado


# ── Contabilidad de créditos de esta ejecución ───────────────────────────────
# Apollo no avisa cuando se acaba el saldo mensual: simplemente deja de
# devolver datos. Con el plan gratuito eso puede pasar a mitad de mes sin que
# nadie se entere, así que aquí se cuenta lo que se gasta y se pregunta el
# saldo antes y después.

_USAGE = {
    "requests": 0,      # peticiones HTTP hechas a Apollo en esta ejecución
    "credits": 0,       # créditos estimados gastados (1 por página de búsqueda)
    "by_endpoint": {},  # endpoint -> nº de peticiones
    "limits": {},       # últimos x-*-requests-left que devolvió Apollo
}


def reset_usage():
    """Pone a cero el contador de la ejecución actual."""
    _USAGE["requests"] = 0
    _USAGE["credits"] = 0
    _USAGE["by_endpoint"] = {}
    _USAGE["limits"] = {}


def usage() -> dict:
    """Copia de lo gastado hasta ahora en esta ejecución."""
    return {
        "requests": _USAGE["requests"],
        "credits": _USAGE["credits"],
        "by_endpoint": dict(_USAGE["by_endpoint"]),
        "limits": dict(_USAGE["limits"]),
    }


# Cabeceras con las que Apollo dice cuántas peticiones quedan en cada ventana.
# Si el endpoint no limita esa ventana, la cabecera viene vacía o no viene.
_LIMIT_HEADERS = {
    "x-minute-requests-left": "por minuto",
    "x-hourly-requests-left": "por hora",
    "x-24-hour-requests-left": "por día",
}


def _record_limits(headers):
    """Guarda los restantes que anuncia Apollo en las cabeceras de respuesta."""
    for header, label in _LIMIT_HEADERS.items():
        value = headers.get(header) if headers else None
        if value not in (None, ""):
            _USAGE["limits"][label] = value


def _count(endpoint: str, credits: int):
    _USAGE["requests"] += 1
    _USAGE["credits"] += credits
    _USAGE["by_endpoint"][endpoint] = _USAGE["by_endpoint"].get(endpoint, 0) + 1


def _call(url: str, payload: dict | None = None, params: dict | None = None,
          credits: int = 0) -> dict | None:
    """Petición a la API de Apollo. Devuelve el JSON, o None si falla.

    POST si hay `payload`, GET si no. Se usa urllib y no fetcher.get() por lo
    mismo que en sources.from_google_search: fetcher es para visitar webs
    ajenas (robots.txt, pausas entre peticiones) y esto es una API con clave.

    `credits` es lo que cuesta la llamada según la tarifa de Apollo, para el
    contador; los endpoints de saldo y de límites cuestan 0.
    """
    if not APOLLO_API_KEY:
        print("Falta APOLLO_API_KEY en .env")
        return None

    if params:
        url = f"{url}?{urlencode(params)}"

    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={
        "Accept": "application/json",
        "Content-Type": "application/json",
        "x-api-key": APOLLO_API_KEY,
    })

    endpoint = urlparse(url).path
    try:
        with urllib.request.urlopen(req, timeout=APOLLO_TIMEOUT) as r:
            body = json.loads(r.read())
            _record_limits(r.headers)
    except urllib.error.HTTPError as e:
        # La petición llegó y Apollo la rechazó: cuenta igual para el límite
        # de peticiones, y el 429 trae los restantes en las cabeceras.
        _count(endpoint, 0)
        _record_limits(e.headers)
        detail = e.read().decode(errors="replace")[:300]
        if e.code == 401:
            print("Apollo: clave rechazada (401) — revisa APOLLO_API_KEY en .env")
        elif e.code == 403:
            print(f"Apollo: sin permiso para este endpoint (403) — {detail}")
        elif e.code == 429:
            left = ", ".join(f"{k}: {v}" for k, v in _USAGE["limits"].items())
            print(f"Apollo: límite de peticiones alcanzado (429). Restantes — {left or 'sin dato'}")
        else:
            print(f"Apollo: error {e.code} — {detail}")
        return None
    except Exception as e:
        print(f"Apollo: error — {e}")
        return None

    _count(endpoint, credits)
    return body


# ── Saldo y límites ──────────────────────────────────────────────────────────

def account_credits() -> dict | None:
    """Saldo de créditos de la cuenta, o None si Apollo no lo deja consultar.

    Sale de users/api_profile con include_credit_usage=true, que no gasta
    créditos. Puede fallar con 403 si la clave es de las restringidas y no
    tiene ese endpoint entre sus permisos; no es motivo para parar nada, solo
    significa que no podremos enseñar el saldo.
    """
    data = _call(PROFILE_URL, params={"include_credit_usage": "true"})
    if not data:
        return None
    return {
        "remaining": data.get("num_credits_remaining"),
        "used": data.get("total_unified_credits_used"),
        "export_limit": data.get("effective_num_export_credits"),
        "export_used": data.get("num_export_credits_used"),
    }


def rate_limits() -> dict | None:
    """Límites de peticiones por minuto/hora/día que tiene la cuenta.

    Requiere clave maestra: con una clave normal Apollo responde 403 y aquí se
    devuelve None sin más. Tampoco gasta créditos.
    """
    return _call(USAGE_STATS_URL, payload={})


def print_credit_status(prefix: str = ""):
    """Enseña el saldo mensual antes de empezar, si Apollo lo deja consultar."""
    credits = account_credits()
    if not credits:
        print(f"{prefix}Apollo: no se pudo consultar el saldo de créditos "
              "(la clave puede no tener acceso a users/api_profile)")
        return
    remaining = credits["remaining"]
    used = credits["used"]
    line = f"{prefix}Apollo: créditos restantes este mes: {remaining if remaining is not None else '?'}"
    if used is not None:
        line += f" (gastados: {used})"
    print(line)


def print_usage():
    """Resumen de lo gastado en esta ejecución. Se llama al terminar."""
    u = usage()
    print("\nUso de Apollo en esta ejecución")
    print("─" * 40)
    print(f"  Peticiones                {u['requests']}")
    print(f"  Créditos (estimado)       {u['credits']}")
    for endpoint, n in sorted(u["by_endpoint"].items(), key=lambda kv: -kv[1]):
        print(f"    {endpoint:<38} {n}")
    for label, left in u["limits"].items():
        print(f"  Peticiones restantes {label:<8} {left}")
    print_credit_status(prefix="  ")


# ── Filtros de búsqueda ──────────────────────────────────────────────────────

def _industry_tags(industry: str) -> list[str]:
    """Palabras del sector para `q_organization_keyword_tags`, sacadas de la
    MISMA taxonomía que usa categorise.py (CATEGORIES).

    A diferencia de sources._industry_hint, que se queda con el primer término
    porque monta la cadena de búsqueda de un buscador, Apollo acepta una lista
    de etiquetas y las trata como alternativas — así que aquí sí interesan
    todas ("law firms", "solicitors", "notaries"…).
    """
    industry = (industry or "").strip()
    if not industry or industry not in categorise.CATEGORIES:
        return []
    return [t.strip() for t in categorise.CATEGORIES[industry].split(",") if t.strip()]


def _apollo_locations(city: str = "", country: str = "") -> list[str]:
    """Ubicaciones tal y como las quiere Apollo: texto, no códigos ISO.

    Apollo espera "Madrid, Spain" o "Spain" en organization_locations[]; el
    código ISO que piden Google y Brave aquí no vale. Se manda el nombre
    canónico del país (ver geo.py) para no depender de cómo lo escriba quien
    lanza el comando ("españa", "ES", "Spain" son lo mismo).
    """
    city = (city or "").strip()
    country = geo.canonical_country(country) or (country or "").strip()
    if city and country:
        return [f"{city}, {country}"]
    if city:
        return [city]
    if country:
        return [country]
    return []


def _location_fields(org: dict, city: str = "", country: str = "") -> dict:
    """Ciudad, país y ubicación legible de una organización de Apollo.

    Se prefiere lo que diga Apollo de esa organización concreta; si no lo trae
    (su esquema no garantiza estos campos), se cae a lo que se pidió en la
    búsqueda, que es lo mismo que hace sources._location_fields.
    """
    org_city = (org.get("city") or "").strip()
    org_country = geo.canonical_country(org.get("country") or "") or (org.get("country") or "").strip()

    final_city = org_city or (city or "").strip()
    final_country = org_country or geo.canonical_country(country) or (country or "").strip()
    return {
        "city": final_city,
        "country": final_country,
        "location": geo.format_location(final_city, final_country),
    }


# ── Normalización al registro del sistema ────────────────────────────────────

def _domain_of(org: dict) -> str:
    """Dominio de la organización, de donde lo tenga Apollo."""
    domain = (org.get("primary_domain") or "").strip().lower()
    if domain:
        return domain.replace("www.", "")
    website = (org.get("website_url") or "").strip()
    if website:
        return urlparse(website).netloc.lower().replace("www.", "")
    return ""


def _normalise(org: dict, what: str, city: str = "", country: str = "") -> dict | None:
    """Una organización de Apollo -> el registro que espera el resto del sistema.

    Devuelve None si no hay nombre o no hay web: sin web no hay dónde buscar
    el buzón después, y un prospecto sin correo no se puede guardar (la
    columna email es UNIQUE y add_prospect lo rechaza).

    Los campos son los mismos que produce cualquier fuente de sources.py —
    ninguno es exclusivo de Apollo. collected_at y lawful_basis no se ponen
    aquí: los estampa storage.add_prospect() para todas las fuentes por igual.
    """
    name = (org.get("name") or "").strip()
    domain = _domain_of(org)
    website = (org.get("website_url") or "").strip()
    if not website and domain:
        website = f"https://{domain}"
    if not name or not website:
        return None

    apollo_id = (org.get("id") or "").strip()
    # La ficha en Apollo: es la respuesta honesta a "¿de dónde salió esto?".
    # enrich_with_emails la sustituirá por la página donde se vea el buzón,
    # igual que hace con los resultados del buscador; el origen queda dicho
    # en source_name.
    source_url = f"https://app.apollo.io/#/organizations/{apollo_id}" if apollo_id else website

    return {
        "organisation": name[:200],
        "domain": domain,
        "website": website,
        # El sector que da Apollo alimenta score.assess_prospect y el
        # clasificador de reserva de categorise.py igual que el de un CSV.
        "sector": (org.get("industry") or "").strip(),
        "notes": " · ".join(p for p in (
            f"Apollo id: {apollo_id}" if apollo_id else "",
            f"{org['estimated_num_employees']} empleados" if org.get("estimated_num_employees") else "",
            (org.get("short_description") or "")[:200],
        ) if p)[:300],
        "source_name": f"{SOURCE_NAME}: {what}".strip().rstrip(":"),
        "source_url": source_url,
        # El nombre viene del registro de empresas de Apollo, no del título de
        # una página: no hay que revisarlo como en sources.clean_organisation_name.
        "name_needs_review": False,
        **_location_fields(org, city, country),
    }


def _dedupe(records: list[dict]) -> list[dict]:
    """Una organización por dominio dentro de la misma pasada.

    El duplicado contra la base de datos lo sigue resolviendo la columna
    email UNIQUE en storage.add_prospect; esto solo evita visitar dos veces
    la misma web en la fase de enriquecimiento, que es lo que cuesta tiempo.
    """
    seen = set()
    out = []
    for rec in records:
        key = rec.get("domain") or rec.get("website", "").lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(rec)
    return out


# ── Fuente: búsqueda de organizaciones ───────────────────────────────────────

def from_apollo_organisations(what: str = "", city: str = "", country: str = "",
                              num: int = PER_PAGE, industry: str = "",
                              employee_ranges: list[str] | None = None) -> list[dict]:
    """Organizaciones del buscador de empresas de Apollo (mixed_companies/search).

    `what` es texto libre y se manda como q_organization_name (Apollo acepta
    coincidencias parciales). `industry`, si se indica, debe ser una de
    categorise.CATEGORY_NAMES y añade las palabras del sector como etiquetas.
    Ciudad y país se mandan como texto en organization_locations[], que es lo
    que entiende Apollo — no el código ISO que piden Google y Brave.

    Cuesta 1 crédito por página de hasta PER_PAGE resultados; `num` se reparte
    en páginas y nunca se piden más de MAX_PAGES.
    """
    payload: dict = {"per_page": PER_PAGE}
    if what.strip():
        payload["q_organization_name"] = what.strip()
    tags = _industry_tags(industry)
    if tags:
        payload["q_organization_keyword_tags"] = tags
    locations = _apollo_locations(city, country)
    if locations:
        payload["organization_locations"] = locations
    if employee_ranges:
        payload["organization_num_employees_ranges"] = employee_ranges

    if len(payload) == 1:  # solo per_page: no hay ningún filtro
        print("Apollo: no hay ningún filtro — hace falta al menos qué buscar o dónde")
        return []

    out: list[dict] = []
    pages = max(1, min(-(-max(1, num) // PER_PAGE), MAX_PAGES))
    for page in range(1, pages + 1):
        data = _call(ORG_SEARCH_URL, payload={**payload, "page": page},
                     credits=CREDITS_PER_PAGE)
        if not data:
            break
        # Apollo reparte los resultados entre `organizations` (su base de
        # datos) y `accounts` (las que ya están en tu espacio de trabajo).
        orgs = list(data.get("organizations") or []) + list(data.get("accounts") or [])
        if not orgs:
            break
        for org in orgs:
            rec = _normalise(org, what, city, country)
            if rec:
                out.append(rec)
        if len(out) >= num:
            break

    out = _dedupe(out)[:num]
    print(f"Apollo (organizaciones) «{what or industry or city or country}»: {len(out)} resultados")
    return out


# ── Fuente: búsqueda de personas (solo para descubrir organizaciones) ────────

def from_apollo_people(what: str = "", city: str = "", country: str = "",
                       num: int = PER_PAGE, titles: list[str] | None = None,
                       industry: str = "") -> list[dict]:
    """Organizaciones que emplean a personas con un cargo concreto.

    Sirve para lo que el buscador de empresas no sabe hacer: encontrar
    organizaciones POR SU GENTE ("las que tienen a alguien de RSC"), que es
    justo el perfil que nos interesa. Pero de cada persona se toma ÚNICAMENTE
    su organización — ni nombre, ni cargo, ni correo, ni nada personal llega
    al registro que se devuelve. Ver la cabecera del módulo: este sistema solo
    escribe a buzones genéricos, y añadir datos nominales aquí cambiaría la
    base legal de todo lo demás.

    (Dicho sea de paso, el endpoint tampoco los daría: devuelve el apellido
    ofuscado y un booleano `has_email`, no el correo.)

    Cuesta lo mismo que la búsqueda de empresas: 1 crédito por página.
    """
    payload: dict = {"per_page": PER_PAGE}
    if titles:
        payload["person_titles"] = titles
        payload["include_similar_titles"] = True
    keywords = " ".join([what.strip()] + _industry_tags(industry)[:2]).strip()
    if keywords:
        payload["q_keywords"] = keywords
    locations = _apollo_locations(city, country)
    if locations:
        payload["organization_locations"] = locations

    if len(payload) == 1:
        print("Apollo: no hay ningún filtro — hace falta al menos qué buscar, un cargo o dónde")
        return []

    out: list[dict] = []
    pages = max(1, min(-(-max(1, num) // PER_PAGE), MAX_PAGES))
    for page in range(1, pages + 1):
        data = _call(PEOPLE_SEARCH_URL, payload={**payload, "page": page},
                     credits=CREDITS_PER_PAGE)
        if not data:
            break
        people = data.get("people") or []
        if not people:
            break
        for person in people:
            org = person.get("organization") or {}
            rec = _normalise(org, what, city, country)
            if rec:
                out.append(rec)
        if len(_dedupe(out)) >= num:
            break

    out = _dedupe(out)[:num]
    print(f"Apollo (por cargo) «{', '.join(titles) if titles else what}»: "
          f"{len(out)} organizaciones distintas")
    return out


# ── Enriquecer lo que ya tenemos (la vía que sí abre el plan gratuito) ──────

def organisation_by_domain(domain: str) -> dict | None:
    """Los datos que tiene Apollo de un dominio, o None si no sabe nada de él.

    Es el único de los tres endpoints que el plan gratuito deja usar. Cuesta
    1 crédito por dominio consultado.
    """
    domain = (domain or "").strip().lower().replace("www.", "")
    if not domain:
        return None
    data = _call(ORG_ENRICH_URL, params={"domain": domain},
                 credits=CREDITS_PER_ENRICH)
    if not data:
        return None
    return data.get("organization") or None


def enrich_records(records: list[dict], limit: int | None = None,
                   overwrite: bool = False) -> list[dict]:
    """Completa con datos de Apollo los registros que ya tengan dominio o web.

    Pensado para lo que encuentra el scraper: ahí el `sector` suele venir
    vacío y el nombre sale del <title> de la página, que no siempre es el
    nombre real. Apollo pone sector, tamaño y ubicación, que es justo lo que
    leen score.assess_prospect y el clasificador de reserva de categorise.py.

    Modifica los registros y devuelve TODOS los que se han consultado — los
    completados y los que Apollo no conoce. Hay que guardar los dos: el fallo
    queda anotado para no volver a pagar por el mismo dominio (ver
    APOLLO_NOTE_MISS).
    Con overwrite=False (por defecto) solo se rellenan los campos vacíos: lo
    que ya se sabía por otra vía no se pisa.

    OJO: cuesta 1 crédito POR REGISTRO. Con el plan gratuito eso es poco más
    de cien al mes, así que `limit` no es un detalle — ponlo.
    """
    todo = [r for r in records
            if (r.get("domain") or r.get("website"))
            and (overwrite or (not r.get("sector") and not already_checked(r)))]
    if limit:
        todo = todo[:limit]
    if not todo:
        print("Apollo: nada que enriquecer")
        return []

    print(f"Apollo: consultando {len(todo)} dominios "
          f"({len(todo) * CREDITS_PER_ENRICH} créditos)…")
    done = []
    for i, rec in enumerate(todo, 1):
        domain = (rec.get("domain") or "").strip().lower()
        if not domain:
            domain = urlparse(rec.get("website", "")).netloc.lower().replace("www.", "")
        org = organisation_by_domain(domain)
        label = (rec.get("organisation") or domain)[:40]
        if not org:
            # Se anota el fallo para que la próxima pasada NO vuelva a pagar
            # por el mismo dominio. Ver APOLLO_NOTE_MISS.
            _add_note(rec, APOLLO_NOTE_MISS)
            print(f"  [{i}/{len(todo)}] {label} — Apollo no lo conoce (no se repetirá)")
            continue

        def fill(field, value):
            """Solo rellena si está vacío (u overwrite), y si hay algo que poner."""
            if value and (overwrite or not rec.get(field)):
                rec[field] = value

        fill("domain", _domain_of(org))
        fill("sector", (org.get("industry") or "").strip())
        fill("website", (org.get("website_url") or "").strip())
        if org.get("estimated_num_employees"):
            fill("size_hint", f"{org['estimated_num_employees']} empleados")
        # El nombre solo se pisa si la fuente lo había marcado como dudoso
        # (título de agregador) — ver sources.clean_organisation_name.
        if org.get("name") and (overwrite or rec.get("name_needs_review")):
            rec["organisation"] = org["name"][:200]
            rec["name_needs_review"] = False
        for field, value in _location_fields(org, rec.get("city", ""),
                                             rec.get("country", "")).items():
            fill(field, value)

        # El rastro de auditoría dice que estos campos vienen de Apollo, sin
        # borrar de dónde salió el contacto originalmente.
        _add_note(rec, APOLLO_NOTE)

        print(f"  [{i}/{len(todo)}] {label} OK: {rec.get('sector', '')[:38]}")
        done.append(rec)

    print(f"\nCompletados {len(done)} de {len(todo)}")
    # Se devuelve TODO lo consultado, aciertos y fallos: quien llama tiene que
    # guardar también los fallos, porque si no la marca se pierde y el crédito
    # se vuelve a gastar en la pasada siguiente.
    return todo


# ── Punto de entrada único ───────────────────────────────────────────────────

def from_apollo(what: str = "", city: str = "", country: str = "",
                num: int = PER_PAGE, industry: str = "",
                titles: list[str] | None = None) -> list[dict]:
    """Busca organizaciones en Apollo. Equivalente de sources.search_organisations.

    Sin `titles` va por el buscador de empresas. Con `titles` añade además las
    organizaciones que emplean a alguien con esos cargos, y junta las dos
    listas quitando los dominios repetidos.

    Devuelve registros SIN correo, igual que el buscador web: el buzón lo pone
    después sources.enrich_with_emails(), que es quien aplica el filtro de
    buzones genéricos.
    """
    if not APOLLO_API_KEY:
        print("No hay Apollo configurado — añade APOLLO_API_KEY al .env")
        return []

    records = from_apollo_organisations(what, city=city, country=country,
                                        num=num, industry=industry)
    if titles:
        records += from_apollo_people(what, city=city, country=country,
                                      num=num, titles=titles, industry=industry)
    return _dedupe(records)[:num] if titles else records
