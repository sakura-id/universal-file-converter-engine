"""PDF tools in the iLovePDF style: merge, split, extract, rotate.

These operate on finished PDFs (page-level surgery), unlike
``converters.py`` which changes one file's format. Everything goes
through pypdf, already a dependency, so no external binary is needed
and the tools work identically in Docker and on the PaaS deployment.

Page specs are 1-based and human: ``"1-3,5,7-"`` means pages 1,2,3,
page 5, and page 7 through the end. ``"all"`` (or empty where the
caller allows it) means every page.

Limits are env-tunable so a shared VM can stay safe:
``PDF_MAX_FILES`` (merge inputs, default 50) and ``PDF_MAX_PAGES``
(total pages touched by one operation, default 2000); 0 disables.
"""

from __future__ import annotations

import os
import re
import zipfile
from pathlib import Path
from typing import Any

from .converters import ConversionError

PDF_MAGIC = b"%PDF-"


def _env_limit(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name) or default))
    except ValueError:
        return default


def max_files() -> int:
    return _env_limit("PDF_MAX_FILES", 50)


def max_pages() -> int:
    return _env_limit("PDF_MAX_PAGES", 2000)


def _check_page_budget(pages: int) -> None:
    limit = max_pages()
    if limit and pages > limit:
        raise ConversionError(
            f"PDF operation touches {pages} pages, over the {limit}-page "
            "limit (PDF_MAX_PAGES)")


def open_pdf(path: Path, password: str = ""):
    """Open a PDF with pypdf, with errors a UI can show verbatim."""
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover - pypdf is a dependency
        raise ConversionError("pypdf is not installed on this engine") from exc
    with open(path, "rb") as handle:
        magic = handle.read(len(PDF_MAGIC))
    if magic != PDF_MAGIC:
        raise ConversionError(f"{path.name} is not a PDF file")
    try:
        reader = PdfReader(str(path))
        if reader.is_encrypted:
            # Many PDFs carry an empty user password (owner-locked only);
            # those open fine. A real password must be supplied.
            if reader.decrypt(password or "") == 0:
                raise ConversionError(
                    f"{path.name} is password-protected; supply the "
                    "password field to process it")
        # Force the page tree to parse now so corrupt files fail here,
        # with the filename attached, not halfway through writing.
        _ = len(reader.pages)
    except ConversionError:
        raise
    except Exception as exc:
        raise ConversionError(f"{path.name} cannot be read as PDF: {exc}") from exc
    return reader


def pdf_info(path: Path, password: str = "") -> dict[str, Any]:
    """Page count + metadata, so a UI can build its split picker."""
    reader = open_pdf(path, password)
    meta = reader.metadata or {}
    first = reader.pages[0] if reader.pages else None
    size = None
    if first is not None:
        box = first.mediabox
        size = {"width_pt": float(box.width), "height_pt": float(box.height)}
    return {
        "filename": path.name,
        "pages": len(reader.pages),
        "encrypted": bool(reader.is_encrypted),
        "title": getattr(meta, "title", None),
        "author": getattr(meta, "author", None),
        "page_size": size,
    }


def parse_page_groups(spec: str, total: int) -> list[list[int]]:
    """Parse ``"1-3,5,7-"`` into 0-based page groups, one per comma part.

    Order and duplicates are preserved (extracting page 2 twice is a
    legitimate way to duplicate it), ranges may run backwards
    (``"5-1"`` reverses), and every page must exist.
    """
    spec = (spec or "").strip()
    if not spec or spec.lower() == "all":
        return [list(range(total))]
    groups: list[list[int]] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        match = re.fullmatch(r"(\d+)?\s*-\s*(\d+)?|(\d+)", part)
        if not match:
            raise ConversionError(
                f"invalid page range {part!r}; use e.g. '1-3,5,7-'")
        if match.group(3):
            start = end = int(match.group(3))
        else:
            start = int(match.group(1)) if match.group(1) else 1
            end = int(match.group(2)) if match.group(2) else total
        for page in (start, end):
            if page < 1 or page > total:
                raise ConversionError(
                    f"page {page} is out of range; the PDF has "
                    f"{total} page{'s' if total != 1 else ''}")
        step = 1 if end >= start else -1
        groups.append([p - 1 for p in range(start, end + step, step)])
    if not groups:
        raise ConversionError("no pages selected")
    return groups


def _write_pages(reader, page_indexes: list[int], dst: Path,
                 rotate_degrees: int = 0) -> None:
    from pypdf import PdfWriter

    writer = PdfWriter()
    for index in page_indexes:
        page = writer.add_page(reader.pages[index])
        if rotate_degrees:
            page.rotate(rotate_degrees)
    if reader.metadata:
        writer.add_metadata({
            key: str(value) for key, value in reader.metadata.items()
            if value is not None
        })
    with open(dst, "wb") as handle:
        writer.write(handle)


