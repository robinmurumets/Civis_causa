"""
categorise.py — agrupa cada organización por TIPO DE ACTIVIDAD.

La lista de categorías es CERRADA y deliberadamente corta: despachos de
abogados y notarías son "Law", hospitales y clínicas dentales son "Medical",
colegios y universidades son "Education". Si el modelo pudiera inventarse
etiquetas acabaríamos con cien tags de uno en uno y no se podría filtrar por
nada, que es justo lo contrario de lo que sirve esta columna.

Sin OPENAI_API_KEY el módulo sigue funcionando: cae a un clasificador por
palabras clave (español e inglés). Menos fino, pero nunca deja un registro
sin agrupar.
"""
import json
import re

from config import OPENAI_API_KEY
from llm import call_json

# La etiqueta y, en una línea, qué cae dentro. El texto de la derecha va tal
# cual al prompt: es lo que evita que "clínica veterinaria" acabe en Retail.
CATEGORIES = {
    "Law": "law firms, solicitors, notaries, bar associations, legal services",
    "Medical": "hospitals, clinics, dentists, vets, pharmacies, labs, care homes",
    "Education": "schools, universities, nurseries, academies, training centres, research institutes",
    "Finance": "banks, insurers, investment funds, accountants, tax advisors",
    "Technology": "software, IT services, telecoms, electronics, data and internet companies",
    "Manufacturing": "factories, industrial production, chemicals, textiles, machinery",
    "Construction": "builders, architects, civil engineering, property developers, estate agents",
    "Retail": "shops, supermarkets, e-commerce, wholesalers, distributors",
    "Hospitality": "hotels, restaurants, bars, catering, travel agencies, tourism",
    "Transport": "logistics, freight, shipping, airlines, taxi, bus and rail companies",
    "Energy": "electricity, gas, oil, renewables, water, waste and recycling",
    "Media": "newspapers, publishers, broadcasters, advertising, marketing and PR agencies",
    "Nonprofit": "foundations, NGOs, charities, associations, religious organisations",
    "Government": "ministries, town halls, public agencies, chambers of commerce, trade unions",
    "Agriculture": "farming, livestock, fishing, forestry, wineries, food production",
    "Consulting": "management consultants, HR and recruitment, professional advisory firms",
    "Culture": "museums, theatres, galleries, sports clubs, gyms, entertainment venues",
    "Other": "anything that clearly fits none of the categories above",
}

CATEGORY_NAMES = list(CATEGORIES)

# Reserva para cuando no hay API key. Dos detalles que no son casuales:
#
#  · Cada palabra se busca al PRINCIPIO de una palabra, no en cualquier
#    posición. Si no, "Bodegas Riojanas" contiene "gas" y acaba en Energy.
#  · Gana la primera categoría que encaje, y Nonprofit va la última a
#    propósito: agrupamos por el trabajo que hacen, así que una "Fundación
#    Hospital X" es Medical; Nonprofit queda para quien no tiene más señal
#    que ser fundación o asociación.
KEYWORDS = {
    "Law": ["abogad", "bufete", "notari", "procurador", "jurídic", "juridic",
            "legal", "law firm", "solicitor", "attorney", "lawyer"],
    "Medical": ["hospital", "clínic", "clinic", "dental", "dentist", "médic",
                "medic", "salud", "sanitar", "farmac", "pharma", "veterinar",
                "fisioterap", "psicolog", "residencia de mayores", "health"],
    "Education": ["colegio", "escuela", "school", "universi", "instituto",
                  "academia", "academy", "formación", "formacion", "educat",
                  "guardería", "guarderia", "college", "training"],
    "Finance": ["banco", "bank", "seguro", "insur", "gestoría", "gestoria",
                "asesoría fiscal", "asesoria fiscal", "invers", "invest",
                "capital", "financ", "contab", "account"],
    "Technology": ["software", "informátic", "informatic", "tecnolog", "tech",
                   "digital", "telecom", "sistemas", "data", "cloud", "app"],
    "Manufacturing": ["fábrica", "fabrica", "industrial", "manufactur",
                      "químic", "quimic", "textil", "metal", "maquinaria",
                      "plástic", "plastic"],
    "Construction": ["construc", "obras", "arquitect", "inmobiliar",
                     "promotora", "reforma", "ingeniería civil", "builder",
                     "real estate", "property"],
    "Retail": ["tienda", "comercio", "supermercado", "shop", "store", "retail",
               "distribuidor", "mayorista", "ecommerce", "e-commerce"],
    "Hospitality": ["hotel", "restaurante", "restaurant", "bar ", "cafeter",
                    "catering", "turismo", "tourism", "hostel", "viajes",
                    "travel"],
    "Transport": ["transporte", "logístic", "logistic", "transport", "naviera",
                  "aerolínea", "airline", "mensajería", "mensajeria",
                  "shipping", "freight"],
    "Energy": ["energía", "energia", "energy", "eléctric", "electric", "solar",
               "eólic", "eolic", "renovable", "gas", "petról", "petrol",
               "agua", "residuos", "reciclaje", "recycl"],
    "Media": ["periódic", "periodic", "diario", "editorial", "revista",
              "radio", "televis", "publicidad", "marketing", "comunicación",
              "comunicacion", "agencia creativa", "media", "press"],
    "Government": ["ayuntamiento", "diputación", "diputacion", "ministerio",
                   "gobierno", "junta de", "consejería", "consejeria",
                   "generalitat", "cámara de comercio", "camara de comercio",
                   "sindicato", "council", "government", "municipal"],
    "Agriculture": ["agrícol", "agricol", "agro", "ganader", "pesca",
                    "bodega", "viñedo", "vinedo", "cooperativa agr",
                    "alimentar", "farm", "winery"],
    "Consulting": ["consultor", "consulting", "asesor", "recursos humanos",
                   "selección de personal", "seleccion de personal",
                   "headhunt", "recruit"],
    "Culture": ["museo", "museum", "teatro", "theatre", "galería", "galeria",
                "gallery", "deportiv", "club de", "gimnasio", "gym",
                "cultural", "festival", "orquesta"],
    # La última: ver la nota de arriba sobre por qué.
    "Nonprofit": ["fundación", "fundacion", "foundation", "ong", "asociación",
                  "asociacion", "association", "sin ánimo de lucro",
                  "sin animo de lucro", "nonprofit", "charity", "caritas",
                  "cáritas", "parroquia", "iglesia"],
}

