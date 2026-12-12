import asyncio
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from converter_engine.engine import EnginePool


class EngineTopologyTest(unittest.TestCase):
    def test_default_topology_is_6_engines_5_workers_20_jobs_per_worker(self):
        pool = EnginePool()
        stats = pool.stats()
        self.assertEqual(stats["engines"], 6)
        self.assertEqual(stats["workers_per_engine"], 5)
        self.assertEqual(stats["workers_total"], 30)
        self.assertEqual(stats["jobs_per_engine"], 100)
        self.assertEqual(stats["jobs_per_worker"], 20)
        self.assertEqual(stats["total_concurrency"], 600)
        for engine in stats["engine_details"]:
            self.assertEqual(engine["capacity"], 100)
            self.assertEqual(len(engine["workers"]), 5)


class QueueTest(unittest.IsolatedAsyncioTestCase):
    async def test_overflow_jobs_queue_and_all_finish(self):
        # Small pool with the same shape, so the test stays fast:
        # 2 engines x 2 workers x 2 jobs/worker = 8 concurrent.
        def slow_convert(source, destination, target_ext):
            time.sleep(0.25)
            Path(destination).write_text("done", encoding="utf-8")
            return {"strategy": "test"}

        pool = EnginePool(engine_count=2, workers_per_engine=2,
                          jobs_per_engine=4, convert_fn=slow_convert)
        await pool.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / "in.txt"
                source.write_text("x", encoding="utf-8")
                jobs = [
                    await pool.submit(source, Path(tmp) / f"out-{i}.txt", "txt")
                    for i in range(20)
                ]
                await asyncio.sleep(0.05)
                stats = pool.stats()
                self.assertLessEqual(stats["active"], 8)
                self.assertGreater(stats["queued"], 0)  # overflow waits
                await asyncio.gather(*(job._done.wait() for job in jobs))
                self.assertTrue(all(job.status == "done" for job in jobs))
                self.assertLessEqual(pool.max_active_observed, 8)
                self.assertTrue(all(job.engine and job.worker for job in jobs))
        finally:
            await pool.stop()

    async def test_full_size_pool_accepts_more_than_600_jobs(self):
        # Block every conversion until released: with a plain sleep the
        # first jobs finish while the 650 submits are still running on
        # a busy machine, the queue drains, and the queued assertion
        # flakes. The event makes the overflow deterministic.
        release = threading.Event()

        def fast_convert(source, destination, target_ext):
            release.wait(timeout=30)
            Path(destination).write_text("done", encoding="utf-8")
            return {"strategy": "test"}

        pool = EnginePool(convert_fn=fast_convert)  # 6 x 5 x 20 = 600 slots
        await pool.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / "in.txt"
                source.write_text("x", encoding="utf-8")
                jobs = [
                    await pool.submit(source, Path(tmp) / f"out-{i}.txt", "txt")
                    for i in range(650)
                ]
                await asyncio.sleep(0.05)
                stats = pool.stats()
                self.assertLessEqual(stats["active"], 600)
                self.assertGreaterEqual(stats["queued"], 1)
                release.set()
                await asyncio.gather(*(job._done.wait() for job in jobs))
                self.assertTrue(all(job.status == "done" for job in jobs))
        finally:
            release.set()
            await pool.stop()


if __name__ == "__main__":
    unittest.main()
