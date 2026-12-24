"""Recovery drill: resolve snapshot -> restore into a fresh directory -> verify.

Stages run in order and stop at the first execution error. Any execution
error yields exit 2; recovery problems found by the checks yield exit 1.
The run directory is always new (mkdtemp) so nothing existing is touched,
and restic is called read-only (--no-lock).
"""

from __future__ import annotations

import fcntl
import os
import re
import shutil
import stat
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from backupcheckup.checks import (
    CHECK_PRESENCE,
    FAILED,
    NOT_RUN,
    list_extra_files,
    validate_contract_path,
    verify_entry,
)
from backupcheckup.manifest import Manifest
from backupcheckup.process import defer_termination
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
    lock: int | None = None

    def release(self) -> None:
        """Let other drills' retention remove this run again."""
        if self.lock is not None:
            os.close(self.lock)
            self.lock = None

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

    restic recreates as much of the original path as it was given: all of it
    (restic backup /srv/app), its end (restic backup app) or none, so that the
    restore directly holds the contents (cd /srv/app && restic backup .).
    Ambiguity is an error.
    """
    if payload_subdir == ".":
        return restore_target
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
    names = os.listdir(restore_target)
    parts = [part for part in snapshot_paths[0].split("/") if part]
    endings = ["/".join(parts[start:]) for start in range(len(parts))]
    found = [rel for rel in endings if os.path.lexists(restore_target / rel)]
    if names and not found:
        return restore_target
    # The backed-up path is the only thing in the restore. Anything next to it
    # means the contents were backed up and merely include the same name.
    if len(found) == 1 and names == [found[0].split("/")[0]]:
        payload = _real_subdir(restore_target, found[0])
        if payload is not None:
            return payload
        problem = "is not a directory"
    else:
        problem = f"is ambiguous: {', '.join(found)}" if found else "not found"
    raise DrillError(
        f"restored copy of {snapshot_paths[0]} {problem} under {restore_target}; "
        "choose it with --payload-subdir ('.' if the backup was made from inside "
        "the directory)"
    )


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


def _lock_run(run_dir: Path) -> int | None:
    """Mark a run as in use. None if the file system does not support it."""
    fd = os.open(run_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _in_use(run_dir: Path) -> bool:
    """Whether another drill, for example one started in parallel, is using it."""
    try:
        fd = os.open(run_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)
    return False


def prune_runs(workdir: Path, keep: int, current: Path | None) -> list[str]:
    """Delete all but the newest ``keep`` run directories in ``workdir``.

    Only direct children that are real directories named like the ones this
    tool creates are considered; anything else is never touched. The current
    run and runs still in progress are always kept. Returns warnings for runs
    that could not be removed.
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
        if run.name in keep_set or _in_use(run):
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
    host: str | None = None,
    path: str | None = None,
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
        outcome.lock = _lock_run(outcome.run_dir)

    def resolve():
        snap, _ = restic.snapshot(
            snapshot_ref, min(timeout, QUICK_CALL_TIMEOUT), host, path
        )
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
            presence = [r for r in outcome.results if r.check == CHECK_PRESENCE]
            if all(r.status == FAILED and r.detail == "missing" for r in presence):
                paths = ", ".join(snap.paths)
                outcome.warnings.append(
                    f"none of the listed files is in this backup of {paths} from "
                    f"host {snap.hostname or '?'}. Is it the right one? In a shared "
                    "repository, choose it with --host and --path"
                )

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
            with defer_termination():
                _remove_restore(outcome)

    if keep is not None and workdir.is_dir():
        try:
            outcome.warnings.extend(prune_runs(workdir, keep, outcome.run_dir))
        except OSError as exc:
            outcome.warnings.append(f"retention: could not list {workdir}: {exc}")
    return outcome
