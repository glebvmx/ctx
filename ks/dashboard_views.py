"""Server-rendered task dashboard pages."""

from html import escape
import shlex
import re
from urllib.parse import quote, urlencode, urlsplit


STATUSES = {
    "in_progress": "В работе", "review": "На проверке", "blocked": "Заблокировано", "ready": "Готово к старту",
    "backlog": "В очереди", "done": "Завершено", "cancelled": "Отменено",
}


def h(text) -> str:
    return escape(str(text), quote=True)


def frame(title, content, *, signed_in=True, breadcrumb=""):
    logout = ('<form method="post" action="/dashboard/auth/logout"><button class="quiet">Выйти</button></form>'
              if signed_in else "")
    return f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{h(title)} · CTX</title><link rel="stylesheet" href="/dashboard/assets/style.css">
<script src="/dashboard/assets/clipboard.js" defer></script></head>
<body><header class="topbar"><div class="top-inner">
<a class="brand" href="/dashboard">CTX <span>Задачи</span></a>{logout}
</div></header>
<main>{breadcrumb}{content}</main></body></html>"""


def notice(title, *, login=False, github=False):
    action = '<a class="primary" href="/dashboard/auth/login">Войти через GitLab</a>' if login else (
        '<a class="primary" href="/dashboard">К проектам</a>'
    )
    if github:
        github_link = '<a class="primary" href="/dashboard/auth/github/login">Sign in with GitHub</a>'
        action = action + " " + github_link if login else github_link
    return frame(title, f'<section class="notice"><h1>{h(title)}</h1>{action}</section>', signed_in=False)


def project_url(ws):
    return "/dashboard/projects/" + quote(ws, safe="")


def task_url(ws, ident):
    return project_url(ws) + "/tasks/" + quote(ident, safe="")


def overview(workspaces, counts):
    cards = []
    for ws in workspaces:
        base = project_url(ws)
        metrics = "".join(
            f'<a class="metric" href="{base}?status={status}"><strong>{counts[ws].get(status, 0)}</strong>'
            f'<span>{STATUSES[status]}</span></a>' for status in ("in_progress", "review", "blocked", "ready")
        )
        cards.append(f'<article class="project-card"><h2><a href="{base}">{h(ws)}</a></h2>'
                     f'<div class="metrics">{metrics}</div></article>')
    return frame("Проекты", '<h1>Проекты</h1><div class="projects">' + "".join(cards) + '</div>')


def option(value, label, selected):
    current = " selected" if value == selected else ""
    return f'<option value="{h(value)}"{current}>{h(label)}</option>'


def status_label(status):
    return f'<span class="status status-{h(status)}">{h(STATUSES.get(status, status))}</span>'


def project(ws, milestones, tasks, query, status, milestone, offset, page_size, more):
    base = project_url(ws)
    status_options = option("", "Все статусы", status) + "".join(
        option(name, title, status) for name, title in STATUSES.items()
    )
    milestone_options = option("", "Все вехи", milestone) + "".join(
        option(m["id"], m["title"], milestone) for m in milestones
    )
    filters = f"""<form class="filters" method="get" action="{base}">
