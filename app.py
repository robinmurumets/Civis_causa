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
import time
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

# Puerta de entrada. Va aquí a propósito: después de set_page_config (que
# tiene que ser la primera orden de Streamlit) y antes de importar nada del
# proyecto, de tocar la base de datos o de dibujar la barra lateral. Si quien
# visita no ha iniciado sesión, require_login() dibuja el formulario y llama a
# st.stop(), así que ni una línea de lo que viene debajo llega a ejecutarse.
import auth
auth.require_login()

import categorise
import geo
import storage
import sources
import score as scoring
from config import (
    DATA_DIR, MAX_EMAILS_PER_DAY, MIN_SECONDS_BETWEEN_EMAILS,
    FOLLOWUP_DAYS, MAX_FOLLOWUPS, OPENAI_API_KEY, SMTP_HOST, SMTP_USER,
    SMTP_PASS, MAILGUN_API_KEY, MAILGUN_DOMAIN,
    MAILGUN_WEBHOOK_SIGNING_KEY, NOTION_TOKEN,
    NOTION_OUTREACH_DB_ID, ORG_NAME, GOOGLE_SEARCH_API_KEY, GOOGLE_SEARCH_CX,
    BRAVE_SEARCH_API_KEY, DEMO_MODE, DEMO_SEED,
)

storage.init_db()

# Los datos de muestra sólo se cargan si alguien lo pide con DEMO_SEED=true.
#
# Hacen falta para la demo publicada, donde el disco es efímero y la base
# desaparece en cada reinicio. Pero antes bastaba DEMO_MODE para dispararlo, y
# eso significaba que una instalación de verdad podía llenarse sola de
# organizaciones inventadas — incluso justo después de vaciarla, porque la
# siembra se activa precisamente cuando la base está vacía. Ahora hay que
# pedirlo, y ninguna instalación normal lo pide.
if DEMO_SEED:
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
    full = pd.DataFrame(rows)
    cols = ["organisation", "email", "category", "target_role", "city", "country",
            "status", "stage", "sector", "last_contacted", "replied_at", "source_name"]
    cols = [c for c in cols if c in full.columns]
    df = full[cols].copy()
    if "status" in df.columns:
        # Los que no tienen contacto llevan bandera: es lo que distingue de un
        # vistazo al que espera un correo del que espera a una persona.
        # El propio texto del estado ya dice lo que pasa ("Manual follow-up
        # required"): no hace falta además un símbolo delante.
        manual = df["status"].astype(str) == storage.STATUS_MANUAL
    if "email" in df.columns:
        df["email"] = df["email"].fillna("").replace("", "— no contact found —")
    if "target_role" in df.columns:
        df["target_role"] = df["target_role"].fillna("").replace("", "—")
    if "organisation" in df.columns and "name_needs_review" in full.columns:
        # El nombre puede venir del título de una página agregadora en vez
        # de la organización — ver sources.clean_organisation_name. Se avisa
        # en vez de dejarlo pasar como si fuera un dato fiable.
        needs_review = full["name_needs_review"].fillna(0).astype(bool)
        df.loc[needs_review, "organisation"] = (
            "[unverified] " + df.loc[needs_review, "organisation"].astype(str)
        )
    df = df.rename(columns={
        "organisation": "Organisation", "email": "Email", "status": "Status",
        "stage": "Stage", "category": "Type of work", "target_role": "Role sought",
        "city": "City", "country": "Country",
        "sector": "Sector", "location": "Location",
        "last_contacted": "Last contacted", "replied_at": "Replied",
        "source_name": "Source",
    })
    return df


def config_ok(*values) -> bool:
    return all(bool(v) for v in values)


# Organizaciones de ejemplo para la vista previa de la guía de estilo.
#
# Viven en memoria y NUNCA se guardan: existen para poder ver un correo cuando
# la base está vacía —que es justo el caso de una instalación recién puesta en
# producción— sin volver a meter datos inventados en la base, que es lo que se
# acaba de limpiar. Los dominios son example.* (RFC 2606: no existen ni pueden
# existir), así que aunque alguien copiara uno a mano no habría a quién escribir.
#
# Son dos y no uno a propósito: el primero tiene un buzón nominal y recibe la
# carta de presentación; el segundo solo tiene un buzón genérico y entra por la
# vía de derivación (contact_stage), que usa otro prompt. Con los dos se ve de
# un vistazo si un cambio de tono afecta a las dos clases de correo.
SAMPLE_PROSPECTS = [
    {
        "id": 0,
        "organisation": "Example Foundation for Civic Law",
        "email": "reyes.marin@example.org",
        "website": "https://example.org",
        "sector": "Fundación jurídica con programa de acción social",
        "category": "Nonprofit",
        "location": "Madrid, España",
        "target_role": "Strategic Collaborators",
        "relevance_note": ("Financia clínicas jurídicas universitarias y ha "
                           "publicado sobre acceso a la justicia, que es "
                           "exactamente el área en la que trabajamos."),
        "contact_stage": None,
    },
    {
        "id": 0,
        "organisation": "Example Editorial Cultural",
        "email": "info@example.net",
        "website": "https://example.net",
        "sector": "Editorial y difusión cultural",
        "category": "Media",
        "location": "Valencia, España",
        "target_role": "Public Relations",
        "relevance_note": ("Publica una colección sobre derechos civiles y "
                           "coordina un festival de divulgación jurídica."),
        "contact_stage": "generic_outreach",
    },
]


PAGES = [
    "Dashboard",
    "Find Organisations",
    "Outreach",
    "Manage Contacts",
    "Email Lists",
    "Email Activity",
    "Extraction Stats",
    "Settings",
]

st.sidebar.title(ORG_NAME)
st.sidebar.caption("Outreach dashboard")
page = st.sidebar.radio("Go to", PAGES, label_visibility="collapsed")

if DEMO_MODE:
    st.sidebar.info(
        "**Demo mode.** No email can be sent from here — the real-send path is "
        "disabled in code, not just hidden."
    )

