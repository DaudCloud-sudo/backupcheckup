import contextlib
import http.client
import http.server
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from support import IS_ROOT, TempDirTestCase, manifest_dict, write_tree

from backupcheckup import fetch_helper
from backupcheckup.cli import EXIT_ERROR, EXIT_FAILED, EXIT_PASSED, main
from backupcheckup.text_view import render_text

# A stand-in for podman. FAKE_MODE selects the behaviour, FAKE_LOG records
# every call. "run" stores the mounted directory; the test's HTTP server then
# serves files from it, so the real fetch helper talks real HTTP.
FAKE_PODMAN = textwrap.dedent(
    """\
    #!{python}
    import json, os, sys, time

    mode = os.environ.get("FAKE_MODE", "ok")
    state = os.environ["FAKE_STATE"]
    args = sys.argv[1:]
    with open(os.environ["FAKE_LOG"], "a") as log:
        log.write(json.dumps(args) + "\\n")

    def fail(code, message):
        sys.stderr.write(message + "\\n")
        sys.exit(code)

    if args[0] == "--version":
        print("podman version 5.7.0 fake")
    elif args[:2] == ["image", "exists"]:
        if mode == "store_error":
            fail(125, "Error: database is locked")
        sys.exit(1 if mode in ("pull", "pull_fail") else 0)
    elif args[0] == "pull" and mode == "pull_fail":
        fail(125, "Error: manifest unknown")
    elif args[:2] == ["image", "inspect"]:
        print("sha256:feed")
    elif args[0] == "run":
        if mode.startswith("run_error"):
            fail(125, "Error: invalid mount")
        if mode == "no_command":
            fail(127, "Error: executable file not found")
        volume = next(a for a in args if a.startswith("--volume="))
        with open(state, "w") as handle:
            handle.write(volume[len("--volume="):].split(":")[0])
    elif args[:2] == ["container", "inspect"]:
        dead = mode.startswith("crash") or os.path.exists(state + ".dead")
        print("false 0 1" if dead else "true 4242 0")
    elif args[0] == "unshare":
        request = json.loads(args[-1])
        if mode != "host_netns":
            request["host_netns"] = 0  # there is no real namespace to enter here
        if mode == "dies" and len(request["urls"]) > 1:
            open(state + ".dead", "w").close()
        os.execv(args[3], args[3:-1] + [json.dumps(request)])
    elif args[0] == "logs":
        if mode == "crash_slow_logs":
            time.sleep(30)
        sys.stderr.write("Traceback\\nFileNotFoundError: data/catalog.csv\\n")
    elif args[0] == "rm" and mode.endswith("rm_fail"):
        fail(125, "Error: container is stuck")
    elif args[0] == "rm" and mode == "crash_slow_rm":
        time.sleep(1.5)
    """
)

DOCUMENTS = [
    {"url": "/documents/1", "path": "uploads/sample.txt"},
    {"url": "/records", "path": "data/records.csv"},
]


class AppServer(http.server.ThreadingHTTPServer):
    """Plays the restored app: serves files from the mounted copy."""

    daemon_threads = True

    def __init__(self, state: Path):
        super().__init__(("127.0.0.1", 0), AppHandler)
        self.state = state
        self.behaviour = "ok"
        self.requests = 0


class AppHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body=b"", length=None, **headers):
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body) if length is None else length))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        server = self.server
        server.requests += 1
        behaviour = server.behaviour
        path = {d["url"]: d["path"] for d in DOCUMENTS}[self.path]
        if behaviour == "warming_up" and server.requests < 3:
            return self.reply(503)
        if behaviour == "always_503":
            return self.reply(503)
        if behaviour == "slow_start":
            time.sleep(2)
        if behaviour == "redirect":
            return self.reply(302, Location="/elsewhere")
        body = (Path(server.state.read_text()) / path).read_bytes()
        if self.path == "/records" and behaviour == "missing":
            return self.reply(404)
        if self.path == "/records" and behaviour == "wrong_bytes":
            return self.reply(200, body + b"x")
        if self.path == "/records" and behaviour == "trickle":
            self.reply(200, length=1000)
            with contextlib.suppress(OSError):
                for _ in range(100):
                    self.wfile.write(b"x")
                    time.sleep(0.1)
            return None
        if self.path == "/records" and behaviour == "truncated":
            return self.reply(200, body, length=len(body) + 10)
        return self.reply(200, body)


