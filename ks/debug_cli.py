"""Read local CTX nginx access logs and journal events."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import gzip
import json
from math import ceil, floor
from pathlib import Path
import re
import subprocess

from ks.http_observability import IDENTIFIER, METHODS, REQUEST_ID

ACCESS_LOG = Path("/var/log/nginx/access.log")
LEGACY = re.compile(r'\[([^\]]+)\] "([^ ]+) ([^ ]+) HTTP/[^"]+" (\d{3}) ')
LEGACY_ROUTES = frozenset({"/v1/search", "/healthz", "/readyz"})


def _time(value: str, now: float) -> float:
    relative = re.fullmatch(r"([1-9][0-9]{0,5})([mhd])", value)
    if relative:
        return now - int(relative[1]) * {"m": 60, "h": 3600, "d": 86400}[relative[2]]
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("timestamps require an offset or Z")
    return stamp.timestamp()


def _utc(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat()


def _number(value: str) -> float | None:
    # nginx can report a series of upstream attempts, or omit missing values.
    samples = re.findall(r"\d+\.\d+", value)
    return sum(map(float, samples)) * 1000 if samples else None


def _edge(line: str) -> dict:
    if line.startswith("{"):
        row = json.loads(line)
        return {
            "ts": float(row["ts"]), "request_id": row["request_id"],
            "route": row["route"], "method": row["method"], "status": int(row["status"]),
            "duration_ms": round(row["request_s"] * 1000, 3),
            "upstream_status": row["upstream_status"] or "-",
            "upstream_ms": _number(row["upstream_s"]),
            "upstream_headers_ms": _number(row["upstream_headers_s"]),
        }
    entry = LEGACY.search(line)
    if entry is None:
        raise ValueError("unrecognized access log entry")
    route = entry[3].partition("?")[0]
    return {
        "ts": datetime.strptime(entry[1], "%d/%b/%Y:%H:%M:%S %z").timestamp(),
        "route": route if route in LEGACY_ROUTES else "legacy_other",
        "method": entry[2] if entry[2] in METHODS else "OTHER",
        "status": int(entry[4]),
    }


def _access(path: Path, start: float, end: float, request_id: str | None):
    rows = []
    files = set()
    warnings = []
    malformed = 0
    oldest = None
    try:
        candidates = sorted(path.parent.iterdir())
    except OSError:
        return rows, None, ["nginx log directory unavailable"]
    for source in candidates:
        if source != path and not re.fullmatch(re.escape(path.name) + r"\.\d+(?:\.gz)?", source.name):
            continue
        try:
            stat = source.stat()
            identity = stat.st_dev, stat.st_ino
            if identity in files:
                continue
            files.add(identity)
            opener = gzip.open if source.suffix == ".gz" else open
            with opener(source, "rt", encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    try:
                        row = _edge(line)
                    except (ValueError, KeyError, TypeError):
                        malformed += 1
                        continue
                    ts = row["ts"]
                    if oldest is None or ts < oldest:
                        oldest = ts
                    if start <= ts < end and (request_id is None or row.get("request_id") == request_id):
                        rows.append(row)
        except (OSError, EOFError):
            warnings.append(f"cannot read nginx log {source.name}")
    if malformed:
        warnings.append(f"unparsed nginx log entries: {malformed}")
    if not files:
        warnings.append("nginx access logs unavailable")
    return rows, oldest, warnings


def _journal(start: float, end: float, request_id: str | None):
    command = [
        "journalctl", "--no-pager", "--quiet", "-o", "json",
        "--since", f"@{floor(start)}", "--until", f"@{ceil(end)}", f"SYSLOG_IDENTIFIER={IDENTIFIER}",
    ]
    if request_id is not None:
        command.append(f"CTX_REQUEST_ID={request_id}")
    events = defaultdict(dict)
    warnings = []
    try:
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as proc:
            for line in proc.stdout:
                try:
                    outer = json.loads(line)
                    ts = int(outer["__REALTIME_TIMESTAMP"]) / 1_000_000
                    event = json.loads(outer["MESSAGE"])
                    rid = event.pop("request_id")
                    kind = event.pop("event")
                    if (start <= ts < end and rid == outer.get("CTX_REQUEST_ID")
                            and REQUEST_ID.fullmatch(rid)
                            and kind in {"http", "search_start", "search_finish"}):
                        events[rid][kind] = {"ts": ts, **event}
                except (ValueError, KeyError, TypeError):
                    warnings.append("unparsed CTX journal entries")
            if proc.wait() != 0:
                warnings.append("CTX journal unavailable")
    except OSError:
        warnings.append("CTX journal unavailable")
    return events, sorted(set(warnings))


def _cause(edge: dict, events: dict) -> str | None:
    status = edge["status"]
    if status < 400:
        return None
    if status == 499:
        return "client_closed"
    app = events.get("http", {})
    worker = events.get("search_finish", {})
    if edge.get("request_id") and edge.get("upstream_headers_ms") is None:
        if status == 504:
            return "nginx_upstream_timeout"
        if status in (502, 503):
            return "nginx_upstream_unavailable"
        if edge.get("upstream_status") == "-":
            return f"nginx_{status}"
    if app.get("status") == status:
        if app.get("reason"):
            return app["reason"]
        if app.get("error") == "not_ready" and worker.get("failed_phase") == "db_connect":
            return "db_connect"
        return app.get("error") or "unknown"
    return "unknown"


def _p95(samples: list[float]) -> float | None:
    return sorted(samples)[ceil(len(samples) * 0.95) - 1] if samples else None


def _summary(rows: list[dict], events: dict) -> dict:
    groups = defaultdict(list)
    search = Counter()
    wait = []
    phases = defaultdict(list)
    for row in rows:
        observed = events.get(row.get("request_id"), {})
        app = observed.get("http", {})
        groups[(row["method"], app.get("route") or row["route"])].append((row, observed))
        if row["method"] != "POST" or row["route"] != "/v1/search":
            continue
        worker = observed.get("search_finish", {})
        work = worker or observed.get("search_start") or app
        if "worker_wait_ms" in work:
            wait.append(work["worker_wait_ms"])
        for phase, ms in worker.get("phase_ms", {}).items():
            phases[phase].append(ms)
        reason = _cause(row, observed)
        if row["status"] == 200:
            outcome = ("empty" if worker["hits"] == 0 else "hits") if "hits" in worker else "unknown"
        else:
            outcome = reason or "unknown"
        search[(work.get("mode", "unknown"), work.get("script", "unknown"), outcome)] += 1

    routes = []
    for (method, route), entries in sorted(groups.items()):
        status = Counter(row["status"] for row, _ in entries)
        causes = Counter(c for row, data in entries if (c := _cause(row, data)) is not None)
        samples = [row["duration_ms"] for row, _ in entries if "duration_ms" in row]
        routes.append({
            "method": method, "route": route, "requests": len(entries), "statuses": dict(status),
            "failure_rate": sum(causes.values()) / len(entries),
            "5xx_rate": sum(n for code, n in status.items() if 500 <= code < 600) / len(entries),
            "matched_app": sum("http" in data for _, data in entries), "causes": dict(causes),
            "p95_ms": _p95(samples), "duration_samples": len(samples),
        })
    return {
        "requests": len(rows), "matched_app": sum(route["matched_app"] for route in routes),
        "legacy_requests": sum("request_id" not in row for row in rows),
        "routes": routes, "search": [
            {"mode": mode, "script": script, "outcome": outcome, "requests": n}
            for (mode, script, outcome), n in sorted(search.items())
        ],
        "search_worker_wait_ms": {"p95": _p95(wait), "samples": len(wait)},
        "search_phase_ms": {
            name: {"p95": _p95(samples), "samples": len(samples)}
            for name, samples in sorted(phases.items())
        },
    }


def main(argv: list[str] | None = None, *, prog: str = "ctx debug") -> int:
    parser = argparse.ArgumentParser(prog=prog, description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    summary = commands.add_parser("summary", help="Summarize access log and journal coverage")
    request = commands.add_parser("request", help="Show a single request across nginx and CTX")
    request.add_argument("request_id")
    for sub in (summary, request):
        sub.add_argument("--since", default="24h", help="Duration (24h, 7d) or ISO-8601 timestamp")
        sub.add_argument("--until", help="Exclusive end (default: now)")
        sub.add_argument("--access-log", type=Path, default=ACCESS_LOG)

    args = parser.parse_args(argv)
    rid = getattr(args, "request_id", None)
    if rid is not None and not REQUEST_ID.fullmatch(rid):
        parser.error("request_id must be a lowercase nginx ID or CTX UUID")
    now = datetime.now(timezone.utc).timestamp()
    try:
        start = _time(args.since, now)
        end = _time(args.until, now) if args.until else now
        if start >= end:
            raise ValueError("since must precede until")
    except (ValueError, OverflowError) as exc:
        parser.error(str(exc))

    rows, oldest, warnings = _access(args.access_log, start, end, rid)
    events, journal_warnings = _journal(start, end, rid)
    warnings.extend(journal_warnings)
    if end > now:
        warnings.append("requested interval has not ended")
    if oldest is None or start < oldest:
        warnings.append("nginx log coverage before the first retained entry is unknown")

    if rid is None:
        out = _summary(rows, events)
        if out["matched_app"] < out["requests"]:
            warnings.append("some nginx requests have no correlated CTX HTTP event")
    else:
        observed = events.get(rid, {})
        timeline = [{"event": "nginx", **row} for row in rows]
        timeline.extend({"event": kind, **record} for kind, record in observed.items())
        timeline.sort(key=lambda entry: entry["ts"])
        edge = max(rows, key=lambda row: row["ts"], default=None)
        app = observed.get("http")
        out = {
            "request_id": rid, "timeline": timeline,
            "last_confirmed": timeline[-1]["event"] if timeline else None,
            "cause": _cause(edge, observed) if edge else _cause(app, observed) if app else "unknown",
        }
    out.update(since=_utc(start), until=_utc(end), warnings=warnings)
    print(json.dumps(out, indent=2, sort_keys=True))
    return int(rid is not None and not out["timeline"])
