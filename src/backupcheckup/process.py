"""Run an external command with a hard timeout and bounded diagnostics.

Commands run without a terminal (no prompts) and in their own process group,
so a timeout or an interrupt stops everything they started.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass

OUTPUT_TAIL_BYTES = 8 * 1024
KILL_GRACE_SECONDS = 5


@contextlib.contextmanager
def stop_signals_unwind():
    """Treat SIGTERM and SIGHUP like Ctrl+C, so that clean-up code runs.

    An ignored signal stays ignored (nohup).
    """
    previous = {}
    for number in (signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(number) is not signal.SIG_IGN:
            previous[number] = signal.signal(number, signal.default_int_handler)
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


@contextlib.contextmanager
def defer_termination():
    """Hold back stop signals and Ctrl+C until the block has finished."""
    pending = []
    previous = {}
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(number) is not signal.SIG_IGN:
            previous[number] = signal.signal(
                number, lambda caught, _frame: pending.append(caught)
            )
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
        if pending:
            signal.raise_signal(pending[0])


@dataclass
class CommandResult:
    args: list[str]
    returncode: int | None
    duration_seconds: float
    timed_out: bool = False
    stdout: str = ""
    stderr_tail: str = ""

    @property
    def ok(self) -> bool:
        return not self.timed_out and self.returncode == 0

    def to_dict(self) -> dict:
        return {
            "command": self.args,
            "exit_code": self.returncode,
            "timed_out": self.timed_out,
            "duration_seconds": round(self.duration_seconds, 3),
            "stderr_tail": self.stderr_tail,
        }


def last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def run_command(
    args: list[str], timeout: float, capture_stdout: bool = False
) -> CommandResult:
    """Run ``args``. Raise OSError if the program cannot be started."""
    start = time.monotonic()
    with tempfile.TemporaryFile() as err, tempfile.TemporaryFile() as out:
        process = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=err,
            start_new_session=True,
        )
        timed_out = False
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _terminate_group(process)
        except BaseException:
            # The command runs in its own session, so Ctrl+C or a signal only
            # reaches us: stop it too instead of leaving it running.
            _terminate_group(process)
            raise
        duration = time.monotonic() - start
        stdout = ""
        if capture_stdout and not timed_out:
            out.seek(0)
            stdout = out.read().decode("utf-8", errors="replace")
        return CommandResult(
            args=args,
            returncode=None if timed_out else process.returncode,
            duration_seconds=duration,
            timed_out=timed_out,
            stdout=stdout,
            stderr_tail=_read_tail(err, OUTPUT_TAIL_BYTES),
        )


def _read_tail(handle, limit: int) -> str:
    handle.seek(0, os.SEEK_END)
    size = handle.tell()
    handle.seek(max(0, size - limit))
    text = handle.read().decode("utf-8", errors="replace")
    return ("…" + text) if size > limit else text


def _terminate_group(process: subprocess.Popen) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            return
        try:
            process.wait(timeout=KILL_GRACE_SECONDS)
            return
        except subprocess.TimeoutExpired:
            continue
