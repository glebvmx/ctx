"""Agent client for the CTX board. Mutations are never retried blindly."""

import argparse
import json
from pathlib import Path
from urllib.parse import quote, urlencode

from ks.context_workflow import ContextWorkflow, KsUnavailable, _load_token


def main(argv=None, *, prog=None, roadmap_only=False) -> int:
    p = argparse.ArgumentParser(prog=prog, description=__doc__)
    p.add_argument("--base", required=True)
    p.add_argument("--namespace", required=True)
    p.add_argument("--curl-config", type=Path)
    p.add_argument("--token-file", type=Path)
    if roadmap_only:
        p.set_defaults(command="roadmap")
    else:
        sub = p.add_subparsers(dest="command", required=True)
        ls = sub.add_parser("list")
        ls.add_argument("--status")
        ls.add_argument("--offset", type=int, default=0)
        ls.add_argument("--limit", type=int, default=100)
        get = sub.add_parser("get")
        get.add_argument("id")
        get.add_argument("--history", action="store_true")
        claim = sub.add_parser("claim")
        claim.add_argument("--agent", required=True, help="Stable unique worker/chat ID; reuse after interruption")
        for name in ("create", "milestone"):
            cmd = sub.add_parser(name)
            cmd.add_argument("--file", type=Path, required=True)
        for name in ("edit", "edit-milestone"):
            cmd = sub.add_parser(name)
            cmd.add_argument("id")
            cmd.add_argument("--version", type=int, required=True)
            cmd.add_argument("--file", type=Path, required=True)
        tr = sub.add_parser("transition")
        tr.add_argument("id")
        tr.add_argument("action", choices=["ready", "backlog", "block", "submit", "reject", "complete", "release", "cancel"])
        tr.add_argument("--version", type=int, required=True)
        tr.add_argument("--agent", required=True)
        tr.add_argument("--note", default="")
        tr.add_argument("--evidence", action="append", default=[])
        tr.add_argument("--checks", type=Path, help="JSON array of criterion/summary/evidence for submit")
        recovery = sub.add_parser("recover")
        recovery.add_argument("id")
        recovery.add_argument("--version", type=int, required=True)
        recovery.add_argument("--note", required=True)
        sub.add_parser("roadmap")
    args = p.parse_args(argv)
    base = "/v1/namespaces/" + quote(args.namespace, safe="")
    method, body = "GET", None
    if args.command == "list":
        query = {"limit": args.limit, "offset": args.offset}
        if args.status:
            query["status"] = args.status
        path = base + "/tasks?" + urlencode(query)
    elif args.command == "get":
        path = base + "/tasks/" + quote(args.id, safe="") + ("?history=true" if args.history else "")
    elif args.command == "roadmap":
        path = base + "/roadmap"
    elif args.command == "claim":
        method, path, body = "POST", base + "/tasks/claim", {"agent_id": args.agent}
    elif args.command == "transition":
        method, path = "POST", base + "/tasks/" + quote(args.id, safe="") + "/transitions"
        body = {"action": args.action, "expected_version": args.version,
                "agent_id": args.agent, "note": args.note, "evidence": args.evidence}
        if args.checks:
            try:
                body["checks"] = json.loads(args.checks.read_text())
            except (OSError, ValueError):
                p.error("cannot read checks JSON")
    elif args.command == "recover":
        method, path = "POST", base + "/tasks/" + quote(args.id, safe="") + "/recover"
        body = {"expected_version": args.version, "note": args.note}
    else:
        try:
            fields = json.loads(args.file.read_text())
        except (OSError, ValueError):
            p.error("cannot read JSON input file")
        if args.command in {"create", "milestone"}:
            method, path, body = "POST", base + ("/tasks" if args.command == "create" else "/roadmap"), fields
        else:
            route = "/tasks/" if args.command == "edit" else "/roadmap/"
            method, path = ("PATCH" if args.command == "edit" else "PUT"), base + route + quote(args.id, safe="")
            body = {"expected_version": args.version, "fields": fields}
    client = ContextWorkflow(base=args.base, namespace=args.namespace, environment="dev",
                               token=_load_token(args.token_file, args.curl_config), retries=1)
    try:
        status, out = client._request(method, path, body)
    except KsUnavailable:
        print(json.dumps({"ok": False, "error": {"code": "unavailable"},
                          "recovery": "Read board before retry; reuse agent ID for claim."}))
        return 2
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if status < 400 and out.get("ok") else (3 if status == 409 else 2)


if __name__ == "__main__":
    raise SystemExit(main())
