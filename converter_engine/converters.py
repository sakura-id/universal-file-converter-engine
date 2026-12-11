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


def _run(cmd: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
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
        if dst_ext in ARCHIVE_EXTENSIONS or dst_ext in _TAR_MODES:
            base = Path(tmp)
            _write_archive(
                [(p, str(p.relative_to(base))) for p in extracted], dst, dst_ext
            )
            return _result("archive-repackage", src_ext, dst_ext, dst)
        if len(extracted) == 1:
            inner = extracted[0]
            return convert_file(inner, dst, dst_ext)
        raise ConversionError(
            f"Archive contains {len(extracted)} files; convert it to an archive "
            "format or to txt/json for a listing"
        )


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
    texts: list[str] = []
    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        for member in members:
            if member not in names:
                continue
            root = ET.fromstring(zf.read(member))
            for el in root.iter():
                if el.tag.endswith("}t") or el.tag == "t":
                    if el.text:
                        texts.append(el.text)
                elif el.tag.endswith("}p") or el.tag.endswith("}tr"):
                    texts.append("\n")
    return re.sub(r"\n{3,}", "\n\n", " ".join(texts)).strip() + "\n"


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
                return "\n\n".join((page.extract_text() or "") for page in reader.pages) + "\n"
            except ImportError:
                return None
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
# Images
# ---------------------------------------------------------------------------

def _convert_image(src: Path, src_ext: str, dst: Path, dst_ext: str) -> dict | None:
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
        # A private profile per job: 180 concurrent jobs must not fight over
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
        if src_ext in ("html", "htm", "xhtml") and dst_ext in ("txt", "md"):
            text = _html_to_text(text)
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
        if dst_ext in DATA_EXTENSIONS:
            _write_text(dst, _dump_data({"content": text}, dst_ext))
            return _result("text-to-data", src_ext, dst_ext, dst)

    # 10. Nothing semantic applies: generic fallback, never a refusal
    #     (audio/video were already refused above).
    return _convert_fallback(src, src_ext, dst, dst_ext)
