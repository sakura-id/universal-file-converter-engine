"""ForgeBase integration: job records + result files.

When ``FORGEBASE_SERVICE_KEY`` is set, every conversion job is mirrored
into the ForgeBase project (default ``universal-file-converter``):

- a row in the ``conversion_jobs`` table (queued -> running ->
  done/failed, with engine, worker, error and result), written through
  the PostgREST-compatible ``/rest/v1`` API with the service key;
- the converted file in the private ``conversion_files`` storage
  bucket, plus a signed download URL stored in the row's ``result``
  JSON so a separate UI can offer the download without the service key.

Design rules:

- The service key lives only in the server environment
  (``FORGEBASE_SERVICE_KEY``). It is never sent to browsers and never
  written to logs or job records.
- ForgeBase is an enhancement, not a single point of failure: if it is
  unreachable or rejects a write, the conversion itself still succeeds
  and the failure is only logged (and surfaced in ``/health``).
- With no service key configured the engine runs fully standalone,
  exactly as before.
- Only the standard library is used, like the rest of the engine.

Configuration (environment):

``FORGEBASE_SERVICE_KEY``  service key (``fbk_...``); enables the sync
``FORGEBASE_URL``          API base the engine calls
                           (default ``https://forgebase.sbmedia.my.id``;
                           on the same VM use the internal address)
``FORGEBASE_PUBLIC_URL``   public base used to build download URLs
                           (default: same as ``FORGEBASE_URL``)
``FORGEBASE_PROJECT_REF``  project ref (default ``universal-file-converter``)
``FORGEBASE_BUCKET``       result bucket (default ``conversion_files``)
``FORGEBASE_TABLE``        job table (default ``conversion_jobs``)
``FORGEBASE_TIMEOUT_S``    per-request timeout (default 15)
``FORGEBASE_RESULT_TTL_DAYS``  days result files live in the bucket
                           (default 1, matching the 24h local job TTL)
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_DEFAULT_URL = "https://forgebase.sbmedia.my.id"


def _iso(ts: float | None) -> str | None:
    if not ts:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.")
    return cleaned or "converted"


class ForgeBaseClient:
    """Mirror conversion jobs into ForgeBase (best-effort, never fatal)."""

    def __init__(self, environ: dict[str, str] | None = None) -> None:
        env = os.environ if environ is None else environ
        self.service_key = (env.get("FORGEBASE_SERVICE_KEY") or "").strip()
        self.base_url = (env.get("FORGEBASE_URL") or _DEFAULT_URL).rstrip("/")
        self.public_url = (
            env.get("FORGEBASE_PUBLIC_URL") or self.base_url
        ).rstrip("/")
        self.project_ref = env.get("FORGEBASE_PROJECT_REF") or "universal-file-converter"
        self.bucket = env.get("FORGEBASE_BUCKET") or "conversion_files"
        self.table = env.get("FORGEBASE_TABLE") or "conversion_jobs"
        try:
            self.timeout = float(env.get("FORGEBASE_TIMEOUT_S") or 15)
        except ValueError:
            self.timeout = 15.0
        try:
            self.result_ttl_days = max(
                1, int(env.get("FORGEBASE_RESULT_TTL_DAYS") or 1))
        except ValueError:
            self.result_ttl_days = 1
        # engine job id -> conversion_jobs row uuid (generated client-side
        # so insert/update never needs a read-back round trip)
        self._row_ids: dict[str, str] = {}
        self._inserted: set[str] = set()
        self._lock = threading.Lock()
        self.last_ok_at: float | None = None
        self.last_error: str | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.service_key)

    def status(self) -> dict[str, Any]:
        """Public-safe status for /health (never includes the key)."""
        return {
            "enabled": self.enabled,
            "project_ref": self.project_ref if self.enabled else None,
            "bucket": self.bucket if self.enabled else None,
            "table": self.table if self.enabled else None,
            "last_ok_at": _iso(self.last_ok_at),
            "last_error": self.last_error,
        }

    def row_id(self, job_id: str) -> str | None:
        with self._lock:
            return self._row_ids.get(job_id)

    def ensure_row_id(self, job_id: str) -> str:
        """Reserve the conversion_jobs row uuid for a job (no HTTP)."""
        with self._lock:
            return self._row_ids.setdefault(job_id, str(uuid.uuid4()))

    # -- HTTP plumbing ------------------------------------------------------
    def _request(self, method: str, path: str, body: bytes | None = None,
                 content_type: str = "application/json") -> Any:
        request = urllib.request.Request(
            self.base_url + path, data=body, method=method)
        request.add_header("apikey", self.service_key)
        request.add_header("Authorization", f"Bearer {self.service_key}")
        if body is not None:
            request.add_header("Content-Type", content_type)
        # The engine talks to ForgeBase directly; an egress proxy meant
        # for the public internet must not intercept (or break) this.
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=self.timeout) as response:
            raw = response.read()
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            return raw.decode("utf-8", errors="replace")

    def _note_ok(self) -> None:
        self.last_ok_at = time.time()
        self.last_error = None

    def _note_error(self, exc: Exception) -> None:
        detail = ""
        if isinstance(exc, urllib.error.HTTPError):
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                detail = ""
            self.last_error = f"HTTP {exc.code}: {detail}".strip()
        else:
            self.last_error = f"{type(exc).__name__}: {exc}"
        print(f"[forgebase] sync failed (conversion unaffected): "
              f"{self.last_error}", flush=True)

    # -- job lifecycle --------------------------------------------------------
    def _row_for(self, job: Any, row_id: str) -> dict[str, Any]:
        source_ext = Path(job.original_name).suffix.lower().lstrip(".")
        return {
            "id": row_id,
            "status": job.status,
            "source_name": job.original_name,
            "source_ext": source_ext or None,
            "target_ext": job.target_ext,
            "engine": job.engine,
            "worker": job.worker,
            "error": job.error,
            "result": job.result,
            "created_at": _iso(job.created_at),
            "started_at": _iso(job.started_at),
            "finished_at": _iso(job.finished_at),
        }

    def record_job(self, job: Any, queue_position: int | None = None) -> None:
        """Insert or update the conversion_jobs row for ``job``.

        Safe to call on every state change; failures are logged, never
        raised, so a ForgeBase outage cannot fail a conversion.
        """
        if not self.enabled:
            return
        try:
            row_id = self.ensure_row_id(job.id)
            with self._lock:
                first = job.id not in self._inserted
            row = self._row_for(job, row_id)
            if queue_position is not None:
                row["queue_position"] = queue_position
            if first:
                self._request("POST", f"/rest/v1/{self.table}",
                              json.dumps(row).encode())
                with self._lock:
                    self._inserted.add(job.id)
            else:
                updated = self._request(
                    "PATCH", f"/rest/v1/{self.table}?id=eq.{row_id}",
                    json.dumps(row).encode())
                if updated == []:  # row vanished: recreate it
                    self._request("POST", f"/rest/v1/{self.table}",
                                  json.dumps(row).encode())
            self._note_ok()
        except Exception as exc:  # best-effort by design
            self._note_error(exc)

    def upload_result(self, job: Any) -> dict[str, Any] | None:
        """Upload the converted file and return its download metadata.

        Returns ``None`` when disabled or on any failure; the caller
        stores the returned dict inside the job result either way.
        """
        if not self.enabled or job.status != "done":
            return None
        target = Path(job.target_path)
        if not target.is_file():
            return None
        try:
            row_id = self.ensure_row_id(job.id)
            filename = f"{row_id}-{_safe_filename(target.name)}"
            boundary = f"----forgebase{uuid.uuid4().hex}"
            mime = (mimetypes.guess_type(target.name)[0]
                    or "application/octet-stream")
            payload = (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="file"; '
                f'filename="{filename}"\r\n'
                f"Content-Type: {mime}\r\n\r\n"
            ).encode() + target.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
            uploaded = self._request(
                "POST",
                f"/storage/v1/{self.project_ref}/buckets/{self.bucket}/upload"
                f"?overwrite=true&ttl_days={self.result_ttl_days}",
                payload, f"multipart/form-data; boundary={boundary}")
            path = (uploaded or {}).get("path") or filename
            signed = self._request(
                "POST",
                f"/storage/v1/{self.project_ref}/buckets/{self.bucket}/signed-url",
                json.dumps({
                    "path": path,
                    "expires_in": min(self.result_ttl_days * 86400, 7 * 86400),
                }).encode())
            signed_path = (signed or {}).get("signed_url") or ""
            self._note_ok()
            return {
                "project_ref": self.project_ref,
                "bucket": self.bucket,
                "path": path,
                "size": (uploaded or {}).get("size"),
                "mime": (uploaded or {}).get("mime") or mime,
                "scan_status": (uploaded or {}).get("scan_status"),
                "expires_at": (uploaded or {}).get("expires_at"),
                "signed_url": (self.public_url + signed_path
                               if signed_path.startswith("/") else signed_path),
                "signed_url_expires_at": (signed or {}).get("expires_at"),
            }
        except Exception as exc:  # best-effort by design
            self._note_error(exc)
            return None

    def forget(self, job_id: str) -> None:
        with self._lock:
            self._row_ids.pop(job_id, None)
            self._inserted.discard(job_id)
