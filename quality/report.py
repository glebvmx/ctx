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
            ("isolation", ("namespace", "path", "cross_namespace_http")),
        )},
        "namespace": data["namespace"], "blocker": data["blocker"],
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
    detail = attempt_info(run, attempt, token)
    data.update(tag=tag, sha=sha, run=run, attempt=attempt, status=status,
                started_at=detail.get("run_started_at") or detail["created_at"])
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


def attempt_info(run, attempt, token):
    return api(f"actions/runs/{run}/attempts/{attempt}", token)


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
            item.setdefault("started_at", asset["created_at"])
            records[item["run"], item["attempt"]] = item
    # The initial runs predate report artifacts. Counts come from the audited runs.
    initial = {47893785150: (117, 1), 47895375498: (118, 0)}
    for run in paginate("actions/runs?event=push", token, "workflow_runs"):
        tag, sha = run["head_branch"], run["head_sha"]
        if run["path"] != ".github/workflows/release.yml" or tags.get(tag) != sha:
            continue
        for number in range(1, run["run_attempt"] + 1):
            key = (run["id"], number)
            detail = run
            if number < run["run_attempt"]:
                try:
                    detail = attempt_info(run["id"], number, token)
                except HTTPError as exc:
                    if exc.code != 404:
                        raise
                    detail = {"status": "completed", "run_started_at": run["created_at"] if number == 1 else None}
            started_at = detail.get("run_started_at") or detail.get("created_at")
            if key in records:
                if started_at:
                    records[key]["started_at"] = started_at
                continue
            state = detail["status"]
            item = {"tag": tag, "sha": sha, "run": key[0], "attempt": number,
                    "started_at": started_at, "status": "incomplete",
                    "stage": state if state != "completed" else "report"}
            if key[0] in initial and number == 1 and detail.get("conclusion"):
                passed, failed = initial[key[0]]
                item.update(status=detail["conclusion"], stage="complete",
                            tests={"passed": passed, "failed": failed})
            records[key] = item
    return tags, sorted(records.values(),
                        key=lambda item: (item["started_at"] or "", item["run"], item["attempt"]),
                        reverse=True)


# Only display labels are translated. Release records keep their published values.
RUSSIAN = {
    "Quality": "Проверки", "Docs": "Документация", "Engineering Memory": "Инженерная память",
    "Release quality": "Проверки релиза", "Last attempt": "Последняя попытка",
    "Last successful run": "Последний успешный запуск", "Latest release checks": "Проверки последнего релиза",
    "Stage": "Этап", "Test duration (seconds)": "Время тестирования (с)",
    "Line coverage (%)": "Покрытие строк (%)", "Showcase": "Демонстрационный сценарий",
    "Linux stable RAG replay": "Проверка RAG на Linux stable", "Dependency scan": "Проверка зависимостей",
    "Findings": "Найдено проблем", "Suites": "Наборы тестов", "Suite": "Набор",
    "Run history": "История запусков", "Tests passed": "Пройдено тестов",
    "Passed": "Пройдено", "Failed": "Провалено", "Skipped": "Пропущено", "Errors": "Ошибки",
    "success": "успешно", "failure": "сбой", "cancelled": "отменён", "incomplete": "не завершён",
    "complete": "завершён", "queued": "в очереди", "in_progress": "выполняется",
    "waiting": "ожидание", "pending": "ожидание", "requested": "запрошен",
    "action_required": "требуется действие", "neutral": "без оценки", "timed_out": "истекло время",
    "skipped": "пропущено", "stale": "устарел", "checkout": "получение исходников",
    "build": "сборка", "database": "подготовка базы", "tests": "тесты", "showcase": "сценарий",
    "linux-rag": "поиск по Linux stable", "dependency-scan": "проверка зависимостей",
    "report": "подготовка отчёта", "runner or report": "раннер или подготовка отчёта",
    "passed": "успешно", "failed": "сбой", "unavailable": "недоступна",
    "clean": "проверка пройдена", "findings": "найдены проблемы",
    "other": "Прочие", "Dashboard and OAuth": "Веб-панель и OAuth",
    "HTTP API": "HTTP API", "Retrieval and sources": "Поиск и источники",
    "blocked": "заблокирована", "ready": "готова", "No data (N/A)": "Нет данных (N/A)",
    "No release has been published.": "Пока нет опубликованных релизов.",
    "No runs recorded.": "Пока нет записанных запусков.",
    "Enable automatic retries": "Включить автоматические повторные попытки",
    "The worker does not enforce the retry delay yet.": "Обработчик пока не выдерживает задержку перед повторной попыткой.",
    "Release acceptance requires the failover rehearsal.": "Для приёмки релиза нужно проверить переключение при отказе.",
    "Accept the worker release": "Принять релиз обработчика",
    "Rehearse worker failover": "Проверить переключение обработчика при отказе",
    "Update the operator runbook": "Обновить инструкцию дежурного",
    "When disconnecting an NBD device with multiple connections, which command does Linux send and on which connections?":
        "Какую команду Linux отправляет при отключении сетевого блочного устройства (NBD) с несколькими соединениями "
        "и по каким соединениям она уходит?",
}


