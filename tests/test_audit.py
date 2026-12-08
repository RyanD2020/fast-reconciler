"""Unit tests for core.audit -- the access and run logs. Synthetic data only;
every write goes to a temporary folder, or for /Volumes/ paths to the
in-memory fake files client (tests/fake_files.py)."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock

import pandas as pd

from core import audit, volume_files
from core.config import get_account
from core.matching import run_phase2
from core.models import (
    FINDING_NO_BANK_RECEIPT,
    FINDING_NOT_IN_CADENCY,
    DailyResult,
    Phase1Result,
    Phase3Finding,
    ReconStatus,
)
from tests.fake_files import FakeFiles, PermissionDenied

NOW = datetime(2026, 9, 2, 14, 30, 5, tzinfo=timezone.utc)
DATABRICKS = audit.Identity("jane.analyst@example.com", "jane.analyst", local=False)
CADENCY_BYTES = b"synthetic cadency export"
BANK_BYTES = b"synthetic treasury export"


def _phase2_run():
    cadency = pd.DataFrame(
        {
            "Reference 10": ["FAST", "FAST"],
            "Reference 9": ["CHKD", "CHKD"],
            "Reference 7": ["", ""],
            "TA": [125.50, 80.00],
            "Post Date": [datetime(2026, 9, 1), datetime(2026, 9, 2)],
            "Effective Date": [datetime(2026, 9, 1), datetime(2026, 9, 2)],
        }
    )
    bank = pd.DataFrame(
        {"Flow Code": ["+301", "+301"], "Date": [datetime(2026, 9, 1), datetime(2026, 9, 2)], "Amount": [125.50, 70.00]}
    )
    return {"result": run_phase2(cadency, bank, get_account("19803075")), "cadency": cadency, "bank": bank}


def _run_entry(run=None):
    run = run or _phase2_run()
    inputs = [
        audit.input_record("cadency", audit.file_meta("Cadency export", "cadency.xlsx", "Sheet1", "upload", CADENCY_BYTES), run["cadency"]),
        audit.input_record("bank", audit.file_meta("Treasury / bank statement", "treasury.csv", None, "volume_path", BANK_BYTES), run["bank"]),
    ]
    return audit.run_entry("session-1", DATABRICKS, "19803075", "Phase 2", "abc1234", inputs, run["result"], NOW)


class TestIdentity(unittest.TestCase):
    def test_databricks_forwarded_headers_any_case(self):
        who = audit.identity_from_headers(
            {"X-Forwarded-Email": "jane.analyst@example.com", "x-forwarded-preferred-username": "jane.analyst"}
        )
        self.assertEqual(who, DATABRICKS)
        self.assertEqual(who.label, "jane.analyst@example.com")

    def test_no_headers_is_local_with_the_os_user(self):
        with mock.patch("core.audit.getpass.getuser", return_value="localdev"), mock.patch.dict(os.environ, {}, clear=True):
            for headers in (None, {}, {"Host": "localhost:8501"}):
                self.assertEqual(audit.identity_from_headers(headers), audit.Identity(None, "localdev", local=True))

    def test_no_headers_on_databricks_is_unknown_not_local(self):
        # If the forwarded headers ever go missing on Databricks, the user
        # must not count as local -- that would show everyone the audit log.
        with mock.patch.dict(os.environ, {"DATABRICKS_APP_NAME": "fast-reconciler"}):
            who = audit.identity_from_headers({})
        self.assertEqual(who, audit.Identity(None, None, local=False))
        self.assertEqual(who.label, "unknown")
        self.assertFalse(audit.can_view(who, None))

    def test_viewers(self):
        local = audit.Identity(None, "localdev", local=True)
        self.assertTrue(audit.can_view(local, None))  # unset: local only
        self.assertFalse(audit.can_view(DATABRICKS, ""))
        self.assertTrue(audit.can_view(DATABRICKS, "someone@example.com, Jane.Analyst@Example.com"))
        self.assertTrue(audit.can_view(DATABRICKS, "jane.analyst"))  # a username works too
        self.assertFalse(audit.can_view(DATABRICKS, "someone@example.com"))
        self.assertFalse(audit.can_view(local, "someone@example.com"))  # once set, local users must be listed

    def test_app_version_override(self):
        audit.app_version.cache_clear()
        try:
            with mock.patch.dict(os.environ, {"APP_VERSION": "release-7"}):
                self.assertEqual(audit.app_version(), "release-7")
        finally:
            audit.app_version.cache_clear()


class TestEntries(unittest.TestCase):
    def test_access_entry(self):
        entry = audit.access_entry("session-1", DATABRICKS, "Overview", "abc1234", NOW)
        self.assertEqual(
            entry,
            {
                "kind": "access",
                "session_id": "session-1",
                "timestamp_utc": "2026-09-02T14:30:05+00:00",
                "email": "jane.analyst@example.com",
                "username": "jane.analyst",
                "local": False,
                "first_page": "Overview",
                "app_version": "abc1234",
            },
        )

    def test_run_entry_records_inputs_and_summary(self):
        entry = _run_entry()
        self.assertTrue(entry["run_id"].startswith("20260902-143005-"))
        self.assertEqual((entry["account"], entry["phase"], entry["email"]), ("19803075", "Phase 2", "jane.analyst@example.com"))

        cadency, bank = entry["inputs"]
        self.assertEqual(cadency["sha256"], hashlib.sha256(CADENCY_BYTES).hexdigest())
        self.assertEqual((cadency["name"], cadency["sheet"], cadency["input_mode"], cadency["rows"]), ("cadency.xlsx", "Sheet1", "upload", 2))
        self.assertEqual(cadency["date_range"], {"column": "Post Date", "first": "2026-09-01", "last": "2026-09-02"})
        self.assertEqual((bank["input_mode"], bank["sheet"], bank["date_range"]["column"]), ("volume_path", None, "Date"))

        summary = entry["summary"]
        self.assertEqual(summary["status_counts"]["RECONCILED"], 1)
        self.assertEqual(summary["status_counts"]["DOES NOT RECONCILE"], 1)
        self.assertEqual(summary["status_counts"]["PENDING"], 0)  # every status listed, zeros included
        self.assertEqual(summary["net_difference"], -10.0)

    def test_run_entry_holds_no_transaction_rows(self):
        text = json.dumps(_run_entry(), default=str)
        for amount in ("125.5", "80.0", "70.0"):
            self.assertNotIn(amount, text)
        self.assertNotIn("CHKD", text)

    def test_date_range_for_each_kind_of_input(self):
        sap = pd.DataFrame({"Document Date": ["2026-09-03", "2026-09-01"]})
        dcu_without_dates = pd.DataFrame({"Certificate Number": ["C1"]})
        headerless_bank = pd.DataFrame(
            [[datetime(2026, 9, 4), "BANK1", "0000000001", 10.0, "+301"]],
            columns=[datetime(2026, 9, 3), "BANK1", "0000000001", 5.0, "+301"],
        )
        self.assertEqual(audit.date_range("sap", sap), {"column": "Document Date", "first": "2026-09-01", "last": "2026-09-03"})
        self.assertIsNone(audit.date_range("dcu", dcu_without_dates))
        self.assertEqual(audit.date_range("bank", headerless_bank)["last"], "2026-09-04")

    def test_phase3_records_only_the_count_and_total_of_items_to_research(self):
        result = Phase1Result("19803075", [DailyResult(date(2026, 9, 1), "p", "A", 1.0, "B", 1.0, ReconStatus.RECONCILED)], None, None)
        self.assertNotIn("items_to_research", audit.result_summary(result))
        result.exceptions = [
            Phase3Finding(FINDING_NO_BANK_RECEIPT, date(2026, 9, 3), date(2026, 9, 3), -88.88, "reclaim certificate C1 ..."),
            Phase3Finding(FINDING_NOT_IN_CADENCY, date(2026, 9, 10), date(2026, 9, 10), 250.00, "bank line ..."),
        ]
        summary = audit.result_summary(result)
        self.assertEqual(summary["items_to_research"], {"count": 2, "total": 161.12})
        self.assertNotIn("certificate", json.dumps(summary))  # no item detail in the log


class TestStorage(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_each_entry_gets_its_own_file_in_its_own_folder(self):
        access = audit.access_entry("session-1", DATABRICKS, "Overview", "abc1234", NOW)
        run = _run_entry()
        access_path = Path(audit.write_entry(access, self.base))
        run_path = Path(audit.write_entry(run, self.base))
        self.assertEqual(access_path.parent, self.base / "access" / "2026-09")
        self.assertEqual(run_path, self.base / "runs" / "2026-09" / f"{run['run_id']}.json")
        self.assertEqual(json.loads(run_path.read_text(encoding="utf-8")), json.loads(json.dumps(run, default=str)))

    def test_audit_log_dir_environment_variable(self):
        with mock.patch.dict(os.environ, {"AUDIT_LOG_DIR": str(self.base / "volume")}):
            self.assertEqual(audit.log_dir(), str(self.base / "volume"))
            audit.write_entry(audit.access_entry("s", DATABRICKS, "Overview", "v", NOW))
        self.assertEqual(len(list((self.base / "volume" / "access" / "2026-09").glob("*.json"))), 1)
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(audit.log_dir(), audit.DEFAULT_LOG_DIR)

    def test_failed_write_returns_the_error_instead_of_raising(self):
        blocker = self.base / "not-a-folder"
        blocker.write_text("x")
        error = audit.try_write(audit.access_entry("s", DATABRICKS, "Overview", "v", NOW), blocker)
        self.assertIsNotNone(error)
        self.assertIn("Error", error)
        self.assertIsNone(audit.try_write(audit.access_entry("s", DATABRICKS, "Overview", "v", NOW), self.base))

    def test_never_overwrites_an_entry(self):
        entry = audit.access_entry("s", DATABRICKS, "Overview", "v", NOW)
        audit.write_entry(entry, self.base)
        self.assertIsNotNone(audit.try_write(entry, self.base))

    def test_read_newest_first_and_count_unreadable_files(self):
        for minute, session in ((1, "older"), (9, "newer"), (5, "middle")):
            audit.write_entry(audit.access_entry(session, DATABRICKS, "Overview", "v", NOW.replace(minute=minute)), self.base)
        (self.base / "access" / "2026-09" / "broken.json").write_text("{not json")
        entries, unreadable = audit.read_entries("access", self.base)
        self.assertEqual([e["session_id"] for e in entries], ["newer", "middle", "older"])
        self.assertEqual(unreadable, 1)
        self.assertEqual(audit.read_entries("runs", self.base), ([], 0))  # no folder yet

    def test_recent_months_and_reading_only_those(self):
        self.assertEqual(audit.recent_months(NOW), ["2026-09", "2026-08"])
        self.assertEqual(audit.recent_months(datetime(2027, 1, 15, tzinfo=timezone.utc)), ["2027-01", "2026-12"])
        for when, session in ((datetime(2026, 7, 31, tzinfo=timezone.utc), "july"), (NOW.replace(month=8), "august"), (NOW, "september")):
            audit.write_entry(audit.access_entry(session, DATABRICKS, "Overview", "v", when), self.base)
        recent, _ = audit.read_entries("access", self.base, audit.recent_months(NOW))
        everything, _ = audit.read_entries("access", self.base)
        self.assertEqual([e["session_id"] for e in recent], ["september", "august"])
        self.assertEqual([e["session_id"] for e in everything], ["september", "august", "july"])


class TestVolumeStorage(unittest.TestCase):
    """The same storage on a /Volumes/ path, through the fake files client --
    what the deployed app does, where /Volumes isn't mounted."""

    BASE = "/Volumes/catalog/schema/audit_log"

    def setUp(self):
        self.fake = FakeFiles()
        volume_files.set_files_client(self.fake)
        self.addCleanup(volume_files.set_files_client, None)

    def test_writes_go_through_the_files_api_without_overwriting(self):
        run = _run_entry()
        path = audit.write_entry(run, self.BASE)
        self.assertEqual(path, f"{self.BASE}/runs/2026-09/{run['run_id']}.json")
        self.assertEqual(self.fake.uploads, [(path, False)])
        self.assertEqual(json.loads(self.fake.files[path]), json.loads(json.dumps(run, default=str)))
        self.assertIsNotNone(audit.try_write(run, self.BASE))  # second write of the same entry refused
        self.assertEqual(len(self.fake.files), 1)

    def test_audit_log_dir_keeps_forward_slashes(self):
        with mock.patch.dict(os.environ, {"AUDIT_LOG_DIR": self.BASE}):
            self.assertEqual(audit.log_dir(), self.BASE)
            path = audit.write_entry(audit.access_entry("s", DATABRICKS, "Overview", "v", NOW))
        self.assertTrue(path.startswith(f"{self.BASE}/access/2026-09/"), path)

    def test_read_newest_first_by_month_and_count_unreadable(self):
        for when, session in ((datetime(2026, 7, 31, tzinfo=timezone.utc), "july"), (NOW.replace(month=8), "august"), (NOW, "september"), (NOW.replace(minute=1), "earlier")):
            audit.write_entry(audit.access_entry(session, DATABRICKS, "Overview", "v", when), self.BASE)
        volume_files.write_bytes(f"{self.BASE}/access/2026-09/broken.json", b"{not json")
        everything, unreadable = audit.read_entries("access", self.BASE)
        self.assertEqual([e["session_id"] for e in everything], ["september", "earlier", "august", "july"])
        self.assertEqual(unreadable, 1)
        recent, _ = audit.read_entries("access", self.BASE, audit.recent_months(NOW))
        self.assertEqual([e["session_id"] for e in recent], ["september", "earlier", "august"])
        self.assertEqual(audit.read_entries("runs", self.BASE), ([], 0))  # no folder yet

    def test_listing_errors_reach_the_page(self):
        audit.write_entry(audit.access_entry("s", DATABRICKS, "Overview", "v", NOW), self.BASE)
        self.fake.denied.add(f"{self.BASE}/access")
        with self.assertRaises(PermissionDenied):
            audit.read_entries("access", self.BASE)


