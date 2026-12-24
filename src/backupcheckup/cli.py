"""Command-line entry point.

Exit codes:
0 = every required check passed, 1 = a required check failed,
2 = the run could not complete (including invalid usage).
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import math
import os
import re
import sys
import time
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path

from backupcheckup import __version__
from backupcheckup.app_check import run_app_check
from backupcheckup.app_profile import load_app_profile
from backupcheckup.checks import (
    list_extra_files,
    validate_contract_path,
    verify_entry,
)
from backupcheckup.drill import run_drill
from backupcheckup.html_view import render_html
from backupcheckup.manifest import (
    ManifestError,
    create_manifest,
    load_manifest,
    read_json_file,
)
from backupcheckup.metrics import write_error_metrics, write_metrics
from backupcheckup.podman import Podman
from backupcheckup.process import stop_signals_unwind
from backupcheckup.report import (
    EXIT_ERROR,
    EXIT_FAILED,
    EXIT_PASSED,
    STATUS_ERROR,
    build_report,
    write_json_atomic,
    write_text_atomic,
)
from backupcheckup.restic import Restic
from backupcheckup.summary import ReportError
from backupcheckup.text_view import printable, render_text

__all__ = ["EXIT_ERROR", "EXIT_FAILED", "EXIT_PASSED", "main"]

_SNAPSHOT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class UsageError(Exception):
    """Invalid arguments detected after parsing."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _is_within(path: Path, root: Path) -> bool:
    locations = [path.resolve()]
    if path.is_symlink():  # replacing or trusting the link itself counts too
        locations.append(path.parent.resolve() / path.name)
    base = root.resolve()
    return any(base == place or base in place.parents for place in locations)


def _same_place(first: Path, second: Path) -> bool:
    """Whether both paths name one file, even if it does not exist yet."""
    try:
        if first.samefile(second):
            return True
    except OSError:  # one is missing or out of reach: compare the locations
        pass
    return first.resolve() == second.resolve()


def _refuse_overwriting(output: Path | None, label: str, inputs: list[Path]) -> None:
    """Outputs replace their target: never the manifest or another input."""
    if output is not None:
        for path in inputs:
            if _same_place(output, path):
                raise UsageError(f"{label} would overwrite the input file {path}")


def _require_seconds(value: float, label: str) -> None:
    if not (math.isfinite(value) and value > 0):
        raise UsageError(f"{label} must be a number of seconds greater than 0")


def _require_directory(path: Path, label: str) -> None:
    if not path.is_dir():
        raise UsageError(f"{label} is not a directory: {path}")


def _cmd_create_manifest(args: argparse.Namespace) -> int:
    source = Path(args.source)
    output = Path(args.output)
    _require_directory(source, "--source")
    if _is_within(output, source):
        raise UsageError("--output must be outside the source tree")
    if output.exists() and not args.force:
        raise UsageError(f"{output} exists; use --force to replace it")
    data = create_manifest(source, list(args.paths), args.fixture_version)
    write_json_atomic(output, data)
    _say(f"Wrote manifest for {len(data['files'])} file(s) to {printable(output)}")
    return EXIT_PASSED


def _cmd_verify(args: argparse.Namespace) -> int:
    started_at = _now()
    start = time.monotonic()
    root = Path(args.root)
    manifest_path = Path(args.manifest)
    report_path = Path(args.report) if args.report else None

    _require_directory(root, "--root")
    if _is_within(manifest_path, root):
        raise UsageError(
            "--manifest must be outside --root: expectations stored in the "
            "restored tree cannot be trusted"
        )
    if report_path is not None and _is_within(report_path, root):
        raise UsageError("--report must be outside --root (never write there)")
    if args.snapshot_id is not None and not _SNAPSHOT_RE.fullmatch(args.snapshot_id):
        raise UsageError("--snapshot-id contains unsupported characters")

    manifest, manifest_sha256 = load_manifest(manifest_path)
    _refuse_overwriting(report_path, "--report", [manifest_path])

    results = []
    for entry in manifest.entries:
        results.extend(verify_entry(root, entry))
    extras, warnings = list_extra_files(root, manifest.paths)

    report = build_report(
        manifest_path=manifest_path,
        manifest_sha256=manifest_sha256,
        fixture_version=manifest.fixture_version,
        payload_root=root,
        snapshot_id=args.snapshot_id,
        results=results,
        extra_files=extras,
        warnings=warnings,
        started_at=started_at,
        finished_at=_now(),
        duration_seconds=time.monotonic() - start,
    )

    return _emit(report, report_path, args.format)