def label(text, lang):
    if lang == "ru":
        if re.fullmatch(r"stage[0-9]+", text):
            return f"Этап {text[5:]}"
        return RUSSIAN.get(text, text)
    return text


def html_page(title, main, folder, lang):
    prefix = "../" if folder else "./"
    site_root = prefix + "../" if lang == "ru" else prefix
    other = "en" if lang == "ru" else "ru"
    other_url = site_root + ("ru/" if other == "ru" else "") + (folder + "/" if folder else "")
    other_label = "English" if other == "en" else "Русский"
    return f"""<!doctype html>
<html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{label(title, lang)} · CTX</title><link rel="stylesheet" href="{site_root}style.css">
<link rel="alternate" hreflang="{other}" href="{other_url}"></head>
<body><header><nav><a class="brand" href="{prefix}">CTX</a>
<a href="{other_url}" hreflang="{other}" lang="{other}">{other_label}</a>
<a href="{prefix}quality/">{label("Quality", lang)}</a><a href="{prefix}docs/">{label("Docs", lang)}</a>
<a href="{REPO_URL}">GitHub ↗</a></nav></header><main>{main}</main></body></html>"""


def value(item, key, lang="en"):
    item = item.get(key)
    return escape(label("No data (N/A)" if item is None else str(item), lang))


def run_link(item, lang, name=None):
    name = name or f"{item['tag']} · {item['sha'][:7]} · {label(item['status'], lang)}"
    return f'<a href="{REPO_URL}/actions/runs/{item["run"]}/attempts/{item["attempt"]}">{escape(name)}</a>'


