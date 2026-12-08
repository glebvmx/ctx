"""Test / consumer client: resolve_active then pin corpus_id. Not a production agent."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Callable

from ks.api import handle
from ks.errors import KsError
from ks.store import Store
from ks.transport import ssh_call, stdio_call


class Client:
    def __init__(
        self,
        dsn: str = "",
        *,
        call: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self.timeout_s = timeout_s
        self.corpus_id: str | None = None
        self.retrieval_version: str | None = None
        if call is not None:
            self._call = call
            self.store = None
        else:
            if not dsn:
                raise KsError("invalid_request", "KS_PG_DSN")
            self.store = Store(dsn)
            self.store.init()
            self._call = lambda req: handle(self.store, req)

    def request(self, req: dict[str, Any]) -> dict[str, Any]:
        return self._call(req)

    def resolve_and_pin(self) -> dict[str, Any]:
        out = self.request({"op": "resolve_active"})
        self.corpus_id = out["corpus_id"]
        return out

    def _pinned(self) -> str:
        if not self.corpus_id:
            raise KsError("corpus_id_required", "call resolve_and_pin first")
        return self.corpus_id

    def search(self, **kwargs: Any) -> dict[str, Any]:
        kwargs.pop("corpus_id", None)
        out = self.request({"op": "search", **kwargs, "corpus_id": self._pinned()})
        self.retrieval_version = out.get("retrieval_version")
        return out

    def get(self, **kwargs: Any) -> dict[str, Any]:
        kwargs.pop("corpus_id", None)
        return self.request({"op": "get", **kwargs, "corpus_id": self._pinned()})


def local_stdio_call(
    dsn: str, python: str = sys.executable, *, timeout_s: float = 30.0
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    env = os.environ.copy()
    env["KS_PG_DSN"] = dsn

    def _call(req: dict[str, Any]) -> dict[str, Any]:
        return stdio_call(
            [python, "-m", "ks", "call", "--dsn", dsn],
            req,
            timeout_s=timeout_s,
            env=env,
        )

    return _call


def ssh_stdio_call(
    host: str, *, timeout_s: float = 30.0
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    def _call(req: dict[str, Any]) -> dict[str, Any]:
        return ssh_call(req, host=host, timeout_s=timeout_s)

    return _call


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ks.client")
    p.add_argument("--dsn", default=os.environ.get("KS_PG_DSN", ""))
    p.add_argument("--ssh", default="", help="operator@example.org — stdio over SSH, not DSN")
    p.add_argument("--q", default="")
    p.add_argument("--mode", default="fts")
    p.add_argument("--limit", type=int, default=8)
    p.add_argument("--timeout", type=float, default=30.0)
    p.add_argument(
        "--get",
        default="",
        help="repository,commit_sha,path,start,end after search (optional)",
    )
    args = p.parse_args(argv)
    try:
        if args.ssh:
            c = Client(call=ssh_stdio_call(args.ssh, timeout_s=args.timeout), timeout_s=args.timeout)
        elif args.dsn:
            c = Client(args.dsn, timeout_s=args.timeout)
        else:
            print(json.dumps({"ok": False, "error": {"code": "invalid_request", "detail": "KS_PG_DSN or --ssh"}}))
            return 2
        pin = c.resolve_and_pin()
        out: dict[str, Any] = {
            "ok": True,
            "pinned": pin,
            "retrieval_version": None,
            "hits": [],
            "get": None,
        }
        if args.q:
            s = c.search(mode=args.mode, q=args.q, limit=args.limit)
            out["retrieval_version"] = s.get("retrieval_version")
            out["hits"] = s.get("hits")
        if args.get:
            repo, sha, path, start, end = args.get.split(",", 4)
            out["get"] = c.get(
                repository=repo,
                commit_sha=sha,
                path=path,
                start_line=int(start),
                end_line=int(end),
            )
        print(json.dumps(out, indent=2))
        return 0
    except KsError as exc:
        print(json.dumps(exc.envelope()))
        return 1


if __name__ == "__main__":
    sys.exit(main())
