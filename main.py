#!/usr/bin/env python3
"""
main.py — línea de comandos del sistema de prospección.

Uso típico:
    python main.py init                      # crear la base de datos
    python main.py import data/empresas.csv  # cargar organizaciones
    python main.py search "despachos de abogados" --city Sevilla --country Spain
    python main.py enrich                    # buscar buzones de contacto
    python main.py group                     # agrupar por tipo de actividad
    python main.py qualify                   # puntuar y segmentar
    python main.py preview                   # ver un correo de ejemplo
    python main.py send                      # SIMULACIÓN (no envía nada)
    python main.py send --send               # envío real
    python main.py followup --send           # seguimientos pendientes
    python main.py unsubscribe correo@x.com  # dar de baja
    python main.py notion                    # sincronizar con Notion
    python main.py stats                     # estado actual
"""
import argparse
import sys
from datetime import datetime, timedelta

import categorise
import storage
import sources
import score as scoring
from config import MAX_EMAILS_PER_DAY, FOLLOWUP_DAYS, MAX_FOLLOWUPS


def cmd_init(args):
    storage.init_db()
    print(f"Base de datos creada en {storage.DB_PATH}")


def cmd_import(args):
    storage.init_db()
    records = sources.from_csv(args.path)
    if not records:
        return
    categorise.categorise(records)
    added = 0
    for r in records:
        r.update(scoring.assess_prospect(r))
        if storage.add_prospect(r):
            added += 1
    print(f"Añadidos {added} prospectos nuevos ({len(records) - added} duplicados o sin correo)")


def cmd_search(args):
    """Busca organizaciones de un tipo en un país y/o ciudad y las guarda."""
    storage.init_db()
    candidates = sources.search_organisations(
        args.what, city=args.city or "", country=args.country or "", num=args.num)
    if not candidates:
        return

    found = sources.enrich_with_emails(candidates)
    if not found:
        print("Ninguna de las webs publica un buzón genérico — nada que guardar")
        return

    categorise.categorise(found)
    added = 0
    for r in found:
        r.update(scoring.assess_prospect(r))
        if storage.add_prospect(r):
            added += 1
    print(f"\nAñadidos {added} prospectos de {len(found)} con buzón")


def cmd_group(args):
    """Asigna a cada prospecto guardado su tipo de actividad."""
    storage.init_db()
    rows = storage.get_prospects()
    todo = [p for p in rows if args.all or not p.get("category")]
    if not todo:
        print("Todos los prospectos están ya agrupados (usa --all para rehacerlo)")
        return

    print(f"Agrupando {len(todo)} organizaciones por tipo de actividad…")
    categorise.categorise(todo, overwrite=args.all)
    counts = {}
    for p in todo:
        storage.update_prospect(p["id"], category=p.get("category", ""))
        counts[p.get("category", "?")] = counts.get(p.get("category", "?"), 0) + 1
    print()
    for name, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        print(f"  {name:<16} {n}")


def cmd_enrich(args):
    """Busca buzones para los prospectos que aún no tienen correo."""
    storage.init_db()
    # los que están en la BD sin correo no se pueden guardar (email es UNIQUE),
    # así que este comando trabaja sobre un CSV de entrada
    if not args.path:
        print("Uso: python main.py enrich --path data/empresas.csv")
        return
    records = sources.from_csv(args.path)
    enriched = sources.enrich_with_emails(records, limit=args.limit)
    categorise.categorise(enriched)
    added = 0
    for r in enriched:
        r.update(scoring.assess_prospect(r))
        if storage.add_prospect(r):
            added += 1
    print(f"\nAñadidos {added} prospectos con buzón de contacto")


def cmd_qualify(args):
    """Recalcula la nota de relevancia de todo lo almacenado."""
    storage.init_db()
    rows = storage.get_prospects()
    for p in rows:
        s = scoring.assess_prospect(p)
        storage.update_prospect(p["id"], relevance_note=s["relevance_note"])
    print(f"Recalculados {len(rows)} prospectos")


def cmd_preview(args):
    from compose import preview
    rows = storage.get_prospects(stage=0, limit=1)
    if not rows:
        print("No hay prospectos sin contactar")
        return
    print("─" * 60)
    print(preview(rows[0], args.stage))
    print("─" * 60)


def cmd_send(args):
    from compose import compose_email
    import send as sender

    storage.init_db()
    rows = storage.get_prospects(stage=0, limit=args.limit or MAX_EMAILS_PER_DAY)
    if not rows:
        print("No hay prospectos pendientes de primer contacto")
        return

    mode = "ENVÍO REAL" if args.send else "SIMULACIÓN (usa --send para enviar de verdad)"
    print(f"\n{'='*60}\n{mode} — {len(rows)} destinatarios\n{'='*60}\n")

    if args.send:
        confirm = input(f"¿Enviar {len(rows)} correos reales? Escribe SI para confirmar: ")
        if confirm.strip().upper() != "SI":
            print("Cancelado.")
            return

    result = sender.send_batch(rows, compose_email, dry_run=not args.send)
    print(f"\n{result}")


def cmd_followup(args):
    from compose import compose_email
    import send as sender

    storage.init_db()
    due = []
    for p in storage.get_prospects():
        stage = int(p.get("stage") or 0)
        if stage == 0 or stage > MAX_FOLLOWUPS or p.get("replied_at"):
            continue
        if p.get("status") in ("Unsubscribed", "Replied"):
            continue
        last = p.get("last_contacted")
        if not last:
            continue
        try:
            last_dt = datetime.fromisoformat(last)
        except ValueError:
            continue
        wait_days = FOLLOWUP_DAYS[stage - 1] if stage - 1 < len(FOLLOWUP_DAYS) else 999
        if datetime.utcnow() - last_dt >= timedelta(days=wait_days):
            due.append(p)

    if not due:
        print("No hay seguimientos pendientes hoy")
        return

    print(f"{len(due)} seguimientos pendientes")
    result = sender.send_batch(due[:MAX_EMAILS_PER_DAY], compose_email,
                               dry_run=not args.send)
    print(result)


