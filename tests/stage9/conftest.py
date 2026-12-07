"""Separate database so workspace/context DDL cannot change session tests."""

from __future__ import annotations

import uuid
from psycopg.conninfo import make_conninfo

import psycopg
import pytest

from ks.store import Store


def _dsn_for_db(dsn: str, dbname: str) -> str:
    return make_conninfo(dsn, dbname=dbname)


@pytest.fixture
def isolated_dsn(dsn: str) -> str:
    name = "ks_ctx_" + uuid.uuid4().hex[:10]
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    url = _dsn_for_db(dsn, name)
    Store(url).init()
    try:
        yield url
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
