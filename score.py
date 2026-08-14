"""
score.py — genera la justificación de relevancia (fase 2 del proceso).

La AEPD exige que el contacto sea RELEVANTE para el destinatario. La nota de
relevancia que genera este módulo es la justificación documentada de por qué
contactamos a esa organización.
"""

# Señales de que una organización invierte en causas sociales
CSR_SIGNALS = [
    "responsabilidad social", "rsc", "rse", "sostenib", "impacto social",
    "fundación", "fundacion", "obra social", "mecenazgo", "patrocin",
    "ods", "agenda 2030", "voluntariado corporativo", "compromiso social",
]


def _text_of(rec: dict) -> str:
    return " ".join(str(rec.get(k, "")) for k in
                    ("organisation", "sector", "notes", "size_hint")).lower()


def assess_prospect(rec: dict) -> dict:
    """Devuelve {relevance_note}.

    relevance_note es la justificación documentada que exige la AEPD:
    por qué este contacto concreto es relevante, no un envío genérico.
    """
    text = _text_of(rec)
    reasons = []

    # Señales de responsabilidad social / mecenazgo
    if any(s in text for s in CSR_SIGNALS):
        reasons.append("comunica públicamente su compromiso social o mecenazgo")

    # Ubicación en el mercado objetivo
    loc = str(rec.get("location", "")).lower()
    if any(p in loc for p in ("españa", "spain", "madrid", "barcelona",
                              "valencia", "sevilla", "málaga", "malaga")):
        reasons.append("opera en España, nuestro mercado prioritario")

    note = ("Contacto seleccionado porque " + "; ".join(reasons) + "."
            if reasons else
            "Organización identificada en fuente pública sectorial.")

    return {"relevance_note": note}
