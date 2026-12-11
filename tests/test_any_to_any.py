"""The user freely chooses source -> target; the engine restricts no pair.

Any file type converts to any other file type (except audio/video):
txt -> png, exe -> pptx, png -> sqlite, csv -> obj, zip -> epub, ...
"""

import sqlite3
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from converter_engine.converters import convert_file


class AnyToAnyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.txt = self.dir / "doc.txt"
        self.txt.write_text("Judul\n\nIsi dokumen.\n", encoding="utf-8")
        self.binary = self.dir / "program.exe"
        self.binary.write_bytes(bytes(range(256)) * 2)

    def tearDown(self):
        self.tmp.cleanup()

    def convert(self, source, target_name):
        destination = self.dir / target_name
        ext = target_name.split(".", 1)[1]
        result = convert_file(source, destination, ext)
        self.assertTrue(destination.exists(), result)
        self.assertGreater(destination.stat().st_size, 0, result)
        return destination, result

    def test_text_to_image_model_font_database(self):
        png, _ = self.convert(self.txt, "doc.png")
        self.assertTrue(png.read_bytes().startswith(b"\x89PNG"))
        svg, _ = self.convert(self.txt, "doc.svg")
        self.assertIn("<svg", svg.read_text(encoding="utf-8"))
        obj, _ = self.convert(self.txt, "doc.obj")
        self.assertIn("\nv ", obj.read_text(encoding="utf-8"))
        db, _ = self.convert(self.txt, "doc.sqlite")
        rows = sqlite3.connect(db).execute(
            "SELECT name, format FROM converted_file").fetchall()
        self.assertEqual(rows, [("doc.txt", "txt")])
        back, _ = self.convert(db, "back.json")
        self.assertIn("doc.txt", back.read_text(encoding="utf-8"))

    def test_binary_to_anything_user_chooses(self):
        for target in ("program.docx", "program.pptx", "program.png",
                       "program.json", "program.xml", "program.csv",
                       "program.xlsx", "program.zip", "program.obj",
                       "program.sqlite", "program.sql", "program.epub"):
            destination, result = self.convert(self.binary, target)
            if target.endswith((".docx", ".pptx", ".xlsx", ".zip", ".epub")):
                self.assertTrue(zipfile.is_zipfile(destination), target)
            if target.endswith(".png"):
                self.assertTrue(destination.read_bytes().startswith(b"\x89PNG"))

    def test_archive_to_anything_user_chooses(self):
        archive, _ = self.convert(self.txt, "doc.zip")
        for target in ("fromzip.epub", "fromzip.pptx", "fromzip.png",
                       "fromzip.docx", "fromzip.json"):
            self.convert(archive, target)

    def test_font_target_is_a_valid_font(self):
        try:
            from fontTools.ttLib import TTFont
        except ImportError:
            self.skipTest("fonttools not installed")
        ttf, _ = self.convert(self.txt, "doc.ttf")
        font = TTFont(str(ttf))
        self.assertIn("glyf", font or True)
        font.close()


if __name__ == "__main__":
    unittest.main()
