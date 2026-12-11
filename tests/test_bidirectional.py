"""Conversions must work BOTH ways, not just one direction.

docx -> pdf AND pdf -> docx, png -> docx AND docx -> png,
txt -> pptx AND pptx -> txt, md -> html AND html -> md, ...
"""

import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from converter_engine.converters import _extract_pdf_text_builtin, convert_file


class BidirectionalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.txt = self.dir / "doc.txt"
        self.txt.write_text(
            "Judul Laporan\n\nIsi dokumen penting.\nBaris kedua pengujian.\n",
            encoding="utf-8",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def convert(self, source, target_name):
        destination = self.dir / target_name
        ext = target_name.split(".", 1)[1]
        result = convert_file(source, destination, ext)
        self.assertTrue(destination.exists(), result)
        self.assertGreater(destination.stat().st_size, 0, result)
        self.assertNotIn("passthrough", result["strategy"], result)
        return destination, result

    def test_pdf_to_docx_and_back(self):
        pdf, _ = self.convert(self.txt, "doc.pdf")
        docx, _ = self.convert(pdf, "back.docx")
        xml = zipfile.ZipFile(docx).read("word/document.xml").decode()
        self.assertIn("Isi dokumen penting", xml)
        # And docx -> pdf again (LibreOffice when present).
        if shutil.which("soffice"):
            pdf2, _ = self.convert(docx, "again.pdf")
            self.assertTrue(pdf2.read_bytes().startswith(b"%PDF"))

    def test_builtin_pdf_text_extraction_without_external_tools(self):
        pdf, _ = self.convert(self.txt, "plain.pdf")
        text = _extract_pdf_text_builtin(pdf)
        self.assertIsNotNone(text)
        self.assertIn("Isi dokumen penting", text)

    def test_txt_to_pptx_and_back(self):
        pptx, result = self.convert(self.txt, "slides.pptx")
        self.assertEqual(result["strategy"], "builtin-pptx")
        back, _ = self.convert(pptx, "slides.txt")
        self.assertIn("Judul Laporan", back.read_text(encoding="utf-8"))
        odp, _ = self.convert(self.txt, "slides.odp")
        back2, _ = self.convert(odp, "slides2.txt")
        self.assertIn("Judul Laporan", back2.read_text(encoding="utf-8"))

    def test_image_to_docx_embeds_image(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow not installed")
        png = self.dir / "img.png"
        Image.new("RGB", (30, 20), (10, 120, 200)).save(png)
        docx, result = self.convert(png, "img.docx")
        self.assertEqual(result["strategy"], "image-embed-docx")
        names = zipfile.ZipFile(docx).namelist()
        self.assertTrue(any(n.startswith("word/media/") for n in names), names)
        pptx, _ = self.convert(png, "img.pptx")
        names = zipfile.ZipFile(pptx).namelist()
        self.assertTrue(any(n.startswith("ppt/media/") for n in names), names)

    def test_svg_to_png_and_back(self):
        svg = self.dir / "shape.svg"
        svg.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="80">'
            '<rect x="10" y="10" width="80" height="60" fill="#ff0000"/>'
            '<circle cx="50" cy="40" r="15" fill="blue"/></svg>',
            encoding="utf-8",
        )
        png, _ = self.convert(svg, "shape.png")
        self.assertTrue(png.read_bytes().startswith(b"\x89PNG"))
        back, _ = self.convert(png, "shape2.svg")
        self.assertIn("<svg", back.read_text(encoding="utf-8"))
        # The embedded-image SVG converts back to a raster too.
        png2, _ = self.convert(back, "shape2.png")
        self.assertTrue(png2.read_bytes().startswith(b"\x89PNG"))

    def test_markdown_html_both_ways(self):
        md = self.dir / "page.md"
        md.write_text("# Judul\n\nIsi **penting** dan [tautan](https://example.com).\n\n- satu\n- dua\n",
                      encoding="utf-8")
        html_file, _ = self.convert(md, "page.html")
        html_text = html_file.read_text(encoding="utf-8")
        self.assertIn("<h1>Judul</h1>", html_text)
        self.assertIn("<strong>penting</strong>", html_text)
        back, _ = self.convert(html_file, "back.md")
        md_text = back.read_text(encoding="utf-8")
        self.assertIn("# Judul", md_text)
        self.assertIn("**penting**", md_text)

    def test_document_pairs_both_ways(self):
        docx, _ = self.convert(self.txt, "a.docx")
        odt, _ = self.convert(docx, "a.odt")
        back, _ = self.convert(odt, "b.docx")
        self.assertTrue(zipfile.is_zipfile(back))
        epub, _ = self.convert(docx, "a.epub")
        back2, _ = self.convert(epub, "c.docx")
        xml = zipfile.ZipFile(back2).read("word/document.xml").decode()
        self.assertIn("Isi dokumen", xml)


if __name__ == "__main__":
    unittest.main()
