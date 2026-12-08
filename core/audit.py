"""
Audit log: who opened the app, and what each reconciliation run did.

Two kinds of entry, each written to its own JSON file:

  <AUDIT_LOG_DIR>/access/<yyyy-mm>/  one per new browser session -- who,
                           when, the first page opened, the app version.
  <AUDIT_LOG_DIR>/runs/<yyyy-mm>/    one per reconciliation run -- who,
                           which account and phase, each input file (name,
                           sheet, input mode, row count, date range,
                           SHA-256) and the result summary. Never any
                           transaction rows.

One file per entry because Unity Catalog Volumes don't support appending to
a shared file well, and it means two people running at once can't clobber
each other's entries. AUDIT_LOG_DIR is a Volume path on Databricks; locally
it defaults to audit_log/ in the project folder (gitignored). Files are
written, listed and read through core/volume_files.py, because Databricks
Apps don't mount /Volumes -- Volume paths go through the SDK's Files API.

Identity comes from the headers Databricks Apps forwards with every request
(X-Forwarded-Email, X-Forwarded-Preferred-Username). Running locally there
are none, so the OS user is recorded and the entry is marked local.

Streamlit-free so it's unit-testable -- core/ui.py wires it into the app.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import subprocess
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Mapping

import pandas as pd

from . import volume_files
from .insights import summarize
from .models import ReconStatus
from .schema import (
    BANK_DATE_COLUMN_CANDIDATES,
    DCU_EFFECTIVE_DATE_COLUMN_CANDIDATES,
    SAP_DATE_COLUMN_CANDIDATES,
    normalize_bank_export,
)

ACCESS = "access"
RUNS = "runs"
DEFAULT_LOG_DIR = str(Path(__file__).resolve().parent.parent / "audit_log")

# Which column dates each kind of input -- the same basis the matching uses.
_DATE_COLUMNS = {
    "cadency": ["Post Date"],
    "sap": SAP_DATE_COLUMN_CANDIDATES,
    "bank": BANK_DATE_COLUMN_CANDIDATES,
    "dcu": DCU_EFFECTIVE_DATE_COLUMN_CANDIDATES,
}


def log_dir() -> str:
    """AUDIT_LOG_DIR if set (a Volume path on Databricks), else audit_log/.
    A plain string: Volume paths must keep their "/" separators, which
    Path would turn into backslashes on Windows."""
    return os.environ.get("AUDIT_LOG_DIR") or DEFAULT_LOG_DIR


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _timestamp(now: datetime) -> str:
    return now.astimezone(timezone.utc).isoformat(timespec="seconds")


def new_session_id() -> str:
    return uuid.uuid4().hex


def new_run_id(now: datetime) -> str:
    """Sortable and readable: 20261208-134512-3f9a2c1b."""
    return f"{now.astimezone(timezone.utc):%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}"


@lru_cache(maxsize=1)
def app_version() -> str:
    """APP_VERSION if set; else the git commit the app is running from; else
    "unknown". A Databricks Apps deployment synced without .git has no
    commit to read, so set APP_VERSION there (see DEPLOYMENT.md)."""
    if os.environ.get("APP_VERSION"):
        return os.environ["APP_VERSION"]
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=Path(__file__).resolve().parent.parent,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return out.stdout.strip() if out.returncode == 0 and out.stdout.strip() else "unknown"


# ---------------------------------------------------------------------------
# Who
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Identity:
    email: str | None
    username: str | None
    local: bool  # True when there were no Databricks forwarded headers

    @property
    def label(self) -> str:
        return self.email or self.username or "unknown"


def _os_user() -> str | None:
    try:
        return getpass.getuser()
    except Exception:  # getuser raises if no login name can be found
        return None


def running_on_databricks() -> bool:
    """Databricks Apps sets these in the app's environment (per Databricks'
    docs -- not verified against this workspace yet)."""
    return bool(os.environ.get("DATABRICKS_APP_NAME") or os.environ.get("DATABRICKS_APP_PORT"))


def identity_from_headers(headers: Mapping | None) -> Identity:
    """Databricks Apps forwards the signed-in user on every request. Header
    names are case-insensitive. No forwarded user and not on Databricks
    means a local run. On Databricks without the headers the user is
    unknown -- never "local", which would open the audit log to everyone."""
    lower = {str(k).lower(): v for k, v in (headers or {}).items()}
    email = (lower.get("x-forwarded-email") or "").strip() or None
    username = (lower.get("x-forwarded-preferred-username") or lower.get("x-forwarded-user") or "").strip() or None
    if email or username:
        return Identity(email, username, local=False)
    if running_on_databricks():
        return Identity(None, None, local=False)
    return Identity(None, _os_user(), local=True)


def parse_viewers(value: str | None) -> set[str]:
    return {v.strip().lower() for v in (value or "").replace(";", ",").split(",") if v.strip()}


def can_view(identity: Identity, viewers: str | None) -> bool:
    """The audit log lists colleagues' names and activity, so it's only for
    the emails / usernames in AUDIT_VIEWERS. Unset or empty: local only."""
    allowed = parse_viewers(viewers)
    if not allowed:
        return identity.local
    return any(name and name.lower() in allowed for name in (identity.email, identity.username))


# ---------------------------------------------------------------------------
# Entries
# ---------------------------------------------------------------------------


def access_entry(session_id: str, identity: Identity, first_page: str, version: str, now: datetime | None = None) -> dict:
    now = now or utc_now()
    return {
        "kind": ACCESS,
        "session_id": session_id,
        "timestamp_utc": _timestamp(now),
        **asdict(identity),
        "first_page": first_page,
        "app_version": version,
    }


def file_meta(label: str, name: str, sheet: str | None, input_mode: str, data: bytes) -> dict:
    """What source_input knows about a file the moment it loads it."""
    return {
        "label": label,
        "name": name,
        "sheet": sheet,
        "input_mode": input_mode,  # "upload" or "volume_path"
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def date_range(role: str, df: pd.DataFrame) -> dict | None:
    """First and last date in the column that dates this kind of input, or
    None when there isn't one (e.g. a DCU sheet with no Effective Date)."""
    if role == "bank":
        df = normalize_bank_export(df)
    column = next((c for c in _DATE_COLUMNS.get(role, []) if c in df.columns), None)
    if column is None:
        return None
    dates = pd.to_datetime(df[column], errors="coerce").dropna()
    if dates.empty:
        return None
    return {"column": column, "first": dates.min().date().isoformat(), "last": dates.max().date().isoformat()}


