"""Command line interface.

    python -m converter_engine serve [--host 0.0.0.0] [--port 8080]
    python -m converter_engine convert INPUT OUTPUT
    python -m converter_engine convert INPUT --to pdf [-o OUTPUT]
    python -m converter_engine merge A.pdf B.pdf [-o merged.pdf]
    python -m converter_engine split INPUT.pdf [--mode all|every|ranges|extract]
                               [--ranges 1-3,5] [--every N] [-o OUTDIR]
    python -m converter_engine formats
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import pdftools
from .converters import ConversionError, convert_file
from .formats import all_known_extensions, extension_of, normalize_extension
from .server import serve


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="converter-engine")
    sub = parser.add_subparsers(dest="command", required=True)

    serve_parser = sub.add_parser("serve", help="run the HTTP API (6 engines x 5 workers)")
    serve_parser.add_argument("--host", default="0.0.0.0")
    serve_parser.add_argument("--port", type=int, default=8080)

    convert_parser = sub.add_parser("convert", help="convert one file")
    convert_parser.add_argument("input")
    convert_parser.add_argument("output", nargs="?")
    convert_parser.add_argument("--to", help="target format, e.g. pdf")
    convert_parser.add_argument("-o", "--output-file")

    merge_parser = sub.add_parser("merge", help="merge PDFs in order")
    merge_parser.add_argument("inputs", nargs="+")
    merge_parser.add_argument("-o", "--output-file", default="merged.pdf")
    merge_parser.add_argument("--password", default="")

    split_parser = sub.add_parser("split", help="split a PDF into parts")
    split_parser.add_argument("input")
    split_parser.add_argument("--mode", default="all",
                              choices=["all", "every", "ranges", "extract"])
    split_parser.add_argument("--ranges", default="")
    split_parser.add_argument("--every", type=int, default=1)
    split_parser.add_argument("-o", "--output-dir", default=".")
    split_parser.add_argument("--password", default="")

    sub.add_parser("formats", help="list known formats")

    args = parser.parse_args(argv)
    try:
        if args.command == "serve":
            serve(args.host, args.port)
            return 0
        if args.command == "merge":
            result = pdftools.merge_pdfs(
                [Path(name) for name in args.inputs],
                Path(args.output_file), args.password)
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        if args.command == "split":
            parts, result = pdftools.split_pdf(
                Path(args.input), Path(args.output_dir), mode=args.mode,
                ranges=args.ranges, every=args.every,
                password=args.password)
            result["parts_files"] = [str(part) for part in parts]
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        if args.command == "formats":
            print(json.dumps(all_known_extensions(), indent=2))
            return 0
        source = Path(args.input)
        output = args.output_file or args.output
        target = normalize_extension(args.to) if args.to else ""
        if output and not target:
            target = extension_of(output)
        if not target:
            parser.error("give an output filename or --to FORMAT")
        if not output:
            output = str(source.with_suffix("")) + "." + target
        result = convert_file(source, output, target)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except ConversionError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
