from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import gzip
import json
import socket
from threading import Event
from time import monotonic, sleep

from fastapi.testclient import TestClient

from ks import fts, http_observability as observation
from ks.debug_cli import _access, _p95, _summary
from ks.http_app import create_app
from ks.http_auth import PrincipalStore
from ks.store import Store
from tests.stage8.test_http_acl import _corpus

TOKEN = "private-fixture-token"
QUERY = "alpha_token_observe"
CONTEXT = "/v1/namespaces/example/environments/stage/context"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


def _app(dsn, **settings):
    principals = PrincipalStore.from_plain({
        TOKEN: {"id": "tester", "namespaces": ["example"], "environments": ["stage"],
                "scopes": ["context:read", "context:write"]},
    })
    return create_app(dsn, principals, **settings)


def _event(packet):
    return json.loads(packet.split(b"\nMESSAGE=", 1)[1])


def _search(client, pin, q=QUERY, headers=HEADERS):
    return client.post("/v1/search", json={"corpus_id": pin, "q": q}, headers=headers)


def test_search_observation(isolated_dsn, tmp_path, monkeypatch):
    Store(isolated_dsn).migrate_namespaces(additional_namespaces=("sample", "extra", "ctx"))
    pin = _corpus(isolated_dsn, tmp_path / "repo", "observe", namespace_id="example")["corpus_id"]
    packets = []
    monkeypatch.setenv("KS_HTTP_OBSERVABILITY", "1")
    monkeypatch.setattr(observation, "_send", packets.append)
    with TestClient(_app(isolated_dsn)) as client:
        hit = _search(client, pin)
        assert hit.status_code == 200
        empty = _search(client, pin, "NoSuchLexemeZYX")
        assert empty.status_code == 200 and not empty.json()["hits"]
        no_tokens = _search(client, pin, "нет совпадений")
        assert no_tokens.status_code == 400
        denied = _search(client, pin, headers={})
        assert denied.status_code == 401
        private_path = client.get("/unmatched-fixture-secret?secret=hidden")
        assert private_path.status_code == 404

    events = {(event["request_id"], event["event"]): event for event in map(_event, packets)}
    result = events[hit.headers["X-Request-Id"], "search_finish"]
    assert result["hits"] > 0 and result["corpus_id"] == pin and result["script"] == "latin"
    assert {"candidate", "file_scoring", "chunk_scoring"} <= result["phase_ms"].keys()
    assert events[empty.headers["X-Request-Id"], "search_finish"]["hits"] == 0
    assert events[no_tokens.headers["X-Request-Id"], "search_finish"]["no_searchable_tokens"]
    assert events[no_tokens.headers["X-Request-Id"], "http"]["reason"] == "no_searchable_tokens"
    assert events[denied.headers["X-Request-Id"], "http"]["error"] == "unauthenticated"
    assert events[private_path.headers["X-Request-Id"], "http"]["route"] is None
    for secret in (TOKEN, QUERY, "нет совпадений", "unmatched-fixture-secret", "secret=hidden"):
        assert secret.encode() not in b"".join(packets)


def test_deadline_sql_cancel_and_busy(isolated_dsn, tmp_path, monkeypatch):
    Store(isolated_dsn).migrate_namespaces(additional_namespaces=("sample", "extra", "ctx"))
    pin = _corpus(isolated_dsn, tmp_path / "repo", "observe", namespace_id="example")["corpus_id"]
    packets = []
    monkeypatch.setenv("KS_HTTP_OBSERVABILITY", "1")
    monkeypatch.setattr(observation, "_send", packets.append)
    original = fts._fetchall
    entered = Event()

    def slow_sql(conn, name, sql, params):
        if name == "candidate":
            entered.set()
            with observation.phase(name):
                conn.execute("SELECT pg_sleep(1)")
        return original(conn, name, sql, params)

    monkeypatch.setattr(fts, "_fetchall", slow_sql)
    config = dict(workers=1, queued=0, statement_timeout_ms=500)
    app = _app(isolated_dsn, search_timeout_s=0.25, **config)
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as callers:
        first = callers.submit(_search, client, pin)
        assert entered.wait(2)
        busy = _search(client, pin)
        assert busy.status_code == 503 and busy.json()["error"]["code"] == "busy"
        deadline = first.result(timeout=2)
        assert deadline.status_code == 504
        stop = monotonic() + 2
        while app.state.pool.in_flight and monotonic() < stop:
            sleep(0.01)
        assert app.state.pool.in_flight == 0
        assert client.get("/readyz").status_code == 200

    with TestClient(_app(isolated_dsn, search_timeout_s=2, **config)) as client:
        canceled = _search(client, pin)
        assert canceled.status_code == 504

    events = {(event["request_id"], event["event"]): event for event in map(_event, packets)}
    assert events[busy.headers["X-Request-Id"], "http"]["mode"] == "fts"
    timeout_id = deadline.headers["X-Request-Id"]
    assert events[timeout_id, "http"]["reason"] == "http_timeout"
    assert events[timeout_id, "search_finish"]["failed_phase"] == "candidate"
    assert events[canceled.headers["X-Request-Id"], "http"]["reason"] == "statement_timeout"


