"""Aggregate check results and write reports."""

from __future__ import annotations

import contextlib
import json
import os
import platform
import tempfile
from collections.abc import Iterable
from pathlib import Path

from backupcheckup import __version__
from backupcheckup.checks import ERROR, FAILED, NOT_RUN, PASSED, CheckResult

REPORT_SCHEMA_VERSION = 1

EXIT_PASSED = 0
EXIT_FAILED = 1
EXIT_ERROR = 2

STATUS_PASSED = "passed"
STATUS_FAILED = "failed"
STATUS_ERROR = "error"

# The file profile never checks these. They are reported so that a pass is
# never read as covering them.
NOT_COVERED = {
    "owner_group": NOT_RUN,
    "acl": NOT_RUN,
    "xattr": NOT_RUN,
    "selinux_label": NOT_RUN,
    "application_recovery": NOT_RUN,
}

# The application profile proves the listed documents, not the whole restore.
APP_NOT_COVERED = {
    "file_recovery": NOT_RUN,
    "unlisted_documents": NOT_RUN,
    "external_dependencies": NOT_RUN,
    "owner_group": NOT_RUN,
    "selinux_label": NOT_RUN,
}


def overall(results: Iterable[CheckResult]) -> tuple[str, int]:
    """Return (status, exit code): 0 passed, 1 failed, 2 error.

    error beats failed; a required check that did not run without an
    accompanying failure is an error; no checks at all is an error.
    """
    statuses = [result.status for result in results]
    if not statuses or ERROR in statuses:
        return STATUS_ERROR, EXIT_ERROR
    if FAILED in statuses:
        return STATUS_FAILED, EXIT_FAILED
    if NOT_RUN in statuses or any(s != PASSED for s in statuses):
        return STATUS_ERROR, EXIT_ERROR
    return STATUS_PASSED, EXIT_PASSED


def build_report(
    *,
    manifest_path: Path,
    manifest_sha256: str | None,
    fixture_version: str | None,
    payload_root: Path | None,
    snapshot_id: str | None,
    results: list[CheckResult],
    extra_files: list[dict],
    warnings: list[str],
    started_at: str,
    finished_at: str,
    duration_seconds: float,
    error: str | None = None,
    drill: dict | None = None,
    application: dict | None = None,
) -> dict:
    """Assemble the report. ``error`` marks an execution failure (exit 2)."""
    if error is not None:
        status, exit_code = STATUS_ERROR, EXIT_ERROR
    else:
        status, exit_code = overall(results)
    counts = {
        key: sum(1 for r in results if r.status == key)
        for key in (PASSED, FAILED, ERROR, NOT_RUN)
    }
    report = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "tool": {"name": "backupcheckup", "version": __version__},
        "scope": "file_recovery" if application is None else "application_recovery",
        "status": status,
        "exit_code": exit_code,
        "run": {
            "started_at": started_at,
            "finished_at": finished_at,
            "duration_seconds": round(duration_seconds, 6),
        },
        "environment": {
            "python": platform.python_version(),
            "platform": platform.platform(),
        },
        "snapshot_id": snapshot_id,
        "manifest": {
            "path": str(manifest_path),
            "sha256": manifest_sha256,
            "fixture_version": fixture_version,
        },
        "payload_root": None if payload_root is None else str(payload_root),
        "error": error,
        "summary": counts,
        "checks": [result.to_dict() for result in results],
        "extra_files": extra_files,
        "warnings": warnings,
        "not_covered": dict(NOT_COVERED if application is None else APP_NOT_COVERED),
    }
    if drill is not None:
        report["drill"] = drill
    if application is not None:
        report["application"] = application
    return report


def write_text_atomic(path: Path, text: str, mode: int | None = None) -> None:
    """Write text so readers see either the old file or the complete new one."""
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_name)
        raise


def write_json_atomic(path: Path, data: dict) -> None:
    write_text_atomic(path, json.dumps(data, indent=2) + "\n")
