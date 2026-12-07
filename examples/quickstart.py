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

import psycopg


def main():
    from ks.import_corpus import Source, import_sources, verify_all_chunks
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
        source = root / "retry-guide"
        (source / "docs").mkdir(parents=True)
        path = source / "docs/retries.txt"
        path.write_text("Retry policy\nWait 30 seconds before retrying.\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(source)], check=True)
        git = ["git", "-C", str(source), "-c", "core.hooksPath=/dev/null"]
        subprocess.run([*git, "add", "docs/retries.txt"], check=True)
        subprocess.run([*git, "-c", "user.name=CTX demo", "-c", "user.email=demo@example.org",
                        "-c", "commit.gpgsign=false", "commit", "-qm", "Add retry policy"], check=True)
        sha = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        repo = "sample-org/retry-guide"
        corpus = import_sources(dsn, [Source(repo, sha, str(source), "research_doc")],
                                workspace_id="example")["corpus_id"]
        assert verify_all_chunks(store, corpus)["ok"]
        store.set_gates(corpus, passed=True)
        store.promote(corpus, expected_active=None)

        author = "demo-engineer"
        first_session = {"actor": author, "agent_id": "previous-session"}
        task = board.create("example", {
            "title": "Enable automatic retries",
            "description": "Check the retry delay before enabling retries.",
            "acceptance": ["The worker enforces the documented delay."],
        }, actor=author)["task"]
        board.transition("example", task["id"], expected=task["version"], action="ready", **first_session)
        claimed = board.claim("example", **first_session)["task"]
        blocker = "The worker must enforce the documented retry delay."
        board.transition("example", claimed["id"], expected=claimed["version"], action="block",
                         note=blocker, **first_session)
        reference = citation_str(repo, "docs/retries.txt", 1, 2, sha)
        store.put_operational_context("example", "dev", expected_revision=0, author=author, body={
            "confirmed_state": {"kind": "observed", "value": "The retry policy is committed.",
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

            def request(route, workspace, payload=None):
                headers = {"Authorization": "Bearer " + tokens[workspace]}
                data = None
                if payload is not None:
                    data = json.dumps(payload).encode()
                    headers["Content-Type"] = "application/json"
                with urlopen(Request(base + route, data, headers), timeout=5) as response:
                    return json.load(response)

            print("Engineering Memory in Action")
            print("New session: Why is automatic retry blocked?")
            state = request("/v1/workspaces/example/environments/dev/context", "example")
            item = request(f"/v1/workspaces/example/tasks/{task['id']}?history=true", "example")
            assert item["task"]["status"] == "blocked"
            assert item["task"]["blocker"] == blocker
            assert any(event["action"] == "block" for event in item["events"])
            assert state["revision"] == 1
            print(f"{item['task']['title']} [blocked]")
            print(f"Blocker: {item['task']['blocker']}")
            active = request("/v1/workspaces/example/active", "example")
            assert active["corpus_id"] == corpus
            query = {"corpus_id": corpus, "mode": "fts", "q": "retrying"}
            hit = request("/v1/search", "example", query)["hits"][0]
            chunk = request(f"/v1/corpora/{corpus}/chunks/{hit['chunk_id']}", "example")
            assert chunk["body"].splitlines() == path.read_text().splitlines()
            assert chunk["content_hash"] == hit["content_hash"]
            assert chunk["citation"] == hit["citation"]
            assert hit["commit_sha"] == sha
            assert hit["citation"] in state["body"]["confirmed_state"]["evidence_refs"]
            print("Wait 30 seconds before retrying.")
            print(f"Citation: {hit['citation']}")
            print(f"Content hash: {hit['content_hash']}")
            try:
                request("/v1/search", "sample", query)
            except HTTPError as exc:
                if exc.code != 403:
                    raise
                print("Other workspace: HTTP 403")
            else:
                raise AssertionError("The other workspace obtained protected results.")
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()


if __name__ == "__main__":
    main()
