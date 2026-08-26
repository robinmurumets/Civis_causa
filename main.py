#!/usr/bin/env python3
"""
main.py — línea de comandos del sistema de prospección.

Uso típico:
    python main.py init                      # crear la base de datos
    python main.py import data/empresas.csv  # cargar organizaciones
    python main.py search "despachos de abogados" --city Sevilla --country Spain
    python main.py apollo-search "fundación" --city Madrid --country Spain
    python main.py apollo-enrich             # completar sector/tamaño con Apollo
    python main.py enrich                    # buscar buzones de contacto
    python main.py group                     # agrupar por tipo de actividad
    python main.py qualify                   # puntuar y segmentar
    python main.py preview                   # ver un correo de ejemplo
    python main.py send                      # SIMULACIÓN (no envía nada)
    python main.py send --send               # envío real
    python main.py followup --send           # seguimientos pendientes
    python main.py unsubscribe correo@x.com  # dar de baja
    python main.py webhook                   # recibir rebotes/entregas de Brevo
    python main.py notion                    # sincronizar con Notion
    python main.py stats                     # estado actual
"""
import argparse
import sys
import time
from datetime import datetime, timedelta

import categorise
import storage
import sources
import score as scoring
from config import MAX_EMAILS_PER_DAY, FOLLOWUP_DAYS, MAX_FOLLOWUPS, WEBHOOK_PORT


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

    # Devuelve TODAS las candidatas, con buzón o sin él: las que no lo tienen
    # entran marcadas para gestión manual en vez de perderse. Ver
    # sources.enrich_with_emails y storage.STATUS_MANUAL.
    records = sources.enrich_with_emails(candidates)
    categorise.categorise(records)
    added = manual = 0
    for r in records:
        r.update(scoring.assess_prospect(r))
        if storage.add_prospect(r):
            added += 1
            if not r.get("email"):
                manual += 1
    print(f"\nAñadidos {added} prospectos de {len(records)} detectados")
    if manual:
        print(f"  {manual} sin buzón accesible — registrados para gestión manual")


def cmd_apollo_search(args):
    """Igual que `search`, pero las organizaciones salen de Apollo.io.

    Apollo se suma al buscador web, no lo sustituye: a partir de aquí el
    camino es exactamente el mismo — se busca el buzón genérico en la web de
    cada organización (mismo filtro de config.is_generic_mailbox), se agrupa,
    se puntúa y se guarda con la columna email UNIQUE haciendo de deduplicador
    contra lo que ya hubiera, viniera de donde viniera.

    La diferencia está al principio y al final: antes de gastar nada se enseña
    el saldo de créditos, y antes de escribir en la base se pide confirmación,
    porque cada búsqueda consume crédito del plan gratuito.
    """
    import apollo

    storage.init_db()
    apollo.reset_usage()
    apollo.print_credit_status()

    started = time.time()
    titles = [t.strip() for t in (args.titles or "").split(",") if t.strip()]
    candidates = apollo.from_apollo(
        args.what, city=args.city or "", country=args.country or "",
        num=args.num, industry=args.industry or "", titles=titles)
    if not candidates:
        apollo.print_usage()
        return

    found = sources.enrich_with_emails(candidates, limit=args.limit)

    categorise.categorise(found)
    for r in found:
        r.update(scoring.assess_prospect(r))

    with_mailbox = [r for r in found if r.get("email")]
    manual = [r for r in found if not r.get("email")]
    print(f"\n{len(found)} organizaciones listas para guardar:")
    for r in with_mailbox[:20]:
        print(f"  {r['email']:<38} {r['organisation'][:40]}")
    if len(with_mailbox) > 20:
        print(f"  … y {len(with_mailbox) - 20} más")
    if manual:
        print(f"  MANUAL: {len(manual)} sin buzón accesible — se registran para gestión manual")

    if not args.yes:
        confirm = input(f"\n¿Guardar {len(found)} prospectos en la base? Escribe SI para confirmar: ")
        if confirm.strip().upper() != "SI":
            print("Cancelado — no se ha escrito nada.")
            apollo.print_usage()
            return

    added = 0
    for r in found:
        if storage.add_prospect(r):
            added += 1
    print(f"\nAñadidos {added} prospectos de {len(found)} "
          f"({len(found) - added} duplicados o dados de baja)")

    storage.log_extraction_run(
        source_type="apollo",
        query_or_filename=args.what,
        detected=len(candidates),
        emails_valid=added,
        duration_seconds=time.time() - started,
    )
    apollo.print_usage()