def _fail_output(report: dict, message: str) -> None:
    """A required output could not be written: the run is incomplete."""
    report["status"] = STATUS_ERROR
    report["exit_code"] = EXIT_ERROR
    report["warnings"].append(message)
    print(f"backupcheckup: error: {message}", file=sys.stderr)


def _write_report(report: dict, report_path: Path | None) -> Path | None:
    """Return where the report was saved, or None."""
    if report_path is None:
        return None
    try:
        write_json_atomic(report_path, report)
    except OSError as exc:
        _fail_output(report, f"could not write report {report_path}: {exc}")
        return None
    return report_path


def _emit(report: dict, report_path: Path | None, fmt: str) -> int:
    """Write the report (if requested), print it and return the exit code."""
    saved_to = _write_report(report, report_path)
    return _print(report, saved_to, fmt)


def _say(text: str) -> None:
    """Print now, so that lost output is an error and not a silent success."""
    try:
        print(text, flush=True)
    except OSError as exc:
        with contextlib.suppress(OSError, ValueError):
            # Python flushes again at exit; that must not change the exit code.
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        raise OSError(f"could not print the result: {exc.strerror}") from None


def _use_color() -> bool:
    if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return False
    return sys.stdout.isatty()


def _print(report: dict, saved_to: Path | None, fmt: str) -> int:
    if fmt == "json":
        _say(json.dumps(report, indent=2))
    else:
        _say(render_text(report, color=_use_color(), saved_to=saved_to))
    return report["exit_code"]


def _check_drill_outputs(
    report_path: Path | None,
    metrics_path: Path | None,
    manifest_path: Path,
    workdir: Path,
    restic: Restic,
) -> None:
    """Refuse destinations that would damage an input, or each other."""
    if metrics_path is not None and not metrics_path.parent.is_dir():
        raise UsageError(f"--metrics-file directory does not exist: {metrics_path}")
    repository = restic.local_repository()
    if repository and _is_within(workdir, repository):
        raise UsageError("--workdir must be outside the restic repository")
    for output, label in ((report_path, "--report"), (metrics_path, "--metrics-file")):
        _refuse_overwriting(output, label, [manifest_path, *restic.secret_files()])
        if output and repository and _is_within(output, repository):
            raise UsageError(f"{label} must be outside the restic repository")
    if report_path and metrics_path and _same_place(report_path, metrics_path):
        raise UsageError("--report and --metrics-file must be different files")


def _cmd_drill(args: argparse.Namespace) -> int:
    start = time.monotonic()
    if not _NAME_RE.fullmatch(args.name):
        raise UsageError("--name may contain only letters, digits, '.', '_', '-'")
    restic = Restic(args.restic, args.repo, args.password_file)
    metrics_path = Path(args.metrics_file) if args.metrics_file else None
    _check_drill_outputs(
        Path(args.report) if args.report else None,
        metrics_path,
        Path(args.manifest),
        Path(args.workdir),
        restic,
    )
    try:
        with stop_signals_unwind():
            return _drill(args, restic, metrics_path)
    except BaseException:  # including Ctrl+C and SIGTERM
        # Monitoring must not keep showing the result of an earlier drill.
        if metrics_path is not None:
            elapsed = time.monotonic() - start
            try:
                write_error_metrics(metrics_path, args.name, time.time(), elapsed)
            except OSError as exc:
                print(
                    f"backupcheckup: error: could not write metrics {metrics_path}: "
                    f"{exc}",
                    file=sys.stderr,
                )
        raise