class AppCheckHarness(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.fake = self.tmp / "podman"
        self.fake.write_text(FAKE_PODMAN.format(python=sys.executable))
        self.fake.chmod(0o755)
        self.log, self.state = self.tmp / "podman.log", self.tmp / "state"
        self.root, self.workdir = self.tmp / "restore", self.tmp / "work"
        self.workdir.mkdir()
        write_tree(self.root)
        self.manifest = self.tmp / "manifest.json"
        self.manifest.write_text(json.dumps(manifest_dict()))
        self.server = AppServer(self.state)
        threading.Thread(
            target=self.server.serve_forever, args=(0.02,), daemon=True
        ).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.profile = self.tmp / "app.json"
        self.write_profile()
        self.env = {"FAKE_LOG": str(self.log), "FAKE_STATE": str(self.state)}

    def write_profile(self, **changes):
        data = {
            "schema_version": 1,
            "image": "registry.example/app:1",
            "mount": "/srv/app",
            "command": ["python3", "app/server.py"],
            "port": self.server.server_address[1],
            "documents": DOCUMENTS,
        }
        data.update(changes)
        self.profile.write_text(json.dumps(data))

    def argv(self, *extra):
        argv = ["app-check", "--manifest", self.manifest, "--root", self.root]
        argv += ["--app", self.profile, "--workdir", self.workdir]
        argv += ["--podman", self.fake, "--start-timeout", "10", *extra]
        return [str(arg) for arg in argv]

    def app_check(self, *extra, mode="ok", behaviour="ok", uid=1000):
        self.server.behaviour = behaviour
        out, err = io.StringIO(), io.StringIO()
        env = {**self.env, "FAKE_MODE": mode}
        with (
            mock.patch.dict(os.environ, env),
            mock.patch("os.geteuid", return_value=uid),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = main(self.argv("--format", "json", *extra))
        report = json.loads(out.getvalue()) if out.getvalue().strip() else None
        return code, report, err.getvalue()

    def calls(self, *prefix):
        if not self.log.exists():
            return []
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        return [c for c in calls if c[: len(prefix)] == list(prefix)]

    def statuses(self, report):
        return {(c["path"], c["check"]): c["status"] for c in report["checks"]}

    def assert_cleaned_up(self):
        self.assertEqual(list(self.workdir.iterdir()), [])
        name = next(a for a in self.calls("run")[0] if a.startswith("--name="))
        self.assertEqual(self.calls("rm")[-1][-1], name[len("--name=") :])
        self.assertIn("--volumes", self.calls("rm")[-1])


class AppCheckTests(AppCheckHarness):
    def test_app_serving_the_restored_documents_passes(self):
        code, report, _ = self.app_check()
        self.assertEqual(code, EXIT_PASSED, report)
        self.assertEqual(report["scope"], "application_recovery")
        self.assertEqual(
            self.statuses(report),
            {
                ("(application)", "app_running"): "passed",
                ("uploads/sample.txt", "served_sha256"): "passed",
                ("data/records.csv", "served_sha256"): "passed",
            },
        )
        app = report["application"]
        self.assertEqual({s["status"] for s in app["stages"]}, {"passed"})
        self.assertEqual(app["image_id"], "sha256:feed")
        self.assertIsNone(app["log_tail"])
        self.assertNotIn("application_recovery", report["not_covered"])
        self.assertIn("file_recovery", report["not_covered"])
        self.assert_cleaned_up()

    def test_container_is_isolated_and_never_mounts_the_restore_itself(self):
        self.app_check()
        run = self.calls("run")[0]
        for flag in (
            "--network=none",
            "--userns=keep-id",
            "--cap-drop=all",
            "--security-opt=no-new-privileges",
            "--http-proxy=false",
            "--pull=never",
            "--image-volume=ignore",
        ):
            self.assertIn(flag, run)
        self.assertFalse([a for a in run if a.startswith(("--publish", "-p"))])
        volume = next(a for a in run if a.startswith("--volume="))
        self.assertIn(str(self.workdir.resolve()), volume)
        self.assertTrue(volume.endswith(":/srv/app:rw,Z"))
        self.assertNotIn(str(self.root), volume)
        self.assertIn("sha256:feed", run)  # the recorded image, not its tag
        self.assertNotIn("registry.example/app:1", run)

    def test_wrong_missing_truncated_or_redirected_documents_fail(self):
        for behaviour, detail in (
            ("wrong_bytes", "HTTP 200"),
            ("missing", "HTTP 404"),
            ("truncated", "10 bytes early"),
            ("redirect", "HTTP 302"),
        ):
            with self.subTest(behaviour):
                code, report, _ = self.app_check(behaviour=behaviour)
                self.assertEqual(code, EXIT_FAILED)
                failed = [c for c in report["checks"] if c["status"] == "failed"]
                self.assertEqual(failed[-1]["path"], "data/records.csv")
                self.assertIn(detail, failed[-1]["detail"])
                self.assertIn("FileNotFoundError", report["application"]["log_tail"])

    def test_app_that_crashes_on_start_fails_and_says_why(self):
        code, report, _ = self.app_check(mode="crash")
        self.assertEqual(code, EXIT_FAILED)
        self.assertIsNone(report["error"])
        app = report["checks"][0]
        self.assertEqual((app["check"], app["status"]), ("app_running", "failed"))
        self.assertIn("exited with code 1", app["detail"])
        self.assertIn("FileNotFoundError: data/catalog.csv", app["detail"])
        self.assertEqual({c["status"] for c in report["checks"][1:]}, {"not_run"})
        self.assert_cleaned_up()

    def test_app_that_never_answers_fails(self):
        self.write_profile(port=1)  # nothing listens here
        code, report, _ = self.app_check("--start-timeout", "1")
        self.assertEqual(code, EXIT_FAILED)
        self.assertIn("no HTTP response on port 1", report["checks"][0]["detail"])
        self.assert_cleaned_up()

    def test_app_that_dies_while_serving_fails(self):
        code, report, _ = self.app_check(mode="dies")
        self.assertEqual(code, EXIT_FAILED)
        self.assertIn("while serving documents", report["checks"][0]["detail"])

    def test_command_missing_from_the_restore_fails(self):
        code, report, _ = self.app_check(mode="no_command")
        self.assertEqual(code, EXIT_FAILED)
        self.assertIn("executable file not found", report["checks"][0]["detail"])

    def test_waits_while_the_app_answers_503(self):
        code, report, _ = self.app_check(behaviour="warming_up")
        self.assertEqual(code, EXIT_PASSED, report)
        code, report, _ = self.app_check("--start-timeout", "1", behaviour="always_503")
        self.assertEqual(code, EXIT_FAILED)
        self.assertIn("HTTP 503", report["checks"][1]["detail"])

    def test_start_timeout_is_one_deadline(self):
        code, report, _ = self.app_check("--start-timeout", "1", behaviour="slow_start")
        self.assertEqual(code, EXIT_FAILED)
        self.assertIn("within 1s (timed out)", report["checks"][0]["detail"])
        self.log.unlink()
        self.server.requests = 0
        code, _, _ = self.app_check(behaviour="warming_up")
        self.assertEqual(code, EXIT_PASSED)
        probes = [json.loads(call[-1]) for call in self.calls("unshare")[:-1]]
        self.assertGreater(len(probes), 1)
        self.assertEqual(len({probe["deadline"] for probe in probes}), 1)

    def test_trickling_response_cannot_outlast_the_timeout(self):
        start = time.monotonic()
        code, report, _ = self.app_check("--timeout", "1", behaviour="trickle")
        self.assertLess(time.monotonic() - start, 8)
        self.assertEqual(code, EXIT_FAILED)
        self.assertIn("timed out", report["checks"][2]["detail"])

    def test_documents_never_requested_are_not_reported_as_failed(self):
        self.write_profile(documents=DOCUMENTS[::-1])
        code, report, _ = self.app_check(
            "--timeout", "1", "--start-timeout", "1", behaviour="trickle"
        )
        self.assertEqual(code, EXIT_FAILED)
        self.assertEqual(
            [c["status"] for c in report["checks"]], ["passed", "failed", "not_run"]
        )

    def test_missing_image_is_pulled(self):
        code, _, _ = self.app_check(mode="pull")
        self.assertEqual(code, EXIT_PASSED)
        self.assertEqual(len(self.calls("pull")), 1)

    def test_problems_with_the_check_itself_are_errors_not_failures(self):
        for mode, text in (
            ("pull_fail", "manifest unknown"),
            ("store_error", "database is locked"),
            ("run_error", "invalid mount"),
            ("host_netns", "refusing to fetch from the host"),
        ):
            with self.subTest(mode):
                code, report, _ = self.app_check(mode=mode)
                self.assertEqual(code, EXIT_ERROR)
                self.assertIn(text, report["error"])
                self.assertEqual(list(self.workdir.iterdir()), [])

    def test_failed_cleanup_is_never_a_pass(self):
        code, report, _ = self.app_check(mode="rm_fail")
        self.assertEqual(code, EXIT_ERROR)
        self.assertEqual(report["application"]["cleanup"], "failed")
        self.assertIn("container is stuck", report["error"])
        self.assertEqual(set(self.statuses(report).values()), {"passed"})

    def test_failed_cleanup_is_reported_next_to_an_earlier_error(self):
        code, report, _ = self.app_check(mode="run_error_rm_fail")
        self.assertEqual(code, EXIT_ERROR)
        for text in ("invalid mount", "container is stuck", "backupcheckup-app-"):
            self.assertIn(text, report["error"])
        self.assertIn(report["error"].partition(": ")[2], render_text(report))

    def test_report_never_overwrites_an_input(self):
        for path in (self.manifest, self.profile):
            with self.subTest(path.name):
                before = path.read_bytes()
                code, _, err = self.app_check("--report", str(path))
                self.assertEqual(code, EXIT_ERROR)
                self.assertIn("would overwrite the input file", err)
                self.assertEqual(path.read_bytes(), before)

    def test_missing_podman_and_root_are_refused(self):
        code, report, _ = self.app_check("--podman", str(self.tmp / "nope"))
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("cannot run", report["error"])
        code, report, _ = self.app_check(uid=0)
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("unprivileged user", report["error"])
        self.assertEqual(self.calls("run"), [])

    def test_restore_is_left_exactly_as_it_was(self):
        def snapshot():
            return {
                str(p): (p.lstat().st_mode, p.lstat().st_mtime_ns, p.lstat().st_ino)
                for p in self.root.rglob("*")
            }

        before = snapshot()
        self.app_check()
        self.assertEqual(snapshot(), before)

    def test_inputs_and_outputs_inside_the_restore_are_refused(self):
        inside = self.root / "inside.json"
        inside.write_text(self.manifest.read_text())
        for option in ("--manifest", "--app", "--report"):
            with self.subTest(option):
                code, _, err = self.app_check(option, str(inside))
                self.assertEqual(code, EXIT_ERROR)
                self.assertIn(f"{option} must be outside --root", err)
        link = self.root / "report-link"
        link.symlink_to(self.tmp / "outside.json")
        code, _, err = self.app_check("--report", str(link))
        self.assertEqual(code, EXIT_ERROR)
        self.assertTrue(link.is_symlink())
        code, _, err = self.app_check("--workdir", str(self.root / "data"))
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("--workdir must be outside --root", err)

    @unittest.skipIf(IS_ROOT, "the command refuses to run as root")
    def test_sigterm_removes_the_container_and_the_copy(self):
        self.write_profile(port=1)
        for mode, moment in (
            ("ok", "unshare"),  # waiting for the app
            ("crash_slow_logs", "logs"),  # reading its log
            ("crash_slow_rm", "rm"),  # already cleaning up
        ):
            with self.subTest(moment):
                self.log.unlink(missing_ok=True)
                self.assert_sigterm_cleans_up(mode, moment)

    def assert_sigterm_cleans_up(self, mode, moment):
        src = str(Path(__file__).resolve().parent.parent / "src")
        env = {**os.environ, **self.env, "FAKE_MODE": mode, "PYTHONPATH": src}
        process = subprocess.Popen(
            [sys.executable, "-m", "backupcheckup"]
            + self.argv("--start-timeout", "60"),
            env=env,
            stdout=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 20
        while not self.calls(moment) and time.monotonic() < deadline:
            time.sleep(0.05)
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(timeout=20), EXIT_ERROR)
        self.assert_cleaned_up()


def _podman_works() -> bool:
    if IS_ROOT or shutil.which("podman") is None:
        return False
    probe = subprocess.run(["podman", "unshare", "true"], capture_output=True)
    return probe.returncode == 0


ISOLATED_APP = """
import http.server, socket, sys
try:
    socket.create_connection(("1.1.1.1", 443), 3)
except OSError:
    pass
else:
    sys.exit("the app reached the internet")
open("uploads/written-by-the-app", "w").close()
http.server.test(http.server.SimpleHTTPRequestHandler, port=8080, bind="127.0.0.1")
"""


@unittest.skipUnless(_podman_works(), "needs rootless podman")
class RealPodmanTests(AppCheckHarness):
    def test_app_is_offline_and_writes_only_to_its_copy(self):
        self.fake = "podman"
        self.write_profile(
            image="registry.access.redhat.com/ubi9/python-312-minimal:latest",
            command=["python3", "-c", ISOLATED_APP],
            port=8080,
            documents=[
                {"url": "/uploads/sample.txt", "path": "uploads/sample.txt"},
                # mode 0640: readable only because the app runs as the owner
                {"url": "/config/app.conf", "path": "config/app.conf"},
            ],
        )
        code, report, _ = self.app_check("--start-timeout", "60", uid=os.geteuid())
        self.assertEqual(code, EXIT_PASSED, report)
        self.assertFalse((self.root / "uploads/written-by-the-app").exists())
        self.assertEqual(list(self.workdir.iterdir()), [])
        left = subprocess.run(
            ["podman", "ps", "-aq", "--filter", "label=backupcheckup"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(left.stdout.strip(), "")

    def test_volume_declared_by_the_image_cannot_hide_restored_files(self):
        base = "registry.access.redhat.com/ubi9/python-312-minimal:latest"
        image = f"localhost/backupcheckup-test-{os.getpid()}"

        def podman(*args):
            subprocess.run(["podman", *args], check=True, capture_output=True)

        podman("create", f"--name=backupcheckup-test-{os.getpid()}", base)
        self.addCleanup(podman, "rm", f"backupcheckup-test-{os.getpid()}")
        change = "--change=VOLUME /srv/app/uploads"
        podman("commit", change, f"backupcheckup-test-{os.getpid()}", image)
        self.addCleanup(podman, "rmi", image)
        self.fake = "podman"
        self.write_profile(
            image=image,
            command=["python3", "-m", "http.server", "8080"],
            port=8080,
            documents=[{"url": "/uploads/sample.txt", "path": "uploads/sample.txt"}],
        )
        code, report, _ = self.app_check("--start-timeout", "60", uid=os.geteuid())
        self.assertEqual(code, EXIT_PASSED, report)


class FetchHelperTests(unittest.TestCase):
    def fetch(self, error):
        target = "http.client.HTTPConnection.request"
        with mock.patch(target, side_effect=error):
            return fetch_helper.fetch(8080, "/", time.monotonic() + 5)

    def test_app_problems_are_results_and_local_problems_are_raised(self):
        for error in (ConnectionRefusedError(), http.client.BadStatusLine("x")):
            self.assertIn(type(error).__name__, self.fetch(error)["error"])
        for error in (PermissionError(1, "denied"), OSError(24, "too many files")):
            with self.assertRaises(OSError):
                self.fetch(error)


class AppProfileTests(AppCheckHarness):
    def test_invalid_profiles_are_rejected_before_podman_runs(self):
        document = DOCUMENTS[0]
        for change, text in (
            ({"schema_version": 2}, "unsupported schema_version"),
            ({"extra": 1}, "unknown key"),
            ({"image": "--privileged"}, "container image reference"),
            ({"mount": "/"}, "mount must be"),
            ({"mount": "/srv/../etc"}, "mount must be"),
            ({"mount": "/srv:rw"}, "mount must be"),
            ({"command": "python3"}, "command must be"),
            ({"port": 0}, "port must be"),
            ({"port": True}, "port must be"),
            ({"documents": []}, "documents must be"),
            ({"documents": [document, document]}, "duplicate url"),
            ({"documents": [{**document, "path": "nope"}]}, "not in the manifest"),
            ({"documents": [{**document, "url": "http://x/"}]}, "url must start"),
            ({"documents": [{**document, "url": "/a b"}]}, "url must start"),
        ):
            with self.subTest(change):
                self.write_profile(**change)
                code, _, err = self.app_check()
                self.assertEqual(code, EXIT_ERROR)
                self.assertIn(text, err)
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()
