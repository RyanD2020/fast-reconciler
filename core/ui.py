"""
Streamlit glue: renders core/components.py's HTML, and wraps the few
stateful widgets (file inputs, the Run button, the account selector).

Kept thin on purpose -- anything that can be a pure function lives in
components.py / insights.py / theme.py, where it's unit-tested.
"""

from __future__ import annotations

import io
import os
from typing import Any, Callable

import pandas as pd
import streamlit as st

from . import audit, components, volume_files
from .brand import STATUS_COLORS
from .config import ACCOUNTS, AccountConfig, get_account
from .export import export_workbook
from .io_utils import list_sheet_names, load_tabular
from .schema import has_blank_header, normalize_bank_export
from .theme import brand_css

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

ACCOUNT_KEY = "account_number"
SESSION_ID_KEY = "audit_session_id"
ACCESS_LOGGED_KEY = "audit_access_logged"
AUDIT_INPUTS_KEY = "audit_inputs"  # source key -> core.audit.file_meta, for the run log


def render(markup: str) -> None:
    st.markdown(components.flatten(markup), unsafe_allow_html=True)


def apply_brand_theme() -> None:
    render(f"<style>{brand_css()}</style>")


def account_selector() -> AccountConfig:
    """The one shared account selector (sidebar). Pages read the choice via
    current_account() rather than each rendering their own."""
    st.selectbox(
        "Clearing account",
        options=list(ACCOUNTS),
        format_func=lambda acct: ACCOUNTS[acct].display_name,
        key=ACCOUNT_KEY,
    )
    return current_account()


def current_account() -> AccountConfig:
    return get_account(st.session_state.get(ACCOUNT_KEY, next(iter(ACCOUNTS))))


# --- Audit log (core/audit.py holds the logic) ------------------------------


def current_identity() -> audit.Identity:
    """The signed-in user, from the headers Databricks Apps forwards; the OS
    user (marked local) when there are none."""
    headers = getattr(getattr(st, "context", None), "headers", None)
    return audit.identity_from_headers(headers)


def session_id() -> str:
    """One ID per browser session -- session_state survives reruns and page
    switches, so this (and the access entry) is created once per session."""
    if SESSION_ID_KEY not in st.session_state:
        st.session_state[SESSION_ID_KEY] = audit.new_session_id()
    return st.session_state[SESSION_ID_KEY]


def _audit_write_failed(what: str, error: str) -> None:
    render(
        components.callout(
            f"Couldn't write {what} to the audit log ({error}). You can keep working - "
            "let the app owner know so the log can be fixed.",
            tone="alert",
        )
    )


def log_access(first_page: str) -> None:
    """Records who opened the app: one entry per new session, not per rerun.
    A failed write is shown once and never blocks the page."""
    if st.session_state.get(ACCESS_LOGGED_KEY):
        return
    st.session_state[ACCESS_LOGGED_KEY] = True
    entry = audit.access_entry(session_id(), current_identity(), first_page, audit.app_version())
    error = audit.try_write(entry)
    if error:
        _audit_write_failed("this visit", error)


def can_view_audit_log() -> bool:
    return audit.can_view(current_identity(), os.environ.get("AUDIT_VIEWERS"))


class _NamedBytes(io.BytesIO):
    """In-memory file with a .name, the shape load_tabular expects."""

    def __init__(self, data: bytes, name: str):
        super().__init__(data)
        self.name = name


# Streamlit reruns the whole script on every interaction, and parsing a real
# Cadency export takes ~13s -- so parsing is cached on the file's bytes.
# Without this, every click re-read every file (measured 2026-10-20).
@st.cache_data(show_spinner=False, max_entries=16, ttl=3600)
def _sheet_names(data: bytes, filename: str) -> list[str] | None:
    return list_sheet_names(uploaded_file=_NamedBytes(data, filename))


@st.cache_data(show_spinner="Reading the file...", max_entries=4, ttl=3600)
def _load(data: bytes, filename: str, sheet_name: "int | str") -> pd.DataFrame:
    return load_tabular(uploaded_file=_NamedBytes(data, filename), sheet_name=sheet_name)