def _drill(args: argparse.Namespace, restic: Restic, metrics_path: Path | None) -> int:
    started_at = _now()
    start = time.monotonic()
    if not _SNAPSHOT_RE.fullmatch(args.snapshot):
        raise UsageError("--snapshot must be a snapshot ID, ID prefix or 'latest'")
    _require_seconds(args.timeout, "--timeout")
    if args.keep is not None and args.keep < 1:
        raise UsageError("--keep must be at least 1")
    if args.snapshot != "latest" and (args.host or args.path):
        raise UsageError("--host and --path only apply to --snapshot latest")
    if args.payload_subdir not in (None, "."):
        try:
            validate_contract_path(args.payload_subdir)
        except ValueError:
            raise UsageError(
                "--payload-subdir must be a relative path without empty, '.' or "
                f"'..' parts: {args.payload_subdir!r}"
            ) from None
    manifest_path = Path(args.manifest)
    manifest, manifest_sha256 = load_manifest(manifest_path)
    outcome = run_drill(
        restic=restic,
        manifest=manifest,
        snapshot_ref=args.snapshot,
        workdir=Path(args.workdir),
        timeout=args.timeout,
        payload_subdir=args.payload_subdir,
        cleanup=args.cleanup,
        keep=args.keep,
        host=args.host,
        path=args.path,
    )
    report = build_report(
        manifest_path=manifest_path,
        manifest_sha256=manifest_sha256,
        fixture_version=manifest.fixture_version,
        payload_root=outcome.payload_root,
        snapshot_id=(outcome.snapshot or {}).get("id"),
        results=outcome.results,
        extra_files=outcome.extra_files,
        warnings=outcome.warnings,
        started_at=started_at,
        finished_at=_now(),
        duration_seconds=time.monotonic() - start,
        error=outcome.error,
        drill=outcome.drill_section(restic, args.snapshot),
    )
    report["drill"]["name"] = args.name
    try:
        saved_to = _save_drill(args, report, outcome.run_dir, metrics_path)
    finally:
        outcome.release()
    return _print(report, saved_to, args.format)


def _save_drill(
    args: argparse.Namespace,
    report: dict,
    run_dir: Path | None,
    metrics_path: Path | None,
) -> Path | None:
    """Write the report and the metrics. Return where the report was saved."""
    if args.report:
        report_path = Path(args.report)
    else:
        report_path = None if run_dir is None else run_dir / "report.json"
    saved_to = _write_report(report, report_path)
    if metrics_path is not None:
        try:
            write_metrics(metrics_path, report, args.name, time.time())
        except OSError as exc:
            _fail_output(report, f"could not write metrics {metrics_path}: {exc}")
            # Keep the saved report and the result in step.
            saved_to = _write_report(report, report_path)
    return saved_to


def _cmd_app_check(args: argparse.Namespace) -> int:
    started_at = _now()
    start = time.monotonic()
    root, workdir = Path(args.root), Path(args.workdir)
    manifest_path, profile_path = Path(args.manifest), Path(args.app)
    report_path = Path(args.report) if args.report else None

    _require_directory(root, "--root")
    _require_directory(workdir, "--workdir")
    for label, path in (
        ("--manifest", manifest_path),
        ("--app", profile_path),
        ("--workdir", workdir),
        ("--report", report_path),
    ):
        if path is not None and _is_within(path, root):
            raise UsageError(f"{label} must be outside --root")
    if ":" in str(workdir.resolve()):
        raise UsageError("--workdir must not contain ':' (Podman volume syntax)")
    _require_seconds(args.start_timeout, "--start-timeout")
    _require_seconds(args.timeout, "--timeout")
    if args.snapshot_id is not None and not _SNAPSHOT_RE.fullmatch(args.snapshot_id):
        raise UsageError("--snapshot-id contains unsupported characters")
    manifest, manifest_sha256 = load_manifest(manifest_path)
    profile, profile_sha256 = load_app_profile(profile_path, manifest)
    _refuse_overwriting(report_path, "--report", [manifest_path, profile_path])

    podman = Podman(args.podman)
    with stop_signals_unwind():
        outcome = run_app_check(
            podman=podman,
            profile=profile,
            payload_root=root,
            workdir=workdir.resolve(),
            start_timeout=args.start_timeout,
            timeout=args.timeout,
        )
    report = build_report(
        manifest_path=manifest_path,
        manifest_sha256=manifest_sha256,
        fixture_version=manifest.fixture_version,
        payload_root=root,
        snapshot_id=args.snapshot_id,
        results=outcome.results,
        extra_files=[],
        warnings=[],
        started_at=started_at,
        finished_at=_now(),
        duration_seconds=time.monotonic() - start,
        error=outcome.error,
        application=outcome.section(podman, profile, profile_sha256),
    )
    return _emit(report, report_path, args.format)


