"""Describe a report in plain language, once, for the terminal and the web page.

Everything shown comes from the report, so both views always agree with the
JSON. Texts are not escaped here: each view does that for its own medium.
"""

from __future__ import annotations

import contextlib
import re
from dataclasses import dataclass, field
from datetime import datetime

from backupcheckup.checks import (
    CHECK_APP,
    CHECK_CONTENT,
    CHECK_DOCUMENT,
    CHECK_MODE,
    CHECK_PRESENCE,
    ERROR,
    FAILED,
    NOT_RUN,
    PASSED,
)

_FILE_STEPS = (
    (CHECK_PRESENCE, "Files present"),
    (CHECK_CONTENT, "Content unchanged"),
    (CHECK_MODE, "Permissions unchanged"),
)
_NOT_CHECKED = {
    "owner_group": "file owners and groups",
    "acl": "access control lists (ACLs)",
    "xattr": "extended attributes",
    "selinux_label": "SELinux labels",
    "application_recovery": "whether the app starts",
    "file_recovery": "files the app did not serve",
    "unlisted_documents": "documents that are not listed",
    "external_dependencies": "other services the app needs",
}


class ReportError(ValueError):
    """The data is not a report this version understands."""


@dataclass(frozen=True)
class Step:
    status: str
    label: str
    value: str = ""
    done: int = 0
    total: int = 0


@dataclass(frozen=True)
class Problem:
    status: str
    where: str
    what: str
    expected: str | None = None
    actual: str | None = None


@dataclass
class Summary:
    kind: str  # "drill", "verify" or "app-check"
    name: str | None
    status: str
    exit_code: int
    verdict: str
    backup: str | None
    restored_to: str | None
    steps: list[Step] = field(default_factory=list)
    problems: list[Problem] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    extra_files: list[str] = field(default_factory=list)
    not_checked: list[str] = field(default_factory=list)


def _parse_time(value: str) -> datetime:
    """Parse restic's and our own timestamps; restic's have nanoseconds."""
    match = re.fullmatch(
        r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?(Z|[+-]\d\d:\d\d)", value
    )
    if match is None:
        raise ValueError(f"unsupported time {value!r}")
    moment, zone = match.groups()
    return datetime.fromisoformat(moment + zone.replace("Z", "+00:00"))


def readable_time(value: str, like: str | None = None) -> str:
    """'2026-12-24T00:45:10.123+01:00' -> '24 December 2026, 00:45 (UTC+01:00)'.

    ``like`` is another timestamp whose time zone to use, so that both compare.
    """
    try:
        moment = _parse_time(value)
    except ValueError:
        return value or "unknown time"
    if like:
        with contextlib.suppress(ValueError, OverflowError):
            moment = moment.astimezone(_parse_time(like).tzinfo)
    offset = moment.strftime("%z")
    zone = "UTC" if offset == "+0000" else f"UTC{offset[:3]}:{offset[3:5]}"
    return f"{moment.day} {moment.strftime('%B %Y, %H:%M')} ({zone})"


def count(number: int, singular: str, plural: str | None = None) -> str:
    return f"{number:,} {singular if number == 1 else plural or singular + 's'}"


def _tally(checks: list[dict], name: str, label: str) -> Step:
    """Count one kind of check. Checks that could not run are not in the total."""
    statuses = [check["status"] for check in checks if check["check"] == name]
    ran = [status for status in statuses if status != NOT_RUN]
    passed = ran.count(PASSED)
    if not ran:
        return Step(NOT_RUN, label, "not checked")
    status = ERROR if ERROR in ran else FAILED if FAILED in ran else PASSED
    return Step(status, label, f"{passed:,} of {len(ran):,}", passed, len(ran))


def _problem(check: dict) -> Problem:
    status, name = check["status"], check["check"]
    where = "The app" if name == CHECK_APP else check["path"]
    detail = check["detail"]
    expected, actual = check["expected"], check["actual"]
    if status == FAILED and name == CHECK_MODE:
        return Problem(status, where, f"permissions are {actual}, expected {expected}")
    if status == FAILED and name == CHECK_CONTENT:
        return Problem(status, where, "the content has changed", expected, actual)
    if status == FAILED and name == CHECK_PRESENCE:
        missing = detail == "missing"
        what = "missing from the backup" if missing else "not a regular file"
        return Problem(status, where, what)
    if name == CHECK_APP and detail:
        detail = detail.removeprefix("the app ")
    what = detail or f"{name}: {status}"
    if status == FAILED and name == CHECK_DOCUMENT:
        return Problem(status, where, what, expected, actual)
    return Problem(status, where, what)