class TestViews(unittest.TestCase):
    def test_filters(self):
        entries = [
            {"email": "a@example.com", "account": "19803075", "phase": "Phase 1"},
            {"email": "b@example.com", "account": "19803075", "phase": "Phase 2"},
            {"username": "localdev", "account": "99999999", "phase": "Phase 2"},
        ]
        self.assertEqual(len(audit.filter_entries(entries)), 3)
        self.assertEqual(len(audit.filter_entries(entries, users=["b@example.com", "localdev"])), 2)
        self.assertEqual(len(audit.filter_entries(entries, accounts=["19803075"], phases=["Phase 2"])), 1)

    def test_tables(self):
        run = _run_entry()
        runs = audit.runs_frame([run])
        self.assertEqual(runs.loc[0, "Inputs"], "cadency.xlsx, treasury.csv")
        self.assertEqual(runs.loc[0, "Statuses"], "RECONCILED 1 · DOES NOT RECONCILE 1")
        access = audit.access_frame([audit.access_entry("s", audit.Identity(None, "localdev", True), "Phase 1", "v", NOW)])
        self.assertEqual((access.loc[0, "User"], access.loc[0, "Where"]), ("localdev", "Local"))

    def test_run_log_sheet_is_the_same_record(self):
        run = _run_entry()
        sheet = dict(audit.run_log_frame(run).itertuples(index=False, name=None))
        self.assertEqual(sheet["run_id"], run["run_id"])
        self.assertEqual(sheet["inputs.1.name"], "cadency.xlsx")
        self.assertEqual(sheet["inputs.2.sha256"], hashlib.sha256(BANK_BYTES).hexdigest())
        self.assertEqual(sheet["inputs.2.sheet"], "")
        self.assertEqual(sheet["summary.status_counts.DOES NOT RECONCILE"], 1)
        self.assertEqual(sheet["summary.net_difference"], -10.0)


if __name__ == "__main__":
    unittest.main()