st.sidebar.markdown("---")
s = storage.stats()
st.sidebar.metric("Total organisations", s.get("prospectos_total", 0))
st.sidebar.metric("Sent today", f"{s.get('envios_hoy', 0)} / {MAX_EMAILS_PER_DAY}")

auth.sidebar_logout()


# ── Dashboard ────────────────────────────────────────────────────────────

if page == "Dashboard":
    st.title("Dashboard")

    s = storage.stats()
    c1, c2, c3, c4, c5, c6 = st.columns(6)
    c1.metric("Total", s.get("prospectos_total", 0))
    c2.metric("Not contacted yet", s.get("sin_contactar", 0))
    c3.metric("Manual follow-up", s.get("pendientes_manual", 0),
              help="Organisations we identified but couldn't find a corporate "
                   "contact for. They are registered and waiting for a person "
                   "to find the contact by hand — nothing is sent to them.")
    c4.metric("Contacted", s.get("contactados", 0))
    c5.metric("Replied", s.get("respondieron", 0))
    c6.metric("Unsubscribed", s.get("bajas", 0))

    pending_manual = s.get("pendientes_manual", 0)
    if pending_manual:
        st.warning(
            f"**{pending_manual}** organisation(s) have no reachable corporate "
            f"contact and need one found by hand. Filter Status by "
            f"*{storage.STATUS_MANUAL}* below."
        )

    st.markdown("### All organisations")

    colf1, colf2, colf3, colf4, colf5, colf6 = st.columns(6)
    status_filter = colf1.selectbox("Status", ["(all)", "New", "Contacted", "Following up",
                                                 "Replied", "No reply", "Unsubscribed",
                                                 storage.STATUS_MANUAL])
    role_filter = colf2.selectbox("Role sought", ["(all)"] + list(storage.TARGET_ROLES))
    country_filter = colf3.selectbox("Country", ["(all)"] + storage.distinct_values("country"))
    city_filter = colf4.selectbox("City", ["(all)"] + storage.distinct_values("city"))
    category_filter = colf5.selectbox("Type of work", ["(all)"] + storage.distinct_values("category"))
    tag_filter = colf6.multiselect("Tags", storage.get_all_tags())

    def chosen(value):
        return None if value == "(all)" else value

    rows = storage.get_prospects(
        status=chosen(status_filter),
        target_role=chosen(role_filter),
        country=chosen(country_filter),
        city=chosen(city_filter),
        category=chosen(category_filter),
    )
    search = st.text_input("Search by name or email")
    if search:
        needle = search.lower()
        rows = [r for r in rows
                if needle in (r.get("organisation") or "").lower()
                or needle in (r.get("email") or "").lower()]
    if tag_filter:
        wanted = set(tag_filter)
        rows = [r for r in rows
                if wanted & {t.strip() for t in (r.get("tags") or "").split(",") if t.strip()}]

    df = prospects_df(rows)
    if not df.empty:
        df.insert(0, "id", [r["id"] for r in rows])
        df.insert(1, "Select", False)
        df["Lists"] = [
            ", ".join(l["name"] for l in storage.get_lists_for_prospect(r["id"])) or "—"
            for r in rows
        ]
        df["Tags"] = [r.get("tags") or "" for r in rows]
        # Por qué quedó pendiente de gestión manual. Vacío para todos los demás
        # — decir "—" en cada fila normal solo añadiría ruido a la tabla.
        df["Why manual"] = [r.get("manual_reason") or "" for r in rows]

    st.caption(f"Showing {len(df)} of {s.get('prospectos_total', 0)} organisations.")
    flagged = sum(1 for r in rows if r.get("name_needs_review"))
    if flagged:
        st.warning(
            f"{flagged} organisation(s) have a name taken from a directory or "
            "search-result title rather than confirmed on their own site. "
            "Marked [unverified] below."
        )
    if not df.empty:
        st.download_button(
            "Download this table as CSV",
            df.drop(columns=["id", "Select"]).to_csv(index=False),
            file_name="organisations.csv", mime="text/csv",
        )

        edited = st.data_editor(
            df,
            use_container_width=True,
            hide_index=True,
            disabled=[c for c in df.columns if c not in ("Select", "Tags")],
            column_config={
                "id": None,
                "Tags": st.column_config.TextColumn("Tags", help="Comma-separated, e.g. \"vip, follow-up\""),
            },
            key="dashboard_editor",
        )

        changed_tags = {
            int(pid): new for pid, new, old in zip(edited["id"], edited["Tags"], df["Tags"])
            if new != old
        }
        if changed_tags:
            for pid, new_tags in changed_tags.items():
                storage.set_tags(pid, new_tags.split(","))
            st.rerun()

        selected_ids = edited.loc[edited["Select"], "id"].tolist()
        lists = storage.get_lists()
        if lists:
            col_a, col_b = st.columns([3, 1])
            list_choice = col_a.selectbox(
                "Add selected organisations to list",
                [l["name"] for l in lists],
                key="dashboard_list_choice",
            )
            if col_b.button("Add to list", disabled=not selected_ids):
                target = next(l for l in lists if l["name"] == list_choice)
                added = 0
                for pid in selected_ids:
                    if storage.add_to_list(target["id"], int(pid)):
                        added += 1
                st.success(f"Added {added} organisation(s) to '{list_choice}'.")
                st.rerun()
        else:
            st.caption("Create a list on the 'Email Lists' page to assign organisations to it.")

        col_c, col_d = st.columns([3, 1])
        confirm_delete = col_c.checkbox(
            "I understand this cannot be undone",
            key="dashboard_confirm_delete",
            disabled=not selected_ids,
        )
        if col_d.button("Delete selected", disabled=not (selected_ids and confirm_delete)):
            for pid in selected_ids:
                storage.delete_prospect(int(pid))
            st.success(f"Deleted {len(selected_ids)} organisation(s).")
            st.rerun()
    else:
        st.dataframe(df, use_container_width=True, hide_index=True)

    # ── Agrupación por tipo de actividad ─────────────────────────────────
    st.markdown("### By type of work")
    untagged = [p for p in storage.get_prospects() if not p.get("category")]
    if untagged:
        st.info(f"**{len(untagged)}** organisations are not grouped by type of work yet.")
        if st.button(f"Group these {len(untagged)} by type of work", type="primary"):
            with st.spinner("Grouping…"):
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


