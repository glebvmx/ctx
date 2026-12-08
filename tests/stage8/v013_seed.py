"""Seed an upgrade database using the published CTX v0.1.3 entry points."""

import json
import sys
from pathlib import Path

from ks.import_corpus import Source, import_sources
from ks.plan_sync import PlanSync
from ks.store import Store
from ks.tasks import TaskBoard


dsn, fixture, commit, plan_path, result = sys.argv[1:]
plan = json.loads(Path(plan_path).read_text())
namespace = plan["workspace"]
store = Store(dsn)
store.init()
store.migrate_workspaces(source_workspace=namespace)
store.migrate_operational_context()
board = TaskBoard(store)
board.migrate()
sync = PlanSync(store)
sync.migrate()
corpus = import_sources(dsn, [Source(
    repository="example/source", commit_sha=commit, root=fixture, kind="research_doc"
)], workspace_id=namespace)["corpus_id"]
store.set_gates(corpus, passed=True)
store.promote(corpus)
store.put_operational_context(namespace, "stage", body={"progress": "checkpoint"},
                              expected_revision=0, author="operator")
receipt = sync.apply(namespace, plan, expected_revision=0, source_commit=commit, actor="operator")
snapshot = {
    "active": store.resolve_active_for_workspace(namespace),
    "task": board.get(namespace, "task-EX-1", history=True),
    "context": store.get_operational_context(namespace, "stage"),
    "receipt": receipt,
}
Path(result).write_text(json.dumps(snapshot, default=str))
