"""Scheduled-drill features: retention, metrics, names and the systemd units."""

import re
import shlex
import stat
import unittest
from pathlib import Path

from support import TempDirTestCase
from test_drill import DrillHarness

from backupcheckup.cli import build_parser
from backupcheckup.drill import prune_runs
from backupcheckup.report import EXIT_ERROR, EXIT_FAILED, EXIT_PASSED

REPO = Path(__file__).resolve().parent.parent
SERVICE = REPO / "systemd" / "backupcheckup@.service"


def make_run(workdir: Path, stamp: str) -> Path:
    run = workdir / f"drill-{stamp}-abcd1234"
    (run / "restore").mkdir(parents=True)
    (run / "report.json").write_text("{}")
    return run


class PruneRunsTests(TempDirTestCase):
    def test_keeps_newest_and_never_touches_foreign_entries(self):
        runs = [make_run(self.tmp, f"20261201T00000{i}") for i in range(5)]
        foreign_dir = self.tmp / "drill-notes"
        foreign_dir.mkdir()
        foreign_file = self.tmp / "drill-20261201T000009-abcd1234.json"
        foreign_file.write_text("keep me")
        outside = self.tmp.parent / f"{self.tmp.name}-outside"
        outside.mkdir()
        self.addCleanup(outside.rmdir)
        link = self.tmp / "drill-20261201T000008-abcd1234"
        link.symlink_to(outside)

        warnings = prune_runs(self.tmp, keep=2, current=None)

        self.assertEqual(warnings, [])
        self.assertEqual([r.exists() for r in runs], [False] * 3 + [True] * 2)
        self.assertTrue(foreign_dir.is_dir())
        self.assertEqual(foreign_file.read_text(), "keep me")
        self.assertTrue(link.is_symlink())
        self.assertTrue(outside.is_dir())

    def test_current_run_is_always_kept(self):
        old = make_run(self.tmp, "20261201T000000")
        make_run(self.tmp, "20261202T000000")
        prune_runs(self.tmp, keep=1, current=old)
        self.assertTrue(old.exists())


