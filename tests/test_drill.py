import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import textwrap
import time
import unittest
from pathlib import Path

from support import TempDirTestCase, manifest_dict, write_tree

from backupcheckup.cli import EXIT_ERROR, EXIT_FAILED, EXIT_PASSED, main
from backupcheckup.drill import DrillError, locate_payload, remove_tree
from backupcheckup.restic import redact_repository

# A stand-in for restic. FAKE_MODE selects the behaviour; every call's argv is
# appended to FAKE_LOG so tests can assert how restic was invoked.
FAKE_RESTIC = textwrap.dedent(
    """\
    #!{python}
    import json, os, shutil, sys, time
    sys.path.insert(0, {tests!r})
    from support import FIXTURE, write_tree
    from pathlib import Path

    mode = os.environ.get("FAKE_MODE", "ok")
    with open(os.environ["FAKE_LOG"], "a") as log:
        log.write(json.dumps(sys.argv[1:]) + "\\n")
    args = [a for a in sys.argv[1:] if a != "--no-lock"]
    for opt in ("--repo", "--password-file"):
        if opt in args:
            i = args.index(opt)
            del args[i:i + 2]
    cmd = args[0]
    paths = ["/srv/app", "/srv/other"] if mode == "multi_paths" else ["/srv/app"]
    if cmd == "version":
        print("restic 0.20.0 fake")
    elif cmd == "snapshots":
        if mode == "wrong_password":
            sys.stderr.write('{{"message_type":"exit_error","code":12,'
                             '"message":"Fatal: wrong password or no key found"}}\\n')
            sys.exit(12)
        if mode == "bad_json":
            print("not json")
        elif mode == "no_match":
            print("[]")
        else:
            print(json.dumps([{{"id": "a" * 64, "short_id": "aaaaaaaa",
                               "time": "2026-12-06T12:00:00Z",
                               "hostname": "web01", "paths": paths}}]))
    elif cmd == "restore":
        target = Path(args[args.index("--target") + 1])
        if mode == "restore_fail":
            sys.stderr.write("Fatal: unable to open repository\\n")
            sys.exit(1)
        if mode == "hang":
            time.sleep(60)
        root = target / "srv" / "app"
        files = dict(FIXTURE)
        if mode == "missing_file":
            files.pop("uploads/sample.txt")
        write_tree(root, files)
        if mode == "readonly_dirs":
            os.chmod(root / "uploads", 0o500)
    """
)


class DrillHarness(TempDirTestCase):
    """Fake restic plus a helper to run the drill command; holds no tests."""

    def setUp(self):
        super().setUp()
        self.fake = self.tmp / "restic"
        tests_dir = str(Path(__file__).resolve().parent)
        self.fake.write_text(FAKE_RESTIC.format(python=sys.executable, tests=tests_dir))
        self.fake.chmod(0o755)
        self.log = self.tmp / "restic.log"
        self.workdir = self.tmp / "work"
        self.workdir.mkdir()
        self.manifest = self.tmp / "manifest.json"
        self.manifest.write_text(json.dumps(manifest_dict()))
        self.env = {"FAKE_LOG": str(self.log), "FAKE_MODE": "ok"}

    def drill(self, *extra, mode="ok"):
        self.env["FAKE_MODE"] = mode
        argv = [
            "drill",
            "--manifest",
            str(self.manifest),
            "--snapshot",
            "latest",
            "--workdir",
            str(self.workdir),
            "--restic",
            str(self.fake),
            "--repo",
            "rest:https://user:s3cret@backup.example/repo",
            "--password-file",
            "/etc/restic/password",
            "--format",
            "json",
            *extra,
        ]
        out, err = io.StringIO(), io.StringIO()
        old = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main(argv)
        finally:
            for key, value in old.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        report = json.loads(out.getvalue()) if out.getvalue().strip() else None
        return code, report, err.getvalue()

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def stage_status(self, report):
        return {s["name"]: s["status"] for s in report["drill"]["stages"]}


