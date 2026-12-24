"""Turn a report into one web page to share, archive or print.

The page is a single file: no scripts and nothing loaded from elsewhere. File
names and messages come from the backup under test, so everything is escaped
and the page's own policy forbids scripts and network access.
"""

from __future__ import annotations

from html import escape

from backupcheckup import __version__
from backupcheckup.checks import CHECK_APP, ERROR, FAILED, NOT_RUN, PASSED
from backupcheckup.summary import (
    Problem,
    Step,
    Summary,
    count,
    incomplete,
    readable_time,
    summarize,
)
from backupcheckup.text_view import printable

MAX_PROBLEMS = 200
MAX_EXTRA_FILES = 20

_HEADLINES = {
    PASSED: "This backup passed its check-up",
    FAILED: "This backup failed its check-up",
    ERROR: "This check-up could not finish",
}
_APP_HEADLINES = {
    PASSED: "The restored app works",
    FAILED: "The restored app does not work",
    ERROR: "This app check could not finish",
}
_WORDS = {PASSED: "OK", FAILED: "Failed", ERROR: "Error", NOT_RUN: "\N{EN DASH}"}
_CLASSES = {PASSED: "ok", FAILED: "bad", ERROR: "warn", NOT_RUN: "off"}
_ICONS = {
    PASSED: "M14 33 L27 46 L50 20",
    FAILED: "M19 19 L45 45 M45 19 L19 45",
    ERROR: "M32 14 V37 M32 48 V49",
}

_CSS = """
:root{color-scheme:light;--ink:#14201f;--soft:#566663;--line:#dbe3e1}
*{box-sizing:border-box;min-width:0}
body{margin:0;background:#fff;color:var(--ink);
font:16px/1.55 Inter,"Segoe UI",system-ui,-apple-system,Roboto,Arial,sans-serif}
header,main,footer{padding-inline:max(20px,calc((100% - 880px)/2))}
header{color:#fff;padding-block:28px 36px}
header.ok{background:#0b5d41}header.bad{background:#9d2118}header.warn{background:#7a4900}
.top{display:flex;flex-wrap:wrap;justify-content:space-between;gap:4px 24px;
font-size:15px;margin:0 0 32px}
.result{display:flex;gap:22px;align-items:center}
.result svg{flex:none;width:72px;height:72px}
h1{font-size:clamp(26px,5vw,40px);line-height:1.12;margin:0;font-weight:700;
letter-spacing:-.015em;text-wrap:balance}
.verdict{font-size:18px;margin:10px 0 0}
main{padding-block:32px 16px}
h2{font-size:20px;line-height:1.3;margin:36px 0 12px}
dl{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));
gap:18px 28px;margin:0}
dt{color:var(--soft);font-size:14px}
dd{margin:2px 0 0;font-size:18px;font-weight:600;overflow-wrap:anywhere}
table{border-collapse:collapse;width:100%}
td{padding:11px 16px 11px 0;border-top:1px solid var(--line);vertical-align:top;
overflow-wrap:anywhere}
tr:last-child td{border-bottom:1px solid var(--line)}
.status{width:112px;font-weight:650}
.value{text-align:right;padding-right:0;font-variant-numeric:tabular-nums}
.ok-t{color:#0b6b4a}.bad-t{color:#b0271d}.warn-t{color:#8a5200}.off-t{color:#5f6d6a}
code{font:13px/1.5 ui-monospace,SFMono-Regular,Consolas,"Liberation Mono",monospace;
display:block;overflow-wrap:anywhere}
.small{color:var(--soft);font-size:14px}
ul{margin:0;padding-left:20px}li{margin:4px 0;overflow-wrap:anywhere}
.scope{background:#eef3f1;padding:18px 22px;border-radius:10px;margin-top:36px}
.scope h2{margin:0 0 6px}.scope p{margin:0}
.details td{padding-block:7px;font-size:14px}
.details td:first-child{width:220px;color:var(--soft)}
footer{color:var(--soft);font-size:14px;padding-block:20px 40px}
@media(max-width:520px){.result{align-items:flex-start;gap:14px}
.result svg{width:44px;height:44px}.status{width:84px}
.details td:first-child{width:128px}}
@media print{header,.scope{-webkit-print-color-adjust:exact;print-color-adjust:exact}
body{font-size:11pt}.details td{font-size:9pt}
dl{grid-template-columns:repeat(4,1fr)}dd{font-size:12pt}
tr,.scope,dl div{break-inside:avoid}h2{break-after:avoid}}
"""


def _text(value: object) -> str:
    return escape(printable(value), quote=True)


def _given(facts: list[tuple[str, object]]) -> list[tuple[str, object]]:
    return [(label, value) for label, value in facts if value not in (None, "")]


def _facts(facts: list[tuple[str, object]]) -> str:
    items = "".join(
        f"<div><dt>{escape(label)}</dt><dd>{_text(value)}</dd></div>"
        for label, value in _given(facts)
    )
    return f"<dl>{items}</dl>"


def _details(facts: list[tuple[str, object]]) -> str:
    rows = "".join(
        f"<tr><td>{escape(label)}</td><td>{_text(value)}</td></tr>"
        for label, value in _given(facts)
    )
    return f'<table class="details">{rows}</table>'


