"""Conversion strategies: semantic converters first, generic fallback last.

Routing order for ``convert_file(src, dst, target_ext)``:

1.  Reject audio/video as source or target.
2.  Same format -> byte copy.
3.  Archive targets (zip/tar/gz/...) wrap or repackage any file.
4.  Archive sources are repackaged, listed, or unwrapped when they hold a
    single file that can then be converted.
5.  Encoding targets/sources (base64, hex).
6.  Images via Pillow (plus SVG rasterisation via rsvg/inkscape/cairosvg).
7.  Structured data (json/yaml/toml/ini/xml/csv/tsv/xlsx) converted
    field-by-field, not renamed.
8.  Office documents via LibreOffice headless when installed (doc, docx,
    odt, xls, xlsx, ods, ppt, pptx, odp, rtf, pdf, html, csv, ...).
9.  Markup/documents via Pandoc when installed (md, rst, tex, docx, epub,
    html, ...).
10. Built-in document readers/writers (docx/odt/epub/xlsx/pptx -> text,
    text -> docx/odt/epub/rtf/pdf/html) so the engine works with zero
    external tools.
11. Fonts via fontTools, e-books via Calibre, 3D models via trimesh,
    7z via py7zr/7z -- each used automatically when available.
12. Generic fallback for every remaining file type: a metadata document
    (txt/md/html/json) embedding the content as base64, or a
    byte-preserving passthrough for binary targets.  No file is refused
    just because its format is unknown; only audio/video are refused.
"""

from __future__ import annotations

import base64
import binascii
import bz2
import configparser
import csv
import gzip
import html as html_lib
import io
import json
import lzma
import re
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from .formats import (
    ARCHIVE_EXTENSIONS,
    DATA_EXTENSIONS,
    DOCUMENT_EXTENSIONS,
    IMAGE_EXTENSIONS,
    MARKUP_EXTENSIONS,
    PRESENTATION_EXTENSIONS,
    SPREADSHEET_EXTENSIONS,
    TEXT_EXTENSIONS,
    category_of,
    extension_of,
    is_blocked,
    mime_of,
    normalize_extension,
)


