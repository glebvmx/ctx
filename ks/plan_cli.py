"""Validate, render and synchronize a Git-authored CTX project plan."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from urllib.parse import quote

import yaml

from ks.context_workflow import ContextWorkflow, KsUnavailable, _load_token
from ks.errors import KsError
from ks.plan_sync import PlanSync


def load_plan(path: Path) -> dict:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise KsError("invalid_request", f"cannot read plan: {exc}") from exc
    return PlanSync.validate(raw)


def render_roadmap(plan: dict) -> str:
    counts = {m["id"]: 0 for m in plan["milestones"]}
    for task in plan["tasks"]:
        counts[task["milestone"]] += 1
    lines = ["# Roadmap", "", f"Generated from `{plan['source']['path']}`.", ""]
    for milestone in sorted(plan["milestones"], key=lambda x: (x["position"], x["id"])):
        lines.extend([f"## {milestone['id']}: {milestone['title']}", "", milestone["goal"], "",
                      f"Planned tasks: {counts[milestone['id']]}", ""])
    return "\n".join(lines)


def render_plan(plan: dict) -> str:
    lines = ["# Implementation plan", "", f"Workspace: `{plan['workspace']}`", ""]
    milestones = {m["id"]: m for m in plan["milestones"]}
    for task in plan["tasks"]:
        lines.extend([f"## {task['id']}: {task['title']}", "",
                      f"Milestone: {task['milestone']} — {milestones[task['milestone']]['title']}", "",
                      task["description"], "", "Acceptance:", ""])
        lines.extend(f"- {criterion}" for criterion in task["acceptance"])
        lines.extend(["", "Dependencies: " + (", ".join(task["depends_on"]) or "none"),
                      "Repositories: " + ", ".join(task["repositories"]), ""])
    return "\n".join(lines)


def main(argv=None, *, prog=None) -> int:
    parser = argparse.ArgumentParser(prog=prog, description=__doc__)
    parser.add_argument("--base")
    parser.add_argument("--workspace")
    parser.add_argument("--curl-config", type=Path)
    parser.add_argument("--token-file", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("validate", "render", "diff", "apply"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--file", type=Path, required=True)
        if name == "render":
            cmd.add_argument("--roadmap-out", type=Path, required=True)
            cmd.add_argument("--plan-out", type=Path, required=True)
        if name == "apply":
            cmd.add_argument("--expected-revision", type=int, required=True)
        if name in {"diff", "apply"}:
            cmd.add_argument("--source-commit", required=True,
                             help="Full Git SHA that supplied the plan (normally CI_COMMIT_SHA)")
    sub.add_parser("status")
    args = parser.parse_args(argv)
    try:
        plan = load_plan(args.file) if hasattr(args, "file") else None
    except KsError as exc:
        print(json.dumps(exc.envelope(), ensure_ascii=False))
        return 2
    if args.command == "validate":
        print(json.dumps({"ok": True, "workspace": plan["workspace"],
                          "milestones": len(plan["milestones"]), "tasks": len(plan["tasks"])}))
        return 0
    if args.command == "render":
        args.roadmap_out.write_text(render_roadmap(plan), encoding="utf-8")
        args.plan_out.write_text(render_plan(plan), encoding="utf-8")
        print(json.dumps({"ok": True, "roadmap": str(args.roadmap_out), "plan": str(args.plan_out)}))
        return 0
    if not args.base or not args.workspace:
        parser.error("--base and --workspace are required for HTTP commands")
    if plan is not None and plan["workspace"] != args.workspace:
        parser.error("--workspace does not match plan workspace")
    client = ContextWorkflow(base=args.base, workspace=args.workspace, environment="dev",
                             token=_load_token(args.token_file, args.curl_config), retries=1)
    route = f"/v1/workspaces/{quote(args.workspace, safe='')}/plan/"
    if args.command == "diff":
        method, path, body = "POST", route + "preview", {
            "source_commit": args.source_commit, "plan": plan}
    elif args.command == "apply":
        method, path, body = "POST", route + "apply", {
            "expected_revision": args.expected_revision,
            "source_commit": args.source_commit, "plan": plan}
    else:
        method, path, body = "GET", route + "status", None
    try:
        status, out = client._request(method, path, body)
    except KsUnavailable:
        print(json.dumps({"ok": False, "error": {"code": "unavailable"}}))
        return 2
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if status < 400 and out.get("ok") else (3 if status == 409 else 2)


if __name__ == "__main__":
    raise SystemExit(main())
