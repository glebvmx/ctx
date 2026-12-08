"""Apply the namespace schema and initialize context and task tables."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from ks.store import Store


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Apply CTX namespace and context migrations")
    p.add_argument(
        "--dsn",
        default=os.environ.get("KS_PG_DSN") or "",
        help="Postgres DSN (default KS_PG_DSN)",
    )
    p.add_argument("--tasks", action="store_true", help="Also create additive namespace task tables")
    p.add_argument("--plan-sources", type=Path, help="JSON bundle of exact historical Git plans")
    p.add_argument("--session-dir", type=Path, help="Migrate local session files only")
    args = p.parse_args(argv)
    if args.session_dir is not None:
        from ks.migrate_namespace import migrate_sessions

        if args.tasks or args.plan_sources is not None:
            p.error("--session-dir is separate from database migration")
        print(json.dumps({"sessions_updated": migrate_sessions(args.session_dir)}))
        return 0
    if args.plan_sources is not None and not args.tasks:
        p.error("--plan-sources requires --tasks")
    sources = json.loads(args.plan_sources.read_bytes()) if args.plan_sources is not None else []
    if not isinstance(sources, list):
        p.error("plan sources must be a JSON array")
    if not args.dsn:
        raise SystemExit("KS_PG_DSN or --dsn required")
    store = Store(args.dsn)
    with store.connect() as conn:
        out = {
            "namespaces": store.migrate_namespaces(connection=conn),
            "operational_context": store.migrate_operational_context(connection=conn),
        }
        if args.tasks:
            from ks.plan_sync import PlanSync
            from ks.tasks import TaskBoard

            out["tasks"] = TaskBoard(store).migrate(connection=conn)
            out["plans"] = PlanSync(store).migrate(sources, connection=conn)
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
