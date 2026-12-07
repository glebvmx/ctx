"""Optional client-side Russian query preparation for the existing FTS API."""

import re

from ks.fts import query_tokens
from ks.http_limits import Q_MAX

CYRILLIC = re.compile(r"[А-Яа-яЁё]")
ASCII_SPAN = re.compile(
    r"`[ -~]+?`|(?:(?:\.{1,2}/|~/|/)[A-Za-z0-9_.-]|\.?[A-Za-z0-9_])[A-Za-z0-9_./:+@-]*"
)

TERMINOLOGY = [
    (r'сетев\w* блочн\w* (?:диск\w*|устройств\w*)', 'NBD network block device'),
    (r'сетев\w* хранилищ\w*', 'network storage'),
    (r'блочн\w* устрой\w*', 'block device'),
    (r'резервн\w* копи\w*', 'backup'),
    (r'вычислительн\w* экземпляр\w*', 'instance'),
    (r'виртуальн\w* машин\w*', 'instance'),
    (r'сетев\w* топологи\w*', 'network topology'),
    (r'частн\w* виртуальн\w* облак\w*', 'virtual private cloud VPC'),
    (r'групп\w* безопасност\w*', 'security group'),
    (r'(?:спис\w* (?:правил\w* )?доступ\w*|правил\w* фильтрац\w* трафик\w*)', 'network ACL'),
    (r'логическ\w* коммутатор\w*', 'logical switch'),
    (r'сетев\w* порт\w*', 'network port'),
    (r'внешн\w* шлюз\w*', 'external gateway'),
    (r'пользовательск\w* интерфейс\w*', 'user interface'),
    (r'сним(?:ок|к\w*)', 'snapshot'),
    (r'сокет\w*', 'socket'),
    (r'хеш\w*', 'hash digest'),
    (r'дайджест\w*', 'digest'),
    (r'блок\w*(?= (?:резервн\w* копи\w*|по хеш\w*|на диск\w*))', 'chunk'),
    (r'планировщик\w*', 'scheduler'),
    (r'под(?:а|у|ов|ам|ами|ом|ы)', 'pod'),
    (r'уз(?:ел|л\w*)', 'node'),
    (r'подсет\w*', 'subnet'),
    (r'арендатор\w*', 'tenant'),
    (r'вкладк\w*', 'tabs'),
    (r'шаблон\w*', 'template'),
    (r'маршрутизатор\w*', 'router'),
    (r'топологи\w*', 'topology'),
    (r'коммутатор\w*', 'switch'),
    (r'гост\w*', 'guest'),
    (r'репликаци\w*', 'replication'),
    (r'инкрементальн\w*', 'incremental'),
    (r'сериализ\w*', 'serialize'),
    (r'(?:экземпляр|инстанс)\w*', 'instance'),
    (r'шлюз\w*', 'gateway'),
    (r'провайдер\w*', 'provider'),
    (r'панел\w*', 'dashboard'),
]
RULES = [(re.compile(rf'(?<!\w){pattern}(?!\w)', re.IGNORECASE), replacement) for pattern, replacement in TERMINOLOGY]


class TranslationUnavailable(RuntimeError):
    pass


def _technical_terms(query: str) -> str:
    terms = []
    for pattern, english in RULES:
        query, count = pattern.subn(" ", query)
        if count:
            terms.append(english)
    return " ".join(terms)


def split_technical_spans(query: str) -> tuple[list[str], list[str]]:
    anchors, segments = [], []
    cursor = 0
    for span in ASCII_SPAN.finditer(query):
        segments.append(query[cursor:span.start()])
        anchors.append(span.group().strip("`"))
        cursor = span.end()
    segments.append(query[cursor:])
    return anchors, segments


def prepare_ru_query(query: str) -> tuple[str, str]:
    """Return FTS text and the preparation method. Preserve ASCII spans verbatim."""
    if not CYRILLIC.search(query):
        return query, "original"
    if len(query) > Q_MAX:
        raise TranslationUnavailable(f"Use a search query of at most {Q_MAX} characters.")
    anchors, segments = split_technical_spans(query)
    extra = _technical_terms(" ".join(segments))
    parts = anchors.copy()
    length = len(" ".join(anchors))
    for term in extra.split():
        space = int(bool(parts))
        if length + space + len(term) > Q_MAX:
            break
        parts.append(term)
        length += space + len(term)
    prepared = " ".join(parts)
    if not query_tokens(prepared):
        raise TranslationUnavailable(
            "No known Russian search terms. Add a technical identifier or use an English query."
        )
    return prepared, "glossary" if extra else "anchors"
