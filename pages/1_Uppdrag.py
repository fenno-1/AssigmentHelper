import json
import os
import uuid
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import streamlit as st
from dotenv import load_dotenv

from matcher import extract_assignment_fields, fetch_url_text

st.set_page_config(page_title="Uppdrag", page_icon="📁", layout="wide")
# Same as app.py: needed when this page is opened directly (local dev).
load_dotenv(override=True)

# Consultants selectable in the form. There is no default consultant: new
# assignments start with none selected. Includes individuals carried over from the historik-sokta-uppdrag import so they
# stay selectable. Multi-person / unknown historical values are left as free
# text on those records and intentionally not listed here. Consultants added
# through the UI are appended to this list at runtime, see load_consultants().
BASE_CONSULTANTS = [
    "Mia Aspberg",
    "Magnus Sörin",
    "Alexis",
    "Andreas Behrendtz",
    "Carl-Fredrik",
    "Christoffer Atle",
    "Illia Shypko",
    "Jack Johansson",
    "Joakim Fennö",
    "Jonas Åkerfeldt",
    "Kenneth",
    "Leif",
    "Lubomir",
    "Nikita",
    "Ossian",
    "Per",
    "Stefan",
    "Steve Binning",
]
STATUSES = ["Öppen", "Intervju", "Pausad", "Vunnen", "Förlorad", "Avböjd"]

# Short-name → canonical mapping used by the Excel importer so that a row with
# "Mia" resolves to "Mia Aspberg", etc. Add more aliases here as needed.
CONSULTANT_ALIASES = {
    "mia": "Mia Aspberg",
    "magnus": "Magnus Sörin",
}

# Excel column header → assignment field. Used by the import-from-Excel UI.
EXCEL_COLUMN_MAP = {
    "Status": "status",
    "Datum": "date",
    "Konsult": "consultant",
    "Roll": "name",
    "Kund": "customer",
    "Mäklare": "broker",
    "Länk till uppdraget": "url",
    "Kontaktperson": "contact_person",
    "Telefon": "contact_phone",
    "Mail": "contact_email",
    "Lämnat timpris": "price",
}
EXCEL_COMMENT_COL = "Kommentar"
# Path is overridable via env var so deployments (e.g. App Service) can point
# at persistent storage like /home/data/assignments.json. Defaults to the
# repo-relative file for local development.
DATA_FILE = Path(os.environ.get("ASSIGNMENTS_PATH", str(Path(__file__).parent.parent / "assignments.json")))
# Consultants added from the UI live beside the assignments file so they land on
# the same (possibly persistent) storage as the rest of the data.
CONSULTANTS_FILE = Path(os.environ.get("CONSULTANTS_PATH", str(DATA_FILE.parent / "consultants.json")))

LIST_COLUMNS = [
    "name",
    "date",
    "consultant",
    "status",
    "customer",
    "broker",
    "url",
    "contact_person",
    "contact_phone",
    "contact_email",
    "price",
]

COLUMN_LABELS = {
    "name": "Uppdragsnamn",
    "date": "Datum",
    "consultant": "Konsult",
    "status": "Status",
    "customer": "Kund",
    "broker": "Förmedlare",
    "url": "URL",
    "contact_person": "Kontaktperson",
    "contact_phone": "Telefon",
    "contact_email": "E-post",
    "price": "Pris (kr/h)",
}


def load_assignments() -> list[dict]:
    if DATA_FILE.exists():
        with open(DATA_FILE, encoding="utf-8") as f:
            return json.load(f)
    return []


def save_assignments(assignments: list[dict]) -> None:
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(assignments, f, ensure_ascii=False, indent=2)


def _load_extra_consultants() -> list[str]:
    """Consultant names added through the UI. A missing or unreadable file is
    treated as 'none added yet' so the page still renders."""
    if not CONSULTANTS_FILE.exists():
        return []
    try:
        with open(CONSULTANTS_FILE, encoding="utf-8") as f:
            return [str(n).strip() for n in json.load(f) if str(n).strip()]
    except (json.JSONDecodeError, OSError, TypeError):
        return []


def load_consultants() -> list[str]:
    """BASE_CONSULTANTS followed by UI-added names, case-insensitively deduped.
    The base order is kept."""
    result = list(BASE_CONSULTANTS)
    seen = {c.lower() for c in result}
    for name in _load_extra_consultants():
        if name.lower() not in seen:
            seen.add(name.lower())
            result.append(name)
    return result


def add_consultant(name: str) -> None:
    extra = _load_extra_consultants()
    extra.append(name)
    CONSULTANTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(CONSULTANTS_FILE, "w", encoding="utf-8") as f:
        json.dump(extra, f, ensure_ascii=False, indent=2)


# Rebuilt on every rerun, so a newly added consultant shows up immediately.
CONSULTANTS = load_consultants()


def _normalize_consultant(value) -> str:
    """Map a raw consultant value (e.g. 'Mia') to the canonical full name.
    Unknown values are kept verbatim and empty values stay empty: there is no
    default consultant."""
    if value is None:
        return ""
    raw = str(value).strip()
    key = raw.lower()
    if not key:
        return ""
    if key in CONSULTANT_ALIASES:
        return CONSULTANT_ALIASES[key]
    for full in CONSULTANTS:
        if key == full.lower():
            return full
    return raw


