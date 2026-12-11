"""Format registry for the universal file converter.

The engine accepts *files* of any kind except audio and video.  A format
does not need to be listed here to be accepted as input: unknown formats are
handled by the generic fallback converters (archive wrap, base64/hex
encoding, metadata document, or byte-preserving passthrough).  The registry
exists so the engine can (a) reject audio/video reliably, (b) route known
formats to a semantic converter, and (c) advertise what it can produce.
"""

from __future__ import annotations

import mimetypes
from pathlib import Path

# ---------------------------------------------------------------------------
# Blocked: audio & video (input AND output)
# ---------------------------------------------------------------------------
AUDIO_EXTENSIONS = {
    "aac", "aif", "aiff", "alac", "amr", "ape", "au", "awb", "caf", "dss",
    "dvf", "flac", "gsm", "iklax", "ivs", "m4a", "m4b", "m4p", "mmf", "movpkg",
    "mp3", "mpc", "msv", "nmf", "oga", "ogg", "opus", "ra", "raw-audio", "rf64",
    "sln", "tta", "voc", "vox", "wav", "wave", "wma", "wv", "8svx", "cda",
    "mid", "midi", "kar", "rmi", "spx", "xspf",
}
VIDEO_EXTENSIONS = {
    "3g2", "3gp", "3gpp", "amv", "asf", "avi", "drc", "f4a", "f4b", "f4p",
    "f4v", "flv", "gifv", "m2v", "m4v", "mkv", "mng", "mov", "mp2", "mp4",
    "mpe", "mpeg", "mpg", "mpv", "mxf", "nsv", "ogv", "qt", "rm", "rmvb",
    "roq", "svi", "viv", "vob", "webm", "wmv", "yuv", "mts", "m2ts", "ts",
    "vob", "asx", "wm", "wmp", "wmx", "wvx", "movie", "mp4v", "h264", "h265",
    "hevc", "av1", "vp9",
}
BLOCKED_EXTENSIONS = AUDIO_EXTENSIONS | VIDEO_EXTENSIONS

# ---------------------------------------------------------------------------
# Supported categories
# ---------------------------------------------------------------------------
TEXT_EXTENSIONS = {
    "txt", "text", "md", "markdown", "rst", "adoc", "asciidoc", "org", "wiki",
    "tex", "latex", "log", "nfo", "srt", "vtt", "ass", "ssa", "lrc", "cue",
    # source code is text too
    "py", "js", "mjs", "cjs", "ts", "tsx", "jsx", "java", "c", "h", "cpp",
    "cc", "cxx", "hpp", "cs", "go", "rs", "php", "rb", "sh", "bash", "zsh",
    "fish", "ps1", "bat", "cmd", "css", "scss", "sass", "less", "sql", "r",
    "swift", "kt", "kts", "scala", "pl", "pm", "lua", "hs", "ml", "clj",
    "ex", "exs", "erl", "dart", "vue", "svelte", "gradle", "cmake", "mk",
    "diff", "patch", "gitignore", "dockerignore", "editorconfig",
}
MARKUP_EXTENSIONS = {"html", "htm", "xhtml", "xml", "svg", "rss", "atom", "opml"}
DATA_EXTENSIONS = {
    "json", "jsonl", "ndjson", "yaml", "yml", "toml", "ini", "cfg", "conf",
    "env", "properties", "csv", "tsv", "psv", "ssv",
}
DOCUMENT_EXTENSIONS = {
    "pdf", "doc", "docx", "odt", "rtf", "pages", "wpd", "abw", "zabw",
    "epub", "mobi", "azw", "azw3", "fb2", "lit", "pdb", "cbr", "cbz",
    "chm", "djvu", "xps", "oxps", "ps", "eps",
}
SPREADSHEET_EXTENSIONS = {
    "xls", "xlsx", "xlsm", "xlsb", "ods", "ots", "numbers", "dbf", "dif",
    "fods", "sxc", "gnumeric",
}
PRESENTATION_EXTENSIONS = {
    "ppt", "pptx", "pps", "ppsx", "odp", "otp", "key", "sxi", "fodp",
}
IMAGE_EXTENSIONS = {
    "png", "jpg", "jpeg", "jfif", "webp", "gif", "bmp", "dib", "tif", "tiff",
    "ico", "cur", "ppm", "pgm", "pbm", "pnm", "tga", "icns", "avif", "heic",
    "heif", "jxl", "jp2", "j2k", "pcx", "xbm", "xpm", "dds", "exr", "hdr",
    "psd", "ai", "skp", "raw", "cr2", "nef", "arw", "dng", "orf", "rw2",
    "svg", "emf", "wmf",
}
ARCHIVE_EXTENSIONS = {
    "zip", "tar", "tgz", "gz", "gzip", "bz2", "bzip2", "xz", "lzma", "zst",
    "7z", "rar", "cab", "iso", "img", "dmg", "deb", "rpm", "apk", "jar",
    "war", "ear", "epub", "cbz", "cbr", "msi", "pkg", "sit", "sitx", "ace",
    "arj", "lzh", "zoo", "arc", "pak", "wad",
}
FONT_EXTENSIONS = {"ttf", "otf", "woff", "woff2", "eot", "fon", "bdf", "pcf", "pfa", "pfb"}
MODEL3D_EXTENSIONS = {
    "stl", "obj", "ply", "gltf", "glb", "fbx", "dae", "3ds", "blend", "max",
    "ma", "mb", "x3d", "wrl", "step", "stp", "iges", "igs", "dwg", "dxf",
    "skp", "usdz", "usd", "usda", "off", "3mf", "amf",
}
DATABASE_EXTENSIONS = {"db", "sqlite", "sqlite3", "mdb", "accdb", "sqlitedb", "parquet", "avro", "orc", "feather", "arrow"}
ENCODING_EXTENSIONS = {"b64", "base64", "hex", "uu", "uue", "bin", "dat", "raw", "dump"}

