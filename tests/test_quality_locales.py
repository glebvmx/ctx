import json
from html.parser import HTMLParser
from pathlib import Path
import runpy
from urllib.parse import urljoin


ROOT = Path(__file__).resolve().parents[1]
REPORT = runpy.run_path(str(ROOT / "quality/report.py"))


class Links(HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.links = []
        self.feed(page)

    def handle_starttag(self, name, attrs):
        attrs = dict(attrs)
        if name in ("a", "link"):
            self.links.append(attrs)


def test_showcase_uses_the_reviewed_answer_and_same_evidence_in_both_languages(tmp_path):
    original = json.loads((ROOT / "examples/linux-stable/record.json").read_text())
    answer = original["answer"]
    source = original["evidence"][answer["source"] - 1]
    replay = dict(question=original["question"], en=answer["answer_en"], ru=answer["answer_ru"],
                  commit=original["commit"], path=source["path"], first=answer["first_line"],
                  last=answer["last_line"], model=original["model"], recorded_at=original["recorded_at"])
    item = dict(tag="v0.1.3", sha="a" * 40, status="success", stage="complete", run=17, attempt=2,
                linux_rag="passed", linux_replay=replay, tests={"passed": 12}, coverage=81.25)
    REPORT["build"](tmp_path, {item["tag"]: item["sha"]}, [item])
    en = (tmp_path / "index.html").read_text()
    ru = (tmp_path / "ru/index.html").read_text()
    assert answer["answer_en"] in en and answer["answer_ru"] not in en
    assert answer["answer_ru"] in ru and answer["answer_en"] not in ru
    assert original["question"] in en and original["question"] not in ru
    for page in (en, ru):
        assert f"{original['commit']}/{source['path']}#L{replay['first']}-L{replay['last']}" in page
        assert "/blob/v0.1.3/examples/linux-stable/record.json" in page
        assert "/actions/runs/17/attempts/2" in page
    for folder in ("", "docs/", "quality/"):
        for locale, directory, other in (("en", "", "ru/"), ("ru", "ru/", "")):
            page = (tmp_path / directory / folder / "index.html").read_text()
            assert f'<html lang="{locale}">' in page
            url = "https://example.org/ctx/" + directory + folder
            opposite = "https://example.org/ctx/" + other + folder
            links = Links(page).links
            assert any(urljoin(url, a["href"]) == opposite for a in links if a.get("lang"))
            for a in links:
                target = urljoin(url, a["href"])
                if target.startswith("https://example.org/"):
                    assert target.startswith("https://example.org/ctx/")
                    local = tmp_path / target.removeprefix("https://example.org/ctx/")
                    assert local.is_file() or (local / "index.html").is_file()
    for directory in ("", "ru"):
        quality = (tmp_path / directory / "quality/index.html").read_text()
        assert "<dd>12</dd>" in quality and "<dd>81.25</dd>" in quality


def test_failed_attempt_keeps_its_own_counts_and_previous_success():
    tags = {"v0.1.4": "a" * 40, "v0.1.3": "b" * 40}
    failed = dict(tag="v0.1.4", sha=tags["v0.1.4"], status="failure", stage="tests", run=9, attempt=2,
                  tests={"passed": 7, "failed": 2}, dependency_scan={"status": "unavailable"})
    previous = dict(tag="v0.1.3", sha=tags["v0.1.3"], status="success", run=6, attempt=1,
                    tests={"passed": 21})
    page = REPORT["quality"](tags, [failed, previous], "ru")
    assert 'runs/9/attempts/2">сбой</a>' in page
    assert 'runs/6/attempts/1">v0.1.3 · bbbbbbb · успешно</a>' in page
    assert "<dd>7</dd>" in page and "<dd>2</dd>" in page
    assert "недоступна" in page and "Нет данных (N/A)" in page
    pending = REPORT["quality"](tags, [previous], "ru")
    assert "не завершён" in pending and "<dd>21</dd>" not in pending
    assert "Пока нет записанных запусков" in REPORT["quality"](tags, [], "ru")
    assert "Пока нет опубликованных релизов" in REPORT["quality"]({}, [], "ru")
    assert "Запись демонстрационного прогона пока недоступна" in REPORT["showcase"]([], "ru")


def test_history_orders_attempts_by_time_and_recovers_missing_report(monkeypatch):
    tag, sha = "v0.2.1", "a" * 40
    run_fields = {"head_branch": tag, "head_sha": sha, "path": ".github/workflows/release.yml",
                  "status": "completed"}
    first, middle, last = (f"2026-01-0{day}T00:00:00Z" for day in (1, 2, 3))
    rerun = dict(run_fields, id=10, run_attempt=2, run_started_at=last)
    newer_run = dict(run_fields, id=11, run_attempt=1, run_started_at=middle)
    success = dict(tag=tag, sha=sha, run=11, attempt=1, status="success", stage="complete",
                   tests={"passed": 21})
    failed = dict(tag=tag, sha=sha, run=10, attempt=2, status="failure", stage="tests",
                  tests={"passed": 7, "failed": 2})
    assets = [
        {"name": f"quality-{tag}-{sha}-{item['run']}-{item['attempt']}.json",
         "created_at": last, "browser_download_url": str(item["run"])}
        for item in (success, failed)
    ]
    responses = {
        "releases": [{"id": 1, "tag_name": tag, "draft": False, "prerelease": False}],
        "releases/1/assets": assets,
        "actions/runs?event=push": [newer_run, rerun],
        f"git/ref/tags/{tag}": {"object": {"sha": sha}},
        "actions/runs/10/attempts/1": {"status": "completed", "run_started_at": first},
    }
    functions = REPORT["history"].__globals__
    monkeypatch.setitem(functions, "paginate", lambda path, *_: responses[path])
    monkeypatch.setitem(functions, "api", lambda path, *_: responses[path])
    monkeypatch.setitem(functions, "request", lambda url: json.dumps({"10": failed, "11": success}[url]))

    tags, rows = REPORT["history"]()
    assert [(item["run"], item["attempt"], item["status"]) for item in rows] == [
        (10, 2, "failure"), (11, 1, "success"), (10, 1, "incomplete"),
    ]
    page = REPORT["quality"](tags, rows, "en")
    assert 'runs/10/attempts/2">failure</a>' in page
    assert "<dd>7</dd>" in page and "<dd>2</dd>" in page


def test_historical_docs_and_workflow_preserve_provenance():
    docs = REPORT["documentation"]({"v0.1.3": "a" * 40}, "ru")
    assert "/blob/v0.1.3/README.ru.md" in docs and "/blob/main/docs/ru/architecture.md" in docs
    assert "/blob/main/examples/linux-stable/README.ru.md" in docs and "<code>main</code>" in docs
    docs = REPORT["documentation"]({"v0.1.4": "a" * 40}, "ru")
    assert "/blob/v0.1.4/examples/linux-stable/README.ru.md" in docs
    assert "/blob/v0.1.4/docs/ru/ci.md" in docs and "/blob/main/" not in docs
    legacy = REPORT["documentation"]({"v0.1.2": "a" * 40}, "ru")
    assert "/blob/v0.1.2/README.md#quick-start" in legacy and "англ." in legacy

    original = (ROOT / "examples/engineering-workflow/retry-policy.txt").read_text().strip()
    replay = dict(task=dict(title="Enable automatic retries", status="blocked", id="T1",
                            description="The worker does not enforce the retry delay yet."),
                  gate={"title": "Rehearse worker failover"}, next={"title": "Update the operator runbook"},
                  release={"title": "Accept the worker release"}, blocker="Release acceptance requires the failover rehearsal.",
                  namespace="sample", source=dict(path="retry-policy.txt", text=original, citation="L1-L3", digest="abc"),
                  isolation={"cross_namespace_http": 403})
    item = dict(tag="v0.1.2", sha="a" * 40, status="success", run=1, attempt=1, replay=replay)
    ru = REPORT["showcase"]([item], "ru")
    assert 'id="task"' in ru and "Включить автоматические" in ru and "заблокирована" in ru
    assert "Enable automatic retries" not in ru and f'<pre lang="en">{original}</pre>' in ru
    assert "/blob/v0.1.2/examples/engineering-workflow/retry-policy.txt#L1-L3" in ru
