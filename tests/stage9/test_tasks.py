"""Real PostgreSQL board contracts: competing agents, recovery, ACLs and closure."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from ks.errors import KsError
from ks.http_app import create_app
from ks.http_auth import PrincipalStore
from ks.store import Store
from ks.tasks import TaskBoard

WS = "extra"


@pytest.fixture
def board(isolated_dsn):
    store = Store(isolated_dsn)
    store.migrate_workspaces(additional_workspaces=("sample", "extra", "ctx"))
    board = TaskBoard(store)
    board.migrate()
    return board


def create(board, **fields):
    return board.create(WS, {"title": "Implement", "description": "A bounded scope",
                            "acceptance": ["observable success and failure"], **fields}, actor="engineer")["task"]


def step(board, task, action, actor="engineer", agent="worker", **kwargs):
    if action == "submit" and "checks" not in kwargs:
        kwargs["checks"] = [{"criterion": i, "summary": "fixture criterion verified", "evidence": ["fixture-test"]}
                            for i, _ in enumerate(task["acceptance"])]
    return board.transition(WS, task["id"], expected=task["version"], action=action,
                            actor=actor, agent_id=agent, **kwargs)["task"]


def ready(board, **fields):
    return step(board, create(board, **fields), "ready")


def test_claim_race_and_lost_reply_recovery(board):
    first = ready(board)
    with ThreadPoolExecutor(2) as pool:
        claims = list(pool.map(lambda a: board.claim(WS, actor="engineer", agent_id=a), ["a", "b"]))
    taken = [r["task"] for r in claims if r["task"]]
    assert len(taken) == 1
    task = taken[0]
    assert task["id"] == first["id"] and task["status"] == "in_progress"
    ready(board)
    recovered = board.claim(WS, actor="engineer", agent_id=task["agent_id"])
    assert recovered["resumed"] and recovered["task"] == task
    with pytest.raises(KsError, match="task_owner_forbidden"):
        step(board, task, "block", agent="other", note="waiting")
    assert len(board.get(WS, task["id"], history=True)["events"]) == 3


@pytest.mark.parametrize("checks", [None, [], [{"criterion": 1, "summary": "wrong", "evidence": ["test"]}],
                                    [{"criterion": 0, "summary": "no evidence", "evidence": []}]])
def test_submit_requires_complete_criterion_evidence(board, checks):
    ready(board)
    task = board.claim(WS, actor="engineer", agent_id="worker")["task"]
    with pytest.raises(KsError, match="invalid_request"):
        step(board, task, "submit", note="implemented", evidence=["MR"], checks=checks)
    assert board.get(WS, task["id"])["task"] == task


def test_recovery_fences_stale_owner_and_preserves_audit(board):
    ready(board)
    old = board.claim(WS, actor="engineer", agent_id="lost-worker")["task"]
    recovered = board.recover(WS, old["id"], expected=old["version"], actor="operator", note="old worker stopped; local state lost")["task"]
    assert recovered["status"] == "blocked" and recovered["agent_id"] is None
    assert board.claim(WS, actor="engineer", agent_id="new-worker")["task"] is None
    with pytest.raises(KsError, match="task_conflict"):
        step(board, old, "release", agent="lost-worker", note="late response")
    step(board, recovered, "ready", note="operator reconciled branch and verified old worker stopped")
    new = board.claim(WS, actor="engineer", agent_id="new-worker")["task"]
    assert new["id"] == old["id"]
    events = board.get(WS, old["id"], history=True)["events"]
    assert next(e for e in events if e["action"] == "recover")["actor"] == "operator"


def test_recovery_requires_scope_and_workspace(board):
    ready(board)
    task = board.claim(WS, actor="engineer", agent_id="lost")["task"]
    principals = PrincipalStore.from_plain({
        "writer": {"id": "engineer", "workspaces": [WS], "scopes": ["tasks:write"]},
        "operator": {"id": "operator", "workspaces": [WS], "scopes": ["tasks:recover"]},
        "foreign": {"id": "foreign", "workspaces": ["sample"], "scopes": ["tasks:recover"]},
    })
    with TestClient(create_app(board.store.dsn, principals)) as client:
        url = f"/v1/workspaces/{WS}/tasks/{task['id']}/recover"
        body = {"expected_version": task["version"], "note": "lost executor stopped"}
        for token in ("writer", "foreign"):
            assert client.post(url, json=body, headers={"Authorization": "Bearer " + token}).status_code == 403
        assert client.post(url, json=body, headers={"Authorization": "Bearer operator"}).status_code == 200
        assert client.post(url, json=body, headers={"Authorization": "Bearer operator"}).status_code == 409


def test_versions_scope_and_readiness(board):
    task = create(board, acceptance=[])
    with pytest.raises(KsError, match="task_conflict"):
        step(board, task, "ready")
    edited = board.edit(WS, task["id"], {"acceptance": ["pass"]}, expected=1, actor="engineer")["task"]
    with pytest.raises(KsError, match="task_conflict"):
        step(board, task, "ready")
    task = step(board, edited, "ready")
    task = board.claim(WS, actor="engineer", agent_id="worker")["task"]
    with pytest.raises(KsError, match="task_conflict"):
        board.edit(WS, task["id"], {"description": "scope creep"}, expected=task["version"], actor="engineer")
    with pytest.raises(KsError, match="invalid_request"):
        board.edit(WS, task["id"], {"depends_on": []}, expected=task["version"], actor="engineer")
    with pytest.raises(KsError, match="task_conflict"):
        step(board, task, "complete", note="green", evidence=["CI"])


def test_full_engineering_lifecycle_and_roadmap(board):
    milestone = board.milestone(WS, {"title": "MVP", "goal": "real usable board", "position": 0})["milestone"]
    assert not board.roadmap(WS)["milestones"][0]["complete"]  # empty ≠ done
    ready(board, milestone_id=milestone["id"])
    task = board.claim(WS, actor="engineer", agent_id="worker")["task"]
    with pytest.raises(KsError, match="evidence required"):
        step(board, task, "submit", note="implemented")
    review = step(board, task, "submit", note="implementation + tests", evidence=["MR", "test report"])
    with pytest.raises(KsError, match="note required"):
        step(board, review, "complete", actor="reviewer", evidence=["review"])
    rejected = step(board, review, "reject", actor="reviewer", note="missing failure case")
    review = step(board, rejected, "submit", note="failure case verified", evidence=["test report 2"])
    done = step(board, review, "complete", actor="reviewer", note="criteria checked; MR merged", evidence=["review"])
    assert done["status"] == "done" and done["result"] == "criteria checked; MR merged"
    assert "test report 2" in done["evidence"]
    roadmap = board.roadmap(WS)["milestones"][0]
    assert roadmap["complete"] and roadmap["total"] == roadmap["done"] == 1
    with pytest.raises(KsError, match="task_conflict"):
        step(board, done, "release", note="try again")
    history = board.get(WS, done["id"], history=True)["events"]
    assert [r["action"] for r in history] == ["complete", "submit", "reject", "submit", "claim", "ready", "create"]
    assert history[0]["actor"] == "reviewer"


def test_dependencies_and_milestone_order(board):
    later = board.milestone(WS, {"title": "later", "goal": "two", "position": 2})["milestone"]["id"]
    earlier = board.milestone(WS, {"title": "first", "goal": "one", "position": 1})["milestone"]["id"]
    prerequisite = ready(board, priority=3, milestone_id=earlier)
    dependent = ready(board, priority=0, milestone_id=earlier, depends_on=[prerequisite["id"]])
    low = ready(board, priority=0, milestone_id=later)
    task = board.claim(WS, actor="engineer", agent_id="worker")["task"]
    assert task["id"] == prerequisite["id"]
    other = board.claim(WS, actor="engineer", agent_id="second")["task"]
    assert other["id"] == low["id"]  # blocked dependency not stolen
    task = step(board, task, "submit", note="done", evidence=["MR"])
    step(board, task, "complete", actor="reviewer", note="verified", evidence=["review"])
    assert board.claim(WS, actor="engineer", agent_id="worker")["task"]["id"] == dependent["id"]
    with pytest.raises(KsError, match="not_found"):
        create(board, depends_on=["unknown"])
    with pytest.raises(KsError, match="not_found"):
        board.create("sample", {"title": "cross workspace", "depends_on": [prerequisite["id"]]}, actor="engineer")


def test_block_then_continue_and_explicit_unblock(board):
    ready(board, priority=0)
    second = ready(board, priority=1)
    task = board.claim(WS, actor="engineer", agent_id="worker")["task"]
    blocked = step(board, task, "block", note="needs production window")
    assert blocked["blocker"] and blocked["assignee"] is None
    assert board.claim(WS, actor="engineer", agent_id="worker")["task"]["id"] == second["id"]
    with pytest.raises(KsError, match="explain blocker resolution"):
        step(board, blocked, "ready")
    unblocked = step(board, blocked, "ready", note="window granted separately")
    assert unblocked["status"] == "ready" and unblocked["blocker"] is None


def test_transaction_rollback_on_event_failure(board):
    task = ready(board)
    with board.store.connect() as conn:
        conn.execute("""CREATE FUNCTION fail_task_event() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'test rollback'; END $$""")
        conn.execute("CREATE TRIGGER fail_task_event BEFORE INSERT ON task_events FOR EACH ROW EXECUTE FUNCTION fail_task_event()")
    with pytest.raises(Exception, match="test rollback"):
        board.claim(WS, actor="engineer", agent_id="worker")
    assert board.get(WS, task["id"])["task"] == task


def test_migration_is_additive_and_idempotent(board):
    ready(board)
    before = board.list(WS)
    with board.store.connect() as conn:
        conn.execute("""INSERT INTO corpora(corpus_id,manifest_json,status,gates,workspace_id)
        VALUES ('sentinel','{}','active','passed',%s)""", (WS,))
        conn.execute("UPDATE workspace_pointer SET active_corpus_id='sentinel' WHERE workspace_id=%s", (WS,))
        conn.execute("INSERT INTO blobs VALUES ('sentinel','repo','sha','source.py','content',1)")
        old = conn.execute("SELECT * FROM workspace_pointer ORDER BY workspace_id").fetchall()
        old_corpora = conn.execute("SELECT * FROM corpora").fetchall()
        old_blobs = conn.execute("SELECT * FROM blobs").fetchall()
    board.migrate()
    board.migrate()
    assert board.list(WS) == before
    with board.store.connect() as conn:
        assert conn.execute("SELECT * FROM workspace_pointer ORDER BY workspace_id").fetchall() == old
        assert conn.execute("SELECT * FROM corpora").fetchall() == old_corpora
        assert conn.execute("SELECT * FROM blobs").fetchall() == old_blobs


def test_http_auth_review_and_validation(board):
    principals = PrincipalStore.from_plain({
        "old": {"id": "old", "workspaces": [WS], "scopes": ["context:read", "context:write"]},
        "writer": {"id": "engineer", "workspaces": [WS], "scopes": ["tasks:read", "tasks:write"]},
        "reader": {"id": "reader", "workspaces": [WS], "scopes": ["tasks:read"]},
        "reviewer": {"id": "reviewer", "workspaces": [WS], "scopes": ["tasks:read", "tasks:review"]},
        "other": {"id": "other", "workspaces": ["sample"], "scopes": ["tasks:read", "tasks:write"]},
    })
    path = f"/v1/workspaces/{WS}/tasks"
    headers = lambda token: {"Authorization": "Bearer " + token}
    with TestClient(create_app(board.store.dsn, principals)) as client:
        assert client.get(path).status_code == 401
        assert client.get(path, headers=headers("old")).status_code == 403
        assert client.get(path, headers=headers("other")).status_code == 403
        assert client.post(path, json={"title": "no"}, headers=headers("reader")).status_code == 403
        # Compatibility: X-KS-Workspace is ignored as a client label, never a grant.
        assert client.get(path, headers={**headers("writer"), "X-KS-Workspace": "sample"}).status_code == 200
        assert client.get("/v1/workspaces/sample/tasks", headers={**headers("writer"), "X-KS-Workspace": WS}).status_code == 403
        invalid = client.post(path, json={"title": "t", "status": "done"}, headers=headers("writer"))
        assert invalid.status_code == 400
        task = client.post(path, json={"title": "contract", "description": "scope", "acceptance": ["pass"]}, headers=headers("writer")).json()["task"]
        url = path + "/" + task["id"] + "/transitions"
        def change(action, version, who="writer", **extra):
            return client.post(url, json={"action": action, "expected_version": version, "agent_id": "worker", **extra}, headers=headers(who))
        assert change("ready", True).status_code == 400
        assert change("ready", 1).status_code == 200
        stale = change("backlog", 1)
        assert stale.status_code == 409 and stale.json()["error"]["code"] == "task_conflict"
        assert client.post(path + "/claim", json={"agent_id": "worker"}, headers=headers("writer")).status_code == 200
        assert change("submit", 3, note="tested", evidence=["MR"],
                      checks=[{"criterion": 0, "summary": "pass checked", "evidence": ["test"]}]).status_code == 200
        assert change("complete", 4, note="reviewed", evidence=["review"]).status_code == 403
        assert change("complete", 4, "reviewer", note="reviewed", evidence=["review"]).status_code == 200
        assert client.get(path + "/" + task["id"] + "?history=true", headers=headers("reader")).json()["task"]["status"] == "done"
        assert client.get(path + "?status=wrong", headers=headers("reader")).status_code == 400


def test_roadmap_edit_occ_and_http(board):
    principal = PrincipalStore.from_plain({"t": {"id": "writer", "workspaces": [WS], "scopes": ["tasks:read", "tasks:write"]}})
    path = f"/v1/workspaces/{WS}/roadmap"
    headers = {"Authorization": "Bearer t"}
    with TestClient(create_app(board.store.dsn, principal)) as client:
        raw = {"title": "MVP", "goal": "one", "position": 1}
        m = client.post(path, json=raw, headers=headers).json()["milestone"]
        payload = {"expected_version": 1, "fields": {**raw, "position": 0}}
        assert client.put(path + "/" + m["id"], json=payload, headers=headers).status_code == 200
        assert client.put(path + "/" + m["id"], json=payload, headers=headers).status_code == 409
        got = client.get(path, headers=headers).json()["milestones"][0]
        assert got["position"] == 0 and got["version"] == 2
        assert client.post(path, json={**raw, "position": False}, headers=headers).status_code == 400


def test_cli_routes_and_no_blind_write_retry(monkeypatch, tmp_path, capsys):
    from ks import task_cli
    calls = []
    class FakeHTTP:
        def __init__(self, **kwargs):
            assert kwargs["retries"] == 1
        def _request(self, method, path, body):
            calls.append((method, path, body))
            return 200, {"ok": True, "task": None}
    monkeypatch.setattr(task_cli, "ContextWorkflow", FakeHTTP)
    token = tmp_path / "token"
    token.write_text("private-test-token")
    args = ["--base", "https://example.invalid", "--workspace", WS, "--token-file", str(token)]
    assert task_cli.main(args + ["claim", "--agent", "chat-1"]) == 0
    assert calls[-1] == ("POST", f"/v1/workspaces/{WS}/tasks/claim", {"agent_id": "chat-1"})
    assert task_cli.main(args + ["transition", "task-1", "submit", "--version", "3", "--agent", "chat-1", "--note", "tested", "--evidence", "MR"]) == 0
    assert calls[-1][2]["expected_version"] == 3
    assert calls[-1][2]["evidence"] == ["MR"]
    assert "private-test-token" not in capsys.readouterr().out