# ── Email Lists ──────────────────────────────────────────────────────────

elif page == "Email Lists":
    st.title("Email Lists")

    with st.form("new_list_form", clear_on_submit=True):
        new_list_name = st.text_input("New list name")
        create_submitted = st.form_submit_button("Create list", type="primary")
        if create_submitted:
            if not new_list_name.strip():
                st.error("Enter a name for the list.")
            elif storage.create_list(new_list_name) is None:
                st.error(f"A list called '{new_list_name}' already exists.")
            else:
                st.success(f"List '{new_list_name}' created.")
                st.rerun()

    st.markdown("### Existing lists")
    lists = storage.get_lists()
    if not lists:
        st.info("No lists yet. Create one above.")
    else:
        st.dataframe(
            pd.DataFrame([{"Name": l["name"], "Members": l["member_count"],
                            "Created": l["created_at"]} for l in lists]),
            use_container_width=True, hide_index=True,
        )

        st.markdown("### View a list")
        selected_name = st.selectbox("List", [l["name"] for l in lists])
        selected_list = next(l for l in lists if l["name"] == selected_name)

        members = storage.get_list_members(selected_list["id"])
        if not members:
            st.caption("This list has no members. Add organisations from the Dashboard.")
        else:
            for m in members:
                col1, col2, col3, col4 = st.columns([3, 3, 2, 1])
                col1.write(m["organisation"])
                col2.write(m["email"])
                col3.write(m.get("category", ""))
                if col4.button("Remove", key=f"remove_{selected_list['id']}_{m['id']}"):
                    storage.remove_from_list(selected_list["id"], m["id"])
                    st.rerun()


# ── Email Activity ───────────────────────────────────────────────────────

elif page == "Email Activity":
    st.title("Email Activity")

    with storage.get_db() as conn:
        sends = [dict(r) for r in conn.execute(
            """SELECT sends.id, sends.sent_at, sends.email, sends.stage,
                      sends.subject, sends.body, sends.status, sends.error,
                      prospects.organisation
               FROM sends
               LEFT JOIN prospects ON prospects.id = sends.prospect_id
               ORDER BY sends.sent_at DESC""")]

    if not sends:
        st.info("No emails sent yet. This fills in after the first send or "
                "follow-up run.")
    else:
        today = datetime.utcnow().date().isoformat()
        week_ago = datetime.utcnow() - timedelta(days=7)

        def _sent_at(r):
            try:
                return datetime.fromisoformat(r["sent_at"])
            except (TypeError, ValueError):
                return None

        sent_ok = [r for r in sends if r["status"] == "sent"]
        sent_today = len([r for r in sent_ok if r["sent_at"].startswith(today)])
        sent_week = len([r for r in sent_ok if (dt := _sent_at(r)) and dt >= week_ago])

        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Sent today", sent_today)
        c2.metric("Sent this week", sent_week)
        c3.metric("Sent all time", len(sent_ok))
        c4.metric("Errors", len(sends) - len(sent_ok))

        st.markdown("### Log")
        status_filter = st.selectbox("Status", ["(all)", "sent", "error"])
        filtered = sends if status_filter == "(all)" else \
            [r for r in sends if r["status"] == status_filter]

        STAGE_LABELS = {1: "First contact", 2: "Follow-up 1", 3: "Follow-up 2"}

        def _truncate(text, n=60):
            text = text or ""
            return text if len(text) <= n else text[:n] + "…"

        table = pd.DataFrame([{
            "Sent at": r["sent_at"],
            "Organisation": r.get("organisation") or "—",
            "Recipient": r["email"],
            "Stage": STAGE_LABELS.get(r["stage"], r["stage"]),
            "Subject": _truncate(r["subject"]),
            "Status": r["status"],
            "Error": _truncate(r.get("error"), 80) or "—",
        } for r in filtered])

        def _highlight_status(row):
            color = "#e6f4ea" if row["Status"] == "sent" else "#fdecea"
            return [f"background-color: {color}"] * len(row)

        st.dataframe(
            table.style.apply(_highlight_status, axis=1),
            use_container_width=True, hide_index=True,
        )
        st.caption(f"Showing {len(filtered)} of {len(sends)} logged sends. "
                   "Click a column header to sort.")

        st.markdown("### View full email")
        options = {
            f"{r['sent_at']} — {r.get('organisation') or r['email']} — "
            f"{_truncate(r['subject'], 40)}": r
            for r in filtered
        }
        if options:
            pick = st.selectbox("Choose a logged send", list(options.keys()))
            chosen = options[pick]
            with st.expander("Full subject & body", expanded=True):
                st.markdown(f"**To:** {chosen['email']}  ·  "
                            f"**Stage:** {STAGE_LABELS.get(chosen['stage'], chosen['stage'])}  ·  "
                            f"**Status:** {chosen['status']}")
                st.markdown(f"**Subject:** {chosen['subject'] or '(no subject)'}")
                st.text_area("Body", chosen.get("body") or "", height=250,
                              disabled=True, key=f"activity_body_{chosen['id']}")
                if chosen.get("error"):
                    st.error(f"Error: {chosen['error']}")


# ── Extraction Stats ─────────────────────────────────────────────────────

