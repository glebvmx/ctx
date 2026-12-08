"""Namespace task board. Text describes work; it never grants execution authority."""

from __future__ import annotations

from contextlib import nullcontext

import uuid
from typing import Any

from psycopg.types.json import Json

from ks.errors import KsError
from ks.store import Store

STATES = frozenset({"backlog", "ready", "in_progress", "blocked", "review", "done", "cancelled"})
SCHEMA = """
CREATE TABLE IF NOT EXISTS task_milestones (
    namespace_id TEXT NOT NULL REFERENCES namespaces(namespace_id),
    id TEXT NOT NULL, version INT NOT NULL, body JSONB NOT NULL,
    PRIMARY KEY (namespace_id, id)
);
CREATE TABLE IF NOT EXISTS namespace_tasks (
    namespace_id TEXT NOT NULL REFERENCES namespaces(namespace_id),
    id TEXT NOT NULL, version INT NOT NULL, body JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (namespace_id, id)
);
CREATE TABLE IF NOT EXISTS task_events (
    namespace_id TEXT NOT NULL, task_id TEXT NOT NULL, version INT NOT NULL,
    actor TEXT NOT NULL, action TEXT NOT NULL, body JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (namespace_id, task_id, version),
    FOREIGN KEY (namespace_id, task_id) REFERENCES namespace_tasks(namespace_id, id)
);
"""


def text(value: Any, name: str, maximum: int = 8000, *, required: bool = True) -> str:
    if not isinstance(value, str) or len(value) > maximum or (required and not value.strip()):
        raise KsError("invalid_request", name)
    return value.strip()


def strings(value: Any, name: str, *, required: bool = False) -> list[str]:
    if not isinstance(value, list) or len(value) > 32 or (required and not value):
        raise KsError("invalid_request", name)
    return [text(x, name, 1000) for x in value]


