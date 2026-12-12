"""Admission control for the public HTTP API.

The engine is meant to sit behind a separate UI, but its API port is
reachable from the internet, so three independent brakes protect the
box it shares with other services:

- an API key (``API_KEY``, or several comma-separated ``API_KEYS``
  for rotation) required on every conversion/job/stats request.
  ``PUBLIC_API_KEYS`` holds scoped keys for a public web UI: a key
  shipped in browser JavaScript is visible to everyone, so it may
  only run conversions and PDF tools -- never read stats or other
  people's jobs -- and stays bound by the rate limits below;
- a per-client-IP rate limit plus a per-IP concurrent-job cap, so one
  caller cannot monopolise the workers;
- a global in-flight (queued + running) cap, so overload answers ``429`` immediately instead
  of piling up unbounded work (and upload bytes) in memory.

All limits are environment-tunable and can be disabled with ``0``
for trusted local deployments.
"""

from __future__ import annotations

import hmac
import os
import threading
import time
from collections import deque


def configured_api_keys(environ: dict[str, str] | None = None) -> list[str]:
    env = os.environ if environ is None else environ
    keys = []
    single = (env.get("API_KEY") or "").strip()
    if single:
        keys.append(single)
    for key in (env.get("API_KEYS") or "").split(","):
        key = key.strip()
        if key and key not in keys:
            keys.append(key)
    return keys


def configured_public_api_keys(
        environ: dict[str, str] | None = None) -> list[str]:
    env = os.environ if environ is None else environ
    keys = []
    for key in (env.get("PUBLIC_API_KEYS") or "").split(","):
        key = key.strip()
        if key and key not in keys:
            keys.append(key)
    return keys


def api_key_valid(presented: str, keys: list[str]) -> bool:
    """Constant-time check; no configured keys means auth is off."""
    if not keys:
        return True
    if not presented:
        return False
    return any(hmac.compare_digest(presented, key) for key in keys)


def cors_origin_allowed(origin: str, allowed: list[str]) -> bool:
    """Exact origins, ``*``, or one-level wildcards like
    ``https://*.sbmedia.my.id`` (matches ``https://ui.sbmedia.my.id``
    but not the apex or deeper subdomains)."""
    if not origin:
        return False
    for pattern in allowed:
        pattern = pattern.strip()
        if not pattern:
            continue
        if pattern == "*" or pattern == origin:
            return True
        if "://*." in pattern:
            scheme, _, suffix = pattern.partition("://*.")
            prefix = f"{scheme}://"
            if origin.startswith(prefix) and origin.endswith("." + suffix):
                label = origin[len(prefix):-(len(suffix) + 1)]
                if label and "." not in label:
                    return True
    return False


class AdmissionControl:
    """Rate limit + per-IP concurrency + global queue cap.

    ``reserve`` is called before the upload body is read, so rejected
    requests never cost memory. A successful reservation is released
    either by the handler (request failed before a job existed) or by
    the job-finished event (normal path).
    """

    def __init__(self, rate_per_minute: int = 60,
                 max_concurrent_per_ip: int = 10,
                 max_inflight_jobs: int = 500) -> None:
        self.rate_per_minute = rate_per_minute
        self.max_concurrent_per_ip = max_concurrent_per_ip
        self.max_inflight_jobs = max_inflight_jobs
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}
        self._active: dict[str, int] = {}

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> "AdmissionControl":
        env = os.environ if environ is None else environ

        def _int(name: str, default: int) -> int:
            try:
                return int(env.get(name) or default)
            except ValueError:
                return default

        return cls(
            rate_per_minute=_int("RATE_LIMIT_PER_MINUTE", 60),
            max_concurrent_per_ip=_int("MAX_CONCURRENT_PER_IP", 10),
            max_inflight_jobs=_int("MAX_INFLIGHT_JOBS", 500),
        )

    def reserve(self, client_ip: str, inflight_jobs: int,
                now: float | None = None) -> tuple[bool, str, int]:
        """Try to admit one conversion. Returns (ok, reason, retry_after_s)."""
        now = time.time() if now is None else now
        with self._lock:
            if self.max_inflight_jobs and inflight_jobs >= self.max_inflight_jobs:
                return False, "conversion queue is full, try again shortly", 30
            if self.max_concurrent_per_ip and \
                    self._active.get(client_ip, 0) >= self.max_concurrent_per_ip:
                return False, ("too many concurrent conversions from "
                               "this client"), 10
            if self.rate_per_minute:
                hits = self._hits.setdefault(client_ip, deque())
                cutoff = now - 60
                while hits and hits[0] <= cutoff:
                    hits.popleft()
                if len(hits) >= self.rate_per_minute:
                    retry = max(1, int(hits[0] + 60 - now) + 1)
                    return False, "rate limit exceeded", retry
                hits.append(now)
            self._active[client_ip] = self._active.get(client_ip, 0) + 1
            return True, "", 0

    def release(self, client_ip: str) -> None:
        with self._lock:
            active = self._active.get(client_ip, 0)
            if active <= 1:
                self._active.pop(client_ip, None)
            else:
                self._active[client_ip] = active - 1

    def status(self) -> dict:
        return {
            "rate_limit_per_minute": self.rate_per_minute or None,
            "max_concurrent_per_ip": self.max_concurrent_per_ip or None,
            "max_inflight_jobs": self.max_inflight_jobs or None,
        }
