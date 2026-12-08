"""Audit log -- who opened the app, and what each reconciliation run did.

Listed in the navigation only for AUDIT_VIEWERS (or locally, when that isn't
set), since it shows colleagues' names and activity; the check is repeated
here in case the page is ever reached another way."""

import streamlit as st

from core import audit
from core import components as c
from core.ui import can_view_audit_log, render

render(
    c.hero(
        title="Audit log",
        eyebrow="Workspace · Audit",
        lede="Who opened the app, and what each reconciliation run did - newest first.",
        meta=["One JSON file per entry", "No transaction rows stored"],
    )
)

if not can_view_audit_log():
    render(c.callout("The audit log is only available to the people listed in AUDIT_VIEWERS.", tone="alert"))
    st.stop()


@st.cache_data(ttl=60, show_spinner="Reading the audit log...")
def _read(kind: str, folder: str, months: tuple[str, ...] | None) -> tuple[list[dict], int]:
    return audit.read_entries(kind, folder, months)


folder = audit.log_dir()
recent = audit.recent_months()  # this month and last, UTC
col_scope, col_refresh = st.columns([4, 1], gap="medium")
with col_scope:
    load_all = st.toggle(
        "Load everything", key="audit_load_all", help=f"By default only {recent[1]} and {recent[0]} are read."
    )
with col_refresh:
    if st.button("Refresh", key="audit_refresh"):
        _read.clear()
months = None if load_all else tuple(recent)
try:
    access, access_unreadable = _read(audit.ACCESS, folder, months)
    runs, runs_unreadable = _read(audit.RUNS, folder, months)
except Exception as e:  # e.g. no read permission on the Volume
    render(c.callout(f"Couldn't read the audit log at {folder} ({type(e).__name__}: {e}).", tone="alert"))
    st.stop()

render(
    c.facts(
        [
            ("Log folder", folder),
            ("Months", "All" if load_all else f"{recent[1]} and {recent[0]}"),
            ("Entries", f"{len(access):,} access · {len(runs):,} runs"),
        ]
    )
)
if access_unreadable or runs_unreadable:
    render(c.callout(f"{access_unreadable + runs_unreadable} file(s) in the log folder couldn't be read and are not shown.", tone="alert"))

col_user, col_account, col_phase = st.columns(3, gap="medium")
with col_user:
    users = st.multiselect("User", sorted({audit.user_label(e) for e in access + runs}))
with col_account:
    accounts = st.multiselect("Account", sorted({str(e["account"]) for e in runs if e.get("account")}))
with col_phase:
    phases = st.multiselect("Phase", sorted({str(e["phase"]) for e in runs if e.get("phase")}))

shown_access = audit.filter_entries(access, users=users)
shown_runs = audit.filter_entries(runs, users=users, accounts=accounts, phases=phases)

tab_access, tab_runs = st.tabs([f"Access ({len(shown_access)})", f"Runs ({len(shown_runs)})"])
with tab_access:
    if accounts or phases:
        st.caption("Account and phase filters apply to runs only.")
    if shown_access:
        st.dataframe(audit.access_frame(shown_access), use_container_width=True, hide_index=True)
    else:
        render(c.callout("No access entries match.", tone="info"))
with tab_runs:
    if shown_runs:
        st.dataframe(audit.runs_frame(shown_runs), use_container_width=True, hide_index=True)
        chosen = st.selectbox("Run detail", [e["run_id"] for e in shown_runs], key="audit_run_detail")
        st.json(next(e for e in shown_runs if e["run_id"] == chosen), expanded=True)
    else:
        render(c.callout("No runs match.", tone="info"))
