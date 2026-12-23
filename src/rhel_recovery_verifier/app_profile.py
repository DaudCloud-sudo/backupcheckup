"""Versioned JSON application profile: how to start the restored app.

Format (schema_version 1)::

    {
      "schema_version": 1,
      "image": "registry.access.redhat.com/ubi9/python-312:latest",
      "mount": "/srv/app",
      "command": ["python3", "app/server.py"],
      "port": 8080,
      "documents": [
        {"url": "/documents/1", "path": "uploads/invoice.txt"}
      ]
    }

``path`` names a file in the manifest: the bytes the app serves at ``url``
must have the SHA-256 recorded there before the backup.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass
from pathlib import Path

from rhel_recovery_verifier.manifest import (
    Manifest,
    ManifestError,
    check_keys,
    read_json_file,
)

SCHEMA_VERSION = 1
MAX_DOCUMENTS = 50

_TOP_KEYS = {"schema_version", "image", "mount", "command", "port", "documents"}
_DOCUMENT_KEYS = {"url", "path"}
_IMAGE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,511}")
_MOUNT_RE = re.compile(r"(/[A-Za-z0-9._-]+)+")
_URL_RE = re.compile(r"/[!-\"$-~]{0,1023}")  # printable ASCII, no space, no '#'


@dataclass(frozen=True)
class Document:
    url: str
    path: str
    sha256: str


@dataclass(frozen=True)
class AppProfile:
    image: str
    mount: str
    command: tuple[str, ...]
    port: int
    documents: tuple[Document, ...]


def parse_app_profile(data: object, manifest: Manifest) -> AppProfile:
    """Validate decoded JSON against the manifest and return an AppProfile."""
    if not isinstance(data, dict):
        raise ManifestError("app profile must be a JSON object")
    check_keys(data, _TOP_KEYS, "app profile")

    version = data["schema_version"]
    if type(version) is not int or version != SCHEMA_VERSION:
        raise ManifestError(
            f"app profile: unsupported schema_version {version!r}; "
            f"expected {SCHEMA_VERSION}"
        )
    image = data["image"]
    if not isinstance(image, str) or not _IMAGE_RE.fullmatch(image):
        raise ManifestError("app profile: image must be a container image reference")
    mount = data["mount"]
    if (
        not isinstance(mount, str)
        or not _MOUNT_RE.fullmatch(mount)
        or posixpath.normpath(mount) != mount
    ):
        raise ManifestError(
            "app profile: mount must be an absolute path below / using only "
            "letters, digits, '.', '_', '-'"
        )
    command = data["command"]
    if not isinstance(command, list) or not all(
        isinstance(arg, str) and "\0" not in arg for arg in command
    ):
        raise ManifestError("app profile: command must be a list of strings")
    port = data["port"]
    if type(port) is not int or not 1 <= port <= 65535:
        raise ManifestError("app profile: port must be a number from 1 to 65535")

    items = data["documents"]
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_DOCUMENTS:
        raise ManifestError(
            f"app profile: documents must be a list of 1 to {MAX_DOCUMENTS} entries"
        )
    expected = {entry.path: entry.sha256 for entry in manifest.entries}
    documents = []
    seen = set()
    for index, item in enumerate(items):
        where = f"app profile: documents[{index}]"
        if not isinstance(item, dict):
            raise ManifestError(f"{where} must be an object")
        check_keys(item, _DOCUMENT_KEYS, where)
        url, path = item["url"], item["path"]
        if not isinstance(url, str) or not _URL_RE.fullmatch(url):
            raise ManifestError(
                f"{where}: url must start with '/' and be plain ASCII without "
                "spaces or '#'"
            )
        if url in seen:
            raise ManifestError(f"{where}: duplicate url {url!r}")
        seen.add(url)
        if not isinstance(path, str) or path not in expected:
            raise ManifestError(f"{where}: path {path!r} is not in the manifest")
        documents.append(Document(url, path, expected[path]))

    return AppProfile(image, mount, tuple(command), port, tuple(documents))


def load_app_profile(path: Path, manifest: Manifest) -> tuple[AppProfile, str]:
    """Read and validate an app profile. Return it and its SHA-256."""
    data, digest = read_json_file(path, "app profile")
    return parse_app_profile(data, manifest), digest
