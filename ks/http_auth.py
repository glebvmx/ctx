"""HTTP principal store. Bearer token → server-side namespaces/scopes. Not a client ACL."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from ks.context_model import ENVIRONMENTS, require_environment
from ks.errors import KsError
from ks.http_limits import TOKEN_MAX, NAMESPACE_MAX
from ks.identity import resolve_trusted_namespace

SCOPE_CONTEXT_READ = "context:read"
SCOPE_CONTEXT_WRITE = "context:write"
KNOWN_SCOPES = frozenset({SCOPE_CONTEXT_READ, SCOPE_CONTEXT_WRITE,
                          "tasks:read", "tasks:write", "tasks:review", "tasks:recover",
                          "tasks:sync"})


@dataclass(frozen=True)
class Principal:
    principal_id: str
    namespaces: frozenset[str]
    scopes: frozenset[str] = frozenset()
    environments: frozenset[str] = frozenset()


def _parse_scopes(raw: object) -> frozenset[str]:
    if raw is None:
        return frozenset()
    if not isinstance(raw, list):
        raise KsError("invalid_request", "principal scopes")
    out: set[str] = set()
    for item in raw:
        s = str(item)
        if s not in KNOWN_SCOPES:
            raise KsError("invalid_request", f"unknown scope {s!r}")
        out.add(s)
    return frozenset(out)


def _parse_environments(raw: object) -> frozenset[str]:
    if raw is None:
        return frozenset()
    if not isinstance(raw, list):
        raise KsError("invalid_request", "principal environments")
    out: set[str] = set()
    for item in raw:
        s = str(item)
        if s not in ENVIRONMENTS:
            raise KsError("invalid_request", f"unknown environment {s!r}")
        out.add(s)
    return frozenset(out)


class PrincipalStore:
    """Maps SHA-256(token) → principal. Plain tokens never stored in prod files."""

    def __init__(self, by_digest: dict[str, Principal]) -> None:
        self._by_digest = dict(by_digest)

    @classmethod
    def from_plain(cls, tokens: dict[str, dict[str, object]]) -> "PrincipalStore":
        """Test helper: {token: {id, namespaces, scopes?, environments?}}. Not for prod files."""
        by_digest: dict[str, Principal] = {}
        for token, spec in tokens.items():
            digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
            by_digest[digest] = Principal(
                principal_id=str(spec["id"]),
                namespaces=frozenset(str(x) for x in spec["namespaces"]),  # type: ignore[arg-type]
                scopes=_parse_scopes(spec.get("scopes")),
                environments=_parse_environments(spec.get("environments")),
            )
        return cls(by_digest)

    @classmethod
    def from_file(cls, path: str | Path) -> "PrincipalStore":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        principals = data.get("principals") or []
        by_digest: dict[str, Principal] = {}
        for item in principals:
            digest = str(item.get("token_sha256") or "")
            if len(digest) != 64:
                raise KsError("invalid_request", "principal token_sha256")
            # Fail-closed: missing scopes/environments ⇒ empty (no context access).
            by_digest[digest] = Principal(
                principal_id=str(item["id"]),
                namespaces=frozenset(str(x) for x in item.get("namespaces") or []),
                scopes=_parse_scopes(item.get("scopes")),
                environments=_parse_environments(item.get("environments")),
            )
        return cls(by_digest)

    def authenticate(self, authorization: str | None) -> Principal:
        if not authorization or not authorization.startswith("Bearer "):
            raise KsError("unauthenticated", "Bearer token required")
        if len(authorization) > TOKEN_MAX + 16:
            raise KsError("unauthenticated", "Bearer token required")
        token = authorization[len("Bearer ") :].strip()
        if not token or len(token) > TOKEN_MAX:
            raise KsError("unauthenticated", "Bearer token required")
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        principal = self._by_digest.get(digest)
        if principal is None:
            raise KsError("unauthenticated", "unknown principal")
        return principal


def require_scope(principal: Principal, scope: str) -> None:
    if scope not in principal.scopes:
        raise KsError(
            "scope_forbidden",
            f"principal {principal.principal_id!r} missing scope {scope!r}",
        )


def allow_environment(principal: Principal, environment: str) -> str:
    env = require_environment(environment)
    # Empty environments set ⇒ no context env access (fail-closed for context APIs).
    if not principal.environments or env not in principal.environments:
        raise KsError(
            "environment_forbidden",
            f"principal {principal.principal_id!r} cannot use env {env!r}",
        )
    return env


def allow_namespace(
    principal: Principal,
    *,
    path_namespace: str,
    json_namespace: str | None = None,
    client_environ: dict[str, str] | None = None,
) -> str:
    """Path namespace must be in the principal's server-side set.

    JSON / env namespace is a consistency check only (ADR-001).
    """
    if not path_namespace or len(path_namespace) > NAMESPACE_MAX:
        raise KsError("invalid_request", "namespace")
    if path_namespace not in principal.namespaces:
        raise KsError(
            "namespace_forbidden",
            f"principal {principal.principal_id!r} cannot use {path_namespace!r}",
        )
    bound = resolve_trusted_namespace(
        principal_namespace=path_namespace,
        json_namespace=json_namespace,
        client_environ=client_environ,
    )
    return bound


def bind_requested_namespace(
    principal: Principal,
    *,
    requested: str | None,
    json_namespace: str | None = None,
    client_environ: dict[str, str] | None = None,
) -> str:
    """Pick a namespace the principal already has.

    Omitted request uses the sole namespace. Multiple without a request → fail.
    A request outside the set is forbidden. Env/JSON cannot enlarge the set.
    """
    if requested:
        return allow_namespace(
            principal,
            path_namespace=requested,
            json_namespace=json_namespace,
            client_environ=client_environ,
        )
    if len(principal.namespaces) == 1:
        only = next(iter(principal.namespaces))
        return allow_namespace(
            principal,
            path_namespace=only,
            json_namespace=json_namespace,
            client_environ=client_environ,
        )
    raise KsError(
        "unbound_namespace",
        "namespace required when the principal has multiple namespaces",
    )
