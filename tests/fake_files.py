"""An in-memory stand-in for the Databricks SDK's WorkspaceClient().files,
so tests of Volume paths never call Databricks (and don't need the SDK).

It copies the parts of the real behaviour the app relies on: upload refuses
to replace an existing file unless overwrite=True, missing paths raise an
error class named NotFound (core.volume_files matches on the name), and
directory entries' paths end in "/". It also rejects backslashes, so a
Windows-style path reaching the Files API fails the test."""

from __future__ import annotations

import io
import posixpath
from types import SimpleNamespace


class NotFound(Exception):
    pass


class AlreadyExists(Exception):
    pass


class PermissionDenied(Exception):
    pass


class FakeFiles:
    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.dirs: set[str] = set()
        self.uploads: list[tuple[str, bool]] = []  # (path, overwrite) per upload call
        self.denied: set[str] = set()  # folders that refuse to be listed

    @staticmethod
    def _check(path: str) -> str:
        assert "\\" not in path, f"backslash in a Volume path: {path!r}"
        assert path.startswith("/Volumes/"), f"not a Volume path: {path!r}"
        return path.rstrip("/")

    def create_directory(self, path: str) -> None:
        path = self._check(path)
        while path not in ("/Volumes", ""):
            self.dirs.add(path)
            path = posixpath.dirname(path)

    def upload(self, path: str, contents, overwrite: bool = False) -> None:
        path = self._check(path)
        self.uploads.append((path, overwrite))
        if path in self.files and not overwrite:
            raise AlreadyExists(f"{path} already exists")
        if posixpath.dirname(path) not in self.dirs:
            raise NotFound(f"no folder for {path}")
        self.files[path] = contents.read()

    def download(self, path: str):
        path = self._check(path)
        if path not in self.files:
            raise NotFound(path)
        return SimpleNamespace(contents=io.BytesIO(self.files[path]))

    def list_directory_contents(self, path: str):
        path = self._check(path)
        if path in self.denied:
            raise PermissionDenied(path)
        if path not in self.dirs:
            raise NotFound(path)
        for d in sorted(self.dirs):
            if posixpath.dirname(d) == path:
                yield SimpleNamespace(name=posixpath.basename(d), path=d + "/", is_directory=True)
        for f in sorted(self.files):
            if posixpath.dirname(f) == path:
                yield SimpleNamespace(name=posixpath.basename(f), path=f, is_directory=False)

    def get_metadata(self, path: str):
        path = self._check(path)
        if path in self.dirs:
            raise ValueError("not a file")  # the real API's error for a folder isn't NotFound
        if path not in self.files:
            raise NotFound(path)
        return SimpleNamespace(content_length=len(self.files[path]))

    def get_directory_metadata(self, path: str):
        path = self._check(path)
        if path not in self.dirs:
            raise NotFound(path)
        return None
