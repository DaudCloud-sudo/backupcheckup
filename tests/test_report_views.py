"""The terminal view and the web page made from a report."""

import copy
import json
import re
import stat
from html.parser import HTMLParser

from support import TempDirTestCase, manifest_dict, run_cli, write_tree

from backupcheckup.cli import EXIT_ERROR, EXIT_FAILED, EXIT_PASSED
from backupcheckup.html_view import render_html
from backupcheckup.summary import ReportError, readable_time, summarize
from backupcheckup.text_view import render_text

SHA = "a" * 64


class PageText(HTMLParser):
    """Collect the visible text and every tag and attribute of the page."""

    def __init__(self, page):
        super().__init__()
        self.tags, self.attributes, self.text, self.title = [], [], "", ""
        self.current = None
        self.feed(page)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.current = tag
        self.tags.append(tag)
        self.attributes += [(tag, name, value) for name, value in attrs]

    def handle_endtag(self, tag):
        self.current = None

    def handle_data(self, data):
        if self.current == "title":
            self.title += data
        elif self.current != "style":
            self.text += data


def check(path, name, status="passed", expected=None, actual=None, detail=None):
    return {
        "path": path,
        "check": name,
        "status": status,
        "expected": expected,
        "actual": actual,
        "detail": detail,
    }


def app_report(**changes) -> dict:
    """A passing app-check report in the shape the tool writes."""
    names = ("preflight", "image", "copy", "start", "fetch")
    report = {
        "schema_version": 1,
        "status": "passed",
        "exit_code": 0,
        "tool": {"name": "backupcheckup", "version": "0.6.0"},
        "run": {"finished_at": "2026-12-24T01:00:00Z", "duration_seconds": 3.2},
        "snapshot_id": None,
        "manifest": {"path": "m", "sha256": SHA, "fixture_version": "v1"},
        "payload_root": "/restore/app",
        "error": None,
        "checks": [
            check("(application)", "app_running"),
            check("uploads/a.txt", "served_sha256", expected=SHA, actual=SHA),
        ],
        "extra_files": [],
        "warnings": [],
        "not_covered": {"file_recovery": "not_run"},
        "application": {
            "image": "registry.example/app:1",
            "ready_seconds": 0.4,
            "stages": [
                {"name": name, "status": "passed", "duration_seconds": 0.1}
                for name in names
            ],
        },
    }
    report.update(changes)
    return report


