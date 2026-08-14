"""
demo.py — datos de muestra para enseñar el sistema a alguien de fuera.

Existe por una razón concreta: en un alojamiento gratuito tipo Streamlit
Community Cloud el disco es efímero — al reiniciarse la aplicación, la base de
datos SQLite desaparece. Si la demo dependiera del fichero .db, quien entrara
al día siguiente se encontraría una pantalla vacía. Por eso los datos viven en
un CSV versionado y se cargan solos cuando la base está vacía.

El CSV mezcla dos cosas a propósito, y se distinguen por la columna `Source`:
  · Las organizaciones reales que el sistema ya había recogido.
  · Filas de muestra (`DEMO — datos de muestra`) con dominios `example.*`,
    que por norma (RFC 2606) no existen ni pueden existir. Sirven para que se
    vean los filtros de país y de tipo de actividad con variedad suficiente,
    sin inventarse organizaciones que sí existen.
"""
from pathlib import Path

import score as scoring
import sources
import storage
from config import DATA_DIR

SEED_CSV = DATA_DIR / "demo_seed.csv"


def seed_if_empty() -> int:
    """Carga los datos de muestra si no hay ninguno. Devuelve cuántos añadió.

    No toca nada si ya hay prospectos: así, si alguien está probando la demo y
    la aplicación se reinicia sola, no se le duplica lo que hubiera añadido.
    """
    storage.init_db()
    if storage.get_prospects(limit=1):
        return 0
    return load_seed()


def load_seed() -> int:
    """Mete el CSV de muestra en la base de datos."""
    if not Path(SEED_CSV).exists():
        print(f"No existe {SEED_CSV} — la demo arrancará vacía")
        return 0

    records = sources.from_csv(SEED_CSV)
    added = 0
    for rec in records:
        # La categoría ya viene en el CSV, así que no se llama al modelo: la
        # demo tiene que poder arrancar sin gastar API ni depender de la red.
        rec.update(scoring.assess_prospect(rec))
        if storage.add_prospect(rec):
            added += 1
    print(f"Demo: cargadas {added} organizaciones de muestra")
    return added