elif page == "Extraction Stats":
    st.title("Extraction Stats")

    runs = storage.get_extraction_runs(limit=20)
    if not runs:
        st.info("No runs logged yet. This fills in after a web search, a website "
                "scrape, or a CSV import with automatic email lookup.")
    else:
        SOURCE_LABELS = {"search": "Search", "scrape": "Scrape", "csv_import": "CSV import",
                         "apollo": "Apollo.io"}

        st.markdown("### Most recent run")
        latest = runs[0]
        stages = [
            ("Detected", latest["detected"]),
            ("Websites resolved", latest["websites_resolved"]),
            ("Emails found", latest["emails_found"]),
            ("Emails valid", latest["emails_valid"]),
        ]
        # Rampa ordinal de un solo tono (azul), clara -> oscura según se avanza
        # en el embudo — misma familia de color, nunca identidades distintas.
        LIGHT_STEPS = ["#86b6ef", "#5598e7", "#2a78d6", "#1c5cab"]
        DARK_STEPS = ["#86b6ef", "#6da7ec", "#5598e7", "#3987e5"]
        max_val = stages[0][1] or 1

        rows_html = []
        for i, (label, count) in enumerate(stages):
            width_pct = round(100 * count / max_val, 1) if max_val else 0
            dropoff_html = ""
            if i > 0:
                prev_label, prev_count = stages[i - 1]
                delta = prev_count - count
                drop_pct = round(100 * delta / prev_count, 1) if prev_count else 0
                dropoff_html = (
                    f'<div style="font-size:12px; color:var(--ex-muted); margin:2px 0 8px 2px;">'
                    f'&#8595; {delta:,} ({drop_pct}%) from {prev_label}</div>'
                )
            rows_html.append(f"""
                <div style="margin-bottom:{2 if i > 0 else 6}px;">
                  <div style="display:flex; justify-content:space-between; font-size:13px;
                              color:var(--ex-muted); margin-bottom:3px;">
                    <span>{label}</span>
                    <span>{count:,} ({width_pct}%)</span>
                  </div>
                  <div style="background:var(--ex-track); border-radius:4px; height:20px;">
                    <div style="width:{width_pct}%; height:20px; border-radius:0 4px 4px 0;
                                background:{LIGHT_STEPS[i]};"
                         class="ex-bar-{i}"></div>
                  </div>
                </div>
                {dropoff_html}
            """)

        funnel_html = f"""
        <style>
        .ex-funnel-root {{ --ex-track:#e1e0d9; --ex-muted:#52514e; }}
        @media (prefers-color-scheme: dark) {{
          .ex-funnel-root {{ --ex-track:#2c2c2a; --ex-muted:#c3c2b7; }}
          .ex-bar-0 {{ background:{DARK_STEPS[0]} !important; }}
          .ex-bar-1 {{ background:{DARK_STEPS[1]} !important; }}
          .ex-bar-2 {{ background:{DARK_STEPS[2]} !important; }}
          .ex-bar-3 {{ background:{DARK_STEPS[3]} !important; }}
        }}
        </style>
        <div class="ex-funnel-root" style="font-family:system-ui,-apple-system,'Segoe UI',sans-serif;
                    max-width:640px;">
          {''.join(rows_html)}
        </div>
        """
        # Streamlit renderiza el markdown antes que el HTML: cualquier línea con
        # 4+ espacios de sangría se interpreta como bloque de código y el HTML
        # sale en crudo. Quitamos sangrías y líneas vacías antes de pintarlo.
        funnel_html = "\n".join(
            line.strip() for line in funnel_html.splitlines() if line.strip()
        )
        st.markdown(funnel_html, unsafe_allow_html=True)
        st.caption(
            f"Run on {latest['run_at']} · {SOURCE_LABELS.get(latest['source_type'], latest['source_type'])} "
            f"· “{latest['query_or_filename'] or '—'}” "
            f"· took {latest['duration_seconds']:.1f}s"
        )

        st.markdown("### Recent runs")
        table = pd.DataFrame([{
            "Run at": r["run_at"],
            "Source": SOURCE_LABELS.get(r["source_type"], r["source_type"]),
            "Query / file": r["query_or_filename"] or "—",
            "Detected": r["detected"],
            "Websites resolved": r["websites_resolved"],
            "Emails found": r["emails_found"],
            "Emails valid": r["emails_valid"],
            "Duration (s)": round(r["duration_seconds"] or 0, 1),
        } for r in runs])
        st.dataframe(table, use_container_width=True, hide_index=True)
        st.caption("Click a column header to sort.")


# ── Find Organisations ───────────────────────────────────────────────────