def test_db_connection_failure(tmp_path, monkeypatch):
    packets = []
    monkeypatch.setenv("KS_HTTP_OBSERVABILITY", "1")
    monkeypatch.setattr(observation, "_send", packets.append)
    with TestClient(_app(f"host={tmp_path} dbname=none")) as client:
        response = _search(client, "ks-c-" + "a" * 32)
    assert response.status_code == 503 and response.json()["error"]["code"] == "not_ready"
    worker = next(event for event in map(_event, packets) if event["event"] == "search_finish")
    assert worker["failed_phase"] == "db_connect" and "corpus_id" not in worker


def test_missing_and_full_sink_preserve_readiness_search_and_occ(isolated_dsn, tmp_path, monkeypatch):
    store = Store(isolated_dsn)
    store.migrate_namespaces(additional_namespaces=("sample", "extra", "ctx"))
    store.migrate_operational_context()
    pin = _corpus(isolated_dsn, tmp_path / "repo", "observe", namespace_id="example")["corpus_id"]
    monkeypatch.setenv("KS_HTTP_OBSERVABILITY", "1")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(observation, "JOURNAL_SOCKET", "journal.sock")

    def exercise(revision):
        with TestClient(_app(isolated_dsn)) as client:
            assert client.get("/healthz").status_code == 200
            assert client.get("/readyz").status_code == 200
            latency = []
            for _ in range(20):
                start = monotonic()
                assert _search(client, pin).json()["hits"]
                latency.append((monotonic() - start) * 1000)
            body = {"expected_revision": revision, "body": {"progress": "private-context-marker"}}
            assert client.put(CONTEXT, headers=HEADERS, json=body).status_code == 200
            assert client.put(CONTEXT, headers=HEADERS, json=body).status_code == 409
            assert client.get(CONTEXT, headers=HEADERS).json()["revision"] == revision + 1
            return round(_p95(latency), 2)

    send = observation._send
    packets = []
    monkeypatch.setattr(observation, "_send", packets.append)
    healthy = exercise(0)
    assert packets and b"private-context-marker" not in b"".join(packets)
    monkeypatch.setattr(observation, "_send", send)
    missing = exercise(1)
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sink:
        sink.bind("journal.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
            sender.setblocking(False)
            for _ in range(1024):
                try:
                    sender.sendto(b"full", "journal.sock")
                except BlockingIOError:
                    break
            else:
                raise AssertionError("did not fill diagnostic socket")
        full = exercise(2)
    print(f"search p95 ms over 20 requests each: healthy={healthy}, missing={missing}, full={full}")


def test_summary_uses_edge_denominator_and_legacy_rotation(tmp_path):
    access = tmp_path / "access.log"
    base = {"ts": 1800000000, "route": "/v1/search", "method": "POST",
            "request_s": 0.01, "upstream_status": "200", "upstream_s": "0.010",
            "upstream_headers_s": "0.010", "status": "200", "request_id": "a" * 32}
    edge = [
        base,
        {**base, "request_id": "b" * 32, "status": "413", "upstream_status": "",
         "upstream_s": "", "upstream_headers_s": ""},
        {**base, "request_id": "c" * 32, "status": "504", "upstream_status": "504",
         "upstream_headers_s": "-"},
        {**base, "request_id": "d" * 32, "status": "504", "upstream_status": "504"},
    ]
    access.write_text("\n".join(map(json.dumps, edge)) + "\ninvalid line\n")
    with gzip.open(tmp_path / "access.log.2.gz", "wt") as rotated:
        rotated.write('127.0.0.1 - - [14/Jan/2027:10:00:00 +0000] "POST /v1/search HTTP/1.1" 503 0 "-" "-"\n')
    rows, _, warnings = _access(access, 1799000000, 1801000000, None)
    result = _summary(rows, {"a" * 32: {
        "http": {"status": 200},
        "search_finish": {"mode": "fts", "hits": 0, "script": "latin"},
    }})
    counts = result["routes"][0]
    assert result["requests"] == 5 and result["matched_app"] == 1 and result["legacy_requests"] == 1
    assert counts["causes"] == {"nginx_413": 1, "nginx_upstream_timeout": 1, "unknown": 2}
    assert counts["duration_samples"] == 4 and counts["5xx_rate"] == 0.6
    assert {"mode": "fts", "script": "latin", "outcome": "empty", "requests": 1} in result["search"]
    assert warnings == ["unparsed nginx log entries: 1"]