def quality(tags, records, lang):
    def t(text):
        return label(text, lang)

    if not tags:
        return f"<h1>{t('Release quality')}</h1><p>{t('No release has been published.')}</p>"
    latest = max(tags, key=tag_version)
    current = next((item for item in records if item["tag"] == latest), {})
    success = next((item for item in records if item["status"] == "success"), None)
    tests = current.get("tests") or {}
    stats = "".join(f"<div><dt>{t(metric.title())}</dt><dd>{value(tests, metric, lang)}</dd></div>"
                    for metric in METRICS)
    scan = current.get("dependency_scan") or {}
    suites = current.get("suites") or {}
    rows = "".join(
        f"<tr><th scope='row'>{escape(t(name))}</th>" +
        "".join(f"<td>{value(metrics, key, lang)}</td>" for key in METRICS) + "</tr>"
        for name, metrics in sorted(suites.items())
    )
    suite_table = (f"<table><thead><tr><th>{t('Suite')}</th>" +
                   "".join(f"<th>{t(key.title())}</th>" for key in METRICS) +
                   "</tr></thead><tbody>" + rows + "</tbody></table>") if rows else f"<p>{t('No data (N/A)')}</p>"
    max_tests = max((row["tests"].get("passed", 0) for row in records if row.get("tests")), default=0)
    attempts = []
    for item in records:
        passed = (item.get("tests") or {}).get("passed")
        chart = (f"{t('Tests passed')} · <meter max='{max_tests}' value='{passed}'>{passed}</meter> {passed}"
                 if passed is not None and max_tests else t("No data (N/A)"))
        attempts.append(f"<li>{run_link(item, lang)} <span>{chart}</span></li>")
    details = (("Stage", "stage"), ("Test duration (seconds)", "duration"), ("Line coverage (%)", "coverage"),
               ("Showcase", "showcase"), ("Linux stable RAG replay", "linux_rag"))
    result = run_link(current, lang, t(current["status"])) if current else t("incomplete")
    return f"""<h1>{t('Release quality')}</h1>
<p class="lead"><a href="{REPO_URL}/releases/tag/{latest}">{latest}</a> ·
<code>{tags[latest][:7]}</code> · {result}</p>
<p>{t('Last attempt')} · {run_link(records[0], lang) if records else t('No data (N/A)')}<br>
{t('Last successful run')} · {run_link(success, lang) if success else t('No data (N/A)')}</p>
<dl class="metrics">{stats}</dl>
<section><h2>{t('Latest release checks')}</h2><dl>
{''.join(f"<dt>{t(title)}</dt><dd>{value(current, key, lang)}</dd>" for title, key in details)}
<dt>{t('Dependency scan')}</dt><dd>{value(scan, 'tool', lang)} · {value(scan, 'status', lang)} ·
{t('Findings')} · {value(scan, 'findings', lang)} · {value(scan, 'time', lang)}</dd></dl></section>
<section><h2>{t('Suites')}</h2>{suite_table}</section><section><h2>{t('Run history')}</h2>
<ul class="history">{''.join(attempts) or '<li>' + t('No runs recorded.') + '</li>'}</ul></section>"""


def recorded_field(item, key, lang):
    # Source-language text from an unfamiliar recording is shown as a quotation.
    text = item.get(key)
    if lang == "ru" and text and text not in RUSSIAN:
        return f'Оригинал (англ.) · <span lang="en">{escape(text)}</span>'
    return value(item, key, lang)


def showcase(records, lang):
    verified = next((row for row in records if row.get("linux_rag") == "passed" and row.get("linux_replay")), None)
    if verified:
        replay = verified["linux_replay"]
        if not re.fullmatch(r"[0-9a-f]{40}", replay["commit"]) or replay["path"] != "drivers/block/nbd.c":
            raise ValueError("invalid upstream citation")
        source = (f"https://github.com/gregkh/linux/blob/{replay['commit']}/{replay['path']}"
                  f"#L{int(replay['first'])}-L{int(replay['last'])}")
        record_url = f"{REPO_URL}/blob/{verified['tag']}/examples/linux-stable/record.json"
        template = "linux.ru.html" if lang == "ru" else "linux.html"
        return (HERE / template).read_text(encoding="utf-8").format(
            tag=run_link(verified, lang, verified["tag"]), question=recorded_field(replay, "question", lang),
            answer=escape(replay[lang]), source=source, record_url=record_url, model=value(replay, "model"),
            recorded_at=value(replay, "recorded_at"),
            run=run_link(verified, lang, "Проверка в CI" if lang == "ru" else "Verification run"))
    item = next((row for row in records if row.get("replay")), None)
    if not item:
        if lang == "ru":
            return "<h1>Инженерная память в работе</h1><p>Запись демонстрационного прогона пока недоступна.</p>"
        return "<h1>Engineering Memory in Action</h1><p>A recorded showcase is pending.</p>"
    data = item["replay"]
    source = data["source"]
    path = f"examples/engineering-workflow/{source['path']}"
    template = "workflow.ru.html" if lang == "ru" else "workflow.html"
    return (HERE / template).read_text(encoding="utf-8").format(
        run=run_link(item, lang, item["tag"]), title=recorded_field(data["task"], "title", lang),
        status=value(data["task"], "status", lang), task_id=value(data["task"], "id"),
        description=recorded_field(data["task"], "description", lang), blocker=recorded_field(data, "blocker", lang),
        release=recorded_field(data["release"], "title", lang), gate=recorded_field(data["gate"], "title", lang),
        next_task=recorded_field(data["next"], "title", lang),
        namespace=value(data, "namespace" if "namespace" in data else "workspace"),
        source_text=value(source, "text"), source_url=f"{REPO_URL}/blob/{item['tag']}/{escape(path)}#L1-L3",
        tag=item["tag"], citation=value(source, "citation"), digest=value(source, "digest"),
        http=value(data["isolation"], "cross_namespace_http" if "cross_namespace_http" in data["isolation"]
                   else "cross_workspace_http"))


