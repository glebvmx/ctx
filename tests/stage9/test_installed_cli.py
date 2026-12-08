"""Exercise the installed wheel against a disposable CTX HTTP service."""

import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from threading import Thread
import time

import pytest
import uvicorn

from ks.http_app import create_app
from ks.http_auth import PrincipalStore
from ks.import_corpus import Source, import_sources
from ks.plan_sync import PlanSync
from ks.store import Store
from ks.tasks import TaskBoard
from tests.stage3.test_import_get import _git_repo


@pytest.fixture
def installed_ctx():
    path = os.environ.get("CTX_INSTALLED_BIN")
    if not path:
        pytest.skip("CTX_INSTALLED_BIN is supplied by the wheel build")
    return Path(path).resolve(strict=True)


@pytest.fixture
def http_fixture(isolated_dsn, tmp_path):
    store = Store(isolated_dsn)
    store.migrate_namespaces(additional_namespaces=("sample", "extra", "ctx"))
    store.migrate_operational_context()
    board = TaskBoard(store)
    board.migrate()
    PlanSync(store).migrate()
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    sha = _git_repo(mirror, {"docs/test.txt": b"ctxpackagingfixture indexed line\n"})
    corpus = import_sources(isolated_dsn, [
        Source("rnd/wheel-fixture", sha, str(mirror), "research_doc"),
    ], namespace_id="example")["corpus_id"]
    store.set_gates(corpus, passed=True)
    store.promote(corpus)
    exact_integer = 2**53 + 1
    store.put_operational_context("example", "stage", expected_revision=0, author="fixture",
                                  body={"confirmed_state": {"kind": "observed", "value": exact_integer}})
    milestone = board.milestone("example", {"title": "CLI qualification", "goal": "installed client", "position": 0})
    task = board.create("example", {
        "title": "Wheel fixture", "description": "Exercise the installed CLI",
        "acceptance": ["Claim can be resumed"], "milestone_id": milestone["milestone"]["id"],
    }, actor="fixture-worker")["task"]
    board.transition("example", task["id"], expected=task["version"], actor="fixture-worker",
                     agent_id="wheel-agent", action="ready")

    principals = PrincipalStore.from_plain({
        "fixture-context-token": {
            "id": "fixture-context", "namespaces": ["example"],
            "environments": ["stage"], "scopes": ["context:read", "context:write"],
        },
        "fixture-worker-token": {
            "id": "fixture-worker", "namespaces": ["example"], "scopes": ["tasks:read", "tasks:write"],
        },
    })
    app = create_app(isolated_dsn, principals)
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        worker = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            for _ in range(150):
                if server.started:
                    break
                if not worker.is_alive():
                    pytest.fail("fixture HTTP server exited during startup")
                time.sleep(0.02)
            else:
                pytest.fail("fixture HTTP server did not start")
            yield f"http://127.0.0.1:{port}", corpus, task["id"], exact_integer
        finally:
            server.should_exit = True
            worker.join(timeout=10)
            assert not worker.is_alive()


def test_wheel_context_retrieval_and_task_resume(installed_ctx, http_fixture, tmp_path):
    base, corpus, task_id, exact_integer = http_fixture
    context_file = tmp_path / "legacy.curl"
    context_file.write_text('header = "Authorization: Bearer fixture-context-token"\n')
    context_file.chmod(0o600)
    worker_file = tmp_path / "worker.token"
    worker_file.write_text("fixture-worker-token\n")
    worker_file.chmod(0o600)
    context = ["--environment", "stage", "--base", base, "--curl-config", str(context_file)]
    board = ["--base", base, "--namespace", "example", "--token-file", str(worker_file)]
    legacy_session = tmp_path / "legacy-session.json"
    new_session = tmp_path / "new-session.json"
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    repo = Path(__file__).resolve().parents[2]

    def invoke(*args, code=0):
        run = subprocess.run([str(installed_ctx), *args], env=env, cwd=tmp_path,
                             text=True, capture_output=True, timeout=20)
        assert run.returncode == code, (args, run.stdout, run.stderr)
        return json.loads(run.stdout)

    assert invoke("version")["version"]
    legacy = subprocess.run([str(installed_ctx.with_name("ks")), "call", "--json", '{"op":"version"}'],
                            env=env, cwd=tmp_path, capture_output=True, text=True, check=True, timeout=20)
    assert json.loads(legacy.stdout)["ok"]
    assert invoke("context", *context, "begin", "--session", str(new_session))["session"]["corpus_id"] == corpus
    subprocess.run([sys.executable, "-m", "ks.context_workflow", *context, "begin",
                    "--session", str(legacy_session)], cwd=repo, check=True, capture_output=True, timeout=20)
    local = ["--session", str(legacy_session)]
    resume = invoke("context", *context, "resume", *local, "--refresh-context")["session"]
    assert resume["corpus_id"] == corpus and resume["revision"] == 1
    assert resume["body"]["confirmed_state"]["value"] == exact_integer
    assert legacy_session.stat().st_mode & 0o777 == 0o600
    actual = invoke("sources", *context, *local)["sources"]
    assert len(actual) == 1 and actual[0]["repository"] == "rnd/wheel-fixture"
    search = invoke("search", *context, *local, "--q", "ctxpackagingfixture")
    hit, = search["hits"]
    fragment = invoke("get", *context, *local, "--chunk-id", hit["chunk_id"], "--expect-hash", hit["content_hash"])
    assert fragment["citation"] == hit["citation"]
    assert hashlib.sha256(fragment["body"].encode()).hexdigest() == hit["content_hash"]
    assert invoke("verify", *context, *local, "--q", "ctxpackagingfixture")["ok"]
    assert invoke("roadmap", *board)["milestones"][0]["title"] == "CLI qualification"
    initial = invoke("task", *board, "claim", "--agent", "wheel-agent")
    repeated = invoke("task", *board, "claim", "--agent", "wheel-agent")
    assert initial["task"]["id"] == task_id and repeated["resumed"] and repeated["task"] == initial["task"]
    conflict = invoke("task", *board, "transition", task_id, "release", "--agent", "wheel-agent",
                      "--version", str(initial["task"]["version"] - 1), "--note", "stale write", code=3)
    assert conflict["error"]["code"] == "task_conflict"
    assert invoke("task", *board, "get", task_id)["task"] == initial["task"]
    assert invoke("plan", "validate", "--file", str(repo / "examples/project.yaml"))["namespace"] == "example"
