"""Record public metrics from a release test run or rebuild the Pages site."""

import argparse
from html import escape
import json
import os
from pathlib import Path
import re
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from xml.etree import ElementTree

REPO = "glebvmx/ctx"
REPO_URL = f"https://github.com/{REPO}"
API = f"https://api.github.com/repos/{REPO}"
METRICS = ("passed", "failed", "skipped", "errors")
TAG = re.compile(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
ASSET = re.compile(r"quality-(v[0-9.]+)-([0-9a-f]{40})-([0-9]+)-([0-9]+)\.json")
HERE = Path(__file__).resolve().parent


def read_json(path):
    return json.loads(path.read_text())


def encoded(record):
    return (json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n").encode()


def counts(suites):
    return {metric: sum(item[metric] for item in suites.values()) for metric in METRICS}


def record(directory, output):
    result = {
        "stage": (directory / "stage").read_text().strip(),
        "coverage": None, "duration": None, "suites": {}, "tests": None,
        "showcase": None, "dependency_scan": None, "replay": None,
    }
    junit = directory / "junit.xml"
    if junit.exists():
        root = ElementTree.parse(junit).getroot()
        for case in root.iter("testcase"):
            path = case.get("classname", "").split(".")
            module = path[-1]
            if module == "test_dashboard":
                suite = "Dashboard and OAuth"
            elif module.startswith("test_http_"):
                suite = "HTTP API"
            elif module in ("test_search", "test_retrieval_v02", "test_import_get"):
                suite = "Retrieval and sources"
            else:
                suite = next((part for part in path if re.fullmatch(r"stage[0-9]+", part)), "other")
            metrics = result["suites"].setdefault(suite, dict.fromkeys(METRICS, 0))
            status = next((label for node, label in (("error", "errors"), ("failure", "failed"),
                                                     ("skipped", "skipped"))
                           if case.find(node) is not None), "passed")
            metrics[status] += 1
        result["duration"] = round(sum(float(suite.get("time", "0"))
                                       for suite in root.iter("testsuite")), 2)
        result["tests"] = counts(result["suites"])
    coverage = directory / "coverage.json"
    if coverage.exists():
        result["coverage"] = round(read_json(coverage)["totals"]["percent_covered"], 2)
    for kind in ("showcase", "scan"):
        status = directory / kind
        if not status.exists():
            continue
        if kind == "showcase":
            result["showcase"] = status.read_text().strip()
            if result["showcase"] == "passed":
                result["replay"] = replay(read_json(directory / "replay.json"))
        else:
            result["dependency_scan"] = read_json(status)
    linux_check = directory / "linux-rag"
    if linux_check.exists():
        status = linux_check.read_text().strip()
        if status not in ("passed", "failed"):
            raise ValueError("invalid Linux replay status")
        result["linux_rag"] = status
        if status == "passed":
            model_run = read_json(HERE.parent / "examples/linux-stable/record.json")
            answer = model_run["answer"]
            passage = model_run["evidence"][answer["source"] - 1]
            result["linux_replay"] = {
                "question": model_run["question"], "model": model_run["model"], "recorded_at": model_run["recorded_at"],
                "en": answer["answer_en"], "ru": answer["answer_ru"], "commit": model_run["commit"],
                "path": passage["path"], "first": answer["first_line"], "last": answer["last_line"],
            }
    output.write_bytes(encoded(result))


def replay(data):
    source = data["source"]
    fixture = HERE.parent / "examples" / "engineering-workflow" / "retry-policy.txt"
    if source["path"] != fixture.name or source["text"].strip() != fixture.read_text().strip():
        raise ValueError("showcase source differs from the published fixture")
    return {
        **{section: {field: data[section][field] for field in fields} for section, fields in (
            ("task", ("id", "title", "description", "status")),
            ("gate", ("id", "title", "status")), ("next", ("id", "title", "status")),
            ("release", ("id", "title", "status")),
            ("source", ("path", "chunk_id", "citation", "digest", "text")),
            ("isolation", ("workspace", "path", "cross_workspace_http")),
        )},
        "workspace": data["workspace"], "blocker": data["blocker"],
    }


def request(url, token=None, data=None):
    if token and not (url.startswith(API + "/") or
                      url.startswith(f"https://uploads.github.com/repos/{REPO}/releases/")):
        raise ValueError("unexpected GitHub API endpoint")
    req = Request(url, data=data, headers={
        "Accept": "application/vnd.github+json", "User-Agent": "ctx-quality",
        "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json",
    })
    if token:
        req.add_unredirected_header("Authorization", "Bearer " + token)
    with urlopen(req, timeout=30) as response:
        return response.read()


def api(path, token=None):
    return json.loads(request(API + "/" + path, token))


def paginate(path, token=None, key=None):
    separator = "&" if "?" in path else "?"
    for page in range(1, 1001):
        payload = api(f"{path}{separator}per_page=100&page={page}", token)
        rows = payload[key] if key else payload
        yield from rows
        if len(rows) < 100:
            return
    raise RuntimeError("GitHub pagination limit exceeded")


def archive(report, outcome):
    token = os.environ["GITHUB_TOKEN"]
    tag, sha = os.environ["GITHUB_REF_NAME"], os.environ["GITHUB_SHA"]
    run, attempt = int(os.environ["GITHUB_RUN_ID"]), int(os.environ["GITHUB_RUN_ATTEMPT"])
    if not TAG.fullmatch(tag) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("expected a stable release tag and commit SHA")
    if api(f"git/ref/tags/{tag}", token)["object"]["sha"] != sha:
        raise ValueError("published ref differs from the tested commit")
    for _ in range(18):
        try:
            release = api(f"releases/tags/{tag}", token)
            break
        except HTTPError as exc:
            if exc.code != 404:
                raise
            time.sleep(5)
    else:
        raise RuntimeError("GitHub release was not created in time")
    if report.is_file():
        data = read_json(report)
        status = "incomplete"
        if outcome == "success" or (outcome == "failure" and data.get("tests") is not None):
            status = outcome
        if outcome == "success" and data["stage"] != "complete":
            raise ValueError("successful run has an unfinished report")
    else:
        jobs = api(f"actions/runs/{run}/attempts/{attempt}/jobs", token)["jobs"]
        steps = [step["name"] for job in jobs if job["name"] == "verify"
                 for step in job.get("steps", []) if step["conclusion"] in {"failure", "cancelled"}]
        stages = {"Fetch the published tag anonymously": "checkout", "Build and install": "build",
                  "Run tests and showcase": "tests", "Dependency scan": "dependency-scan"}
        data = {"stage": stages.get(steps[0], "report") if steps else "runner or report"}
        status = "incomplete"
    data.update(tag=tag, sha=sha, run=run, attempt=attempt, status=status)
    name = f"quality-{tag}-{sha}-{run}-{attempt}.json"
    payload = encoded(data)

    def already_saved():
        assets = paginate(f"releases/{release['id']}/assets", token)
        existing = next((asset for asset in assets if asset["name"] == name), None)
        if not existing:
            return False
        if request(existing["browser_download_url"]) != payload:
            raise ValueError("a different report already exists for this attempt")
        return True

    if not already_saved():
        try:
            target = f"https://uploads.github.com/repos/{REPO}/releases/{release['id']}/assets?name={name}"
            request(target, token, payload)
        except (HTTPError, TimeoutError, URLError):
            if not already_saved():
                raise


def tag_version(tag):
    return tuple(map(int, tag[1:].split(".")))


def history(token=None):
    releases = [row for row in paginate("releases", token)
                if TAG.fullmatch(row["tag_name"]) and not (row["draft"] or row["prerelease"])]
    tags = {row["tag_name"]: api(f"git/ref/tags/{row['tag_name']}", token)["object"]["sha"]
            for row in releases}
    records = {}
    for release in releases:
        tag = release["tag_name"]
        for asset in paginate(f"releases/{release['id']}/assets", token):
            match = ASSET.fullmatch(asset["name"])
            if match is None or match.group(1, 2) != (tag, tags[tag]):
                continue
            item = json.loads(request(asset["browser_download_url"]))
            if match.groups() != (item["tag"], item["sha"], str(item["run"]), str(item["attempt"])):
                raise ValueError("release report identity does not match its asset name")
            records[item["run"], item["attempt"]] = item
    # The initial runs predate report artifacts. Counts come from the audited runs.
    initial = {47893785150: (117, 1), 47895375498: (118, 0)}
    for run in paginate("actions/runs?event=push", token, "workflow_runs"):
        tag, sha = run["head_branch"], run["head_sha"]
        key = (run["id"], run["run_attempt"])
        if run["path"] != ".github/workflows/release.yml" or tags.get(tag) != sha or key in records:
            continue
        state = run["status"]
        item = {"tag": tag, "sha": sha, "run": key[0], "attempt": key[1],
                "status": "incomplete", "stage": state if state != "completed" else "report"}
        if key[0] in initial and key[1] == 1:
            passed, failed = initial[key[0]]
            item.update(status=run["conclusion"], stage="complete",
                        tests={"passed": passed, "failed": failed})
        records[key] = item
    return tags, sorted(records.values(), key=lambda item: (item["run"], item["attempt"]), reverse=True)


def html_page(title, main, prefix=""):
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} · CTX</title><link rel="stylesheet" href="{prefix}style.css"></head>
<body><header><nav><a class="brand" href="{prefix}">CTX</a>
<a href="{prefix}quality/">Quality</a><a href="{prefix}docs/">Docs</a>
<a href="{REPO_URL}">GitHub ↗</a></nav></header><main>{main}</main></body></html>"""


def value(item, key):
    item = item.get(key)
    return "N/A" if item is None else escape(str(item))


def run_link(item, label=None):
    name = label or f"{item['tag']} · {item['sha'][:7]} · {item['status']}"
    return f'<a href="{REPO_URL}/actions/runs/{item["run"]}/attempts/{item["attempt"]}">{escape(name)}</a>'


def quality(tags, records):
    latest = max(tags, key=tag_version)
    current = next((item for item in records if item["tag"] == latest), {})
    success = next((item for item in records if item["status"] == "success"), None)
    tests = current.get("tests") or {}
    stats = "".join(f"<div><dt>{metric.title()}</dt><dd>{value(tests, metric)}</dd></div>"
                    for metric in METRICS)
    scan = current.get("dependency_scan") or {}
    suites = current.get("suites") or {}
    rows = "".join(
        f"<tr><th scope='row'>{escape(name)}</th>" +
        "".join(f"<td>{value(metrics, key)}</td>" for key in METRICS) + "</tr>"
        for name, metrics in sorted(suites.items())
    )
    suite_table = ("<table><thead><tr><th>Suite</th>" +
                   "".join(f"<th>{key.title()}</th>" for key in METRICS) +
                   "</tr></thead><tbody>" + rows + "</tbody></table>") if rows else "<p>N/A</p>"
    max_tests = max((row["tests"].get("passed", 0) for row in records if row.get("tests")), default=0)
    attempts = []
    for item in records:
        passed = (item.get("tests") or {}).get("passed")
        chart = f"<meter max='{max_tests}' value='{passed}'>{passed}</meter> {passed} passed" if (
            passed is not None and max_tests) else "N/A"
        attempts.append(f"<li>{run_link(item)} <span>{chart}</span></li>")
    return f"""<h1>Release quality</h1>
<p class="lead"><a href="{REPO_URL}/releases/tag/{latest}">{latest}</a> ·
<code>{tags[latest][:7]}</code> · {run_link(current, current['status']) if current else 'incomplete'}</p>
<p>Last attempt · {run_link(records[0]) if records else 'N/A'}<br>
Last successful run · {run_link(success) if success else 'N/A'}</p>
<dl class="metrics">{stats}</dl>
<section><h2>Latest release checks</h2><dl>
<dt>Stage</dt><dd>{value(current, 'stage')}</dd>
<dt>Test duration (seconds)</dt><dd>{value(current, 'duration')}</dd>
<dt>Line coverage (%)</dt><dd>{value(current, 'coverage')}</dd>
<dt>Showcase</dt><dd>{value(current, 'showcase')}</dd>
<dt>Linux stable RAG replay</dt><dd>{value(current, 'linux_rag')}</dd>
<dt>Dependency scan</dt><dd>{value(scan, 'tool')} · {value(scan, 'status')} ·
{value(scan, 'findings')} findings · {value(scan, 'time')}</dd></dl></section>
<section><h2>Suites</h2>{suite_table}</section><section><h2>Run history</h2>
<ul class="history">{''.join(attempts)}</ul></section>"""


def showcase(records):
    verified = next((row for row in records if row.get("linux_rag") == "passed" and row.get("linux_replay")), None)
    if verified:
        replay = verified["linux_replay"]
        if not re.fullmatch(r"[0-9a-f]{40}", replay["commit"]) or replay["path"] != "drivers/block/nbd.c":
            raise ValueError("invalid upstream citation")
        source = (f"https://github.com/gregkh/linux/blob/{replay['commit']}/{replay['path']}"
                  f"#L{int(replay['first'])}-L{int(replay['last'])}")
        record_url = f"{REPO_URL}/blob/{verified['tag']}/examples/linux-stable/record.json"
        return f"""<p class="eyebrow">Recorded model run · {run_link(verified, verified['tag'])}</p>
<h1>Linux stable in CTX</h1><p class="lead">{value(replay, 'question')}</p>
<section><h2>Model answer</h2><p>{value(replay, 'en')}</p><p lang="ru">{value(replay, 'ru')}</p>
<p><a href="{source}">Read the cited lines in Linux stable</a></p></section>
<section><h2>Reproduce the answer</h2><p>CTX retrieves source passages from a pinned kernel commit.
OpenRouter generated the recorded answer using those passages. CI repeats retrieval, checks the citation and matches the reviewed recording against its fingerprint.</p>
<p>Model: {value(replay, 'model')} · {value(replay, 'recorded_at')}</p>
<p><a href="{record_url}">Model record and evidence hashes</a> · {run_link(verified, "Verification run")}</p></section>"""
    item = next((item for item in records if item.get("replay")), None)
    if not item:
        return "<h1>Engineering Memory in Action</h1><p>A recorded showcase is pending.</p>"
    data = item["replay"]
    task, gate, release, next_task, source = (data[key] for key in ("task", "gate", "release", "next", "source"))
    tag = item["tag"]
    path = f"examples/engineering-workflow/{source['path']}"
    return f"""<p class="eyebrow">Recorded run · {run_link(item, tag)}</p>
<h1>Engineering Memory in Action</h1>
<p class="lead">A new agent session asks why automatic retry is blocked and which work can continue.</p>
<p><a class="button" href="#task">Open task</a></p>
<section id="task"><h2>{value(task, 'title')}</h2><p>{value(task, 'status')} · <code>{value(task, 'id')}</code></p>
<h3>What the task card says</h3><p>{value(task, 'description')}</p>
<h3>What CTX recovered</h3><p>{value(data, 'blocker')} <a href="#source">Read the engineering record</a>.</p>
<p>The record confirms the retry delay is already enforced. <strong>{value(release, 'title')}</strong>
depends on this task and <strong>{value(gate, 'title')}</strong>. The next available task is
<strong>{value(next_task, 'title')}</strong>.</p></section>
<section id="source"><h2>Engineering record</h2><p>Workspace <code>{value(data, 'workspace')}</code></p>
<pre>{value(source, 'text')}</pre>
<p><a href="{REPO_URL}/blob/{tag}/{path}#L1-L3">Open the synthetic source at {tag} ↗</a></p>
<details><summary>Citation and content hash</summary><p><code>{value(source, 'citation')}</code></p>
<p><code>{value(source, 'digest')}</code></p></details>
<p>The other workspace found its own retry policy. A request for this corpus using that
workspace's credential returned HTTP {data['isolation']['cross_workspace_http']}.</p></section>"""


def documentation(tags):
    tag = max(tags, key=tag_version)
    release = f"{REPO_URL}/blob/{tag}"
    reference, russian = f"{REPO_URL}/blob/main", ""
    quickstart = f'<p><a href="{release}/README.md#quick-start">Run the task workflow from {tag}</a>.</p>'
    if tag_version(tag) >= (0, 1, 3):
        reference = release
        russian = f'<p lang="ru"><a href="{release}/README.ru.md">Документация на русском</a></p>'
        quickstart = f"""<pre>git clone --branch {tag} --single-branch {REPO_URL}.git &amp;&amp;
  cd ctx &amp;&amp;
  python3 -m venv .venv &amp;&amp;
  . .venv/bin/activate &amp;&amp;
  python -m pip install . &amp;&amp;
  bash examples/linux-stable/replay.sh</pre>
<p>The replay prints the recorded answer and verified Linux citation. It uses Bash, Docker, Git,
Python 3.10+ and access to GitHub, PyPI and Docker Hub. Replay needs no model API key.
<a href="{release}/examples/linux-stable/README.md">Linux example walkthrough</a></p>"""
    navigation = (HERE / "docs-nav.html").read_text(encoding="utf-8")
    return f"""<h1>Run CTX</h1><p class="lead">Use a release tag and a disposable local PostgreSQL database.</p>
{quickstart}
{navigation.format(reference=reference, russian=russian)}
<section><h2>Self-host</h2><p>Provision PostgreSQL and configure <code>KS_PG_DSN</code> and the
read/write scopes in <code>KS_HTTP_PRINCIPALS_FILE</code>. Run <code>python -m ks.http_app</code>
behind an HTTPS reverse proxy. See the <a href="{REPO_URL}/blob/{tag}/README.md">release README</a>
for storage, migrations, retrieval and testing.</p></section>
<section><h2>GitHub sign-in</h2><p>Register a GitHub OAuth App with callback
<code>https://YOUR-CTX-HOST/dashboard/auth/github/callback</code>. Set
<code>CTX_GITHUB_CLIENT_ID</code> and <code>CTX_GITHUB_CLIENT_SECRET</code> on the CTX backend.
Set <code>KS_DASHBOARD_CONFIG_FILE</code> to a protected JSON file containing your HTTPS <code>origin</code>,
a 32-byte hex <code>session_key</code> and <code>github_access</code> mapping numeric GitHub IDs to
workspace lists. Run the Dashboard in one process. If GitLab is also configured, its grants remain
separate. GitHub users only receive the Dashboard workspace grants you assign.</p></section>"""


def build(output, tags, records):
    for folder, title, page in (("", "Engineering Memory", showcase(records)),
                                ("quality", "Quality", quality(tags, records)),
                                ("docs", "Docs", documentation(tags))):
        directory = output / folder
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "index.html").write_text(html_page(title, page, "../" if folder else "./"),
                                              encoding="utf-8")
    (output / "style.css").write_bytes((HERE / "style.css").read_bytes())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    command = parser.add_subparsers(dest="mode", required=True)
    collect = command.add_parser("record")
    collect.add_argument("directory", type=Path)
    collect.add_argument("output", type=Path)
    save = command.add_parser("archive")
    save.add_argument("report", type=Path)
    save.add_argument("outcome")
    site = command.add_parser("site")
    site.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.mode == "record":
        record(args.directory, args.output)
    elif args.mode == "archive":
        archive(args.report, args.outcome)
    else:
        build(args.output, *history(os.environ.get("GITHUB_TOKEN")))