CATEGORIES: dict[str, set[str]] = {
    "text": TEXT_EXTENSIONS,
    "markup": MARKUP_EXTENSIONS,
    "data": DATA_EXTENSIONS,
    "document": DOCUMENT_EXTENSIONS,
    "spreadsheet": SPREADSHEET_EXTENSIONS,
    "presentation": PRESENTATION_EXTENSIONS,
    "image": IMAGE_EXTENSIONS,
    "archive": ARCHIVE_EXTENSIONS,
    "font": FONT_EXTENSIONS,
    "model3d": MODEL3D_EXTENSIONS,
    "database": DATABASE_EXTENSIONS,
    "encoding": ENCODING_EXTENSIONS,
}

# Compound extensions that must be treated as one format.
COMPOUND_EXTENSIONS = ("tar.gz", "tar.bz2", "tar.xz", "tar.zst", "tar.lzma")

ALIASES = {
    "htm": "html", "markdown": "md", "text": "txt", "yml": "yaml",
    "jpeg": "jpg", "jfif": "jpg", "tiff": "tif", "ndjson": "jsonl",
    "gzip": "gz", "bzip2": "bz2", "tgz": "tar.gz",
}


def normalize_extension(name_or_ext: str) -> str:
    """Return the canonical extension for a filename or bare extension."""
    value = str(name_or_ext).strip().lower().lstrip(".")
    for compound in COMPOUND_EXTENSIONS:
        if value == compound or value.endswith("." + compound):
            return compound
    if "." in value:  # a filename
        value = value.rsplit(".", 1)[-1]
    return ALIASES.get(value, value)


def extension_of(path: str | Path) -> str:
    return normalize_extension(Path(path).name)


def is_blocked(ext: str, mime_type: str | None = None) -> bool:
    """Audio and video are rejected as both source and target."""
    ext = normalize_extension(ext)
    if ext in BLOCKED_EXTENSIONS:
        return True
    if mime_type and (mime_type.startswith("audio/") or mime_type.startswith("video/")):
        return True
    return False


def category_of(ext: str) -> str:
    ext = normalize_extension(ext)
    if ext in BLOCKED_EXTENSIONS:
        return "blocked"
    for category, extensions in CATEGORIES.items():
        if ext in extensions:
            return category
    return "binary"  # unknown file: still accepted, generic fallback applies


def mime_of(ext: str) -> str:
    ext = normalize_extension(ext)
    if ext in COMPOUND_EXTENSIONS:
        return "application/x-tar"
    guessed, _ = mimetypes.guess_type(f"file.{ext}")
    return guessed or "application/octet-stream"


def all_known_extensions() -> list[str]:
    known: set[str] = set()
    for extensions in CATEGORIES.values():
        known |= extensions
    return sorted(known - BLOCKED_EXTENSIONS)