def input_record(role: str, meta: Mapping, df: pd.DataFrame) -> dict:
    """One input file as the run used it: its metadata plus row count and
    date range. The rows themselves are never recorded."""
    return {
        "role": role,
        "label": meta.get("label"),
        "name": meta.get("name"),
        "sheet": meta.get("sheet"),
        "input_mode": meta.get("input_mode"),
        "rows": int(len(df)),
        "date_range": date_range(role, df),
        "sha256": meta.get("sha256"),
    }


def result_summary(result) -> dict:
    """Status counts and net difference -- the numbers behind the verdict."""
    summary = summarize(result.daily_results)
    counts = {s.value: 0 for s in ReconStatus}
    for r in result.daily_results:
        counts[r.status.value] += 1
    out = {
        "status_counts": counts,
        "net_difference": summary.net_difference,
        "first_date": summary.first_date.isoformat() if summary.first_date else None,
        "last_date": summary.last_date.isoformat() if summary.last_date else None,
    }
    if hasattr(result, "exceptions"):
        # Phase 3 is judged on what's left to research. Only the count and
        # their total effect on the difference -- the items themselves are
        # transaction detail and stay on the page and in the export.
        out["items_to_research"] = {
            "count": len(result.exceptions),
            "total": round(sum(f.amount for f in result.exceptions), 2),
        }
    return out


def run_entry(
    session_id: str,
    identity: Identity,
    account: str,
    phase: str,
    version: str,
    inputs: list[dict],
    result,
    now: datetime | None = None,
) -> dict:
    now = now or utc_now()
    return {
        "kind": RUNS,
        "run_id": new_run_id(now),
        "session_id": session_id,
        "timestamp_utc": _timestamp(now),
        **asdict(identity),
        "account": account,
        "phase": phase,
        "app_version": version,
        "inputs": inputs,
        "summary": result_summary(result),
    }


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


def _filename(entry: dict) -> str:
    if entry["kind"] == RUNS:
        return f"{entry['run_id']}.json"
    stamp = entry["timestamp_utc"][:19].replace("-", "").replace(":", "").replace("T", "-")
    return f"{stamp}-{entry['session_id']}.json"


def month_of(entry: dict) -> str:
    """The entry's year-month folder, e.g. "2026-12" (UTC)."""
    return entry["timestamp_utc"][:7]


def recent_months(now: datetime | None = None, count: int = 2) -> list[str]:
    """The current UTC month and the ones before it: ["2026-12", "2026-11"]."""
    now = (now or utc_now()).astimezone(timezone.utc)
    year, month = now.year, now.month
    months = []
    for _ in range(count):
        months.append(f"{year:04d}-{month:02d}")
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    return months


