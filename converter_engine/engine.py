"""The conversion engine pool.

Topology (the required default):

    6 engines  x  5 workers per engine  x  20 concurrent jobs per worker
    = 100 concurrent jobs per engine
    = 600 concurrent jobs in total

Any job submitted beyond that capacity waits in a FIFO queue and is picked
up automatically by the next free worker slot -- callers never need to
retry.  Every job records which engine and worker handled it, and
``EnginePool.stats()`` exposes the live state of all 6 engines / 30 workers.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from .converters import ConversionError, convert_file

ENGINE_COUNT = 6
WORKERS_PER_ENGINE = 5
JOBS_PER_WORKER = 20
JOBS_PER_ENGINE = WORKERS_PER_ENGINE * JOBS_PER_WORKER  # 100
TOTAL_CONCURRENCY = ENGINE_COUNT * JOBS_PER_ENGINE  # 600


@dataclass
class Job:
    id: str
    source_path: Path
    target_path: Path
    target_ext: str
    original_name: str = ""
    client_ip: str = ""  # admission control only, never serialised
    status: str = "queued"  # queued | running | done | failed
    engine: str | None = None
    worker: str | None = None
    error: str | None = None
    result: dict[str, Any] | None = None
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    _done: asyncio.Event = field(default_factory=asyncio.Event, repr=False)

    def to_dict(self, queue_position: int | None = None) -> dict[str, Any]:
        return {
            "id": self.id,
            "status": self.status,
            "original_name": self.original_name,
            "target_ext": self.target_ext,
            "engine": self.engine,
            "worker": self.worker,
            "queue_position": queue_position,
            "error": self.error,
            "result": self.result,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


@dataclass
class Worker:
    name: str
    engine_name: str
    capacity: int = JOBS_PER_WORKER
    active: int = 0
    completed: int = 0
    failed: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "capacity": self.capacity,
            "active": self.active,
            "completed": self.completed,
            "failed": self.failed,
        }


@dataclass
class Engine:
    name: str
    workers: list[Worker]

    @property
    def capacity(self) -> int:
        return sum(w.capacity for w in self.workers)

    @property
    def active(self) -> int:
        return sum(w.active for w in self.workers)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "capacity": self.capacity,
            "active": self.active,
            "workers": [w.to_dict() for w in self.workers],
        }


ConvertFn = Callable[[Path, Path, str], dict[str, Any]]
# Called with the job on every state change (queued/running/done/failed).
# Must return quickly and never raise into the pool: observers such as
# the ForgeBase sync dispatch their real work to their own thread.
JobEventHook = Callable[[Job], None]


class EnginePool:
    """6 engines, 5 workers each, 20 concurrent jobs per worker
    (100 per engine, 600 total), FIFO queue for the overflow."""

    def __init__(
        self,
        engine_count: int = ENGINE_COUNT,
        workers_per_engine: int = WORKERS_PER_ENGINE,
        jobs_per_engine: int | None = None,
        jobs_per_worker: int = JOBS_PER_WORKER,
        convert_fn: ConvertFn = convert_file,
        event_hook: JobEventHook | None = None,
    ) -> None:
        if jobs_per_engine is None:
            jobs_per_engine = workers_per_engine * jobs_per_worker
        if jobs_per_engine % workers_per_engine:
            raise ValueError("jobs_per_engine must divide evenly over workers_per_engine")
        self.engine_count = engine_count
        self.workers_per_engine = workers_per_engine
        self.jobs_per_engine = jobs_per_engine
        self.jobs_per_worker = jobs_per_engine // workers_per_engine
        self.total_concurrency = engine_count * jobs_per_engine
        self._convert_fn = convert_fn
        self._event_hook = event_hook

        self.engines: list[Engine] = []
        for e in range(1, engine_count + 1):
            engine_name = f"engine-{e}"
            workers = [
                Worker(
                    name=f"{engine_name}/worker-{w}",
                    engine_name=engine_name,
                    capacity=self.jobs_per_worker,
                )
                for w in range(1, workers_per_engine + 1)
            ]
            self.engines.append(Engine(name=engine_name, workers=workers))

        self._queue: asyncio.Queue[Job] = asyncio.Queue()
        self._jobs: dict[str, Job] = {}
        self._slot_tasks: list[asyncio.Task] = []
        self._executor: ThreadPoolExecutor | None = None
        self._started = False
        self.max_active_observed = 0

    # -- lifecycle ---------------------------------------------------------
    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        # One thread per concurrent job slot; conversion itself is blocking
        # (file IO + external tools), so it must not block the event loop.
        self._executor = ThreadPoolExecutor(
            max_workers=self.total_concurrency, thread_name_prefix="converter"
        )
        for engine in self.engines:
            for worker in engine.workers:
                for _ in range(worker.capacity):
                    self._slot_tasks.append(
                        asyncio.create_task(self._slot_loop(engine, worker))
                    )

    async def stop(self) -> None:
        for task in self._slot_tasks:
            task.cancel()
        self._slot_tasks.clear()
        if self._executor:
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None
        self._started = False

    # -- submission --------------------------------------------------------
    async def submit(
        self,
        source_path: str | Path,
        target_path: str | Path,
        target_ext: str,
        original_name: str = "",
        client_ip: str = "",
    ) -> Job:
        """Enqueue a job.  Returns immediately; excess jobs simply queue."""
        if not self._started:
            await self.start()
        job = Job(
            id=uuid.uuid4().hex[:16],
            source_path=Path(source_path),
            target_path=Path(target_path),
            target_ext=target_ext.lower().lstrip("."),
            original_name=original_name or Path(source_path).name,
            client_ip=client_ip,
        )
        self._jobs[job.id] = job
        await self._queue.put(job)
        self._emit(job)
        return job

    def _emit(self, job: Job) -> None:
        if self._event_hook is None:
            return
        try:
            self._event_hook(job)
        except Exception:
            pass  # an observer must never break conversions

    async def submit_and_wait(self, *args: Any, **kwargs: Any) -> Job:
        job = await self.submit(*args, **kwargs)
        await job._done.wait()
        return job

    def get_job(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def prune_finished(self, cutoff: float) -> list[str]:
        """Drop finished job records older than cutoff; returns ids."""
        stale = [job.id for job in self._jobs.values()
                 if job.status in ("done", "failed")
                 and (job.finished_at or 0) < cutoff]
        for job_id in stale:
            self._jobs.pop(job_id, None)
        return stale

    def queue_position(self, job: Job) -> int | None:
        if job.status != "queued":
            return None
        queued = [j for j in self._jobs.values() if j.status == "queued"]
        queued.sort(key=lambda j: j.created_at)
        for index, candidate in enumerate(queued, start=1):
            if candidate.id == job.id:
                return index
        return None

    # -- workers -----------------------------------------------------------
    async def _slot_loop(self, engine: Engine, worker: Worker) -> None:
        while True:
            job = await self._queue.get()
            try:
                await self._run_job(engine, worker, job)
            finally:
                self._queue.task_done()

    async def _run_job(self, engine: Engine, worker: Worker, job: Job) -> None:
        job.status = "running"
        job.engine = engine.name
        job.worker = worker.name
        job.started_at = time.time()
        worker.active += 1
        self.max_active_observed = max(
            self.max_active_observed, sum(e.active for e in self.engines)
        )
        self._emit(job)
        try:
            loop = asyncio.get_running_loop()
            job.result = await loop.run_in_executor(
                self._executor,
                self._convert_fn,
                job.source_path,
                job.target_path,
                job.target_ext,
            )
            job.status = "done"
            worker.completed += 1
        except ConversionError as exc:
            job.status = "failed"
            job.error = str(exc)
            worker.failed += 1
        except Exception as exc:  # never let one job kill a worker slot
            job.status = "failed"
            job.error = f"{type(exc).__name__}: {exc}"
            worker.failed += 1
        finally:
            worker.active -= 1
            job.finished_at = time.time()
            self._emit(job)
            job._done.set()

    # -- introspection -----------------------------------------------------
    def stats(self) -> dict[str, Any]:
        statuses = [job.status for job in self._jobs.values()]
        return {
            "engines": self.engine_count,
            "workers_per_engine": self.workers_per_engine,
            "workers_total": self.engine_count * self.workers_per_engine,
            "jobs_per_engine": self.jobs_per_engine,
            "jobs_per_worker": self.jobs_per_worker,
            "total_concurrency": self.total_concurrency,
            "active": sum(e.active for e in self.engines),
            "queued": statuses.count("queued"),
            "running": statuses.count("running"),
            "done": statuses.count("done"),
            "failed": statuses.count("failed"),
            "max_active_observed": self.max_active_observed,
            "engine_details": [engine.to_dict() for engine in self.engines],
        }
