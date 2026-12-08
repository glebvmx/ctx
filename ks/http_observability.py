"""Best-effort request events, independent of the CTX data path."""

from __future__ import annotations

import json
import os
import re
import socket
from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter
from typing import Any

JOURNAL_SOCKET = "/run/systemd/journal/socket"
IDENTIFIER = "ctx-observe"
REQUEST_ID = re.compile(r"(?:[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\Z")
CORPUS_ID = re.compile(r"ks-c-[0-9a-f]{32}\Z")
METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})


def enabled() -> bool:
    return os.environ.get("KS_HTTP_OBSERVABILITY") == "1"


def elapsed_ms(start: float) -> float:
    return round((perf_counter() - start) * 1000, 3)


def _send(packet: bytes) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
        client.setblocking(False)
        client.sendto(packet, JOURNAL_SOCKET)


def emit(request_id: str, kind: str, **fields: Any) -> None:
    if not REQUEST_ID.fullmatch(request_id):
        return
    try:
        message = json.dumps({"event": kind, "request_id": request_id, **fields},
                             ensure_ascii=True, separators=(",", ":"))
        _send(f"SYSLOG_IDENTIFIER={IDENTIFIER}\nCTX_REQUEST_ID={request_id}\nMESSAGE={message}\n".encode())
    except Exception:
        # A missing, full, or inaccessible journal must never affect a request.
        pass


def _script(query: str) -> str:
    latin = bool(re.search(r"[A-Za-z]", query))
    cyrillic = bool(re.search(r"[\u0400-\u052f]", query))
    if latin and cyrillic:
        return "mixed"
    if cyrillic:
        return "cyrillic"
    return "latin" if latin else "other"


class SearchObservation:
    def __init__(self, request_id: str, mode: str, query: str) -> None:
        self.request_id = request_id
        self.queued_at = perf_counter()
        self.fields: dict[str, Any] = {"mode": mode if mode in {"fts", "symbol", "path"} else "unknown"}
        if mode == "fts":
            self.fields["script"] = _script(query)
        self.durations: dict[str, float] = {}
        self.failed_phase: str | None = None

    def run(self, fn):
        started = perf_counter()
        self.fields["worker_wait_ms"] = elapsed_ms(self.queued_at)
        emit(self.request_id, "search_start", **self.fields)
        token = _search.set(self)
        try:
            result = fn()
        except Exception as exc:
            from ks.errors import KsError
            from ks.http_errors import STATUS

            self.fields["worker_outcome"] = (
                exc.code if isinstance(exc, KsError) and exc.code in STATUS else "internal"
            )
            if self.failed_phase:
                self.fields["failed_phase"] = self.failed_phase
            raise
        else:
            self.fields["worker_outcome"] = "ok"
            self.fields["hits"] = len(result["hits"])
            return result
        finally:
            _search.reset(token)
            emit(self.request_id, "search_finish", **self.fields,
                 worker_ms=elapsed_ms(started), phase_ms=self.durations)


_search: ContextVar[SearchObservation | None] = ContextVar("ctx_search_observation", default=None)


@contextmanager
def phase(name: str):
    observation = _search.get()
    if observation is None:
        yield
        return
    started = perf_counter()
    try:
        yield
    except Exception:
        if observation.failed_phase is None:
            observation.failed_phase = name
        raise
    finally:
        observation.durations[name] = round(
            observation.durations.get(name, 0.0) + elapsed_ms(started), 3
        )


def verified_pin(corpus_id: str) -> None:
    observation = _search.get()
    if observation is not None and CORPUS_ID.fullmatch(corpus_id):
        observation.fields["corpus_id"] = corpus_id


def no_searchable_tokens() -> None:
    observation = _search.get()
    if observation is not None:
        observation.fields["no_searchable_tokens"] = True
