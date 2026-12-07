"""stdio / SSH transports for the existing `python -m ks call` contract. Not HTTP."""

from __future__ import annotations

import json
import shlex
import subprocess
from typing import Any, Sequence

from ks.errors import KsError


def _parse_envelope(text: str) -> dict[str, Any]:
    text = (text or "").strip()
    if not text:
        raise KsError("transport_error", "empty stdio response")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise KsError("transport_error", "response is not JSON") from exc
    if not isinstance(data, dict):
        raise KsError("transport_error", "response is not an object")
    if data.get("ok") is False:
        err = data.get("error") or {}
        raise KsError(str(err.get("code") or "transport_error"), str(err.get("detail") or ""))
    return data


def stdio_call(
    prefix: Sequence[str],
    req: dict[str, Any],
    *,
    timeout_s: float,
    env: dict[str, str] | None = None,
    cwd: str | None = None,
) -> dict[str, Any]:
    argv = list(prefix) + ["--json", json.dumps(req)]
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            env=env,
            cwd=cwd,
        )
    except subprocess.TimeoutExpired as exc:
        raise KsError("timeout", f"after {timeout_s}s") from exc
    if proc.returncode not in (0, 1):
        err = (proc.stderr or proc.stdout or "").strip()
        raise KsError("transport_error", err or f"exit {proc.returncode}")
    try:
        return _parse_envelope(proc.stdout)
    except KsError:
        if proc.stderr.strip():
            raise KsError("transport_error", proc.stderr.strip()) from None
        raise


def ssh_remote_script(req: dict[str, Any], remote_root: str = "/opt/ctx-demo") -> str:
    """Pin one release, then exec cwd+python from that directory.

    Resolves ``<root>/current`` once. If current flips later in the same
    client, this process still uses one venv and one ``ks`` tree. When
    ``remote_root`` is already a release dir (no ``current`` link), it is
    used as-is.
    """
    payload = json.dumps(req, separators=(",", ":"))
    return (
        "if [ -r /etc/ctx-demo.env ]; then set -a; . /etc/ctx-demo.env; set +a; fi; "
        f"root={shlex.quote(remote_root)}; "
        'if [ -L "$root/current" ]; then '
        'root=$(readlink -f "$root/current"); '
        "fi; "
        'cd "$root"; '
        "PYTHONPATH=. ./.venv/bin/python -m ks call --json "
        + shlex.quote(payload)
    )


def ssh_call(
    req: dict[str, Any],
    *,
    host: str,
    timeout_s: float,
    remote_root: str = "/opt/ctx-demo",
) -> dict[str, Any]:
    remote = ssh_remote_script(req, remote_root)
    try:
        proc = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=8",
                host,
                remote,
            ],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise KsError("timeout", f"ssh after {timeout_s}s") from exc
    if proc.returncode not in (0, 1):
        err = (proc.stderr or proc.stdout or "").strip()
        raise KsError("transport_error", err or f"ssh exit {proc.returncode}")
    try:
        return _parse_envelope(proc.stdout)
    except KsError:
        if proc.stderr.strip() and '"ok"' not in proc.stdout:
            raise KsError("transport_error", proc.stderr.strip()) from None
        raise
