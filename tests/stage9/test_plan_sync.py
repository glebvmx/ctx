"""Git plan import: stable identity, OCC, replay and task lifecycle boundaries."""

from copy import deepcopy

import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Json

from ks.errors import KsError
from ks.http_app import create_app
from ks.http_auth import PrincipalStore
from ks.plan_sync import PlanSync, _hash
from ks.store import Store
from ks.tasks import TaskBoard


WS = "sample"


def test_historical_replay_uses_original_source_when_digests_collide(sync):
    current = plan()
    original = PlanSync.validate({**current, "namespace": "former"})
    original_sha = _hash(original)
    legacy = dict(original)
    legacy["workspace"] = legacy.pop("namespace")
    legacy_sha = _hash(legacy)
    original_commit, current_commit = "a" * 40, "b" * 40
    source = PlanSync._source(original, original_commit)
    receipt = {"namespace": "former", "revision": 1, "content_sha": legacy_sha}

    with sync.store.connect() as conn:
        conn.execute(
            """INSERT INTO namespace_plan_imports
            (namespace_id, revision, content_sha, source, actor, receipt, replay_sha)
            VALUES (%s, 1, %s, %s, 'ci', %s, %s)""",
            (WS, legacy_sha, Json(source), Json(receipt), original_sha),
        )
        conn.execute("ALTER TABLE namespace_plan_imports DROP COLUMN renamed_replay_sha")

    latest = _hash(PlanSync.validate(current))
    bundle = [{"source": source, "plan": legacy}]
    with sync.store.connect() as conn:
        conn.execute(
            """INSERT INTO namespace_plan_imports
            (namespace_id, revision, content_sha, source, actor, receipt, replay_sha)
            VALUES (%s, 2, %s, %s, 'ci', %s, %s)""",
            (WS, latest, Json(PlanSync._source(current, current_commit)),
             Json({"revision": 2, "content_sha": latest}), latest),
        )
    assert sync.migrate(bundle) == sync.migrate(bundle)
    assert sync.preview(WS, current, source_commit=original_commit)["preview"]["content_sha"] == legacy_sha
    assert sync.apply(WS, current, expected_revision=0, source_commit=original_commit, actor="ci") == {
        **receipt, "replayed": True,
    }
    assert sync.apply(WS, current, expected_revision=0, source_commit=current_commit, actor="ci")["revision"] == 2
    with pytest.raises(KsError, match="original Git source and commit"):
        sync.apply(WS, current, expected_revision=1, source_commit="c" * 40, actor="ci")
    with sync.store.connect() as conn:
        rows = conn.execute("SELECT revision, content_sha FROM namespace_plan_imports ORDER BY revision").fetchall()
    assert rows == [{"revision": 1, "content_sha": legacy_sha}, {"revision": 2, "content_sha": latest}]


def plan() -> dict:
    return {
        "schema_version": 1,
        "namespace": WS,
        "source": {
            "project": "sample-org/sample",
            "path": "docs/planning/project.yaml",
        },
        "milestones": [
            {"id": "SR-M1", "title": "Boundaries", "goal": "separate fleet and routing", "position": 0},
        ],
        "tasks": [
            {
                "id": "SR-001", "title": "Define repository boundary",
                "description": "Keep routing on the router and move provider lifecycle out.",
                "acceptance": ["Ownership is explicit", "Migration has rollback"],
                "priority": 0, "milestone": "SR-M1", "depends_on": [],
                "repositories": ["sample-org/sample", "sample-org/widget-support"],
            },
            {
                "id": "SR-002", "title": "Move discovery",
                "description": "Move provider discovery behind the fleet registry.",
                "acceptance": ["No provider code remains in router delivery"],
                "priority": 1, "milestone": "SR-M1", "depends_on": ["SR-001"],
                "repositories": ["sample-org/widget-support"],
            },
        ],
    }


@pytest.fixture
def sync(isolated_dsn):
    store = Store(isolated_dsn)
    store.migrate_namespaces(additional_namespaces=("sample", "extra", "ctx"))
    TaskBoard(store).migrate()
    plans = PlanSync(store)
    plans.migrate()
    return plans


