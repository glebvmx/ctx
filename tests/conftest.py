from __future__ import annotations

import os
import socket
import subprocess
import time
import uuid

import psycopg
from psycopg.conninfo import conninfo_to_dict
import pytest

from ks.store import Store


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = int(s.getsockname()[1])
    s.close()
    return port


@pytest.fixture(scope="session")
def dsn() -> str:
    env = os.environ.get("KS_PG_DSN")
    if env:
        host = conninfo_to_dict(env).get("host", "")
        if host not in {"127.0.0.1", "::1", "localhost", "postgres"}:
            pytest.fail("tests require a disposable local PostgreSQL database")
        Store(env).init()
        yield env
        return
    port = _free_port()
    name = "ks-pg-" + uuid.uuid4().hex[:8]
    pw = "ks"
    cmd = [
        "docker",
        "run",
        "-d",
        "--name",
        name,
        "-e",
        "POSTGRES_PASSWORD=" + pw,
        "-e",
        "POSTGRES_DB=ks",
        "-p",
        f"127.0.0.1:{port}:5432",
        "postgres:16-alpine",
    ]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip("docker postgres unavailable: " + (r.stderr or r.stdout))
    url = f"postgresql://postgres:{pw}@127.0.0.1:{port}/ks"
    last = ""
    for _ in range(60):
        try:
            with psycopg.connect(url) as conn:
                conn.execute("SELECT 1")
            break
        except Exception as exc:  # noqa: BLE001
            last = str(exc)
            time.sleep(0.5)
    else:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        pytest.skip("postgres did not become ready: " + last)
    Store(url).init()
    try:
        yield url
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
