import os
import unittest

from support import FIXTURE, IS_ROOT, TempDirTestCase, digest, write_tree

from backupcheckup.checks import (
    CHECK_CONTENT,
    CHECK_MODE,
    CHECK_PRESENCE,
    ERROR,
    FAILED,
    NOT_RUN,
    PASSED,
    list_extra_files,
    required_file,
    sha256_file,
    validate_contract_path,
    verify_entry,
)
from backupcheckup.manifest import ManifestEntry


class RequiredFileTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.root = self.tmp
        self.uploads = self.root / "uploads"
        self.uploads.mkdir()
        self.document = self.uploads / "sample.txt"
        self.document.write_text("synthetic document\n", encoding="utf-8")

    def test_accepts_regular_file(self):
        self.assertEqual(required_file(self.root, "uploads/sample.txt"), self.document)

    def test_rejects_missing_file(self):
        with self.assertRaises(FileNotFoundError):
            required_file(self.root, "uploads/missing.txt")

    def test_rejects_missing_directory(self):
        with self.assertRaises(FileNotFoundError):
            required_file(self.root, "nowhere/sample.txt")

    def test_rejects_directory_as_file(self):
        with self.assertRaises(ValueError):
            required_file(self.root, "uploads")

    def test_rejects_file_used_as_directory(self):
        with self.assertRaises(ValueError):
            required_file(self.root, "uploads/sample.txt/inner")

    def test_rejects_unsafe_paths(self):
        for path in (
            "",
            "/etc/passwd",
            "uploads/../sample.txt",
            "uploads//sample.txt",
            "./uploads/sample.txt",
            "uploads/sample.txt/",
            "uploads/\0sample.txt",
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                required_file(self.root, path)

    def test_rejects_non_string_path(self):
        with self.assertRaises(ValueError):
            validate_contract_path(None)

    def test_rejects_file_symlink(self):
        (self.uploads / "link.txt").symlink_to(self.document)
        with self.assertRaises(ValueError):
            required_file(self.root, "uploads/link.txt")

    def test_rejects_directory_symlink(self):
        (self.root / "alias").symlink_to(self.uploads, target_is_directory=True)
        with self.assertRaises(ValueError):
            required_file(self.root, "alias/sample.txt")

    def test_rejects_fifo(self):
        os.mkfifo(self.uploads / "pipe")
        with self.assertRaises(ValueError):
            required_file(self.root, "uploads/pipe")


class Sha256Tests(TempDirTestCase):
    def test_digest_matches_hashlib(self):
        data = os.urandom(3 * 1024 * 1024 + 7)  # spans several read chunks
        path = self.tmp / "blob"
        path.write_bytes(data)
        self.assertEqual(sha256_file(path), digest(data))

    def test_refuses_symlink(self):
        target = self.tmp / "target"
        target.write_bytes(b"x")
        link = self.tmp / "link"
        link.symlink_to(target)
        with self.assertRaises(OSError):
            sha256_file(link)


def _by_check(results):
    return {r.check: r for r in results}


class VerifyEntryTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        write_tree(self.tmp)
        data, mode = FIXTURE["uploads/sample.txt"]
        self.entry = ManifestEntry("uploads/sample.txt", digest(data), mode)

    def test_all_checks_pass(self):
        results = _by_check(verify_entry(self.tmp, self.entry))
        self.assertEqual(
            {k: r.status for k, r in results.items()},
            {CHECK_PRESENCE: PASSED, CHECK_CONTENT: PASSED, CHECK_MODE: PASSED},
        )
        self.assertEqual(results[CHECK_MODE].actual, "0644")

    def test_missing_file_fails_and_skips_dependent_checks(self):
        (self.tmp / "uploads/sample.txt").unlink()
        results = _by_check(verify_entry(self.tmp, self.entry))
        self.assertEqual(results[CHECK_PRESENCE].status, FAILED)
        self.assertEqual(results[CHECK_PRESENCE].detail, "missing")
        self.assertEqual(results[CHECK_CONTENT].status, NOT_RUN)
        self.assertEqual(results[CHECK_MODE].status, NOT_RUN)

    def test_changed_content_fails_digest_only(self):
        with open(self.tmp / "uploads/sample.txt", "ab") as handle:
            handle.write(b"tampered\n")
        results = _by_check(verify_entry(self.tmp, self.entry))
        self.assertEqual(results[CHECK_CONTENT].status, FAILED)
        self.assertEqual(results[CHECK_CONTENT].expected, self.entry.sha256)
        self.assertNotEqual(results[CHECK_CONTENT].actual, self.entry.sha256)
        self.assertEqual(results[CHECK_MODE].status, PASSED)

    def test_wrong_mode_fails_even_with_correct_content(self):
        (self.tmp / "uploads/sample.txt").chmod(0o600)
        results = _by_check(verify_entry(self.tmp, self.entry))
        self.assertEqual(results[CHECK_CONTENT].status, PASSED)
        self.assertEqual(results[CHECK_MODE].status, FAILED)
        self.assertEqual(
            (results[CHECK_MODE].expected, results[CHECK_MODE].actual),
            ("0644", "0600"),
        )

    def test_special_mode_bits_are_compared(self):
        (self.tmp / "uploads/sample.txt").chmod(0o2644)
        results = _by_check(verify_entry(self.tmp, self.entry))
        self.assertEqual(results[CHECK_MODE].status, FAILED)

    def test_symlink_is_rejected_not_followed(self):
        real = self.tmp / "elsewhere.txt"
        (self.tmp / "uploads/sample.txt").rename(real)
        (self.tmp / "uploads/sample.txt").symlink_to(real)
        results = _by_check(verify_entry(self.tmp, self.entry))
        self.assertEqual(results[CHECK_PRESENCE].status, FAILED)
        self.assertEqual(results[CHECK_CONTENT].status, NOT_RUN)

    @unittest.skipIf(IS_ROOT, "root can read files regardless of mode")
    def test_unreadable_file_is_an_error_not_a_failure(self):
        path = self.tmp / "uploads/sample.txt"
        path.chmod(0o000)
        self.addCleanup(path.chmod, 0o644)
        results = _by_check(verify_entry(self.tmp, self.entry))
        self.assertEqual(results[CHECK_PRESENCE].status, PASSED)
        self.assertEqual(results[CHECK_CONTENT].status, ERROR)

    @unittest.skipIf(IS_ROOT, "root can traverse directories regardless of mode")
    def test_untraversable_directory_is_an_error(self):
        directory = self.tmp / "uploads"
        directory.chmod(0o000)
        self.addCleanup(directory.chmod, 0o755)
        results = _by_check(verify_entry(self.tmp, self.entry))
        self.assertEqual(results[CHECK_PRESENCE].status, ERROR)
        self.assertEqual(results[CHECK_CONTENT].status, NOT_RUN)


class ExtraFilesTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        write_tree(self.tmp)
        self.expected = set(FIXTURE)

    def test_no_extras(self):
        self.assertEqual(list_extra_files(self.tmp, self.expected), ([], []))

    def test_lists_extra_file_symlink_and_symlinked_directory(self):
        (self.tmp / "data/new.csv").write_text("x\n")
        (self.tmp / "uploads/link").symlink_to(self.tmp / "data/records.csv")
        (self.tmp / "dirlink").symlink_to(self.tmp / "data", target_is_directory=True)
        extras, warnings = list_extra_files(self.tmp, self.expected)
        self.assertEqual(
            extras,
            [
                {"path": "data/new.csv", "type": "file"},
                {"path": "dirlink", "type": "symlink"},
                {"path": "uploads/link", "type": "symlink"},
            ],
        )
        self.assertEqual(warnings, [])

    @unittest.skipIf(IS_ROOT, "root can read directories regardless of mode")
    def test_unreadable_directory_is_a_warning(self):
        locked = self.tmp / "locked"
        locked.mkdir()
        locked.chmod(0o000)
        self.addCleanup(locked.chmod, 0o755)
        _, warnings = list_extra_files(self.tmp, self.expected)
        self.assertEqual(len(warnings), 1)
        self.assertIn("locked", warnings[0])


if __name__ == "__main__":
    unittest.main()
