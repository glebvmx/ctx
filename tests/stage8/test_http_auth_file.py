from __future__ import annotations

import json
from pathlib import Path

import pytest

from ks.errors import KsError
from ks.http_auth import PrincipalStore


def test_principal_file_uses_sha256_not_plaintext(tmp_path: Path) -> None:
    path = tmp_path / "principals.json"
    path.write_text(
        json.dumps(
            {
                "principals": [
                    {
                        "id": "ops",
                        "token_sha256": "a" * 64,
                        "workspaces": ["example"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    store = PrincipalStore.from_file(path)
    with pytest.raises(KsError) as ei:
        store.authenticate("Bearer not-the-hash")
    assert ei.value.code == "unauthenticated"


def test_principal_file_rejects_short_digest(tmp_path: Path) -> None:
    path = tmp_path / "bad.json"
    path.write_text(
        json.dumps({"principals": [{"id": "x", "token_sha256": "abc", "workspaces": []}]}),
        encoding="utf-8",
    )
    with pytest.raises(KsError):
        PrincipalStore.from_file(path)