def _pick_sheet(label: str, key: str, sheet_names: list[str] | None) -> "int | str":
    """If the file has more than one sheet, asks which one is {label} --
    real workbooks (e.g. someone's own review file) don't always put the
    data on the first sheet. Returns the sheet name, or 0 for .csv files."""
    if not sheet_names:
        return 0
    if len(sheet_names) == 1:
        return sheet_names[0]
    return st.selectbox(f"Which sheet is the {label}?", sheet_names, key=f"{key}_sheet")


def source_input(label: str, key: str, badge: str, hint: str = "") -> pd.DataFrame | None:
    """Upload widget or Databricks Volume path for one data source. Returns
    the loaded DataFrame, or None until something loads successfully.

    Also keeps the file's name, sheet, input mode and SHA-256 in
    session_state under its key, for the run log -- and drops them whenever
    nothing is loaded, so a run can never be logged against a stale file."""
    st.session_state.setdefault(AUDIT_INPUTS_KEY, {}).pop(key, None)
    render(components.source_header(badge, label, hint))
    mode = st.radio(
        f"How will you provide the {label}?",
        ["Upload file", "Databricks Volume path"],
        key=f"{key}_mode",
        horizontal=True,
        label_visibility="collapsed",
    )
    try:
        if mode == "Upload file":
            uploaded = st.file_uploader(
                f"Upload the {label} (.csv or .xlsx)", key=f"{key}_upload", label_visibility="collapsed"
            )
            if uploaded is None:
                return None
            data, filename = uploaded.getvalue(), uploaded.name
        else:
            path = st.text_input(
                f"Volume path for the {label}",
                key=f"{key}_path",
                placeholder="/Volumes/catalog/schema/volume/file.xlsx",
                label_visibility="collapsed",
            )
            if not path:
                return None
            data, filename = volume_files.read_bytes(path), volume_files.basename(path)
        sheet = _pick_sheet(label, key, _sheet_names(data, filename))
        df = _load(data, filename, sheet)
    except Exception as e:
        render(components.callout(f"Could not read the {label}: {e}", tone="alert"))
        return None

    st.session_state[AUDIT_INPUTS_KEY][key] = audit.file_meta(
        label,
        filename,
        sheet if isinstance(sheet, str) else None,
        "upload" if mode == "Upload file" else "volume_path",
        data,
    )
    render(components.loaded(len(df), len(df.columns), sheet if isinstance(sheet, str) else None))
    with st.expander("Preview first 20 rows"):
        st.dataframe(df.head(20), use_container_width=True, hide_index=True)
    return df


def bank_statement_input(label: str, key: str, badge: str, hint: str = "") -> pd.DataFrame | None:
    """source_input for a Treasury / bank statement, put into named columns
    (core/schema.py, item 4) with a note when the file had no header row."""
    raw = source_input(label, key, badge, hint)
    if raw is None:
        return None
    normalized = normalize_bank_export(raw)
    if normalized is not raw:
        rows_read = len(raw) + (0 if has_blank_header(raw) else 1)  # else the header row was a transaction
        render(
            components.callout(
                f"No header row - read as Date / Bank ID / Account / Amount / Flow Code. "
                f"{len(normalized):,} flow-code rows kept, {rows_read - len(normalized):,} other row(s) dropped.",
                tone="info",
            )
        )
    return normalized


def persisted(state_key: str, account_number: str) -> Any | None:
    state = st.session_state.get(state_key)
    if state is not None and state["account_number"] == account_number:
        return state["value"]
    return None


