"""Regressions found by QA on v0.5.0. Only synthetic files and a fake restic."""

import json
import os
import unittest
from pathlib import Path
from unittest import mock

from test_cli import run
from test_drill import DrillHarness

from backupcheckup.cli import EXIT_ERROR, EXIT_PASSED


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
