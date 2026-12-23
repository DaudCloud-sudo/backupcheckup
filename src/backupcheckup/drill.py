"""Recovery drill: resolve snapshot -> restore into a fresh directory -> verify.

Stages run in order and stop at the first execution error. Any execution
error yields exit 2; recovery problems found by the checks yield exit 1.
The run directory is always new (mkdtemp) so nothing existing is touched,
and restic is called read-only (--no-lock).
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from backupcheckup.checks import (
    NOT_RUN,
    list_extra_files,
    validate_contract_path,
    verify_entry,
)
from backupcheckup.manifest import Manifest
from backupcheckup.restic import Restic, ResticError, redact_repository

STAGE_PASSED = "passed"
STAGE_ERROR = "error"
STAGE_SKIPPED = "skipped"
STAGES = ("preflight", "resolve_snapshot", "restore", "locate_payload", "verify")

QUICK_CALL_TIMEOUT = 120.0


class DrillError(Exception):
    """An execution error that stops the drill."""


@dataclass
class DrillOutcome:
    run_dir: Path | None = None
    payload_root: Path | None = None
    snapshot: dict | None = None
    restic_version: str | None = None
    results: list = field(default_factory=list)
    extra_files: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    stages: list = field(default_factory=list)
    error: str | None = None
    cleanup: str = NOT_RUN

    def drill_section(self, restic: Restic, requested: str) -> dict:
        return {
            "repository": redact_repository(restic.repository),
            "requested_snapshot": requested,
            "snapshot": self.snapshot,
            "restic": {"binary": restic.binary, "version": self.restic_version},
            "run_dir": None if self.run_dir is None else str(self.run_dir),
            "stages": self.stages,
            "cleanup": self.cleanup,
        }


def _is_real_dir(path: Path) -> bool:
    try:
        return stat.S_ISDIR(path.lstat().st_mode)
    except OSError:
        return False


def _real_subdir(base: Path, relative: str) -> Path | None:
    """Return base/relative if every component is a real directory."""
    path = base
    for part in relative.split("/"):
        path = path / part
        if not _is_real_dir(path):
            return None
    return path


def locate_payload(
    restore_target: Path, snapshot_paths: list[str], payload_subdir: str | None
) -> Path:
    """Find the restored copy of the backed-up directory.

    restic recreates either the full original path or only its last
    component, depending on how the backup was taken. Ambiguity is an error.
    """
    if payload_subdir is not None:
        validate_contract_path(payload_subdir)
        found = _real_subdir(restore_target, payload_subdir)
        if found is None:
            raise DrillError(
                f"--payload-subdir {payload_subdir!r} is not a directory in the restore"
            )
        return found
    if len(snapshot_paths) != 1:
        raise DrillError(
            f"snapshot has {len(snapshot_paths)} backup paths {snapshot_paths}; "
            "choose one with --payload-subdir"
        )
    original = snapshot_paths[0].strip("/")
    candidates = []
    for rel in dict.fromkeys([original, original.rsplit("/", 1)[-1]]):
        if rel and _real_subdir(restore_target, rel) is not None:
            candidates.append(rel)
    if len(candidates) != 1:
        problem = "not found" if not candidates else f"ambiguous: {candidates}"
        raise DrillError(
            f"restored copy of {snapshot_paths[0]} {problem} under {restore_target}; "
            "use --payload-subdir"
        )
    return restore_target / candidates[0]


def remove_tree(path: Path) -> None:
    """Remove a tree even if it contains read-only or unreadable directories."""
    if not path.is_symlink():  # rmtree refuses a symlink; never chmod its target
        os.chmod(path, stat.S_IRWXU)
    for current, names, _ in os.walk(path):  # each level before its children
        for name in names:
            child = os.path.join(current, name)
            if not os.path.islink(child):
                os.chmod(child, stat.S_IRWXU)
    shutil.rmtree(path)


RUN_DIR_RE = re.compile(r"^drill-\d{8}T\d{6}-[a-z0-9_]{8}$")


def prune_runs(workdir: Path, keep: int, current: Path | None) -> list[str]:
    """Delete all but the newest ``keep`` run directories in ``workdir``.

    Only direct children that are real directories named like the ones this
    tool creates are considered; anything else is never touched. The current
    run is always kept. Returns warnings for runs that could not be removed.
    """
    runs = []
    for child in workdir.iterdir():
        if RUN_DIR_RE.fullmatch(child.name) and _is_real_dir(child):
            runs.append(child)
    runs.sort(key=lambda path: path.name)  # names start with a timestamp
    # Compare names: 'current' may be absolute while 'workdir' is relative.
    keep_set = {run.name for run in runs[-keep:]} if keep > 0 else set()
    if current is not None:
        keep_set.add(current.name)
    warnings = []
    for run in runs:
        if run.name in keep_set:
            continue
        try:
            remove_tree(run)
        except OSError as exc:
            warnings.append(f"retention: could not remove {run}: {exc}")
    return warnings


def _remove_restore(outcome: DrillOutcome) -> None:
    target = outcome.run_dir / "restore"
    try:
        if target.exists():
            remove_tree(target)
        outcome.cleanup = "removed"
    except OSError as exc:
        outcome.cleanup = "failed"
        if outcome.error is None:
            outcome.error = f"cleanup failed: could not remove {target}: {exc}"


def run_drill(
    *,
    restic: Restic,
    manifest: Manifest,
    snapshot_ref: str,
    workdir: Path,
    timeout: float,
    payload_subdir: str | None = None,
    cleanup: bool = False,
    keep: int | None = None,
) -> DrillOutcome:
    outcome = DrillOutcome()
    pending = list(STAGES)

    def stage(name: str, func):
        pending.remove(name)
        start = time.monotonic()
        record = {"name": name, "status": STAGE_PASSED, "duration_seconds": 0.0}
        outcome.stages.append(record)
        try:
            value = func()
        except (DrillError, ResticError, OSError) as exc:
            record["status"] = STAGE_ERROR
            record["detail"] = str(exc)
            result = getattr(exc, "result", None)
            if result is not None:
                record["restic"] = result.to_dict()
            raise DrillError(f"stage {name}: {exc}") from None
        finally:
            record["duration_seconds"] = round(time.monotonic() - start, 3)
        return value

    def preflight():
        if not workdir.is_dir():
            raise DrillError(f"--workdir is not a directory: {workdir}")
        outcome.restic_version = restic.version(min(timeout, QUICK_CALL_TIMEOUT))
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())  # UTC: sorts reliably
        outcome.run_dir = Path(tempfile.mkdtemp(prefix=f"drill-{stamp}-", dir=workdir))

    def resolve():
        snap, _ = restic.snapshot(snapshot_ref, min(timeout, QUICK_CALL_TIMEOUT))
        outcome.snapshot = snap.to_dict()
        return snap

    try:
        stage("preflight", preflight)
        snap = stage("resolve_snapshot", resolve)
        target = outcome.run_dir / "restore"
        stage("restore", lambda: restic.restore(snap.id, str(target), timeout))
        outcome.payload_root = stage(
            "locate_payload", lambda: locate_payload(target, snap.paths, payload_subdir)
        )

        def verify():
            for entry in manifest.entries:
                outcome.results.extend(verify_entry(outcome.payload_root, entry))
            extras, warnings = list_extra_files(outcome.payload_root, manifest.paths)
            outcome.extra_files, outcome.warnings = extras, warnings

        stage("verify", verify)
    except DrillError as exc:
        outcome.error = str(exc)
    finally:
        for name in pending:
            outcome.stages.append(
                {"name": name, "status": STAGE_SKIPPED, "duration_seconds": 0.0}
            )
        # Also after an unexpected failure: restored data must not stay behind.
        if cleanup and outcome.run_dir is not None:
            _remove_restore(outcome)

    if keep is not None and workdir.is_dir():
        try:
            outcome.warnings.extend(prune_runs(workdir, keep, outcome.run_dir))
        except OSError as exc:
            outcome.warnings.append(f"retention: could not list {workdir}: {exc}")
    return outcome