class ScheduledDrillTests(DrillHarness):
    def runs(self):
        return sorted(
            p.name for p in self.workdir.iterdir() if p.name.startswith("drill-")
        )

    def prom(self, name="default"):
        text = (self.tmp / "drill.prom").read_text()
        values = {}
        for line in text.splitlines():
            if line.startswith("#"):
                continue
            key, value = line.rsplit(" ", 1)
            values[key] = float(value)
        return text, values

    def test_keep_limits_run_directories(self):
        old = [make_run(self.workdir, f"20200101T00000{i}") for i in range(3)]
        code, _, _ = self.drill("--keep", "2")
        self.assertEqual(code, EXIT_PASSED)
        self.assertEqual(len(self.runs()), 2)
        self.assertFalse(old[0].exists())
        self.assertFalse(old[1].exists())

    def test_metrics_track_last_success_across_failures(self):
        metrics = str(self.tmp / "drill.prom")
        code, _, _ = self.drill("--name", "app", "--metrics-file", metrics)
        self.assertEqual(code, EXIT_PASSED)
        text, ok = self.prom()
        label = '{drill="app"}'
        success = ok[f"backupcheckup_last_success_timestamp_seconds{label}"]
        self.assertEqual(
            success, ok[f"backupcheckup_last_run_timestamp_seconds{label}"]
        )
        self.assertEqual(ok[f"backupcheckup_exit_code{label}"], 0)
        self.assertEqual(text.count("# TYPE backupcheckup_checks gauge"), 1)
        mode = stat.S_IMODE((self.tmp / "drill.prom").stat().st_mode)
        self.assertEqual(mode, 0o644)

        code, _, _ = self.drill(
            "--name", "app", "--metrics-file", metrics, mode="missing_file"
        )
        self.assertEqual(code, EXIT_FAILED)
        _, failed = self.prom()
        self.assertEqual(failed[f"backupcheckup_exit_code{label}"], 1)
        self.assertEqual(
            failed[f"backupcheckup_last_success_timestamp_seconds{label}"], success
        )
        self.assertGreater(
            failed[f"backupcheckup_last_run_timestamp_seconds{label}"], success
        )
        self.assertEqual(failed['backupcheckup_checks{drill="app",status="failed"}'], 1)
        self.assertEqual([p.name for p in self.tmp.glob(".drill.prom.*")], [])

    def test_last_success_survives_the_rename_from_recovery_drill(self):
        metrics = self.tmp / "drill.prom"
        old = 'recovery_drill_last_success_timestamp_seconds{drill="app"}'
        metrics.write_text(f"{old} 1700000000.000\n")
        code, _, _ = self.drill(
            "--name", "app", "--metrics-file", str(metrics), mode="missing_file"
        )
        self.assertEqual(code, EXIT_FAILED)
        text, values = self.prom()
        name = 'backupcheckup_last_success_timestamp_seconds{drill="app"}'
        self.assertEqual(values[name], 1700000000)
        self.assertNotIn("recovery_drill", text)

    def test_no_success_metric_before_first_pass(self):
        metrics = str(self.tmp / "drill.prom")
        code, _, _ = self.drill("--metrics-file", metrics, mode="wrong_password")
        self.assertEqual(code, EXIT_ERROR)
        text, values = self.prom()
        self.assertNotIn("last_success", text)
        self.assertEqual(values['backupcheckup_exit_code{drill="default"}'], 2)

    def test_metrics_write_failure_is_an_error_everywhere(self):
        target = self.tmp / "drill.prom"
        target.mkdir()  # cannot be replaced by a file
        code, report, err = self.drill("--metrics-file", str(target))
        self.assertEqual(code, EXIT_ERROR)
        self.assertEqual(report["status"], "error")
        self.assertIn("could not write metrics", err)
        saved = (Path(report["drill"]["run_dir"]) / "report.json").read_text()
        self.assertIn('"status": "error"', saved)

    def test_invalid_scheduling_options_are_usage_errors(self):
        for extra in (
            ("--keep", "0"),
            ("--name", "bad name"),
            ("--name", "../x"),
            ("--metrics-file", str(self.tmp / "missing" / "drill.prom")),
        ):
            with self.subTest(extra=extra):
                code, _, _ = self.drill(*extra)
                self.assertEqual(code, EXIT_ERROR)
        self.assertFalse(self.log.exists(), "restic must not run on a usage error")


class SystemdUnitTests(unittest.TestCase):
    def exec_start(self):
        text = SERVICE.read_text()
        match = re.search(r"^ExecStart=(.*?)(?<!\\)$", text, re.S | re.M)
        return shlex.split(match.group(1).replace("\\\n", " "))

    def test_unit_flags_are_accepted_by_the_cli(self):
        argv = self.exec_start()
        self.assertTrue(argv[0].endswith("/backupcheckup"))
        values = {"%i": "app", "%S": "/var/lib", "${MANIFEST}": "/m.json"}
        values.update({"${SNAPSHOT}": "latest", "${TIMEOUT}": "60", "${KEEP}": "3"})
        args = []
        self.assertEqual(argv.pop(), "$DRILL_OPTIONS")  # systemd splits it into words
        for arg in [*argv[1:], "--host", "web01", "--path", "/srv/app"]:
            for key, value in values.items():
                arg = arg.replace(key, value)
            args.append(arg)
        parsed = build_parser().parse_args(args)
        self.assertTrue(parsed.cleanup)
        self.assertEqual(parsed.keep, 3)
        self.assertEqual(parsed.name, "app")
        self.assertEqual((parsed.host, parsed.path), ("web01", "/srv/app"))

    def test_unit_is_unprivileged_and_sandboxed(self):
        text = SERVICE.read_text()
        for line in (
            "User=backupcheckup",
            "ProtectSystem=strict",
            "NoNewPrivileges=yes",
            "CapabilityBoundingSet=",
            "Type=oneshot",
        ):
            self.assertRegex(text, rf"(?m)^{re.escape(line)}$")


if __name__ == "__main__":
    unittest.main()