def cmd_apollo_enrich(args):
    """Completa con datos de Apollo los prospectos que ya están en la base.

    Esta es la vía que SÍ abre el plan gratuito de Apollo: los dos buscadores
    (apollo-search) están cerrados hasta que la cuenta sea de pago, pero
    organizations/enrich funciona. No descubre organizaciones nuevas; rellena
    el sector y el tamaño de las que ya encontró el scraper, que es lo que
    leen `group` (categorise.py) y la nota de relevancia (score.py).

    Cuesta 1 crédito por prospecto, así que --limit está puesto a 25 por
    defecto y se pide confirmación antes de gastar.
    """
    import apollo

    storage.init_db()
    apollo.reset_usage()
    apollo.print_credit_status()

    rows = storage.get_prospects()
    # already_checked() descarta los dominios por los que ya se preguntó en una
    # pasada anterior, aunque Apollo no supiera nada de ellos. Sin ese filtro,
    # cada ejecución volvería a pagar por los mismos fallos.
    todo = [p for p in rows if (p.get("domain") or p.get("website"))
            and (args.all or (not p.get("sector") and not apollo.already_checked(p)))]
    if not todo:
        print("No hay prospectos pendientes de consultar a Apollo "
              "(usa --all para volver a preguntar por todos)")
        return
    skipped = sum(1 for p in rows if apollo.already_checked(p))
    if skipped and not args.all:
        print(f"({skipped} ya consultados en pasadas anteriores — no se repiten)")
    todo = todo[:args.limit]

    print(f"\n{len(todo)} prospectos por completar — coste: {len(todo)} créditos")
    if not args.yes:
        confirm = input(f"¿Gastar {len(todo)} créditos de Apollo? Escribe SI para confirmar: ")
        if confirm.strip().upper() != "SI":
            print("Cancelado — no se ha gastado nada.")
            return

    # enrich_records devuelve TODO lo consultado, aciertos y fallos. Hay que
    # guardar los dos: en los fallos lo único que cambia es la nota que evita
    # repetir la consulta, y si no se guarda, el crédito se vuelve a gastar.
    checked = apollo.enrich_records(todo, overwrite=args.all)
    for r in checked:
        storage.update_prospect(
            r["id"], sector=r.get("sector", ""), size_hint=r.get("size_hint", ""),
            organisation=r.get("organisation", ""), city=r.get("city", ""),
            country=r.get("country", ""), location=r.get("location", ""),
            notes=r.get("notes", ""), name_needs_review=0 if not r.get("name_needs_review") else 1)
    print(f"Actualizados {len(checked)} prospectos en la base")
    apollo.print_usage()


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
    if not args.path:
        print("Uso: python main.py enrich --path data/empresas.csv")
        return
    records = sources.from_csv(args.path)
    enriched = sources.enrich_with_emails(records, limit=args.limit)
    categorise.categorise(enriched)
    added = manual = 0
    for r in enriched:
        r.update(scoring.assess_prospect(r))
        if storage.add_prospect(r):
            added += 1
            if not r.get("email"):
                manual += 1
    print(f"\nAñadidos {added} prospectos")
    if manual:
        print(f"  {manual} sin buzón accesible — registrados para gestión manual")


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
    rows = storage.get_prospects(stage=0, limit=1, sendable=True)
    if not rows:
        print("No hay prospectos sin contactar")
        return
    print("─" * 60)
    print(preview(rows[0], args.stage))
    print("─" * 60)


# ── Qué correo le toca a cada uno ────────────────────────────────────────────
# El tipo de mensaje lo decide compose_email a partir del contact_stage del
# propio prospecto (ver compose.REDIRECT_CONTACT_STAGES). Esto solo lo pone en
# palabras antes de enviar, para que quien lanza el comando vea qué va a salir
# y no tenga que deducirlo.

def _message_kind(prospect: dict, stage: int) -> str:
    contact_stage = prospect.get("contact_stage") or ""
    if contact_stage in ("generic_outreach", "awaiting_redirect"):
        return "pregunta al buzón genérico" if stage == 1 else "recordatorio al buzón genérico"
    if contact_stage == "escalated":
        return "carta de presentación (al contacto derivado)"
    return "carta de presentación" if stage == 1 else "seguimiento"


