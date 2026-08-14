#!/usr/bin/env python3
"""
app.py — simple web dashboard for the Civis Causa outreach system.

This wraps the existing command-line tool (main.py and friends) in a
point-and-click interface so a non-technical person can run the whole
workflow: import organisations -> preview an email ->
send -> follow up -> check replies -> sync to Notion.

Run it with:
    streamlit run app.py
"""
import contextlib
import io
from datetime import datetime, timedelta
from urllib.parse import urlparse

import pandas as pd
import streamlit as st

# set_page_config tiene que ser la PRIMERA orden de Streamlit que se ejecuta.
# Basta con que cualquier import de más abajo toque Streamlit por su cuenta
# para que deje de serlo y la página entera reviente con un error que no señala
# al culpable. Va aquí arriba, antes de importar nada del proyecto, para que
# eso no pueda volver a pasar.
st.set_page_config(page_title="Civis Causa — Outreach Dashboard", layout="wide")

import categorise
import geo
import storage
import sources
import score as scoring
from config import (
    DATA_DIR, MAX_EMAILS_PER_DAY, MIN_SECONDS_BETWEEN_EMAILS,
    FOLLOWUP_DAYS, MAX_FOLLOWUPS, OPENAI_API_KEY, SMTP_HOST, SMTP_USER,
    SMTP_PASS, IMAP_HOST, IMAP_USER, IMAP_PASS, NOTION_TOKEN,
    NOTION_OUTREACH_DB_ID, ORG_NAME, GOOGLE_SEARCH_API_KEY, GOOGLE_SEARCH_CX,
    BRAVE_SEARCH_API_KEY, DEMO_MODE,
)

storage.init_db()

# En la demo la base de datos del host es efímera (Streamlit Cloud la borra al
# reiniciar), así que si está vacía se rellena con los datos de muestra. Sin
# esto la demo aparece en blanco después de cada reinicio.
if DEMO_MODE:
    import demo
    demo.seed_if_empty()


# ── small helpers ─────────────────────────────────────────────────────────

