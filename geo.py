"""
geo.py — país y ciudad en un solo sitio.

Sirve para dos cosas distintas que conviene no mezclar:
  1. Acotar la BÚSQUEDA: las APIs de búsqueda quieren el código ISO de dos
     letras ("ES"), no el nombre del país.
  2. Guardar y FILTRAR lo encontrado: ahí queremos el nombre canónico, para
     que "España", "Espana" y "Spain" no acaben siendo tres países distintos
     en la base de datos.
"""

# Nombre canónico -> código ISO-3166 alfa-2 (el que piden Brave y Google).
# Enfocado en Europa, que es donde trabajamos, más los mercados habituales.
COUNTRIES = {
    "Spain": "ES",
    "Portugal": "PT",
    "France": "FR",
    "Italy": "IT",
    "Germany": "DE",
    "United Kingdom": "GB",
    "Ireland": "IE",
    "Netherlands": "NL",
    "Belgium": "BE",
    "Luxembourg": "LU",
    "Switzerland": "CH",
    "Austria": "AT",
    "Denmark": "DK",
    "Sweden": "SE",
    "Norway": "NO",
    "Finland": "FI",
    "Iceland": "IS",
    "Poland": "PL",
    "Czechia": "CZ",
    "Slovakia": "SK",
    "Hungary": "HU",
    "Romania": "RO",
    "Bulgaria": "BG",
    "Greece": "GR",
    "Croatia": "HR",
    "Slovenia": "SI",
    "Serbia": "RS",
    "Estonia": "EE",
    "Latvia": "LV",
    "Lithuania": "LT",
    "Malta": "MT",
    "Cyprus": "CY",
    "Ukraine": "UA",
    "Turkey": "TR",
    "Morocco": "MA",
    "South Africa": "ZA",
    "United States": "US",
    "Canada": "CA",
    "Mexico": "MX",
    "Brazil": "BR",
    "Argentina": "AR",
    "Chile": "CL",
    "Colombia": "CO",
    "Peru": "PE",
    "Australia": "AU",
    "New Zealand": "NZ",
    "India": "IN",
    "Japan": "JP",
}

# Cómo se escribe cada país por ahí fuera. Necesario porque los datos que ya
# tenemos vienen en español ("Madrid, España") y los CSV que nos pasan también.
ALIASES = {
    "españa": "Spain", "espana": "Spain", "es": "Spain",
    "portugal": "Portugal", "pt": "Portugal",
    "francia": "France", "fr": "France",
    "italia": "Italy", "it": "Italy",
    "alemania": "Germany", "deutschland": "Germany", "de": "Germany",
    "reino unido": "United Kingdom", "gran bretaña": "United Kingdom",
    "gran bretana": "United Kingdom", "uk": "United Kingdom",
    "gb": "United Kingdom", "inglaterra": "United Kingdom",
    "irlanda": "Ireland", "ie": "Ireland",
    "paises bajos": "Netherlands", "países bajos": "Netherlands",
    "holanda": "Netherlands", "nl": "Netherlands",
    "belgica": "Belgium", "bélgica": "Belgium", "be": "Belgium",
    "luxemburgo": "Luxembourg", "lu": "Luxembourg",
    "suiza": "Switzerland", "ch": "Switzerland",
    "austria": "Austria", "at": "Austria",
    "dinamarca": "Denmark", "danmark": "Denmark", "dk": "Denmark",
    "suecia": "Sweden", "se": "Sweden",
    "noruega": "Norway", "no": "Norway",
    "finlandia": "Finland", "fi": "Finland",
    "islandia": "Iceland", "is": "Iceland",
    "polonia": "Poland", "pl": "Poland",
    "chequia": "Czechia", "republica checa": "Czechia",
    "república checa": "Czechia", "cz": "Czechia",
    "eslovaquia": "Slovakia", "sk": "Slovakia",
    "hungria": "Hungary", "hungría": "Hungary", "hu": "Hungary",
    "rumania": "Romania", "rumanía": "Romania", "ro": "Romania",
    "bulgaria": "Bulgaria", "bg": "Bulgaria",
    "grecia": "Greece", "gr": "Greece",
    "croacia": "Croatia", "hr": "Croatia",
    "eslovenia": "Slovenia", "si": "Slovenia",
    "serbia": "Serbia", "rs": "Serbia",
    "estonia": "Estonia", "ee": "Estonia",
    "letonia": "Latvia", "lv": "Latvia",
    "lituania": "Lithuania", "lt": "Lithuania",
    "malta": "Malta", "mt": "Malta",
    "chipre": "Cyprus", "cy": "Cyprus",
    "ucrania": "Ukraine", "ua": "Ukraine",
    "turquia": "Turkey", "turquía": "Turkey", "tr": "Turkey",
    "marruecos": "Morocco", "ma": "Morocco",
    "sudafrica": "South Africa", "sudáfrica": "South Africa", "za": "South Africa",
    "estados unidos": "United States", "eeuu": "United States",
    "ee.uu.": "United States", "usa": "United States", "us": "United States",
    "canada": "Canada", "canadá": "Canada", "ca": "Canada",
    "mexico": "Mexico", "méxico": "Mexico", "mx": "Mexico",
    "brasil": "Brazil", "br": "Brazil",
    "argentina": "Argentina", "ar": "Argentina",
    "chile": "Chile", "cl": "Chile",
    "colombia": "Colombia", "co": "Colombia",
    "peru": "Peru", "perú": "Peru", "pe": "Peru",
    "australia": "Australia", "au": "Australia",
    "nueva zelanda": "New Zealand", "nz": "New Zealand",
    "india": "India", "in": "India",
    "japon": "Japan", "japón": "Japan", "jp": "Japan",
}

COUNTRY_NAMES = list(COUNTRIES)


def canonical_country(text: str) -> str:
    """'españa' / 'ES' / 'Spain' -> 'Spain'. Devuelve '' si no lo reconoce."""
    t = (text or "").strip()
    if not t:
        return ""
    low = t.lower()
    for name in COUNTRIES:
        if name.lower() == low:
            return name
    return ALIASES.get(low, "")


def country_code(name: str) -> str:
    """Código ISO de dos letras que piden las APIs de búsqueda. '' si no se sabe."""
    return COUNTRIES.get(canonical_country(name), "")


def split_location(location: str) -> tuple[str, str]:
    """'Madrid, España' -> ('Madrid', 'Spain').

    Si solo hay una parte y es un país, se toma como país y la ciudad queda
    vacía; si no es un país reconocido, se toma como ciudad.
    """
    parts = [p.strip() for p in (location or "").split(",") if p.strip()]
    if not parts:
        return "", ""
    if len(parts) == 1:
        country = canonical_country(parts[0])
        return ("", country) if country else (parts[0], "")
    country = canonical_country(parts[-1])
    if country:
        return ", ".join(parts[:-1]), country
    return ", ".join(parts), ""


def format_location(city: str = "", country: str = "") -> str:
    """Lo contrario de split_location: el texto legible que se guarda y se enseña."""
    parts = [p for p in (city.strip(), canonical_country(country) or country.strip()) if p]
    return ", ".join(parts)
