"""Async job queue management for generation requests."""

from __future__ import annotations

import asyncio
import itertools
import logging
from typing import Awaitable, Callable

from .models import GenerationJobPayload


logger = logging.getLogger(__name__)

WorkerFn = Callable[[GenerationJobPayload], Awaitable[None]]

# Lower runs first. Interactive (consumer) jobs always go ahead of queued
# Gemzy Business batch jobs; order within a priority stays FIFO.
PRIORITY_INTERACTIVE = 0
PRIORITY_BATCH = 10
_STOP_PRIORITY = 100


def job_priority(payload: GenerationJobPayload) -> int:
    return PRIORITY_BATCH if (payload.job.priority or "").lower() == "batch" else PRIORITY_INTERACTIVE


class GenerationQueue:
    """Priority queue (interactive before batch) with configurable concurrency."""

    def __init__(self, worker: WorkerFn, concurrency: int = 1) -> None:
        self._worker = worker
        self._queue: asyncio.PriorityQueue[tuple[int, int, GenerationJobPayload | None]] = asyncio.PriorityQueue()
        self._sequence = itertools.count()
        self._tasks: list[asyncio.Task[None]] = []
        self._concurrency = max(1, concurrency)
        self._stop_event = asyncio.Event()

    async def start(self) -> None:
        for _ in range(self._concurrency):
            self._tasks.append(asyncio.create_task(self._run()))

    async def stop(self) -> None:
        self._stop_event.set()
        for _ in range(self._concurrency):
            await self._queue.put((_STOP_PRIORITY, next(self._sequence), None))
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def enqueue(self, payload: GenerationJobPayload) -> None:
        await self._queue.put((job_priority(payload), next(self._sequence), payload))

    def qsize(self) -> int:
        return self._queue.qsize()

    async def _run(self) -> None:
        while not self._stop_event.is_set():
            _, _, payload = await self._queue.get()
            if payload is None:
                self._queue.task_done()
                break
            try:
                await self._worker(payload)
            except Exception:
                logger.exception(
                    "Worker raised while processing job %s", payload.job.id
                )
            finally:
                self._queue.task_done()