def run_captured(fn, *args, **kwargs):
    """Run a function that prints progress, and capture that log text."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        result = fn(*args, **kwargs)
    return result, buf.getvalue()


def show_log(log_text: str, label: str = "Details / activity log"):
    if log_text.strip():
        with st.expander(label):
            st.code(log_text, language=None)


def prospects_df(rows) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    cols = ["organisation", "email", "category", "city", "country", "status",
            "stage", "sector", "last_contacted", "replied_at", "source_name"]
    cols = [c for c in cols if c in df.columns]
    df = df[cols].rename(columns={
        "organisation": "Organisation", "email": "Email", "status": "Status",
        "stage": "Stage", "category": "Type of work",
        "city": "City", "country": "Country",
        "sector": "Sector", "location": "Location",
        "last_contacted": "Last contacted", "replied_at": "Replied",
        "source_name": "Source",
    })
    return df


def config_ok(*values) -> bool:
    return all(bool(v) for v in values)


PAGES = [
    "Dashboard",
    "1. Import organisations",
    "Search for organisations",
    "Scrape websites for emails",
    "2. Preview an email",
    "3. Send first-contact emails",
    "4. Send follow-ups",
    "5. Check for replies",
    "6. Unsubscribe someone",
    "7. Sync to Notion",
]

st.sidebar.title(ORG_NAME)
st.sidebar.caption("Outreach dashboard")
page = st.sidebar.radio("Go to", PAGES, label_visibility="collapsed")

if DEMO_MODE:
    st.sidebar.success(
        "**Demo mode**\n\nNo email can be sent from here — the real-send path is "
        "disabled in code, not just hidden. Explore freely."
    )

st.sidebar.markdown("---")
s = storage.stats()
st.sidebar.metric("Total organisations", s.get("prospectos_total", 0))
st.sidebar.metric("Sent today", f"{s.get('envios_hoy', 0)} / {MAX_EMAILS_PER_DAY}")


# ── Dashboard ────────────────────────────────────────────────────────────

if page == "Dashboard":
    st.title("Dashboard")

    s = storage.stats()
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Total", s.get("prospectos_total", 0))
    c2.metric("Not contacted yet", s.get("sin_contactar", 0))
    c3.metric("Contacted", s.get("contactados", 0))
    c4.metric("Replied", s.get("respondieron", 0))
    c5.metric("Unsubscribed", s.get("bajas", 0))

    st.markdown("### All organisations")

    colf1, colf2, colf3, colf4 = st.columns(4)
    status_filter = colf1.selectbox("Status", ["(all)", "New", "Contacted", "Following up",
                                                 "Replied", "No reply", "Unsubscribed"])
    country_filter = colf2.selectbox("Country", ["(all)"] + storage.distinct_values("country"))
    city_filter = colf3.selectbox("City", ["(all)"] + storage.distinct_values("city"))
    category_filter = colf4.selectbox("Type of work", ["(all)"] + storage.distinct_values("category"))

    def chosen(value):
        return None if value == "(all)" else value

    rows = storage.get_prospects(
        status=chosen(status_filter),
        country=chosen(country_filter),
        city=chosen(city_filter),
        category=chosen(category_filter),
    )
    search = st.text_input("Search by name or email")
    df = prospects_df(rows)
    if search and not df.empty:
        mask = df["Organisation"].str.contains(search, case=False, na=False) | \
               df["Email"].str.contains(search, case=False, na=False)
        df = df[mask]
    st.dataframe(df, use_container_width=True, hide_index=True)
    st.caption(f"Showing {len(df)} of {s.get('prospectos_total', 0)} organisations.")
    if not df.empty:
        st.download_button("Download this table as CSV", df.to_csv(index=False),
                            file_name="organisations.csv", mime="text/csv")

    # ── Agrupación por tipo de actividad ─────────────────────────────────
    st.markdown("### By type of work")
    untagged = [p for p in storage.get_prospects() if not p.get("category")]
    if untagged:
        st.info(f"**{len(untagged)}** organisations haven't been grouped by type of work yet.")
        if st.button(f"Group these {len(untagged)} by type of work", type="primary"):
            with st.spinner("Asking the AI to group them…"):
                tagged, log = run_captured(categorise.categorise, untagged)
            for p in tagged:
                storage.update_prospect(p["id"], category=p.get("category", ""))
            st.success(f"Grouped {len(tagged)} organisations.")
            show_log(log, "Grouping log")
            st.rerun()

    counts = {}
    for p in storage.get_prospects():
        counts[p.get("category") or "— not grouped —"] = \
            counts.get(p.get("category") or "— not grouped —", 0) + 1
    if counts:
        breakdown = pd.DataFrame(
            sorted(counts.items(), key=lambda kv: -kv[1]),
            columns=["Type of work", "Organisations"],
        )
        st.dataframe(breakdown, use_container_width=True, hide_index=True)


# ── 1. Import ────────────────────────────────────────────────────────────

elif page == "1. Import organisations":
    st.title("1. Import organisations")

    with st.expander("What columns does the CSV need?"):
        st.write(
            "`organisation, website, sector, city, country, email`  — only "
            "`organisation` is required. You can use a single `location` column "
            "instead of `city`/`country` and it will be split automatically."
        )
        template = (
            "organisation,website,sector,city,country,email\n"
            "Fundación Ejemplo,https://ejemplo.org,Fundación jurídica,Madrid,Spain,info@ejemplo.org\n"
        )
        st.download_button("Download a template CSV", template,
                            file_name="template.csv", mime="text/csv")

    upload = st.file_uploader("CSV file", type=["csv"])

    if upload is not None:
        temp_path = DATA_DIR / f"_upload_{datetime.utcnow():%Y%m%d%H%M%S}.csv"
        temp_path.write_bytes(upload.getvalue())
        records, log = run_captured(sources.from_csv, temp_path)
        show_log(log)

        with_email = [r for r in records if r.get("email")]
        without_email = [r for r in records if not r.get("email") and r.get("website")]
        st.info(
            f"Found **{len(records)}** organisations in the file: "
            f"**{len(with_email)}** already have an email, "
            f"**{len(without_email)}** don't (but have a website)."
        )

        find_emails = False
        limit = 0
        if without_email:
            find_emails = st.checkbox(
                f"Try to find a contact email automatically for the {len(without_email)} "
                "organisations that don't have one"
            )
            if find_emails:
                limit = st.number_input(
                    "Maximum number of websites to check right now",
                    min_value=1, max_value=len(without_email),
                    value=min(20, len(without_email)),
                )

        if st.button("Import into the system", type="primary"):
            all_records = list(with_email)
            if find_emails and without_email:
                with st.spinner("Visiting websites to look for a contact email…"):
                    enriched, log = run_captured(
                        sources.enrich_with_emails, without_email, limit=int(limit))
                show_log(log, "Email search log")
                all_records += enriched

            if all_records:
                with st.spinner("Grouping them by type of work…"):
                    _, log = run_captured(categorise.categorise, all_records)
                show_log(log, "Grouping log")

            added = 0
            for r in all_records:
                r.update(scoring.assess_prospect(r))
                if storage.add_prospect(r):
                    added += 1
            skipped = len(all_records) - added
            st.success(f"Added {added} new organisations to the system.")
            if skipped:
                st.caption(f"{skipped} were skipped (already in the system, no email, or unsubscribed).")
            temp_path.unlink(missing_ok=True)


# ── Search for organisations ─────────────────────────────────────────────

elif page == "Search for organisations":
    st.title("Search for organisations")

    use_brave = config_ok(BRAVE_SEARCH_API_KEY)
    use_google = config_ok(GOOGLE_SEARCH_API_KEY, GOOGLE_SEARCH_CX)

    if not use_brave and not use_google:
        st.warning(
            "Search isn't configured yet — add BRAVE_SEARCH_API_KEY (or the Google "
            "Search keys) to the .env file to turn this on."
        )
    else:
        what = st.text_input(
            "What kind of organisation are you looking for?",
            placeholder="e.g. despachos de abogados, fundaciones culturales",
        )
        col1, col2, col3 = st.columns([2, 2, 1])
        city = col1.text_input("City (optional)", placeholder="e.g. Barcelona")
        country = col2.selectbox("Country (optional)", ["(any)"] + geo.COUNTRY_NAMES,
                                  index=geo.COUNTRY_NAMES.index("Spain") + 1)
        num = col3.number_input("Results", min_value=1, max_value=10, value=10)

        country = "" if country == "(any)" else country
        # Sin el "qué" la consulta sería solo la ubicación, que no busca nada:
        # mejor no enseñar una vista previa que promete algo que no va a pasar.
        if what.strip():
            st.caption(f"Will search for: **{sources.build_query(what, city, country)}**"
                       + (f" — limited to {country}" if country else ""))

        if st.button("Search", type="primary", disabled=not what.strip()):
            with st.spinner("Searching…"):
                candidates, log = run_captured(
                    sources.search_organisations, what, city, country, int(num))
            show_log(log, "Search log")

            if not candidates:
                st.warning("No results — or search isn't set up correctly. Check the log above.")
            else:
                from discover import find_contact_email
                progress = st.progress(0.0)
                status_area = st.empty()
                for i, c in enumerate(candidates):
                    status_area.write(f"Checking {c['website']} …")
                    found, elog = run_captured(find_contact_email, c["website"])
                    c["email"] = found["email"] if found else ""
                    c["source_url"] = found["found_on"] if found else c["website"]
                    progress.progress((i + 1) / len(candidates))

                # Solo se agrupan las que tienen buzón: son las únicas que
                # pueden entrar al sistema, y así no se gasta modelo de más.
                keepers = [c for c in candidates if c["email"]]
                if keepers:
                    status_area.write("Grouping them by type of work…")
                    run_captured(categorise.categorise, keepers)
                status_area.empty()
                st.session_state["search_records"] = candidates

    if "search_records" in st.session_state:
        records = st.session_state["search_records"]
        st.dataframe(pd.DataFrame([{
            "Organisation (guess)": r["organisation"],
            "Type of work": r.get("category", ""),
            "Website": r["website"],
            "City": r.get("city", ""),
            "Country": r.get("country", ""),
            "Email found": r["email"] or "— none —",
            "Found on page": r["source_url"],
        } for r in records]), use_container_width=True, hide_index=True)
        found_count = len([r for r in records if r["email"]])
        st.caption(f"{found_count} of {len(records)} websites had a general contact email.")

        if found_count and st.button("Add the ones found to the system", type="primary", key="search_add"):
            added = 0
            for rec in records:
                if not rec["email"]:
                    continue
                rec["organisation"] = rec["organisation"] or rec["website"]
                rec.update(scoring.assess_prospect(rec))
                if storage.add_prospect(rec):
                    added += 1
            st.success(f"Added {added} organisations to the system.")
            del st.session_state["search_records"]


# ── Scrape websites for emails ──────────────────────────────────────────

elif page == "Scrape websites for emails":
    st.title("Scrape websites for emails")

    urls_text = st.text_area(
        "Websites (one per line)",
        placeholder="https://www.caritas.es\nhttps://example.org",
        height=180,
    )
    col1, col2, col3 = st.columns([2, 2, 1])
    scrape_city = col1.text_input("City these are in (optional)", key="scrape_city")
    scrape_country = col2.selectbox("Country (optional)", ["(any)"] + geo.COUNTRY_NAMES,
                                     index=geo.COUNTRY_NAMES.index("Spain") + 1,
                                     key="scrape_country")
    max_n = col3.number_input("How many", min_value=1, max_value=10, value=10)
    scrape_country = "" if scrape_country == "(any)" else scrape_country

    if st.button("Scrape", type="primary"):
        urls = [u.strip() for u in urls_text.splitlines() if u.strip()][:int(max_n)]
        if not urls:
            st.warning("Paste at least one website first.")
        else:
            from discover import find_contact_email
            records = []
            progress = st.progress(0.0)
            status_area = st.empty()
            for i, url in enumerate(urls):
                status_area.write(f"Checking {url} …")
                found, log = run_captured(find_contact_email, url)
                site = url if url.startswith("http") else "https://" + url
                domain = urlparse(site).netloc.replace("www.", "")
                records.append({
                    "organisation": domain.split(".")[0].replace("-", " ").title(),
                    "website": url,
                    "email": found["email"] if found else "",
                    "city": scrape_city,
                    "country": scrape_country,
                    "source_name": "Manual website scrape",
                    "source_url": found["found_on"] if found else "",
                })
                progress.progress((i + 1) / len(urls))

            # Solo se agrupan las que tienen buzón: son las únicas que pueden
            # entrar al sistema, y así no se gasta modelo de más.
            keepers = [r for r in records if r["email"]]
            if keepers:
                status_area.write("Grouping them by type of work…")
                run_captured(categorise.categorise, keepers)
            status_area.empty()
            st.session_state["scrape_records"] = records

    if "scrape_records" in st.session_state:
        records = st.session_state["scrape_records"]
        st.dataframe(pd.DataFrame([{
            "Organisation": r["organisation"],
            "Type of work": r.get("category", ""),
            "Website": r["website"],
            "Email found": r["email"] or "— none —",
            "Found on page": r["source_url"],
        } for r in records]), use_container_width=True, hide_index=True)
        found_count = len([r for r in records if r["email"]])
        st.caption(f"{found_count} of {len(records)} websites had a general contact email.")

        if found_count and st.button("Add the ones found to the system", type="primary"):
            added = 0
            for rec in records:
                if not rec["email"]:
                    continue
                rec.update(scoring.assess_prospect(rec))
                if storage.add_prospect(rec):
                    added += 1
            st.success(f"Added {added} organisations to the system.")
            del st.session_state["scrape_records"]


# ── 2. Preview ───────────────────────────────────────────────────────────

elif page == "2. Preview an email":
    st.title("2. Preview an email")

    if not OPENAI_API_KEY:
        st.warning("OPENAI_API_KEY is not configured yet — ask whoever set this project up to "
                   "add it to the `.env` file before this page will work.")
    else:
        rows = storage.get_prospects(stage=0)
        if not rows:
            st.info("No organisations waiting for a first contact. Import some first.")
        else:
            labels = [f"{p['organisation']} ({p['email']})" for p in rows]
            idx = st.selectbox("Organisation", range(len(rows)), format_func=lambda i: labels[i])
            stage = st.selectbox("Which email in the sequence?",
                                  [1, 2, 3], format_func=lambda s: {
                                      1: "1 — First contact",
                                      2: "2 — Follow-up (day 5)",
                                      3: "3 — Final follow-up (day 12)"}[s])
            if st.button("Generate preview", type="primary"):
                from compose import compose_email
                try:
                    with st.spinner("Asking the AI to draft this email…"):
                        email_content = compose_email(rows[idx], stage)
                    st.markdown("---")
                    st.markdown(f"**To:** {rows[idx]['email']}")
                    st.markdown(f"**Subject:** {email_content['subject']}")
                    st.text_area("Body", email_content["body"], height=350)
                except Exception as e:
                    st.error(f"Couldn't generate the email: {e}")


# ── 4. Send first contact ───────────────────────────────────────────────

elif page == "3. Send first-contact emails":
    st.title("3. Send first-contact emails")

    rows_all = storage.get_prospects(stage=0)
    st.write(f"**{len(rows_all)}** organisations are waiting for a first contact.")

    if not rows_all:
        st.info("Nothing to send. Import organisations first.")
    else:
        limit = st.number_input("How many to send this run",
                                 min_value=1, max_value=max(1, len(rows_all)),
                                 value=min(10, len(rows_all)))

        if DEMO_MODE:
            st.info(
                "**Demo mode.** Sending for real is switched off, so nothing can "
                "reach a real organisation. Everything else works exactly as it "
                "does in production: the AI writes each email and you can read "
                "what would have gone out."
            )
            mode = "Simulation (safe, recommended)"
        else:
            mode = st.radio("Mode", ["Simulation (safe, recommended)", "Send for real"], index=0)
        rows = storage.get_prospects(stage=0, limit=int(limit))

        real_send = mode == "Send for real"
        confirmed = True
        if real_send:
            st.error(
                f"This will send **{len(rows)}** real emails from {ORG_NAME}'s mailbox. "
                f"Sending is limited to {MAX_EMAILS_PER_DAY} emails/day with a "
                f"{MIN_SECONDS_BETWEEN_EMAILS}s pause between each, so this may take a while."
            )
            if not config_ok(SMTP_HOST, SMTP_USER, SMTP_PASS):
                st.warning("SMTP is not configured yet — ask whoever set this project up.")
            confirm_box = st.checkbox("I understand this sends real emails to real organisations.")
            confirm_word = st.text_input('Type SEND (in capitals) to enable the button below')
            confirmed = confirm_box and confirm_word.strip() == "SEND"

        if st.button("Run", type="primary", disabled=(real_send and not confirmed)):
            from compose import compose_email
            import send as sender
            with st.spinner("Working…"):
                result, log = run_captured(
                    sender.send_batch, rows, compose_email, dry_run=not real_send)
            st.success(f"Sent: {result['enviados']}  ·  Failed: {result['fallidos']}  ·  Skipped: {result['omitidos']}")
            show_log(log, "Send log")


# ── 5. Follow-ups ────────────────────────────────────────────────────────

elif page == "4. Send follow-ups":
    st.title("4. Send follow-ups")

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

    st.write(f"**{len(due)}** follow-ups are due today.")
    if due:
        st.dataframe(prospects_df(due), use_container_width=True, hide_index=True)

        if DEMO_MODE:
            st.info("**Demo mode.** Sending for real is switched off — follow-ups "
                    "can only be simulated.")
            mode = "Simulation (safe, recommended)"
        else:
            mode = st.radio("Mode", ["Simulation (safe, recommended)", "Send for real"], index=0,
                             key="followup_mode")
        real_send = mode == "Send for real"
        confirmed = True
        if real_send:
            st.error(f"This will send **{len(due)}** real follow-up emails.")
            confirm_box = st.checkbox("I understand this sends real emails to real organisations.",
                                       key="followup_confirm_box")
            confirm_word = st.text_input('Type SEND (in capitals) to enable the button below',
                                          key="followup_confirm_word")
            confirmed = confirm_box and confirm_word.strip() == "SEND"

        if st.button("Run", type="primary", disabled=(real_send and not confirmed),
                      key="followup_run"):
            from compose import compose_email
            import send as sender
            with st.spinner("Working…"):
                result, log = run_captured(
                    sender.send_batch, due[:MAX_EMAILS_PER_DAY], compose_email,
                    dry_run=not real_send)
            st.success(f"Sent: {result['enviados']}  ·  Failed: {result['fallidos']}  ·  Skipped: {result['omitidos']}")
            show_log(log, "Send log")


# ── 6. Replies ───────────────────────────────────────────────────────────

elif page == "5. Check for replies":
    st.title("5. Check for replies")

    if not config_ok(IMAP_HOST, IMAP_USER, IMAP_PASS):
        st.warning("IMAP (inbox access) is not configured yet — ask whoever set this project up.")
    else:
        mark_seen = st.checkbox("Mark checked emails as read", value=False)
        if st.button("Check inbox now", type="primary"):
            import inbox
            with st.spinner("Checking inbox…"):
                summary, log = run_captured(inbox.check_replies, mark_seen=mark_seen)
            if summary:
                c1, c2, c3, c4 = st.columns(4)
                c1.metric("Checked", summary.get("revisados", 0))
                c2.metric("New replies", summary.get("respuestas", 0))
                c3.metric("Unsubscribe requests", summary.get("bajas", 0))
                c4.metric("Unrecognised senders", summary.get("no_reconocidos", 0))
            show_log(log)

        st.markdown("---")
        days = st.number_input("Days of silence before marking 'No reply'", min_value=1, value=21)
        if st.button("Mark stale contacts as 'No reply'"):
            import inbox
            changed, log = run_captured(inbox.mark_no_reply, days=int(days))
            st.success(f"{changed} contacts updated.")
            show_log(log)


# ── 7. Unsubscribe ───────────────────────────────────────────────────────

elif page == "6. Unsubscribe someone":
    st.title("6. Unsubscribe someone")

    with st.form("unsub_form"):
        email = st.text_input("Email address")
        reason = st.text_input("Reason", value="requested by phone/other channel")
        submitted = st.form_submit_button("Unsubscribe this email", type="primary")
        if submitted:
            if not email or "@" not in email:
                st.error("Enter a valid email address.")
            else:
                storage.suppress(email, reason)
                st.success(f"{email} will never receive another email from this system.")

    with st.expander("View everyone currently unsubscribed"):
        with storage.get_db() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT email, reason, added_at FROM suppression ORDER BY added_at DESC")]
        if rows:
            st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
        else:
            st.caption("Nobody has unsubscribed yet.")


# ── 8. Notion ────────────────────────────────────────────────────────────

elif page == "7. Sync to Notion":
    st.title("7. Sync to Notion")

    if not NOTION_TOKEN:
        st.warning("NOTION_TOKEN is not configured yet — ask whoever set this project up.")
    else:
        if not NOTION_OUTREACH_DB_ID:
            parent = st.text_input("Notion parent page ID")
            if st.button("Create the tracking database", type="primary", disabled=not parent):
                import notion_outreach
                db_id, log = run_captured(notion_outreach.create_outreach_database, parent)
                show_log(log)
                if db_id:
                    st.success(
                        f"Database created. Add this line to the project's .env file: "
                        f"NOTION_OUTREACH_DB_ID={db_id}"
                    )
                else:
                    st.error("Couldn't create the database — see the log above.")
        else:
            st.write("Tracking database is configured.")
            limit = st.number_input("Limit (optional, leave as 0 for everyone)",
                                     min_value=0, value=0)
            if st.button("Sync now", type="primary"):
                import notion_outreach
                with st.spinner("Syncing with Notion…"):
                    result, log = run_captured(
                        notion_outreach.sync, limit=int(limit) or None)
                if result:
                    c1, c2, c3 = st.columns(3)
                    c1.metric("Created", result.get("creados", 0))
                    c2.metric("Updated", result.get("actualizados", 0))
                    c3.metric("Failed", result.get("fallidos", 0))
                show_log(log)
