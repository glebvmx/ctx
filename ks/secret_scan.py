"""Pre-include secret scan. Path filters are not enough; blobs are checked too.

Do not print blob bodies. Return a kind tag and the path only.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from ks.paths import IAC_KINDS, is_indexable

VAULT_HEADER = b"$ANSIBLE_VAULT;"
PRIVATE_KEY_MARKERS = tuple(
    f"-----BEGIN {kind}-----".encode("ascii")
    for kind in ("OPENSSH PRIVATE KEY", "RSA PRIVATE KEY", "EC PRIVATE KEY", "PRIVATE KEY")
)


def secret_kind(data: bytes) -> str | None:
    """Classify ciphertext/key material. Env var *names* are not secrets.

    ``$ANSIBLE_VAULT_PASSWORD`` must not match: the vault ciphertext header is
    ``$ANSIBLE_VAULT;1.1;AES256``.
    """
    stripped = data.lstrip()
    if stripped.startswith(VAULT_HEADER) or b"\n$ANSIBLE_VAULT;" in data:
        return "ansible_vault"
    for marker in PRIVATE_KEY_MARKERS:
        if marker in data:
            return "private_key"
    return None


def scan_blobs(
    items: Iterable[tuple[str, bytes]],
    *,
    kind: str,
) -> dict[str, Any]:
    """Scan (path, bytes) before include. Fail-closed if a secret would be indexed."""
    included_secrets: list[dict[str, str]] = []
    excluded_secrets: list[dict[str, str]] = []
    included = 0
    excluded = 0
    for path, data in items:
        tagged = secret_kind(data)
        keep = is_indexable(path, kind=kind)
        if keep:
            included += 1
            if tagged:
                included_secrets.append({"path": path, "kind": tagged})
        else:
            excluded += 1
            if tagged:
                excluded_secrets.append({"path": path, "kind": tagged})
    ok = not included_secrets
    return {
        "ok": ok,
        "source_kind": kind,
        "iac_kind": kind in IAC_KINDS,
        "included": included,
        "excluded": excluded,
        "included_secrets": included_secrets,
        "excluded_secrets": excluded_secrets,
        "imported": False,
    }