def write_entry(entry: dict, base: str | os.PathLike | None = None) -> str:
    """Write one entry to its own new file under <kind>/<year-month>/, so
    the folder a page has to list stays small. Never overwrites an existing
    file (overwrite=False), locally or on a Volume."""
    path = volume_files.join(base or log_dir(), entry["kind"], month_of(entry), _filename(entry))
    data = json.dumps(entry, indent=2, default=str).encode("utf-8")
    volume_files.write_bytes(path, data, overwrite=False)
    return path


def try_write(entry: dict, base: str | os.PathLike | None = None) -> str | None:
    """write_entry, but returns the error message instead of raising -- an
    audit write failing must never stop someone's reconciliation."""
    try:
        write_entry(entry, base)
    except Exception as e:  # any failure is reported, never swallowed
        return f"{type(e).__name__}: {e}"
    return None


def read_entries(
    kind: str, base: str | os.PathLike | None = None, months: Iterable[str] | None = None
) -> tuple[list[dict], int]:
    """Entries of one kind, newest first, and how many files couldn't be
    read. `months` limits it to those year-month folders (see
    recent_months); None reads every month. A missing folder is just empty;
    a folder that can't be listed raises, so the page can say so."""
    folder = volume_files.join(base or log_dir(), kind)
    if months is None:
        month_dirs = [volume_files.join(folder, e.name) for e in volume_files.list_dir(folder) if e.is_dir]
    else:
        month_dirs = [volume_files.join(folder, m) for m in months]
    paths = [
        volume_files.join(month_dir, e.name)
        for month_dir in month_dirs
        for e in volume_files.list_dir(month_dir)
        if not e.is_dir and e.name.endswith(".json")
    ]
    entries, unreadable = [], 0
    for path in paths:
        try:
            entries.append(json.loads(volume_files.read_bytes(path).decode("utf-8")))
        except Exception:  # unreadable or not valid JSON -- counted, not fatal
            unreadable += 1
    entries.sort(key=lambda e: str(e.get("timestamp_utc", "")), reverse=True)
    return entries, unreadable


# ---------------------------------------------------------------------------
# Views of the entries -- the Audit log page and the export's Run log sheet
# ---------------------------------------------------------------------------


def user_label(entry: Mapping) -> str:
    return entry.get("email") or entry.get("username") or "unknown"


def filter_entries(
    entries: Iterable[dict],
    users: Iterable[str] = (),
    accounts: Iterable[str] = (),
    phases: Iterable[str] = (),
) -> list[dict]:
    """Empty filter = no filter. Account and phase only exist on run entries."""
    users, accounts, phases = set(users), set(accounts), set(phases)
    return [
        e
        for e in entries
        if (not users or user_label(e) in users)
        and (not accounts or e.get("account") in accounts)
        and (not phases or e.get("phase") in phases)
    ]


def access_frame(entries: list[dict]) -> pd.DataFrame:
    columns = ["Time (UTC)", "User", "Email", "Username", "Where", "First page", "App version", "Session ID"]
    return pd.DataFrame(
        [
            [
                e.get("timestamp_utc"),
                user_label(e),
                e.get("email"),
                e.get("username"),
                "Local" if e.get("local") else "Databricks",
                e.get("first_page"),
                e.get("app_version"),
                e.get("session_id"),
            ]
            for e in entries
        ],
        columns=columns,
    )


def _counts_text(counts: Mapping) -> str:
    return " · ".join(f"{status} {n}" for status, n in counts.items() if n)


def runs_frame(entries: list[dict]) -> pd.DataFrame:
    columns = ["Time (UTC)", "Run ID", "User", "Account", "Phase", "Inputs", "Statuses", "Net difference", "App version"]
    rows = []
    for e in entries:
        summary = e.get("summary") or {}
        rows.append(
            [
                e.get("timestamp_utc"),
                e.get("run_id"),
                user_label(e),
                e.get("account"),
                e.get("phase"),
                ", ".join(str(i.get("name")) for i in e.get("inputs") or []),
                _counts_text(summary.get("status_counts") or {}),
                summary.get("net_difference"),
                e.get("app_version"),
            ]
        )
    return pd.DataFrame(rows, columns=columns)


def _flatten(value, prefix: str = "") -> list[tuple[str, object]]:
    if isinstance(value, Mapping):
        return [row for k, v in value.items() for row in _flatten(v, f"{prefix}.{k}" if prefix else str(k))]
    if isinstance(value, list):
        return [row for i, v in enumerate(value, start=1) for row in _flatten(v, f"{prefix}.{i}")]
    return [(prefix, "" if value is None else value)]


def run_log_frame(entry: Mapping) -> pd.DataFrame:
    """The run's audit record as a Field / Value sheet for the Excel export,
    so any workbook can be traced back to its run."""
    return pd.DataFrame(_flatten(entry), columns=["Field", "Value"])
