"""Bounded thread pool for HTTP DB work.

asyncio.wait_for around to_thread only stops waiting. The thread and its
SQL keep running. Slots stay occupied until that thread finishes so a 504
cannot admit more work than workers+queue. PostgreSQL statement_timeout
is what actually cancels the query.
"""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, TypeVar

from ks.errors import KsError

T = TypeVar("T")


class BoundedExecutor:
    def __init__(self, workers: int, queued: int) -> None:
        if workers < 1:
            raise ValueError("workers must be >= 1")
        self.workers = workers
        self.limit = workers + max(0, queued)
        self._exec = ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="ks-http"
        )
        self._lock = threading.Lock()
        self._in_flight = 0

    @property
    def in_flight(self) -> int:
        with self._lock:
            return self._in_flight

    def shutdown(self) -> None:
        self._exec.shutdown(wait=False, cancel_futures=False)

    def _try_enter(self) -> bool:
        with self._lock:
            if self._in_flight >= self.limit:
                return False
            self._in_flight += 1
            return True

    async def submit(self, fn: Callable[[], T], *, timeout: float) -> T:
        if not self._try_enter():
            raise KsError("busy", "worker queue full")
        loop = asyncio.get_running_loop()
        fut = loop.run_in_executor(self._exec, fn)
        state = {"left": False}

        def leave() -> None:
            with self._lock:
                if state["left"]:
                    return
                state["left"] = True
                if self._in_flight > 0:
                    self._in_flight -= 1

        def leave_finished(result: asyncio.Future) -> None:
            leave()
            if not result.cancelled():
                # The HTTP waiter can be gone when PostgreSQL eventually fails.
                result.exception()

        try:
            out = await asyncio.wait_for(asyncio.shield(fut), timeout=timeout)
        except TimeoutError as exc:
            fut.add_done_callback(leave_finished)
            raise KsError("timeout") from exc
        except BaseException:
            leave()
            raise
        else:
            leave()
            return out
