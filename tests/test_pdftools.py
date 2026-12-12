"""PDF tools: merge, split, extract, rotate, remove-pages, info."""

import tempfile
import unittest
import zipfile
from pathlib import Path

from pypdf import PdfReader, PdfWriter

from converter_engine import pdftools
from converter_engine.converters import ConversionError


def make_pdf(path: Path, widths: list[int], password: str = "") -> Path:
    writer = PdfWriter()
    for width in widths:  # page width identifies the page in assertions
        writer.add_blank_page(width=width, height=800)
    if password:
        writer.encrypt(password)
    with open(path, "wb") as handle:
        writer.write(handle)
    return path


def page_widths(path: Path) -> list[int]:
    return [int(page.mediabox.width) for page in PdfReader(str(path)).pages]


class PdfToolsTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="pdftools-"))
        self.a = make_pdf(self.dir / "a.pdf", [100, 101, 102])
        self.b = make_pdf(self.dir / "b.pdf", [200, 201])

    def test_merge_in_order(self):
        out = self.dir / "merged.pdf"
        info = pdftools.merge_pdfs([self.a, self.b], out)
        self.assertEqual(info["pages"], 5)
        self.assertEqual(page_widths(out), [100, 101, 102, 200, 201])
        info = pdftools.merge_pdfs([self.b, self.a], out)
        self.assertEqual(page_widths(out), [200, 201, 100, 101, 102])

    def test_merge_needs_two_pdfs(self):
        with self.assertRaises(ConversionError):
            pdftools.merge_pdfs([self.a], self.dir / "x.pdf")
        fake = self.dir / "fake.pdf"
        fake.write_bytes(b"not a pdf at all")
        with self.assertRaises(ConversionError):
            pdftools.merge_pdfs([self.a, fake], self.dir / "x.pdf")

    def test_split_all_and_every(self):
        parts, info = pdftools.split_pdf(self.a, self.dir / "all")
        self.assertEqual(info["parts"], 3)
        self.assertEqual([page_widths(p) for p in parts],
                         [[100], [101], [102]])
        parts, _ = pdftools.split_pdf(self.a, self.dir / "every",
                                      mode="every", every=2)
        self.assertEqual([page_widths(p) for p in parts],
                         [[100, 101], [102]])

    def test_split_ranges_and_extract(self):
        parts, _ = pdftools.split_pdf(self.a, self.dir / "ranges",
                                      mode="ranges", ranges="1-2,3")
        self.assertEqual([page_widths(p) for p in parts],
                         [[100, 101], [102]])
        parts, info = pdftools.split_pdf(self.a, self.dir / "extract",
                                         mode="extract", ranges="3,1")
        self.assertEqual(len(parts), 1)
        self.assertEqual(page_widths(parts[0]), [102, 100])  # spec order

    def test_page_spec_open_ended_and_reversed(self):
        self.assertEqual(pdftools.parse_page_groups("2-", 3), [[1, 2]])
        self.assertEqual(pdftools.parse_page_groups("3-1", 3), [[2, 1, 0]])
        self.assertEqual(pdftools.parse_page_groups("-2", 3), [[0, 1]])
        with self.assertRaises(ConversionError):
            pdftools.parse_page_groups("4", 3)
        with self.assertRaises(ConversionError):
            pdftools.parse_page_groups("x", 3)

    def test_rotate_and_remove_pages(self):
        out = self.dir / "rotated.pdf"
        info = pdftools.rotate_pdf(self.a, out, 90, pages="2")
        self.assertEqual(info["rotated"], 1)
        rotations = [page.rotation for page in PdfReader(str(out)).pages]
        self.assertEqual(rotations, [0, 90, 0])
        out = self.dir / "trimmed.pdf"
        info = pdftools.remove_pages(self.a, out, "2")
        self.assertEqual(info["pages"], 2)
        self.assertEqual(page_widths(out), [100, 102])
        with self.assertRaises(ConversionError):
            pdftools.remove_pages(self.a, out, "1-3")

    def test_info_and_password(self):
        locked = make_pdf(self.dir / "locked.pdf", [100], password="rahasia")
        with self.assertRaises(ConversionError):
            pdftools.pdf_info(locked)
        info = pdftools.pdf_info(locked, password="rahasia")
        self.assertEqual(info["pages"], 1)
        self.assertTrue(info["encrypted"])
        info = pdftools.pdf_info(self.a)
        self.assertEqual(info["pages"], 3)
        self.assertFalse(info["encrypted"])

    def test_zip_parts(self):
        parts, _ = pdftools.split_pdf(self.b, self.dir / "parts")
        bundle = pdftools.zip_files(parts, self.dir / "b-split.zip")
        with zipfile.ZipFile(bundle) as archive:
            self.assertEqual(len(archive.namelist()), 2)


if __name__ == "__main__":
    unittest.main()