def test_validate_rejects_unknown_dependency_cycle_and_status():
    bad = plan()
    bad["tasks"][0]["depends_on"] = ["MISSING"]
    with pytest.raises(KsError, match="unknown task dependencies"):
        PlanSync.validate(bad)
    bad = plan()
    bad["tasks"][0]["depends_on"] = ["SR-002"]
    with pytest.raises(KsError, match="dependency cycle"):
        PlanSync.validate(bad)
    bad = plan()
    bad["tasks"][0]["status"] = "done"
    with pytest.raises(KsError, match="task fields"):
        PlanSync.validate(bad)


def test_apply_is_atomic_idempotent_and_preserves_lifecycle(sync):
    preview = sync.preview(WS, plan(), source_commit="a" * 40)["preview"]
    assert preview["revision"] == 0 and len(preview["actions"]) == 3
    receipt = sync.apply(WS, plan(), expected_revision=0, source_commit="a" * 40, actor="gitlab-ci")
    assert receipt["revision"] == 1 and not receipt["replayed"]
    replay = sync.apply(WS, plan(), expected_revision=0, source_commit="a" * 40, actor="gitlab-ci")
    assert replay["revision"] == 1 and replay["replayed"]
    status = sync.status(WS)
    assert status["plan"]["revision"] == 1
    assert {task["source_id"] for task in status["tasks"]} == {"SR-001", "SR-002"}
    first = sync.board.get(WS, "task-SR-001")["task"]
    ready = sync.board.transition(WS, first["id"], expected=first["version"], actor="engineer",
                                  agent_id="chat-1", action="ready")["task"]
    claimed = sync.board.claim(WS, actor="engineer", agent_id="chat-1")["task"]
    assert claimed["id"] == ready["id"] and claimed["status"] == "in_progress"
    assert sync.board.claim(WS, actor="other", agent_id="chat-2")["task"] is None


def test_feature_freeze_blocks_new_work_and_survives_replay(sync):
    before = plan()
    before["tasks"][1]["depends_on"] = []
    sync.apply(WS, before, expected_revision=0, source_commit="a" * 40, actor="ci")
    worker = {"actor": "engineer", "agent_id": "chat-1"}

    def transition(source_id, action, **kwargs):
        task = sync.board.get(WS, "task-" + source_id)["task"]
        return sync.board.transition(WS, task["id"], expected=task["version"],
                                     action=action, **worker, **kwargs)["task"]

    transition("SR-001", "ready")
    transition("SR-002", "ready")
    previous_history = sync.board.get(WS, "task-SR-001", history=True)
    frozen = deepcopy(before)
    frozen["feature_freeze"] = {"active": True, "decision_id": "FREEZE-1",
                                "allowed_tasks": {"SR-002": "Production regression"}}

    # A claim after preview must make apply fail under the same lock used by claim.
    assert not sync.preview(WS, frozen, source_commit="b" * 40)["preview"]["conflicts"]
    assert sync.board.claim(WS, **worker)["task"]["id"] == "task-SR-001"
    assert sync.preview(WS, frozen, source_commit="b" * 40)["preview"]["conflicts"] == [
        {"id": "SR-001", "reason": "feature_freeze_active_task"},
    ]
    with pytest.raises(KsError, match="feature_freeze_active_task"):
        sync.apply(WS, frozen, expected_revision=1, source_commit="b" * 40, actor="ci")
    transition("SR-001", "release", note="Defer feature")
    released_history = sync.board.get(WS, "task-SR-001", history=True)
    assert released_history["events"][2:] == previous_history["events"]

    sync.apply(WS, frozen, expected_revision=1, source_commit="b" * 40, actor="ci")
    assert sync.status(WS)["plan"]["feature_freeze"] == frozen["feature_freeze"]
    assert sync.board.roadmap(WS)["feature_freeze"] == frozen["feature_freeze"]
    assert sync.board.get(WS, "task-SR-001", history=True) == released_history
    assert sync.board.claim(WS, **worker)["task"]["id"] == "task-SR-002"
    assert transition("SR-002", "release", note="Return fix to queue")["status"] == "ready"
    transition("SR-001", "backlog")
    with pytest.raises(KsError, match="feature freeze FREEZE-1"):
        transition("SR-001", "ready")
    assert "feature_freeze" not in sync.board.roadmap("example")

    thawed = deepcopy(before)
    thawed["feature_freeze"] = {"active": False, "decision_id": "FREEZE-2", "allowed_tasks": {}}
    sync.apply(WS, thawed, expected_revision=2, source_commit="c" * 40, actor="ci")
    transition("SR-001", "ready")
    assert sync.apply(WS, frozen, expected_revision=1, source_commit="b" * 40, actor="ci")["replayed"]
    assert sync.status(WS)["plan"]["feature_freeze"] == thawed["feature_freeze"]
    frozen["feature_freeze"]["decision_id"] = "FREEZE-3"
    sync.apply(WS, frozen, expected_revision=3, source_commit="d" * 40, actor="ci")
    assert sync.status(WS)["plan"]["feature_freeze"] == frozen["feature_freeze"]
    assert sync.board.claim(WS, **worker)["task"]["id"] == "task-SR-002"