def documentation(tags, lang):
    if not tags:
        return f"<h1>{label('Docs', lang)}</h1><p>{label('No release has been published.', lang)}</p>"
    tag = max(tags, key=tag_version)
    release = f"{REPO_URL}/blob/{tag}"
    version = tag_version(tag)
    main = f"{REPO_URL}/blob/main"
    # v0.1.3 shipped the first Russian overview and the Linux example. The separate
    # Russian walkthrough and engineering guides were added after that immutable tag.
    reference = main if version < (0, 1, 3) or (lang == "ru" and version == (0, 1, 3)) else release
    template = "docs-nav.ru.html" if lang == "ru" else "docs-nav.html"
    if version >= (0, 1, 3):
        command = f"""<pre>git clone --branch {tag} --single-branch {REPO_URL}.git &amp;&amp;
  cd ctx &amp;&amp;
  python3 -m venv .venv &amp;&amp;
  . .venv/bin/activate &amp;&amp;
  python -m pip install . &amp;&amp;
  bash examples/linux-stable/replay.sh</pre>"""
        if lang == "ru":
            quickstart = command + f"""<p>Сценарий выводит записанный ответ модели и проверяет ссылку на строки Linux.
Для запуска нужны Bash, Docker, Git, Python 3.10+ и доступ к GitHub, PyPI и Docker Hub. Ключ модели не требуется.
<a href="{reference}/examples/linux-stable/README.ru.md">Разобрать пример с Linux</a>.</p>"""
        else:
            quickstart = command + f"""<p>The replay prints the recorded answer and verifies the Linux citation.
It uses Bash, Docker, Git, Python 3.10+ and access to GitHub, PyPI and Docker Hub. Replay needs no model API key.
<a href="{release}/examples/linux-stable/README.md">Linux example walkthrough</a>.</p>"""
    else:
        name = "Инструкция запуска релиза (англ.)" if lang == "ru" else "Run the task workflow"
        quickstart = f'<p><a href="{release}/README.md#quick-start">{name} · {tag}</a></p>'
    note = ""
    if reference == main:
        note = (f"<p>Инженерные руководства взяты из ветки <code>main</code>. Исходники примера закреплены тегом {tag}.</p>"
                if lang == "ru" else f"<p>The engineering guides track <code>main</code>. The example uses tag {tag}.</p>")
    readme = "README.ru.md" if lang == "ru" and version >= (0, 1, 3) else "README.md"
    return (HERE / template).read_text(encoding="utf-8").format(
        reference=reference, release_readme=f"{release}/{readme}", quickstart=quickstart, note=note,
        readme_language=" (англ.)" if lang == "ru" and readme == "README.md" else "")


def build(output, tags, records):
    for lang in ("en", "ru"):
        base = output if lang == "en" else output / "ru"
        for folder, title, page in (("", "Engineering Memory", showcase(records, lang)),
                                    ("quality", "Quality", quality(tags, records, lang)),
                                    ("docs", "Docs", documentation(tags, lang))):
            directory = base / folder
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "index.html").write_text(html_page(title, page, folder, lang), encoding="utf-8")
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