def _print_plan(rows: list[dict]):
    """Resumen por tipo de correo de lo que se va a enviar."""
    counts = {}
    for p in rows:
        kind = _message_kind(p, int(p.get("stage") or 0) + 1)
        counts[kind] = counts.get(kind, 0) + 1
    for kind, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        print(f"  {n:>3} x {kind}")
    print()


def cmd_send(args):
    from compose import compose_email
    import send as sender

    storage.init_db()
    rows = storage.get_prospects(stage=0, limit=args.limit or MAX_EMAILS_PER_DAY, sendable=True)
    # Los de vía agotada no vuelven a recibir nada por el buzón genérico. Con
    # stage=0 no deberían aparecer aquí, pero el filtro se pone igual: es la
    # misma regla que send_one comprueba antes de cada envío, y una ficha
    # tocada a mano no debería poder saltársela.
    rows = [p for p in rows if (p.get("contact_stage") or "") != "channel_exhausted"]
    if not rows:
        print("No hay prospectos pendientes de primer contacto")
        return

    mode = "ENVÍO REAL" if args.send else "SIMULACIÓN (usa --send para enviar de verdad)"
    print(f"\n{'='*60}\n{mode} — {len(rows)} destinatarios\n{'='*60}\n")

    _print_plan(rows)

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
        contact_stage = p.get("contact_stage") or ""
        if stage == 0 or stage > MAX_FOLLOWUPS or p.get("replied_at"):
            continue
        if p.get("status") in ("Unsubscribed", "Replied", "Bounced"):
            continue
        # Vía del buzón genérico agotada: no se insiste más por ahí. Lo normal
        # es que ya lo excluya el tope de seguimientos de arriba, pero el
        # estado manda por sí solo.
        if contact_stage == "channel_exhausted":
            continue
        # "escalated" significa que hay un contacto nominal nuevo al que
        # todavía no se le ha escrito: eso no es un seguimiento, es su primer
        # correo, y sale por `send`. Con stage=0 ya queda fuera; se deja dicho
        # para que se entienda al leer.
        if contact_stage == "escalated":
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

    # El tope diario se aplica igual aquí que en `send`: como mucho salen
    # MAX_EMAILS_PER_DAY, y send_one vuelve a contar lo ya enviado hoy antes
    # de cada correo, así que las dos rutas juntas tampoco pueden pasarse.
    batch = due[:MAX_EMAILS_PER_DAY]
    print(f"{len(due)} seguimientos pendientes")
    _print_plan(batch)
    result = sender.send_batch(batch, compose_email, dry_run=not args.send)
    print(result)


def cmd_unsubscribe(args):
    storage.init_db()
    storage.suppress(args.email, args.reason)
    print(f"OK: {args.email} añadido a la lista de bajas — no recibirá más correos")


def cmd_notion(args):
    import notion_sync
    storage.init_db()
    notion_sync.sync_all(limit=args.limit)



def cmd_notion_create(args):
    import notion_outreach
    notion_outreach.create_outreach_database(args.parent or "")


def cmd_replies(args):
    """Cierra el embudo por arriba: marca como "No reply" a los que llevan
    semanas en silencio.

    Ya NO va a buscar las respuestas: las empuja Mailgun por webhook en cuanto
    llegan (ver webhook_handler.py, ruta /mailgun/inbound), así que no hay nada
    que sondear. Lo único que sigue necesitando que alguien lo dispare es esto,
    porque un silencio no genera ningún aviso: hay que ir a mirar el reloj.
    """
    import inbox
    print("Las respuestas llegan solas por el webhook de Mailgun "
          "(python main.py webhook). Aquí sólo se revisa el silencio.\n")
    inbox.mark_no_reply(days=args.days)


def cmd_reset_data(args):
    """Vacía la base para empezar de cero, sin datos de prueba ni de muestra.

    Pensado para el paso a produccion: deja prospectos, envios, registros de
    extraccion y listas completamente vacios. La lista de bajas se conserva
    salvo que se pida lo contrario (ver storage.reset_data).
    """
    antes = storage.count_rows()
    print("Filas antes:")
    for tabla, n in antes.items():
        print(f"  {tabla:18} {n}")

    a_borrar = sum(n for t, n in antes.items() if t != "suppression")
    if not args.include_suppression:
        print()
        print(f"  suppression ({antes['suppression']} filas) NO se toca: es la lista de")
        print("  bajas, y borrarla permitiria volver a escribir a quien pidio no")
        print("  recibir nada. Usa --include-suppression solo en una base de pruebas.")

    if a_borrar == 0 and not args.include_suppression:
        print()
        print("La base ya esta vacia. No hay nada que borrar.")
        return

    if not args.yes:
        print()
        respuesta = input("Escribe BORRAR para vaciar la base: ").strip()
        if respuesta != "BORRAR":
            print("Cancelado. No se ha borrado nada.")
            return

    borradas = storage.reset_data(keep_suppression=not args.include_suppression)
    print()
    print("Borradas:")
    for tabla, n in borradas.items():
        print(f"  {tabla:18} {n}")

    despues = storage.count_rows()
    print()
    print("Filas despues:")
    for tabla, n in despues.items():
        print(f"  {tabla:18} {n}")