def _excel_date_to_iso(value) -> str:
    """Coerce an Excel datetime/date/string cell into YYYY-MM-DD."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if value is None or (isinstance(value, str) and not value.strip()):
        return str(date.today())
    return str(value).strip()


def parse_excel(file) -> tuple[list[dict], list[str]]:
    """Read an Excel upload and return (parsed_assignments, warnings).

    Validates that the workbook has the expected Swedish column headers, then
    maps each data row into the same dict shape used elsewhere on this page —
    new UUID id, ISO date, normalized consultant, Kommentar promoted to a
    single timestamped note. Empty / header-only files yield ([], [warning])."""
    try:
        from openpyxl import load_workbook
    except ImportError:
        return [], ["openpyxl är inte installerat på servern."]

    try:
        wb = load_workbook(file, data_only=True, read_only=True)
    except Exception as exc:
        return [], [f"Kunde inte läsa filen: {exc}"]

    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return [], ["Filen är tom."]

    headers = [h.strip() if isinstance(h, str) else h for h in rows[0]]
    required = list(EXCEL_COLUMN_MAP.keys()) + [EXCEL_COMMENT_COL]
    missing = [c for c in required if c not in headers]
    if missing:
        return [], [f"Saknade kolumner: {', '.join(missing)}"]

    col_idx = {h: i for i, h in enumerate(headers)}
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    parsed: list[dict] = []
    warnings: list[str] = []

    for r_num, row in enumerate(rows[1:], start=2):
        # Skip blank rows so a trailing empty line in the sheet is harmless
        if all(v is None or (isinstance(v, str) and not v.strip()) for v in row):
            continue

        name_val = row[col_idx["Roll"]]
        if not name_val or not str(name_val).strip():
            warnings.append(f"Rad {r_num}: saknar 'Roll' — hoppar över.")
            continue

        status = (row[col_idx["Status"]] or STATUSES[0])
        status = str(status).strip()
        if status not in STATUSES:
            warnings.append(f"Rad {r_num}: okänd status '{status}' → '{STATUSES[0]}'.")
            status = STATUSES[0]

        price_raw = row[col_idx["Lämnat timpris"]]
        if price_raw is None or (isinstance(price_raw, str) and not price_raw.strip()):
            price = None
        else:
            try:
                price = int(price_raw)
            except (TypeError, ValueError):
                warnings.append(f"Rad {r_num}: pris '{price_raw}' kunde inte tolkas → tomt.")
                price = None

        def _text(col: str) -> str:
            v = row[col_idx[col]]
            return str(v).strip() if v is not None else ""

        assignment = {
            "id": str(uuid.uuid4()),
            "name": str(name_val).strip(),
            "date": _excel_date_to_iso(row[col_idx["Datum"]]),
            "consultant": _normalize_consultant(row[col_idx["Konsult"]]),
            "status": status,
            "customer": _text("Kund"),
            "broker": _text("Mäklare"),
            "url": _text("Länk till uppdraget"),
            "contact_person": _text("Kontaktperson"),
            "contact_phone": _text("Telefon"),
            "contact_email": _text("Mail"),
            "price": price,
        }

        comment = row[col_idx[EXCEL_COMMENT_COL]]
        if comment and str(comment).strip():
            assignment["notes"] = [{"text": str(comment).strip(), "timestamp": now}]

        parsed.append(assignment)

    return parsed, warnings


def build_excel_export(assignments: list[dict]) -> bytes:
    """Render assignments to an .xlsx workbook and return its bytes.

    Each assignment is one row using the same columns as the list view. Its
    notes follow as grouped (outline level 1) rows directly beneath it, so
    Excel shows a +/- control to expand/collapse the notes per assignment.
    Returns an empty byte string if openpyxl is unavailable."""
    try:
        from io import BytesIO

        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font
    except ImportError:
        return b""

    wb = Workbook()
    ws = wb.active
    ws.title = "Uppdrag"
    # Summary (assignment) row sits above its note detail rows, so the outline
    # expand button must render on the row above the group, not below it.
    ws.sheet_properties.outlinePr.summaryBelow = False

    headers = [COLUMN_LABELS[k] for k in LIST_COLUMNS]
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)

    for a in assignments:
        row = []
        for k in LIST_COLUMNS:
            v = a.get(k)
            if k == "url":
                v = _normalize_url(v) if v else ""
            row.append(v if v is not None else "")
        ws.append(row)

        for note in a.get("notes", []):
            stamp = " · ".join(p for p in [note.get("timestamp", ""), note.get("author", "")] if p)
            ws.append([stamp, note.get("text", "")])
            r = ws.max_row
            ws.row_dimensions[r].outlineLevel = 1
            ws.row_dimensions[r].hidden = True
            ws[f"B{r}"].alignment = Alignment(wrap_text=True, vertical="top")

    # Reasonable column widths; notes text (col B) gets the most room.
    widths = {"A": 22, "B": 50, "C": 16, "D": 12, "E": 20, "F": 20,
              "G": 30, "H": 18, "I": 14, "J": 24, "K": 12}
    for col, w in widths.items():
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A2"

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


STATUS_ICONS = {
    "Öppen": "🟢",
    "Intervju": "🟡",
    "Pausad": "⏸️",
    "Vunnen": "🏆",
    "Förlorad": "🔴",
    "Avböjd": "⚫",
}
STATUS_DEFAULT = ["Öppen", "Intervju"]
# Period filter on the assignment date. Values are days back, "year" for the
# current calendar year, or None for no limit.
PERIODS = {"30 dagar": 30, "90 dagar": 90, "I år": "year", "Alla": None}
DETAIL_VIEWS = ["Översikt", "Noteringar", "Redigera"]


def status_label(status: str) -> str:
    if not status:
        return ""
    return f"{STATUS_ICONS.get(status, '⚪')} {status}"


def current_user() -> str:
    """The signed-in user's name from App Service Easy Auth (Entra). Empty when
    running locally without the auth proxy in front."""
    try:
        return (st.context.headers.get("X-MS-CLIENT-PRINCIPAL-NAME") or "").strip()
    except Exception:
        return ""


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def _update_assignment(assignment_id: str, change) -> None:
    """Load, apply change(assignment) to the matching record, save."""
    assignments = load_assignments()
    for a in assignments:
        if a["id"] == assignment_id:
            change(a)
            break
    save_assignments(assignments)


def add_note(assignment_id: str, text: str) -> None:
    note = {"text": text, "timestamp": _now(), "author": current_user()}
    _update_assignment(assignment_id, lambda a: a.setdefault("notes", []).append(note))


def _note_at(a: dict, idx: int, timestamp: str) -> dict | None:
    """The note at idx, but only if it is still the one the user saw (same
    timestamp), so a concurrent change never edits/deletes the wrong note."""
    notes = a.get("notes", [])
    if 0 <= idx < len(notes) and notes[idx].get("timestamp") == timestamp:
        return notes[idx]
    return None


def edit_note(assignment_id: str, idx: int, timestamp: str, text: str) -> None:
    def change(a: dict) -> None:
        note = _note_at(a, idx, timestamp)
        if note is not None:
            note["text"] = text
            note["edited"] = _now()

    _update_assignment(assignment_id, change)


def delete_note(assignment_id: str, idx: int, timestamp: str) -> None:
    def change(a: dict) -> None:
        if _note_at(a, idx, timestamp) is not None:
            a["notes"].pop(idx)

    _update_assignment(assignment_id, change)


def _status_note(old: str, new: str) -> dict:
    return {
        "text": f"Status: {old or '–'} → {new}",
        "timestamp": _now(),
        "author": current_user(),
        "kind": "status",
    }


def set_status(assignment_id: str, new_status: str) -> None:
    """Change status and log the change as a note."""

    def change(a: dict) -> None:
        old = a.get("status", "")
        if old != new_status:
            a["status"] = new_status
            a.setdefault("notes", []).append(_status_note(old, new_status))

    _update_assignment(assignment_id, change)


def can_edit_note(note: dict, user: str) -> bool:
    """Your own notes, plus older notes that were written before authors were
    recorded, can be edited and deleted."""
    author = note.get("author") or ""
    return not author or author == user


def _normalize_url(url: str) -> str:
    """Ensure a URL has a scheme so it renders as an absolute, clickable link.
    Without this, values like 'www.cinode.com/...' are treated as relative."""
    url = (url or "").strip()
    if url and not url.startswith(("http://", "https://")):
        url = "https://" + url
    return url


def delete_assignment(assignment_id: str) -> None:
    assignments = load_assignments()
    assignments = [a for a in assignments if a["id"] != assignment_id]
    save_assignments(assignments)


def empty_assignment() -> dict:
    return {
        "id": str(uuid.uuid4()),
        "name": "",
        "date": str(date.today()),
        "consultant": "",
        "status": "Öppen",
        "customer": "",
        "broker": "",
        "url": "",
        "description": "",
        "contact_person": "",
        "contact_phone": "",
        "contact_email": "",
        "price": None,
    }


def last_activity(a: dict) -> str:
    """Most recent of the assignment date and its note timestamps (YYYY-MM-DD)."""
    stamps = [str(a.get("date") or "")] + [str(n.get("timestamp") or "") for n in a.get("notes", [])]
    return max(stamps)[:10]


def latest_note_text(a: dict) -> str:
    notes = a.get("notes", [])
    if not notes:
        return ""
    text = " ".join(str(notes[-1].get("text") or "").split())
    return text if len(text) <= 120 else text[:117] + "…"


def _search_text(a: dict) -> str:
    fields = (
        "name", "customer", "broker", "consultant", "contact_person",
        "contact_phone", "contact_email", "description", "url",
    )
    parts = [str(a.get(k) or "") for k in fields]
    parts += [str(n.get("text") or "") for n in a.get("notes", [])]
    return " ".join(parts).lower()


def _parse_iso_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value.strip())
    except (AttributeError, ValueError):
        return None


def render_kpis(assignments: list[dict]) -> None:
    """Headline numbers over all assignments, independent of the filters."""
    year_start = f"{date.today().year}-01-01"
    this_year = [a for a in assignments if str(a.get("date") or "") >= year_start]
    won = sum(1 for a in this_year if a.get("status") == "Vunnen")
    lost = sum(1 for a in this_year if a.get("status") == "Förlorad")
    status_counts = Counter(a.get("status") for a in assignments)
    cols = st.columns(4)
    cols[0].metric("Aktiva uppdrag", status_counts["Öppen"] + status_counts["Intervju"], border=True,
                   help="Status Öppen eller Intervju")
    cols[1].metric("I intervju", status_counts["Intervju"], border=True)
    cols[2].metric(f"Vunna {date.today().year}", won, border=True)
    cols[3].metric(
        f"Vinstandel {date.today().year}",
        f"{round(100 * won / (won + lost))} %" if won + lost else "–",
        border=True,
        help="Vunna / (vunna + förlorade) bland uppdrag daterade i år",
    )


@st.dialog("Importera från Excel", width="large")
def import_dialog() -> None:
    st.caption(
        "Förväntade kolumner: " + ", ".join(list(EXCEL_COLUMN_MAP.keys()) + [EXCEL_COMMENT_COL]) + "."
    )
    uploaded = st.file_uploader("Välj .xlsx-fil", type=["xlsx"], key="import_xlsx")
    if uploaded is None:
        return
    signature = (uploaded.name, uploaded.size)
    if st.session_state.get("last_imported_signature") == signature:
        st.info(
            f"'{uploaded.name}' har redan importerats i denna session. "
            "Ta bort filen ovan för att importera igen."
        )
        return
    parsed, warnings = parse_excel(uploaded)
    for w in warnings:
        st.warning(w)
    if not parsed:
        return
    st.write(f"**Förhandsgranskning – {len(parsed)} uppdrag att importera:**")
    preview = [{COLUMN_LABELS[k]: a[k] for k in LIST_COLUMNS} for a in parsed]
    st.dataframe(preview, width="stretch", hide_index=True)
    if st.button(f"Importera {len(parsed)} uppdrag", type="primary", key="confirm_import"):
        existing = load_assignments()
        save_assignments(existing + parsed)
        st.session_state["last_imported_signature"] = signature
        flash(f"Importerade {len(parsed)} uppdrag.")
        st.rerun()


def _period_cutoff(period: str | None) -> str:
    value = PERIODS.get(period or "Alla")
    if value is None:
        return ""
    if value == "year":
        return f"{date.today().year}-01-01"
    return (date.today() - timedelta(days=value)).isoformat()


def flash(message: str) -> None:
    """Show a toast on the next run (a toast shown right before st.rerun is lost)."""
    st.session_state["flash"] = message


def assignment_form(assignment: dict, is_new: bool) -> None:
    # Keyed per assignment so switching between assignments never carries
    # typed-in values over from the previous one.
    with st.form(f"assignment_form_{assignment['id']}", border=False):
        if is_new:
            st.subheader("Nytt uppdrag")

        name = st.text_input("Uppdragsnamn *", value=assignment.get("name", ""))

        col_date, col_status = st.columns(2)
        raw_date = str(assignment.get("date") or "").strip()
        parsed_date = _parse_iso_date(raw_date)
        if parsed_date is not None or not raw_date:
            picked = col_date.date_input("Datum", value=parsed_date or date.today(), format="YYYY-MM-DD")
            date_val = picked.isoformat() if picked else ""
        else:
            # Historical value that isn't a date (e.g. "Q2 2024"): keep it editable
            # as text instead of silently replacing it.
            date_val = col_date.text_input("Datum", value=raw_date, help="Värdet är inget giltigt datum (YYYY-MM-DD).")
        status_idx = STATUSES.index(assignment["status"]) if assignment.get("status") in STATUSES else 0
        status = col_status.selectbox("Status", STATUSES, index=status_idx, format_func=status_label)

        # A consultant added via the popover below is written back into the draft,
        # so it is preselected here on the rerun that follows.
        # Nothing is preselected for a new assignment. A historical free-text value
        # (e.g. several people) is offered as an option so editing keeps it.
        selected_consultant = assignment.get("consultant") or ""
        consultant_options = list(CONSULTANTS)
        if selected_consultant and selected_consultant not in consultant_options:
            consultant_options.append(selected_consultant)
        consultant_idx = consultant_options.index(selected_consultant) if selected_consultant else None

        col_consultant, col_add = st.columns([3, 2], vertical_alignment="bottom")
        consultant = col_consultant.selectbox(
            "Konsult *", consultant_options, index=consultant_idx, placeholder="Välj konsult"
        )
        # Inside the form, so this has to be a second submit button rather than a
        # plain one. The typed-in field values are stashed as a draft before the
        # rerun so nothing entered so far is lost.
        with col_add.popover("➕ Ny konsult", width="stretch"):
            # The key rotates after a successful add so the field comes back empty
            # (a widget's own state can't be reset from the run that created it).
            new_consultant = st.text_input(
                "Namn på ny konsult",
                placeholder="Förnamn Efternamn",
                key=f"new_consultant_{st.session_state.get('consultant_field_nonce', 0)}",
            )
            add_consultant_clicked = st.form_submit_button("Lägg till konsult")

        consultant_msg = st.session_state.pop("consultant_msg", None)
        if consultant_msg:
            getattr(st, consultant_msg[0])(consultant_msg[1])

        col_customer, col_broker = st.columns(2)
        customer = col_customer.text_input("Kund", value=assignment.get("customer", ""))
        broker = col_broker.text_input("Förmedlare", value=assignment.get("broker", ""))

        # value=None leaves the field empty, so "no price" and 0 kr/h stay distinct.
        price_val = assignment.get("price")
        price = st.number_input(
            "Pris (kr/h)",
            min_value=0,
            step=25,
            value=int(price_val) if price_val is not None else None,
            placeholder="Inget pris angivet",
        )

        if is_new:
            col_url, col_populate = st.columns([3, 2], vertical_alignment="bottom")
            url = col_url.text_input("Uppdragets URL", value=assignment.get("url", ""))
            populate_clicked = col_populate.form_submit_button("🔎 Populera uppdrag", width="stretch")
        else:
            url = st.text_input("Uppdragets URL", value=assignment.get("url", ""))
            populate_clicked = False
        populate_msg = st.session_state.pop("populate_msg", None)
        if populate_msg:
            getattr(st, populate_msg[0])(populate_msg[1])
        description = st.text_area(
            "Uppdragsbeskrivning",
            value=assignment.get("description", ""),
            height=200,
            help="Fritext. Fyll i manuellt när uppdraget saknar URL.",
        )

        st.markdown("**Kontakt**")
        contact_person = st.text_input("Kontaktperson", value=assignment.get("contact_person", ""))
        col_phone, col_email = st.columns(2)
        contact_phone = col_phone.text_input("Telefon", value=assignment.get("contact_phone", ""))
        contact_email = col_email.text_input("E-post", value=assignment.get("contact_email", ""))

        with st.container(horizontal=True):
            submitted = st.form_submit_button("Spara", type="primary")
            cancelled = st.form_submit_button("Avbryt")

    # Delete lives outside the form so it can use a two-step confirmation
    # (a form_submit_button would also save/validate the open fields).
    if not is_new:
        st.divider()
        if not st.session_state.get("confirm_delete"):
            if st.button("🗑 Ta bort uppdraget", key="delete_assignment"):
                st.session_state["confirm_delete"] = True
                st.rerun()
        else:
            st.warning("Är du säker på att du vill ta bort uppdraget? Det går inte att ångra.")
            with st.container(horizontal=True):
                yes = st.button("Ja, ta bort", type="primary", key="confirm_delete_yes")
                no = st.button("Avbryt", key="confirm_delete_no")
            if yes:
                delete_assignment(assignment["id"])
                st.session_state["selected_id"] = None
                st.session_state.pop("confirm_delete", None)
                st.session_state.pop("form_draft", None)
                st.session_state["table_nonce"] += 1
                flash("Uppdraget togs bort.")
                st.rerun()
            if no:
                st.session_state.pop("confirm_delete", None)
                st.rerun()

    def _stash_draft() -> None:
        # Keep everything already filled in across the rerun.
        st.session_state["form_draft"] = {
            **assignment,
            "name": name,
            "date": date_val,
            "consultant": consultant,
            "status": status,
            "customer": customer,
            "broker": broker,
            "url": url,
            "description": description,
            "contact_person": contact_person,
            "contact_phone": contact_phone,
            "contact_email": contact_email,
            "price": int(price) if price is not None else None,
        }

    if populate_clicked:
        _stash_draft()
        target = _normalize_url(url)
        if not target:
            st.session_state["populate_msg"] = ("error", "Ange uppdragets URL först.")
        else:
            try:
                with st.spinner("Hämtar och läser uppdraget..."):
                    found = extract_assignment_fields(fetch_url_text(target))
            except Exception as e:  # network, HTTP or OpenAI errors
                st.session_state["populate_msg"] = ("error", f"Kunde inte hämta uppdraget: {e}")
            else:
                if found:
                    # Only fields the page had information for are overwritten.
                    st.session_state["form_draft"].update(found)
                    labels = {
                        "name": "Uppdragsnamn",
                        "broker": "Förmedlare",
                        "description": "Uppdragsbeskrivning",
                        "contact_person": "Kontaktperson",
                        "contact_phone": "Telefon",
                        "contact_email": "E-post",
                    }
                    filled = ", ".join(labels[k] for k in labels if k in found)
                    st.session_state["populate_msg"] = (
                        "success",
                        f"Ifyllt från sidan: {filled}. Kontrollera innan du sparar.",
                    )
                else:
                    st.session_state["populate_msg"] = (
                        "warning",
                        "Hittade ingen uppdragsinformation på sidan (den kan kräva inloggning).",
                    )
        st.rerun()

    if add_consultant_clicked:
        _stash_draft()
        candidate = new_consultant.strip()
        if not candidate:
            st.session_state["consultant_msg"] = ("error", "Ange ett namn på konsulten.")
        elif any(candidate.lower() == c.lower() for c in CONSULTANTS):
            st.session_state["consultant_msg"] = ("warning", f"'{candidate}' finns redan i listan.")
        else:
            add_consultant(candidate)
            st.session_state["consultant_field_nonce"] = st.session_state.get("consultant_field_nonce", 0) + 1
            st.session_state["form_draft"]["consultant"] = candidate
            st.session_state["consultant_msg"] = ("success", f"'{candidate}' lades till.")
        st.rerun()

    if cancelled:
        st.session_state.pop("confirm_delete", None)
        st.session_state.pop("form_draft", None)
        if is_new:
            st.session_state["creating"] = False
        else:
            st.session_state["_pending_view"] = "Översikt"
        st.rerun()

    if submitted:
        if not name.strip():
            st.error("Uppdragsnamn är obligatoriskt.")
            return
        if not consultant:
            st.error("Konsult är obligatoriskt.")
            return

        updated = {
            **assignment,
            "name": name.strip(),
            "date": date_val.strip(),
            "consultant": consultant,
            "status": status,
            "customer": customer.strip(),
            "broker": broker.strip(),
            "url": url.strip(),
            "description": description.strip(),
            "contact_person": contact_person.strip(),
            "contact_phone": contact_phone.strip(),
            "contact_email": contact_email.strip(),
            "price": int(price) if price is not None else None,
        }

        assignments = load_assignments()
        if is_new:
            assignments.append(updated)
        else:
            previous = next((a for a in assignments if a["id"] == updated["id"]), None)
            old_status = (previous or {}).get("status", "")
            if previous is not None and old_status != status:
                updated["notes"] = list(previous.get("notes", [])) + [_status_note(old_status, status)]
            assignments = [updated if a["id"] == updated["id"] else a for a in assignments]

        save_assignments(assignments)
        st.session_state["creating"] = False
        st.session_state["selected_id"] = updated["id"]
        st.session_state["_pending_view"] = "Översikt"
        st.session_state.pop("confirm_delete", None)
        st.session_state.pop("form_draft", None)
        flash("Sparat!")
        st.rerun()


# --- Callbacks (run before the script, so they may change widget state) ---


def _open_detail(assignment_id: str | None) -> None:
    if assignment_id != st.session_state.get("selected_id"):
        st.session_state["detail_view"] = "Översikt"
        st.session_state.pop("form_draft", None)
        st.session_state.pop("confirm_delete", None)
    st.session_state["selected_id"] = assignment_id
    if assignment_id:
        st.session_state["creating"] = False


def _on_table_select(table_key: str) -> None:
    """A click on a row's checkbox or on any cell opens that assignment. An
    empty selection (deselecting, or the browser resetting it when the user
    sorts) leaves the panel open; it is closed with its ✕ button."""
    selection = st.session_state[table_key].selection
    ids = st.session_state.get("_row_ids", [])
    positions = list(selection.rows) + [cell[0] for cell in selection.cells]
    if positions and positions[0] < len(ids):
        _open_detail(ids[positions[0]])


def _close_detail() -> None:
    _open_detail(None)
    st.session_state["table_nonce"] += 1


def _start_create() -> None:
    _close_detail()
    st.session_state["creating"] = True
    # The new record (and its id) must survive reruns: the form is keyed by the
    # id, so a fresh id per run would orphan the Spara click.
    st.session_state["form_draft"] = empty_assignment()


def _reset_filters() -> None:
    st.session_state["f_search"] = ""
    st.session_state["f_status"] = list(STATUS_DEFAULT)
    st.session_state["f_consultant"] = []
    st.session_state["f_period"] = "Alla"


def _set_status_cb(assignment_id: str, new_status: str) -> None:
    set_status(assignment_id, new_status)
    flash(f"Status ändrad till {new_status}.")


def _edit_note_cb(assignment_id: str, idx: int, timestamp: str, key: str) -> None:
    text = (st.session_state.get(key) or "").strip()
    if text:
        edit_note(assignment_id, idx, timestamp, text)
        flash("Noteringen uppdaterades.")


def _delete_note_cb(assignment_id: str, idx: int, timestamp: str) -> None:
    delete_note(assignment_id, idx, timestamp)
    flash("Noteringen togs bort.")


# --- Filter state <-> URL ---


def _init_filters_from_url(consultant_options: list[str]) -> None:
    """Seed filters (and the open assignment) from the URL once per session, so a
    shared link opens the same view."""
    if st.session_state.get("_url_loaded"):
        return
    st.session_state["_url_loaded"] = True
    qp = st.query_params
    st.session_state["f_search"] = qp.get("q", "")
    if "status" in qp:
        st.session_state["f_status"] = [s for s in qp.get_all("status") if s in STATUSES]
    else:
        st.session_state["f_status"] = list(STATUS_DEFAULT)
    st.session_state["f_consultant"] = [c for c in qp.get_all("konsult") if c in consultant_options]
    period = qp.get("period", "Alla")
    st.session_state["f_period"] = period if period in PERIODS else "Alla"
    st.session_state["selected_id"] = qp.get("id") or None


def _sync_url() -> None:
    ss = st.session_state
    params: dict[str, object] = {}
    if ss.get("f_search"):
        params["q"] = ss["f_search"]
    status = ss.get("f_status") or []
    if sorted(status) != sorted(STATUS_DEFAULT):
        # "alla" marks a deliberately empty selection (= every status).
        params["status"] = status or ["alla"]
    if ss.get("f_consultant"):
        params["konsult"] = ss["f_consultant"]
    if (ss.get("f_period") or "Alla") != "Alla":
        params["period"] = ss["f_period"]
    if ss.get("selected_id"):
        params["id"] = ss["selected_id"]
    st.query_params.from_dict(params)


# --- Detail panel ---


def render_overview(a: dict) -> None:
    st.markdown("**Byt status**")
    with st.container(horizontal=True, gap="small"):
        for s in STATUSES:
            if s != a.get("status"):
                st.button(
                    status_label(s),
                    key=f"set_status_{s}",
                    on_click=_set_status_cb,
                    args=(a["id"], s),
                    width="content",
                )

    price = a.get("price")
    email = (a.get("contact_email") or "").strip()
    url = _normalize_url(a.get("url", ""))
    facts = [
        ("Konsult", a.get("consultant")),
        ("Datum", a.get("date")),
        ("Kund", a.get("customer")),
        ("Förmedlare", a.get("broker")),
        ("Pris", f"{price} kr/h" if price is not None else ""),
        ("Kontaktperson", a.get("contact_person")),
        ("Telefon", a.get("contact_phone")),
        ("E-post", f"[{email}](mailto:{email})" if email else ""),
        ("Länk", f"[Öppna uppdraget ↗]({url})" if url else ""),
    ]
    st.markdown("\n".join(f"- **{label}:** {value}" for label, value in facts if value))

    description = (a.get("description") or "").strip()
    if description:
        with st.expander("Uppdragsbeskrivning"):
            st.text(description)

    notes = [n for n in a.get("notes", []) if n.get("kind") != "status"]
    if notes:
        st.markdown("**Senaste notering**")
        _render_note_card(a["id"], -1, notes[-1], editable=False)


def _render_note_card(assignment_id: str, idx: int, note: dict, editable: bool) -> None:
    meta = " · ".join(p for p in [note.get("author"), note.get("timestamp")] if p)
    if note.get("edited"):
        meta += " · redigerad"
    with st.container(border=True):
        with st.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="center"):
            st.caption(meta or "–")
            if editable:
                ts = note.get("timestamp", "")
                key = f"edit_note_{assignment_id}_{idx}_{ts}"
                with st.popover("✏️", width="content"):
                    st.text_area("Redigera notering", value=note.get("text", ""), key=key, height=120)
                    with st.container(horizontal=True):
                        st.button(
                            "Spara", type="primary", key=f"save_{key}",
                            on_click=_edit_note_cb, args=(assignment_id, idx, ts, key),
                        )
                        st.button(
                            "Ta bort", key=f"del_{key}",
                            on_click=_delete_note_cb, args=(assignment_id, idx, ts),
                        )
        # Markdown collapses single newlines; keep the line breaks the user typed.
        st.markdown(str(note.get("text") or "").replace("\n", "  \n"))


def render_notes(a: dict) -> None:
    with st.form(f"note_form_{a['id']}", clear_on_submit=True, border=False):
        text = st.text_area(
            "Ny notering",
            height=90,
            placeholder="Skriv en notering… (Ctrl+Enter sparar)",
            label_visibility="collapsed",
        )
        if st.form_submit_button("Lägg till notering", type="primary"):
            if text.strip():
                add_note(a["id"], text.strip())
                flash("Noteringen sparades.")
                st.rerun()

    notes = a.get("notes", [])
    if not notes:
        st.caption("Inga noteringar ännu.")
    user = current_user()
    # Newest first; keep the original index for edit/delete.
    for idx in range(len(notes) - 1, -1, -1):
        note = notes[idx]
        if note.get("kind") == "status":
            meta = " · ".join(p for p in [note.get("author"), note.get("timestamp")] if p)
            st.caption(f"🔁 {note.get('text', '')}  —  {meta}")
        else:
            _render_note_card(a["id"], idx, note, editable=can_edit_note(note, user))


def render_detail(a: dict) -> None:
    with st.container(horizontal=True, vertical_alignment="top"):
        st.subheader(a.get("name") or "(inget namn)")
        st.button("✕", key="close_detail", on_click=_close_detail, help="Stäng", width="content")
    st.caption(" · ".join(p for p in [status_label(a.get("status", "")), a.get("customer"), a.get("consultant")] if p))

    n_notes = sum(1 for n in a.get("notes", []) if n.get("kind") != "status")
    view = st.segmented_control(
        "Vy",
        DETAIL_VIEWS,
        key="detail_view",
        format_func=lambda v: f"{v} ({n_notes})" if v == "Noteringar" and n_notes else v,
        label_visibility="collapsed",
    ) or "Översikt"

    if view == "Noteringar":
        render_notes(a)
    elif view == "Redigera":
        draft = st.session_state.get("form_draft")
        if draft and draft.get("id") != a["id"]:
            draft = None
        assignment_form(draft or a, is_new=False)
    else:
        render_overview(a)


# --- Main ---

ss = st.session_state
ss.setdefault("selected_id", None)
ss.setdefault("creating", False)
ss.setdefault("table_nonce", 0)
ss.setdefault("detail_view", "Översikt")
# Widget values can't be set after the widget has rendered in the same run, so
# the form asks for a view change via this key and it is applied here.
if "_pending_view" in ss:
    ss["detail_view"] = ss.pop("_pending_view")
if "flash" in ss:
    st.toast(ss.pop("flash"))

assignments = load_assignments()
by_id = {a["id"]: a for a in assignments}

# Free-text consultant values on historical records (e.g. several people) are
# offered after the regular consultants.
_other_consultants = sorted(
    {str(a.get("consultant") or "").strip() for a in assignments} - set(CONSULTANTS) - {""},
    key=str.lower,
)
consultant_filter_options = CONSULTANTS + _other_consultants
_init_filters_from_url(consultant_filter_options)

if ss["selected_id"] and ss["selected_id"] not in by_id:
    ss["selected_id"] = None

col_title, col_actions = st.columns([3, 2], vertical_alignment="bottom")
col_title.title("Uppdrag")
with col_actions.container(horizontal=True, horizontal_alignment="right"):
    if st.button("Importera", icon=":material/upload_file:", help="Importera uppdrag från en Excel-fil"):
        import_dialog()
    export_slot = st.empty()
    st.button("Nytt uppdrag", icon=":material/add:", type="primary", on_click=_start_create)

if assignments:
    render_kpis(assignments)

# --- Filter bar ---
f_search, f_cons, f_period, f_reset = st.columns([4, 3, 3, 1], vertical_alignment="bottom")
f_search.text_input(
    "Sök",
    key="f_search",
    placeholder="🔍 Sök i namn, kund, förmedlare, kontakter, beskrivning och noteringar",
    label_visibility="collapsed",
)
f_cons.multiselect(
    "Konsult",
    consultant_filter_options,
    key="f_consultant",
    placeholder="Alla konsulter",
    label_visibility="collapsed",
)
f_period.segmented_control("Period", list(PERIODS), key="f_period", label_visibility="collapsed")
f_reset.button("Rensa", on_click=_reset_filters, width="stretch", help="Återställ alla filter")

terms = (ss.get("f_search") or "").lower().split()
consultant_sel = set(ss.get("f_consultant") or [])
cutoff = _period_cutoff(ss.get("f_period"))


def _matches_base(a: dict) -> bool:
    """Every filter except status, so the status counts reflect the rest."""
    if consultant_sel and (a.get("consultant") or "") not in consultant_sel:
        return False
    if cutoff and str(a.get("date") or "") < cutoff:
        return False
    if terms:
        haystack = _search_text(a)
        return all(t in haystack for t in terms)
    return True


base = [a for a in assignments if _matches_base(a)]
status_counts = Counter(a.get("status") for a in base)

st.pills(
    "Status",
    STATUSES,
    selection_mode="multi",
    key="f_status",
    format_func=lambda s: f"{status_label(s)} · {status_counts.get(s, 0)}",
    label_visibility="collapsed",
)
status_sel = set(ss.get("f_status") or [])
filtered = [a for a in base if not status_sel or a.get("status") in status_sel]
filtered.sort(key=last_activity, reverse=True)
_sync_url()

# Export the current filtered view. Notes ride along as grouped rows.
if filtered:
    export_slot.download_button(
        "Excel",
        icon=":material/download:",
        data=build_excel_export(filtered),
        file_name=f"uppdrag_{date.today().isoformat()}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        help=f"Exportera de {len(filtered)} uppdrag som visas",
    )

selected = by_id.get(ss["selected_id"]) if ss["selected_id"] else None
panel_open = ss["creating"] or selected is not None
if panel_open:
    list_area, detail_area = st.columns([3, 2], gap="large")
else:
    list_area, detail_area = st.container(), None

with list_area:
    st.caption(f"{len(filtered)} av {len(assignments)} uppdrag · klicka på ett uppdrag för att se mer")
    if not assignments:
        st.info("Inga uppdrag registrerade ännu. Klicka på 'Nytt uppdrag' för att börja.")
    elif not filtered:
        st.info("Inga uppdrag matchar filtret.")
    else:
        row_ids = [a["id"] for a in filtered]
        # Clear the table selection whenever the rows change, so a positional
        # selection never highlights a different assignment than the open one.
        if ss.get("_row_ids") != row_ids:
            ss["table_nonce"] += 1
        ss["_row_ids"] = row_ids

        df = pd.DataFrame(
            [
                {
                    "Status": status_label(a.get("status", "")),
                    "Uppdrag": a.get("name") or "(inget namn)",
                    "Kund": a.get("customer") or "",
                    "Förmedlare": a.get("broker") or "",
                    "Konsult": a.get("consultant") or "",
                    "Datum": a.get("date") or "",
                    "Pris": a.get("price"),
                    "Senaste notering": latest_note_text(a),
                    "Aktivitet": last_activity(a),
                    "Länk": _normalize_url(a.get("url", "")) or None,
                }
                for a in filtered
            ]
        )
        if panel_open:
            column_order = ["Status", "Uppdrag", "Kund", "Konsult", "Aktivitet"]
        else:
            column_order = list(df.columns)
        table_key = f"table_{ss['table_nonce']}"
        st.dataframe(
            df,
            key=table_key,
            on_select=lambda: _on_table_select(table_key),
            selection_mode=["single-row", "single-cell"],
            hide_index=True,
            width="stretch",
            height=min(35 * (len(df) + 1) + 3, 740),
            column_order=column_order,
            column_config={
                "Status": st.column_config.TextColumn(width="small"),
                "Uppdrag": st.column_config.TextColumn(width="medium"),
                "Datum": st.column_config.TextColumn(width="small"),
                "Pris": st.column_config.NumberColumn("Pris (kr/h)", format="%d", width="small"),
                "Senaste notering": st.column_config.TextColumn(width="large"),
                "Aktivitet": st.column_config.TextColumn(
                    "Senast aktivitet", width="small",
                    help="Senaste av uppdragets datum och dess noteringar",
                ),
                "Länk": st.column_config.LinkColumn(display_text="Öppna ↗", width="small"),
            },
        )

if detail_area is not None:
    with detail_area:
        if ss["creating"]:
            if not ss.get("form_draft"):
                ss["form_draft"] = empty_assignment()
            assignment_form(ss["form_draft"], is_new=True)
        elif selected is not None:
            render_detail(selected)