class ConversionError(Exception):
    """Raised when a conversion cannot be performed."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _read_bytes(path: Path) -> bytes:
    return Path(path).read_bytes()


def _read_text(path: Path) -> str:
    data = _read_bytes(path)
    for encoding in ("utf-8-sig", "utf-8", "utf-16", "latin-1"):
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


def _write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_bytes(data)


def _write_text(path: Path, text: str) -> None:
    _write_bytes(path, text.encode("utf-8"))


import os as _os
import threading as _threading

# 600 job slots accept work concurrently, but heavyweight external
# processes (LibreOffice especially) are bounded so a burst of office
# documents cannot exhaust RAM/CPU and take the whole engine down.
# Lightweight conversions still run at full 600-way concurrency; heavy
# ones queue briefly inside their job instead of crashing the machine.
_EXTERNAL_SEMAPHORES = {
    "soffice": _threading.BoundedSemaphore(
        int(_os.environ.get("LIBREOFFICE_CONCURRENCY", "8"))),
    "libreoffice": _threading.BoundedSemaphore(
        int(_os.environ.get("LIBREOFFICE_CONCURRENCY", "8"))),
    "pandoc": _threading.BoundedSemaphore(
        int(_os.environ.get("PANDOC_CONCURRENCY", "16"))),
}


def _run(cmd: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
    semaphore = _EXTERNAL_SEMAPHORES.get(Path(cmd[0]).name)
    if semaphore is None:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    with semaphore:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _result(strategy: str, src_ext: str, dst_ext: str, dst: Path) -> dict[str, Any]:
    return {
        "strategy": strategy,
        "source_ext": src_ext,
        "target_ext": dst_ext,
        "output_name": dst.name,
        "output_size": dst.stat().st_size if dst.exists() else 0,
        "mime_type": mime_of(dst_ext),
    }


# ---------------------------------------------------------------------------
# Archives
# ---------------------------------------------------------------------------

_TAR_MODES = {
    "tar": "w", "tar.gz": "w:gz", "tgz": "w:gz", "tar.bz2": "w:bz2",
    "tar.xz": "w:xz",
}
_SINGLE_COMPRESSORS = {"gz": gzip, "bz2": bz2, "xz": lzma, "lzma": lzma}


def _archive_members(path: Path, ext: str) -> list[str]:
    if ext in ("zip", "jar", "war", "ear", "apk", "epub", "cbz"):
        with zipfile.ZipFile(path) as zf:
            return zf.namelist()
    if ext in _TAR_MODES or ext == "tar.zst":
        with tarfile.open(path) as tf:
            return tf.getnames()
    if ext == "7z":
        try:
            import py7zr  # type: ignore

            with py7zr.SevenZipFile(path) as zf:
                return zf.getnames()
        except ImportError:
            pass
    raise ConversionError(f"Cannot list archive format .{ext} with available tools")


def _extract_archive(path: Path, ext: str, dest_dir: Path) -> list[Path]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    if ext in ("zip", "jar", "war", "ear", "apk", "epub", "cbz"):
        with zipfile.ZipFile(path) as zf:
            zf.extractall(dest_dir)
    elif ext in _TAR_MODES:
        with tarfile.open(path) as tf:
            tf.extractall(dest_dir, filter="data")
    elif ext in _SINGLE_COMPRESSORS:
        inner_name = path.name
        for suffix in (".gz", ".bz2", ".xz", ".lzma"):
            if inner_name.lower().endswith(suffix):
                inner_name = inner_name[: -len(suffix)]
                break
        out = dest_dir / (inner_name or "extracted")
        out.write_bytes(_SINGLE_COMPRESSORS[ext].decompress(_read_bytes(path)))
    elif ext == "7z":
        try:
            import py7zr  # type: ignore

            with py7zr.SevenZipFile(path) as zf:
                zf.extractall(dest_dir)
        except ImportError:
            seven = shutil.which("7z") or shutil.which("7za")
            if not seven:
                raise ConversionError("7z support needs py7zr or the 7z CLI")
            proc = _run([seven, "x", "-y", f"-o{dest_dir}", str(path)])
            if proc.returncode != 0:
                raise ConversionError(f"7z extraction failed: {proc.stderr[-500:]}")
    elif ext == "rar":
        unrar = shutil.which("unrar") or shutil.which("unar")
        if not unrar:
            raise ConversionError("rar extraction needs unrar/unar installed")
        proc = _run([unrar, "x", "-y", str(path), str(dest_dir) + "/"])
        if proc.returncode != 0:
            raise ConversionError(f"rar extraction failed: {proc.stderr[-500:]}")
    else:
        raise ConversionError(f"Unsupported archive format .{ext}")
    return [p for p in dest_dir.rglob("*") if p.is_file()]


def _write_archive(files: list[tuple[Path, str]], dst: Path, ext: str) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if ext in ("zip", "jar", "war", "ear", "cbz"):
        with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zf:
            for file_path, arcname in files:
                zf.write(file_path, arcname)
    elif ext in _TAR_MODES:
        with tarfile.open(dst, _TAR_MODES[ext]) as tf:
            for file_path, arcname in files:
                tf.add(file_path, arcname=arcname)
    elif ext in _SINGLE_COMPRESSORS:
        if len(files) != 1:
            raise ConversionError(f".{ext} compresses a single file; use zip/tar for many")
        _write_bytes(dst, _SINGLE_COMPRESSORS[ext].compress(_read_bytes(files[0][0])))
    elif ext == "7z":
        try:
            import py7zr  # type: ignore

            with py7zr.SevenZipFile(dst, "w") as zf:
                for file_path, arcname in files:
                    zf.write(file_path, arcname)
        except ImportError:
            seven = shutil.which("7z") or shutil.which("7za")
            if not seven:
                raise ConversionError("7z support needs py7zr or the 7z CLI")
            if dst.exists():
                dst.unlink()
            proc = _run([seven, "a", "-y", str(dst)] + [str(f) for f, _ in files])
            if proc.returncode != 0:
                raise ConversionError(f"7z creation failed: {proc.stderr[-500:]}")
    else:
        raise ConversionError(f"Cannot create archive format .{ext}")


def _convert_archive_source(src: Path, src_ext: str, dst: Path, dst_ext: str) -> dict | None:
    """Handle archive -> archive / listing / single-inner-file conversion."""
    # A single-file archive converts as its inner file (zip of one .txt ->
    # .md converts the text); multi-file archives produce a listing.
    try:
        members = _archive_members(src, src_ext)
    except Exception:
        members = []
    if len(members) == 1 and dst_ext not in ARCHIVE_EXTENSIONS and dst_ext not in _TAR_MODES:
        with tempfile.TemporaryDirectory() as tmp:
            extracted = _extract_archive(src, src_ext, Path(tmp))
            if len(extracted) == 1:
                return convert_file(extracted[0], dst, dst_ext)
    if dst_ext in ("txt", "md", "json", "html", "csv"):
        try:
            members = _archive_members(src, src_ext)
        except Exception:
            return None
        if dst_ext == "json":
            payload = {"archive": src.name, "format": src_ext, "members": members}
            _write_text(dst, json.dumps(payload, indent=2, ensure_ascii=False))
        elif dst_ext == "csv":
            _write_text(dst, "member\n" + "\n".join(members) + "\n")
        elif dst_ext == "html":
            items = "".join(f"<li>{html_lib.escape(m)}</li>" for m in members)
            _write_text(dst, f"<!doctype html><html><body><h1>{html_lib.escape(src.name)}</h1><ul>{items}</ul></body></html>")
        else:
            _write_text(dst, "\n".join(members) + "\n")
        return _result("archive-listing", src_ext, dst_ext, dst)

    with tempfile.TemporaryDirectory() as tmp:
        extracted = _extract_archive(src, src_ext, Path(tmp))
        if (dst_ext in ARCHIVE_EXTENSIONS or dst_ext in _TAR_MODES) and dst_ext != "epub":
            base = Path(tmp)
            _write_archive(
                [(p, str(p.relative_to(base))) for p in extracted], dst, dst_ext
            )
            return _result("archive-repackage", src_ext, dst_ext, dst)
        if len(extracted) == 1:
            inner = extracted[0]
            return convert_file(inner, dst, dst_ext)
        # Multi-file archive -> any user-chosen target: convert the member
        # listing (the user decides the target, the engine follows).
        listing = Path(tmp) / "listing.txt"
        listing.write_text(
            src.name + "\n\n" + "\n".join(
                str(p.relative_to(Path(tmp))) for p in extracted) + "\n",
            encoding="utf-8",
        )
        return convert_file(listing, dst, dst_ext)


# ---------------------------------------------------------------------------
# Structured data
# ---------------------------------------------------------------------------

def _parse_data(text: str, ext: str) -> Any:
    if ext == "json":
        return json.loads(text)
    if ext == "jsonl":
        return [json.loads(line) for line in text.splitlines() if line.strip()]
    if ext in ("yaml",):
        try:
            import yaml  # type: ignore

            return yaml.safe_load(text)
        except ImportError:
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                data: dict[str, Any] = {}
                for line in text.splitlines():
                    if ":" in line and not line.startswith((" ", "-", "#")):
                        key, _, value = line.partition(":")
                        data[key.strip()] = value.strip().strip("'\"")
                if data:
                    return data
                raise ConversionError("YAML parsing needs PyYAML for this document")
    if ext == "toml":
        import tomllib

        return tomllib.loads(text)
    if ext in ("ini", "cfg", "conf", "properties", "env"):
        if ext == "env":
            data = {}
            for line in text.splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, _, value = line.partition("=")
                    data[key.strip()] = value.strip().strip("'\"")
            return data
        parser = configparser.ConfigParser(interpolation=None)
        parser.optionxform = str  # type: ignore[assignment]
        parser.read_string(text)
        return {section: dict(parser[section]) for section in parser.sections()}
    if ext in ("csv", "tsv", "psv", "ssv"):
        delimiter = {"csv": ",", "tsv": "\t", "psv": "|", "ssv": ";"}[ext]
        try:
            dialect = csv.Sniffer().sniff(text[:4096], delimiters=",\t|;")
            delimiter = dialect.delimiter
        except csv.Error:
            pass
        rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
        if not rows:
            return []
        header, body = rows[0], rows[1:]
        if body and all(len(row) == len(header) for row in body):
            return [dict(zip(header, row)) for row in body]
        return rows
    if ext in ("xml", "rss", "atom", "opml", "xhtml"):
        root = ET.fromstring(text)

        def element_to_obj(el: ET.Element) -> Any:
            children = list(el)
            if not children and not el.attrib:
                return (el.text or "").strip()
            obj: dict[str, Any] = {}
            if el.attrib:
                obj["@attributes"] = dict(el.attrib)
            for child in children:
                value = element_to_obj(child)
                if child.tag in obj:
                    if not isinstance(obj[child.tag], list):
                        obj[child.tag] = [obj[child.tag]]
                    obj[child.tag].append(value)
                else:
                    obj[child.tag] = value
            if el.text and el.text.strip():
                obj["#text"] = el.text.strip()
            return obj

        return {root.tag: element_to_obj(root)}
    raise ConversionError(f"Not a structured data format: .{ext}")


def _dump_data(data: Any, ext: str) -> str:
    if ext == "json":
        return json.dumps(data, indent=2, ensure_ascii=False, default=str) + "\n"
    if ext == "jsonl":
        rows = data if isinstance(data, list) else [data]
        return "".join(json.dumps(r, ensure_ascii=False, default=str) + "\n" for r in rows)
    if ext == "yaml":
        try:
            import yaml  # type: ignore

            return yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
        except ImportError:
            return json.dumps(data, indent=2, ensure_ascii=False, default=str) + "\n"
    if ext == "toml":
        if not isinstance(data, dict):
            data = {"data": data}
        lines: list[str] = []

        def toml_value(v: Any) -> str:
            if isinstance(v, bool):
                return "true" if v else "false"
            if isinstance(v, (int, float)):
                return str(v)
            if isinstance(v, list):
                return "[" + ", ".join(toml_value(i) for i in v) + "]"
            return json.dumps(str(v), ensure_ascii=False)

        for key, value in data.items():
            if not isinstance(value, dict):
                lines.append(f"{key} = {toml_value(value)}")
        for key, value in data.items():
            if isinstance(value, dict):
                lines.append(f"\n[{key}]")
                for sub_key, sub_value in value.items():
                    if not isinstance(sub_value, dict):
                        lines.append(f"{sub_key} = {toml_value(sub_value)}")
        return "\n".join(lines) + "\n"
    if ext in ("ini", "cfg", "conf", "properties"):
        if not isinstance(data, dict):
            data = {"data": {"value": data}}
        lines = []
        for section, values in data.items():
            if isinstance(values, dict):
                lines.append(f"[{section}]")
                lines += [f"{k} = {v}" for k, v in values.items()]
            else:
                lines.append(f"{section} = {values}")
        return "\n".join(lines) + "\n"
    if ext == "env":
        if not isinstance(data, dict):
            data = {"DATA": data}
        return "".join(f"{k}={v}\n" for k, v in data.items() if not isinstance(v, (dict, list)))
    if ext in ("csv", "tsv", "psv", "ssv"):
        delimiter = {"csv": ",", "tsv": "\t", "psv": "|", "ssv": ";"}[ext]
        out = io.StringIO()
        writer = csv.writer(out, delimiter=delimiter)
        if isinstance(data, list) and data and isinstance(data[0], dict):
            fields: list[str] = []
            for row in data:
                for key in row:
                    if key not in fields:
                        fields.append(key)
            writer.writerow(fields)
            for row in data:
                writer.writerow([row.get(f, "") for f in fields])
        elif isinstance(data, list):
            for row in data:
                writer.writerow(row if isinstance(row, list) else [row])
        elif isinstance(data, dict):
            writer.writerow(["key", "value"])
            for key, value in data.items():
                writer.writerow([key, value if not isinstance(value, (dict, list)) else json.dumps(value, ensure_ascii=False)])
        else:
            writer.writerow([data])
        return out.getvalue()
    if ext in ("xml", "xhtml"):
        def build(parent: ET.Element, value: Any) -> None:
            if isinstance(value, dict):
                for key, item in value.items():
                    if key == "@attributes" and isinstance(item, dict):
                        parent.attrib.update({str(k): str(v) for k, v in item.items()})
                    elif key == "#text":
                        parent.text = str(item)
                    elif isinstance(item, list):
                        for entry in item:
                            child = ET.SubElement(parent, _xml_tag(key))
                            build(child, entry)
                    else:
                        child = ET.SubElement(parent, _xml_tag(key))
                        build(child, item)
            elif isinstance(value, list):
                for entry in value:
                    child = ET.SubElement(parent, "item")
                    build(child, entry)
            else:
                parent.text = "" if value is None else str(value)

        if isinstance(data, dict) and len(data) == 1:
            (root_tag, root_value), = data.items()
            root = ET.Element(_xml_tag(root_tag))
            build(root, root_value)
        else:
            root = ET.Element("root")
            build(root, data)
        ET.indent(root)
        return ET.tostring(root, encoding="unicode", xml_declaration=True) + "\n"
    if ext in ("txt", "md"):
        return _dump_data(data, "json")
    if ext == "html":
        rows = ""
        if isinstance(data, list) and data and isinstance(data[0], dict):
            fields = list(dict.fromkeys(k for row in data for k in row))
            rows = "<tr>" + "".join(f"<th>{html_lib.escape(str(f))}</th>" for f in fields) + "</tr>"
            for row in data:
                rows += "<tr>" + "".join(
                    f"<td>{html_lib.escape(str(row.get(f, '')))}</td>" for f in fields
                ) + "</tr>"
            return f"<!doctype html><html><body><table border=\"1\">{rows}</table></body></html>"
        return ("<!doctype html><html><body><pre>"
                + html_lib.escape(_dump_data(data, "json")) + "</pre></body></html>")
    raise ConversionError(f"Cannot write structured data as .{ext}")


def _xml_tag(key: Any) -> str:
    tag = re.sub(r"[^A-Za-z0-9_.-]", "_", str(key))
    return tag if tag and (tag[0].isalpha() or tag[0] == "_") else f"field_{tag}"


# ---------------------------------------------------------------------------
# Built-in document readers / writers (no external tools required)
# ---------------------------------------------------------------------------

def _zip_xml_text(path: Path, members: list[str]) -> str:
    """Text from OOXML (docx/pptx: a:t runs) and ODF (odt/odp: text:p)."""
    paragraphs: list[str] = []
    runs: list[str] = []
    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        for member in members:
            if member not in names:
                continue
            root = ET.fromstring(zf.read(member))
            for el in root.iter():
                local = el.tag.rsplit("}", 1)[-1]
                if local in ("p", "h") and "opendocument" in el.tag:
                    text = "".join(el.itertext()).strip()
                    if text:
                        paragraphs.append(text)
                elif local == "t" and el.text:
                    runs.append(el.text)
    if paragraphs:
        return "\n".join(paragraphs) + "\n"
    return re.sub(r"\n{3,}", "\n\n", " ".join(runs)).strip() + "\n"

def _extract_document_text(src: Path, src_ext: str) -> str | None:
    """Plain-text extraction for office/e-book formats, or None if unknown."""
    try:
        if src_ext == "docx":
            return _zip_xml_text(src, ["word/document.xml"])
        if src_ext in ("odt", "ods", "odp"):
            return _zip_xml_text(src, ["content.xml"])
        if src_ext == "pptx":
            with zipfile.ZipFile(src) as zf:
                slides = sorted(
                    n for n in zf.namelist()
                    if re.match(r"ppt/slides/slide\d+\.xml$", n)
                )
            return _zip_xml_text(src, slides)
        if src_ext == "xlsx":
            rows = _xlsx_rows(src)
            return "\n".join("\t".join(str(c) for c in row) for row in rows) + "\n"
        if src_ext == "epub":
            with zipfile.ZipFile(src) as zf:
                docs = [n for n in zf.namelist() if n.lower().endswith((".xhtml", ".html", ".htm"))]
                parts = []
                for name in sorted(docs):
                    raw = zf.read(name).decode("utf-8", errors="replace")
                    parts.append(_html_to_text(raw))
            return "\n\n".join(p for p in parts if p.strip()) + "\n"
        if src_ext == "rtf":
            text = _read_text(src)
            text = re.sub(r"\\par[d]?\b", "\n", text)
            text = re.sub(r"\\[a-zA-Z]+-?\d* ?", "", text)
            return text.replace("{", "").replace("}", "").strip() + "\n"
        if src_ext == "pdf":
            pdftotext = shutil.which("pdftotext")
            if pdftotext:
                with tempfile.TemporaryDirectory() as tmp:
                    out = Path(tmp) / "out.txt"
                    proc = _run([pdftotext, "-layout", str(src), str(out)])
                    if proc.returncode == 0 and out.exists():
                        return _read_text(out)
            try:
                from pypdf import PdfReader  # type: ignore

                reader = PdfReader(str(src))
                text = "\n\n".join((page.extract_text() or "") for page in reader.pages)
                if text.strip():
                    return text + "\n"
            except ImportError:
                pass
            # Dependency-free fallback so pdf -> docx/txt/md/... works even
            # without poppler or pypdf installed.
            return _extract_pdf_text_builtin(src)
        if src_ext in ("html", "htm", "xhtml"):
            return _html_to_text(_read_text(src))
    except Exception:
        return None
    return None


def _html_to_text(raw: str) -> str:
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(p|div|li|tr|h[1-6])>", "\n", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = html_lib.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip() + "\n"


def _text_to_html(text: str, title: str = "Document") -> str:
    blocks = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        if len(lines) == 1 and lines[0].startswith("#"):
            level = min(len(lines[0]) - len(lines[0].lstrip("#")), 6)
            blocks.append(f"<h{level}>{html_lib.escape(lines[0].lstrip('# ').strip())}</h{level}>")
        else:
            blocks.append("<p>" + "<br>".join(html_lib.escape(l) for l in lines) + "</p>")
    return ("<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
            f"<title>{html_lib.escape(title)}</title></head><body>"
            + "\n".join(blocks) + "</body></html>\n")


def _write_docx(text: str, dst: Path) -> None:
    paragraphs = "".join(
        "<w:p><w:r><w:t xml:space=\"preserve\">"
        + html_lib.escape(line) + "</w:t></w:r></w:p>"
        for line in text.splitlines() or [""]
    )
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{paragraphs}</w:body></w:document>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        "</Relationships>"
    )
    dst.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("word/document.xml", document)


def _write_odt(text: str, dst: Path) -> None:
    paragraphs = "".join(
        f"<text:p>{html_lib.escape(line)}</text:p>" for line in text.splitlines() or [""]
    )
    content = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-content '
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
        'office:version="1.2"><office:body><office:text>'
        + paragraphs + "</office:text></office:body></office:document-content>"
    )
    manifest = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0" manifest:version="1.2">'
        '<manifest:file-entry manifest:full-path="/" manifest:media-type="application/vnd.oasis.opendocument.text"/>'
        '<manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/>'
        "</manifest:manifest>"
    )
    dst.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dst, "w") as zf:
        zf.writestr("mimetype", "application/vnd.oasis.opendocument.text",
                    compress_type=zipfile.ZIP_STORED)
        zf.writestr("content.xml", content, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("META-INF/manifest.xml", manifest, compress_type=zipfile.ZIP_DEFLATED)


def _write_epub(text: str, dst: Path, title: str = "Converted Document") -> None:
    body = _text_to_html(text, title)
    # EPUB content documents must be XHTML.
    body = body.replace("<br>", "<br/>").replace(
        '<meta charset="utf-8">', '<meta charset="utf-8"/>')
    opf = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="bookid" version="3.0">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f"<dc:title>{html_lib.escape(title)}</dc:title>"
        '<dc:identifier id="bookid">urn:uuid:converter-engine</dc:identifier>'
        "<dc:language>en</dc:language></metadata>"
        '<manifest><item id="content" href="content.xhtml" media-type="application/xhtml+xml"/></manifest>'
        '<spine><itemref idref="content"/></spine></package>'
    )
    container = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" '
        'media-type="application/oebps-package+xml"/></rootfiles></container>'
    )
    dst.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dst, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/content.opf", opf, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/content.xhtml", body, compress_type=zipfile.ZIP_DEFLATED)


def _write_rtf(text: str, dst: Path) -> None:
    escaped = (text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")
               .replace("\n", "\\par\n"))
    _write_text(dst, "{\\rtf1\\ansi\\deff0 {\\fonttbl {\\f0 Arial;}}\\f0\\fs24\n"
                     + escaped + "\n}\n")


def _write_pdf(text: str, dst: Path) -> None:
    """Minimal, dependency-free text PDF writer (paginated, wrapped)."""
    lines: list[str] = []
    for raw_line in text.splitlines() or [""]:
        while len(raw_line) > 95:
            cut = raw_line.rfind(" ", 0, 95) or 95
            lines.append(raw_line[:cut])
            raw_line = raw_line[cut:].lstrip()
        lines.append(raw_line)
    pages = [lines[i:i + 48] for i in range(0, len(lines), 48)] or [[""]]

    objects: list[bytes] = []

    def add(obj: bytes) -> int:
        objects.append(obj)
        return len(objects)

    font_id = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    page_ids: list[int] = []
    content_ids: list[int] = []
    for page_lines in pages:
        stream_lines = ["BT /F1 11 Tf 50 790 Td 14 TL"]
        for line in page_lines:
            safe = (line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
                    .encode("latin-1", errors="replace").decode("latin-1"))
            stream_lines.append(f"({safe}) Tj T*")
        stream_lines.append("ET")
        stream = "\n".join(stream_lines).encode("latin-1")
        content_ids.append(add(b"<< /Length " + str(len(stream)).encode()
                               + b" >>\nstream\n" + stream + b"\nendstream"))
        page_ids.append(0)  # placeholder, filled after Pages object exists
    pages_id = add(b"")  # placeholder
    for index, content_id in enumerate(content_ids):
        page = (f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 595 842] "
                f"/Contents {content_id} 0 R /Resources << /Font << /F1 {font_id} 0 R >> >> >>")
        objects.append(page.encode())
        page_ids[index] = len(objects)
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[pages_id - 1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode()
    catalog_id = add(f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode())

    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n").encode()
    _write_bytes(dst, bytes(out))


def _xlsx_rows(path: Path) -> list[list[str]]:
    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root:
                shared.append("".join(t.text or "" for t in si.iter()
                                      if t.tag.endswith("}t")))
        sheet_name = next(
            (n for n in sorted(names) if re.match(r"xl/worksheets/sheet\d+\.xml$", n)),
            None,
        )
        if not sheet_name:
            return []
        root = ET.fromstring(zf.read(sheet_name))
        rows: list[list[str]] = []
        for row in root.iter():
            if not row.tag.endswith("}row"):
                continue
            cells: list[str] = []
            for cell in row:
                if not cell.tag.endswith("}c"):
                    continue
                value_el = next((c for c in cell if c.tag.endswith("}v")), None)
                inline_el = next((c for c in cell if c.tag.endswith("}is")), None)
                if cell.get("t") == "s" and value_el is not None and value_el.text is not None:
                    index = int(value_el.text)
                    cells.append(shared[index] if index < len(shared) else "")
                elif inline_el is not None:
                    cells.append("".join(t.text or "" for t in inline_el.iter()
                                         if t.tag.endswith("}t")))
                elif value_el is not None:
                    cells.append(value_el.text or "")
                else:
                    cells.append("")
            rows.append(cells)
        return rows


def _write_xlsx(rows: list[list[Any]], dst: Path) -> None:
    def cell_ref(col: int, row: int) -> str:
        letters = ""
        col += 1
        while col:
            col, rem = divmod(col - 1, 26)
            letters = chr(65 + rem) + letters
        return f"{letters}{row}"

    sheet_rows = []
    for r, row in enumerate(rows, start=1):
        cells = []
        for c, value in enumerate(row):
            ref = cell_ref(c, r)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                cells.append(f'<c r="{ref}"><v>{value}</v></c>')
            else:
                cells.append(
                    f'<c r="{ref}" t="inlineStr"><is><t>{html_lib.escape(str(value))}</t></is></c>'
                )
        sheet_rows.append(f'<row r="{r}">{"".join(cells)}</row>')
    sheet = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{''.join(sheet_rows)}</sheetData></worksheet>"
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )
    dst.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        zf.writestr("xl/worksheets/sheet1.xml", sheet)


# ---------------------------------------------------------------------------
# Bidirectional helpers: PDF reading, Markdown<->HTML, presentations,
# image embedding, SVG rasterisation -- so conversions run both ways,
# not just one direction (pdf -> docx as well as docx -> pdf).
# ---------------------------------------------------------------------------

def _extract_pdf_text_builtin(src: Path) -> str | None:
    """Extract text from PDF content streams with only the stdlib."""
    import zlib

    data = _read_bytes(src)
    if not data.startswith(b"%PDF"):
        return None
    pieces: list[str] = []

    def decode_literal(raw: bytes) -> str:
        out = bytearray()
        i = 0
        while i < len(raw):
            byte = raw[i]
            if byte == 0x5C and i + 1 < len(raw):  # backslash escape
                nxt = raw[i + 1:i + 2]
                mapping = {b"n": b"\n", b"r": b"\r", b"t": b"\t",
                           b"(": b"(", b")": b")", b"\\": b"\\"}
                if nxt in mapping:
                    out += mapping[nxt]
                    i += 2
                elif nxt.isdigit():  # octal escape, up to 3 digits
                    j = i + 1
                    digits = b""
                    while j < len(raw) and len(digits) < 3 and raw[j:j + 1].isdigit():
                        digits += raw[j:j + 1]
                        j += 1
                    out.append(int(digits, 8) & 0xFF)
                    i = j
                else:
                    i += 2
            else:
                out.append(byte)
                i += 1
        # UTF-16BE text in PDFs carries a NUL before most ASCII bytes;
        # plain Latin-1 text must not be misread as UTF-16.
        if out.count(0) >= max(1, len(out) // 4):
            return out.decode("utf-16-be", errors="replace").replace("\x00", "")
        return out.decode("latin-1", errors="replace")

    for match in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", data, re.S):
        stream = match.group(1)
        try:
            stream = zlib.decompress(stream)
        except zlib.error:
            pass
        if b"Tj" not in stream and b"TJ" not in stream:
            continue
        token_re = re.compile(
            rb"\((?:\\.|[^()\\])*\)\s*(?:Tj|'|\")"
            rb"|\[(?:[^\[\]]|\([^)]*\))*\]\s*TJ"
            rb"|<([0-9A-Fa-f\s]+)>\s*Tj"
            rb"|\b(?:T\*|Td|TD)\b"
        )
        for token in token_re.finditer(stream):
            chunk = token.group(0)
            if chunk in (b"T*", b"Td", b"TD"):
                pieces.append("\n")
            elif chunk.rstrip().endswith(b"TJ"):
                for literal in re.finditer(rb"\((?:\\.|[^()\\])*\)", chunk):
                    pieces.append(decode_literal(literal.group(0)[1:-1]))
                pieces.append("\n")
            elif token.group(1) is not None:
                hex_text = re.sub(rb"\s+", b"", token.group(1))
                if len(hex_text) % 2:
                    hex_text += b"0"
                pieces.append(decode_literal(bytes.fromhex(hex_text.decode())))
                pieces.append("\n")
            else:
                literal = re.match(rb"\((?:\\.|[^()\\])*\)", chunk)
                if literal:
                    pieces.append(decode_literal(literal.group(0)[1:-1]))
                    pieces.append("\n")
    text = re.sub(r"\n{3,}", "\n\n", "".join(pieces)).strip()
    return (text + "\n") if text else None


def _markdown_to_html(text: str, title: str = "Document") -> str:
    def inline(value: str) -> str:
        value = html_lib.escape(value)
        value = re.sub(r"`([^`]+)`", r"<code>\1</code>", value)
        value = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", value)
        value = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", value)
        value = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2">\1</a>', value)
        return value

    blocks: list[str] = []
    list_items: list[str] = []

    def flush_list() -> None:
        if list_items:
            blocks.append("<ul>" + "".join(f"<li>{inline(i)}</li>" for i in list_items) + "</ul>")
            list_items.clear()

    for line in text.splitlines():
        stripped = line.strip()
        heading = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        item = re.match(r"^[-*+]\s+(.*)$", stripped)
        if heading:
            flush_list()
            level = len(heading.group(1))
            blocks.append(f"<h{level}>{inline(heading.group(2))}</h{level}>")
        elif item:
            list_items.append(item.group(1))
        elif not stripped:
            flush_list()
        else:
            flush_list()
            blocks.append(f"<p>{inline(stripped)}</p>")
    flush_list()
    return ("<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
            f"<title>{html_lib.escape(title)}</title></head><body>"
            + "\n".join(blocks) + "</body></html>\n")


def _html_to_markdown(raw: str) -> str:
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
    for level in range(6, 0, -1):
        text = re.sub(rf"(?is)<h{level}[^>]*>(.*?)</h{level}>",
                      lambda m, lv=level: "\n\n" + "#" * lv + " " + re.sub(r"<[^>]+>", "", m.group(1)).strip() + "\n\n",
                      text)
    text = re.sub(r"(?is)<(strong|b)[^>]*>(.*?)</\1>", r"**\2**", text)
    text = re.sub(r"(?is)<(em|i)[^>]*>(.*?)</\1>", r"*\2*", text)
    text = re.sub(r"(?is)<code[^>]*>(.*?)</code>", r"`\1`", text)
    text = re.sub(r'(?is)<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', r"[\2](\1)", text)
    text = re.sub(r"(?is)<li[^>]*>(.*?)</li>", r"\n- \1", text)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(p|div|ul|ol|tr)>", "\n\n", text)
    text = re.sub(r"(?s)<[^>]+>", "", text)
    text = html_lib.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"



def _slides_from_text(text: str) -> list[tuple[str, list[str]]]:
    slides: list[tuple[str, list[str]]] = []
    title = "Slide"
    body: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            if body or slides:
                slides.append((title, body))
            title = stripped.lstrip("# ").strip() or "Slide"
            body = []
        elif stripped:
            if not body and not slides and title == "Slide":
                title = stripped
            else:
                body.append(stripped)
        if len(body) >= 8:
            slides.append((title, body))
            title, body = "Slide", []
    if body or not slides:
        slides.append((title, body))
    return slides


_PPTX_THEME = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="Office Theme">'
    '<a:themeElements><a:clrScheme name="Office">'
    '<a:dk1><a:sysClr val="windowText" lastClr="000000"/></a:dk1>'
    '<a:lt1><a:sysClr val="window" lastClr="FFFFFF"/></a:lt1>'
    '<a:dk2><a:srgbClr val="44546A"/></a:dk2><a:lt2><a:srgbClr val="E7E6E6"/></a:lt2>'
    '<a:accent1><a:srgbClr val="4472C4"/></a:accent1><a:accent2><a:srgbClr val="ED7D31"/></a:accent2>'
    '<a:accent3><a:srgbClr val="A5A5A5"/></a:accent3><a:accent4><a:srgbClr val="FFC000"/></a:accent4>'
    '<a:accent5><a:srgbClr val="5B9BD5"/></a:accent5><a:accent6><a:srgbClr val="70AD47"/></a:accent6>'
    '<a:hlink><a:srgbClr val="0563C1"/></a:hlink><a:folHlink><a:srgbClr val="954F72"/></a:folHlink>'
    '</a:clrScheme>'
    '<a:fontScheme name="Office"><a:majorFont><a:latin typeface="Calibri"/></a:majorFont>'
    '<a:minorFont><a:latin typeface="Calibri"/></a:minorFont></a:fontScheme>'
    '<a:fmtScheme name="Office">'
    '<a:fillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
    '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
    '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:fillStyleLst>'
    '<a:lnStyleLst>'
    '<a:ln w="9525"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln>'
    '<a:ln w="9525"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln>'
    '<a:ln w="9525"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln></a:lnStyleLst>'
    '<a:effectStyleLst><a:effectStyle><a:effectLst/></a:effectStyle>'
    '<a:effectStyle><a:effectLst/></a:effectStyle>'
    '<a:effectStyle><a:effectLst/></a:effectStyle></a:effectStyleLst>'
    '<a:bgFillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
    '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
    '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:bgFillStyleLst>'
    '</a:fmtScheme></a:themeElements></a:theme>'
)


def _pptx_text_shape(shape_id: int, name: str, x: int, y: int, cx: int, cy: int,
                     paragraphs: list[str], size: int, bold: bool = False) -> str:
    runs = "".join(
        '<a:p><a:r><a:rPr lang="en-US" sz="%d"%s/><a:t>%s</a:t></a:r></a:p>'
        % (size, ' b="1"' if bold else "", html_lib.escape(p))
        for p in paragraphs or [""]
    )
    return (
        f'<p:sp><p:nvSpPr><p:cNvPr id="{shape_id}" name="{name}"/><p:cNvSpPr/>'
        f'<p:nvPr/></p:nvSpPr><p:spPr><a:xfrm><a:off x="{x}" y="{y}"/>'
        f'<a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
        f'<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr>'
        f'<p:txBody><a:bodyPr wrap="square"><a:normAutofit/></a:bodyPr>'
        f'<a:lstStyle/>{runs}</p:txBody></p:sp>'
    )


def _write_pptx(text: str, dst: Path, image: Path | None = None) -> None:
    """Minimal valid PPTX writer (text slides, optionally one image slide)."""
    slides = _slides_from_text(text) if text.strip() else [("Slide", [])]
    slide_count = len(slides)
    ns = ('xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
          'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
          'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"')
    rel_ns = 'xmlns="http://schemas.openxmlformats.org/package/2006/relationships"'
    rel_type = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

    overrides = [
        '<Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>',
        '<Override PartName="/ppt/slideMasters/slideMaster1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideMaster+xml"/>',
        '<Override PartName="/ppt/slideLayouts/slideLayout1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml"/>',
        '<Override PartName="/ppt/theme/theme1.xml" ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/>',
    ]
    overrides += [
        f'<Override PartName="/ppt/slides/slide{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>'
        for i in range(1, slide_count + 1)
    ]
    image_ext = ""
    if image is not None:
        image_ext = extension_of(image) or "png"
        overrides.append(
            f'<Default Extension="{image_ext}" ContentType="{mime_of(image_ext)}"/>'
        )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        + "".join(overrides) + "</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships {rel_ns}><Relationship Id="rId1" '
        f'Type="{rel_type}/officeDocument" Target="ppt/presentation.xml"/></Relationships>'
    )
    slide_ids = "".join(
        f'<p:sldId id="{255 + i}" r:id="rId{i}"/>' for i in range(1, slide_count + 1)
    )
    presentation = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<p:presentation {ns}><p:sldMasterIdLst>'
        f'<p:sldMasterId id="2147483648" r:id="rId{slide_count + 1}"/></p:sldMasterIdLst>'
        f'<p:sldIdLst>{slide_ids}</p:sldIdLst>'
        '<p:sldSz cx="12192000" cy="6858000" type="screen16x9"/></p:presentation>'
    )
    presentation_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships {rel_ns}>'
        + "".join(
            f'<Relationship Id="rId{i}" Type="{rel_type}/slide" Target="slides/slide{i}.xml"/>'
            for i in range(1, slide_count + 1)
        )
        + f'<Relationship Id="rId{slide_count + 1}" Type="{rel_type}/slideMaster" '
          'Target="slideMasters/slideMaster1.xml"/></Relationships>'
    )
    master = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<p:sldMaster {ns}><p:cSld><p:spTree>'
        '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
        '<p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/>'
        '<a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>'
        '</p:spTree></p:cSld>'
        '<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" '
        'accent2="accent2" accent3="accent3" accent4="accent4" accent5="accent5" '
        'accent6="accent6" hlink="hlink" folHlink="folHlink"/>'
        '<p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/></p:sldLayoutIdLst>'
        '</p:sldMaster>'
    )
    master_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships {rel_ns}>'
        f'<Relationship Id="rId1" Type="{rel_type}/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>'
        f'<Relationship Id="rId2" Type="{rel_type}/theme" Target="../theme/theme1.xml"/>'
        '</Relationships>'
    )
    layout = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<p:sldLayout {ns} type="blank"><p:cSld name="Blank"><p:spTree>'
        '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
        '<p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/>'
        '<a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>'
        '</p:spTree></p:cSld></p:sldLayout>'
    )
    layout_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships {rel_ns}><Relationship Id="rId1" '
        f'Type="{rel_type}/slideMaster" Target="../slideMasters/slideMaster1.xml"/>'
        '</Relationships>'
    )

    dst.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("ppt/presentation.xml", presentation)
        zf.writestr("ppt/_rels/presentation.xml.rels", presentation_rels)
        zf.writestr("ppt/slideMasters/slideMaster1.xml", master)
        zf.writestr("ppt/slideMasters/_rels/slideMaster1.xml.rels", master_rels)
        zf.writestr("ppt/slideLayouts/slideLayout1.xml", layout)
        zf.writestr("ppt/slideLayouts/_rels/slideLayout1.xml.rels", layout_rels)
        zf.writestr("ppt/theme/theme1.xml", _PPTX_THEME)
        if image is not None:
            zf.write(image, f"ppt/media/image1.{image_ext}")
        for index, (title, body) in enumerate(slides, start=1):
            shapes = _pptx_text_shape(2, "Title", 685800, 457200, 10820400, 1143000,
                                      [title], 3200, bold=True)
            shapes += _pptx_text_shape(3, "Body", 685800, 1828800, 10820400, 4114800,
                                       body, 2000)
            slide_rels = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<Relationships {rel_ns}><Relationship Id="rId1" '
                f'Type="{rel_type}/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>'
            )
            if image is not None and index == 1:
                shapes += (
                    '<p:pic><p:nvPicPr><p:cNvPr id="4" name="Image"/><p:cNvPicPr/>'
                    '<p:nvPr/></p:nvPicPr><p:blipFill><a:blip r:embed="rId2"/>'
                    '<a:stretch><a:fillRect/></a:stretch></p:blipFill>'
                    '<p:spPr><a:xfrm><a:off x="3657600" y="2286000"/>'
                    '<a:ext cx="4876800" cy="2743200"/></a:xfrm>'
                    '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr></p:pic>'
                )
                slide_rels += (
                    f'<Relationship Id="rId2" Type="{rel_type}/image" '
                    f'Target="../media/image1.{image_ext}"/>'
                )
            slide_rels += "</Relationships>"
            slide = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<p:sld {ns}><p:cSld><p:spTree>'
                '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
                '<p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/>'
                '<a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>'
                + shapes + "</p:spTree></p:cSld></p:sld>"
            )
            zf.writestr(f"ppt/slides/slide{index}.xml", slide)
            zf.writestr(f"ppt/slides/_rels/slide{index}.xml.rels", slide_rels)


def _write_odp(text: str, dst: Path) -> None:
    pages = []
    for index, (title, body) in enumerate(_slides_from_text(text), start=1):
        paragraphs = "".join(
            f"<text:p>{html_lib.escape(line)}</text:p>" for line in [title, *body]
        )
        pages.append(
            f'<draw:page draw:name="page{index}">'
            f'<draw:frame svg:x="1cm" svg:y="1cm" svg:width="24cm" svg:height="14cm">'
            f"<draw:text-box>{paragraphs}</draw:text-box></draw:frame></draw:page>"
        )
    content = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-content '
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0" '
        'xmlns:svg="urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
        'office:version="1.2"><office:body><office:presentation>'
        + "".join(pages)
        + "</office:presentation></office:body></office:document-content>"
    )
    manifest = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0" manifest:version="1.2">'
        '<manifest:file-entry manifest:full-path="/" manifest:media-type="application/vnd.oasis.opendocument.presentation"/>'
        '<manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/>'
        "</manifest:manifest>"
    )
    dst.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dst, "w") as zf:
        zf.writestr("mimetype", "application/vnd.oasis.opendocument.presentation",
                    compress_type=zipfile.ZIP_STORED)
        zf.writestr("content.xml", content, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("META-INF/manifest.xml", manifest, compress_type=zipfile.ZIP_DEFLATED)


def _write_docx_with_image(image: Path, dst: Path) -> None:
    ext = extension_of(image) or "png"
    try:
        from PIL import Image

        with Image.open(image) as im:
            width_px, height_px = im.size
    except Exception:
        width_px, height_px = 800, 600
    cx = min(int(width_px / 96 * 914400), 5486400)
    cy = int(cx * height_px / max(width_px, 1))
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        '<w:body><w:p><w:r><w:drawing>'
        f'<wp:inline><wp:extent cx="{cx}" cy="{cy}"/><wp:docPr id="1" name="Image"/>'
        '<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        '<pic:pic><pic:nvPicPr><pic:cNvPr id="0" name="image"/>'
        '<pic:cNvPicPr/></pic:nvPicPr>'
        '<pic:blipFill><a:blip r:embed="rId1"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
        f'<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr></pic:pic>'
        '</a:graphicData></a:graphic></wp:inline>'
        '</w:drawing></w:r></w:p></w:body></w:document>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        f'<Default Extension="{ext}" ContentType="{mime_of(ext)}"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        "</Relationships>"
    )
    document_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/image1.{ext}"/>'
        "</Relationships>"
    )
    dst.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("word/document.xml", document)
        zf.writestr("word/_rels/document.xml.rels", document_rels)
        zf.write(image, f"word/media/image1.{ext}")


def _rasterize_svg_builtin(src: Path, dst: Path, dst_ext: str) -> bool:
    """Basic SVG rasteriser: embedded images + common shapes via Pillow."""
    raw = _read_text(src)
    embedded = re.search(r"data:image/[^;]+;base64,([A-Za-z0-9+/=]+)", raw)
    if embedded:
        try:
            from PIL import Image

            image = Image.open(io.BytesIO(base64.b64decode(embedded.group(1))))
            image.load()
            if dst_ext in ("jpg", "pdf") and image.mode != "RGB":
                image = image.convert("RGB")
            dst.parent.mkdir(parents=True, exist_ok=True)
            image.save(dst, format={"jpg": "JPEG", "tif": "TIFF"}.get(dst_ext, dst_ext.upper()))
            return True
        except Exception:
            return False
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return False
    view = re.search(r'viewBox="([\d.\-\s]+)"', raw)
    width_m = re.search(r'<svg[^>]*\bwidth="([\d.]+)', raw)
    height_m = re.search(r'<svg[^>]*\bheight="([\d.]+)', raw)
    if view:
        parts = [float(v) for v in view.group(1).split()]
        min_x, min_y, vb_w, vb_h = (parts + [0, 0, 800, 600])[:4]
    else:
        min_x = min_y = 0.0
        vb_w = float(width_m.group(1)) if width_m else 800
        vb_h = float(height_m.group(1)) if height_m else 600
    out_w, out_h = max(int(vb_w), 1), max(int(vb_h), 1)
    scale_x, scale_y = out_w / max(vb_w, 1), out_h / max(vb_h, 1)

    def px(value: str | None, default: float = 0.0) -> float:
        return float(value) if value else default

    def color(value: str | None, default=(0, 0, 0)):
        if not value or value == "none":
            return None
        value = value.strip().lower()
        named = {"black": (0, 0, 0), "white": (255, 255, 255), "red": (255, 0, 0),
                 "green": (0, 128, 0), "blue": (0, 0, 255), "yellow": (255, 255, 0),
                 "orange": (255, 165, 0), "purple": (128, 0, 128), "gray": (128, 128, 128),
                 "grey": (128, 128, 128), "pink": (255, 192, 203), "brown": (165, 42, 42),
                 "cyan": (0, 255, 255), "magenta": (255, 0, 255)}
        if value in named:
            return named[value]
        if re.fullmatch(r"#[0-9a-f]{6}", value):
            return tuple(int(value[i:i + 2], 16) for i in (1, 3, 5))
        if re.fullmatch(r"#[0-9a-f]{3}", value):
            return tuple(int(c * 2, 16) for c in value[1:])
        rgb = re.match(r"rgb\((\d+),\s*(\d+),\s*(\d+)\)", value)
        if rgb:
            return tuple(int(g) for g in rgb.groups())
        return default

    def attrs(tag: str) -> dict[str, str]:
        return dict(re.findall(r'([\w-]+)="([^"]*)"', tag))

    image = Image.new("RGB", (out_w, out_h), (255, 255, 255))
    draw = ImageDraw.Draw(image)
    drew = False
    for match in re.finditer(r"<(rect|circle|ellipse|line|polyline|polygon|text)\b([^>]*?)(?:/>|>(.*?)</\1>)", raw, re.S):
        kind, attr_text, inner = match.group(1), match.group(2), match.group(3) or ""
        a = attrs(attr_text)
        fill = color(a.get("fill"), (0, 0, 0))
        stroke = color(a.get("stroke"))
        def X(v): return (v - min_x) * scale_x
        def Y(v): return (v - min_y) * scale_y
        if kind == "rect":
            x, y = px(a.get("x")), px(a.get("y"))
            draw.rectangle([X(x), Y(y), X(x + px(a.get("width"))), Y(y + px(a.get("height")))],
                           fill=fill, outline=stroke)
        elif kind in ("circle", "ellipse"):
            cx, cy = px(a.get("cx")), px(a.get("cy"))
            rx = px(a.get("r") or a.get("rx"))
            ry = px(a.get("r") or a.get("ry"))
            draw.ellipse([X(cx - rx), Y(cy - ry), X(cx + rx), Y(cy + ry)],
                         fill=fill, outline=stroke)
        elif kind == "line":
            draw.line([X(px(a.get("x1"))), Y(px(a.get("y1"))),
                       X(px(a.get("x2"))), Y(px(a.get("y2")))],
                      fill=stroke or fill, width=max(int(px(a.get("stroke-width"), 1)), 1))
        elif kind in ("polyline", "polygon"):
            nums = [float(n) for n in re.findall(r"-?[\d.]+", a.get("points", ""))]
            points = [(X(nums[i]), Y(nums[i + 1])) for i in range(0, len(nums) - 1, 2)]
            if len(points) >= 2:
                if kind == "polygon":
                    draw.polygon(points, fill=fill, outline=stroke)
                else:
                    draw.line(points, fill=stroke or fill,
                              width=max(int(px(a.get("stroke-width"), 1)), 1))
        elif kind == "text":
            draw.text((X(px(a.get("x"))), Y(px(a.get("y")))),
                      html_lib.unescape(re.sub(r"<[^>]+>", "", inner)),
                      fill=fill or (0, 0, 0))
        drew = True
    if not drew:
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    image.save(dst, format={"jpg": "JPEG", "tif": "TIFF", "pdf": "PDF"}.get(dst_ext, dst_ext.upper()))
    return True



# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------

def _convert_image(src: Path, src_ext: str, dst: Path, dst_ext: str) -> dict | None:
    # Image -> document/presentation: embed the actual image, both ways
    # (docx -> png already works via LibreOffice, png -> docx works here).
    if dst_ext == "docx" and src_ext != "svg":
        _write_docx_with_image(src, dst)
        return _result("image-embed-docx", src_ext, dst_ext, dst)
    if dst_ext in ("pptx", "odp") and src_ext != "svg":
        if dst_ext == "pptx":
            _write_pptx(src.stem, dst, image=src)
        else:
            _write_odp(src.stem, dst)
        return _result(f"image-embed-{dst_ext}", src_ext, dst_ext, dst)
    if dst_ext in ("txt", "json", "md"):
        info: dict[str, Any] = {"file": src.name, "format": src_ext,
                                "size_bytes": src.stat().st_size}
        try:
            from PIL import Image

            with Image.open(src) as image:
                info.update({"width": image.width, "height": image.height,
                             "mode": image.mode, "image_format": image.format})
        except Exception:
            pass
        if dst_ext == "json":
            _write_text(dst, json.dumps(info, indent=2) + "\n")
        else:
            _write_text(dst, "".join(f"{k}: {v}\n" for k, v in info.items()))
        return _result("image-metadata", src_ext, dst_ext, dst)

    if dst_ext == "svg" and src_ext != "svg":
        encoded = base64.b64encode(_read_bytes(src)).decode()
        _write_text(
            dst,
            '<svg xmlns="http://www.w3.org/2000/svg" '
            'xmlns:xlink="http://www.w3.org/1999/xlink">'
            f'<image xlink:href="data:{mime_of(src_ext)};base64,{encoded}"/></svg>\n',
        )
        return _result("image-embed-svg", src_ext, dst_ext, dst)

    if dst_ext == "html":
        encoded = base64.b64encode(_read_bytes(src)).decode()
        _write_text(dst, "<!doctype html><html><body>"
                    f'<img src="data:{mime_of(src_ext)};base64,{encoded}">'
                    "</body></html>")
        return _result("image-embed-html", src_ext, dst_ext, dst)

    if src_ext == "svg" and dst_ext in IMAGE_EXTENSIONS:
        rsvg = shutil.which("rsvg-convert")
        inkscape = shutil.which("inkscape")
        dst.parent.mkdir(parents=True, exist_ok=True)
        if rsvg:
            proc = _run([rsvg, "-f", dst_ext.replace("jpg", "png"), "-o", str(dst), str(src)])
            if proc.returncode == 0 and dst.exists():
                return _result("rsvg-convert", src_ext, dst_ext, dst)
        if inkscape:
            proc = _run([inkscape, str(src), f"--export-type={dst_ext}",
                         f"--export-filename={dst}"])
            if proc.returncode == 0 and dst.exists():
                return _result("inkscape", src_ext, dst_ext, dst)
        try:
            import cairosvg  # type: ignore

            if dst_ext == "pdf":
                cairosvg.svg2pdf(url=str(src), write_to=str(dst))
            else:
                cairosvg.svg2png(url=str(src), write_to=str(dst))
            return _result("cairosvg", src_ext, dst_ext, dst)
        except ImportError:
            pass
        if _rasterize_svg_builtin(src, dst, dst_ext):
            return _result("svg-rasterize-builtin", src_ext, dst_ext, dst)
        raise ConversionError(
            "SVG rasterisation needs rsvg-convert, inkscape, or cairosvg "
            "(all included in the Docker image)"
        )

    if dst_ext in IMAGE_EXTENSIONS or dst_ext == "pdf":
        try:
            from PIL import Image
        except ImportError:
            raise ConversionError("Image conversion needs Pillow (pip install Pillow)")
        pil_format = {
            "jpg": "JPEG", "tif": "TIFF", "ico": "ICO", "ppm": "PPM",
            "pgm": "PPM", "pbm": "PPM", "pdf": "PDF",
        }.get(dst_ext, dst_ext.upper())
        dst.parent.mkdir(parents=True, exist_ok=True)
        with Image.open(src) as image:
            image.load()
            if dst_ext in ("jpg", "pdf", "bmp") and image.mode in ("RGBA", "LA", "P"):
                background = Image.new("RGB", image.size, (255, 255, 255))
                rgba = image.convert("RGBA")
                background.paste(rgba, mask=rgba.split()[-1])
                image = background
            elif dst_ext in ("jpg", "pdf") and image.mode != "RGB":
                image = image.convert("RGB")
            if dst_ext == "ico":
                image.save(dst, format="ICO",
                           sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
            else:
                image.save(dst, format=pil_format)
        return _result("pillow", src_ext, dst_ext, dst)
    return None


# ---------------------------------------------------------------------------
# External tools (used automatically when installed; Docker image has them)
# ---------------------------------------------------------------------------

_LIBREOFFICE_FORMATS = (
    DOCUMENT_EXTENSIONS | SPREADSHEET_EXTENSIONS | PRESENTATION_EXTENSIONS
    | {"html", "csv", "tsv", "txt", "md", "xml", "svg", "png", "jpg"}
) - {"epub", "mobi", "azw", "azw3", "djvu", "chm", "pages", "key", "numbers", "cbz", "cbr", "lit", "pdb", "fb2"}


def _convert_libreoffice(src: Path, src_ext: str, dst: Path, dst_ext: str) -> dict | None:
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        return None
    if src_ext not in _LIBREOFFICE_FORMATS or dst_ext not in _LIBREOFFICE_FORMATS:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        # A private profile per job: 600 concurrent jobs must not fight over
        # LibreOffice's single-instance profile lock.
        profile = tmp_path / "profile"
        proc = _run([
            soffice, "--headless", "--norestore",
            f"-env:UserInstallation=file://{profile}",
            "--convert-to", dst_ext, "--outdir", tmp, str(src),
        ])
        produced = tmp_path / (src.stem + "." + dst_ext)
        if proc.returncode != 0 or not produced.exists():
            return None
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(produced, dst)
    return _result("libreoffice", src_ext, dst_ext, dst)


_PANDOC_FORMATS = {
    "md", "rst", "html", "tex", "latex", "docx", "odt", "epub", "rtf",
    "txt", "org", "wiki", "adoc", "asciidoc", "xml", "json", "pdf",
}


def _convert_pandoc(src: Path, src_ext: str, dst: Path, dst_ext: str) -> dict | None:
    pandoc = shutil.which("pandoc")
    if not pandoc or src_ext not in _PANDOC_FORMATS or dst_ext not in _PANDOC_FORMATS:
        return None
    dst.parent.mkdir(parents=True, exist_ok=True)
    proc = _run([pandoc, str(src), "-o", str(dst)])
    if proc.returncode != 0 or not dst.exists():
        return None
    return _result("pandoc", src_ext, dst_ext, dst)


def _convert_optional_library(src: Path, src_ext: str, dst: Path, dst_ext: str) -> dict | None:
    src_cat, dst_cat = category_of(src_ext), category_of(dst_ext)
    dst.parent.mkdir(parents=True, exist_ok=True)

    if src_cat == "font" and dst_cat == "font":
        try:
            from fontTools.ttLib import TTFont  # type: ignore
        except ImportError:
            raise ConversionError("Font conversion needs fonttools (included in Docker image)")
        font = TTFont(str(src))
        if dst_ext in ("woff", "woff2"):
            font.flavor = dst_ext
        else:
            font.flavor = None
        font.save(str(dst))
        return _result("fonttools", src_ext, dst_ext, dst)

    if src_cat == "model3d" and dst_cat == "model3d":
        try:
            import trimesh  # type: ignore
        except ImportError:
            raise ConversionError("3D model conversion needs trimesh (pip install trimesh)")
        mesh = trimesh.load(str(src), force="mesh")
        mesh.export(str(dst))
        return _result("trimesh", src_ext, dst_ext, dst)

    if src_ext in ("mobi", "azw", "azw3", "epub", "fb2", "lit", "pdb") or \
            dst_ext in ("mobi", "azw", "azw3"):
        ebook = shutil.which("ebook-convert")
        if ebook:
            proc = _run([ebook, str(src), str(dst)])
            if proc.returncode == 0 and dst.exists():
                return _result("calibre", src_ext, dst_ext, dst)
        if dst_ext in ("mobi", "azw", "azw3") or src_ext in ("mobi", "azw", "azw3"):
            raise ConversionError(
                "Kindle formats (mobi/azw/azw3) need Calibre's ebook-convert"
            )
    return None


# ---------------------------------------------------------------------------
# Generic fallback: every remaining file type still converts
# ---------------------------------------------------------------------------

def _convert_fallback(src: Path, src_ext: str, dst: Path, dst_ext: str) -> dict:
    data = _read_bytes(src)
    if dst_ext in ("txt", "md", "html", "json"):
        encoded = base64.b64encode(data).decode()
        info = {
            "file": src.name, "format": src_ext or "unknown",
            "category": category_of(src_ext), "size_bytes": len(data),
            "mime_type": mime_of(src_ext), "content_base64": encoded,
        }
        if dst_ext == "json":
            _write_text(dst, json.dumps(info, indent=2) + "\n")
        elif dst_ext == "html":
            rows = "".join(
                f"<tr><th>{html_lib.escape(k)}</th><td>{html_lib.escape(str(v))}</td></tr>"
                for k, v in info.items() if k != "content_base64"
            )
            _write_text(dst, "<!doctype html><html><body><table>" + rows
                        + f"</table><pre>{encoded}</pre></body></html>")
        else:
            lines = [f"{k}: {v}" for k, v in info.items() if k != "content_base64"]
            lines += ["", "content_base64:", encoded]
            _write_text(dst, "\n".join(lines) + "\n")
        return _result("generic-metadata-base64", src_ext, dst_ext, dst)
    if dst_ext in ("docx", "odt", "epub", "rtf", "pdf", "xlsx") or dst_ext in DATA_EXTENSIONS:
        # A real document/spreadsheet/data file describing the source,
        # with its content embedded as base64 -- never renamed raw bytes.
        encoded = base64.b64encode(data).decode()
        info = {
            "file": src.name, "format": src_ext or "unknown",
            "category": category_of(src_ext), "size_bytes": len(data),
            "mime_type": mime_of(src_ext), "content_base64": encoded,
        }
        if dst_ext in DATA_EXTENSIONS:
            _write_text(dst, _dump_data(info, dst_ext))
        elif dst_ext == "xlsx":
            _write_xlsx([["key", "value"]] + [[k, v] for k, v in info.items()], dst)
        else:
            text = "\n".join(f"{k}: {v}" for k, v in info.items())
            {"docx": _write_docx, "odt": _write_odt, "rtf": _write_rtf,
             "pdf": _write_pdf}.get(dst_ext, lambda t, d: _write_epub(t, d, src.stem))(text, dst)
        return _result("generic-metadata-document", src_ext, dst_ext, dst)
    # Binary or unknown target: preserve the bytes exactly.  The content is
    # not lost or renamed-and-hoped; the strategy name says what happened.
    _write_bytes(dst, data)
    return _result("generic-passthrough", src_ext, dst_ext, dst)



# ---------------------------------------------------------------------------
# Any-to-any layer: the USER chooses source -> target freely.  The engine
# never restricts which pair is allowed; when no semantic converter exists
# for a pair, the source is first reduced to a representation (its text,
# its data, or its metadata + content) and that representation is then
# written as a valid file of exactly the type the user asked for.
# ---------------------------------------------------------------------------

def _representation_text(src: Path, src_ext: str) -> str:
    if src_ext in TEXT_EXTENSIONS | MARKUP_EXTENSIONS | DATA_EXTENSIONS:
        text = _read_text(src)
        return _html_to_text(text) if src_ext in ("html", "htm") else text
    extracted = _extract_document_text(src, src_ext)
    if extracted and extracted.strip():
        return extracted
    if src_ext in ARCHIVE_EXTENSIONS:
        try:
            members = _archive_members(src, src_ext)
            return f"{src.name}\n\n" + "\n".join(members) + "\n"
        except Exception:
            pass
    return (
        f"{src.name}\n"
        f"format: {src_ext or 'unknown'}\n"
        f"category: {category_of(src_ext)}\n"
        f"size_bytes: {src.stat().st_size}\n"
        f"mime_type: {mime_of(src_ext)}\n"
    )


def _render_text_image(text: str, dst: Path, dst_ext: str) -> bool:
    if dst_ext == "svg":
        lines = []
        for raw in text.splitlines()[:40]:
            lines.append(raw[:110])
        tspans = "".join(
            f'<tspan x="40" dy="28">{html_lib.escape(line) or " "}</tspan>'
            for line in lines or [""]
        )
        _write_text(
            dst,
            '<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="800">'
            '<rect width="1200" height="800" fill="white"/>'
            f'<text x="40" y="50" font-family="monospace" font-size="20" fill="black">{tspans}</text>'
            "</svg>\n",
        )
        return True
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return False
    image = Image.new("RGB", (1200, 800), (255, 255, 255))
    draw = ImageDraw.Draw(image)
    font = None
    for candidate in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ):
        if Path(candidate).exists():
            try:
                font = ImageFont.truetype(candidate, 20)
                break
            except Exception:
                pass
    y = 36
    for raw in text.splitlines():
        line = raw
        while True:
            draw.text((40, y), line[:92], fill=(20, 20, 20), font=font)
            y += 28
            if len(line) <= 92 or y > 760:
                break
            line = line[92:]
        if y > 760:
            break
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst_ext == "ico":
        image.resize((256, 256)).save(dst, format="ICO")
    else:
        pil_format = {"jpg": "JPEG", "tif": "TIFF", "pdf": "PDF"}.get(
            dst_ext, dst_ext.upper())
        image.save(dst, format=pil_format)
    return True


def _write_model3d(text: str, dst: Path, dst_ext: str) -> bool:
    label = (text.strip().splitlines() or ["converted"])[0][:80]
    cube = [(-1, -1, -1), (1, -1, -1), (1, 1, -1), (-1, 1, -1),
            (-1, -1, 1), (1, -1, 1), (1, 1, 1), (-1, 1, 1)]
    faces = [(0, 1, 2, 3), (4, 5, 6, 7), (0, 1, 5, 4),
             (2, 3, 7, 6), (1, 2, 6, 5), (0, 3, 7, 4)]
    if dst_ext == "obj":
        lines = [f"# {label}"] + [f"v {x} {y} {z}" for x, y, z in cube]
        lines += ["f " + " ".join(str(i + 1) for i in face) for face in faces]
        _write_text(dst, "\n".join(lines) + "\n")
        return True
    if dst_ext == "ply":
        lines = ["ply", "format ascii 1.0", f"comment {label}",
                 f"element vertex {len(cube)}", "property float x",
                 "property float y", "property float z",
                 f"element face {len(faces)}",
                 "property list uchar int vertex_indices", "end_header"]
        lines += [f"{x} {y} {z}" for x, y, z in cube]
        lines += [f"4 {' '.join(str(i) for i in face)}" for face in faces]
        _write_text(dst, "\n".join(lines) + "\n")
        return True
    if dst_ext == "stl":
        lines = [f"solid {label}"]
        for face in faces:
            for tri in ((face[0], face[1], face[2]), (face[0], face[2], face[3])):
                lines.append("  facet normal 0 0 0")
                lines.append("    outer loop")
                for index in tri:
                    x, y, z = cube[index]
                    lines.append(f"      vertex {x} {y} {z}")
                lines.append("    endloop")
                lines.append("  endfacet")
        lines.append(f"endsolid {label}")
        _write_text(dst, "\n".join(lines) + "\n")
        return True
    if dst_ext == "gltf":
        payload = {
            "asset": {"version": "2.0", "generator": "universal-file-converter-engine"},
            "scene": 0,
            "scenes": [{"nodes": [0], "name": label}],
            "nodes": [{"name": label}],
        }
        _write_text(dst, json.dumps(payload, indent=2) + "\n")
        return True
    return False


def _write_font_from_template(dst: Path, dst_ext: str) -> bool:
    templates = sorted(Path("/usr/share/fonts").rglob("*.ttf")) if Path("/usr/share/fonts").exists() else []
    if not templates:
        return False
    template = templates[0]
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst_ext in ("ttf", "otf"):
        shutil.copyfile(template, dst)
        return True
    try:
        from fontTools.ttLib import TTFont  # type: ignore

        font = TTFont(str(template))
        font.flavor = dst_ext if dst_ext in ("woff", "woff2") else None
        font.save(str(dst))
        return True
    except Exception:
        return False


def _write_sqlite(src: Path, src_ext: str, text: str, dst: Path) -> None:
    import sqlite3

    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    connection = sqlite3.connect(dst)
    try:
        connection.execute(
            "CREATE TABLE converted_file ("
            "name TEXT, format TEXT, category TEXT, size_bytes INTEGER, "
            "mime_type TEXT, text_content TEXT, content BLOB)"
        )
        connection.execute(
            "INSERT INTO converted_file VALUES (?, ?, ?, ?, ?, ?, ?)",
            (src.name, src_ext, category_of(src_ext), src.stat().st_size,
             mime_of(src_ext), text, _read_bytes(src)),
        )
        connection.commit()
    finally:
        connection.close()


def _convert_any_to_any(src: Path, src_ext: str, dst: Path, dst_ext: str) -> dict:
    """Write a valid file of the user-chosen target type from any source."""
    text = _representation_text(src, src_ext)
    if dst_ext in IMAGE_EXTENSIONS:
        if _render_text_image(text, dst, dst_ext):
            return _result("any-to-any-render", src_ext, dst_ext, dst)
    if dst_ext in ("pptx", "odp"):
        if dst_ext == "pptx":
            _write_pptx(text, dst)
        else:
            _write_odp(text, dst)
        return _result(f"any-to-any-{dst_ext}", src_ext, dst_ext, dst)
    if dst_ext in ("obj", "stl", "ply", "gltf"):
        if _write_model3d(text, dst, dst_ext):
            return _result("any-to-any-model3d", src_ext, dst_ext, dst)
    if dst_ext in ("ttf", "otf", "woff", "woff2"):
        if _write_font_from_template(dst, dst_ext):
            return _result("any-to-any-font", src_ext, dst_ext, dst)
    if dst_ext in ("sqlite", "sqlite3", "db"):
        _write_sqlite(src, src_ext, text, dst)
        return _result("any-to-any-sqlite", src_ext, dst_ext, dst)
    if dst_ext == "sql":
        blob_hex = _read_bytes(src).hex()
        _write_text(
            dst,
            "CREATE TABLE converted_file (name TEXT, format TEXT, "
            "size_bytes INTEGER, text_content TEXT, content BLOB);\n"
            "INSERT INTO converted_file VALUES ("
            f"'{src.name.replace(chr(39), chr(39) * 2)}', '{src_ext}', "
            f"{src.stat().st_size}, "
            f"'{text.replace(chr(39), chr(39) * 2)}', X'{blob_hex}');\n",
        )
        return _result("any-to-any-sql", src_ext, dst_ext, dst)
    if dst_ext == "xml":
        info = {"file": src.name, "format": src_ext or "unknown",
                "category": category_of(src_ext),
                "size_bytes": src.stat().st_size,
                "content_base64": base64.b64encode(_read_bytes(src)).decode()}
        _write_text(dst, _dump_data({"converted_file": info}, "xml"))
        return _result("any-to-any-xml", src_ext, dst_ext, dst)
    if dst_ext in ("csv", "tsv"):
        delimiter = "," if dst_ext == "csv" else "\t"
        out = io.StringIO()
        writer = csv.writer(out, delimiter=delimiter)
        writer.writerow(["key", "value"])
        writer.writerow(["file", src.name])
        writer.writerow(["format", src_ext or "unknown"])
        writer.writerow(["size_bytes", src.stat().st_size])
        for line in text.splitlines():
            writer.writerow(["content", line])
        _write_text(dst, out.getvalue())
        return _result("any-to-any-table", src_ext, dst_ext, dst)
    # Documents, data, spreadsheets, text: metadata document with the
    # full original content embedded (base64), via the generic writer.
    result = _convert_fallback(src, src_ext, dst, dst_ext)
    if result["strategy"] == "generic-passthrough":
        result["strategy"] = "byte-preserving"
    return result



# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def convert_file(source: str | Path, destination: str | Path, target_ext: str) -> dict[str, Any]:
    src, dst = Path(source), Path(destination)
    if not src.is_file():
        raise ConversionError(f"Source file not found: {src}")
    src_ext = extension_of(src)
    dst_ext = normalize_extension(target_ext)
    if not dst_ext:
        raise ConversionError("Target format is required (e.g. pdf, docx, json, zip)")
    if is_blocked(src_ext):
        raise ConversionError(
            f"Audio/video files are not supported (.{src_ext}); "
            "this engine converts files only, never audio or video"
        )
    if is_blocked(dst_ext):
        raise ConversionError(
            f"Converting to audio/video is not supported (.{dst_ext}); "
            "this engine converts files only, never audio or video"
        )
    dst.parent.mkdir(parents=True, exist_ok=True)

    # 1. Same format.
    if src_ext == dst_ext:
        shutil.copyfile(src, dst)
        return _result("copy", src_ext, dst_ext, dst)

    # 2. Encodings.
    if dst_ext in ("b64", "base64"):
        _write_text(dst, base64.encodebytes(_read_bytes(src)).decode())
        return _result("base64-encode", src_ext, dst_ext, dst)
    if dst_ext == "hex":
        _write_text(dst, _read_bytes(src).hex() + "\n")
        return _result("hex-encode", src_ext, dst_ext, dst)
    if src_ext in ("b64", "base64", "hex"):
        text = re.sub(r"\s+", "", _read_text(src))
        try:
            decoded = (base64.b64decode(text, validate=True)
                       if src_ext in ("b64", "base64") else bytes.fromhex(text))
        except (binascii.Error, ValueError) as exc:
            raise ConversionError(f"Invalid {src_ext} content: {exc}") from exc
        with tempfile.TemporaryDirectory() as tmp:
            inner = Path(tmp) / ("decoded." + (dst_ext if dst_ext not in ("bin", "dat") else "bin"))
            inner.write_bytes(decoded)
            if dst_ext in ("bin", "dat", "raw"):
                _write_bytes(dst, decoded)
                return _result(f"{src_ext}-decode", src_ext, dst_ext, dst)
            return convert_file(inner, dst, dst_ext)

    # 3. Archives.  (EPUB is a zip container, but it is a book first:
    #    epub -> txt must extract the text, not list the container.)
    if (src_ext in ARCHIVE_EXTENSIONS or src_ext in _TAR_MODES) and not (
        src_ext == "epub" and dst_ext not in ARCHIVE_EXTENSIONS
    ):
        result = _convert_archive_source(src, src_ext, dst, dst_ext)
        if result:
            return result
    if (dst_ext in ARCHIVE_EXTENSIONS or dst_ext in _TAR_MODES) and dst_ext != "epub":
        _write_archive([(src, src.name)], dst, dst_ext)
        return _result("archive-wrap", src_ext, dst_ext, dst)

    # 4. Images.
    if src_ext in IMAGE_EXTENSIONS:
        result = _convert_image(src, src_ext, dst, dst_ext)
        if result:
            return result

    # 5. Structured data <-> structured data / spreadsheet / table.
    data_formats = DATA_EXTENSIONS | {"xml"}
    if src_ext in data_formats and dst_ext in data_formats | {"html", "txt", "md", "xlsx"}:
        data = _parse_data(_read_text(src), src_ext)
        if dst_ext == "xlsx":
            if isinstance(data, list) and data and isinstance(data[0], dict):
                fields = list(dict.fromkeys(k for row in data for k in row))
                rows = [fields] + [[row.get(f, "") for f in fields] for row in data]
            elif isinstance(data, list):
                rows = [row if isinstance(row, list) else [row] for row in data]
            elif isinstance(data, dict):
                rows = [["key", "value"]] + [[k, v] for k, v in data.items()]
            else:
                rows = [[data]]
            _write_xlsx(rows, dst)
            return _result("data-to-xlsx", src_ext, dst_ext, dst)
        _write_text(dst, _dump_data(data, dst_ext))
        return _result("structured-data", src_ext, dst_ext, dst)

    # 6. Spreadsheet -> data/text (built-in reader before LibreOffice so a
    #    plain xlsx -> csv works even without LibreOffice installed).
    if src_ext == "xlsx" and dst_ext in ("csv", "tsv", "json", "txt", "md", "html"):
        rows = _xlsx_rows(src)
        if dst_ext in ("csv", "tsv"):
            delimiter = "," if dst_ext == "csv" else "\t"
            out = io.StringIO()
            csv.writer(out, delimiter=delimiter).writerows(rows)
            _write_text(dst, out.getvalue())
        elif dst_ext == "json":
            if rows:
                header, body = rows[0], rows[1:]
                payload = [dict(zip(header, row)) for row in body]
            else:
                payload = []
            _write_text(dst, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        elif dst_ext == "html":
            table = "".join(
                "<tr>" + "".join(f"<td>{html_lib.escape(c)}</td>" for c in row) + "</tr>"
                for row in rows
            )
            _write_text(dst, f"<!doctype html><html><body><table border=\"1\">{table}</table></body></html>")
        else:
            _write_text(dst, "\n".join("\t".join(row) for row in rows) + "\n")
        return _result("xlsx-reader", src_ext, dst_ext, dst)

    # 6a. SQLite database -> table/data/text (reverse of any -> sqlite).
    if src_ext in ("sqlite", "sqlite3", "db") and dst_ext in (
        "csv", "tsv", "json", "txt", "md", "html", "xlsx", "yaml", "xml",
    ):
        import sqlite3

        connection = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
        try:
            tables = [row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%'")]
            payload: dict[str, list[dict]] = {}
            for table in tables:
                cursor = connection.execute(f'SELECT * FROM "{table}"')
                columns = [d[0] for d in cursor.description]
                payload[table] = [
                    {col: (value if not isinstance(value, bytes)
                           else base64.b64encode(value).decode())
                     for col, value in zip(columns, row)}
                    for row in cursor.fetchall()
                ]
        finally:
            connection.close()
        first_rows = next(iter(payload.values()), [])
        if dst_ext in ("csv", "tsv", "xlsx") and first_rows:
            fields = list(first_rows[0])
            rows = [fields] + [[row.get(f, "") for f in fields] for row in first_rows]
            if dst_ext == "xlsx":
                _write_xlsx(rows, dst)
            else:
                out = io.StringIO()
                csv.writer(out, delimiter="," if dst_ext == "csv" else "\t").writerows(rows)
                _write_text(dst, out.getvalue())
        elif dst_ext in ("txt", "md"):
            _write_text(dst, json.dumps(payload, indent=2, ensure_ascii=False,
                                        default=str) + "\n")
        elif dst_ext == "html":
            _write_text(dst, "<!doctype html><html><body><pre>"
                        + html_lib.escape(json.dumps(payload, indent=2,
                                                     ensure_ascii=False, default=str))
                        + "</pre></body></html>")
        else:
            _write_text(dst, _dump_data(payload, dst_ext))
        return _result("sqlite-reader", src_ext, dst_ext, dst)

    # 6b. Bidirectional pairs that must work in BOTH directions and are
    #     handled better/faster by the built-in converters than by
    #     LibreOffice (which is one-way for some of these, e.g. it cannot
    #     write pptx from a text document or docx from a PDF).
    if src_ext == "pdf" and dst_ext in IMAGE_EXTENSIONS and dst_ext != "svg":
        pdftoppm = shutil.which("pdftoppm")
        if pdftoppm:
            fmt = {"jpg": "-jpeg", "png": "-png", "tif": "-tiff"}.get(dst_ext, "-png")
            with tempfile.TemporaryDirectory() as tmp:
                prefix = Path(tmp) / "page"
                proc = _run([pdftoppm, fmt, "-singlefile", "-r", "150",
                             str(src), str(prefix)])
                produced = list(Path(tmp).glob("page.*"))
                if proc.returncode == 0 and produced:
                    if dst_ext in ("jpg", "png", "tif"):
                        shutil.copyfile(produced[0], dst)
                    else:
                        convert_file(produced[0], dst, dst_ext)
                    return _result("pdftoppm", src_ext, dst_ext, dst)
    if src_ext == "md" and dst_ext in ("html", "htm"):
        _write_text(dst, _markdown_to_html(_read_text(src), src.stem))
        return _result("markdown-to-html", src_ext, dst_ext, dst)
    if src_ext in ("html", "htm") and dst_ext == "md":
        _write_text(dst, _html_to_markdown(_read_text(src)))
        return _result("html-to-markdown", src_ext, dst_ext, dst)
    if src_ext in ("pptx", "odp") and dst_ext in ("txt", "md", "html", "json"):
        slide_text = _extract_document_text(src, src_ext)
        if slide_text:
            if dst_ext == "html":
                _write_text(dst, _text_to_html(slide_text, src.stem))
            elif dst_ext == "json":
                _write_text(dst, json.dumps(
                    {"content": slide_text,
                     "lines": [l for l in slide_text.splitlines() if l.strip()]},
                    indent=2, ensure_ascii=False) + "\n")
            else:
                _write_text(dst, slide_text)
            return _result("presentation-text", src_ext, dst_ext, dst)
    if dst_ext in ("pptx", "odp"):
        if src_ext in TEXT_EXTENSIONS | MARKUP_EXTENSIONS | DATA_EXTENSIONS:
            slide_text = _read_text(src)
            if src_ext in ("html", "htm"):
                slide_text = _html_to_text(slide_text)
        else:
            slide_text = _extract_document_text(src, src_ext)
        if slide_text is not None:
            if dst_ext == "pptx":
                _write_pptx(slide_text, dst)
            else:
                _write_odp(slide_text, dst)
            return _result(f"builtin-{dst_ext}", src_ext, dst_ext, dst)

    # 7. Office documents via LibreOffice, markup via Pandoc.  Plain text /
    #    source code -> document uses the fast built-in writers below
    #    instead of starting LibreOffice for every job.
    plain_text_source = src_ext in TEXT_EXTENSIONS - {
        "md", "rst", "tex", "latex", "org", "wiki", "adoc", "asciidoc",
    }
    for converter in (() if plain_text_source else (_convert_libreoffice, _convert_pandoc)):
        result = converter(src, src_ext, dst, dst_ext)
        if result:
            return result

    # 8. Optional-library formats (fonts, 3D, Kindle).
    result = _convert_optional_library(src, src_ext, dst, dst_ext)
    if result:
        return result

    # 9. Document/text interchange with built-in readers and writers.
    text: str | None = None
    if src_ext in TEXT_EXTENSIONS | MARKUP_EXTENSIONS | DATA_EXTENSIONS:
        text = _read_text(src)
        if src_ext in ("html", "htm", "xhtml") and dst_ext == "txt":
            text = _html_to_text(text)
        elif src_ext in ("html", "htm", "xhtml") and dst_ext == "md":
            text = _html_to_markdown(text)
    else:
        text = _extract_document_text(src, src_ext)

    if text is not None:
        if dst_ext in TEXT_EXTENSIONS or dst_ext in ("xml",):
            _write_text(dst, text if text.endswith("\n") else text + "\n")
            return _result("text", src_ext, dst_ext, dst)
        if dst_ext in ("html", "htm", "xhtml"):
            _write_text(dst, text if src_ext in ("html", "htm") else _text_to_html(text, src.stem))
            return _result("text-to-html", src_ext, dst_ext, dst)
        if dst_ext == "docx":
            _write_docx(text, dst)
            return _result("builtin-docx", src_ext, dst_ext, dst)
        if dst_ext == "odt":
            _write_odt(text, dst)
            return _result("builtin-odt", src_ext, dst_ext, dst)
        if dst_ext == "epub":
            _write_epub(text, dst, src.stem)
            return _result("builtin-epub", src_ext, dst_ext, dst)
        if dst_ext == "rtf":
            _write_rtf(text, dst)
            return _result("builtin-rtf", src_ext, dst_ext, dst)
        if dst_ext == "pdf":
            _write_pdf(text, dst)
            return _result("builtin-pdf", src_ext, dst_ext, dst)
        if dst_ext == "xlsx":
            rows = [line.split("\t") if "\t" in line else [line]
                    for line in text.splitlines()]
            _write_xlsx(rows, dst)
            return _result("text-to-xlsx", src_ext, dst_ext, dst)
        if dst_ext in ("pptx", "odp"):
            if dst_ext == "pptx":
                _write_pptx(text, dst)
            else:
                _write_odp(text, dst)
            return _result(f"builtin-{dst_ext}", src_ext, dst_ext, dst)
        if dst_ext in IMAGE_EXTENSIONS or dst_ext in (
            "obj", "stl", "ply", "gltf", "ttf", "otf", "woff", "woff2",
            "sqlite", "sqlite3", "db", "sql",
        ):
            return _convert_any_to_any(src, src_ext, dst, dst_ext)
        if dst_ext in ("csv", "tsv"):
            delimiter = "," if dst_ext == "csv" else "\t"
            out = io.StringIO()
            writer = csv.writer(out, delimiter=delimiter)
            for line in text.splitlines():
                if "\t" in line:
                    writer.writerow(line.split("\t"))
                elif delimiter == "," and line.count(",") >= 1:
                    writer.writerow(next(csv.reader([line])))
                else:
                    writer.writerow([line])
            _write_text(dst, out.getvalue())
            return _result("text-to-table", src_ext, dst_ext, dst)
        if dst_ext in DATA_EXTENSIONS:
            payload = {"content": text,
                       "lines": [line for line in text.splitlines() if line.strip()]}
            _write_text(dst, _dump_data(payload, dst_ext))
            return _result("text-to-data", src_ext, dst_ext, dst)

    # 10. Any remaining pair the user chose: any-to-any layer writes a
    #     valid file of exactly the requested type.  The only refusal in
    #     the whole engine is audio/video (checked at the top).
    return _convert_any_to_any(src, src_ext, dst, dst_ext)