def run_with_persistence(
    label: str,
    state_key: str,
    ready: bool,
    account_number: str,
    compute: Callable[[], dict],
    on_complete: Callable[[Any], None] | None = None,
    *,
    phase: str,
    inputs: dict[str, str],
) -> Any | None:
    """Runs compute() when the button is clicked and keeps the result in
    st.session_state, so it survives Streamlit reruns -- a dropped/reconnected
    websocket after the app idles, or simply clicking the Download button.
    st.button() is only True for the one run the click happened in, so
    without this the results would vanish on the very next rerun.

    Every phase runs through here, so this is also where each run is written
    to the audit log (see _log_run). compute() returns a dict holding
    "result" plus each input DataFrame; `inputs` maps those keys to the
    source_input key that loaded them, e.g. {"cadency": "phase2_cadency"}.

    Returns the persisted value for the selected account, or None if nothing
    has run yet (or the account changed, which deliberately drops the old
    result rather than show one account's numbers under another's name).
    """
    if st.button(label, type="primary", disabled=not ready):
        try:
            value = compute()
        except Exception as e:
            st.session_state.pop(state_key, None)
            render(components.callout(f"{label} could not run: {e}", tone="alert"))
        else:
            _log_run(value, account_number, phase, inputs)
            st.session_state[state_key] = {"value": value, "account_number": account_number}
            if on_complete is not None:
                on_complete(value)
    return persisted(state_key, account_number)


def _log_run(run: dict, account_number: str, phase: str, inputs: dict[str, str]) -> None:
    """Writes the run's audit entry and keeps it on the run as run["audit"]
    (for the run ID and the export's Run log sheet). Any failure is kept as
    run["audit_error"] and shown with the results -- it never stops the run."""
    run["audit"], run["audit_error"] = None, None
    try:
        registry = st.session_state.get(AUDIT_INPUTS_KEY, {})
        records = [audit.input_record(role, registry.get(key, {}), run[role]) for role, key in inputs.items()]
        run["audit"] = audit.run_entry(
            session_id(), current_identity(), account_number, phase, audit.app_version(), records, run["result"]
        )
    except Exception as e:  # building the record must never cost someone their results
        run["audit_error"] = f"couldn't build the run record - {type(e).__name__}: {e}"
        return
    run["audit_error"] = audit.try_write(run["audit"])


def run_stamp(run: dict) -> None:
    """The run ID under the verdict, and a warning if the audit write failed."""
    entry = run.get("audit")
    render(components.run_stamp(entry["run_id"] if entry else None, run.get("audit_error")))


def run_log_sheet(run: dict) -> list[tuple[str, pd.DataFrame]]:
    """The export's "Run log" sheet: the run's audit record, so any workbook
    can be traced to its run. Empty if the record couldn't be built."""
    return [("Run log", audit.run_log_frame(run["audit"]))] if run.get("audit") else []


def workbook_download(run: dict, sheets: list[tuple[str, pd.DataFrame]], filename: str, key: str) -> None:
    """Builds the export workbook on request, once per run, then offers it.

    Building is expensive -- 73s for a real month of Cadency activity
    (measured 2026-10-20) -- and the pages used to rebuild it on every
    rerun, which made every click stall for over a minute. Now it's built
    only when asked for, and cached on the persisted run (a plain dict held
    in session_state, so mutating it persists across reruns).
    """
    if "workbook" not in run and st.button("Prepare Excel workbook", key=f"{key}_build"):
        with st.spinner("Building the workbook - a full month of activity can take a minute or two..."):
            run["workbook"] = export_workbook(sheets)
    if "workbook" in run:
        st.download_button(
            "Download Excel workbook", data=run["workbook"], file_name=filename, mime=XLSX_MIME, key=f"{key}_download"
        )


def render_results_table(results_df: pd.DataFrame) -> None:
    """The daily results as a table: numbers comma-formatted, Status in bold
    brand color (white/grey are the only allowed backgrounds, so status is
    colored text, not a row fill). The table view is the accessible twin of
    the heartbeat / matrix visuals -- every value is readable here."""
    status_col = list(results_df.columns).index("Status")

    def _style_status(row):
        styles = [""] * len(row)
        color = STATUS_COLORS.get(row["Status"])
        if color:
            styles[status_col] = f"color: {color}; font-weight: 700;"
        return styles

    numeric_cols = results_df.select_dtypes(include="number").columns
    styled = results_df.style.apply(_style_status, axis=1).format({col: "{:,.2f}" for col in numeric_cols})
    st.dataframe(styled, use_container_width=True, hide_index=True)