<label>Поиск по задачам<input type="search" name="q" value="{h(query)}" maxlength="160" placeholder="Название или описание"></label>
<label>Статус<select name="status">{status_options}</select></label>
<label>Веха<select name="milestone">{milestone_options}</select></label>
<button class="primary">Показать</button></form>"""
    names = {m["id"]: m["title"] for m in milestones}
    rows = []
    for item in tasks:
        link = task_url(ws, item["id"])
        group = names.get(item.get("milestone_id"))
        detail = f'<span class="muted">{h(group)}</span>' if group else ""
        rows.append(f'<li><div><a class="task-name" href="{link}">{h(item["title"])}</a>{detail}</div>'
                    + status_label(item["status"]) + '</li>')
    results = '<ul class="task-list">' + "".join(rows) + '</ul>' if rows else (
        '<div class="empty">По заданным условиям задач нет.</div>'
    )

    def change_page(new_offset, label):
        url = base + "?" + urlencode({"q": query, "status": status, "milestone": milestone, "offset": new_offset})
        return f'<a class="quiet" href="{h(url)}">{label}</a>'

    pages = []
    if offset:
        pages.append(change_page(max(0, offset - page_size), "Назад"))
    if more:
        pages.append(change_page(offset + page_size, "Далее"))
    pagination = '<nav aria-label="Страницы задач" class="pages">' + "".join(pages) + '</nav>' if pages else ""
    return frame(ws, f'<h1>{h(ws)}</h1>{filters}{results}{pagination}',
                 breadcrumb='<nav class="crumb" aria-label="Путь"><a href="/dashboard">Проекты</a></nav>')


def plan_url(source, issuer):
    if not source:
        return ""
    project, path, sha = (source.get(key, "") for key in ("project", "path", "commit_sha"))
    if (re.fullmatch(r"[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)+", project)
            and re.fullmatch(r"[0-9a-f]{40}", sha)
            and path and all(part not in {"", ".", ".."} for part in path.split("/"))
            and all(part not in {".", ".."} for part in project.split("/"))):
        return f"{issuer}/{quote(project, safe='/')}/-/blob/{sha}/{quote(path, safe='/')}"
    return ""


def evidence_url(value):
    try:
        url = urlsplit(value)
        return url.scheme == "https" and bool(url.hostname) and not url.username
    except ValueError:
        return False


def task(ws, item, events, source, issuer):
    title, ident = item["title"], item["id"]
    crumb = ('<nav class="crumb" aria-label="Путь"><a href="/dashboard">Проекты</a> <span aria-hidden="true">/</span> '
             f'<a href="{project_url(ws)}">{h(ws)}</a></nav>')
    checks = {check["criterion"]: check.get("summary") for check in item.get("checks") or []}
    criteria = "".join(
        f'<li>{h(text)}' + (f'<span class="muted">{h(checks[index])}</span>' if checks.get(index) else "") + '</li>'
        for index, text in enumerate(item.get("acceptance") or [])
    )
    history = "".join(
        f'<li><strong>{h(event["action"])}</strong><span class="muted">{h(event["actor"])} · '
        f'<time datetime="{h(event["created_at"])}">{h(event["created_at"][:16].replace("T", " "))} UTC</time>'
        f' · версия {event["version"]}</span></li>' for event in events
    )
    evidence = "".join(
        f'<li><a href="{h(link)}" rel="noreferrer">{h(link)}</a></li>' if evidence_url(link) else f'<li>{h(link)}</li>'
        for link in (item.get("evidence") or [])
    )
    blocker = (f'<aside class="blocker"><h2>Блокер</h2><p>{h(item["blocker"])}</p></aside>'
               if item.get("blocker") else "")
    owner = item.get("assignee") or "Исполнитель не назначен"
    if item.get("agent_id"):
        owner += " · " + item["agent_id"]
    url = plan_url(source, issuer)
    link = f'<a href="{h(url)}" rel="noreferrer">Git-план</a>' if url else ""
    command = shlex.join(["ctx", "task", "--workspace", ws, "get", ident])
    content = f"""<section class="task-head">
<div class="task-meta">{status_label(item["status"])} <span class="muted">{h(owner)}</span></div>
<h1>{h(title)}</h1>
<button type="button" class="primary" data-copy="{h(command)}">Скопировать команду</button>
<span class="copy-status" role="status"></span>
<details class="copy-fallback"><summary>Команда и ID задачи</summary><code>{h(command)}</code></details>
</section>
<div class="details">
<div>
{blocker}
<section><h2>Описание</h2><p class="description">{h(item.get("description") or "Описание отсутствует.")}</p></section>
<section><h2>Критерии приёмки</h2>{f'<ol>{criteria}</ol>' if criteria else '<p class="muted">Критерии не заданы.</p>'}</section>
{f'<section><h2>Материалы</h2><ul>{evidence}</ul></section>' if evidence else ''}
</div>
<div>
<section><h2>История</h2>{f'<ol class="history">{history}</ol>' if history else '<p class="muted">Записей пока нет.</p>'}</section>
{link}
</div>
</div>"""
    return frame(title, content, breadcrumb=crumb)
