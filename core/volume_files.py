"""
File access that works both locally and inside a Databricks App.

Databricks Apps don't mount /Volumes, so ordinary file reads and writes to a
Unity Catalog Volume path fail inside the app (seen 2026-12-08:
"PermissionError: [Errno 13] Permission denied: '/Volumes'"). Paths under
/Volumes/ therefore go through the Files API in the Databricks SDK
(WorkspaceClient().files), which picks up the app's service principal
credentials automatically. Anything else uses the local filesystem, so
local runs and tests behave exactly as before.

The SDK is only imported the first time a /Volumes/ path is used, so local
runs don't need it installed. Tests swap in a fake with set_files_client().

Volume paths are always joined with "/" (posixpath), never with the OS
separator -- on Windows, Path("/Volumes/...") would turn them into
backslashes the Files API doesn't understand.
"""

from __future__ import annotations

import io
import os
import posixpath
from dataclasses import dataclass
from pathlib import Path

_files_client = None


@dataclass(frozen=True)
class DirEntry:
    name: str
    path: str
    is_dir: bool


def is_volume_path(path) -> bool:
    return str(path).replace("\\", "/").startswith("/Volumes/")


def _volume(path) -> str:
    return str(path).replace("\\", "/")


def join(base, *parts: str) -> str:
    """Join path parts with "/" for a Volume path, the OS separator otherwise."""
    if is_volume_path(base):
        return posixpath.join(_volume(base), *parts)
    return os.path.join(str(base), *parts)


def basename(path) -> str:
    return posixpath.basename(_volume(path)) if is_volume_path(path) else Path(path).name


def set_files_client(client) -> None:
    """Use this files client for Volume paths (tests pass a fake); None
    goes back to WorkspaceClient().files, created on first use."""
    global _files_client
    _files_client = client


def _files():
    global _files_client
    if _files_client is None:
        from databricks.sdk import WorkspaceClient  # only needed for Volume paths

        _files_client = WorkspaceClient().files
    return _files_client


def _is_not_found(error: Exception) -> bool:
    # The SDK raises databricks.sdk.errors.NotFound (or a subclass, e.g.
    # ResourceDoesNotExist); matched by name so tests don't need the SDK.
    return any(cls.__name__ == "NotFound" for cls in type(error).__mro__)


def write_bytes(path, data: bytes, overwrite: bool = False) -> None:
    """Write a file, creating its folder. overwrite=False never replaces an
    existing file: locally it raises FileExistsError; on a Volume the Files
    API refuses the upload."""
    if is_volume_path(path):
        path = _volume(path)
        files = _files()
        files.create_directory(posixpath.dirname(path))
        files.upload(path, io.BytesIO(data), overwrite=overwrite)
        return
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb" if overwrite else "xb") as f:
        f.write(data)


def read_bytes(path) -> bytes:
    if is_volume_path(path):
        return _files().download(_volume(path)).contents.read()
    return Path(path).read_bytes()


def list_dir(path) -> list[DirEntry]:
    """What's directly inside a folder; [] if the folder doesn't exist."""
    if is_volume_path(path):
        try:
            return [
                DirEntry(
                    (e.name or posixpath.basename(e.path.rstrip("/"))).rstrip("/"),
                    e.path,
                    bool(e.is_directory),
                )
                for e in _files().list_directory_contents(_volume(path))
            ]
        except Exception as e:
            if _is_not_found(e):
                return []
            raise
    if not os.path.isdir(path):
        return []
    with os.scandir(path) as entries:
        return [DirEntry(e.name, e.path, e.is_dir()) for e in entries]


def exists(path) -> bool:
    """True for an existing file or folder."""
    if not is_volume_path(path):
        return Path(path).exists()
    path = _volume(path)
    try:
        _files().get_metadata(path)  # a file?
        return True
    except Exception:
        pass  # not a file -- maybe a folder; asking for a folder's file metadata is an error too
    try:
        _files().get_directory_metadata(path)
        return True
    except Exception as e:
        if _is_not_found(e):
            return False
        raise
