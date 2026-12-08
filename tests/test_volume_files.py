"""Unit tests for core.volume_files. Volume paths use the in-memory fake
files client (tests/fake_files.py), so nothing calls Databricks; local
paths use a temporary folder."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from core import volume_files as vf
from tests.fake_files import AlreadyExists, FakeFiles, PermissionDenied

VOL = "/Volumes/catalog/schema/volume"


class _NoClient:
    """Fails the test if anything asks for the Files API."""

    def __getattr__(self, name):
        raise AssertionError(f"local path reached the Files API ({name})")


class TestPaths(unittest.TestCase):
    def test_is_volume_path(self):
        self.assertTrue(vf.is_volume_path(f"{VOL}/file.xlsx"))
        self.assertTrue(vf.is_volume_path("\\Volumes\\catalog\\schema\\volume\\file.xlsx"))
        for path in ("/Volumesx/file", "C:/Volumes/file", "dbfs:/Volumes/a/b", "audit_log", "/tmp/audit"):
            self.assertFalse(vf.is_volume_path(path), path)

    def test_join_and_basename(self):
        self.assertEqual(vf.join(VOL, "access", "2026-09", "e.json"), f"{VOL}/access/2026-09/e.json")
        self.assertEqual(vf.join(VOL + "/", "runs"), f"{VOL}/runs")
        self.assertEqual(vf.basename(f"{VOL}/in/file.xlsx"), "file.xlsx")
        local = os.path.join("some", "folder")
        self.assertEqual(vf.join(local, "x.json"), os.path.join("some", "folder", "x.json"))
        self.assertEqual(vf.basename(os.path.join("some", "file.csv")), "file.csv")


class TestLocal(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        vf.set_files_client(_NoClient())
        self.addCleanup(vf.set_files_client, None)

    def test_write_read_list_exists(self):
        path = vf.join(self.base, "a", "b", "x.json")
        self.assertFalse(vf.exists(path))
        vf.write_bytes(path, b"one")  # creates a/b
        self.assertTrue(vf.exists(path))
        self.assertTrue(vf.exists(vf.join(self.base, "a")))
        self.assertEqual(vf.read_bytes(path), b"one")
        self.assertEqual(vf.list_dir(vf.join(self.base, "a")), [vf.DirEntry("b", vf.join(self.base, "a", "b"), True)])
        self.assertEqual([(e.name, e.is_dir) for e in vf.list_dir(vf.join(self.base, "a", "b"))], [("x.json", False)])

    def test_never_overwrites_unless_asked(self):
        path = vf.join(self.base, "x.json")
        vf.write_bytes(path, b"one")
        with self.assertRaises(FileExistsError):
            vf.write_bytes(path, b"two")
        self.assertEqual(vf.read_bytes(path), b"one")
        vf.write_bytes(path, b"two", overwrite=True)
        self.assertEqual(vf.read_bytes(path), b"two")

    def test_missing_folder_lists_empty(self):
        self.assertEqual(vf.list_dir(vf.join(self.base, "nope")), [])


class TestVolume(unittest.TestCase):
    def setUp(self):
        self.fake = FakeFiles()
        vf.set_files_client(self.fake)
        self.addCleanup(vf.set_files_client, None)

    def test_write_goes_through_the_files_api(self):
        path = f"{VOL}/access/2026-09/x.json"
        vf.write_bytes(path, b"one")
        self.assertEqual(self.fake.files, {path: b"one"})
        self.assertEqual(self.fake.uploads, [(path, False)])  # never-overwrite by default
        self.assertEqual(vf.read_bytes(path), b"one")

    def test_never_overwrites_unless_asked(self):
        path = f"{VOL}/x.json"
        vf.write_bytes(path, b"one")
        with self.assertRaises(AlreadyExists):
            vf.write_bytes(path, b"two")
        self.assertEqual(vf.read_bytes(path), b"one")
        vf.write_bytes(path, b"two", overwrite=True)
        self.assertEqual(vf.read_bytes(path), b"two")

    def test_backslashes_become_slashes(self):
        vf.write_bytes("\\Volumes\\catalog\\schema\\volume\\x.json", b"one")
        self.assertIn(f"{VOL}/x.json", self.fake.files)

    def test_list_dir(self):
        vf.write_bytes(f"{VOL}/runs/2026-09/r1.json", b"{}")
        vf.write_bytes(f"{VOL}/runs/2026-08/r0.json", b"{}")
        self.assertEqual(
            [(e.name, e.is_dir) for e in vf.list_dir(f"{VOL}/runs")], [("2026-08", True), ("2026-09", True)]
        )  # names come back without the trailing "/" the API puts on folder paths
        self.assertEqual([e.name for e in vf.list_dir(f"{VOL}/runs/2026-09")], ["r1.json"])
        self.assertEqual(vf.list_dir(f"{VOL}/missing"), [])

    def test_list_dir_raises_other_errors(self):
        vf.write_bytes(f"{VOL}/runs/2026-09/r1.json", b"{}")
        self.fake.denied.add(f"{VOL}/runs")
        with self.assertRaises(PermissionDenied):
            vf.list_dir(f"{VOL}/runs")

    def test_exists(self):
        vf.write_bytes(f"{VOL}/in/file.xlsx", b"data")
        self.assertTrue(vf.exists(f"{VOL}/in/file.xlsx"))
        self.assertTrue(vf.exists(f"{VOL}/in"))
        self.assertFalse(vf.exists(f"{VOL}/in/other.xlsx"))

    def test_read_missing_raises(self):
        with self.assertRaises(Exception) as caught:
            vf.read_bytes(f"{VOL}/nope.xlsx")
        self.assertEqual(type(caught.exception).__name__, "NotFound")


if __name__ == "__main__":
    unittest.main()