def _cmd_report(args: argparse.Namespace) -> int:
    source, output = Path(args.input), Path(args.output)
    report, digest = read_json_file(source, "report")
    _refuse_overwriting(output, "--output", [source])
    if output.exists() and not args.force:
        raise UsageError(f"{output} exists; use --force to replace it")
    page = render_html(report, report_sha256=digest, title=args.title)
    try:
        write_text_atomic(output, page)
    except OSError as exc:
        raise UsageError(f"cannot write {output}: {exc.strerror}") from None
    _say(f"Wrote {printable(output)}. Open it in a browser to read or print it.")
    return EXIT_PASSED


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="backupcheckup",
        description="Verify that a restored backup meets a declared recovery contract.",
        epilog="Exit codes: 0 passed, 1 a required check failed, 2 run incomplete.",
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    create = sub.add_parser(
        "create-manifest",
        help="record expected digests and modes from the SOURCE before backup",
        description=(
            "Record expected SHA-256 digests and modes from the source tree. "
            "Run this before the backup, never against restored files."
        ),
    )
    create.add_argument("--source", required=True, help="source directory")
    create.add_argument(
        "--fixture-version", required=True, help="label for this dataset version"
    )
    create.add_argument("-o", "--output", required=True, help="manifest file to write")
    create.add_argument(
        "--force", action="store_true", help="replace an existing output file"
    )
    create.add_argument(
        "paths", nargs="+", metavar="PATH", help="required file, relative to source"
    )
    create.set_defaults(func=_cmd_create_manifest)

    verify = sub.add_parser(
        "verify",
        help="check a restored tree against a manifest",
        description="Check a restored tree against a manifest. Read-only.",
    )
    verify.add_argument("--manifest", required=True, help="manifest JSON file")
    verify.add_argument(
        "--root", required=True, help="restored payload root to check (read-only)"
    )
    verify.add_argument("--report", help="also write the JSON report to this file")
    verify.add_argument(
        "--snapshot-id", help="backup snapshot ID to record in the report"
    )
    verify.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="stdout format (default: text)",
    )
    verify.set_defaults(func=_cmd_verify)

    drill = sub.add_parser(
        "drill",
        help="restore a restic snapshot into a fresh directory and verify it",
        description=(
            "Resolve a restic snapshot, restore it into a new directory under "
            "--workdir (read-only towards the repository: --no-lock), then "
            "verify it against the manifest. The report defaults to "
            "<run dir>/report.json. Repository and password can also come from "
            "RESTIC_REPOSITORY / RESTIC_PASSWORD_FILE and related variables."
        ),
    )
    drill.add_argument("--manifest", required=True, help="manifest JSON file")
    drill.add_argument(
        "--snapshot", required=True, help="snapshot ID, ID prefix or 'latest'"
    )
    drill.add_argument(
        "--host", help="with --snapshot latest: only backups made on this host"
    )
    drill.add_argument(
        "--path", help="with --snapshot latest: only backups of this absolute path"
    )
    drill.add_argument(
        "--workdir",
        required=True,
        help="existing directory; each run gets a new subdirectory in it",
    )
    drill.add_argument("--repo", help="restic repository (else RESTIC_REPOSITORY)")
    drill.add_argument("--password-file", help="restic password file")
    drill.add_argument(
        "--payload-subdir",
        help="restored directory to verify, relative to the restore target; "
        "'.' is the target itself (default: detected from the snapshot path)",
    )
    drill.add_argument(
        "--timeout",
        type=float,
        default=3600.0,
        help="restore timeout in seconds (default: 3600)",
    )
    drill.add_argument("--restic", default="restic", help="restic binary")
    drill.add_argument("--report", help="JSON report path")
    drill.add_argument(
        "--cleanup",
        action="store_true",
        help="delete the restored files after verification (keeps the report)",
    )
    drill.add_argument(
        "--keep",
        type=int,
        help="keep only the newest N run directories in --workdir",
    )
    drill.add_argument(
        "--name",
        default="default",
        help="drill name, used as the metrics label (default: default)",
    )
    drill.add_argument(
        "--metrics-file",
        help="write Prometheus textfile metrics (node_exporter) to this file",
    )
    drill.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="stdout format (default: text)",
    )
    drill.set_defaults(func=_cmd_drill)

    app = sub.add_parser(
        "app-check",
        help="start the restored app in Podman and check the documents it serves",
        description=(
            "Start the restored application in a rootless Podman container "
            "without network access, on a private copy of the restored tree, "
            "then fetch documents over HTTP and compare them with the manifest."
        ),
    )
    app.add_argument("--manifest", required=True, help="manifest JSON file")
    app.add_argument(
        "--root", required=True, help="restored payload root (never written to)"
    )
    app.add_argument("--app", required=True, help="application profile JSON file")
    app.add_argument(
        "--workdir",
        required=True,
        help="existing directory for the temporary copy of the restored tree",
    )
    app.add_argument(
        "--start-timeout",
        type=float,
        default=60.0,
        help="seconds to wait for the first HTTP response (default: 60)",
    )
    app.add_argument(
        "--timeout",
        type=float,
        default=600.0,
        help="limit in seconds for each of: image pull, copy, fetch (default: 600)",
    )
    app.add_argument("--podman", default="podman", help="podman binary")
    app.add_argument("--report", help="also write the JSON report to this file")
    app.add_argument("--snapshot-id", help="backup snapshot ID to record in the report")
    app.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="stdout format (default: text)",
    )
    app.set_defaults(func=_cmd_app_check)

    page = sub.add_parser(
        "report",
        help="turn a JSON report into a web page to share or print",
        description=(
            "Turn a JSON report into a single web page that needs no network. "
            "Exit code 0 means that the page was written, whatever the result "
            "of the check was."
        ),
    )
    page.add_argument("input", metavar="REPORT", help="report.json from any check")
    page.add_argument("-o", "--output", required=True, help="HTML file to write")
    page.add_argument("--title", help="name shown on the page, e.g. the customer")
    page.add_argument(
        "--force", action="store_true", help="replace an existing output file"
    )
    page.set_defaults(func=_cmd_report)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    if isinstance(sys.stdout, io.TextIOWrapper):
        # A file name the terminal cannot show must not stop the result.
        sys.stdout.reconfigure(errors="backslashreplace")
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        # Never report success for a run that checked nothing.
        parser.print_usage(sys.stderr)
        print(f"{parser.prog}: error: no command given", file=sys.stderr)
        return EXIT_ERROR
    try:
        return args.func(args)
    except (UsageError, ManifestError, ReportError) as exc:
        print(f"{parser.prog}: error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except OSError as exc:
        print(f"{parser.prog}: error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except KeyboardInterrupt:  # Ctrl+C, or a stop signal during a run
        print(f"{parser.prog}: error: stopped before it finished", file=sys.stderr)
        return EXIT_ERROR
    except Exception as exc:  # never let an unexpected failure look like a pass
        print(
            f"{parser.prog}: internal error: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return EXIT_ERROR


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
