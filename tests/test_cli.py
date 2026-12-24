import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from support import FIXTURE, IS_ROOT, TempDirTestCase, manifest_dict, write_tree

import backupcheckup
from backupcheckup import __version__
from backupcheckup.cli import EXIT_ERROR, EXIT_FAILED, EXIT_PASSED, main


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(argv)
    return code, out.getvalue(), err.getvalue()


class BasicCliTests(unittest.TestCase):
    def test_version(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["--version"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn(__version__, out.getvalue())

    def test_no_command_is_an_error_not_a_pass(self):
        code, _, err = run([])
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("no command given", err)

    def test_unknown_option_exits_2(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
            main(["--no-such-option"])
        self.assertEqual(ctx.exception.code, EXIT_ERROR)

    def test_verify_without_required_args_exits_2(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
            main(["verify"])
        self.assertEqual(ctx.exception.code, EXIT_ERROR)

    def test_module_entry_point(self):
        result = subprocess.run(
            [sys.executable, "-m", "backupcheckup", "--version"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(__version__, result.stdout)


class OutputTests(TempDirTestCase):
    """What a real terminal, pipe or full disk sees."""

    def setUp(self):
        super().setUp()
        self.root = self.tmp / "restore"
        write_tree(self.root)
        self.manifest = self.tmp / "manifest.json"
        self.manifest.write_text(json.dumps(manifest_dict()), encoding="utf-8")

    def verify(self, stdout, **env):
        src = str(Path(backupcheckup.__file__).resolve().parents[1])
        return subprocess.run(
            [sys.executable, "-m", "backupcheckup", "verify"]
            + ["--manifest", str(self.manifest), "--root", str(self.root)],
            env={**os.environ, "PYTHONPATH": src, **env},
            stdout=stdout,
            stderr=subprocess.PIPE,
            timeout=30,
        )

    def test_file_names_cannot_forge_or_hide_results(self):
        (self.root / "x\nRESULT: PASSED (exit 0)").write_text("")
        (self.root / "y\033[2J\u202e").write_text("")
        (self.root / "uploads/sample.txt").unlink()
        done = self.verify(subprocess.PIPE)
        self.assertEqual(done.returncode, EXIT_FAILED)
        text = done.stdout.decode()
        results = [line for line in text.splitlines() if line.startswith("RESULT")]
        self.assertEqual(len(results), 1)
        self.assertIn("FAILED", results[0])
        self.assertNotIn("\033", text)
        self.assertNotIn("\u202e", text)

    def test_unusual_names_do_not_stop_the_result(self):
        (self.root / "\u00fcber-\u6587.txt").write_text("")
        with open(os.path.join(os.fsencode(self.root), b"bad\xff"), "w"):
            pass
        for encoding in ("ascii", "utf-8"):
            with self.subTest(encoding=encoding):
                done = self.verify(subprocess.PIPE, PYTHONIOENCODING=encoding)
                self.assertEqual(done.returncode, EXIT_PASSED, done.stderr)

    def test_lost_output_is_an_error(self):
        reader, writer = os.pipe()
        os.close(reader)
        self.addCleanup(os.close, writer)
        targets = {"closed pipe": writer}
        if os.path.exists("/dev/full"):
            full = open("/dev/full", "w")  # noqa: SIM115
            self.addCleanup(full.close)
            targets["full disk"] = full
        for name, target in targets.items():
            with self.subTest(name):
                done = self.verify(target)
                self.assertEqual(done.returncode, EXIT_ERROR)
                self.assertIn(b"could not print the result", done.stderr)
                self.assertNotIn(b"Traceback", done.stderr)


class VerifyCommandTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.root = self.tmp / "restore"
        write_tree(self.root)
        self.manifest = self.tmp / "manifest.json"
        self.manifest.write_text(json.dumps(manifest_dict()), encoding="utf-8")
        self.report = self.tmp / "report.json"

    def verify(self, *extra):
        return run(
            [
                "verify",
                "--manifest",
                str(self.manifest),
                "--root",
                str(self.root),
                "--report",
                str(self.report),
                *extra,
            ]
        )

    def read_report(self):
        return json.loads(self.report.read_text(encoding="utf-8"))

    def test_clean_restore_passes(self):
        code, out, _ = self.verify("--snapshot-id", "ce214f17")
        self.assertEqual(code, EXIT_PASSED)
        self.assertIn("RESULT: PASSED (exit 0)", out)
        report = self.read_report()
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["exit_code"], 0)
        self.assertEqual(report["snapshot_id"], "ce214f17")
        self.assertEqual(report["summary"]["passed"], 9)
        self.assertEqual(report["manifest"]["fixture_version"], "test-v1")
        self.assertEqual(report["not_covered"]["application_recovery"], "not_run")

    def test_missing_file_fails(self):
        (self.root / "uploads/sample.txt").unlink()
        code, out, _ = self.verify()
        self.assertEqual(code, EXIT_FAILED)
        self.assertIn("FAILED  uploads/sample.txt: missing from the backup", out)
        self.assertEqual(self.read_report()["summary"]["not_run"], 2)

    def test_changed_content_fails(self):
        (self.root / "data/records.csv").write_bytes(b"id,title\n")
        (self.root / "data/records.csv").chmod(0o644)
        code, out, _ = self.verify()
        self.assertEqual(code, EXIT_FAILED)
        self.assertIn("FAILED  data/records.csv: the content has changed", out)

    def test_wrong_mode_fails(self):
        (self.root / "config/app.conf").chmod(0o644)
        code, out, _ = self.verify()
        self.assertEqual(code, EXIT_FAILED)
        self.assertIn("config/app.conf: permissions are 0644, expected 0640", out)

    def test_extra_files_are_listed_but_do_not_fail(self):
        (self.root / "uploads/extra.txt").write_text("x")
        code, out, _ = self.verify()
        self.assertEqual(code, EXIT_PASSED)
        self.assertIn(
            "1 other file in the backup is not on your list: uploads/extra.txt", out
        )
        self.assertEqual(
            self.read_report()["extra_files"],
            [{"path": "uploads/extra.txt", "type": "file"}],
        )

    @unittest.skipIf(IS_ROOT, "root can read files regardless of mode")
    def test_unreadable_file_exits_2_even_with_other_failures(self):
        (self.root / "config/app.conf").chmod(0o600)  # a failure
        unreadable = self.root / "uploads/sample.txt"
        unreadable.chmod(0o000)  # an error
        self.addCleanup(unreadable.chmod, 0o644)
        code, _, _ = self.verify()
        self.assertEqual(code, EXIT_ERROR)
        self.assertEqual(self.read_report()["status"], "error")

    def test_invalid_manifest_exits_2_without_report(self):
        self.manifest.write_text("{}", encoding="utf-8")
        code, _, err = self.verify()
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("missing key", err)
        self.assertFalse(self.report.exists())

    def test_missing_root_exits_2(self):
        self.root = self.tmp / "absent"
        code, _, err = self.verify()
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("not a directory", err)

    def test_manifest_inside_root_is_refused(self):
        inside = self.root / "manifest.json"
        inside.write_text(self.manifest.read_text())
        self.manifest = inside
        code, _, err = self.verify()
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("outside --root", err)

    def test_report_inside_root_is_refused_and_tree_untouched(self):
        before = sorted(p.name for p in self.root.rglob("*"))
        self.report = self.root / "report.json"
        code, _, _ = self.verify()
        self.assertEqual(code, EXIT_ERROR)
        self.assertEqual(sorted(p.name for p in self.root.rglob("*")), before)

    def test_report_never_overwrites_the_manifest(self):
        before = self.manifest.read_bytes()
        self.report = self.manifest
        code, _, err = self.verify()
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("would overwrite the input file", err)
        self.assertEqual(self.manifest.read_bytes(), before)

    def test_report_symlink_inside_root_is_refused_and_kept(self):
        self.report = self.root / "link.json"
        self.report.symlink_to(self.tmp / "outside.json")
        code, _, err = self.verify()
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("--report must be outside --root", err)
        self.assertTrue(self.report.is_symlink())

    def test_bad_snapshot_id_exits_2(self):
        code, _, _ = self.verify("--snapshot-id", "bad id;rm")
        self.assertEqual(code, EXIT_ERROR)

    def test_report_write_failure_exits_2_even_when_checks_pass(self):
        self.report = self.tmp / "no-such-dir" / "report.json"
        code, out, err = self.verify()
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("RESULT: ERROR (exit 2)", out)  # never shows PASSED
        self.assertNotIn("PASSED", out)
        self.assertIn("Content unchanged       3 of 3", out)  # still shown
        self.assertIn("could not write report", err)

    def test_existing_report_is_replaced_atomically(self):
        self.report.write_text("old")
        self.verify()
        self.assertEqual(self.read_report()["status"], "passed")
        leftovers = [p for p in self.tmp.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_json_stdout_matches_report_file(self):
        code, out, _ = self.verify("--format", "json")
        self.assertEqual(code, EXIT_PASSED)
        self.assertEqual(json.loads(out), self.read_report())

    def test_unexpected_exception_exits_2(self):
        with mock.patch(
            "backupcheckup.cli.verify_entry", side_effect=RuntimeError("boom")
        ):
            code, _, err = self.verify()
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("internal error", err)

    def test_verify_does_not_modify_the_restored_tree(self):
        def snapshot():
            return {
                p.relative_to(self.root).as_posix(): (p.read_bytes(), p.stat().st_mode)
                for p in self.root.rglob("*")
                if p.is_file()
            }

        before = snapshot()
        self.verify()
        self.assertEqual(snapshot(), before)


class CreateManifestCommandTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.source = self.tmp / "source"
        write_tree(self.source)
        self.output = self.tmp / "manifest.json"

    def create(self, *extra):
        return run(
            [
                "create-manifest",
                "--source",
                str(self.source),
                "--fixture-version",
                "test-v1",
                "-o",
                str(self.output),
                *extra,
                *FIXTURE,
            ]
        )

    def test_creates_manifest_that_then_verifies(self):
        code, _, _ = self.create()
        self.assertEqual(code, EXIT_PASSED)
        self.assertEqual(json.loads(self.output.read_text()), manifest_dict())
        code, _, _ = run(
            ["verify", "--manifest", str(self.output), "--root", str(self.source)]
        )
        self.assertEqual(code, EXIT_PASSED)

    def test_refuses_to_overwrite_without_force(self):
        self.output.write_text("keep")
        code, _, _ = self.create()
        self.assertEqual(code, EXIT_ERROR)
        self.assertEqual(self.output.read_text(), "keep")
        code, _, _ = self.create("--force")
        self.assertEqual(code, EXIT_PASSED)

    def test_refuses_output_inside_source(self):
        self.output = self.source / "manifest.json"
        code, _, _ = self.create()
        self.assertEqual(code, EXIT_ERROR)
        self.assertFalse(self.output.exists())

    def test_missing_source_file_exits_2(self):
        os.remove(self.source / "uploads/sample.txt")
        code, _, err = self.create()
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("not found", err)
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