class ReportViewTestCase(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.root = self.tmp / "restored"
        self.root.mkdir()
        write_tree(self.root)
        self.manifest = self.tmp / "manifest.json"
        self.manifest.write_text(json.dumps(manifest_dict()), encoding="utf-8")
        self.report = self.tmp / "report.json"
        self.page = self.tmp / "report.html"

    def verify(self) -> dict:
        args = ["verify", "--manifest", self.manifest, "--root", self.root]
        run_cli(*args, "--report", self.report)
        return json.loads(self.report.read_text(encoding="utf-8"))

    def make_page(self, *extra):
        return run_cli("report", self.report, "-o", self.page, *extra)

    def read_page(self) -> PageText:
        return PageText(self.page.read_text(encoding="utf-8"))


class TextViewTests(ReportViewTestCase):
    def test_a_pass_is_told_in_plain_words(self):
        text = render_text(self.verify(), saved_to="/reports/r.json")
        self.assertIn("All 3 listed files came back exactly as recorded.", text)
        self.assertIn("OK      Files present           3 of 3", text)
        self.assertIn("Report        /reports/r.json", text)
        self.assertNotIn("What went wrong", text)
        self.assertEqual(
            text.splitlines()[-1], "RESULT: PASSED (exit 0) fixture=test-v1"
        )

    def test_checks_that_could_not_run_are_not_counted_as_passed(self):
        (self.root / "uploads/sample.txt").unlink()
        text = render_text(self.verify())
        self.assertIn("FAILED  Files present           2 of 3", text)
        self.assertIn("OK      Content unchanged       2 of 2", text)
        self.assertIn("1 of 3 listed files did not come back as recorded.", text)

    def test_colour_only_when_asked_and_never_from_a_file_name(self):
        (self.root / "\x1b[32mPASSED").write_text("x")
        report = self.verify()
        plain, coloured = render_text(report), render_text(report, color=True)
        self.assertNotIn("\x1b", plain)
        self.assertIn("\\x1b[32mPASSED", plain)
        self.assertEqual(re.sub(r"\x1b\[[0-9;]*m", "", coloured), plain)

    def test_long_lists_are_cut_and_say_so(self):
        report = self.verify()
        report["status"], report["exit_code"] = "failed", 1
        report["checks"] = [
            check(f"f{n:03}", "required_file", "failed", detail="missing")
            for n in range(25)
        ]
        report["extra_files"] = [{"path": f"x{n}", "type": "file"} for n in range(9)]
        text = render_text(report)
        self.assertIn("f019: missing", text)
        self.assertNotIn("f020", text)
        self.assertIn("... and 5 more. The JSON report lists them all.", text)
        self.assertIn("9 other files in the backup are not on your list", text)
        self.assertIn("x4 and 4 more", text)

    def test_app_check(self):
        text = render_text(app_report())
        self.assertIn("answered after 0.4 s, with no network", text)
        self.assertIn("started and served 1 listed document correctly.", text)

    def test_app_that_does_not_start(self):
        reason = "the app exited with code 1: catalog.csv not found"
        report = app_report(status="failed", exit_code=1)
        report["checks"] = [
            check("(application)", "app_running", "failed", detail=reason),
            check("uploads/a.txt", "served_sha256", "not_run"),
        ]
        text = render_text(report)
        self.assertIn("The app: exited with code 1: catalog.csv not found", text)
        self.assertIn("The restored app did not start properly.", text)
        self.assertIn("-       Documents correct       not checked", text)

    def test_app_that_serves_the_wrong_document(self):
        report = app_report(status="failed", exit_code=1)
        report["checks"][1].update(
            status="failed", actual="b" * 64, detail="GET /1: HTTP 200"
        )
        text = render_text(report)
        self.assertIn("started, but did not serve the right documents", text)
        self.assertIn("expected " + SHA, text)
        self.assertIn("actual   " + "b" * 64, text)


class ReadableTimeTests(TempDirTestCase):
    def test_times(self):
        for value, like, expected in (
            ("2026-12-24T01:02:03Z", None, "24 December 2026, 01:02 (UTC)"),
            (
                "2026-12-24T01:02:03.123456789+01:00",
                None,
                "24 December 2026, 01:02 (UTC+01:00)",
            ),
            (
                "2026-12-23T23:30:00.5Z",
                "2026-12-24T00:10:00+01:00",
                "24 December 2026, 00:30 (UTC+01:00)",
            ),
            ("2026-12-24T01:02:03Z", "nonsense", "24 December 2026, 01:02 (UTC)"),
            (
                "9999-12-31T23:59:59Z",
                "2026-12-24T00:10:00+01:00",
                "31 December 9999, 23:59 (UTC)",
            ),
            ("yesterday", None, "yesterday"),
            ("", None, "unknown time"),
        ):
            with self.subTest(value, like=like):
                self.assertEqual(readable_time(value, like), expected)


class HtmlReportTests(ReportViewTestCase):
    def test_page_for_a_good_backup(self):
        self.verify()
        code, out, _ = self.make_page("--title", "Customer documents")
        self.assertEqual(code, EXIT_PASSED)
        self.assertIn("Wrote", out)
        page = self.read_page()
        self.assertEqual(
            page.title, "This backup passed its check-up: Customer documents"
        )
        self.assertIn("All 3 listed files came back exactly as recorded.", page.text)
        self.assertIn("whether the app starts", page.text)
        self.assertNotIn("What went wrong", page.text)
        self.assertEqual(stat.S_IMODE(self.page.stat().st_mode), 0o600)

    def test_a_bad_backup_makes_a_page_and_the_page_says_so(self):
        (self.root / "uploads/sample.txt").unlink()
        self.assertEqual(self.verify()["exit_code"], EXIT_FAILED)
        code, _, _ = self.make_page()
        self.assertEqual(code, EXIT_PASSED)  # the page was written
        page = self.read_page()
        self.assertEqual(page.title, "This backup failed its check-up")
        self.assertIn("uploads/sample.txt", page.text)
        self.assertIn("missing from the backup", page.text)

    def test_page_loads_and_runs_nothing(self):
        self.verify()
        self.make_page()
        page = self.read_page()
        self.assertFalse({"script", "link", "img", "iframe", "a"} & set(page.tags))
        policy = next(v for _, n, v in page.attributes if n == "content" and "src" in v)
        self.assertTrue(policy.startswith("default-src 'none';"))
        self.assertNotIn("url(", self.page.read_text(encoding="utf-8"))

    def test_names_from_the_backup_cannot_change_the_page(self):
        evil = "</title><script>alert(1)</script><img src=x onerror=alert(2)>\x1b\u202e"
        report = self.verify()
        report["checks"][0].update(path=evil, status="failed", detail=evil)
        report["checks"][1].update(status="failed", expected=evil, actual=evil)
        report["warnings"] = [evil]
        report["extra_files"] = [{"path": evil, "type": "file"}]
        report["not_covered"][evil] = "not_run"
        report["manifest"]["fixture_version"] = report["payload_root"] = evil
        report["tool"]["version"] = report["error"] = evil
        report["status"], report["exit_code"] = "error", 2
        html = render_html(report, report_sha256=SHA, title=evil + '"')
        page = PageText(html)
        self.assertFalse({"script", "img"} & set(page.tags))
        self.assertFalse([n for _, n, _ in page.attributes if n.startswith("on")])
        self.assertNotIn("\x1b", html)
        self.assertNotIn("\u202e", html)
        self.assertIn("<script>alert(1)</script>", page.text)

    def test_app_check_page(self):
        page = PageText(render_html(app_report(), report_sha256=SHA))
        self.assertEqual(page.title, "The restored app works")
        self.assertIn("registry.example/app:1", page.text)

    def test_existing_page_is_kept_without_force(self):
        self.verify()
        self.page.write_text("mine")
        code, _, err = self.make_page()
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("--force", err)
        self.assertEqual(self.page.read_text(), "mine")
        self.assertEqual(self.make_page("--force")[0], EXIT_PASSED)

    def test_the_json_report_is_never_replaced(self):
        self.verify()
        before = self.report.read_bytes()
        self.page = self.report
        code, _, err = self.make_page("--force")
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn("would overwrite the input file", err)
        self.assertEqual(self.report.read_bytes(), before)

    def test_a_page_that_cannot_be_written_is_a_clear_error(self):
        self.verify()
        self.page = self.tmp / "no-such-dir" / "report.html"
        code, _, err = self.make_page()
        self.assertEqual(code, EXIT_ERROR)
        self.assertIn(f"cannot write {self.page}: No such file or directory", err)

    def test_files_that_are_not_reports_are_errors(self):
        incomplete, deep = '{"schema_version": 1}', "[" * 200_000
        for text in ("", "[]", "{}", incomplete, "not json", "\x00", deep):
            with self.subTest(text[:30]):
                self.report.write_text(text)
                code, _, err = self.make_page()
                self.assertEqual(code, EXIT_ERROR)
                self.assertTrue(err.startswith("backupcheckup: error: "), err)
                self.assertFalse(self.page.exists())

    def test_every_missing_or_wrong_field_is_an_error_and_not_a_crash(self):
        for report in (self.verify(), app_report()):
            for key in report:
                for change in ("missing", "wrong"):
                    broken = copy.deepcopy(report)
                    if change == "missing":
                        del broken[key]
                    else:
                        broken[key] = 7
                    with self.subTest(key, change=change):
                        try:
                            page = render_html(broken, report_sha256=SHA)
                        except ReportError:
                            continue
                        self.assertIn("</html>", page)

    def test_unknown_status_is_never_shown_as_a_pass(self):
        report = self.verify()
        for change in (
            {"status": "PASSED"},
            {"status": None},
            {"status": ["passed"]},
            {"exit_code": 1},
            {"status": "failed"},
            {"error": "restic failed"},
            {"checks": []},
        ):
            with self.subTest(change), self.assertRaises(ReportError):
                summarize({**report, **change})
        for status in ("odd", "failed", "error", "not_run"):
            broken = copy.deepcopy(report)
            broken["checks"][0]["status"] = status
            with self.subTest(check=status), self.assertRaises(ReportError):
                summarize(broken)
