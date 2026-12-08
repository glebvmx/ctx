from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from ks.api import handle
from ks.errors import KsError
from ks.import_corpus import Source, import_sources, verify_all_chunks
from ks.store import Store


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ks")
    sub = p.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("get")
    g.add_argument("--dsn", default=os.environ.get("KS_PG_DSN", ""))
    g.add_argument("--corpus-id", required=True)
    g.add_argument("--repository", required=True)
    g.add_argument("--commit-sha", required=True)
    g.add_argument("--path", required=True)
    g.add_argument("--start-line", type=int, required=True)
    g.add_argument("--end-line", type=int, required=True)
    s = sub.add_parser("search")
    s.add_argument("--dsn", default=os.environ.get("KS_PG_DSN", ""))
    s.add_argument("--corpus-id", required=True)
    s.add_argument("--mode", required=True, choices=["fts", "symbol", "path"])
    s.add_argument("--limit", type=int, default=8)
    s.add_argument("--q", default="")
    s.add_argument("--symbol", default="")
    s.add_argument("--path", default="")
    api = sub.add_parser("call")
    api.add_argument("--dsn", default=os.environ.get("KS_PG_DSN", ""))
    api.add_argument("--json", required=True, help="request object as JSON")
    pins = sub.add_parser("import-pins")
    pins.add_argument("--dsn", default=os.environ.get("KS_PG_DSN", ""))
    pins.add_argument("--libvirt-root", required=True)
    pins.add_argument("--libvirt-sha", required=True)
    pins.add_argument("--qemu-root", required=True)
    pins.add_argument("--qemu-sha", required=True)
    pins.add_argument("--report", default="")
    lock = sub.add_parser("import-lock")
    lock.add_argument("--dsn", default=os.environ.get("KS_PG_DSN", ""))
    lock.add_argument("--file", required=True, help="JSON list of sources + notes")
    lock.add_argument(
        "--notes-suffix",
        default="",
        help="appended to manifest notes (identity bump; allowlisted by wrap)",
    )
    lock.add_argument("--report", default="")
    args = p.parse_args(argv)
    if args.cmd == "call":
        req = json.loads(args.json)
        if req.get("op") == "version":
            print(json.dumps(handle(None, req), indent=2))
            return 0
    if not args.dsn:
        print(json.dumps({"ok": False, "error": {"code": "invalid_request", "detail": "KS_PG_DSN"}}))
        return 2
    Store(args.dsn).init()
    try:
        if args.cmd == "get":
            store = Store(args.dsn)
            print(
                json.dumps(
                    store.get_fragment(
                        corpus_id=args.corpus_id,
                        repository=args.repository,
                        commit_sha=args.commit_sha,
                        path=args.path,
                        start_line=args.start_line,
                        end_line=args.end_line,
                    ),
                    indent=2,
                )
            )
            return 0
        if args.cmd == "search":
            store = Store(args.dsn)
            print(
                json.dumps(
                    store.search(
                        corpus_id=args.corpus_id,
                        mode=args.mode,
                        limit=args.limit,
                        q=args.q,
                        symbol=args.symbol,
                        path=args.path,
                    ),
                    indent=2,
                )
            )
            return 0
        if args.cmd == "call":
            store = Store(args.dsn)
            req = json.loads(args.json)
            print(json.dumps(handle(store, req), indent=2))
            return 0
        if args.cmd == "import-lock":
            spec = json.loads(Path(args.file).read_text(encoding="utf-8"))
            sources = [
                Source(
                    repository=s["repository"],
                    commit_sha=s["commit_sha"],
                    root=s["root"],
                    kind=s["kind"],
                    include_paths=tuple(s.get("include_paths") or ()),
                )
                for s in spec["sources"]
            ]
            notes = str(spec.get("notes") or "")
            suffix = str(getattr(args, "notes_suffix", "") or "").strip()
            if suffix:
                notes = f"{notes} | {suffix}"
            report = import_sources(
                args.dsn,
                sources,
                notes=notes,
                namespace_id=str(spec.get("namespace") or "") or None,
            )
            store = Store(args.dsn)
            ver = verify_all_chunks(store, report["corpus_id"])
            out = {**report, "verify": ver}
            text = json.dumps(out, indent=2) + "\n"
            if args.report:
                Path(args.report).write_text(text, encoding="utf-8")
            print(text)
            return 0 if ver["ok"] else 1
        if args.cmd == "import-pins":
            report = import_sources(
                args.dsn,
                [
                    Source(
                        repository="sample-org/libvirt",
                        commit_sha=args.libvirt_sha,
                        root=args.libvirt_root,
                        kind="upstream_code",
                    ),
                    Source(
                        repository="sample-org/proxmox-qemu-server",
                        commit_sha=args.qemu_sha,
                        root=args.qemu_root,
                        kind="upstream_code",
                    ),
                ],
                notes="stage-4 eval pins libvirt+qemu-server",
            )
            store = Store(args.dsn)
            ver = verify_all_chunks(store, report["corpus_id"])
            out = {**report, "verify": ver}
            text = json.dumps(out, indent=2) + "\n"
            if args.report:
                Path(args.report).write_text(text, encoding="utf-8")
            print(text)
            return 0 if ver["ok"] else 1
    except KsError as exc:
        print(json.dumps(exc.envelope()))
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