def merge_pdfs(sources: list[Path], dst: Path,
               password: str = "") -> dict[str, Any]:
    """Concatenate PDFs in the given order, keeping outlines/bookmarks."""
    if len(sources) < 2:
        raise ConversionError("merge needs at least 2 PDF files")
    limit = max_files()
    if limit and len(sources) > limit:
        raise ConversionError(
            f"merge accepts at most {limit} files (PDF_MAX_FILES)")
    from pypdf import PdfWriter

    writer = PdfWriter()
    per_file: list[dict[str, Any]] = []
    total = 0
    for source in sources:
        reader = open_pdf(source, password)
        pages = len(reader.pages)
        total += pages
        _check_page_budget(total)
        # append() imports the source outline, so bookmarks survive.
        writer.append(reader)
        per_file.append({"filename": source.name, "pages": pages})
    dst.parent.mkdir(parents=True, exist_ok=True)
    with open(dst, "wb") as handle:
        writer.write(handle)
    return {"strategy": "pdf-merge", "files": len(sources),
            "pages": total, "sources": per_file}


def split_pdf(source: Path, out_dir: Path, mode: str = "all",
              ranges: str = "", every: int = 1,
              password: str = "") -> tuple[list[Path], dict[str, Any]]:
    """Split one PDF. Modes:

    - ``all``     every page its own file
    - ``every``   chunks of ``every`` pages
    - ``ranges``  one file per comma group in ``ranges`` ("1-3,4-6")
    - ``extract`` the pages in ``ranges`` as ONE file, in spec order
    """
    reader = open_pdf(source, password)
    total = len(reader.pages)
    _check_page_budget(total)
    mode = (mode or "all").strip().lower()
    stem = source.stem or "document"
    width = max(3, len(str(total)))

    if mode in ("all", "pages", "each"):
        groups = [[i] for i in range(total)]
        names = [f"{stem}-page-{i + 1:0{width}d}.pdf" for i in range(total)]
    elif mode == "every":
        if every < 1:
            raise ConversionError("'every' must be at least 1")
        groups = [list(range(i, min(i + every, total)))
                  for i in range(0, total, every)]
        names = [f"{stem}-pages-{g[0] + 1}-{g[-1] + 1}.pdf" for g in groups]
    elif mode == "ranges":
        if not ranges.strip():
            raise ConversionError("mode=ranges needs a 'ranges' field, e.g. '1-3,4-6'")
        groups = parse_page_groups(ranges, total)
        names = []
        for group in groups:
            label = (str(group[0] + 1) if len(group) == 1
                     else f"{group[0] + 1}-{group[-1] + 1}")
            names.append(f"{stem}-pages-{label}.pdf")
    elif mode == "extract":
        if not ranges.strip():
            raise ConversionError("mode=extract needs a 'ranges' field, e.g. '2,5-7'")
        pages = [p for group in parse_page_groups(ranges, total) for p in group]
        groups = [pages]
        names = [f"{stem}-extract.pdf"]
    else:
        raise ConversionError(
            f"unknown split mode {mode!r}; use all, every, ranges or extract")

    out_dir.mkdir(parents=True, exist_ok=True)
    outputs: list[Path] = []
    used: set[str] = set()
    for group, name in zip(groups, names):
        unique, n = name, 2
        while unique in used:  # e.g. ranges "1-2,1-2"
            unique = f"{Path(name).stem}-{n}.pdf"
            n += 1
        used.add(unique)
        target = out_dir / unique
        _write_pages(reader, group, target)
        outputs.append(target)
    info = {"strategy": f"pdf-split-{mode}", "source_pages": total,
            "parts": len(outputs),
            "part_pages": [len(g) for g in groups]}
    return outputs, info


def rotate_pdf(source: Path, dst: Path, degrees: int = 90,
               pages: str = "", password: str = "") -> dict[str, Any]:
    """Rotate selected pages (default all) by 90/180/270 degrees."""
    if degrees % 90 or degrees % 360 == 0:
        raise ConversionError("degrees must be 90, 180 or 270")
    reader = open_pdf(source, password)
    total = len(reader.pages)
    _check_page_budget(total)
    selected = {p for group in parse_page_groups(pages, total) for p in group}
    from pypdf import PdfWriter

    writer = PdfWriter()
    for index in range(total):
        page = writer.add_page(reader.pages[index])
        if index in selected:
            page.rotate(degrees % 360)
    dst.parent.mkdir(parents=True, exist_ok=True)
    with open(dst, "wb") as handle:
        writer.write(handle)
    return {"strategy": "pdf-rotate", "pages": total,
            "rotated": len(selected), "degrees": degrees % 360}


def remove_pages(source: Path, dst: Path, pages: str,
                 password: str = "") -> dict[str, Any]:
    """Delete the pages in ``pages`` ("2,5-7"), keep the rest in order."""
    if not (pages or "").strip():
        raise ConversionError("remove-pages needs a 'pages' field, e.g. '2,5-7'")
    reader = open_pdf(source, password)
    total = len(reader.pages)
    _check_page_budget(total)
    removed = {p for group in parse_page_groups(pages, total) for p in group}
    keep = [i for i in range(total) if i not in removed]
    if not keep:
        raise ConversionError("that would remove every page of the PDF")
    dst.parent.mkdir(parents=True, exist_ok=True)
    _write_pages(reader, keep, dst)
    return {"strategy": "pdf-remove-pages", "source_pages": total,
            "removed": len(removed), "pages": len(keep)}


def zip_files(files: list[Path], dst: Path) -> Path:
    """Bundle split parts into one download (stored, PDFs barely shrink)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_STORED) as bundle:
        for file in files:
            bundle.write(file, arcname=file.name)
    return dst