def _status(status: str) -> str:
    return f'<td class="status {_CLASSES[status]}-t">{_WORDS[status]}</td>'


def _step(step: Step) -> str:
    return (
        f"<tr>{_status(step.status)}<td>{escape(step.label)}</td>"
        f'<td class="value">{_text(step.value)}</td></tr>'
    )


def _problem(problem: Problem) -> str:
    text = f"<b>{_text(problem.where)}</b><br>{_text(problem.what)}"
    for label, value in (("Expected", problem.expected), ("Actual", problem.actual)):
        if value is not None:
            text += f'<div class="small">{label} <code>{_text(value)}</code></div>'
    return f"<tr>{_status(problem.status)}<td>{text}</td></tr>"


def _problems(summary: Summary) -> str:
    if not summary.problems:
        return ""
    rows = "".join(_problem(item) for item in summary.problems[:MAX_PROBLEMS])
    hidden = len(summary.problems) - MAX_PROBLEMS
    more = (
        f'<p class="small">... and {hidden:,} more in the JSON report.</p>'
        if hidden > 0
        else ""
    )
    return f"<h2>What went wrong</h2><table>{rows}</table>{more}"


def _notes(summary: Summary) -> str:
    items = [f"<li>{_text(note)}</li>" for note in summary.notes]
    extra = summary.extra_files
    if extra:
        names = ", ".join(_text(name) for name in extra[:MAX_EXTRA_FILES])
        more = len(extra) - MAX_EXTRA_FILES
        names += f" and {more:,} more" if more > 0 else ""
        verb = "is" if len(extra) == 1 else "are"
        items.append(
            f"<li>{count(len(extra), 'other file')} in the backup {verb} not on the "
            f"list, so not checked: {names}</li>"
        )
    return f"<h2>Good to know</h2><ul>{''.join(items)}</ul>" if items else ""


def render_html(report: object, *, report_sha256: str, title: str | None = None) -> str:
    """Return the page. Raise ReportError if the report is not usable."""
    summary = summarize(report)
    try:
        return _render(report, summary, report_sha256, title)
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise incomplete(exc) from None


def _render(
    report: dict, summary: Summary, report_sha256: str, title: str | None
) -> str:
    app = summary.kind == "app-check"
    headline = (_APP_HEADLINES if app else _HEADLINES)[summary.status]
    run, manifest, tool = report["run"], report["manifest"], report["tool"]
    drill, application = report.get("drill") or {}, report.get("application") or {}
    snapshot = drill.get("snapshot") or {}
    made = snapshot.get("time")
    listed = len({c["path"] for c in report["checks"] if c["check"] != CHECK_APP})
    name = title or summary.name
    key_facts = [
        ("Backup made", readable_time(made) if made else None),
        ("Server", snapshot.get("hostname")),
        ("Checked", readable_time(run["finished_at"], like=made)),
        ("Documents on the list" if app else "Files on the list", listed or None),
    ]
    details = [
        ("Snapshot ID", report["snapshot_id"]),
        ("Expected state recorded as", manifest["fixture_version"]),
        ("Repository", drill.get("repository")),
        ("App image", application.get("image")),
        ("Restored to", summary.restored_to),
        ("Time taken", f"{run['duration_seconds']:.1f} s"),
        ("Exit code", summary.exit_code),
        ("Checked with", f"{tool['name']} {tool['version']}"),
        ("SHA-256 of the file list", manifest["sha256"]),
        ("SHA-256 of the JSON report", report_sha256),
    ]
    steps = "".join(_step(step) for step in summary.steps)
    *most, last = [_text(item) for item in summary.not_checked] or ["anything else"]
    scope = f"{', '.join(most)} or {last}" if most else last
    page_title = f"{headline}: {name}" if name else headline
    who = f"<span>{_text(name)}</span>" if name else ""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; \
style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>{_text(page_title)}</title>
<style>{_CSS}</style>
</head>
<body>
<header class="{_CLASSES[summary.status]}">
<p class="top"><b>BackupCheckup report</b>{who}</p>
<div class="result">
<svg viewBox="0 0 64 64" aria-hidden="true" fill="none" stroke="#fff">
<circle cx="32" cy="32" r="30" stroke-opacity=".45" stroke-width="3"/>
<path d="{_ICONS[summary.status]}" stroke-width="6" stroke-linecap="round" \
stroke-linejoin="round"/>
</svg>
<div><h1>{escape(headline)}</h1><p class="verdict">{_text(summary.verdict)}</p></div>
</div>
</header>
<main>
{_facts(key_facts)}
{_problems(summary)}
<h2>What was checked</h2>
<table>{steps}</table>
{_notes(summary)}
<section class="scope"><h2>What this check does not cover</h2>
<p>It did not look at {scope}.</p></section>
<h2>Technical details</h2>
{_details(details)}
</main>
<footer><p>Made from the JSON report by BackupCheckup {escape(__version__)}. \
The JSON report is the original record; this page only displays it.</p></footer>
</body>
</html>
"""
