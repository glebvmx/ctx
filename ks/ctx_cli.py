"""Installed command for CTX context, pinned retrieval, tasks and project plans."""

from __future__ import annotations

import argparse
import json
import sys

from ks import CLIENT_VERSION


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ctx", description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {CLIENT_VERSION}")
    commands = parser.add_subparsers(dest="command")
    for command, help_text in (
        ("context", "Begin, resume, and checkpoint a context session"),
        ("search", "Search a session's pinned sources"),
        ("get", "Read a pinned fragment"),
        ("verify", "Search and verify a citation"),
        ("sources", "List source pins and search capabilities"),
        ("task", "Read and manage tasks"),
        ("roadmap", "Read the namespace roadmap"),
        ("plan", "Validate and synchronize Git plans"),
        ("debug", "Inspect local CTX request logs"),
        ("version", "Print the installed client version as JSON"),
    ):
        commands.add_parser(command, help=help_text, add_help=False)

    args = sys.argv[1:] if argv is None else argv
    if not args:
        parser.print_help()
        return 0
    # Parse only the command selector. Each existing handler owns its own arguments.
    command = parser.parse_args(args[:1]).command
    forwarded = args[1:]
    prog = f"ctx {command}"
    if command == "version":
        argparse.ArgumentParser(prog=prog, description="Print client version.").parse_args(forwarded)
        print(json.dumps({"ok": True, "version": CLIENT_VERSION}))
        return 0
    if command in ("task", "roadmap"):
        from ks.task_cli import main as task

        return task(forwarded, prog=prog, roadmap_only=command == "roadmap")
    if command == "debug":
        from ks.debug_cli import main as debug

        return debug(forwarded, prog=prog)
    if command == "plan":
        from ks.plan_cli import main as plan

        return plan(forwarded, prog=prog)

    from ks.context_workflow import main as context

    return context(forwarded, prog=prog, retrieval_command=None if command == "context" else command)