class DrillTests(DrillHarness):
    def test_clean_drill_passes_and_records_evidence(self):
        code, report, _ = self.drill()
        self.assertEqual(code, EXIT_PASSED)
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["snapshot_id"], "a" * 64)
        self.assertEqual(set(self.stage_status(report).values()), {"passed"})
        self.assertEqual(report["drill"]["requested_snapshot"], "latest")
        self.assertEqual(report["drill"]["restic"]["version"], "restic 0.20.0 fake")
        self.assertTrue(report["payload_root"].endswith("restore/srv/app"))
        run_dir = Path(report["drill"]["run_dir"])
        self.assertEqual(run_dir.parent, self.workdir)
        self.assertEqual(
            json.loads((run_dir / "report.json").read_text())["status"], "passed"
        )

    def test_every_restic_call_is_read_only_and_restores_the_resolved_id(self):
        self.drill()
        calls = self.calls()
        self.assertTrue(all(call[0] == "--no-lock" for call in calls))
        restore = next(c for c in calls if "restore" in c)
        self.assertIn("a" * 64, restore)  # the resolved ID, never "latest"
        self.assertNotIn("latest", restore)

    def test_credentials_never_appear_in_report(self):
        _, report, _ = self.drill()
        text = json.dumps(report)
        self.assertNotIn("s3cret", text)
        self.assertIn("rest:https://***@backup.example/repo", text)

    def test_missing_file_in_backup_fails_with_exit_1(self):
        code, report, _ = self.drill(mode="missing_file")
        self.assertEqual(code, EXIT_FAILED)
        self.assertEqual(report["error"], None)
        failed = [c for c in report["checks"] if c["status"] == "failed"]
        self.assertEqual(failed[0]["path"], "uploads/sample.txt")

    def test_wrong_password_is_an_execution_error(self):
        code, report, _ = self.drill(mode="wrong_password")
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("wrong password", report["error"])
        stages = self.stage_status(report)
        self.assertEqual(stages["resolve_snapshot"], "error")
        self.assertEqual(stages["restore"], "skipped")
        self.assertEqual(stages["verify"], "skipped")
        self.assertEqual(report["checks"], [])
        detail = report["drill"]["stages"][1]["restic"]
        self.assertEqual(detail["exit_code"], 12)

    def test_restore_failure_is_exit_2_with_restic_diagnostics(self):
        code, report, _ = self.drill(mode="restore_fail")
        self.assertEqual(code, EXIT_ERROR)
        restore = report["drill"]["stages"][2]
        self.assertEqual(restore["status"], "error")
        self.assertIn("unable to open repository", restore["restic"]["stderr_tail"])

    def test_timeout_kills_restic_and_exits_2(self):
        code, report, _ = self.drill("--timeout", "1", mode="hang")
        self.assertEqual(code, EXIT_ERROR)
        restore = report["drill"]["stages"][2]
        self.assertTrue(restore["restic"]["timed_out"])
        self.assertLess(restore["duration_seconds"], 15)

    def test_bad_snapshot_output_is_an_error(self):
        for mode in ("bad_json", "no_match"):
            with self.subTest(mode):
                code, report, _ = self.drill(mode=mode)
                self.assertEqual(code, EXIT_ERROR)
                self.assertEqual(self.stage_status(report)["resolve_snapshot"], "error")

    def test_multiple_backup_paths_require_payload_subdir(self):
        code, report, _ = self.drill(mode="multi_paths")
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("--payload-subdir", report["error"])
        code, _, _ = self.drill("--payload-subdir", "srv/app", mode="multi_paths")
        self.assertEqual(code, EXIT_PASSED)

    def test_cleanup_removes_restore_but_keeps_report(self):
        code, report, _ = self.drill("--cleanup", mode="readonly_dirs")
        self.assertEqual(code, EXIT_PASSED)
        run_dir = Path(report["drill"]["run_dir"])
        self.assertFalse((run_dir / "restore").exists())
        self.assertTrue((run_dir / "report.json").exists())
        self.assertEqual(report["drill"]["cleanup"], "removed")

    def test_each_run_gets_a_fresh_directory(self):
        _, first, _ = self.drill()
        _, second, _ = self.drill()
        self.assertNotEqual(first["drill"]["run_dir"], second["drill"]["run_dir"])

    def test_missing_restic_binary_exits_2(self):
        self.fake = self.tmp / "does-not-exist"
        code, report, _ = self.drill()
        self.assertEqual(code, EXIT_ERROR)
        self.assertEqual(self.stage_status(report)["preflight"], "error")
        self.assertIsNone(report["drill"]["run_dir"])

    def test_invalid_inputs_exit_2_before_running_restic(self):
        for extra in (("--snapshot", "-x"), ("--timeout", "0")):
            with self.subTest(extra):
                argv = [
                    "drill",
                    "--manifest",
                    str(self.manifest),
                    "--snapshot",
                    "latest",
                    "--workdir",
                    str(self.workdir),
                    *extra,
                ]
                with contextlib.redirect_stderr(io.StringIO()):
                    try:
                        code = main(argv)
                    except SystemExit as exc:  # argparse rejects "-x" itself
                        code = exc.code
                    self.assertEqual(code, EXIT_ERROR)
        self.assertFalse(self.log.exists())


