"""Restore a blocked task and verify its supporting source in a new session."""

import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


FIXTURES = Path(__file__).resolve().parent

import psycopg


def session(base, task_url, tokens):
    def request(route, workspace="example", payload=None):
        headers = {"Authorization": "Bearer " + tokens[workspace]}
        data = None
        if payload is not None:
            data = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        with urlopen(Request(base + route, data, headers), timeout=5) as response:
            return json.load(response)

    prefix = "/v1/workspaces/example"
    task = request(task_url + "?history=true")
    state = request(prefix + "/environments/dev/context")
    assert state["revision"] == 1
    assert task["task"]["status"] == "blocked"
    assert any(event["action"] == "block" for event in task["events"])
    tasks = request(prefix + "/tasks")["tasks"]
    release = next(item for item in tasks if task["task"]["id"] in item["depends_on"])
    gate = next(item for item in tasks
                if item["id"] in release["depends_on"] and item["id"] != task["task"]["id"])
    next_task = next(item for item in tasks if item["status"] == "ready" and not item["depends_on"])
    assert gate["status"] == "backlog"
    corpus = request(prefix + "/active")["corpus_id"]
    other_corpus = request("/v1/workspaces/sample/active", "sample")["corpus_id"]
    query = {"corpus_id": corpus, "mode": "fts", "q": "retry"}
    hit, = request("/v1/search", payload=query)["hits"]
    other_hit, = request("/v1/search", "sample", query | {"corpus_id": other_corpus})["hits"]
    assert hit["path"] == "retry-policy.txt" and other_hit["path"] == "other-policy.txt"
    assert hit["chunk_id"] != other_hit["chunk_id"]
    chunk = request(f"/v1/corpora/{corpus}/chunks/{hit['chunk_id']}")
    assert chunk["citation"] == hit["citation"]
    assert chunk["content_hash"] == hit["content_hash"]
    assert hit["citation"] in state["body"]["confirmed_state"]["evidence_refs"]
    try:
        request("/v1/search", "sample", query)
    except HTTPError as exc:
        assert exc.code == 403
    else:
        raise AssertionError("The other workspace obtained protected search results.")
    return {
        "task": {"id": task["task"]["id"], "title": task["task"]["title"],
                 "description": task["task"]["description"], "status": task["task"]["status"]},
        "gate": {"id": gate["id"], "title": gate["title"], "status": gate["status"]},
        "release": {"id": release["id"], "title": release["title"], "status": release["status"]},
        "next": {"id": next_task["id"], "title": next_task["title"], "status": next_task["status"]},
        "blocker": task["task"]["blocker"],
        "workspace": "example",
        "source": {"path": hit["path"], "chunk_id": hit["chunk_id"], "citation": hit["citation"],
                   "digest": chunk["content_hash"], "text": chunk["body"]},
        "isolation": {"workspace": "sample", "path": other_hit["path"], "cross_workspace_http": 403},
    }


def load_policy(store, workspace, fixture, root):
    from ks.import_corpus import Source, import_sources, verify_all_chunks

    source = root / workspace
    source.mkdir()
    (source / fixture).write_bytes((FIXTURES / fixture).read_bytes())
    git = ["git", "-C", str(source), "-c", "core.hooksPath=/dev/null"]
    subprocess.run([*git, "init", "-q", "--template="], check=True)
    subprocess.run([*git, "add", fixture], check=True)
    synthetic = os.environ | {"GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
                              "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z"}
    subprocess.run([*git, "-c", "user.name=CTX demo", "-c", "user.email=demo@example.org",
                    "-c", "commit.gpgsign=false", "commit", "-qm", "Record retry policy"],
                   check=True, env=synthetic)
    sha = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    repo = f"sample-org/{workspace}-guide"
    corpus = import_sources(os.environ["KS_PG_DSN"], [Source(repo, sha, str(source), "research_doc")],
                            workspace_id=workspace)["corpus_id"]
    assert verify_all_chunks(store, corpus)["ok"]
    store.set_gates(corpus, passed=True)
    store.promote(corpus, expected_active=None)
    return repo, sha


