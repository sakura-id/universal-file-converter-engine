"""Staged uploads: upload first, convert second by upload_id."""

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("ENGINE_COUNT", "1")
os.environ.setdefault("WORKERS_PER_ENGINE", "1")
os.environ.setdefault("JOBS_PER_WORKER", "2")
os.environ.setdefault("JOBS_PER_ENGINE", "2")

from converter_engine.converters import ConversionError
from converter_engine.server import ConverterService


class StagedUploadTest(unittest.TestCase):
    def setUp(self):
        self.service = ConverterService(
            data_dir=Path(tempfile.mkdtemp(prefix="uploads-")))

    def test_store_load_delete_roundtrip(self):
        meta = self.service.store_upload("laporan.csv", b"a,b\n1,2\n")
        self.assertEqual(meta["filename"], "laporan.csv")
        self.assertEqual(meta["size"], 8)
        loaded, path = self.service.load_upload(meta["upload_id"])
        self.assertEqual(loaded["upload_id"], meta["upload_id"])
        self.assertEqual(path.read_bytes(), b"a,b\n1,2\n")
        self.assertTrue(self.service.delete_upload(meta["upload_id"]))
        with self.assertRaises(ConversionError):
            self.service.load_upload(meta["upload_id"])

    def test_invalid_and_unknown_ids(self):
        with self.assertRaises(ConversionError):
            self.service.load_upload("../../etc/passwd")
        with self.assertRaises(ConversionError):
            self.service.load_upload("0" * 32)
        self.assertFalse(self.service.delete_upload("nope"))

    def test_filename_is_sanitised(self):
        meta = self.service.store_upload("../../evil.csv", b"x")
        self.assertEqual(meta["filename"], "evil.csv")
        _loaded, path = self.service.load_upload(meta["upload_id"])
        self.assertIn("uploads", path.parts)


if __name__ == "__main__":
    unittest.main()
