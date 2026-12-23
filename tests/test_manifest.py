import copy
import json
import unittest

from support import FIXTURE, TempDirTestCase, manifest_dict, write_tree

from backupcheckup.manifest import (
    MAX_MANIFEST_BYTES,
    ManifestError,
    create_manifest,
    load_manifest,
    parse_manifest,
)


class ParseManifestTests(unittest.TestCase):
    def test_valid_manifest(self):
        manifest = parse_manifest(manifest_dict())
        self.assertEqual(manifest.fixture_version, "test-v1")
        self.assertEqual(manifest.paths, set(FIXTURE))
        self.assertEqual(manifest.entries[0].mode, 0o640)

    def _invalid(self, mutate):
        data = manifest_dict()
        mutate(data)
        with self.assertRaises(ManifestError):
            parse_manifest(data)

    def test_rejects_invalid_documents(self):
        cases = {
            "not an object": lambda d: d.clear() or d.update({"x": 1}),
            "unknown top key": lambda d: d.update(extra=1),
            "missing files": lambda d: d.pop("files"),
            "schema 2": lambda d: d.update(schema_version=2),
            "schema as string": lambda d: d.update(schema_version="1"),
            "schema as bool": lambda d: d.update(schema_version=True),
            "empty fixture_version": lambda d: d.update(fixture_version=" "),
            "fixture_version not str": lambda d: d.update(fixture_version=1),
            "files empty": lambda d: d.update(files=[]),
            "files not list": lambda d: d.update(files={}),
            "entry not object": lambda d: d["files"].append("x"),
            "entry unknown key": lambda d: d["files"][0].update(owner="root"),
            "entry missing mode": lambda d: d["files"][0].pop("mode"),
            "absolute path": lambda d: d["files"][0].update(path="/etc/passwd"),
            "traversal": lambda d: d["files"][0].update(path="../x"),
            "duplicate path": lambda d: d["files"].append(dict(d["files"][0])),
            "uppercase digest": lambda d: d["files"][0].update(
                sha256=d["files"][0]["sha256"].upper()
            ),
            "short digest": lambda d: d["files"][0].update(sha256="abc"),
            "mode 3 digits": lambda d: d["files"][0].update(mode="644"),
            "mode not octal": lambda d: d["files"][0].update(mode="0948"),
            "mode as int": lambda d: d["files"][0].update(mode=420),
        }
        for name, mutate in cases.items():
            with self.subTest(name):
                self._invalid(mutate)

    def test_rejects_non_object(self):
        with self.assertRaises(ManifestError):
            parse_manifest([])


class LoadManifestTests(TempDirTestCase):
    def _write(self, text):
        path = self.tmp / "manifest.json"
        path.write_text(text, encoding="utf-8")
        return path

    def test_loads_and_hashes(self):
        path = self._write(json.dumps(manifest_dict()))
        manifest, sha = load_manifest(path)
        self.assertEqual(len(manifest.entries), 3)
        self.assertEqual(len(sha), 64)

    def test_rejects_bad_files(self):
        valid = json.dumps(manifest_dict())
        cases = {
            "not json": "{",
            "duplicate key": valid[:-1] + ', "files": []}',
            "NaN": '{"schema_version": NaN}',
        }
        for name, text in cases.items():
            with self.subTest(name), self.assertRaises(ManifestError):
                load_manifest(self._write(text))

    def test_rejects_invalid_utf8(self):
        path = self.tmp / "manifest.json"
        path.write_bytes(b"\xff\xfe")
        with self.assertRaises(ManifestError):
            load_manifest(path)

    def test_rejects_missing_file(self):
        with self.assertRaises(ManifestError):
            load_manifest(self.tmp / "absent.json")

    def test_rejects_oversized_file(self):
        path = self.tmp / "big.json"
        path.write_bytes(b" " * (MAX_MANIFEST_BYTES + 1))
        with self.assertRaises(ManifestError):
            load_manifest(path)


class CreateManifestTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        write_tree(self.tmp)

    def test_records_digests_and_modes(self):
        data = create_manifest(self.tmp, list(FIXTURE), "test-v1")
        self.assertEqual(data, manifest_dict())

    def test_output_round_trips(self):
        data = create_manifest(self.tmp, list(FIXTURE), "test-v1")
        self.assertEqual(
            parse_manifest(copy.deepcopy(data)), parse_manifest(manifest_dict())
        )

    def test_rejects_missing_source_file(self):
        with self.assertRaises(ManifestError):
            create_manifest(self.tmp, ["nope.txt"], "v")

    def test_rejects_symlink_in_source(self):
        (self.tmp / "link").symlink_to(self.tmp / "data/records.csv")
        with self.assertRaises(ManifestError):
            create_manifest(self.tmp, ["link"], "v")

    def test_rejects_empty_path_list(self):
        with self.assertRaises(ManifestError):
            create_manifest(self.tmp, [], "v")


if __name__ == "__main__":
    unittest.main()
