"""Server-side namespace binding. Not wired into ks.api / guest stdio yet.

Client ``KS_NAMESPACE`` (process env, GitLab CI variable, JSON field) is a
label or consistency check. It is not an ACL and must not select a namespace.
"""

from __future__ import annotations

from collections.abc import Mapping

from ks.errors import KsError

CLIENT_NAMESPACE_ENV = "KS_NAMESPACE"
TRUSTED_NAMESPACE_ENV = "KS_TRUSTED_NAMESPACE"


def principal_namespace_from_sshd_env(
    sshd_env: Mapping[str, str] | None,
) -> str | None:
    """Read only the name sshd injects from authorized_keys ``environment=``.

    Ignores ``KS_NAMESPACE``. A client ``export KS_NAMESPACE=…`` or
    ``ssh host 'KS_NAMESPACE=other python -m ks call'`` is not a grant.
    """
    if not sshd_env:
        return None
    value = (sshd_env.get(TRUSTED_NAMESPACE_ENV) or "").strip()
    return value or None


def resolve_trusted_namespace(
    *,
    principal_namespace: str | None,
    json_namespace: str | None = None,
    client_environ: Mapping[str, str] | None = None,
) -> str:
    """Bind the namespace from a server-side principal.

    ``principal_namespace`` must come from operator-written guest state
    (authorized_keys ``environment=KS_TRUSTED_NAMESPACE=…`` or a root-owned
    principal map). ``/etc/ctx-demo.env`` is not sufficient by itself: the remote
    command can still prefix ``KS_NAMESPACE=``.
    """
    if client_environ and CLIENT_NAMESPACE_ENV in client_environ:
        # Intentionally unused. Present so tests can prove it is not a grant.
        _ = client_environ.get(CLIENT_NAMESPACE_ENV)
    if not principal_namespace:
        raise KsError(
            "unbound_namespace",
            "server did not bind a namespace to this transport identity",
        )
    if json_namespace and json_namespace != principal_namespace:
        raise KsError(
            "namespace_mismatch",
            f"json namespace {json_namespace!r} != bound {principal_namespace!r}",
        )
    return principal_namespace