def integer(value: Any, name: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise KsError("invalid_request", name)
    return value


class TaskBoard:
    def __init__(self, store: Store):
        self.store = store

    def migrate(self, *, connection=None) -> dict[str, Any]:
        with (nullcontext(connection) if connection is not None else self.store.connect()) as conn:
            if not self.store._has_namespace_schema(conn):
                raise KsError("unbound_namespace", "migrate_namespaces required first")
            conn.execute(SCHEMA)
        return {"ok": True, "applied": True}

    def _namespace(self, conn, ws: str, *, write: bool = False) -> None:
        if not conn.execute("SELECT 1 FROM namespaces WHERE namespace_id=%s", (ws,)).fetchone():
            raise KsError("not_found", "namespace")
        if write:
            # Serializes dependency checks, claims and edits for this namespace.
            # A hash collision only serializes unrelated boards; it grants no access.
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("tasks:" + ws,))

    def _manual_scope_write(self, conn, ws: str) -> None:
        """Git-managed boards change scope only through the plan sync contract."""
        if conn.execute("SELECT to_regclass('namespace_plan_state') AS name").fetchone()["name"]:
            if conn.execute(
                "SELECT 1 FROM namespace_plan_state WHERE namespace_id=%s", (ws,)
            ).fetchone():
                raise KsError("plan_managed", "edit the Git plan and synchronize it")

    def _feature_freeze(self, conn, ws: str) -> dict[str, Any] | None:
        if not conn.execute("SELECT to_regclass('namespace_plan_imports') AS name").fetchone()["name"]:
            return None
        row = conn.execute(
            """SELECT i.receipt->'feature_freeze' AS policy FROM namespace_plan_state s
            JOIN namespace_plan_imports i ON s.namespace_id=i.namespace_id AND s.revision=i.revision
            WHERE s.namespace_id=%s""",
            (ws,),
        ).fetchone()
        return row["policy"] if row else None

    @staticmethod
    def _eligible_during_freeze(task: dict[str, Any], freeze: dict[str, Any] | None) -> bool:
        return not freeze or not freeze["active"] or task.get("plan_source_id") in freeze["allowed_tasks"]

    def _task(self, conn, ws: str, task_id: str) -> dict[str, Any]:
        row = conn.execute(
            "SELECT id, version, body FROM namespace_tasks WHERE namespace_id=%s AND id=%s",
            (ws, task_id),
        ).fetchone()
        if row is None:
            raise KsError("not_found", "task")
        return {"id": row["id"], "version": row["version"], **row["body"]}

    def _milestone(self, conn, ws: str, milestone_id: str | None) -> None:
        if milestone_id is not None and not conn.execute(
            "SELECT 1 FROM task_milestones WHERE namespace_id=%s AND id=%s", (ws, milestone_id)
        ).fetchone():
            raise KsError("not_found", "milestone")

    def _save(self, conn, ws: str, task: dict[str, Any], actor: str, action: str) -> dict[str, Any]:
        task = dict(task)
        task_id = task.pop("id")
        version = task.pop("version") + 1
        conn.execute(
            """INSERT INTO namespace_tasks(namespace_id, id, version, body) VALUES (%s,%s,%s,%s)
            ON CONFLICT (namespace_id,id) DO UPDATE SET version=EXCLUDED.version,
                body=EXCLUDED.body, updated_at=clock_timestamp()""",
            (ws, task_id, version, Json(task)),
        )
        conn.execute(
            "INSERT INTO task_events(namespace_id,task_id,version,actor,action,body) VALUES (%s,%s,%s,%s,%s,%s)",
            (ws, task_id, version, actor, action, Json(task)),
        )
        return {"ok": True, "task": {"id": task_id, "version": version, **task}}

    def _fields(self, raw: dict[str, Any], *, creating: bool) -> dict[str, Any]:
        allowed = {"title", "description", "acceptance", "priority", "milestone_id"}
        if creating:
            allowed.add("depends_on")
        if not isinstance(raw, dict) or set(raw) - allowed:
            raise KsError("invalid_request", "task fields")
        out = {}
        for k, v in raw.items():
            if k == "title":
                out[k] = text(v, k, 256)
            elif k == "description":
                out[k] = text(v, k, required=False)
            elif k in {"acceptance", "depends_on"}:
                out[k] = strings(v, k)
            elif k == "priority":
                out[k] = integer(v, k, 0, 4)
            elif k == "milestone_id":
                out[k] = None if v is None else text(v, k, 100)
        if creating and "title" not in out:
            raise KsError("invalid_request", "title")
        return out

    def create(self, ws: str, raw: dict[str, Any], *, actor: str) -> dict[str, Any]:
        fields = self._fields(raw, creating=True)
        task = {
            "id": "task-" + uuid.uuid4().hex, "version": 0,
            "description": "", "acceptance": [], "priority": 2,
            "milestone_id": None, "depends_on": [], "status": "backlog",
            "assignee": None, "agent_id": None, "blocker": None,
            "result": None, "evidence": [], **fields,
        }
        with self.store.connect() as conn:
            self._namespace(conn, ws, write=True)
            self._manual_scope_write(conn, ws)
            self._milestone(conn, ws, task["milestone_id"])
            # Dependencies are immutable and must already exist: cycles cannot be introduced.
            for dep in task["depends_on"]:
                self._task(conn, ws, dep)
            return self._save(conn, ws, task, actor, "create")

    def get(self, ws: str, task_id: str, *, history: bool = False) -> dict[str, Any]:
        with self.store.connect() as conn:
            self._namespace(conn, ws)
            task = self._task(conn, ws, task_id)
            out = {"ok": True, "task": task}
            if history:
                rows = conn.execute(
                    """SELECT version,actor,action,body,created_at FROM task_events
                    WHERE namespace_id=%s AND task_id=%s ORDER BY version DESC LIMIT 100""",
                    (ws, task_id),
                ).fetchall()
                out["events"] = [{**r, "created_at": r["created_at"].isoformat()} for r in rows]
            return out

    def list(self, ws: str, *, status: str | None = None, limit: int = 100, offset: int = 0,
             query: str = "", milestone_id: str | None = None) -> dict[str, Any]:
        if status is not None and status not in STATES:
            raise KsError("invalid_request", "status")
        integer(limit, "limit", 1, 200)
        integer(offset, "offset", 0, 1000000)
        with self.store.connect() as conn:
            self._namespace(conn, ws)
            rows = conn.execute(
                """SELECT id,version,body FROM namespace_tasks WHERE namespace_id=%s
                AND (%s::text IS NULL OR body->>'status'=%s)
                AND (%s::text IS NULL OR body->>'milestone_id'=%s)
                AND (strpos(lower(coalesce(body->>'title','')),lower(%s)) > 0
                     OR strpos(lower(coalesce(body->>'description','')),lower(%s)) > 0)
                ORDER BY (body->>'priority')::int,created_at,id LIMIT %s OFFSET %s""",
                (ws, status, status, milestone_id, milestone_id, query, query, limit, offset),
            ).fetchall()
        return {"ok": True, "tasks": [{"id": r["id"], "version": r["version"], **r["body"]} for r in rows]}

    def counts(self, namespaces: list[str]) -> dict[str, dict[str, int]]:
        with self.store.connect() as conn:
            rows = conn.execute(
                """SELECT namespace_id, body->>'status' AS status,count(*) AS count
                FROM namespace_tasks WHERE namespace_id=ANY(%s) GROUP BY 1,2""", (namespaces,),
            ).fetchall()
        counts: dict[str, dict[str, int]] = {ws: {} for ws in namespaces}
        for row in rows:
            counts[row["namespace_id"]][row["status"]] = row["count"]
        return counts

    def _version(self, task: dict[str, Any], expected: int) -> None:
        integer(expected, "expected_version", 1, 2147483647)
        if task["version"] != expected:
            raise KsError("task_conflict", "reread task before retry")

    def edit(self, ws: str, task_id: str, raw: dict[str, Any], *, expected: int, actor: str) -> dict[str, Any]:
        fields = self._fields(raw, creating=False)
        with self.store.connect() as conn:
            self._namespace(conn, ws, write=True)
            self._manual_scope_write(conn, ws)
            task = self._task(conn, ws, task_id)
            self._version(task, expected)
            if task["status"] not in {"backlog", "ready"}:
                raise KsError("task_conflict", "release task before changing scope")
            task.update(fields)
            self._milestone(conn, ws, task["milestone_id"])
            if task["status"] == "ready":
                self._ready(task)
            return self._save(conn, ws, task, actor, "edit")

    def _ready(self, task: dict[str, Any]) -> None:
        if not task["description"].strip() or not task["acceptance"]:
            raise KsError("task_conflict", "description and acceptance required for ready")

    def _checks(self, task: dict[str, Any], checks: Any) -> list[dict[str, Any]]:
        if not isinstance(checks, list) or len(checks) != len(task["acceptance"]):
            raise KsError("invalid_request", "one check per acceptance criterion required")
        result = []
        for i, check in enumerate(checks):
            if not isinstance(check, dict) or set(check) != {"criterion", "summary", "evidence"}:
                raise KsError("invalid_request", "check fields: criterion, summary, evidence")
            if type(check["criterion"]) is not int or check["criterion"] != i:
                raise KsError("invalid_request", "checks must follow zero-based acceptance order")
            result.append({"criterion": i, "summary": text(check["summary"], "check summary", 1000),
                           "evidence": strings(check["evidence"], "check evidence", required=True)})
        return result

    def recover(self, ws: str, task_id: str, *, expected: int, actor: str, note: str) -> dict[str, Any]:
        """Operator recovery fences old board writes; it does not stop external work."""
        note = text(note, "recovery reason")
        with self.store.connect() as conn:
            self._namespace(conn, ws, write=True)
            task = self._task(conn, ws, task_id)
            self._version(task, expected)
            if task["status"] not in {"in_progress", "review"}:
                raise KsError("task_conflict", "only an owned active task can be recovered")
            task.update(status="blocked", assignee=None, agent_id=None,
                        blocker=note, last_note=note, checks=[], review=None)
            return self._save(conn, ws, task, actor, "recover")

    def _deps_done(self, conn, ws: str, task: dict[str, Any]) -> bool:
        return all(self._task(conn, ws, dep)["status"] == "done" for dep in task["depends_on"])

    def claim(self, ws: str, *, actor: str, agent_id: str) -> dict[str, Any]:
        agent_id = text(agent_id, "agent_id", 128)
        with self.store.connect() as conn:
            self._namespace(conn, ws, write=True)
            # Lost claim replies can be recovered without taking a second task.
            owned = conn.execute(
                """SELECT id FROM namespace_tasks WHERE namespace_id=%s
                AND body->>'assignee'=%s AND body->>'agent_id'=%s
                AND body->>'status' IN ('in_progress','review') ORDER BY created_at,id LIMIT 1""",
                (ws, actor, agent_id),
            ).fetchone()
            if owned:
                return {"ok": True, "task": self._task(conn, ws, owned["id"]), "resumed": True}
            freeze = self._feature_freeze(conn, ws)
            rows = conn.execute(
                """SELECT t.id FROM namespace_tasks t LEFT JOIN task_milestones m
                ON m.namespace_id=t.namespace_id AND m.id=t.body->>'milestone_id'
                WHERE t.namespace_id=%s AND t.body->>'status'='ready'
                ORDER BY (m.body->>'position')::int NULLS LAST,
                    (t.body->>'priority')::int,t.created_at,t.id""", (ws,),
            ).fetchall()
            for row in rows:
                task = self._task(conn, ws, row["id"])
                if self._eligible_during_freeze(task, freeze) and self._deps_done(conn, ws, task):
                    task.update(status="in_progress", assignee=actor, agent_id=agent_id)
                    return self._save(conn, ws, task, actor, "claim")
            return {"ok": True, "task": None}

    def transition(self, ws: str, task_id: str, *, expected: int, actor: str,
                   agent_id: str, action: str, note: str = "", evidence: list[str] | None = None,
                   checks: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        agent_id = text(agent_id, "agent_id", 128)
        note = text(note, "note", required=False)
        evidence = strings(evidence or [], "evidence")
        with self.store.connect() as conn:
            self._namespace(conn, ws, write=True)
            task = self._task(conn, ws, task_id)
            self._version(task, expected)
            old = task["status"]
            # Review completion/rejection uses its own server-side scope at HTTP boundary.
            if task["assignee"] is not None and action not in {"complete", "reject"}:
                if (task["assignee"], task["agent_id"]) != (actor, agent_id):
                    raise KsError("task_owner_forbidden", "task belongs to another agent")
            allowed = {
                "ready": {"backlog", "blocked"}, "backlog": {"ready"},
                "block": {"in_progress"},
                "submit": {"in_progress"}, "reject": {"review"},
                "complete": {"review"}, "release": {"in_progress", "review"},
                "cancel": {"backlog", "ready", "in_progress", "blocked", "review"},
            }
            if old not in allowed.get(action, set()):
                raise KsError("task_conflict", "invalid transition")
            if old == "blocked" and action == "ready" and not note:
                raise KsError("invalid_request", "explain blocker resolution")
            if action in {"block", "submit", "reject", "complete", "release", "cancel"} and not note:
                raise KsError("invalid_request", "note required")
            if action in {"submit", "complete"} and not evidence:
                raise KsError("invalid_request", "evidence required")
            if checks is not None and action != "submit":
                raise KsError("invalid_request", "checks belong to submit")
            if action == "submit":
                task["checks"] = self._checks(task, checks)
                task["review"] = None
            if action == "complete":
                self._checks(task, task.get("checks"))
                task["review"] = {"actor": actor, "agent_id": agent_id, "note": note, "evidence": evidence}
            target = {"ready": "ready", "backlog": "backlog", "block": "blocked",
                      "submit": "review", "reject": "in_progress",
                      "complete": "done", "release": "ready", "cancel": "cancelled"}[action]
            if target == "ready":
                freeze = self._feature_freeze(conn, ws)
                if self._eligible_during_freeze(task, freeze):
                    self._ready(task)
                elif action == "release":
                    target = "backlog"
                else:
                    raise KsError("task_conflict", f"feature freeze {freeze['decision_id']}: task is not allowed")
            if action == "complete" and not self._deps_done(conn, ws, task):
                raise KsError("task_conflict", "dependency incomplete")
            task["status"] = target
            task["blocker"] = note if action == "block" else None
            task["last_note"] = note
            if action in {"submit", "complete"}:
                task["evidence"] = list(dict.fromkeys(task["evidence"] + evidence))
                if len(task["evidence"]) > 64:
                    raise KsError("invalid_request", "too many evidence references")
            if action == "complete":
                task["result"] = note
            if action == "release":
                task.update(assignee=None, agent_id=None, evidence=[], result=None, checks=[], review=None)
            if action == "block":
                task.update(assignee=None, agent_id=None)
            return self._save(conn, ws, task, actor, action)

    def milestone(self, ws: str, raw: dict[str, Any], *, milestone_id: str | None = None,
                  expected: int | None = None) -> dict[str, Any]:
        if not isinstance(raw, dict) or set(raw) != {"title", "goal", "position"}:
            raise KsError("invalid_request", "milestone fields: title, goal, position")
        body = {"title": text(raw["title"], "title", 256), "goal": text(raw["goal"], "goal"),
                "position": integer(raw["position"], "position", 0, 1000000)}
        with self.store.connect() as conn:
            self._namespace(conn, ws, write=True)
            self._manual_scope_write(conn, ws)
            if milestone_id is None:
                milestone_id, version = "milestone-" + uuid.uuid4().hex, 1
            else:
                self._milestone(conn, ws, milestone_id)
                row = conn.execute("SELECT version FROM task_milestones WHERE namespace_id=%s AND id=%s",
                                   (ws, milestone_id)).fetchone()
                self._version(row, expected)
                version = row["version"] + 1
            conn.execute(
                """INSERT INTO task_milestones(namespace_id,id,version,body) VALUES (%s,%s,%s,%s)
                ON CONFLICT (namespace_id,id) DO UPDATE SET version=EXCLUDED.version,body=EXCLUDED.body""",
                (ws, milestone_id, version, Json(body)),
            )
        return {"ok": True, "milestone": {"id": milestone_id, "version": version, **body}}

    def roadmap(self, ws: str) -> dict[str, Any]:
        with self.store.connect() as conn:
            self._namespace(conn, ws)
            freeze = self._feature_freeze(conn, ws)
            rows = conn.execute(
                """SELECT m.id,m.version,m.body,
                count(t.id)::int AS total,
                count(t.id) FILTER (WHERE t.body->>'status'='done')::int AS done,
                count(t.id) FILTER (WHERE t.body->>'status'='blocked')::int AS blocked
                FROM task_milestones m LEFT JOIN namespace_tasks t
                ON t.namespace_id=m.namespace_id AND t.body->>'milestone_id'=m.id
                WHERE m.namespace_id=%s GROUP BY m.namespace_id,m.id
                ORDER BY (m.body->>'position')::int,m.id""", (ws,),
            ).fetchall()
        result = {"ok": True, "milestones": [
            {"id": r["id"], "version": r["version"], **r["body"],
             "total": r["total"], "done": r["done"], "blocked": r["blocked"],
             "complete": r["total"] > 0 and r["done"] == r["total"]} for r in rows]}
        if freeze is not None:
            result["feature_freeze"] = freeze
        return result