# \b delante de cada palabra: prefijo de palabra, no subcadena suelta.
_PATTERNS = {
    name: re.compile("|".join(r"\b" + re.escape(w) for w in words))
    for name, words in KEYWORDS.items()
}

_SYSTEM_PROMPT = (
    "You classify organisations into ONE broad activity category.\n\n"
    "Allowed categories (use the exact label, nothing else):\n"
    + "\n".join(f"- {name}: {hint}" for name, hint in CATEGORIES.items())
    + "\n\nRules:\n"
    "- Pick exactly one category per organisation, the one covering its MAIN activity.\n"
    "- Never invent a category outside the list. If unsure, use Other.\n"
    "- Group by the WORK they do, not their legal form: a hospital run by a\n"
    "  foundation is Medical, a school run by a charity is Education. Use\n"
    "  Nonprofit only when charitable or associative work IS the activity.\n"
    "- The names may be in Spanish or another European language; judge the\n"
    "  organisation's actual line of work, not the language.\n"
    '- Return ONLY valid JSON of the form {"results": [{"n": 1, "category": "Law"}]}\n'
    "- Include one entry for every numbered organisation you were given."
)


def _describe(rec: dict) -> str:
    """La línea que ve el modelo: lo que sabemos de la organización, sin ruido."""
    bits = [str(rec.get("organisation", "")).strip()]
    for key in ("sector", "website", "notes"):
        val = str(rec.get(key, "") or "").strip()
        if val:
            bits.append(val)
    return " | ".join(b for b in bits if b)[:300]


def categorise_by_keywords(rec: dict) -> str:
    """Clasificador de reserva. Siempre devuelve una categoría."""
    text = " ".join(str(rec.get(k, "") or "") for k in
                    ("organisation", "sector", "website", "notes")).lower()
    for name, pattern in _PATTERNS.items():
        if pattern.search(text):
            return name
    return "Other"


def _categorise_batch(records: list[dict]) -> dict[int, str]:
    """Pide al modelo la categoría de un lote. {índice en la lista: categoría}."""
    listing = "\n".join(f"{i + 1}. {_describe(r)}" for i, r in enumerate(records))
    raw = call_json(
        [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": f"Classify these organisations:\n{listing}"},
        ],
        max_tokens=60 * len(records) + 200,
        temperature=0,   # clasificar no es escribir: queremos el mismo tag siempre
    )
    parsed = json.loads(raw)

    out = {}
    for item in parsed.get("results", []):
        try:
            idx = int(item["n"]) - 1
        except (KeyError, TypeError, ValueError):
            continue
        cat = str(item.get("category", "")).strip().title()
        # Si el modelo se inventa una etiqueta la tiramos: la lista es cerrada.
        if 0 <= idx < len(records) and cat in CATEGORIES:
            out[idx] = cat
    return out


def categorise(records: list[dict], batch_size: int = 20,
               overwrite: bool = False) -> list[dict]:
    """Rellena rec['category'] en cada registro. Modifica la lista y la devuelve.

    overwrite=False respeta las categorías ya asignadas, para poder pasar por
    aquí toda la base de datos sin re-clasificar (ni re-pagar) lo ya hecho.
    """
    todo = [r for r in records if overwrite or not r.get("category")]
    if not todo:
        return records

    if not OPENAI_API_KEY:
        print("Sin OPENAI_API_KEY — agrupando por palabras clave")
        for rec in todo:
            rec["category"] = categorise_by_keywords(rec)
        return records

    for start in range(0, len(todo), batch_size):
        batch = todo[start:start + batch_size]
        try:
            got = _categorise_batch(batch)
        except Exception as e:
            print(f"  categorización: fallo del modelo ({e}) — uso palabras clave")
            got = {}
        for i, rec in enumerate(batch):
            rec["category"] = got.get(i) or categorise_by_keywords(rec)
        print(f"  agrupadas {min(start + len(batch), len(todo))}/{len(todo)}")

    return records