def test_feature_freeze_validates_allowlist_and_requires_explicit_thaw(sync):
    initial = plan()
    frozen = deepcopy(initial)
    frozen["feature_freeze"] = {"active": True, "decision_id": "FREEZE-1", "allowed_tasks": {"UNKNOWN": "reason"}}
    with pytest.raises(KsError, match="unknown task"):
        PlanSync.validate(frozen)
    frozen["feature_freeze"]["allowed_tasks"] = {}
    sync.apply(WS, frozen, expected_revision=0, source_commit="a" * 40, actor="ci")
    assert sync.preview(WS, initial, source_commit="b" * 40)["preview"]["conflicts"] == [
        {"id": "feature_freeze", "reason": "explicit_decision_required"},
    ]
    frozen["feature_freeze"]["active"] = False
    assert sync.preview(WS, frozen, source_commit="b" * 40)["preview"]["conflicts"] == [
        {"id": "feature_freeze", "reason": "decision_id_already_used"},
    ]


def test_scope_changes_conflict_and_removal_is_never_implicit(sync):
    sync.apply(WS, plan(), expected_revision=0, source_commit="a" * 40, actor="gitlab-ci")
    with pytest.raises(KsError, match="plan_managed"):
        sync.board.create(WS, {"title": "manual"}, actor="engineer")
    first = sync.board.get(WS, "task-SR-001")["task"]
    first = sync.board.transition(WS, first["id"], expected=first["version"], actor="engineer",
                                  agent_id="chat-1", action="ready")["task"]
    sync.board.claim(WS, actor="engineer", agent_id="chat-1")
    changed = deepcopy(plan())
    changed["tasks"][0]["title"] = "Changed during work"
    assert sync.preview(WS, changed, source_commit="b" * 40)["preview"]["conflicts"] == [
        {"id": "SR-001", "reason": "active_status:in_progress"}]
    with pytest.raises(KsError, match="plan_conflict"):
        sync.apply(WS, changed, expected_revision=1, source_commit="b" * 40, actor="gitlab-ci")
    removed = deepcopy(plan())
    removed["tasks"].pop()
    assert {c["reason"] for c in sync.preview(WS, removed, source_commit="c" * 40)["preview"]["conflicts"]} == {
        "removal_forbidden"}


