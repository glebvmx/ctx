from __future__ import annotations

import pytest

from ks.errors import KsError
from ks.identity import (
    CLIENT_NAMESPACE_ENV,
    TRUSTED_NAMESPACE_ENV,
    principal_namespace_from_sshd_env,
    resolve_trusted_namespace,
)


def test_client_ks_namespace_env_is_not_a_grant() -> None:
    bound = resolve_trusted_namespace(
        principal_namespace="example",
        json_namespace=None,
        client_environ={CLIENT_NAMESPACE_ENV: "sample"},
    )
    assert bound == "example"


def test_json_namespace_mismatch_fails_closed() -> None:
    with pytest.raises(KsError) as ei:
        resolve_trusted_namespace(
            principal_namespace="example",
            json_namespace="sample",
            client_environ={CLIENT_NAMESPACE_ENV: "sample"},
        )
    assert ei.value.code == "namespace_mismatch"


def test_unbound_principal_fails_even_if_client_sets_env() -> None:
    with pytest.raises(KsError) as ei:
        resolve_trusted_namespace(
            principal_namespace=None,
            json_namespace="example",
            client_environ={CLIENT_NAMESPACE_ENV: "example"},
        )
    assert ei.value.code == "unbound_namespace"


def test_sshd_env_reads_trusted_name_only() -> None:
    assert (
        principal_namespace_from_sshd_env(
            {CLIENT_NAMESPACE_ENV: "sample", TRUSTED_NAMESPACE_ENV: "example"}
        )
        == "example"
    )
    assert principal_namespace_from_sshd_env({CLIENT_NAMESPACE_ENV: "example"}) is None
