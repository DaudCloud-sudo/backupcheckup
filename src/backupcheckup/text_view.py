"""Show a report in the terminal."""

from __future__ import annotations

import textwrap

from backupcheckup.checks import ERROR, FAILED, NOT_RUN, PASSED
from backupcheckup.summary import Problem, Summary, count, summarize

WIDTH = 88
MAX_PROBLEMS = 20
MAX_EXTRA_FILES = 5

# Words, not symbols: they work in every terminal, log file and search.
_WORDS = {PASSED: "OK", FAILED: "FAILED", ERROR: "ERROR", NOT_RUN: "-"}
_COLOURS = {PASSED: "32", FAILED: "31", ERROR: "33", NOT_RUN: "2"}
_TITLES = {"drill": "restore drill", "verify": "file check", "app-check": "app check"}


def printable(text: object) -> str:
    """Escape control characters: a file name must not forge or hide output."""
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode("ascii")
        for char in str(text)
    )


def render_text(report: dict, *, color: bool = False, saved_to: object = None) -> str:
    """The last line is always 'RESULT: <STATUS> (exit <code>) ...'."""
    summary = summarize(report)

    def paint(code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if color else text

    def word(status: str) -> str:
        return paint(_COLOURS[status], f"{_WORDS[status]:<8}")

    title = f"BackupCheckup {_TITLES[summary.kind]}"
    if summary.name:
        title += f": {summary.name}"
    lines = [paint("1", printable(title)), ""]
    facts = (
        ("Backup", summary.backup),
        ("Restored to", summary.restored_to),
        ("Report", saved_to),
    )
    lines += [f"  {label:<14}{printable(value)}" for label, value in facts if value]
    if lines[-1]:
        lines.append("")
    lines += [
        f"  {word(step.status)}{step.label:<24}{printable(step.value)}".rstrip()
        for step in summary.steps
    ]
    if summary.problems:
        lines += ["", paint("1", "What went wrong")]
        lines += _problems(summary, word)
    lines += _notes(summary, paint)
    not_checked = f"Not checked: {printable(', '.join(summary.not_checked))}"
    lines += ["", *textwrap.wrap(not_checked, WIDTH, break_on_hyphens=False), ""]
    lines.append(paint("1", printable(summary.verdict)))
    result = f"RESULT: {summary.status.upper()} (exit {summary.exit_code})"
    fixture = report["manifest"]["fixture_version"]
    if fixture:
        result += f" fixture={fixture}"
    if report["snapshot_id"]:
        snapshot = (report.get("drill") or {}).get("snapshot") or {}
        result += f" snapshot={snapshot.get('short_id') or report['snapshot_id']}"
    lines.append(paint("1;" + _COLOURS[summary.status], printable(result)))
    return "\n".join(lines)


def _problems(summary: Summary, word) -> list[str]:
    def describe(problem: Problem) -> list[str]:
        text = f"  {word(problem.status)}{printable(problem.where)}: "
        lines = [text + printable(problem.what)]
        for label, value in (
            ("expected", problem.expected),
            ("actual", problem.actual),
        ):
            if value is not None:
                lines.append(f"            {label:<9}{printable(value)}")
        return lines

    lines = []
    for problem in summary.problems[:MAX_PROBLEMS]:
        lines += describe(problem)
    hidden = len(summary.problems) - MAX_PROBLEMS
    if hidden > 0:
        lines.append(f"  ... and {hidden:,} more. The JSON report lists them all.")
    return lines


def _notes(summary: Summary, paint) -> list[str]:
    notes = [paint("33", "WARNING ") + printable(note) for note in summary.notes]
    extra = summary.extra_files
    if extra:
        verb = "is" if len(extra) == 1 else "are"
        names = ", ".join(printable(name) for name in extra[:MAX_EXTRA_FILES])
        more = len(extra) - MAX_EXTRA_FILES
        names += f" and {more:,} more" if more > 0 else ""
        notes.append(
            f"{count(len(extra), 'other file')} in the backup {verb} not on your "
            f"list: {names}"
        )
    return ["", paint("1", "Good to know"), *(f"  {note}" for note in notes)] * bool(
        notes
    )
