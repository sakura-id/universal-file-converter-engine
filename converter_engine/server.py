"""HTTP API for the converter engine (standard library only).

Endpoints
---------
GET  /health                 service + topology summary
GET  /stats                  live state of all 6 engines and 30 workers
GET  /formats                known formats, categories, blocked audio/video
POST /convert                synchronous: upload, wait (queued if busy),
                             download the converted file in the response
POST /jobs                   asynchronous: upload, get a job id immediately
GET  /jobs/{id}              job status incl. queue position/engine/worker
GET  /jobs/{id}/download     converted file once the job is done
POST /pdf/merge              merge 2+ PDFs (multipart, repeated 'files')
POST /pdf/split              split a PDF: mode=all|every|ranges|extract,
                             ranges='1-3,5,7-', every=N -> zip (or one PDF)
POST /pdf/rotate             rotate pages (degrees=90|180|270, pages=spec)
POST /pdf/remove-pages       delete pages (pages='2,5-7')
POST /pdf/info               page count + metadata for a split picker
POST /uploads                stage one file first (multipart 'file');
                             returns an upload_id the calls above accept
                             as upload_id / upload_ids instead of file
                             bytes, so uploading and converting are two
                             separate steps like mainstream converters
GET  /uploads/{id}           staged-upload metadata
DELETE /uploads/{id}         discard a staged upload

Uploads are accepted either as multipart/form-data (fields: ``file`` and
``to``) or as a raw body with query parameters
(``POST /convert?filename=report.docx&to=pdf``).

When all 600 job slots (6 engines x 5 workers x 20) are busy, further requests wait in
the FIFO queue automatically -- for /convert the HTTP request simply takes
longer, for /jobs the job reports status "queued" with its position.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import queue
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from . import pdftools
from .converters import ConversionError
from .engine import EnginePool, Job
from .forgebase import ForgeBaseClient
from .limits import (
    AdmissionControl,
    api_key_valid,
    configured_api_keys,
    configured_public_api_keys,
    cors_origin_allowed,
)
from .formats import (
    AUDIO_EXTENSIONS,
    CATEGORIES,
    VIDEO_EXTENSIONS,
    all_known_extensions,
    is_blocked,
    mime_of,
    normalize_extension,
)

DATA_DIR = Path(os.environ.get("DATA_DIR", "data"))
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_MB", "100")) * 1024 * 1024
# API keys: API_KEY and/or comma-separated API_KEYS (rotation). When
# none is configured auth is off (trusted local use only) -- a public
# deployment must set one. Keys are server secrets, never in the repo.
API_KEYS = configured_api_keys()
# Scoped keys for the public web UI (visible in browser JS by design):
# conversions + PDF tools only, never stats or job reads.
PUBLIC_API_KEYS = configured_public_api_keys()
# The converter UI is a separate web app calling this engine via API,
# so CORS is configurable: comma-separated exact origins, one-level
# wildcards (https://*.sbmedia.my.id), or * for fully public.
CORS_ALLOW_ORIGIN = os.environ.get("CORS_ALLOW_ORIGIN", "*")
JOB_TTL_HOURS = float(os.environ.get("JOB_TTL_HOURS", "24"))


class ConverterService:
    """Owns the asyncio loop + EnginePool behind the HTTP server."""

    def __init__(self, data_dir: Path = DATA_DIR) -> None:
        self.data_dir = Path(data_dir)
        self.jobs_dir = self.data_dir / "jobs"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.uploads_dir = self.data_dir / "uploads"
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        workers = int(os.environ.get("WORKERS_PER_ENGINE", "5"))
        jobs_per_worker = int(os.environ.get("JOBS_PER_WORKER", "20"))
        jobs_per_engine_env = os.environ.get("JOBS_PER_ENGINE")
        # ForgeBase sync (conversion_jobs rows + result files). Disabled
        # unless FORGEBASE_SERVICE_KEY is set; failures never fail a
        # conversion, they only log. Events are processed in order on
        # one background thread so queued -> running -> done rows land
        # in sequence without slowing the conversion itself.
        self.forgebase = ForgeBaseClient()
        self.admission = AdmissionControl.from_env()
        self._forgebase_queue: queue.Queue = queue.Queue()
        if self.forgebase.enabled:
            threading.Thread(target=self._forgebase_sync_loop,
                             name="forgebase-sync", daemon=True).start()
        self.pool = EnginePool(
            engine_count=int(os.environ.get("ENGINE_COUNT", "6")),
            workers_per_engine=workers,
            jobs_per_engine=(int(jobs_per_engine_env)
                             if jobs_per_engine_env else None),
            jobs_per_worker=jobs_per_worker,
            event_hook=self._on_job_event,
        )
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()
        asyncio.run_coroutine_threadsafe(self.pool.start(), self.loop).result(30)

    def _on_job_event(self, job) -> None:
        if job.status in ("done", "failed") and job.client_ip:
            self.admission.release(job.client_ip)
        if not self.forgebase.enabled:
            return
        # Snapshot now: the live job keeps mutating, and the sync
        # thread must record the state this event actually represents.
        self.forgebase.ensure_row_id(job.id)
        snapshot = dataclasses.replace(job)
        position = self.pool.queue_position(job)
        self._forgebase_queue.put((snapshot, position))

    def _forgebase_sync_loop(self) -> None:
        while True:
            job, position = self._forgebase_queue.get()
            try:
                if job.status == "done":
                    meta = self.forgebase.upload_result(job)
                    if meta:
                        job.result = {**(job.result or {}),
                                      "forgebase": meta}
                        live = self.pool.get_job(job.id)
                        if live is not None and live.result is not None:
                            live.result["forgebase"] = meta
                self.forgebase.record_job(job, queue_position=position)
            except Exception as exc:  # sync must never kill the loop
                print(f"[forgebase] sync error: {exc}", flush=True)
            finally:
                self._forgebase_queue.task_done()

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def _cleanup_old_jobs(self) -> None:
        import shutil
        import time

        cutoff = time.time() - JOB_TTL_HOURS * 3600
        for job_id in self.pool.prune_finished(cutoff):
            self.forgebase.forget(job_id)
        for base in (self.jobs_dir, self.uploads_dir):
            try:
                for entry in base.iterdir():
                    if entry.is_dir() and entry.stat().st_mtime < cutoff:
                        shutil.rmtree(entry, ignore_errors=True)
            except OSError:
                pass

    # -- staged uploads ---------------------------------------------------
    # Mainstream converters upload first, convert second: the browser
    # shows real upload progress, then the convert request itself is a
    # tiny form naming the upload_id, so converting never waits on the
    # file transfer again. Staged files live under DATA_DIR/uploads
    # and are pruned with the same TTL as job results.
    def store_upload(self, filename: str, content: bytes) -> dict:
        import time as _time

        self._cleanup_old_jobs()
        upload_id = uuid.uuid4().hex
        safe_name = Path(filename).name or "upload"
        upload_dir = self.uploads_dir / upload_id
        upload_dir.mkdir(parents=True, exist_ok=True)
        (upload_dir / safe_name).write_bytes(content)
        meta = {
            "upload_id": upload_id,
            "filename": safe_name,
            "size": len(content),
            "extension": normalize_extension(safe_name) or None,
            "uploaded_at": _time.time(),
            "expires_in_hours": JOB_TTL_HOURS,
        }
        (upload_dir / "meta.json").write_text(
            json.dumps(meta), encoding="utf-8")
        return meta

    def load_upload(self, upload_id: str) -> tuple[dict, Path]:
        if not re.fullmatch(r"[0-9a-f]{32}", upload_id or ""):
            raise ConversionError("invalid upload_id")
        upload_dir = self.uploads_dir / upload_id
        meta_file = upload_dir / "meta.json"
        if not meta_file.is_file():
            raise ConversionError(
                "upload not found or expired; please upload the file again")
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        path = upload_dir / Path(meta["filename"]).name
        if not path.is_file():
            raise ConversionError(
                "upload not found or expired; please upload the file again")
        return meta, path

    def delete_upload(self, upload_id: str) -> bool:
        import shutil

        if not re.fullmatch(r"[0-9a-f]{32}", upload_id or ""):
            return False
        upload_dir = self.uploads_dir / upload_id
        if not upload_dir.is_dir():
            return False
        shutil.rmtree(upload_dir, ignore_errors=True)
        return True

    def submit(self, filename: str, content: bytes, target_ext: str, wait: bool,
               client_ip: str = ""):
        self._cleanup_old_jobs()
        safe_name = Path(filename).name or "upload"
        job_dir = self.jobs_dir / uuid.uuid4().hex[:16]
        job_dir.mkdir(parents=True, exist_ok=True)
        source = job_dir / safe_name
        source.write_bytes(content)
        stem = safe_name
        for compound in (".tar.gz", ".tar.bz2", ".tar.xz"):
            if stem.lower().endswith(compound):
                stem = stem[: -len(compound)]
                break
        else:
            stem = Path(safe_name).stem or "converted"
        destination = job_dir / f"{stem}.{target_ext}"
        coroutine = (
            self.pool.submit_and_wait(source, destination, target_ext,
                                      safe_name, client_ip=client_ip)
            if wait
            else self.pool.submit(source, destination, target_ext,
                                  safe_name, client_ip=client_ip)
        )
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result()

    # -- PDF tools (merge/split/...) -------------------------------------
    # Synchronous page surgery on finished PDFs, iLovePDF-style. They
    # run in the HTTP handler thread under the same admission slot as
    # a conversion, and are mirrored to ForgeBase as jobs with
    # engine="pdf-tools" so history/downloads work the same way.
    pdf_active = 0

    def _record_pdf_job(self, job) -> None:
        if self.forgebase.enabled:
            self.forgebase.ensure_row_id(job.id)
            self._forgebase_queue.put((dataclasses.replace(job), None))

    def pdf_tool(self, endpoint: str, uploads: list, fields: dict):
        """Run one /pdf/* operation.

        ``uploads`` is [(field, filename, bytes)] in upload order.
        Returns ("file", job, path, download_name, ext) or
        ("json", info_dict, None, None, None) for /pdf/info.
        """
        import time as _time

        self._cleanup_old_jobs()
        pdf_uploads = [(name, content) for field, name, content in uploads
                       if field in ("files", "file")] or \
                      [(name, content) for _f, name, content in uploads]
        if not pdf_uploads:
            raise ConversionError(
                "multipart file field 'files' (merge) or 'file' is required")
        job_dir = self.jobs_dir / uuid.uuid4().hex[:16]
        inputs_dir = job_dir / "inputs"
        inputs_dir.mkdir(parents=True, exist_ok=True)
        inputs: list[Path] = []
        used: set[str] = set()
        for filename, content in pdf_uploads:
            safe = Path(filename).name or "document.pdf"
            if not safe.lower().endswith(".pdf"):
                safe += ".pdf"
            unique, n = safe, 2
            while unique in used:
                unique = f"{Path(safe).stem}-{n}.pdf"
                n += 1
            used.add(unique)
            target = inputs_dir / unique
            target.write_bytes(content)
            inputs.append(target)
        password = fields.get("password", "")

        if endpoint == "/pdf/info":
            return ("json", pdftools.pdf_info(inputs[0], password),
                    None, None, None)

        def output_name(default: str, ext: str) -> str:
            wanted = Path(fields.get("name") or fields.get("output")
                          or default).name
            if not wanted.lower().endswith("." + ext):
                wanted = f"{Path(wanted).stem or Path(default).stem}.{ext}"
            return wanted

        stem = inputs[0].stem or "document"
        if endpoint == "/pdf/merge":
            if fields.get("order") == "name":
                inputs.sort(key=lambda path: path.name.lower())
            download = output_name("merged.pdf", "pdf")
            target_ext = "pdf"
        elif endpoint == "/pdf/split":
            mode = (fields.get("mode") or "all").strip().lower()
            download = output_name(
                f"{stem}-extract.pdf" if mode == "extract"
                else f"{stem}-split.zip",
                "pdf" if mode == "extract" else "zip")
            target_ext = download.rsplit(".", 1)[-1]
        elif endpoint == "/pdf/rotate":
            download = output_name(f"{stem}-rotated.pdf", "pdf")
            target_ext = "pdf"
        elif endpoint == "/pdf/remove-pages":
            download = output_name(f"{stem}-trimmed.pdf", "pdf")
            target_ext = "pdf"
        else:  # pragma: no cover - handler restricts paths
            raise ConversionError(f"unknown PDF tool {endpoint}")

        job = Job(
            id=uuid.uuid4().hex[:16],
            source_path=inputs[0],
            target_path=job_dir / download,
            target_ext=target_ext,
            original_name=inputs[0].name,
            status="running",
            engine="pdf-tools",
            worker="pdf-tools",
            started_at=_time.time(),
        )
        self._record_pdf_job(job)
        self.pdf_active += 1
        try:
            if endpoint == "/pdf/merge":
                info = pdftools.merge_pdfs(inputs, job.target_path, password)
            elif endpoint == "/pdf/split":
                try:
                    every = int(fields.get("every") or 1)
                except ValueError:
                    raise ConversionError("'every' must be a number")
                parts, info = pdftools.split_pdf(
                    inputs[0], job_dir / "parts",
                    mode=fields.get("mode") or "all",
                    ranges=fields.get("ranges") or fields.get("pages") or "",
                    every=every, password=password)
                if len(parts) == 1:
                    # One part (extract, single range): hand back the
                    # PDF itself instead of a one-file zip.
                    if target_ext == "zip":
                        download = output_name(parts[0].name, "pdf")
                        job.target_ext = target_ext = "pdf"
                        job.target_path = job_dir / download
                    parts[0].replace(job.target_path)
                else:
                    pdftools.zip_files(parts, job.target_path)
                info["parts_files"] = [part.name for part in parts]
            elif endpoint == "/pdf/rotate":
                try:
                    degrees = int(fields.get("degrees") or 90)
                except ValueError:
                    raise ConversionError("'degrees' must be 90, 180 or 270")
                info = pdftools.rotate_pdf(
                    inputs[0], job.target_path, degrees,
                    pages=fields.get("pages") or "", password=password)
            else:  # /pdf/remove-pages
                info = pdftools.remove_pages(
                    inputs[0], job.target_path,
                    pages=fields.get("pages") or fields.get("ranges") or "",
                    password=password)
        except ConversionError as exc:
            job.status = "failed"
            job.error = str(exc)
            job.finished_at = _time.time()
            self._record_pdf_job(job)
            raise
        finally:
            self.pdf_active -= 1
        job.status = "done"
        job.finished_at = _time.time()
        job.result = {**info, "output": download,
                      "size": job.target_path.stat().st_size}
        self._record_pdf_job(job)
        return ("file", job, job.target_path, download, target_ext)

    def job_dict(self, job) -> dict:
        payload = job.to_dict(queue_position=self.pool.queue_position(job))
        if self.forgebase.enabled:
            payload["forgebase_job_id"] = self.forgebase.row_id(job.id)
        return payload


def _parse_multipart_multi(body: bytes, content_type: str):
    """Multipart parse keeping repeated file fields, in upload order.

    Returns (fields, [(field, filename, bytes), ...]). Merge uploads
    send several parts all named 'files'; a dict would keep only one.
    """
    match = re.search(r"boundary=([^;]+)", content_type)
    if not match:
        raise ConversionError("multipart/form-data without boundary")
    boundary = match.group(1).strip().strip('"').encode()
    fields: dict[str, str] = {}
    files: list[tuple[str, str, bytes]] = []
    for part in body.split(b"--" + boundary):
        if not part or part in (b"--", b"--\r\n", b"\r\n"):
            continue
        part = part.removeprefix(b"\r\n").removesuffix(b"\r\n").removesuffix(b"--")
        header, _, payload = part.partition(b"\r\n\r\n")
        if not _:
            continue
        disposition = header.decode("utf-8", errors="replace")
        name_match = re.search(r'name="([^"]+)"', disposition)
        if not name_match:
            continue
        name = name_match.group(1)
        filename_match = re.search(r'filename="([^"]*)"', disposition)
        if filename_match and filename_match.group(1):
            files.append((name, filename_match.group(1), payload))
        else:
            fields[name] = payload.decode("utf-8", errors="replace")
    return fields, files


def _parse_multipart(body: bytes, content_type: str) -> tuple[dict[str, str], dict[str, tuple[str, bytes]]]:
    fields, uploads = _parse_multipart_multi(body, content_type)
    return fields, {field: (name, content)
                    for field, name, content in uploads}


class _PdfToolDone(Exception):
    """Internal control flow: a /pdf/* tool finished inside do_POST."""


def make_handler(service: ConverterService):
    class Handler(BaseHTTPRequestHandler):
        server_version = "UniversalFileConverter/1.0"

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            print(f"{self.address_string()} - {format % args}")

        # -- helpers -------------------------------------------------------
        def _cors_headers(self) -> None:
            origin = self.headers.get("Origin", "")
            allowed = [o.strip() for o in CORS_ALLOW_ORIGIN.split(",")]
            if "*" in allowed:
                self.send_header("Access-Control-Allow-Origin", "*")
            elif cors_origin_allowed(origin, allowed):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers",
                             "Content-Type, X-API-Key, Authorization")
            self.send_header("Access-Control-Expose-Headers",
                             "Content-Disposition, X-Forgebase-Job-Id")

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self._cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _send_json(self, payload: dict, status: int = 200,
                       headers: dict | None = None) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(status)
            self._cors_headers()
            for name, value in (headers or {}).items():
                self.send_header(name, str(value))
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_file(self, path: Path, download_name: str, ext: str,
                       job=None) -> None:
            data = path.read_bytes()
            self.send_response(200)
            self._cors_headers()
            if job is not None and service.forgebase.enabled:
                row_id = service.forgebase.row_id(job.id)
                if row_id:
                    self.send_header("X-Forgebase-Job-Id", row_id)
            self.send_header("Content-Type", mime_of(ext))
            self.send_header(
                "Content-Disposition",
                f"attachment; filename*=UTF-8''{quote(download_name)}",
            )
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _authorized(self, public_ok: bool = False) -> bool:
            presented = self.headers.get("X-API-Key", "")
            if not presented:
                auth = self.headers.get("Authorization", "")
                if auth.lower().startswith("bearer "):
                    presented = auth[7:].strip()
            if not API_KEYS and not PUBLIC_API_KEYS:
                return True  # auth off: trusted local deployment
            if API_KEYS and api_key_valid(presented, API_KEYS):
                return True
            return public_ok and bool(PUBLIC_API_KEYS) and \
                api_key_valid(presented, PUBLIC_API_KEYS)

        def _client_ip(self) -> str:
            # Behind Cloudflare Tunnel the real client is in
            # CF-Connecting-IP; X-Forwarded-For is the generic proxy
            # header. Direct (non-proxied) callers could spoof these,
            # which only lets them rotate their own rate-limit bucket.
            for header in ("CF-Connecting-IP", "X-Forwarded-For"):
                value = self.headers.get(header, "").split(",")[0].strip()
                if value:
                    return value
            return self.client_address[0]

        # -- routes --------------------------------------------------------
        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            if path in ("/", "/health"):
                stats = service.pool.stats()
                self._send_json({
                    "service": "universal-file-converter-engine",
                    "status": "ok",
                    "engines": stats["engines"],
                    "workers_per_engine": stats["workers_per_engine"],
                    "jobs_per_engine": stats["jobs_per_engine"],
                    "jobs_per_worker": stats["jobs_per_worker"],
                    "total_concurrency": stats["total_concurrency"],
                    "active": stats["active"],
                    "queued": stats["queued"],
                    "audio_video_supported": False,
                    "pdf_tools": ["merge", "split", "extract", "rotate",
                                  "remove-pages", "info"],
                    "staged_uploads": True,
                    "auth_required": bool(API_KEYS),
                    "limits": service.admission.status(),
                    "forgebase": service.forgebase.status(),
                })
            elif path == "/stats":
                if not self._authorized():
                    self._send_json({"error": "invalid or missing X-API-Key"}, 401)
                    return
                self._send_json(service.pool.stats())
            elif path == "/formats":
                self._send_json({
                    "any_source_any_target": True,
                    "note": ("The user freely chooses source -> target; the engine "
                             "does not restrict pairs. The lists below are only "
                             "formats with semantic converters, not an allow-list. "
                             "Only audio/video are refused."),
                    "known_extensions": all_known_extensions(),
                    "categories": {k: sorted(v) for k, v in CATEGORIES.items()},
                    "blocked_audio": sorted(AUDIO_EXTENSIONS),
                    "blocked_video": sorted(VIDEO_EXTENSIONS),
                    "unknown_formats": "accepted via generic fallback converters",
                })
            elif match := re.fullmatch(r"/uploads/([0-9a-f]{32})", path):
                if not self._authorized(public_ok=True):
                    self._send_json({"error": "invalid or missing X-API-Key"}, 401)
                    return
                try:
                    meta, _path = service.load_upload(match.group(1))
                except ConversionError as exc:
                    self._send_json({"error": str(exc)}, 404)
                    return
                self._send_json(meta)
            elif match := re.fullmatch(r"/jobs/([0-9a-f]+)(/download)?", path):
                if not self._authorized():
                    self._send_json({"error": "invalid or missing X-API-Key"}, 401)
                    return
                job = service.pool.get_job(match.group(1))
                if job is None:
                    self._send_json({"error": "job not found"}, 404)
                elif match.group(2):
                    if job.status != "done" or not job.target_path.exists():
                        self._send_json(
                            {"error": f"job is {job.status}", "job": service.job_dict(job)},
                            409,
                        )
                    else:
                        self._send_file(job.target_path, job.target_path.name,
                                        job.target_ext, job=job)
                else:
                    self._send_json(service.job_dict(job))
            else:
                self._send_json({"error": "not found"}, 404)

        def do_DELETE(self) -> None:
            path = urlparse(self.path).path.rstrip("/") or "/"
            match = re.fullmatch(r"/uploads/([0-9a-f]{32})", path)
            if not match:
                self._send_json({"error": "not found"}, 404)
                return
            if not self._authorized(public_ok=True):
                self._send_json({"error": "invalid or missing X-API-Key"}, 401)
                return
            if service.delete_upload(match.group(1)):
                self._send_json({"deleted": True})
            else:
                self._send_json({"error": "upload not found"}, 404)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            if path not in ("/convert", "/jobs", "/uploads", "/pdf/merge",
                            "/pdf/split", "/pdf/rotate",
                            "/pdf/remove-pages", "/pdf/info"):
                self._send_json({"error": "not found"}, 404)
                return
            if not self._authorized(public_ok=(path != "/jobs")):
                self._send_json({"error": "invalid or missing X-API-Key"}, 401)
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                self._send_json({"error": "empty request body"}, 400)
                return
            if length > MAX_UPLOAD_BYTES:
                self._send_json(
                    {"error": f"file exceeds {MAX_UPLOAD_BYTES // (1024 * 1024)} MB limit"},
                    413,
                )
                return
            # Admission before the body is read: rejected requests
            # never cost memory. The slot is released by the
            # job-finished event, or below if no job was created.
            client_ip = self._client_ip()
            stats = service.pool.stats()
            admitted, reason, retry_after = service.admission.reserve(
                client_ip,
                inflight_jobs=stats["queued"] + stats["active"]
                + service.pdf_active)
            if not admitted:
                self._send_json({"error": reason}, 429,
                                headers={"Retry-After": retry_after})
                return
            job_created = False
            pdf_result = None
            upload_result = None
            try:
                body = self.rfile.read(length)
                query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                content_type = self.headers.get("Content-Type", "")
                if path == "/uploads":
                    if not content_type.startswith("multipart/form-data"):
                        raise ConversionError(
                            "uploads need multipart/form-data with a 'file'")
                    _fields, uploads = _parse_multipart_multi(body, content_type)
                    if not uploads:
                        raise ConversionError("multipart field 'file' is required")
                    _field, filename, content = uploads[0]
                    upload_result = service.store_upload(filename, content)
                    raise _PdfToolDone
                if path.startswith("/pdf/"):
                    if not content_type.startswith("multipart/form-data"):
                        raise ConversionError(
                            "PDF tools need multipart/form-data")
                    fields, uploads = _parse_multipart_multi(body, content_type)
                    merged_fields = {**query, **fields}
                    staged = (merged_fields.get("upload_ids")
                              or merged_fields.get("upload_id") or "")
                    if staged:
                        # Files were uploaded first; this request only
                        # names them, no file bytes travel again.
                        uploads = []
                        for upload_id in staged.split(","):
                            meta, staged_path = service.load_upload(
                                upload_id.strip())
                            uploads.append(("files", meta["filename"],
                                            staged_path.read_bytes()))
                    pdf_result = service.pdf_tool(path, uploads, merged_fields)
                    # Synchronous tool: the admission slot is released
                    # by the finally below, like a pre-job failure.
                    raise _PdfToolDone
                if content_type.startswith("multipart/form-data"):
                    fields, files = _parse_multipart(body, content_type)
                    target = fields.get("to") or fields.get("target") or query.get("to", "")
                    if "file" in files:
                        filename, content = files["file"]
                    elif fields.get("upload_id") or query.get("upload_id"):
                        meta, staged_path = service.load_upload(
                            fields.get("upload_id") or query["upload_id"])
                        filename, content = meta["filename"], staged_path.read_bytes()
                    else:
                        raise ConversionError(
                            "multipart field 'file' or 'upload_id' is required")
                else:
                    filename = query.get("filename", "upload.bin")
                    content = body
                    target = query.get("to", "")
                target_ext = normalize_extension(target)
                if not target_ext:
                    raise ConversionError("target format is required (field/query 'to')")
                source_ext = normalize_extension(filename)
                if is_blocked(source_ext) or is_blocked(target_ext):
                    raise ConversionError(
                        "Audio/video files are not supported; this engine "
                        "converts files only, never audio or video"
                    )
                job = service.submit(filename, content, target_ext,
                                     wait=(path == "/convert"),
                                     client_ip=client_ip)
                job_created = True
            except _PdfToolDone:
                pass
            except ConversionError as exc:
                self._send_json({"error": str(exc)}, 400)
                return
            except Exception as exc:
                self._send_json({"error": f"{type(exc).__name__}: {exc}"}, 500)
                return
            finally:
                if not job_created:
                    service.admission.release(client_ip)

            if upload_result is not None:
                self._send_json(upload_result, 201)
            elif pdf_result is not None:
                kind, payload, result_path, download, ext = pdf_result
                if kind == "json":
                    self._send_json(payload)
                else:
                    self._send_file(result_path, download, ext, job=payload)
            elif path == "/jobs":
                self._send_json(service.job_dict(job), 202)
            elif job.status == "done":
                self._send_file(job.target_path, job.target_path.name,
                                        job.target_ext, job=job)
            else:
                self._send_json(
                    {"error": job.error or "conversion failed", "job": service.job_dict(job)},
                    422,
                )

    return Handler


def serve(host: str = "0.0.0.0", port: int = 8080) -> None:
    service = ConverterService()
    server = ThreadingHTTPServer((host, port), make_handler(service))
    stats = service.pool.stats()
    print(
        f"Universal File Converter listening on http://{host}:{port} "
        f"({stats['engines']} engines x {stats['workers_per_engine']} workers, "
        f"{stats['jobs_per_engine']} jobs/engine, "
        f"{stats['total_concurrency']} concurrent, overflow queues FIFO)"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
