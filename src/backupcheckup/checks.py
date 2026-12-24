"""File checks: presence, regular-file type, SHA-256 content and mode.

The payload root is trusted and the restore tree must stay unchanged during
verification. Files are opened without following symlinks.
"""

from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from backupcheckup.manifest import ManifestEntry

PASSED = "passed"
FAILED = "failed"
ERROR = "error"
NOT_RUN = "not_run"

CHECK_PRESENCE = "required_file"
CHECK_CONTENT = "sha256"
CHECK_MODE = "mode"
CHECK_APP = "app_running"
CHECK_DOCUMENT = "served_sha256"

_CHUNK_SIZE = 1024 * 1024


def validate_contract_path(relative_path: str) -> list[str]:
    """Return the components of a safe relative contract path.

    Reject absolute paths, empty, ``.`` or ``..`` components and NUL bytes.
    """
    if not isinstance(relative_path, str) or "\0" in relative_path:
        raise ValueError(f"Invalid contract path: {relative_path!r}")
    parts = relative_path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Invalid contract path: {relative_path!r}")
    return parts


def required_file(payload_root: Path, relative_path: str) -> Path:
    """Return a required regular file, rejecting unsafe paths and links.

    Raise FileNotFoundError for a missing component and ValueError for an
    invalid path or unsupported file type. Other filesystem errors propagate.
    """
    parts = validate_contract_path(relative_path)

    path = payload_root
    for component in parts[:-1]:
        path = path / component
        if not stat.S_ISDIR(path.lstat().st_mode):
            raise ValueError(f"Expected a directory without following links: {path}")

    path = path / parts[-1]
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"Expected a regular file without following links: {path}")
    return path


def sha256_file(path: Path) -> str:
    """Return the SHA-256 hex digest of a file, refusing to follow a symlink."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    digest = hashlib.sha256()
    with os.fdopen(fd, "rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def format_mode(mode: int) -> str:
    return f"{mode:04o}"


@dataclass(frozen=True)
class CheckResult:
    path: str
    check: str
    status: str
    expected: str | None = None
    actual: str | None = None
    detail: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def _not_run(path: str, reason: str) -> list[CheckResult]:
    return [
        CheckResult(path, CHECK_CONTENT, NOT_RUN, detail=reason),
        CheckResult(path, CHECK_MODE, NOT_RUN, detail=reason),
    ]


def verify_entry(payload_root: Path, entry: ManifestEntry) -> list[CheckResult]:
    """Run the presence, content and mode checks for one manifest entry.

    A verification problem is ``failed``. A check that could not be carried
    out (for example permission denied) is ``error``. Checks that depend on a
    failed presence check are ``not_run``.
    """
    rel = entry.path
    try:
        path = required_file(payload_root, rel)
    except FileNotFoundError:
        return [
            CheckResult(rel, CHECK_PRESENCE, FAILED, detail="missing"),
            *_not_run(rel, "required file is missing"),
        ]
    except ValueError as exc:
        return [
            CheckResult(rel, CHECK_PRESENCE, FAILED, detail=str(exc)),
            *_not_run(rel, "required file is not a regular file"),
        ]
    except OSError as exc:
        return [
            CheckResult(rel, CHECK_PRESENCE, ERROR, detail=f"cannot inspect: {exc}"),
            *_not_run(rel, "required file could not be inspected"),
        ]

    results = [CheckResult(rel, CHECK_PRESENCE, PASSED)]

    try:
        actual_digest = sha256_file(path)
    except OSError as exc:
        results.append(
            CheckResult(
                rel,
                CHECK_CONTENT,
                ERROR,
                expected=entry.sha256,
                detail=f"cannot read: {exc}",
            )
        )
    else:
        results.append(
            CheckResult(
                rel,
                CHECK_CONTENT,
                PASSED if actual_digest == entry.sha256 else FAILED,
                expected=entry.sha256,
                actual=actual_digest,
            )
        )

    expected_mode = format_mode(entry.mode)
    try:
        actual_mode = stat.S_IMODE(path.lstat().st_mode)
    except OSError as exc:
        results.append(
            CheckResult(
                rel,
                CHECK_MODE,
                ERROR,
                expected=expected_mode,
                detail=f"cannot inspect: {exc}",
            )
        )
    else:
        results.append(
            CheckResult(
                rel,
                CHECK_MODE,
                PASSED if actual_mode == entry.mode else FAILED,
                expected=expected_mode,
                actual=format_mode(actual_mode),
            )
        )
    return results


def _entry_type(path: Path) -> str:
    try:
        mode = path.lstat().st_mode
    except OSError:
        return "unknown"
    if stat.S_ISLNK(mode):
        return "symlink"
    if stat.S_ISREG(mode):
        return "file"
    if stat.S_ISDIR(mode):
        return "directory"
    return "other"


def list_extra_files(
    payload_root: Path, expected_paths: set[str]
) -> tuple[list[dict], list[str]]:
    """List entries under the payload root that the manifest does not name.

    Extras are informational: they never fail verification. Symlinked
    directories are listed but not followed. Directories that cannot be read
    are reported as warnings because the listing is then incomplete.
    """
    extras: list[dict] = []
    warnings: list[str] = []

    def on_error(exc: OSError) -> None:
        warnings.append(f"could not list {exc.filename}: {exc.strerror}")

    for current, dirnames, filenames in os.walk(
        payload_root, onerror=on_error, followlinks=False
    ):
        base = Path(current)
        rel_base = base.relative_to(payload_root)
        for name in dirnames:
            if (base / name).is_symlink():
                extras.append({"path": (rel_base / name).as_posix(), "type": "symlink"})
        for name in filenames:
            rel = (rel_base / name).as_posix()
            if rel not in expected_paths:
                extras.append({"path": rel, "type": _entry_type(base / name)})
    extras.sort(key=lambda item: item["path"])
    return extras, warnings
