from __future__ import annotations

import asyncio
import json
import statistics
import threading
import time
from pathlib import Path

import httpx
import psycopg
from fastapi.testclient import TestClient

from ks.http_app import create_app
from ks.http_auth import PrincipalStore
from ks.store import Store

from tests.stage8.test_http_acl import _corpus


ROOT = Path(__file__).resolve().parents[2]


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


def test_load_latency_and_connections(isolated_dsn: str, tmp_path: Path) -> None:
    store = Store(isolated_dsn)
    store.init()
    store.migrate_workspaces(additional_workspaces=("sample", "extra", "ctx"))
    a = _corpus(isolated_dsn, tmp_path / "load", "load", workspace_id="example")
    store.set_gates(a["corpus_id"], passed=True)
    store.promote(a["corpus_id"])
    principals = PrincipalStore.from_plain(
        {"tok-kvm": {"id": "ops-kvm", "workspaces": ["example"]}}
    )
    app = create_app(isolated_dsn, principals, workers=4, queued=4)
    payload = {
        "corpus_id": a["corpus_id"],
        "q": "alpha_token_load",
        "mode": "fts",
        "limit": 8,
    }
    auth = {"Authorization": "Bearer tok-kvm"}
    stop = threading.Event()
    samples: list[int] = []

    def sampler() -> None:
        while not stop.is_set():
            samples.append(_http_backends(isolated_dsn))
            time.sleep(0.03)

    th = threading.Thread(target=sampler, daemon=True)
    th.start()
    times: list[float] = []
    codes: list[int] = []
    sequential_n = 0
    leftover = 0
    baseline = 0
    try:
        with TestClient(app) as client:
            baseline = _http_backends(isolated_dsn)
            for _ in range(16):
                t0 = time.perf_counter()
                r = client.post("/v1/search", headers=auth, json=payload)
                times.append(time.perf_counter() - t0)
                codes.append(r.status_code)
                assert r.status_code == 200
                assert r.json()["ok"] is True

            async def burst() -> None:
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://ks"
                ) as ac:

                    async def one() -> None:
                        t0 = time.perf_counter()
                        r = await ac.post(
                            "/v1/search", headers=auth, json=payload
                        )
                        times.append(time.perf_counter() - t0)
                        codes.append(r.status_code)

                    await asyncio.gather(*[one() for _ in range(12)])

            sequential_n = len(codes)
            asyncio.run(burst())
            sequential = codes[:sequential_n]
            burst_codes = codes[sequential_n:]
            assert sequential and all(c == 200 for c in sequential)
            assert all(c in (200, 503) for c in burst_codes), burst_codes
        deadline = time.time() + 2
        leftover = _http_backends(isolated_dsn)
        while leftover > baseline and time.time() < deadline:
            time.sleep(0.05)
            leftover = _http_backends(isolated_dsn)
    finally:
        stop.set()
        th.join(timeout=2)

    times_sorted = sorted(times)
    p50 = times_sorted[len(times_sorted) // 2]
    p95 = times_sorted[int(len(times_sorted) * 0.95) - 1]
    report = {
        "n": len(times),
        "ok": sum(1 for c in codes if c == 200),
        "busy": sum(1 for c in codes if c == 503),
        "other_status": sorted({c for c in codes if c not in (200, 503)}),
        "max_connections_ks_http": max(samples) if samples else 0,
        "workers": 4,
        "queue": 4,
        "latency_s": {
            "min": min(times),
            "p50": p50,
            "p95": p95,
            "max": max(times),
            "mean": statistics.fmean(times),
        },
        "leftover_ks_http_backends": leftover,
    }
    out = ROOT / "evidence" / "stage-8" / "http-load.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    assert report["ok"] >= sequential_n
    assert not report["other_status"]
    assert report["max_connections_ks_http"] <= 8
    assert report["latency_s"]["max"] < 5.0
    assert leftover <= baseline + 1


def test_sql_timeout_does_not_leave_backends(isolated_dsn: str, tmp_path: Path) -> None:
    store = Store(isolated_dsn)
    store.migrate_workspaces(additional_workspaces=("sample", "extra", "ctx"))
    a = _corpus(isolated_dsn, tmp_path / "slow", "slow", workspace_id="example")
    store.set_gates(a["corpus_id"], passed=True)
    store.promote(a["corpus_id"])
    principals = PrincipalStore.from_plain(
        {"tok-kvm": {"id": "ops-kvm", "workspaces": ["example"]}}
    )
    app = create_app(
        isolated_dsn,
        principals,
        workers=2,
        queued=0,
        search_timeout_s=5.0,
        statement_timeout_ms=250,
    )

    def sleepy(**_kwargs):  # type: ignore[no-untyped-def]
        with app.state.store.connect() as conn:
            conn.execute("SELECT pg_sleep(8)")
        return {
            "ok": True,
            "corpus_id": a["corpus_id"],
            "hits": [],
            "query": {},
            "retrieval_version": "test",
        }

    app.state.store.search = sleepy  # type: ignore[method-assign]
    with TestClient(app) as client:
        baseline = _http_backends(isolated_dsn)
        r = client.post(
            "/v1/search",
            headers={"Authorization": "Bearer tok-kvm"},
            json={
                "corpus_id": a["corpus_id"],
                "q": "alpha_token_slow",
                "mode": "fts",
                "limit": 8,
            },
        )
        assert r.status_code == 504
        assert r.json()["error"]["code"] == "timeout"
        assert r.json()["request_id"]
        deadline = time.time() + 3
        n = _http_backends(isolated_dsn)
        while n > baseline and time.time() < deadline:
            time.sleep(0.05)
            n = _http_backends(isolated_dsn)
        assert n <= baseline
        assert app.state.pool.in_flight == 0
