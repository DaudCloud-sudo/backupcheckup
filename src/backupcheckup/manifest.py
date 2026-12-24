"""Versioned JSON manifest: the expected state recorded before backup.

Format (schema_version 1)::

    {
      "schema_version": 1,
      "fixture_version": "fixture-v1",
      "files": [
        {"path": "config/app.conf", "sha256": "<64 hex>", "mode": "0640"}
      ]
    }

Unknown keys, duplicate keys or paths, and invalid values are rejected.
"""

from __future__ import annotations

import hashlib
import json
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from backupcheckup.checks import (
    format_mode,
    required_file,
    sha256_file,
    validate_contract_path,
)

SCHEMA_VERSION = 1
MAX_MANIFEST_BYTES = 10 * 1024 * 1024

_TOP_KEYS = {"schema_version", "fixture_version", "files"}
_ENTRY_KEYS = {"path", "sha256", "mode"}
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MODE_RE = re.compile(r"^[0-7]{4}$")


class ManifestError(ValueError):
    """The manifest is unreadable, malformed or unsupported."""


@dataclass(frozen=True)
class ManifestEntry:
    path: str
    sha256: str
    mode: int


@dataclass(frozen=True)
class Manifest:
    fixture_version: str
    entries: tuple[ManifestEntry, ...]

    @property
    def paths(self) -> set[str]:
        return {entry.path for entry in self.entries}


def _reject_duplicate_keys(pairs: list) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ManifestError(f"duplicate key {key!r}")
        result[key] = value
    return result


def _reject_constant(name: str) -> None:
    raise ManifestError(f"unsupported JSON value {name}")


def check_keys(obj: dict, allowed: set[str], where: str) -> None:
    missing = allowed - obj.keys()
    unknown = obj.keys() - allowed
    if missing:
        raise ManifestError(f"{where}: missing key(s) {sorted(missing)}")
    if unknown:
        raise ManifestError(f"{where}: unknown key(s) {sorted(unknown)}")


def parse_manifest(data: object) -> Manifest:
    """Validate decoded JSON and return a Manifest."""
    if not isinstance(data, dict):
        raise ManifestError("manifest must be a JSON object")
    check_keys(data, _TOP_KEYS, "manifest")

    version = data["schema_version"]
    if type(version) is not int or version != SCHEMA_VERSION:
        raise ManifestError(
            f"unsupported schema_version {version!r}; expected {SCHEMA_VERSION}"
        )

    fixture_version = data["fixture_version"]
    if (
        not isinstance(fixture_version, str)
        or not fixture_version.strip()
        or len(fixture_version) > 200
    ):
        raise ManifestError("fixture_version must be a non-empty string")

    files = data["files"]
    if not isinstance(files, list) or not files:
        raise ManifestError("files must be a non-empty list")

    entries = []
    seen = set()
    for index, item in enumerate(files):
        where = f"files[{index}]"
        if not isinstance(item, dict):
            raise ManifestError(f"{where} must be an object")
        check_keys(item, _ENTRY_KEYS, where)
        path, digest, mode = item["path"], item["sha256"], item["mode"]
        try:
            validate_contract_path(path)
        except ValueError as exc:
            raise ManifestError(f"{where}: {exc}") from None
        if path in seen:
            raise ManifestError(f"{where}: duplicate path {path!r}")
        seen.add(path)
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            raise ManifestError(f"{where}: sha256 must be 64 lowercase hex digits")
        if not isinstance(mode, str) or not _MODE_RE.fullmatch(mode):
            raise ManifestError(f"{where}: mode must be 4 octal digits, e.g. '0644'")
        entries.append(ManifestEntry(path, digest, int(mode, 8)))

    return Manifest(fixture_version, tuple(entries))


def read_json_file(path: Path, what: str) -> tuple[object, str]:
    """Strictly decode a JSON file. Return the data and the file's SHA-256."""
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_MANIFEST_BYTES + 1)
    except OSError as exc:
        raise ManifestError(f"cannot read {what} {path}: {exc.strerror}") from None
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ManifestError(f"{what} {path} exceeds {MAX_MANIFEST_BYTES} bytes")
    try:
        data = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except UnicodeDecodeError:
        raise ManifestError(f"{what} {path} is not valid UTF-8") from None
    except json.JSONDecodeError as exc:
        raise ManifestError(f"{what} {path} is not valid JSON: {exc}") from None
    except RecursionError:
        raise ManifestError(f"{what} {path} is nested too deeply") from None
    return data, hashlib.sha256(raw).hexdigest()


def load_manifest(path: Path) -> tuple[Manifest, str]:
    """Read and validate a manifest file. Return it and its SHA-256."""
    data, digest = read_json_file(path, "manifest")
    return parse_manifest(data), digest


def create_manifest(
    source_root: Path, relative_paths: list[str], fixture_version: str
) -> dict:
    """Record expectations from the SOURCE tree, before it is backed up.

    Never run this against restored files: expectations computed from the
    data under test would make verification circular.
    """
    if not relative_paths:
        raise ManifestError("at least one path is required")
    files = []
    for rel in relative_paths:
        try:
            path = required_file(source_root, rel)
        except FileNotFoundError:
            raise ManifestError(f"source file not found: {rel}") from None
        except ValueError as exc:
            raise ManifestError(f"{rel}: {exc}") from None
        mode = stat.S_IMODE(path.lstat().st_mode)
        files.append(
            {"path": rel, "sha256": sha256_file(path), "mode": format_mode(mode)}
        )
    data = {
        "schema_version": SCHEMA_VERSION,
        "fixture_version": fixture_version,
        "files": files,
    }
    parse_manifest(data)  # the output must satisfy our own validator
    return data