elif page == "Find Organisations":
    st.title("Find Organisations")

    tab_upload, tab_search, tab_missing = st.tabs(
        ["Upload a list", "Search the web", "Find missing emails"])

    with tab_upload:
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
                f"**{len(records)}** organisations in the file: "
                f"**{len(with_email)}** with an email, "
                f"**{len(without_email)}** without one but with a website."
            )

            upload_role = st.selectbox("Role sought", list(storage.TARGET_ROLES),
                                        key="upload_role",
                                        help="Which kind of relationship we're pursuing "
                                             "at these organisations.")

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
                run_started = time.time()
                enrich_stats = {}
                # Se importan TODOS los del fichero, tengan buzón o no: los que
                # no lo tengan entran marcados para gestión manual. Antes se
                # perdían por el camino los que ni traían correo ni web.
                all_records = records
                if find_emails and without_email:
                    with st.spinner("Checking websites for a contact email…"):
                        _, log = run_captured(
                            sources.enrich_with_emails, without_email, limit=int(limit),
                            stats=enrich_stats)
                    show_log(log, "Email search log")

                if all_records:
                    with st.spinner("Grouping by type of work…"):
                        _, log = run_captured(categorise.categorise, all_records)
                    show_log(log, "Grouping log")

                added = added_manual = 0
                for r in all_records:
                    r["target_role"] = upload_role
                    r.update(scoring.assess_prospect(r))
                    if storage.add_prospect(r):
                        added += 1
                        if not r.get("email"):
                            added_manual += 1
                skipped = len(all_records) - added
                st.success(f"Added {added} organisations.")
                if added_manual:
                    st.info(f"{added_manual} have no reachable contact and are "
                            "flagged **Manual follow-up required**.")
                if skipped:
                    st.caption(f"{skipped} were skipped (already in the system, or unsubscribed).")
                temp_path.unlink(missing_ok=True)

                storage.log_extraction_run(
                    source_type="csv_import",
                    query_or_filename=upload.name,
                    detected=len(records),
                    websites_resolved=enrich_stats.get("websites_resolved", 0),
                    emails_found=enrich_stats.get("emails_found", 0),
                    emails_valid=len(with_email) + enrich_stats.get("emails_valid", 0),
                    duration_seconds=time.time() - run_started,
                )

    with tab_search:
        use_brave = config_ok(BRAVE_SEARCH_API_KEY)
        use_google = config_ok(GOOGLE_SEARCH_API_KEY, GOOGLE_SEARCH_CX)

        if not use_brave and not use_google:
            st.warning(
                "Search is not configured. Add BRAVE_SEARCH_API_KEY, or the Google "
                "Search keys, to the .env file."
            )
        else:
            what = st.text_input(
                "What kind of organisation are you looking for?",
                placeholder="e.g. despachos de abogados, fundaciones culturales",
            )
            # Filtro de sector opcional, a mayores del texto libre de arriba:
            # mismas categorías que categorise.py, no una lista inventada
            # aparte — así lo que se elige aquí es comparable con lo que se
            # asigna después de la búsqueda. "Other" queda fuera porque es el
            # cajón de "ninguna de las demás", no un sector que buscar.
            industry_options = ["(any)"] + [c for c in categorise.CATEGORY_NAMES if c != "Other"]
            col_ind, col_role = st.columns(2)
            industry = col_ind.selectbox(
                "Industry (optional)", industry_options,
                help="Biases the search toward this sector from the start, "
                     "on top of the free-text search above.",
            )
            industry = "" if industry == "(any)" else industry

            # Eje distinto del sector: el sector dice a qué se dedican, esto
            # dice qué queremos de ellos. No toca la consulta que se manda al
            # buscador — se guarda en cada ficha y decide el ángulo del correo
            # (ver compose.ROLE_ANGLES).
            target_role = col_role.selectbox(
                "Role sought", list(storage.TARGET_ROLES),
                help="Which kind of relationship we're pursuing at these "
                     "organisations. Saved on every prospect this search adds, "
                     "and it changes the angle of the email that gets written. "
                     "It does not change the search query itself.",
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
                st.caption(f"Will search for: **{sources.build_query(what, city, country, industry)}**"
                           + (f" — limited to {country}" if country else ""))

            # Antes de gastar una búsqueda en vivo (y volver a visitar webs ya
            # visitadas), miramos si ya tenemos algo parecido guardado — evita
            # repetir trabajo de scraping según crece la base de datos.
            if what.strip():
                cached = storage.find_cached_matches(country=country, category=industry or what, limit=20)
                if cached:
                    st.info(f"**{len(cached)}** similar organisations are already in the database.")
                    with st.expander("View them before deciding whether to search again"):
                        st.dataframe(prospects_df(cached), use_container_width=True, hide_index=True)

            if st.button("Search", type="primary", disabled=not what.strip()):
                run_started = time.time()
                with st.spinner("Searching…"):
                    candidates, log = run_captured(
                        sources.search_organisations, what, city, country, int(num), industry)
                show_log(log, "Search log")

                query_label = sources.build_query(what, city, country, industry)
                if not candidates:
                    st.warning("No results. Check the search log above for errors.")
                    storage.log_extraction_run(
                        source_type="search",
                        query_or_filename=query_label,
                        detected=0, duration_seconds=time.time() - run_started,
                    )
                else:
                    from discover import find_contact_email
                    progress = st.progress(0.0)
                    status_area = st.empty()
                    resolved = with_candidates = found_count = 0
                    for i, c in enumerate(candidates):
                        # Una plataforma restringida (LinkedIn, Instagram…) no
                        # se visita: lo prohíben sus condiciones. La
                        # organización se registra igual, marcada para que
                        # alguien la busque por ahí a mano.
                        if sources.is_restricted_platform(c["website"]):
                            status_area.write(f"{c['website']} — restricted platform, "
                                              "registering for manual follow-up")
                            sources.flag_manual_follow_up(c, storage.MANUAL_RESTRICTED)
                            c["source_url"] = c["website"]
                            progress.progress((i + 1) / len(candidates))
                            continue

                        status_area.write(f"Checking {c['website']} …")
                        site_stats = {}
                        found, elog = run_captured(find_contact_email, c["website"], stats=site_stats)
                        c["source_url"] = found["found_on"] if found else c["website"]
                        if found:
                            c["email"] = found["email"]
                            c["email_confidence"] = found.get("email_confidence", "found")
                            found_count += 1
                        else:
                            # Nunca se descarta: se registra y se marca.
                            sources.flag_manual_follow_up(c, storage.MANUAL_NO_EMAIL)
                        if site_stats.get("resolved"):
                            resolved += 1
                        if site_stats.get("emails_found", 0) > 0:
                            with_candidates += 1
                        progress.progress((i + 1) / len(candidates))

                    # Se agrupan TODAS, no solo las que tienen buzón: ahora las
                    # que no lo tienen también entran (marcadas para gestión
                    # manual), y sin tipo de actividad no habría manera de
                    # filtrarlas ni de saber por dónde empezar a repartirlas.
                    if candidates:
                        status_area.write("Grouping them by type of work…")
                        run_captured(categorise.categorise, candidates)
                    status_area.empty()

                    # Un resultado puede colarse aunque no encaje con el sector
                    # buscado (el buscador solo sesga, no filtra). Se marca en
                    # vez de mezclarlo en silencio con el resto.
                    if industry:
                        for c in candidates:
                            c["category_mismatch"] = bool(c.get("category")) and c["category"] != industry

                    st.session_state["search_records"] = candidates
                    st.session_state["search_industry"] = industry
                    st.session_state["search_role"] = target_role

                    storage.log_extraction_run(
                        source_type="search",
                        query_or_filename=query_label,
                        detected=len(candidates),
                        websites_resolved=resolved,
                        emails_found=with_candidates,
                        emails_valid=found_count,
                        duration_seconds=time.time() - run_started,
                    )

        if "search_records" in st.session_state:
            records = st.session_state["search_records"]
            searched_industry = st.session_state.get("search_industry", "")
            st.dataframe(pd.DataFrame([{
                "Organisation (guess)": ("[unverified] " if r.get("name_needs_review") else "") + r["organisation"],
                "Type of work": ("[mismatch] " if r.get("category_mismatch") else "") + (r.get("category") or ""),
                "Website": r["website"],
                "City": r.get("city", ""),
                "Country": r.get("country", ""),
                "Email found": r["email"] or "— none —",
                "Confidence": {"found": "Found on page", "guessed": "Guessed (DNS-confirmed)"}.get(
                    r.get("email_confidence"), "—") if r["email"] else "—",
                "Outcome": "Manual follow-up required" if not r["email"] else "Ready for outreach",
                "Why": r.get("manual_reason", ""),
                "Found on page": r["source_url"],
            } for r in records]), use_container_width=True, hide_index=True)
            found_count = len([r for r in records if r["email"]])
            manual_count = len(records) - found_count
            st.caption(f"{found_count} of {len(records)} websites had a general contact email.")
            if manual_count:
                st.info(
                    f"The other **{manual_count}** will be added flagged "
                    "**Manual follow-up required**: identified, but needing a person "
                    "to find the contact. Nothing is sent to them automatically."
                )
            unreliable = [r for r in records if r.get("name_needs_review")]
            if unreliable:
                st.warning(
                    f"{len(unreliable)} result(s) have a name that does not look like an "
                    "organisation (an article headline, a directory page, a ranking), or a "
                    "mailbox on a different domain. Marked [unverified] above. Check them "
                    "before use."
                )
            mismatches = [r for r in records if r.get("category_mismatch")]
            if searched_industry and mismatches:
                st.warning(
                    f"{len(mismatches)} result(s) were grouped under a type of work other "
                    f"than **{searched_industry}**, the industry searched for. Marked "
                    "[mismatch] above."
                )

            if records and st.button("Add all of these to the system", type="primary", key="search_add"):
                searched_role = st.session_state.get("search_role", "")
                added = added_manual = 0
                for rec in records:
                    rec["organisation"] = rec["organisation"] or rec["website"]
                    rec["target_role"] = searched_role
                    rec.update(scoring.assess_prospect(rec))
                    if storage.add_prospect(rec):
                        added += 1
                        if not rec.get("email"):
                            added_manual += 1
                st.success(
                    f"Added {added} organisations to the system"
                    + (f" — {added_manual} of them flagged for manual follow-up."
                       if added_manual else ".")
                )
                del st.session_state["search_records"]

    with tab_missing:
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
        scrape_role = st.selectbox("Role sought", list(storage.TARGET_ROLES),
                                    key="scrape_role",
                                    help="Which kind of relationship we're pursuing "
                                         "at these organisations.")

        if st.button("Scrape", type="primary"):
            urls = [u.strip() for u in urls_text.splitlines() if u.strip()][:int(max_n)]
            if not urls:
                st.warning("Enter at least one website.")
            else:
                run_started = time.time()
                from discover import find_contact_email
                records = []
                progress = st.progress(0.0)
                status_area = st.empty()
                resolved = with_candidates = found_count = 0
                for i, url in enumerate(urls):
                    site = url if url.startswith("http") else "https://" + url
                    domain = urlparse(site).netloc.replace("www.", "")
                    rec = {
                        "organisation": domain.split(".")[0].replace("-", " ").title(),
                        "website": url,
                        "email": "",
                        "email_confidence": "",
                        "city": scrape_city,
                        "country": scrape_country,
                        "source_name": "Manual website scrape",
                        "source_url": "",
                    }
                    records.append(rec)

                    if sources.is_restricted_platform(url):
                        status_area.write(f"{url} — restricted platform, "
                                          "registering for manual follow-up")
                        sources.flag_manual_follow_up(rec, storage.MANUAL_RESTRICTED)
                        progress.progress((i + 1) / len(urls))
                        continue

                    status_area.write(f"Checking {url} …")
                    site_stats = {}
                    found, log = run_captured(find_contact_email, url, stats=site_stats)
                    if found:
                        rec["email"] = found["email"]
                        rec["email_confidence"] = found.get("email_confidence", "found")
                        rec["source_url"] = found["found_on"]
                        found_count += 1
                    else:
                        sources.flag_manual_follow_up(rec, storage.MANUAL_NO_EMAIL)
                    if site_stats.get("resolved"):
                        resolved += 1
                    if site_stats.get("emails_found", 0) > 0:
                        with_candidates += 1
                    progress.progress((i + 1) / len(urls))

                # Se agrupan todas: las que no tienen buzón también entran en el
                # sistema, marcadas para gestión manual, y sin tipo de actividad
                # no habría por dónde filtrarlas.
                if records:
                    status_area.write("Grouping them by type of work…")
                    run_captured(categorise.categorise, records)
                status_area.empty()
                st.session_state["scrape_records"] = records

                storage.log_extraction_run(
                    source_type="scrape",
                    query_or_filename=f"{len(urls)} pasted websites",
                    detected=len(urls),
                    websites_resolved=resolved,
                    emails_found=with_candidates,
                    emails_valid=found_count,
                    duration_seconds=time.time() - run_started,
                )

        if "scrape_records" in st.session_state:
            records = st.session_state["scrape_records"]
            st.dataframe(pd.DataFrame([{
                "Organisation": r["organisation"],
                "Type of work": r.get("category", ""),
                "Website": r["website"],
                "Email found": r["email"] or "— none —",
                "Confidence": {"found": "Found on page", "guessed": "Guessed (DNS-confirmed)"}.get(
                    r.get("email_confidence"), "—") if r["email"] else "—",
                "Outcome": "Manual follow-up required" if not r["email"] else "Ready for outreach",
                "Why": r.get("manual_reason", ""),
                "Found on page": r["source_url"],
            } for r in records]), use_container_width=True, hide_index=True)
            found_count = len([r for r in records if r["email"]])
            manual_count = len(records) - found_count
            st.caption(f"{found_count} of {len(records)} websites had a general contact email.")
            if manual_count:
                st.info(
                    f"The other **{manual_count}** will be added flagged "
                    "**Manual follow-up required**. Nothing is sent to them "
                    "automatically."
                )

            if records and st.button("Add all of these to the system", type="primary"):
                added = added_manual = 0
                for rec in records:
                    rec["target_role"] = st.session_state.get("scrape_role", "")
                    rec.update(scoring.assess_prospect(rec))
                    if storage.add_prospect(rec):
                        added += 1
                        if not rec.get("email"):
                            added_manual += 1
                st.success(
                    f"Added {added} organisations to the system"
                    + (f" — {added_manual} of them flagged for manual follow-up."
                       if added_manual else ".")
                )
                del st.session_state["scrape_records"]


# ── Outreach ─────────────────────────────────────────────────────────────

elif page == "Outreach":
    st.title("Outreach")

    tab_preview, tab_send, tab_followups = st.tabs(["Preview", "Send new", "Follow-ups"])

    with tab_preview:
        if not OPENAI_API_KEY:
            st.warning("OPENAI_API_KEY is not configured. It must be set in the "
                       "`.env` file before this page works.")
        else:
            rows = storage.get_prospects(stage=0, sendable=True)
            if not rows:
                st.info("No organisations are waiting for a first contact.")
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
                        with st.spinner("Drafting…"):
                            email_content = compose_email(rows[idx], stage)
                        st.markdown("---")
                        st.markdown(f"**To:** {rows[idx]['email']}")
                        st.markdown(f"**Subject:** {email_content['subject']}")
                        st.text_area("Body", email_content["body"], height=350)
                    except Exception as e:
                        st.error(f"Could not draft the email: {e}")

    with tab_send:
        rows_all = storage.get_prospects(stage=0, sendable=True)
        st.write(f"**{len(rows_all)}** organisations are waiting for a first contact.")

        if not rows_all:
            st.info("Nothing to send.")
        else:
            limit = st.number_input("How many to send this run",
                                     min_value=1, max_value=max(1, len(rows_all)),
                                     value=min(10, len(rows_all)))

            if DEMO_MODE:
                st.info(
                    "**Demo mode.** Real sending is switched off. Everything else "
                    "runs as in production: each email is drafted and can be read "
                    "before it would have gone out."
                )
                mode = "Simulation"
            else:
                mode = st.radio("Mode", ["Simulation", "Send for real"], index=0)
            rows = storage.get_prospects(stage=0, limit=int(limit), sendable=True)

            real_send = mode == "Send for real"
            confirmed = True
            if real_send:
                st.error(
                    f"This will send **{len(rows)}** real emails from {ORG_NAME}'s mailbox. "
                    f"Sending is limited to {MAX_EMAILS_PER_DAY} emails/day with a "
                    f"{MIN_SECONDS_BETWEEN_EMAILS}s pause between each, so this may take a while."
                )
                if not config_ok(SMTP_HOST, SMTP_USER, SMTP_PASS):
                    st.warning("SMTP is not configured. Set SMTP_HOST, SMTP_USER and "
                               "SMTP_PASS, or configure Mailgun.")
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

    with tab_followups:
        due = []
        for p in storage.get_prospects():
            stage = int(p.get("stage") or 0)
            if stage == 0 or stage > MAX_FOLLOWUPS or p.get("replied_at"):
                continue
            if p.get("status") in ("Unsubscribed", "Replied", "Bounced"):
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
                st.info("**Demo mode.** Real sending is switched off. Follow-ups can "
                        "only be simulated.")
                mode = "Simulation"
            else:
                mode = st.radio("Mode", ["Simulation", "Send for real"], index=0,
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


# ── Manage Contacts ──────────────────────────────────────────────────────

elif page == "Manage Contacts":
    st.title("Manage Contacts")

    tab_replies, tab_unsub, tab_notion = st.tabs(
        ["Replies", "Unsubscribe", "Sync to Notion"])

    with tab_replies:
        # Ya no hay botón de "revisar el buzón": las respuestas entran solas
        # por el webhook de Mailgun (webhook_handler.py, /mailgun/inbound) en
        # cuanto alguien contesta, en vez de esperar a que alguien pulse aquí.
        # Lo que queda en esta pestaña es lo que sigue necesitando un empujón:
        # el silencio, que por definición no avisa de nada.
        st.markdown(
            "Replies arrive automatically. When someone answers, Mailgun forwards "
            "the message to the webhook and the contact is updated immediately, "
            "unsubscribe requests included."
        )

        if not config_ok(MAILGUN_API_KEY, MAILGUN_DOMAIN):
            st.warning("Mailgun is not configured. Set MAILGUN_API_KEY and "
                       "MAILGUN_DOMAIN.")
        elif not config_ok(MAILGUN_WEBHOOK_SIGNING_KEY):
            st.error(
                "MAILGUN_WEBHOOK_SIGNING_KEY is missing, so every incoming reply "
                "is rejected unverified, including unsubscribe requests that must "
                "be acted on without delay under GDPR Art. 21. Set it before going "
                "live."
            )
        else:
            st.caption(f"Receiving replies for **{MAILGUN_DOMAIN}**. Requires the "
                       f"webhook server running and reachable, and an inbound route "
                       f"configured in the Mailgun dashboard. See the README.")

        st.markdown("---")
        st.markdown("**Silent contacts**")
        st.caption("Silence generates no notification, so this check is manual.")
        days = st.number_input("Days of silence before marking 'No reply'", min_value=1, value=21)
        if st.button("Mark stale contacts as 'No reply'"):
            import inbox
            changed, log = run_captured(inbox.mark_no_reply, days=int(days))
            st.success(f"{changed} contacts updated.")
            show_log(log)

    with tab_unsub:
        with st.form("unsub_form"):
            email = st.text_input("Email address")
            reason = st.text_input("Reason", value="requested by phone/other channel")
            submitted = st.form_submit_button("Unsubscribe this email", type="primary")
            if submitted:
                if not email or "@" not in email:
                    st.error("Enter a valid email address.")
                else:
                    storage.suppress(email, reason)
                    st.success(f"{email} added to the suppression list. It will not "
                               f"be contacted again.")

        with st.expander("View everyone currently unsubscribed"):
            with storage.get_db() as conn:
                rows = [dict(r) for r in conn.execute(
                    "SELECT email, reason, added_at FROM suppression ORDER BY added_at DESC")]
            if rows:
                st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
            else:
                st.caption("No unsubscribes recorded.")

    with tab_notion:
        if not NOTION_TOKEN:
            st.warning("NOTION_TOKEN is not configured.")
        else:
            if not NOTION_OUTREACH_DB_ID:
                parent = st.text_input("Notion parent page ID")
                if st.button("Create the tracking database", type="primary", disabled=not parent):
                    import notion_outreach
                    db_id, log = run_captured(notion_outreach.create_outreach_database, parent)
                    show_log(log)
                    if db_id:
                        st.success(
                            f"Database created. Add this line to the .env file: "
                            f"NOTION_OUTREACH_DB_ID={db_id}"
                        )
                    else:
                        st.error("Could not create the database. See the log above.")
            else:
                st.write("Tracking database is configured.")
                limit = st.number_input("Limit (optional, leave as 0 for everyone)",
                                         min_value=0, value=0)
                if st.button("Sync now", type="primary"):
                    import notion_outreach
                    with st.spinner("Syncing…"):
                        result, log = run_captured(
                            notion_outreach.sync, limit=int(limit) or None)
                    if result:
                        c1, c2, c3 = st.columns(3)
                        c1.metric("Created", result.get("creados", 0))
                        c2.metric("Updated", result.get("actualizados", 0))
                        c3.metric("Failed", result.get("fallidos", 0))
                    show_log(log)


# ── Settings ─────────────────────────────────────────────────────────────

elif page == "Settings":
    st.title("Settings")

    import compose

    st.markdown("### Email Style Guide")
    st.caption(
        "This guidance is used when generating outreach emails. "
        "Changes apply immediately."
    )

    saved = storage.get_setting(storage.SETTING_EMAIL_STYLE_GUIDE,
                                compose.DEFAULT_EMAIL_STYLE_GUIDE)
    last_saved = storage.setting_updated_at(storage.SETTING_EMAIL_STYLE_GUIDE)
    if last_saved:
        st.caption(f"Edited. Last saved {last_saved}.")
    else:
        st.caption("Currently using the built-in default.")

    # La clave del cuadro lleva un número que se sube al guardar o al restaurar.
    # Streamlit recuerda lo escrito por clave, así que con una clave fija el
    # cuadro seguiría enseñando el texto viejo después de "Restore default":
    # cambiándola, el cuadro es otro y se rellena otra vez desde la base.
    guide_version = st.session_state.get("style_guide_version", 0)
    guide_text = st.text_area(
        "Style guide",
        value=saved,
        height=460,
        key=f"style_guide_text_{guide_version}",
        label_visibility="collapsed",
    )

    col_save, col_reset, _ = st.columns([1, 1, 3])
    if col_save.button("Save", type="primary"):
        if not guide_text.strip():
            st.error("The style guide cannot be empty. Use Restore default to go "
                     "back to the built-in text.")
        else:
            storage.set_setting(storage.SETTING_EMAIL_STYLE_GUIDE, guide_text)
            st.session_state["style_guide_version"] = guide_version + 1
            st.success("Style guide saved. It applies to the next email generated.")
            st.rerun()

    if col_reset.button("Restore default"):
        # Se borra el ajuste en vez de reescribirlo con una copia del texto:
        # así vuelve a mandar el de compose.py y no queda una copia congelada
        # que se quedaría vieja si mañana cambia el texto de fábrica.
        storage.clear_setting(storage.SETTING_EMAIL_STYLE_GUIDE)
        st.session_state["style_guide_version"] = guide_version + 1
        st.success("Restored the built-in default.")
        st.rerun()

    with st.expander("What this can and cannot change"):
        st.markdown(
            "This guide controls **tone, length, opening lines, what to avoid "
            "and example phrasing**. It is added to the instructions the model "
            "receives every time an email is written.\n\n"
            "It cannot change the parts that must not vary: the legal footer, "
            "the unsubscribe line and the List-Unsubscribe headers are added in "
            "code after the model has finished, and the rules against inventing "
            "facts or promising tax benefits sit above this guide and take "
            "precedence over it. The four roles under *Role sought* are also "
            "unaffected — this guidance applies on top of whichever role a "
            "prospect has."
        )

    st.markdown("---")
    st.markdown("### Preview")
    st.caption("Generates real emails with the text in the box above, saved or "
               "not, so an edit can be checked before keeping it.")

    if not OPENAI_API_KEY:
        st.warning("OPENAI_API_KEY is not configured, so no preview can be "
                   "generated. The style guide can still be edited and saved.")
    else:
        real_rows = storage.get_prospects(limit=25)
        options = {f"{p['organisation']} ({p['email']})": p
                   for p in real_rows if p.get("email")}
        for sample in SAMPLE_PROSPECTS:
            options[f"{sample['organisation']} — example, not in the database"] = sample

        picked_label = st.selectbox("Organisation", list(options.keys()))
        picked = options[picked_label]

        stage_labels = {1: "First contact", 2: "Follow-up 1", 3: "Follow-up 2"}
        picked_stages = st.multiselect(
            "Which emails to generate", [1, 2, 3], default=[1, 2],
            format_func=lambda n: stage_labels[n],
        )

        if st.button("Generate preview", type="primary", disabled=not picked_stages):
            for n in picked_stages:
                st.markdown(f"**{stage_labels[n]}**")
                try:
                    with st.spinner("Drafting…"):
                        text = compose.preview(picked, n, style_guide=guide_text)
                    st.text_area(stage_labels[n], text, height=380,
                                 disabled=True, key=f"style_preview_{n}",
                                 label_visibility="collapsed")
                except Exception as e:
                    st.error(f"Could not draft the email: {e}")
