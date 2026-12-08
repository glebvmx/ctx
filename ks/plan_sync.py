"""Git-authored project plan synchronization for a CTX namespace."""

from __future__ import annotations

from contextlib import nullcontext

import hashlib
import json
import re
from typing import Any, Iterable

from psycopg.types.json import Json

from ks.errors import KsError
from ks.store import Store
from ks.tasks import TaskBoard, integer, strings, text


SCHEMA = """
CREATE TABLE IF NOT EXISTS namespace_plan_state (
    namespace_id TEXT PRIMARY KEY REFERENCES namespaces(namespace_id),
    revision INT NOT NULL,
    content_sha TEXT NOT NULL,
    source JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE IF NOT EXISTS namespace_plan_bindings (
    namespace_id TEXT NOT NULL REFERENCES namespaces(namespace_id),
    source_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('milestone','task')),
    object_id TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    PRIMARY KEY (namespace_id, source_id),
    UNIQUE (namespace_id, object_id)
);
CREATE TABLE IF NOT EXISTS namespace_plan_imports (
    namespace_id TEXT NOT NULL REFERENCES namespaces(namespace_id),
    revision INT NOT NULL,
    content_sha TEXT NOT NULL,
    source JSONB NOT NULL,
    actor TEXT NOT NULL,
    receipt JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (namespace_id, revision),
    UNIQUE (namespace_id, content_sha)
);
"""

_ID = re.compile(r"^[A-Z0-9][A-Z0-9._-]{0,63}$")
_SHA = re.compile(r"^[0-9a-f]{40}$")


