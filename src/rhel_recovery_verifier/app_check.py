"""Application check: start the restored app and compare what it serves.

The app runs on a private copy of the restored tree, so it may write and
Podman may relabel files for SELinux without touching the restore. It has no
network: a restored app holds real configuration and must not reach real
systems. Documents are requested from inside its network namespace.

An app that does not start, does not answer or serves wrong bytes is a
recovery failure (exit 1). Anything that prevented the check itself,
including failed cleanup, is an execution error (exit 2).
"""

from __future__ import annotations

import contextlib
import os
import secrets
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from rhel_recovery_verifier.app_profile import AppProfile, Document
from rhel_recovery_verifier.checks import FAILED, NOT_RUN, PASSED, CheckResult
from rhel_recovery_verifier.drill import remove_tree
from rhel_recovery_verifier.podman import Podman, PodmanError
from rhel_recovery_verifier.process import last_line, run_command

CHECK_APP = "app_running"
CHECK_DOCUMENT = "served_sha256"
APP_PATH = "(application)"

STAGES = ("preflight", "image", "copy", "start", "fetch")
POLL_SECONDS = 0.5
PROBE_SECONDS = 5.0


class AppCheckError(Exception):
    """An execution error that stops the application check."""


class AppFailure(Exception):
    """The restored application did not work."""


@dataclass
class AppOutcome:
    results: list[CheckResult] = field(default_factory=list)
    stages: list[dict] = field(default_factory=list)
    error: str | None = None
    podman_version: str | None = None
    image_id: str | None = None
    ready_seconds: float | None = None
    log_tail: str | None = None
    cleanup: str = NOT_RUN

    def section(self, podman: Podman, profile: AppProfile, profile_sha256: str) -> dict:
        return {
            "profile_sha256": profile_sha256,
            "podman": {"binary": podman.binary, "version": self.podman_version},
            "image": profile.image,
            "image_id": self.image_id,
            "mount": profile.mount,
            "command": list(profile.command),
            "port": profile.port,
            "ready_seconds": self.ready_seconds,
            "stages": self.stages,
            "log_tail": self.log_tail,
            "cleanup": self.cleanup,
        }


def _copy_tree(source: Path, target: Path, timeout: float) -> None:
    """Copy with modes and links intact; shares blocks where supported (XFS)."""
    target.mkdir()
    args = ["cp", "-a", "--reflink=auto", "--", f"{source}/.", str(target)]
    result = run_command(args, timeout)
    if result.timed_out:
        raise AppCheckError(f"copying the restored tree timed out after {timeout:.0f}s")
    if not result.ok:
        raise AppCheckError(
            f"could not copy the restored tree: {last_line(result.stderr_tail)}"
        )


def _document_result(document: Document, response: dict) -> CheckResult:
    status, actual = response["status"], response["sha256"]
    detail = f"GET {document.url}: "
    detail += "no response" if status is None else f"HTTP {status}"
    if response["error"]:
        detail += f", {response['error']}"
    passed = status == 200 and actual == document.sha256 and not response["error"]
    return CheckResult(
        document.path,
        CHECK_DOCUMENT,
        PASSED if passed else FAILED,
        expected=document.sha256,
        actual=actual if status == 200 else None,
        detail=detail,
    )