def test_dependency_update_with_new_tasks_controls_claim(sync):
    sync.apply(WS, plan(), expected_revision=0, source_commit="a" * 40, actor="gitlab-ci")
    changed = deepcopy(plan())
    prerequisite = deepcopy(changed["tasks"][0])
    prerequisite.update(id="SR-003", title="New prerequisite")
    changed["tasks"][0]["depends_on"] = ["SR-003"]
    changed["tasks"][1]["depends_on"] = ["SR-001", "SR-003"]
    changed["tasks"].append(prerequisite)
    preview = sync.preview(WS, changed, source_commit="b" * 40)["preview"]
    assert preview["conflicts"] == []
    receipt = sync.apply(WS, changed, expected_revision=1, source_commit="b" * 40, actor="gitlab-ci")
    assert receipt["revision"] == 2
    assert sync.apply(WS, changed, expected_revision=1, source_commit="b" * 40, actor="gitlab-ci")["replayed"]
    history = sync.board.get(WS, "task-SR-001", history=True)
    assert history["task"]["depends_on"] == ["task-SR-003"]
    assert [event["action"] for event in history["events"]] == ["plan_import", "plan_import"]
    assert sync.board.get(WS, "task-SR-002")["task"]["depends_on"] == ["task-SR-001", "task-SR-003"]

    dependent = history["task"]
    sync.board.transition(WS, dependent["id"], expected=dependent["version"], actor="engineer",
                          agent_id="worker", action="ready")
    assert sync.board.claim(WS, actor="engineer", agent_id="worker")["task"] is None
    prerequisite = sync.board.get(WS, "task-SR-003")["task"]
    sync.board.transition(WS, prerequisite["id"], expected=prerequisite["version"], actor="engineer",
                          agent_id="worker", action="ready")
    claimed = sync.board.claim(WS, actor="engineer", agent_id="worker")["task"]
    assert claimed["id"] == "task-SR-003"
    checks = [{"criterion": i, "summary": "verified", "evidence": ["test"]}
              for i, _ in enumerate(claimed["acceptance"])]
    review = sync.board.transition(WS, claimed["id"], expected=claimed["version"], actor="engineer",
                                   agent_id="worker", action="submit", note="done", evidence=["test"],
                                   checks=checks)["task"]
    sync.board.transition(WS, review["id"], expected=review["version"], actor="reviewer",
                          agent_id="reviewer", action="complete", note="verified", evidence=["review"])
    assert sync.board.claim(WS, actor="engineer", agent_id="worker")["task"]["id"] == dependent["id"]


def test_dependency_replacement_and_claim_between_preview_and_apply(sync):
    sync.apply(WS, plan(), expected_revision=0, source_commit="a" * 40, actor="gitlab-ci")
    task = sync.board.get(WS, "task-SR-002")["task"]
    sync.board.transition(WS, task["id"], expected=task["version"], actor="engineer",
                          agent_id="worker", action="ready")
    changed = deepcopy(plan())
    prerequisite = deepcopy(changed["tasks"][0])
    prerequisite.update(id="SR-003", title="Replacement prerequisite")
    changed["tasks"].append(prerequisite)
    changed["tasks"][1]["depends_on"] = ["SR-003"]
    sync.apply(WS, changed, expected_revision=1, source_commit="b" * 40, actor="gitlab-ci")
    assert sync.board.get(WS, task["id"])["task"]["depends_on"] == ["task-SR-003"]
    changed = deepcopy(changed)
    changed["tasks"][1]["depends_on"] = []
    sync.apply(WS, changed, expected_revision=2, source_commit="c" * 40, actor="gitlab-ci")
    assert sync.board.get(WS, task["id"])["task"]["depends_on"] == []
    replacement = deepcopy(changed)
    prerequisite = deepcopy(changed["tasks"][0])
    prerequisite.update(id="SR-004", title="Another prerequisite")
    replacement["tasks"].append(prerequisite)
    replacement["tasks"][1]["depends_on"] = ["SR-004"]
    assert sync.preview(WS, replacement, source_commit="d" * 40)["preview"]["conflicts"] == []
    claimed = sync.board.claim(WS, actor="engineer", agent_id="worker")["task"]
    assert claimed["id"] == "task-SR-002"
    with pytest.raises(KsError, match="plan_conflict"):
        sync.apply(WS, replacement, expected_revision=3, source_commit="d" * 40, actor="gitlab-ci")
    assert sync.status(WS)["plan"]["revision"] == 3
    assert sync.board.get(WS, task["id"])["task"]["depends_on"] == []
    assert {item["source_id"] for item in sync.status(WS)["tasks"]} == {"SR-001", "SR-002", "SR-003"}