def _file_verdict(status: str, checks: list[dict]) -> str:
    listed = len({check["path"] for check in checks})
    if status == PASSED:
        if listed == 1:
            return "The listed file came back exactly as recorded."
        return f"All {listed:,} listed files came back exactly as recorded."
    if status == FAILED:
        bad = len({check["path"] for check in checks if check["status"] == FAILED})
        verb = "did not come back as recorded"
        return f"{bad:,} of {count(listed, 'listed file')} {verb}."
    return "Nothing is proven about this backup yet: fix the problem and run it again."


def _app_verdict(status: str, checks: list[dict]) -> str:
    if status == PASSED:
        documents = sum(check["check"] == CHECK_DOCUMENT for check in checks)
        served = count(documents, "listed document")
        return f"The restored app started and served {served} correctly."
    if status == FAILED:
        started = [c["status"] for c in checks if c["check"] == CHECK_APP]
        if started == [PASSED]:
            return "The restored app started, but did not serve the right documents."
        return "The restored app did not start properly."
    return "Nothing is proven about this app yet: fix the problem and run it again."


def _stages(stages: list[dict], label: str) -> Step:
    """Sum up the stages that come before the checks."""
    for stage in stages:
        if stage["status"] == ERROR:
            name = stage["name"].replace("_", " ")
            return Step(ERROR, label, f"stopped at: {name}")
    if any(stage["status"] != PASSED for stage in stages):
        return Step(NOT_RUN, label, "not checked")
    seconds = sum(stage["duration_seconds"] for stage in stages)
    return Step(PASSED, label, f"in {seconds:.1f} s")


def incomplete(exc: Exception) -> ReportError:
    return ReportError(f"incomplete BackupCheckup report: {type(exc).__name__}: {exc}")


def summarize(report: object) -> Summary:
    """Raise ReportError if this is not a complete report."""
    if not isinstance(report, dict) or report.get("schema_version") != 1:
        raise ReportError("this is not a BackupCheckup report (schema_version 1)")
    try:
        return _summarize(report)
    except ReportError:
        raise
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise incomplete(exc) from None


def _require_consistent(status, exit_code, checks: list[dict], error) -> None:
    """A view must never look better than the evidence behind it."""
    if (status, exit_code) not in ((PASSED, 0), (FAILED, 1), (ERROR, 2)):
        raise ReportError(f"status {status!r} and exit code {exit_code!r} do not match")
    found = {check["status"] for check in checks}
    if not found <= {PASSED, FAILED, ERROR, NOT_RUN}:
        raise ReportError("the report has a check with an unknown status")
    if status == PASSED and (error or found != {PASSED}):
        raise ReportError("the report says 'passed', but its checks do not")


def _summarize(report: dict) -> Summary:
    status, checks = report["status"], report["checks"]
    _require_consistent(status, report["exit_code"], checks, report["error"])
    drill, application = report.get("drill"), report.get("application")
    snapshot = (drill or {}).get("snapshot")
    backup = report["snapshot_id"]
    if snapshot:
        backup = (
            f"{snapshot['short_id']} from {snapshot['hostname'] or 'unknown host'}, "
            f"{readable_time(snapshot['time'])}"
        )
    restored_to = report["payload_root"]
    if restored_to and drill and drill["cleanup"] == "removed":
        restored_to += " (deleted after the check)"
    name = (drill or {}).get("name")
    summary = Summary(
        kind="app-check" if application else "drill" if drill else "verify",
        name=None if name == "default" else name,
        status=status,
        exit_code=report["exit_code"],
        verdict=(_app_verdict if application else _file_verdict)(status, checks),
        backup=backup,
        restored_to=restored_to,
        notes=list(report["warnings"]),
        extra_files=[extra["path"] for extra in report["extra_files"]],
        not_checked=[_NOT_CHECKED.get(key, key) for key in report["not_covered"]],
    )
    if application:
        # The stages 'start' and 'fetch' are judged by the checks.
        summary.steps.append(_stages(application["stages"][:3], "App prepared"))
        started = _tally(checks, CHECK_APP, "App starts")
        if started.status == PASSED:
            wait = f"answered after {application['ready_seconds']:.1f} s"
            started = Step(PASSED, "App starts", wait + ", with no network", 1, 1)
        elif started.status == FAILED:
            started = Step(FAILED, "App starts", "no", 0, 1)
        summary.steps += [started, _tally(checks, CHECK_DOCUMENT, "Documents correct")]
    else:
        if drill:
            summary.steps.append(_stages(drill["stages"][:-1], "Backup restored"))
        summary.steps += [_tally(checks, name, label) for name, label in _FILE_STEPS]
    if report["error"]:
        stage, found, reason = report["error"].partition(": ")
        if found and stage.startswith("stage "):
            reason = f"{stage[6:].replace('_', ' ')}: {reason}"
        else:
            reason = report["error"]
        summary.problems.append(Problem(ERROR, "The check", reason))
    summary.problems += [
        _problem(check) for check in checks if check["status"] in (FAILED, ERROR)
    ]
    return summary
