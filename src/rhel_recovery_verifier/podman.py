"""Rootless Podman adapter for the application check.

The container has no network, no capabilities and no way to gain privileges.
It runs as the calling user (keep-id), who also owns the restored files, so
their permission bits apply inside the container as they do outside.
"""

from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from rhel_recovery_verifier.process import CommandResult, last_line, run_command

QUICK_CALL_TIMEOUT = 60.0
LABEL = "rhel-recovery-verifier=app-check"
LOG_TAIL_CHARS = 4 * 1024

# podman run: the runtime could not invoke the command / did not find it.
COMMAND_NOT_STARTED = (126, 127)


class PodmanError(Exception):
    """A Podman call failed, timed out or returned unusable output."""

    def __init__(self, message: str, result: CommandResult | None = None):
        super().__init__(message)
        self.result = result


@dataclass(frozen=True)
class ContainerState:
    running: bool
    pid: int
    exit_code: int


class Podman:
    def __init__(self, binary: str = "podman"):
        self.binary = binary

    def _run(self, args: list[str], timeout: float, what: str) -> CommandResult:
        """Run podman. Raise if it cannot start or times out."""
        try:
            result = run_command([self.binary, *args], timeout, capture_stdout=True)
        except OSError as exc:
            raise PodmanError(f"cannot run {self.binary}: {exc}") from None
        if result.timed_out:
            raise PodmanError(f"{what}: timed out after {timeout:.0f}s", result)
        return result

    def _checked(self, args: list[str], timeout: float, what: str) -> str:
        result = self._run(args, timeout, what)
        if not result.ok:
            raise PodmanError(_describe(what, result), result)
        return result.stdout.strip()

    def version(self) -> str:
        return self._checked(["--version"], QUICK_CALL_TIMEOUT, "podman --version")

    def ensure_image(self, image: str, timeout: float) -> str:
        """Pull the image if it is not present. Return its ID."""
        found = self._run(["image", "exists", image], QUICK_CALL_TIMEOUT, "image")
        if found.returncode == 1:  # not present; other codes are Podman errors
            self._checked(["pull", "--quiet", image], timeout, "podman pull")
        elif not found.ok:
            raise PodmanError(_describe("podman image exists", found), found)
        args = ["image", "inspect", "--format", "{{.Id}}", image]
        return self._checked(args, QUICK_CALL_TIMEOUT, "podman image inspect")

    def start(
        self,
        *,
        name: str,
        image: str,
        source: Path,
        mount: str,
        command: tuple[str, ...],
        max_seconds: int,
    ) -> str | None:
        """Start the container. Return why its command could not be started."""
        args = [
            "run",
            "--detach",
            f"--name={name}",
            f"--label={LABEL}",
            "--pull=never",
            "--network=none",
            "--userns=keep-id",
            f"--user={os.getuid()}:{os.getgid()}",
            "--cap-drop=all",
            "--security-opt=no-new-privileges",
            "--http-proxy=false",
            "--log-driver=k8s-file",
            f"--timeout={max_seconds}",  # backstop if we are killed
            f"--volume={source}:{mount}:rw,Z",
            # A volume declared by the image could hide restored files below
            # the mount, and the app would serve the image's data instead.
            "--image-volume=ignore",
            f"--workdir={mount}",
            image,
            *command,
        ]
        result = self._run(args, QUICK_CALL_TIMEOUT, "podman run")
        if result.returncode in COMMAND_NOT_STARTED:
            return _describe("podman run", result)
        if not result.ok:
            raise PodmanError(_describe("podman run", result), result)
        return None

    def state(self, name: str) -> ContainerState:
        template = "{{.State.Running}} {{.State.Pid}} {{.State.ExitCode}}"
        args = ["container", "inspect", "--format", template, name]
        text = self._checked(args, QUICK_CALL_TIMEOUT, "podman inspect")
        try:
            running, pid, exit_code = text.split()
            return ContainerState(running == "true", int(pid), int(exit_code))
        except ValueError:
            raise PodmanError(f"podman inspect: unexpected output {text!r}") from None

    def fetch(
        self, pid: int, port: int, urls: list[str], deadline: float
    ) -> list[dict]:
        """GET urls from inside the network namespace of process ``pid``.

        ``deadline`` is a time.monotonic() value; that clock is system-wide.
        """
        request = {
            "host_netns": os.stat("/proc/self/ns/net").st_ino,
            "port": port,
            "urls": urls,
            "deadline": deadline,
        }
        helper = str(Path(__file__).with_name("fetch_helper.py"))
        args = ["unshare", "nsenter", f"--net=/proc/{pid}/ns/net"]
        args += [sys.executable, "-I", helper, json.dumps(request)]
        # The helper keeps the deadline; the margin covers starting it.
        limit = max(0.0, deadline - time.monotonic()) + 30
        output = self._checked(args, limit, "fetch documents")
        try:
            results = json.loads(output)
        except ValueError:
            results = None
        if not isinstance(results, list) or len(results) != len(urls):
            raise PodmanError("fetch documents: unexpected helper output")
        return results

    def logs(self, name: str) -> str:
        """Return the end of the container's log, or '' if unavailable."""
        try:
            result = self._run(
                ["logs", "--tail=50", name], QUICK_CALL_TIMEOUT, "podman logs"
            )
        except PodmanError:
            return ""
        return (result.stdout + result.stderr_tail)[-LOG_TAIL_CHARS:].strip()

    def remove(self, name: str) -> None:
        args = ["rm", "--force", "--ignore", "--volumes", "--time=2", name]
        self._checked(args, QUICK_CALL_TIMEOUT, "podman rm")


def _describe(what: str, result: CommandResult) -> str:
    last = last_line(result.stderr_tail)
    return f"{what}: exit {result.returncode}" + (f": {last}" if last else "")