def test_http_uses_dedicated_sync_scope(sync):
    principals = PrincipalStore.from_plain({
        "sync": {"id": "gitlab-ci", "namespaces": [WS], "scopes": ["tasks:sync", "tasks:read"]},
        "writer": {"id": "engineer", "namespaces": [WS], "scopes": ["tasks:write", "tasks:read"]},
        "foreign": {"id": "foreign", "namespaces": ["example"], "scopes": ["tasks:sync"]},
    })
    headers = lambda token: {"Authorization": "Bearer " + token}
    path = f"/v1/namespaces/{WS}/plan"
    with TestClient(create_app(sync.store.dsn, principals)) as client:
        frozen = plan()
        frozen["feature_freeze"] = {"active": True, "decision_id": "FREEZE-1", "allowed_tasks": {}}
        body = {"source_commit": "a" * 40, "plan": frozen}
        assert client.post(path + "/preview", json=body, headers=headers("writer")).status_code == 403
        assert client.post(path + "/preview", json=body, headers=headers("foreign")).status_code == 403
        preview = client.post(path + "/preview", json=body, headers=headers("sync"))
        assert preview.status_code == 200 and preview.json()["preview"]["revision"] == 0
        applied = client.post(path + "/apply", json={"expected_revision": 0, **body}, headers=headers("sync"))
        assert applied.status_code == 200 and applied.json()["revision"] == 1
        snapshot = client.get(path + "/status", headers=headers("writer"))
        assert snapshot.status_code == 200
        assert snapshot.json()["plan"]["feature_freeze"] == frozen["feature_freeze"]
        thaw = deepcopy(frozen)
        thaw["feature_freeze"].update(active=False, decision_id="FREEZE-2")
        response = client.post(path + "/apply", json={"expected_revision": 1, "source_commit": "d" * 40,
                                                       "plan": thaw}, headers=headers("writer"))
        assert response.status_code == 403
        stale = deepcopy(plan())
        stale["tasks"][0]["title"] = "new title"
        response = client.post(path + "/apply", json={"expected_revision": 0,
            "source_commit": "d" * 40, "plan": stale}, headers=headers("sync"))
        assert response.status_code == 409 and response.json()["error"]["code"] == "plan_conflict"


def test_rename_source_preserves_claim_and_history_and_rollback_uses_new_plan(sync):
    original = plan()
    old_project = original["source"]["project"]
    sync.apply(WS, original, expected_revision=0, source_commit="a" * 40, actor="gitlab-ci")
    first = sync.board.get(WS, "task-SR-001")["task"]
    sync.board.transition(WS, first["id"], expected=first["version"], actor="engineer",
                          agent_id="chat-1", action="ready")
    sync.board.claim(WS, actor="engineer", agent_id="chat-1")
    before = sync.board.get(WS, "task-SR-001", history=True)
    renamed = deepcopy(original)
    renamed["source"]["project"] = "sample-org/widget-core"
    preview = sync.preview(WS, renamed, source_commit="b" * 40)["preview"]
    assert preview["conflicts"] == [] and preview["actions"] == []
    receipt = sync.apply(WS, renamed, expected_revision=1, source_commit="b" * 40, actor="gitlab-ci")
    assert receipt["revision"] == 2 and receipt["source"]["project"] == renamed["source"]["project"]
    assert sync.board.get(WS, "task-SR-001", history=True) == before
    assert sync.provenance(WS)["source"] == receipt["source"]

    # An exact old plan is an idempotent historical replay, not a rollback.
    replay = sync.apply(WS, original, expected_revision=2, source_commit="c" * 40, actor="gitlab-ci")
    assert replay["replayed"] and sync.provenance(WS)["source"] == receipt["source"]

    rollback = deepcopy(original)
    rollback["tasks"].append({
        "id": "SR-ROLLBACK", "title": "Recover renamed project path",
        "description": "Record the path rollback and complete its consumer checks.",
        "acceptance": ["Old project path and consumers are verified"], "priority": 1,
        "milestone": "SR-M1", "depends_on": [], "repositories": [old_project],
    })
    preview = sync.preview(WS, rollback, source_commit="d" * 40)["preview"]
    assert preview["revision"] == 2 and preview["conflicts"] == []
    assert preview["actions"] == [{"id": "SR-ROLLBACK", "kind": "task", "action": "create"}]
    restored = sync.apply(WS, rollback, expected_revision=2, source_commit="d" * 40, actor="gitlab-ci")
    assert restored["revision"] == 3 and not restored["replayed"]
    assert sync.provenance(WS)["source"]["project"] == old_project
    assert sync.board.get(WS, "task-SR-001", history=True) == before
    with sync.store.connect() as conn:
        rows = conn.execute("SELECT revision, source FROM namespace_plan_imports WHERE namespace_id=%s ORDER BY revision", (WS,)).fetchall()
    assert [r["source"]["project"] for r in rows] == [old_project, renamed["source"]["project"], old_project]