def main():
    from ks.plan_sync import PlanSync
    from ks.store import Store
    from ks.tasks import TaskBoard
    from ks.text import citation_str

    dsn = os.environ["KS_PG_DSN"]
    for attempt in range(40):
        try:
            with psycopg.connect(dsn, connect_timeout=2) as conn:
                if conn.execute("SELECT to_regclass('public.corpora')").fetchone()[0]:
                    raise SystemExit("The demo needs an empty, disposable database.")
            break
        except psycopg.OperationalError:
            if attempt == 39:
                raise
            time.sleep(0.25)
    store = Store(dsn)
    store.init()
    store.migrate_workspaces(additional_workspaces=("sample",))
    store.migrate_operational_context()
    board = TaskBoard(store)
    board.migrate()
    PlanSync(store).migrate()

    with TemporaryDirectory(prefix="ctx-demo-") as directory:
        root = Path(directory)
        fixture = "retry-policy.txt"
        repo, sha = load_policy(store, "example", fixture, root)
        load_policy(store, "sample", "other-policy.txt", root)

        author = "demo-engineer"
        first_session = {"actor": author, "agent_id": "previous-session"}
        gate = board.create("example", {"title": "Rehearse worker failover"}, actor=author)["task"]
        parallel = board.create("example", {"title": "Update the operator runbook",
                                           "description": "Document the new retry policy.",
                                           "acceptance": ["The retry policy is linked."]}, actor=author)["task"]
        task = board.create("example", {
            "title": "Enable automatic retries",
            "description": "The worker does not enforce the retry delay yet.",
            "acceptance": ["The worker enforces the documented delay."],
        }, actor=author)["task"]
        board.transition("example", task["id"], expected=task["version"], action="ready", **first_session)
        claimed = board.claim("example", **first_session)["task"]
        blocker = "Release acceptance requires the failover rehearsal."
        board.transition("example", claimed["id"], expected=claimed["version"], action="block",
                         note=blocker, **first_session)
        board.create("example", {"title": "Accept the worker release",
                                 "depends_on": [task["id"], gate["id"]]}, actor=author)
        board.transition("example", parallel["id"], expected=parallel["version"], action="ready", **first_session)
        reference = citation_str(repo, fixture, 1, 3, sha)
        store.put_operational_context("example", "dev", expected_revision=0, author=author, body={
            "confirmed_state": {"kind": "observed", "value": "The worker enforces the retry delay.",
                                "evidence_refs": [reference]},
        })

        tokens = {workspace: secrets.token_urlsafe(32) for workspace in ("example", "sample")}
        principals = root / "principals.json"
        principals.touch(mode=0o600)
        principals.write_text(json.dumps({"principals": [
            {"id": workspace, "workspaces": [workspace], "environments": ["dev"],
             "scopes": ["tasks:read", "context:read"], "token_sha256": hashlib.sha256(token.encode()).hexdigest()}
            for workspace, token in tokens.items()
        ]}), encoding="utf-8")
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        env = os.environ | {"KS_HTTP_BIND": "127.0.0.1", "KS_HTTP_PORT": str(port),
                            "KS_HTTP_PRINCIPALS_FILE": str(principals)}
        base = f"http://127.0.0.1:{port}"
        server = subprocess.Popen([sys.executable, "-m", "ks.http_app"], env=env,
                                  stderr=subprocess.DEVNULL)
        try:
            for _ in range(60):
                if server.poll() is not None:
                    raise RuntimeError(f"CTX stopped during startup (exit {server.returncode})")
                try:
                    with urlopen(base + "/readyz", timeout=1):
                        break
                except URLError:
                    time.sleep(0.1)
            else:
                raise RuntimeError("CTX readiness check timed out")

            task_url = f"/v1/workspaces/example/tasks/{task['id']}"
            output = subprocess.check_output(
                [sys.executable, __file__, "--session", base, task_url],
                input=json.dumps(tokens), text=True,
                env={"PATH": os.environ["PATH"]},
            )
            replay = json.loads(output)
            if len(sys.argv) == 3 and sys.argv[1] == "--record":
                Path(sys.argv[2]).write_text(json.dumps(replay, sort_keys=True) + "\n")
            print("Engineering Memory in Action")
            print("New session: Why is automatic retry blocked?")
            print(f"{replay['task']['title']} [{replay['task']['status']}]")
            print(replay["blocker"])
            print(replay["source"]["text"].strip())
            print(f"Citation: {replay['source']['citation']}")
            print(f"Next task: {replay['next']['title']}")
            print(f"Other workspace: HTTP {replay['isolation']['cross_workspace_http']}")
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--session"]:
        print(json.dumps(session(sys.argv[2], sys.argv[3], json.load(sys.stdin))))
    else:
        main()
