"""Server-side workspace binding. Not wired into ks.api / guest stdio yet.

Client ``KS_WORKSPACE`` (process env, GitLab CI variable, JSON field) is a
label or consistency check. It is not an ACL and must not select a workspace.
"""

from __future__ import annotations

from collections.abc import Mapping

from ks.errors import KsError

CLIENT_WORKSPACE_ENV = "KS_WORKSPACE"
TRUSTED_WORKSPACE_ENV = "KS_TRUSTED_WORKSPACE"


def principal_workspace_from_sshd_env(
    sshd_env: Mapping[str, str] | None,
) -> str | None:
    """Read only the name sshd injects from authorized_keys ``environment=``.

    Ignores ``KS_WORKSPACE``. A client ``export KS_WORKSPACE=…`` or
    ``ssh host 'KS_WORKSPACE=other python -m ks call'`` is not a grant.
    """
    if not sshd_env:
        return None
    value = (sshd_env.get(TRUSTED_WORKSPACE_ENV) or "").strip()
    return value or None


def resolve_trusted_workspace(
    *,
    principal_workspace: str | None,
    json_workspace: str | None = None,
    client_environ: Mapping[str, str] | None = None,
) -> str:
    """Bind the workspace from a server-side principal.

    ``principal_workspace`` must come from operator-written guest state
    (authorized_keys ``environment=KS_TRUSTED_WORKSPACE=…`` or a root-owned
    principal map). ``/etc/ctx-demo.env`` is not sufficient by itself: the remote
    command can still prefix ``KS_WORKSPACE=``.
    """
    if client_environ and CLIENT_WORKSPACE_ENV in client_environ:
        # Intentionally unused. Present so tests can prove it is not a grant.
        _ = client_environ.get(CLIENT_WORKSPACE_ENV)
    if not principal_workspace:
        raise KsError(
            "unbound_workspace",
            "server did not bind a workspace to this transport identity",
        )
    if json_workspace and json_workspace != principal_workspace:
        raise KsError(
            "workspace_mismatch",
            f"json workspace {json_workspace!r} != bound {principal_workspace!r}",
        )
    return principal_workspace
