"""ForgeBase sync tests against a fake ForgeBase HTTP server."""

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from converter_engine.engine import Job
from converter_engine.forgebase import ForgeBaseClient


class FakeForgeBase:
    """Records requests and answers like the real ForgeBase API."""

    def __init__(self):
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                outer.requests.append({
                    "method": self.command,
                    "path": self.path,
                    "apikey": self.headers.get("apikey"),
                    "content_type": self.headers.get("Content-Type"),
                    "body": body,
                })
                if self.path.startswith("/storage/v1/") and \
                        self.path.split("?")[0].endswith("/upload"):
                    payload = {"path": "row-1-hasil.txt", "size": 5,
                               "mime": "text/plain", "scan_status": "clean",
                               "expires_at": "2026-12-14T00:00:00Z"}
                    code = 201
                elif self.path.endswith("/signed-url"):
                    payload = {"signed_url": "/storage/v1/x?token=t&expires=1",
                               "expires_at": "2026-12-14T00:00:00Z"}
                    code = 201
                elif self.command == "PATCH":
                    payload = [{"id": "row-1"}]
                    code = 200
                else:
                    payload = [{"id": "row-1"}]
                    code = 201
                raw = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = _handle
            do_POST = _handle
            do_PATCH = _handle

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def stop(self):
        self.server.shutdown()


def make_job(tmp, status="queued"):
    source = Path(tmp) / "laporan.txt"
    target = Path(tmp) / "laporan.pdf"
    source.write_text("isi")
    target.write_bytes(b"%PDF-fake")
    job = Job(id="job123", source_path=source, target_path=target,
              target_ext="pdf", original_name="laporan.txt", status=status)
    return job


class ForgeBaseClientTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeForgeBase()
        self.tmp = tempfile.TemporaryDirectory()
        self.client = ForgeBaseClient({
            "FORGEBASE_SERVICE_KEY": "fbk_test",
            "FORGEBASE_URL": self.fake.url,
            "FORGEBASE_PUBLIC_URL": "https://forgebase.example",
        })

    def tearDown(self):
        self.fake.stop()
        self.tmp.cleanup()

    def test_disabled_without_service_key(self):
        client = ForgeBaseClient({})
        self.assertFalse(client.enabled)
        job = make_job(self.tmp.name)
        client.record_job(job)  # must be a silent no-op
        self.assertIsNone(client.upload_result(job))
        self.assertEqual(self.fake.requests, [])

    def test_job_lifecycle_insert_then_update(self):
        job = make_job(self.tmp.name, status="queued")
        self.client.record_job(job, queue_position=3)
        job.status = "running"
        job.engine = "engine-1"
        job.worker = "engine-1/worker-2"
        self.client.record_job(job)
        job.status = "done"
        job.result = {"strategy": "libreoffice"}
        self.client.record_job(job)

        methods = [r["method"] for r in self.fake.requests]
        self.assertEqual(methods, ["POST", "PATCH", "PATCH"])
        for req in self.fake.requests:
            self.assertEqual(req["apikey"], "fbk_test")
            self.assertTrue(req["path"].startswith(
                "/rest/v1/conversion_jobs"))
        first = json.loads(self.fake.requests[0]["body"])
        self.assertEqual(first["status"], "queued")
        self.assertEqual(first["queue_position"], 3)
        self.assertEqual(first["source_name"], "laporan.txt")
        self.assertEqual(first["source_ext"], "txt")
        self.assertEqual(first["target_ext"], "pdf")
        last = json.loads(self.fake.requests[-1]["body"])
        self.assertEqual(last["status"], "done")
        self.assertEqual(last["engine"], "engine-1")
        self.assertEqual(last["result"], {"strategy": "libreoffice"})
        # same row uuid across the whole lifecycle
        self.assertEqual(first["id"], last["id"])
        self.assertIn(f"id=eq.{first['id']}", self.fake.requests[1]["path"])
        self.assertIsNone(self.client.last_error)
        self.assertIsNotNone(self.client.last_ok_at)

    def test_upload_result_and_signed_url(self):
        job = make_job(self.tmp.name, status="done")
        meta = self.client.upload_result(job)
        self.assertIsNotNone(meta)
        self.assertEqual(meta["bucket"], "conversion_files")
        self.assertEqual(meta["path"], "row-1-hasil.txt")
        self.assertEqual(meta["scan_status"], "clean")
        self.assertTrue(meta["signed_url"].startswith(
            "https://forgebase.example/storage/v1/"))
        upload = self.fake.requests[0]
        self.assertIn("/storage/v1/universal-file-converter/buckets/"
                      "conversion_files/upload", upload["path"])
        self.assertIn("ttl_days=1", upload["path"])
        self.assertIn(b"%PDF-fake", upload["body"])

    def test_forgebase_failure_never_raises(self):
        client = ForgeBaseClient({
            "FORGEBASE_SERVICE_KEY": "fbk_test",
            "FORGEBASE_URL": "http://127.0.0.1:1",  # nothing listening
            "FORGEBASE_TIMEOUT_S": "2",
        })
        job = make_job(self.tmp.name, status="done")
        client.record_job(job)  # must not raise
        self.assertIsNotNone(client.last_error)
        self.assertIsNone(client.upload_result(job))

    def test_status_never_leaks_key(self):
        status = self.client.status()
        self.assertTrue(status["enabled"])
        self.assertNotIn("fbk_test", json.dumps(status))


if __name__ == "__main__":
    unittest.main()
