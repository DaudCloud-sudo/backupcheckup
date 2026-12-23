"""Prometheus textfile metrics for drills (node_exporter textfile collector).

The last-success timestamp is carried over from the previous file when the
current drill did not pass, so "no successful drill for N hours" can be
alerted on even while drills keep failing.
"""

from __future__ import annotations

import re
from pathlib import Path

from backupcheckup.checks import ERROR, FAILED, NOT_RUN, PASSED
from backupcheckup.report import EXIT_ERROR, write_text_atomic

PREFIX = "backupcheckup"
# Written until v0.4. Still read, so an upgrade keeps the last success time.
LEGACY_PREFIX = "recovery_drill"
_HELP = {
    "last_run_timestamp_seconds": "Unix time the last drill finished.",
    "last_success_timestamp_seconds": "Unix time of the last drill that passed.",
    "exit_code": "Exit code of the last drill: 0 passed, 1 failed, 2 error.",
    "duration_seconds": "Duration of the last drill in seconds.",
    "checks": "Checks in the last drill, by status.",
}


def _previous_success(path: Path, name: str) -> float | None:
    pattern = re.compile(
        rf"^(?:{PREFIX}|{LEGACY_PREFIX})_last_success_timestamp_seconds"
        rf'\{{drill="{re.escape(name)}"\}} '
        r"([0-9.eE+-]+)$"
    )
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    for line in text.splitlines():
        match = pattern.match(line)
        if match:
            try:
                return float(match.group(1))
            except ValueError:
                return None
    return None


def render_metrics(report: dict, name: str, now: float, last_success: float | None):
    label = f'drill="{name}"'
    lines = []

    def gauge(metric, value, extra=""):
        full = f"{PREFIX}_{metric}"
        if not any(line.startswith(f"# TYPE {full} ") for line in lines):
            lines.append(f"# HELP {full} {_HELP[metric]}")
            lines.append(f"# TYPE {full} gauge")
        labels = label + (f",{extra}" if extra else "")
        lines.append(f"{full}{{{labels}}} {value}")

    gauge("last_run_timestamp_seconds", f"{now:.3f}")
    if last_success is not None:
        gauge("last_success_timestamp_seconds", f"{last_success:.3f}")
    gauge("exit_code", report["exit_code"])
    gauge("duration_seconds", report["run"]["duration_seconds"])
    for status, count in report["summary"].items():
        gauge("checks", count, f'status="{status}"')
    return "\n".join(lines) + "\n"


def write_error_metrics(path: Path, name: str, now: float, seconds: float) -> None:
    """Record a drill that stopped before it could produce a report."""
    report = {
        "exit_code": EXIT_ERROR,
        "run": {"duration_seconds": round(seconds, 6)},
        "summary": dict.fromkeys((PASSED, FAILED, ERROR, NOT_RUN), 0),
    }
    write_metrics(path, report, name, now)


def write_metrics(path: Path, report: dict, name: str, now: float) -> None:
    """Atomically (re)write the metrics file for one named drill."""
    last_success = now if report["exit_code"] == 0 else _previous_success(path, name)
    text = render_metrics(report, name, now, last_success)
    write_text_atomic(path, text, mode=0o644)  # the collector runs as another user