class InterruptTests(TempDirTestCase):
    def test_interrupt_stops_restic_instead_of_orphaning_it(self):
        from unittest import mock

        from backupcheckup.restic import Restic

        pid_file = self.tmp / "pid"
        script = self.tmp / "slow-restic"
        script.write_text(f"#!/bin/sh\necho $$ > {pid_file}\nexec sleep 60\n")
        script.chmod(0o755)
        real_wait = subprocess.Popen.wait

        def interrupted_wait(process, timeout=None):
            if timeout is not None and timeout > 30:  # the restic call itself
                for _ in range(100):
                    if pid_file.exists() and pid_file.read_text().strip():
                        break
                    time.sleep(0.05)
                raise KeyboardInterrupt
            return real_wait(process, timeout=timeout)

        patcher = mock.patch.object(subprocess.Popen, "wait", interrupted_wait)
        patcher.start()
        self.addCleanup(patcher.stop)
        with self.assertRaises(KeyboardInterrupt):
            Restic(str(script)).run(["restore"], timeout=600)
        patcher.stop()
        pid = int(pid_file.read_text())
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            os.kill(pid, 9)
            self.fail("restic was left running after the interrupt")


class LocatePayloadTests(TempDirTestCase):
    def test_full_path_layout(self):
        (self.tmp / "srv/app").mkdir(parents=True)
        self.assertEqual(
            locate_payload(self.tmp, ["/srv/app"], None), self.tmp / "srv/app"
        )

    def test_basename_layout(self):
        (self.tmp / "app").mkdir()
        self.assertEqual(locate_payload(self.tmp, ["/srv/app"], None), self.tmp / "app")

    def test_partial_path_layout(self):  # cd /srv && restic backup www/app
        (self.tmp / "www/app").mkdir(parents=True)
        self.assertEqual(
            locate_payload(self.tmp, ["/srv/www/app"], None), self.tmp / "www/app"
        )

    def test_contents_layout(self):  # cd /srv/app && restic backup .
        write_tree(self.tmp)
        self.assertEqual(locate_payload(self.tmp, ["/srv/app"], None), self.tmp)

    def test_contents_with_a_folder_named_like_the_app_are_ambiguous(self):
        write_tree(self.tmp)
        (self.tmp / "app").mkdir()
        with self.assertRaisesRegex(DrillError, "ambiguous.*--payload-subdir"):
            locate_payload(self.tmp, ["/srv/app"], None)
        self.assertEqual(locate_payload(self.tmp, ["/srv/app"], "."), self.tmp)

    def test_backup_of_a_single_file_is_an_error(self):
        (self.tmp / "app").write_text("a file")
        with self.assertRaisesRegex(DrillError, "not a directory"):
            locate_payload(self.tmp, ["/srv/app"], None)

    def test_ambiguous_or_missing_is_an_error(self):
        with self.assertRaises(DrillError):
            locate_payload(self.tmp, ["/srv/app"], None)
        (self.tmp / "app").mkdir()
        (self.tmp / "srv/app").mkdir(parents=True)
        with self.assertRaises(DrillError):
            locate_payload(self.tmp, ["/srv/app"], None)

    def test_symlinked_payload_is_rejected(self):
        (self.tmp / "real").mkdir()
        (self.tmp / "app").symlink_to(self.tmp / "real", target_is_directory=True)
        with self.assertRaises(DrillError):
            locate_payload(self.tmp, ["/srv/app"], None)

    def test_unsafe_payload_subdir_is_rejected(self):
        with self.assertRaises(ValueError):
            locate_payload(self.tmp, ["/srv/app"], "../etc")


