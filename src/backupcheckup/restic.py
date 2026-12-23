"""Read-only restic adapter: version, snapshot lookup and restore.

Every call passes --no-lock, so a drill never writes to the repository.
Calls run through process.run_command: no password prompts, a hard timeout
and a bounded tail of captured output.
Credentials are passed through restic's own options/environment and are
never logged.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from backupcheckup.process import CommandResult, last_line, run_command

# restic's documented exit codes (restic >= 0.17, "Scripting" docs).
EXIT_MEANINGS = {
    10: "repository does not exist",
    11: "failed to lock repository",
    12: "wrong password or no key found",
    130: "interrupted",
}


_SNAPSHOT_ID_RE = re.compile(r"[0-9a-f]{64}")


class ResticError(Exception):
    """A restic call failed, timed out or returned unusable output."""

    def __init__(self, message: str, result: CommandResult | None = None):
        super().__init__(message)
        self.result = result


@dataclass
class Snapshot:
    id: str
    short_id: str
    time: str
    hostname: str
    paths: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "short_id": self.short_id,
            "time": self.time,
            "hostname": self.hostname,
            "paths": self.paths,
        }


def _message(stderr: str) -> str:
    last = last_line(stderr)
    try:  # restic --json reports errors as JSON objects
        message = json.loads(last).get("message")
    except (ValueError, AttributeError):
        return last
    return str(message) if message else last


def describe(result: CommandResult) -> str:
    if result.timed_out:
        return f"timed out after {result.duration_seconds:.1f}s"
    text = f"restic exit {result.returncode}"
    meaning = EXIT_MEANINGS.get(result.returncode or 0)
    if meaning:
        text += f" ({meaning})"
    last = _message(result.stderr_tail)
    return f"{text}: {last}" if last else text


def redact_repository(repository: str | None) -> str | None:
    """Hide user:password@ in repository URLs (rest:, s3:, sftp: ...)."""
    if repository is None:
        return None
    return re.sub(r"(?<=://)[^/@\s]+@", "***@", repository)


class Restic:
    def __init__(
        self,
        binary: str = "restic",
        repository: str | None = None,
        password_file: str | None = None,
    ):
        self.binary = binary
        self.repository = repository
        self.password_file = password_file

    def secret_files(self) -> list[Path]:
        """Files restic reads its password or repository location from."""
        names = (
            self.password_file or os.environ.get("RESTIC_PASSWORD_FILE"),
            os.environ.get("RESTIC_REPOSITORY_FILE"),
        )
        return [Path(name) for name in names if name]

    def local_repository(self) -> Path | None:
        """The repository directory, or None if it is remote or not found."""
        name = self.repository or os.environ.get("RESTIC_REPOSITORY") or ""
        path = Path(name[len("local:") :] if name.startswith("local:") else name)
        try:
            return path if name and path.is_dir() else None
        except OSError:
            return None

    def _base_args(self) -> list[str]:
        args = [self.binary, "--no-lock"]
        if self.repository is not None:
            args += ["--repo", self.repository]
        if self.password_file is not None:
            args += ["--password-file", self.password_file]
        return args

    def _public_args(self, args: list[str]) -> list[str]:
        """Command as recorded in reports: repository URL redacted."""
        shown = list(args)
        if "--repo" in shown:
            index = shown.index("--repo") + 1
            shown[index] = redact_repository(shown[index]) or ""
        return shown

    def run(
        self, extra: list[str], timeout: float, capture_stdout: bool = False
    ) -> CommandResult:
        args = self._base_args() + extra
        try:
            result = run_command(args, timeout, capture_stdout)
        except OSError as exc:
            raise ResticError(f"cannot run {self.binary}: {exc}") from None
        result.args = self._public_args(args)
        return result

    def version(self, timeout: float) -> str:
        result = self.run(["version"], timeout, capture_stdout=True)
        if not result.ok:
            raise ResticError(f"restic version: {describe(result)}", result)
        return result.stdout.strip().splitlines()[0] if result.stdout.strip() else ""

    def snapshot(
        self, ref: str, timeout: float, host: str | None = None, path: str | None = None
    ) -> tuple[Snapshot, CommandResult]:
        """Resolve a snapshot ID, prefix or 'latest' to exactly one snapshot."""
        filters = [f"--host={host}"] if host is not None else []
        filters += [f"--path={path}"] if path is not None else []
        result = self.run(
            ["snapshots", "--json", *filters, ref], timeout, capture_stdout=True
        )
        if not result.ok:
            raise ResticError(f"snapshot lookup: {describe(result)}", result)
        try:
            data = json.loads(result.stdout)
        except ValueError:
            raise ResticError(
                "snapshot lookup: restic returned invalid JSON", result
            ) from None
        if not isinstance(data, list) or len(data) != 1:
            count = len(data) if isinstance(data, list) else "unexpected"
            wanted = " ".join([repr(ref), *filters])
            raise ResticError(
                f"snapshot lookup: expected exactly one snapshot for {wanted}, "
                f"got {count}",
                result,
            )
        item = data[0]
        try:
            snap = Snapshot(
                id=str(item["id"]),
                short_id=str(item.get("short_id") or item["id"][:8]),
                time=str(item.get("time", "")),
                hostname=str(item.get("hostname", "")),
                paths=[str(p) for p in item.get("paths", [])],
            )
        except (KeyError, TypeError):
            raise ResticError(
                "snapshot lookup: unexpected JSON structure", result
            ) from None
        if not _SNAPSHOT_ID_RE.fullmatch(snap.id):  # restoring 'latest' is a guess
            raise ResticError("snapshot lookup: no full snapshot ID returned", result)
        return snap, result

    def restore(self, snapshot_id: str, target: str, timeout: float) -> CommandResult:
        result = self.run(
            ["restore", "--quiet", snapshot_id, "--target", target], timeout
        )
        if not result.ok:
            raise ResticError(f"restore: {describe(result)}", result)
        return result
