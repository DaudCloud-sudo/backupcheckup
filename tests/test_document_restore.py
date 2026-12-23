"""Offline rehearsal with GNU tar and the project's synthetic document service.

The app's own request handler and BackupCheckup's HTTP client exchange HTTP
bytes in memory. This substitutes for Podman and network transport only.
Run only against a reviewed checkout. The example server runs as this user.
"""

import io
import json
import os
import runpy
import shutil
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import support
from support import TempDirTestCase
from test_cli import run

from backupcheckup import fetch_helper

EXAMPLES = Path(support.__file__).resolve().parents[1] / "examples"
LISTED = (
    "app/server.py",
    "config/app.conf",
    "uploads/invoice.txt",
    "uploads/contract.txt",
)


class Exchange:
    """Provide one request and response stream without opening a listening port."""

    def __init__(self, handler):
        self.handler = handler
        self.request = io.BytesIO()
        self.response = io.BytesIO()

    def sendall(self, data):
        self.request.write(data)

    def makefile(self, mode):
        stream = SimpleNamespace(
            makefile=lambda *args: io.BytesIO(self.request.getvalue()),
            sendall=self.response.write,
        )
        self.handler(stream, ("127.0.0.1", 0), None)
        return io.BytesIO(self.response.getvalue())

    def close(self):
        pass


class LocalApp:
    """Use only the bundled demo code. No container or namespace is created."""

    binary = "qa-local"
    handler = None
    log = ""

    def version(self):
        return "simulated"

    def ensure_image(self, image, timeout):
        return "simulated"

    def start(self, *, source, **kwargs):
        with mock.patch("http.server.ThreadingHTTPServer") as server:
            try:
                runpy.run_path(str(source / "app/server.py"))
            except FileNotFoundError as exc:
                self.log = str(exc)
            else:
                self.handler = server.call_args.args[1]

    def state(self, name):
        return SimpleNamespace(running=self.handler is not None, pid=1, exit_code=1)

    def fetch(self, pid, port, urls, deadline):
        def connect(connection):
            connection.sock = Exchange(self.handler)

        with mock.patch("http.client.HTTPConnection.connect", connect):
            return [fetch_helper.fetch(port, url, deadline) for url in urls]

    def logs(self, name):
        return self.log

    def remove(self, name):
        pass


@unittest.skipIf(os.geteuid() == 0, "use an ordinary Linux account")
class DocumentRestoreTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.source = self.tmp / "source"
        shutil.copytree(EXAMPLES / "documents-app", self.source)
        self.root = self.tmp / "restored"
        self.root.mkdir()
        self.scratch = self.tmp / "scratch"
        self.scratch.mkdir()
        self.manifest = self.tmp / "manifest.json"
        code, _, err = run(
            [
                "create-manifest",
                "--source",
                str(self.source),
                "--fixture-version",
                "qa",
                "-o",
                str(self.manifest),
                *LISTED,
            ]
        )
        self.assertEqual(code, 0, err)

    def restore(self, *options):
        archive = self.tmp / "backup.tar"
        subprocess.run(
            ["tar", "-cf", archive, *options, "-C", self.source, "."],
            check=True,
            timeout=10,
        )
        subprocess.run(
            ["tar", "-xpf", archive, "-C", self.root], check=True, timeout=10
        )

    def check(self, command, expected, *options):
        target = self.tmp / (command + ".json")
        code, out, err = run(
            [
                command,
                "--manifest",
                str(self.manifest),
                "--root",
                str(self.root),
                "--report",
                str(target),
                "--format",
                "json",
                *options,
            ]
        )
        self.assertEqual(code, expected, err or out)
        result = json.loads(out)
        self.assertEqual(result["exit_code"], expected)
        self.assertEqual(json.loads(target.read_text()), result)
        return result

    def app_check(self, expected):
        self.assertEqual(self.check("verify", 0)["summary"]["passed"], 12)
        with mock.patch("backupcheckup.cli.Podman", return_value=LocalApp()):
            result = self.check(
                "app-check",
                expected,
                "--app",
                str(EXAMPLES / "documents-app.profile.json"),
                "--workdir",
                str(self.scratch),
            )
        self.assertEqual(list(self.scratch.iterdir()), [])
        self.assertEqual(result["application"]["cleanup"], "removed")
        return result

    def test_complete_archive_serves_both_documents(self):
        self.restore()
        self.assertEqual(self.app_check(0)["summary"]["passed"], 3)

    def test_excluded_catalog_blocks_startup(self):
        self.restore("--exclude=*.csv")
        report = self.app_check(1)
        self.assertIn("catalog.csv", report["application"]["log_tail"])
        self.assertEqual(report["summary"]["not_run"], 2)

    def test_swapped_catalog_returns_two_wrong_http_200_responses(self):
        self.restore()
        path = self.root / "data/catalog.csv"
        header, first, second = path.read_text().splitlines()
        path.write_text(f"{header}\n2{first[1:]}\n1{second[1:]}\n")
        report = self.app_check(1)
        startup, *documents = report["checks"]
        self.assertEqual(startup["status"], "passed")
        self.assertEqual(len(documents), 2)
        for check in documents:
            self.assertIn("HTTP 200", check["detail"])
            self.assertEqual(check["status"], "failed")
            self.assertNotEqual(check["actual"], check["expected"])

    def test_mode_change_only_fails_mode(self):
        self.restore()
        path = self.root / "config/app.conf"
        path.chmod((path.stat().st_mode & 0o777) ^ 0o040)
        report = self.check("verify", 1)
        failed = [c["check"] for c in report["checks"] if c["status"] == "failed"]
        self.assertEqual(failed, ["mode"])

    def test_unreadable_document_is_an_execution_error(self):
        self.restore()
        (self.root / "uploads/invoice.txt").chmod(0)
        report = self.check("verify", 2)
        self.assertEqual(report["summary"]["error"], 1)