class _Run:
    def __init__(self, podman, profile, start_timeout, timeout):
        self.podman = podman
        self.profile = profile
        self.start_timeout = start_timeout
        self.timeout = timeout
        self.name = f"rrv-app-check-{secrets.token_hex(6)}"
        self.outcome = AppOutcome()

    @contextlib.contextmanager
    def stage(self, name: str):
        start = time.monotonic()
        record = {"name": name, "status": PASSED, "duration_seconds": 0.0}
        self.outcome.stages.append(record)
        try:
            yield
        except AppFailure as exc:
            record.update(status=FAILED, detail=str(exc))
            raise
        except (AppCheckError, PodmanError, OSError) as exc:
            record.update(status="error", detail=str(exc))
            raise AppCheckError(f"stage {name}: {exc}") from None
        finally:
            record["duration_seconds"] = round(time.monotonic() - start, 3)

    def running_pid(self, moment: str) -> int:
        state = self.podman.state(self.name)
        if not state.running:
            last = last_line(self.podman.logs(self.name))
            raise AppFailure(
                f"the app exited with code {state.exit_code} {moment}"
                + (f": {last}" if last else "")
            )
        return state.pid

    def fetch(self, urls: list[str], timeout: float, moment: str) -> list[dict]:
        """Fetch from the app; its exit is a failure, not a tool error."""
        pid = self.running_pid(moment)
        try:
            responses = self.podman.fetch(pid, self.profile.port, urls, timeout)
        except PodmanError:
            self.running_pid(moment)
            raise
        # Still the same live process: the namespace we entered was the app's.
        if self.running_pid(moment) != pid:
            raise AppCheckError("the container was restarted during the check")
        return responses

    def wait_until_ready(self) -> None:
        """Wait for an HTTP answer. Persistent 5xx is judged by the fetch."""
        start = time.monotonic()
        first = self.profile.documents[0].url
        while True:
            probe = self.fetch([first], PROBE_SECONDS, "before it answered")[0]
            elapsed = time.monotonic() - start
            status = probe["status"]
            if status is not None and (status < 500 or elapsed >= self.start_timeout):
                self.outcome.ready_seconds = round(elapsed, 3)
                return
            if elapsed >= self.start_timeout:
                raise AppFailure(
                    f"no HTTP response on port {self.profile.port} within "
                    f"{self.start_timeout:.0f}s ({probe['error']})"
                )
            time.sleep(POLL_SECONDS)

    def execute(self, payload_root: Path, scratch: Path) -> None:
        profile, outcome = self.profile, self.outcome
        with self.stage("image"):
            outcome.image_id = self.podman.ensure_image(profile.image, self.timeout)
        with self.stage("copy"):
            _copy_tree(payload_root, scratch / "data", self.timeout)
        with self.stage("start"):
            problem = self.podman.start(
                name=self.name,
                image=profile.image,
                source=scratch / "data",
                mount=profile.mount,
                command=profile.command,
                max_seconds=int(self.start_timeout + self.timeout) + 120,
            )
            if problem is not None:
                raise AppFailure(f"the app command could not be started: {problem}")
            self.wait_until_ready()
        with self.stage("fetch"):
            urls = [document.url for document in profile.documents]
            responses = self.fetch(urls, self.timeout, "while serving documents")
        outcome.results.append(CheckResult(APP_PATH, CHECK_APP, PASSED))
        for document, response in zip(profile.documents, responses):
            outcome.results.append(_document_result(document, response))

    def app_failed(self, reason: str) -> None:
        self.outcome.results = [CheckResult(APP_PATH, CHECK_APP, FAILED, detail=reason)]
        for document in self.profile.documents:
            self.outcome.results.append(
                CheckResult(
                    document.path,
                    CHECK_DOCUMENT,
                    NOT_RUN,
                    expected=document.sha256,
                    detail="the app was not available",
                )
            )

    def clean_up(self, scratch: Path) -> None:
        """Remove the container, then the copy. A failure is never a pass."""
        problems = []
        for action, target in (
            (self.podman.remove, self.name),
            (remove_tree, scratch),
        ):
            try:
                action(target)
            except (PodmanError, OSError) as exc:
                problems.append(str(exc))
        self.outcome.cleanup = "failed" if problems else "removed"
        if problems and self.outcome.error is None:
            self.outcome.error = f"cleanup failed: {'; '.join(problems)}"


def run_app_check(
    *,
    podman: Podman,
    profile: AppProfile,
    payload_root: Path,
    workdir: Path,
    start_timeout: float,
    timeout: float,
) -> AppOutcome:
    run = _Run(podman, profile, start_timeout, timeout)
    outcome = run.outcome
    scratch = None
    try:
        with run.stage("preflight"):
            if os.geteuid() == 0:
                raise AppCheckError("run as an unprivileged user (rootless Podman)")
            outcome.podman_version = podman.version()
            scratch = Path(tempfile.mkdtemp(prefix="app-check-", dir=workdir))
        run.execute(payload_root, scratch)
    except AppFailure as exc:
        run.app_failed(str(exc))
    except AppCheckError as exc:
        outcome.error = str(exc)
    finally:
        done = {stage["name"] for stage in outcome.stages}
        for name in STAGES:
            if name not in done:
                outcome.stages.append(
                    {"name": name, "status": "skipped", "duration_seconds": 0.0}
                )
        if scratch is not None:
            if "start" in done and any(r.status != PASSED for r in outcome.results):
                outcome.log_tail = podman.logs(run.name)
            run.clean_up(scratch)
    return outcome