def cmd_webhook(args):
    """Levanta el receptor: respuestas entrantes, entregas y rebotes."""
    import webhook_handler
    webhook_handler.serve(port=args.port, host=args.host)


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
    # Las respuestas ya no se buscan aquí: entran por el webhook de Mailgun en
    # cuanto alguien contesta. Lo que sí hay que mirar cada día es el silencio,
    # que por definición no avisa de nada.
    print("\n=== 1. Revisando el silencio (las respuestas entran por webhook) ===")
    try:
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

    apo = sub.add_parser("apollo-search",
                         help="buscar organizaciones en Apollo.io (segunda fuente)")
    apo.add_argument("what", nargs="?", default="",
                     help='qué buscas, p.ej. "fundación" (opcional si das --industry)')
    apo.add_argument("--city", help="ciudad, p.ej. Madrid")
    apo.add_argument("--country", help="país, p.ej. Spain (o España)")
    # 25 es apollo.PER_PAGE, repetido aquí a propósito: apollo.py se importa
    # dentro de cmd_apollo_search para que los demás comandos no carguen nada
    # de Apollo, y montar el parser no debería deshacer eso.
    apo.add_argument("--num", type=int, default=25,
                     help="organizaciones a revisar")
    apo.add_argument("--industry", choices=categorise.CATEGORY_NAMES,
                     help="sector, con la misma lista que usa `group`")
    apo.add_argument("--titles",
                     help="cargos separados por comas; busca también organizaciones "
                          "que emplean a alguien con ese cargo (no guarda datos de personas)")
    apo.add_argument("--limit", type=int,
                     help="tope de webs a visitar buscando el buzón")
    apo.add_argument("--yes", action="store_true",
                     help="no preguntar antes de escribir en la base")
    apo.set_defaults(func=cmd_apollo_search)

    ape = sub.add_parser("apollo-enrich",
                         help="completar sector y tamaño con Apollo (funciona en plan gratuito)")
    ape.add_argument("--limit", type=int, default=25,
                     help="cuántos prospectos como mucho (1 crédito cada uno)")
    ape.add_argument("--all", action="store_true",
                     help="rehacer también los que ya tienen sector")
    ape.add_argument("--yes", action="store_true", help="no preguntar antes de gastar créditos")
    ape.set_defaults(func=cmd_apollo_enrich)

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

    rep = sub.add_parser(
        "replies",
        help="marcar como 'No reply' a los que llevan días en silencio "
             "(las respuestas entran solas por el webhook de Mailgun)")
    # --mark-seen y --mark-stale eran del sondeo IMAP: uno marcaba los mensajes
    # como leídos y el otro pedía además esta revisión, que ahora es lo único
    # que hace el comando. Se aceptan y se ignoran para no romper el cron de
    # quien ya los tuviera puestos.
    rep.add_argument("--mark-seen", action="store_true", help=argparse.SUPPRESS)
    rep.add_argument("--mark-stale", action="store_true", help=argparse.SUPPRESS)
    rep.add_argument("--days", type=int, default=21)
    rep.set_defaults(func=cmd_replies)

    wh = sub.add_parser("webhook",
                        help="recibir respuestas, entregas y rebotes por HTTP")
    wh.add_argument("--port", type=int, default=WEBHOOK_PORT)
    wh.add_argument("--host", default="0.0.0.0")
    wh.set_defaults(func=cmd_webhook)

    rst = sub.add_parser(
        "reset-data",
        help="vaciar la base (prospectos, envios, listas, estadisticas) para "
             "empezar en produccion sin datos de prueba")
    rst.add_argument("--yes", action="store_true",
                     help="no preguntar por confirmacion")
    rst.add_argument("--include-suppression", action="store_true",
                     help="borrar TAMBIEN la lista de bajas (solo en pruebas)")
    rst.set_defaults(func=cmd_reset_data)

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