class RemoveTreeTests(TempDirTestCase):
    def test_removes_read_only_directories(self):
        root = self.tmp / "restore"
        write_tree(root)
        (root / "uploads").chmod(stat.S_IRUSR | stat.S_IXUSR)
        remove_tree(root)
        self.assertFalse(root.exists())

    def test_removes_unreadable_directories_but_leaves_link_targets_alone(self):
        root, outside = self.tmp / "copy", self.tmp / "outside"
        write_tree(root)
        outside.mkdir(mode=0o555)
        (root / "uploads" / "link").symlink_to(outside)
        (root / "uploads").chmod(0)
        remove_tree(root)
        self.assertFalse(root.exists())
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o555)


class RedactTests(unittest.TestCase):
    def test_redacts_userinfo_only(self):
        self.assertEqual(
            redact_repository("rest:https://u:p@host:8000/r"),
            "rest:https://***@host:8000/r",
        )
        self.assertEqual(redact_repository("/srv/restic-repo"), "/srv/restic-repo")
        self.assertIsNone(redact_repository(None))


@unittest.skipUnless(shutil.which("restic"), "restic is not installed")
class RealResticTests(TempDirTestCase):
    """End-to-end against a real restic repository."""

    def setUp(self):
        super().setUp()
        self.source = self.tmp / "source"
        write_tree(self.source)
        self.env = dict(
            os.environ,
            RESTIC_REPOSITORY=str(self.tmp / "repo"),
            RESTIC_PASSWORD_FILE=str(self.tmp / "password"),
            RESTIC_CACHE_DIR=str(self.tmp / "cache"),
        )
        (self.tmp / "password").write_text("test-only-password\n")
        self.restic("init")
        self.manifest = self.tmp / "manifest.json"
        self.manifest.write_text(json.dumps(manifest_dict()))
        self.workdir = self.tmp / "work"
        self.workdir.mkdir()

    def restic(self, *args):
        subprocess.run(
            ["restic", "--quiet", *args],
            env=self.env,
            check=True,
            stdin=subprocess.DEVNULL,
            timeout=120,
        )

    def drill(self, snapshot="latest", env=None):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "backupcheckup",
                "drill",
                "--manifest",
                str(self.manifest),
                "--snapshot",
                snapshot,
                "--workdir",
                str(self.workdir),
                "--format",
                "json",
                "--timeout",
                "120",
            ],
            env=env or self.env,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        return result.returncode, json.loads(result.stdout)

    def test_good_backup_passes(self):
        self.restic("backup", str(self.source))
        code, report = self.drill()
        self.assertEqual(code, EXIT_PASSED, report)
        self.assertEqual(len(report["snapshot_id"]), 64)

    def test_backup_that_excluded_a_folder_fails(self):
        self.restic(
            "backup", "--exclude", str(self.source / "uploads"), str(self.source)
        )
        code, report = self.drill()
        self.assertEqual(code, EXIT_FAILED)
        failed = {c["path"] for c in report["checks"] if c["status"] == "failed"}
        self.assertEqual(failed, {"uploads/sample.txt"})

    def test_wrong_password_exits_2(self):
        self.restic("backup", str(self.source))
        (self.tmp / "bad").write_text("wrong\n")
        env = dict(self.env, RESTIC_PASSWORD_FILE=str(self.tmp / "bad"))
        code, report = self.drill(env=env)
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("wrong password", report["error"])

    def test_repository_is_not_modified(self):
        self.restic("backup", str(self.source))

        def listing():
            repo = self.tmp / "repo"
            return sorted(str(p.relative_to(repo)) for p in repo.rglob("*"))

        before = listing()
        self.drill()
        self.assertEqual(listing(), before)


if __name__ == "__main__":
    unittest.main()