def _hash(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _keys(value: Any, expected: set[str], name: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != expected:
        raise KsError("invalid_request", f"{name} fields: {', '.join(sorted(expected))}")
    return value


def _source_id(value: Any, name: str) -> str:
    value = text(value, name, 64)
    if not _ID.fullmatch(value):
        raise KsError("invalid_request", f"{name} must match {_ID.pattern}")
    return value


class PlanSync:
    def __init__(self, store: Store):
        self.store = store
        self.board = TaskBoard(store)

    def migrate(self, plan_sources: Iterable[dict[str, Any]] = (), *, connection=None) -> dict[str, Any]:
        from ks.migrate_namespace import migrate_plan_replay

        with (nullcontext(connection) if connection is not None else self.store.connect()) as conn:
            if not self.store._has_namespace_schema(conn):
                raise KsError("unbound_namespace", "migrate_namespaces required first")
            conn.execute(SCHEMA)
            migrate_plan_replay(conn, plan_sources)
        return {"ok": True, "applied": True}

    @staticmethod
    def validate(raw: Any, *, namespace: str | None = None) -> dict[str, Any]:
        fields = {"schema_version", "namespace", "source", "milestones", "tasks"}
        if isinstance(raw, dict) and "feature_freeze" in raw:
            fields.add("feature_freeze")
        raw = _keys(raw, fields, "plan")
        if raw["schema_version"] != 1:
            raise KsError("invalid_request", "schema_version must be 1")
        ws = text(raw["namespace"], "namespace", 128)
        if namespace is not None and ws != namespace:
            raise KsError("invalid_request", "plan namespace does not match request path")
        source = _keys(raw["source"], {"project", "path"}, "source")
        source = {
            "project": text(source["project"], "source.project", 256),
            "path": text(source["path"], "source.path", 512),
        }
        if not isinstance(raw["milestones"], list) or not isinstance(raw["tasks"], list):
            raise KsError("invalid_request", "milestones and tasks must be arrays")
        if len(raw["milestones"]) > 100 or len(raw["tasks"]) > 1000:
            raise KsError("invalid_request", "plan size")

        milestones: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in raw["milestones"]:
            item = _keys(item, {"id", "title", "goal", "position"}, "milestone")
            source_id = _source_id(item["id"], "milestone.id")
            if source_id in seen:
                raise KsError("invalid_request", f"duplicate plan id {source_id}")
            seen.add(source_id)
            milestones.append({
                "id": source_id,
                "title": text(item["title"], "milestone.title", 256),
                "goal": text(item["goal"], "milestone.goal"),
                "position": integer(item["position"], "milestone.position", 0, 1000000),
            })

        tasks: list[dict[str, Any]] = []
        task_ids: set[str] = set()
        milestone_ids = {m["id"] for m in milestones}
        expected_task_fields = {"id", "title", "description", "acceptance", "priority",
                                "milestone", "depends_on", "repositories"}
        for item in raw["tasks"]:
            item = _keys(item, expected_task_fields, "task")
            source_id = _source_id(item["id"], "task.id")
            if source_id in seen:
                raise KsError("invalid_request", f"duplicate plan id {source_id}")
            seen.add(source_id)
            task_ids.add(source_id)
            milestone = _source_id(item["milestone"], "task.milestone")
            if milestone not in milestone_ids:
                raise KsError("invalid_request", f"unknown milestone {milestone}")
            tasks.append({
                "id": source_id,
                "title": text(item["title"], "task.title", 256),
                "description": text(item["description"], "task.description"),
                "acceptance": strings(item["acceptance"], "task.acceptance", required=True),
                "priority": integer(item["priority"], "task.priority", 0, 4),
                "milestone": milestone,
                "depends_on": [_source_id(x, "task.depends_on") for x in item["depends_on"]],
                "repositories": strings(item["repositories"], "task.repositories", required=True),
            })
        for task in tasks:
            unknown = set(task["depends_on"]) - task_ids
            if unknown:
                raise KsError("invalid_request", f"unknown task dependencies: {', '.join(sorted(unknown))}")
            if task["id"] in task["depends_on"]:
                raise KsError("invalid_request", f"self dependency {task['id']}")

        graph = {task["id"]: task["depends_on"] for task in tasks}
        visiting: set[str] = set()
        visited: set[str] = set()
        def visit(node: str) -> None:
            if node in visiting:
                raise KsError("invalid_request", f"dependency cycle at {node}")
            if node in visited:
                return
            visiting.add(node)
            for dep in graph[node]:
                visit(dep)
            visiting.remove(node)
            visited.add(node)
        for node in graph:
            visit(node)

        normalized = {"schema_version": 1, "namespace": ws, "source": source,
                      "milestones": milestones, "tasks": tasks}
        if "feature_freeze" in raw:
            freeze = _keys(raw["feature_freeze"], {"active", "decision_id", "allowed_tasks"}, "feature_freeze")
            active, allowed = freeze["active"], freeze["allowed_tasks"]
            if type(active) is not bool or not isinstance(allowed, dict):
                raise KsError("invalid_request", "feature_freeze requires a boolean active and an allowed_tasks mapping")
            if set(allowed) - task_ids:
                raise KsError("invalid_request", "feature_freeze references an unknown task")
            if not active and allowed:
                raise KsError("invalid_request", "inactive feature_freeze must have empty allowed_tasks")
            normalized["feature_freeze"] = {
                "active": active,
                "decision_id": _source_id(freeze["decision_id"], "feature_freeze.decision_id"),
                "allowed_tasks": {sid: text(reason, "feature_freeze reason", 1000) for sid, reason in allowed.items()},
            }
        return normalized

    def _state(self, conn, namespace: str) -> dict[str, Any]:
        row = conn.execute(
            """SELECT s.revision,s.content_sha,s.source,i.receipt->'feature_freeze' AS feature_freeze
            FROM namespace_plan_state s LEFT JOIN namespace_plan_imports i
            ON s.namespace_id=i.namespace_id AND s.revision=i.revision WHERE s.namespace_id=%s""",
            (namespace,),
        ).fetchone()
        if row is None:
            return {"revision": 0, "content_sha": None, "source": None}
        return {key: value for key, value in row.items() if key != "feature_freeze" or value is not None}

    def _bindings(self, conn, namespace: str) -> dict[str, dict[str, Any]]:
        rows = conn.execute(
            "SELECT source_id,kind,object_id,source_hash FROM namespace_plan_bindings WHERE namespace_id=%s",
            (namespace,),
        ).fetchall()
        return {row["source_id"]: dict(row) for row in rows}

    @staticmethod
    def _source(plan: dict[str, Any], source_commit: str) -> dict[str, str]:
        source_commit = text(source_commit, "source_commit", 40)
        if not _SHA.fullmatch(source_commit):
            raise KsError("invalid_request", "source_commit must be a full lowercase Git SHA")
        return {**plan["source"], "commit_sha": source_commit}

    def _diff(self, conn, namespace: str, plan: dict[str, Any], source_commit: str) -> dict[str, Any]:
        state = self._state(conn, namespace)
        bindings = self._bindings(conn, namespace)
        incoming = {x["id"]: ("milestone", x) for x in plan["milestones"]}
        incoming.update({x["id"]: ("task", x) for x in plan["tasks"]})
        actions: list[dict[str, str]] = []
        conflicts: list[dict[str, str]] = []
        for source_id in sorted(set(bindings) - set(incoming)):
            conflicts.append({"id": source_id, "reason": "removal_forbidden"})
        for source_id, (kind, item) in incoming.items():
            binding = bindings.get(source_id)
            if binding is None:
                actions.append({"id": source_id, "kind": kind, "action": "create"})
                continue
            if binding["kind"] != kind:
                conflicts.append({"id": source_id, "reason": "kind_change_forbidden"})
                continue
            if binding["source_hash"] == _hash(item):
                continue
            if kind == "task":
                task = self.board._task(conn, namespace, binding["object_id"])
                if task["status"] not in {"backlog", "ready"}:
                    conflicts.append({"id": source_id, "reason": f"active_status:{task['status']}"})
                    continue
            actions.append({"id": source_id, "kind": kind, "action": "update"})
        freeze = plan.get("feature_freeze")
        current = state.get("feature_freeze")
        if current and freeze is None:
            conflicts.append({"id": "feature_freeze", "reason": "explicit_decision_required"})
        if freeze and freeze != current:
            if conn.execute(
                """SELECT 1 FROM namespace_plan_imports WHERE namespace_id=%s
                AND receipt->'feature_freeze'->>'decision_id'=%s LIMIT 1""",
                (namespace, freeze["decision_id"]),
            ).fetchone():
                conflicts.append({"id": "feature_freeze", "reason": "decision_id_already_used"})
        if freeze and freeze["active"]:
            active_tasks = conn.execute(
                """SELECT id,body->>'plan_source_id' AS source_id FROM namespace_tasks
                WHERE namespace_id=%s AND body->>'status' IN ('in_progress','review') ORDER BY id""",
                (namespace,),
            ).fetchall()
            for task in active_tasks:
                if task["source_id"] not in freeze["allowed_tasks"]:
                    conflicts.append({"id": task["source_id"] or task["id"], "reason": "feature_freeze_active_task"})
        preview = {"revision": state["revision"], "content_sha": _hash(plan),
                   "source": self._source(plan, source_commit), "actions": actions, "conflicts": conflicts}
        if freeze is not None:
            preview["feature_freeze"] = freeze
        return preview

    @staticmethod
    def _receipt(conn, namespace: str, replay_sha: str, source: dict[str, str]) -> dict[str, Any] | None:
        rows = conn.execute(
            """SELECT receipt, content_sha, source, replay_sha
            FROM namespace_plan_imports
            WHERE namespace_id=%s AND (replay_sha=%s OR renamed_replay_sha=%s)""",
            (namespace, replay_sha, replay_sha),
        ).fetchall()
        exact = [row for row in rows if row["source"] == source]
        if len(exact) == 1:
            return exact[0]
        if len(rows) == 1 and rows[0]["replay_sha"] == replay_sha:
            return rows[0]
        if rows:
            raise KsError("plan_conflict", "historical replay requires the original Git source and commit")
        return None

    def preview(self, namespace: str, raw: Any, *, source_commit: str) -> dict[str, Any]:
        plan = self.validate(raw, namespace=namespace)
        with self.store.connect() as conn:
            self.board._namespace(conn, namespace)
            result = self._diff(conn, namespace, plan, source_commit)
            replay = self._receipt(conn, namespace, result["content_sha"], result["source"])
            if replay:
                result["content_sha"] = replay["content_sha"]
            return {"ok": True, "preview": result}

    def apply(self, namespace: str, raw: Any, *, expected_revision: int,
              source_commit: str, actor: str) -> dict[str, Any]:
        plan = self.validate(raw, namespace=namespace)
        source = self._source(plan, source_commit)
        expected_revision = integer(expected_revision, "expected_revision", 0, 2147483647)
        content_sha = _hash(plan)
        with self.store.connect() as conn:
            self.board._namespace(conn, namespace, write=True)
            replay = self._receipt(conn, namespace, content_sha, source)
            if replay:
                return {**replay["receipt"], "replayed": True}
            diff = self._diff(conn, namespace, plan, source_commit)
            if diff["revision"] != expected_revision:
                raise KsError("plan_conflict", "reread preview before apply")
            if diff["conflicts"]:
                first = diff["conflicts"][0]
                raise KsError("plan_conflict", f"{first['id']}: {first['reason']}")
            bindings = self._bindings(conn, namespace)
            milestones = {m["id"]: m for m in plan["milestones"]}
            tasks = {t["id"]: t for t in plan["tasks"]}
            changed = {a["id"]: a for a in diff["actions"]}

            for source_id, item in milestones.items():
                if source_id not in changed:
                    continue
                object_id = bindings.get(source_id, {}).get("object_id") or "milestone-" + source_id
                body = {k: item[k] for k in ("title", "goal", "position")}
                row = conn.execute(
                    "SELECT version FROM task_milestones WHERE namespace_id=%s AND id=%s",
                    (namespace, object_id),
                ).fetchone()
                version = 1 if row is None else row["version"] + 1
                conn.execute(
                    """INSERT INTO task_milestones(namespace_id,id,version,body) VALUES (%s,%s,%s,%s)
                    ON CONFLICT (namespace_id,id) DO UPDATE SET version=EXCLUDED.version,body=EXCLUDED.body""",
                    (namespace, object_id, version, Json(body)),
                )
                conn.execute(
                    """INSERT INTO namespace_plan_bindings VALUES (%s,%s,'milestone',%s,%s)
                    ON CONFLICT (namespace_id,source_id) DO UPDATE SET source_hash=EXCLUDED.source_hash""",
                    (namespace, source_id, object_id, _hash(item)),
                )

            for source_id, item in tasks.items():
                if source_id not in changed:
                    continue
                object_id = bindings.get(source_id, {}).get("object_id") or "task-" + source_id
                existing = None
                if source_id in bindings:
                    existing = self.board._task(conn, namespace, object_id)
                task = existing or {
                    "id": object_id, "version": 0, "status": "backlog",
                    "assignee": None, "agent_id": None, "blocker": None,
                    "result": None, "evidence": [],
                }
                task.update(
                    title=item["title"], description=item["description"],
                    acceptance=item["acceptance"], priority=item["priority"],
                    milestone_id="milestone-" + item["milestone"],
                    depends_on=["task-" + dep for dep in item["depends_on"]],
                    repositories=item["repositories"], plan_source_id=source_id,
                    plan_content_sha=content_sha,
                )
                self.board._save(conn, namespace, task, actor, "plan_import")
                conn.execute(
                    """INSERT INTO namespace_plan_bindings VALUES (%s,%s,'task',%s,%s)
                    ON CONFLICT (namespace_id,source_id) DO UPDATE SET source_hash=EXCLUDED.source_hash""",
                    (namespace, source_id, object_id, _hash(item)),
                )

            revision = expected_revision + 1
            receipt = {"ok": True, "namespace": namespace, "revision": revision,
                       "content_sha": content_sha, "source": source,
                       "actions": diff["actions"], "replayed": False}
            if "feature_freeze" in plan:
                receipt["feature_freeze"] = plan["feature_freeze"]
            conn.execute(
                """INSERT INTO namespace_plan_state(namespace_id,revision,content_sha,source)
                VALUES (%s,%s,%s,%s) ON CONFLICT (namespace_id) DO UPDATE SET
                revision=EXCLUDED.revision,content_sha=EXCLUDED.content_sha,source=EXCLUDED.source,
                updated_at=clock_timestamp()""",
                (namespace, revision, content_sha, Json(source)),
            )
            conn.execute(
                """INSERT INTO namespace_plan_imports
                (namespace_id,revision,content_sha,source,actor,receipt,replay_sha)
                VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                (namespace, revision, content_sha, Json(source), actor, Json(receipt), content_sha),
            )
            return receipt

    def provenance(self, namespace: str) -> dict[str, Any]:
        with self.store.connect() as conn:
            self.board._namespace(conn, namespace)
            return self._state(conn, namespace)

    def status(self, namespace: str) -> dict[str, Any]:
        with self.store.connect() as conn:
            self.board._namespace(conn, namespace)
            state = self._state(conn, namespace)
            bindings = self._bindings(conn, namespace)
            task_bindings = {b["object_id"]: sid for sid, b in bindings.items() if b["kind"] == "task"}
            tasks = self.board.list(namespace, limit=200)["tasks"]
            return {"ok": True, "namespace": namespace, "plan": state,
                    "roadmap": self.board.roadmap(namespace)["milestones"],
                    "tasks": [{"source_id": task_bindings.get(t["id"]), **t} for t in tasks]}
