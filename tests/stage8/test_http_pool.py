from __future__ import annotations

import asyncio
import time

import psycopg
import pytest
from psycopg.errors import QueryCanceled

from ks.errors import KsError
from ks.http_workers import BoundedExecutor
from ks.store import Store


def test_pool_timeout_holds_slot_then_releases() -> None:
    async def main() -> None:
        pool = BoundedExecutor(workers=1, queued=0)
        started = time.perf_counter()

        def slow() -> str:
            time.sleep(0.35)
            return "done"

        with pytest.raises(KsError) as first:
            await pool.submit(slow, timeout=0.05)
        assert first.value.code == "timeout"
        assert pool.in_flight == 1
        with pytest.raises(KsError) as second:
            await pool.submit(lambda: "nope", timeout=0.05)
        assert second.value.code == "busy"
        deadline = time.time() + 2
        while pool.in_flight and time.time() < deadline:
            await asyncio.sleep(0.02)
        assert pool.in_flight == 0
        assert await pool.submit(lambda: "ok", timeout=0.5) == "ok"
        assert time.perf_counter() - started < 3
        pool.shutdown()

    asyncio.run(main())


def test_statement_timeout_cancels_sleep(isolated_dsn: str) -> None:
    store = Store(isolated_dsn, statement_timeout_ms=200, connect_timeout_s=3)
    t0 = time.perf_counter()
    with pytest.raises(QueryCanceled):
        with store.connect() as conn:
            conn.execute("SELECT pg_sleep(8)")
    assert time.perf_counter() - t0 < 2.0


def _http_backends(dsn: str) -> int:
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            """
            SELECT count(*) FROM pg_stat_activity
            WHERE datname = current_database()
              AND application_name = 'ks-http'
              AND pid <> pg_backend_pid()
            """
        ).fetchone()
    return int(row[0])


def test_cancelled_query_releases_connection(isolated_dsn: str) -> None:
    store = Store(isolated_dsn, statement_timeout_ms=200, connect_timeout_s=3)
    baseline = _http_backends(isolated_dsn)
    with pytest.raises(QueryCanceled):
        with store.connect() as conn:
            conn.execute("SELECT pg_sleep(8)")
    deadline = time.time() + 2
    n = _http_backends(isolated_dsn)
    while n > baseline and time.time() < deadline:
        time.sleep(0.05)
        n = _http_backends(isolated_dsn)
    assert n <= baseline
