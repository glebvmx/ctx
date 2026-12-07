from __future__ import annotations

import pytest

from ks.errors import KsError
from ks.identity import (
    CLIENT_WORKSPACE_ENV,
    TRUSTED_WORKSPACE_ENV,
    principal_workspace_from_sshd_env,
    resolve_trusted_workspace,
)


def test_client_ks_workspace_env_is_not_a_grant() -> None:
    bound = resolve_trusted_workspace(
        principal_workspace="example",
        json_workspace=None,
        client_environ={CLIENT_WORKSPACE_ENV: "sample"},
    )
    assert bound == "example"


def test_json_workspace_mismatch_fails_closed() -> None:
    with pytest.raises(KsError) as ei:
        resolve_trusted_workspace(
            principal_workspace="example",
            json_workspace="sample",
            client_environ={CLIENT_WORKSPACE_ENV: "sample"},
        )
    assert ei.value.code == "workspace_mismatch"


def test_unbound_principal_fails_even_if_client_sets_env() -> None:
    with pytest.raises(KsError) as ei:
        resolve_trusted_workspace(
            principal_workspace=None,
            json_workspace="example",
            client_environ={CLIENT_WORKSPACE_ENV: "example"},
        )
    assert ei.value.code == "unbound_workspace"


def test_sshd_env_reads_trusted_name_only() -> None:
    assert (
        principal_workspace_from_sshd_env(
            {CLIENT_WORKSPACE_ENV: "sample", TRUSTED_WORKSPACE_ENV: "example"}
        )
        == "example"
    )
    assert principal_workspace_from_sshd_env({CLIENT_WORKSPACE_ENV: "example"}) is None
