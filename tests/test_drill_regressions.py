"""Regressions found by QA on v0.5.0 and v0.5.1. Synthetic files, fake restic."""

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from test_cli import run
from test_drill import DrillHarness

import backupcheckup
from backupcheckup.cli import EXIT_ERROR, EXIT_FAILED, EXIT_PASSED


class DrillRegressionTests(DrillHarness):
    def test_report_cannot_replace_password_file(self):
        password = self.tmp / "password"
        password.write_bytes(b"fixture-only\n")
        code, _, _ = self.drill(
            "--password-file", str(password), "--report", str(password)
        )
        self.assertEqual(password.read_bytes(), b"fixture-only\n")
        self.assertEqual(code, EXIT_ERROR)
        self.assertFalse(self.log.exists())

    def test_metrics_cannot_replace_password_file_from_environment(self):
        password = self.tmp / "password"
        password.write_bytes(b"fixture-only\n")
        # The usual drill() helper supplies an explicit --password-file.
        with mock.patch.dict(os.environ, self.env, RESTIC_PASSWORD_FILE=str(password)):
            code, _, _ = run(
                [
                    "drill",
                    "--manifest",
                    str(self.manifest),
                    "--restic",
                    str(self.fake),
                    "--workdir",
                    str(self.workdir),
                    "--snapshot",
                    "latest",
                    "--metrics-file",
                    str(password),
                ]
            )
        self.assertEqual(password.read_bytes(), b"fixture-only\n")
        self.assertEqual(code, EXIT_ERROR)
        self.assertFalse(self.log.exists())

    def test_new_report_and_metrics_need_distinct_destinations(self):
        target = self.tmp / "evidence"
        alias = self.workdir / ".." / target.name
        code, _, _ = self.drill("--report", str(target), "--metrics-file", str(alias))
        self.assertEqual(code, EXIT_ERROR)
        self.assertFalse(target.exists())
        self.assertFalse(self.log.exists())

    def test_reject_invalid_payload_subdir_before_restoring(self):
        code, _, err = self.drill("--cleanup", "--payload-subdir", "./srv/app")
        self.assertEqual(code, EXIT_ERROR)
        self.assertEqual(list(self.workdir.glob("*/restore")), [])
        self.assertFalse(self.log.exists())
        self.assertNotIn("internal error", err)

    def test_relative_workdir_preserves_current_run_after_clock_rollback(self):
        self.workdir = Path(os.path.relpath(self.workdir))
        previous = self.workdir / "drill-20991230T120000-abcdefgh"
        previous.mkdir()
        code, report, _ = self.drill("--keep", "1")
        current = Path(report["drill"]["run_dir"])
        self.assertTrue((current / "restore").is_dir())
        self.assertEqual(code, EXIT_PASSED)
        self.assertEqual(json.loads((current / "report.json").read_text()), report)

    def test_invalid_manifest_updates_exit_metric_and_preserves_last_success(self):
        path = self.tmp / "daily.prom"
        options = ("--metrics-file", str(path), "--name", "daily", "--cleanup")
        self.assertEqual(self.drill(*options)[0], EXIT_PASSED)
        last_success = next(
            line
            for line in path.read_text().splitlines()
            if line.startswith("backupcheckup_last_success_timestamp_seconds{")
        )
        self.manifest.write_text("{")
        self.assertEqual(self.drill(*options)[0], EXIT_ERROR)
        lines = path.read_text().splitlines()
        self.assertIn('backupcheckup_exit_code{drill="daily"} 2', lines)
        self.assertIn(last_success, lines)

    def test_nonfinite_timeout_rejected_before_backend(self):
        for value in ("nan", "inf"):
            with self.subTest(value=value):
                code, _, _ = self.drill("--timeout", value)
                self.assertEqual(code, EXIT_ERROR)
                self.assertFalse(self.log.exists())

    def test_unresolved_snapshot_is_never_passed_to_restore(self):
        # A malformed response from a backend must not silently reselect latest.
        original = self.fake.read_text()
        modified = original.replace('"id": "a" * 64', '"id": "latest"')
        self.assertNotEqual(original, modified)
        self.fake.write_text(modified)
        code, report, _ = self.drill()
        self.assertEqual(code, EXIT_ERROR)
        self.assertEqual(self.stage_status(report)["resolve_snapshot"], "error")
        self.assertFalse(any("restore" in call for call in self.calls()))

    def test_line_break_in_drill_name_must_not_break_metrics(self):
        metrics = self.tmp / "daily.prom"
        code, _, _ = self.drill("--name", "daily\n", "--metrics-file", str(metrics))
        self.assertEqual(code, EXIT_ERROR)
        self.assertFalse(metrics.exists())
        self.assertFalse(self.log.exists())

    def test_outputs_inside_a_local_repository_are_refused(self):
        repository = self.tmp / "repo"
        repository.mkdir()
        config = repository / "config"
        config.write_bytes(b"repository")
        for option in ("--report", "--metrics-file"):
            for repo in (str(repository), f"local:{repository}"):
                with self.subTest(option=option, repo=repo):
                    code, _, err = self.drill("--repo", repo, option, str(config))
                    self.assertEqual(code, EXIT_ERROR)
                    self.assertIn("outside the restic repository", err)
                    self.assertEqual(config.read_bytes(), b"repository")
        self.assertFalse(self.log.exists())

    def test_invalid_schedule_settings_update_the_exit_metric(self):
        path = self.tmp / "daily.prom"
        for option in (("--keep", "0"), ("--timeout", "0"), ("--snapshot", "-x")):
            with self.subTest(option=option):
                path.unlink(missing_ok=True)
                option = (f"{option[0]}={option[1]}",)
                code, _, _ = self.drill("--metrics-file", str(path), *option)
                self.assertEqual(code, EXIT_ERROR)
                self.assertIn('exit_code{drill="default"} 2', path.read_text())

    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_unreachable_password_file_does_not_hide_the_result(self):
        locked = self.tmp / "locked"
        locked.mkdir(mode=0)
        self.addCleanup(locked.chmod, 0o700)
        path = self.tmp / "daily.prom"
        password = str(locked / "password")
        self.drill("--password-file", password, "--metrics-file", str(path))
        self.assertTrue(path.exists())

    def test_cleanup_happens_after_an_unexpected_failure(self):
        with mock.patch("backupcheckup.drill.verify_entry", side_effect=RuntimeError):
            code, _, err = self.drill("--cleanup")
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("internal error", err)
        (run_dir,) = self.workdir.iterdir()
        self.assertEqual(list(run_dir.iterdir()), [])

    def test_workdir_inside_a_local_repository_is_refused(self):
        repository = self.tmp / "repo"
        (repository / "data").mkdir(parents=True)
        self.workdir = repository / "data"
        code, _, err = self.drill("--repo", str(repository))
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("--workdir must be outside", err)
        self.assertEqual(list(self.workdir.iterdir()), [])

    def test_retention_keeps_a_run_that_is_still_in_progress(self):
        names = ("drill-20200101T000000-aaaaaaaa", "drill-20200102T000000-bbbbbbbb")
        running, finished = (self.workdir / name for name in names)
        running.mkdir()
        finished.mkdir()
        handle = os.open(running, os.O_RDONLY)
        self.addCleanup(os.close, handle)
        fcntl.flock(handle, fcntl.LOCK_EX)
        self.assertEqual(self.drill("--keep", "1")[0], EXIT_PASSED)
        self.assertTrue(running.exists())
        self.assertFalse(finished.exists())

    def test_host_and_path_select_the_snapshot(self):
        code, _, _ = self.drill("--host", "web01", "--path", "/srv/app")
        self.assertEqual(code, EXIT_PASSED)
        lookup = next(call for call in self.calls() if "snapshots" in call)
        self.assertEqual(lookup[-3:], ["--host=web01", "--path=/srv/app", "latest"])
        code, _, err = self.drill("--snapshot", "a" * 64, "--host", "web01")
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("only apply to --snapshot latest", err)

    def test_backup_of_another_system_is_pointed_out(self):
        manifest = json.loads(self.manifest.read_text())
        for entry in manifest["files"]:
            entry["path"] = "elsewhere/" + entry["path"]
        self.manifest.write_text(json.dumps(manifest))
        code, report, _ = self.drill()
        self.assertEqual(code, EXIT_FAILED)
        self.assertIn("host web01", report["warnings"][0])
        self.assertIn("--host", report["warnings"][0])
        self.assertNotIn("[", report["warnings"][0])  # paths, not a Python list

    def test_stop_signals_stop_restic_clean_up_and_update_metrics(self):
        script = self.tmp / "slow-restic"
        script.write_text(
            f"""#!/bin/sh
case "$*" in *restore*)
  for target; do :; done
  mkdir -p "$target/srv/app" && echo private > "$target/srv/app/data"
  echo $$ > {self.tmp}/pid.tmp && mv {self.tmp}/pid.tmp {self.tmp}/pid
  exec sleep 60;;
esac
exec {self.fake} "$@"
"""
        )
        script.chmod(0o755)
        src = str(Path(backupcheckup.__file__).resolve().parents[1])
        for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            with self.subTest(signal=number):
                pid_file, metrics = self.tmp / "pid", self.tmp / "daily.prom"
                pid_file.unlink(missing_ok=True)
                metrics.unlink(missing_ok=True)
                process = subprocess.Popen(
                    # A shell's background job starts with Ctrl+C ignored.
                    preexec_fn=lambda number=number: signal.signal(
                        number, signal.SIG_DFL
                    ),
                    args=[sys.executable, "-m", "backupcheckup", "drill", "--cleanup"]
                    + ["--manifest", str(self.manifest), "--snapshot", "latest"]
                    + ["--workdir", str(self.workdir), "--restic", str(script)]
                    + ["--metrics-file", str(metrics)],
                    env={**os.environ, **self.env, "PYTHONPATH": src},
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                deadline = time.monotonic() + 20
                while not pid_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                process.send_signal(number)
                try:
                    _, err = process.communicate(timeout=20)
                finally:
                    process.kill()
                self.assertEqual(process.returncode, EXIT_ERROR)
                self.assertIn("stopped before it finished", err)
                self.assertNotIn("Traceback", err)
                self.assertEqual(list(self.workdir.glob("*/restore")), [])
                self.assertIn('exit_code{drill="default"} 2', metrics.read_text())
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(pid_file.read_text()), 0)