def cmd_unsubscribe(args):
    storage.init_db()
    storage.suppress(args.email, args.reason)
    print(f"✓ {args.email} añadido a la lista de bajas — no recibirá más correos")


def cmd_notion(args):
    import notion_sync
    storage.init_db()
    notion_sync.sync_all(limit=args.limit)



def cmd_notion_create(args):
    import notion_outreach
    notion_outreach.create_outreach_database(args.parent or "")


def cmd_replies(args):
    import inbox
    inbox.check_replies(mark_seen=args.mark_seen)
    if args.mark_stale:
        inbox.mark_no_reply(days=args.days)


def cmd_track(args):
    """Sincroniza el estado de todo con la base de seguimiento de Notion."""
    import notion_outreach
    notion_outreach.sync(limit=args.limit)


def cmd_daily(args):
    """Rutina diaria completa: revisar respuestas, enviar, seguir, sincronizar."""
    import inbox, notion_outreach
    from compose import compose_email
    import send as sender

    storage.init_db()
    print("\n=== 1. Revisando respuestas ===")
    try:
        inbox.check_replies()
        inbox.mark_no_reply(days=21)
    except Exception as e:
        print(f"  (omitido: {e})")

    print("\n=== 2. Seguimientos pendientes ===")
    try:
        cmd_followup(argparse.Namespace(send=args.send))
    except Exception as e:
        print(f"  (omitido: {e})")

    print("\n=== 3. Primeros contactos ===")
    try:
        cmd_send(argparse.Namespace(send=args.send, limit=args.limit))
    except Exception as e:
        print(f"  (omitido: {e})")

    print("\n=== 4. Sincronizando con Notion ===")
    try:
        notion_outreach.sync()
    except Exception as e:
        print(f"  (omitido: {e})")

    print("\n=== Estado final ===")
    cmd_stats(None)


def cmd_stats(args=None):
    storage.init_db()
    s = storage.stats()
    print("\nEstado del sistema de prospección")
    print("─" * 40)
    for k, v in s.items():
        print(f"  {k.replace('_',' ').capitalize():<22} {v}")
    print()


def main():
    p = argparse.ArgumentParser(description="Sistema de prospección — Civis Causa")
    sub = p.add_subparsers(dest="cmd")

    sub.add_parser("init").set_defaults(func=cmd_init)

    imp = sub.add_parser("import"); imp.add_argument("path"); imp.set_defaults(func=cmd_import)

    sea = sub.add_parser("search", help="buscar organizaciones por tipo y ubicación")
    sea.add_argument("what", help='qué buscas, p.ej. "despachos de abogados"')
    sea.add_argument("--city", help="ciudad, p.ej. Sevilla")
    sea.add_argument("--country", help="país, p.ej. Spain (o España)")
    sea.add_argument("--num", type=int, default=10, help="resultados a revisar (máx. 10)")
    sea.set_defaults(func=cmd_search)

    grp = sub.add_parser("group", help="agrupar los prospectos por tipo de actividad")
    grp.add_argument("--all", action="store_true", help="re-agrupar también los ya agrupados")
    grp.set_defaults(func=cmd_group)

    enr = sub.add_parser("enrich")
    enr.add_argument("--path"); enr.add_argument("--limit", type=int)
    enr.set_defaults(func=cmd_enrich)

    sub.add_parser("qualify").set_defaults(func=cmd_qualify)

    prev = sub.add_parser("preview"); prev.add_argument("--stage", type=int, default=1)
    prev.set_defaults(func=cmd_preview)

    snd = sub.add_parser("send")
    snd.add_argument("--send", action="store_true", help="enviar de verdad")
    snd.add_argument("--limit", type=int)
    snd.set_defaults(func=cmd_send)

    fup = sub.add_parser("followup"); fup.add_argument("--send", action="store_true")
    fup.set_defaults(func=cmd_followup)

    uns = sub.add_parser("unsubscribe"); uns.add_argument("email")
    uns.add_argument("--reason", default="solicitud de baja")
    uns.set_defaults(func=cmd_unsubscribe)

    nt = sub.add_parser("notion"); nt.add_argument("--limit", type=int)
    nt.set_defaults(func=cmd_notion)

    nc = sub.add_parser("notion-create", help="crear la base de seguimiento en Notion")
    nc.add_argument("--parent", help="ID de la página padre de Notion")
    nc.set_defaults(func=cmd_notion_create)

    rep = sub.add_parser("replies", help="revisar respuestas por IMAP")
    rep.add_argument("--mark-seen", action="store_true", help="marcar como leídos")
    rep.add_argument("--mark-stale", action="store_true", help="marcar sin respuesta")
    rep.add_argument("--days", type=int, default=21)
    rep.set_defaults(func=cmd_replies)

    trk = sub.add_parser("track", help="sincronizar estados con Notion")
    trk.add_argument("--limit", type=int)
    trk.set_defaults(func=cmd_track)

    dly = sub.add_parser("daily", help="rutina diaria completa")
    dly.add_argument("--send", action="store_true")
    dly.add_argument("--limit", type=int)
    dly.set_defaults(func=cmd_daily)

    sub.add_parser("stats").set_defaults(func=cmd_stats)

    args = p.parse_args()
    if not hasattr(args, "func"):
        p.print_help(); sys.exit(1)
    args.func(args)


if __name__ == "__main__":
    main()
