import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from converter_engine.converters import ConversionError, convert_file


class ConverterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, content):
        path = self.dir / name
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        return path

    def convert(self, source, target_name):
        destination = self.dir / target_name
        result = convert_file(source, destination, Path(target_name).suffix.lstrip(".")
                              if "." not in target_name[1:] or target_name.count(".") == 1
                              else target_name.split(".", 1)[1])
        self.assertTrue(destination.exists(), result)
        self.assertGreater(destination.stat().st_size, 0)
        return destination, result

    def test_audio_and_video_are_rejected_both_ways(self):
        mp3 = self.write("song.mp3", b"fake")
        with self.assertRaises(ConversionError):
            convert_file(mp3, self.dir / "song.txt", "txt")
        txt = self.write("note.txt", "hello")
        with self.assertRaises(ConversionError):
            convert_file(txt, self.dir / "note.mp4", "mp4")

    def test_text_to_documents(self):
        txt = self.write("note.txt", "# Judul\n\nIsi dokumen.\nBaris kedua.\n")
        for target in ("note.md", "note.html", "note.docx", "note.odt",
                       "note.epub", "note.rtf", "note.pdf", "note.json"):
            destination, _ = self.convert(txt, target)
            if target.endswith(".pdf"):
                self.assertTrue(destination.read_bytes().startswith(b"%PDF"))
            if target.endswith((".docx", ".odt", ".epub")):
                self.assertTrue(zipfile.is_zipfile(destination))

    def test_docx_round_trip_to_text(self):
        txt = self.write("a.txt", "Halo dunia converter\n")
        docx, _ = self.convert(txt, "a.docx")
        back, _ = self.convert(docx, "back.txt")
        self.assertIn("Halo dunia", back.read_text(encoding="utf-8"))

    def test_structured_data(self):
        csv_file = self.write("data.csv", "nama,umur\nRida,30\nSally,2\n")
        json_file, _ = self.convert(csv_file, "data.json")
        rows = json.loads(json_file.read_text(encoding="utf-8"))
        self.assertEqual(rows[0]["nama"], "Rida")
        xlsx, _ = self.convert(csv_file, "data.xlsx")
        back, _ = self.convert(xlsx, "back.csv")
        self.assertIn("Rida", back.read_text(encoding="utf-8"))
        yaml_file, _ = self.convert(json_file, "data.yaml")
        self.assertIn("Rida", yaml_file.read_text(encoding="utf-8"))
        xml_file, _ = self.convert(json_file, "data.xml")
        self.assertIn("Rida", xml_file.read_text(encoding="utf-8"))

    def test_archives(self):
        txt = self.write("file.txt", "isi arsip\n")
        archive, _ = self.convert(txt, "file.zip")
        # Single-file archive converts as its inner file.
        inner, _ = self.convert(archive, "inner.md")
        self.assertIn("isi arsip", inner.read_text(encoding="utf-8"))
        # Multi-file archive -> txt is a member listing.
        multi = self.dir / "multi.zip"
        with zipfile.ZipFile(multi, "w") as zf:
            zf.writestr("satu.txt", "1")
            zf.writestr("dua.txt", "2")
        listing, _ = self.convert(multi, "listing.txt")
        self.assertIn("satu.txt", listing.read_text(encoding="utf-8"))
        tarball = self.dir / "file.tar.gz"
        convert_file(archive, tarball, "tar.gz")
        self.assertTrue(tarball.exists())
        extracted, _ = self.convert(tarball, "extracted.txt")
        self.assertIn("isi arsip", extracted.read_text(encoding="utf-8"))

    def test_image_conversion(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow not installed")
        png = self.dir / "img.png"
        Image.new("RGBA", (20, 10), (255, 0, 0, 128)).save(png)
        jpg, _ = self.convert(png, "img.jpg")
        with Image.open(jpg) as image:
            self.assertEqual(image.format, "JPEG")
        meta, _ = self.convert(png, "img.json")
        self.assertEqual(json.loads(meta.read_text())["width"], 20)

    def test_unknown_binary_still_converts(self):
        blob = self.write("mystery.xyz123", bytes(range(256)))
        as_json, result = self.convert(blob, "mystery.json")
        payload = json.loads(as_json.read_text(encoding="utf-8"))
        self.assertEqual(payload["size_bytes"], 256)
        self.assertEqual(result["strategy"], "generic-metadata-base64")
        as_zip, _ = self.convert(blob, "mystery.zip")
        self.assertTrue(zipfile.is_zipfile(as_zip))

    def test_base64_round_trip(self):
        txt = self.write("secret.txt", "data penting\n")
        encoded, _ = self.convert(txt, "secret.b64")
        decoded, _ = self.convert(encoded, "decoded.txt")
        self.assertIn("data penting", decoded.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
