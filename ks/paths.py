from __future__ import annotations

from pathlib import Path

_DOC = {".md", ".rst", ".txt", ".toml", ".yml", ".yaml", ".json", ".adoc", ".out"}
_CODE = {".c", ".h", ".cc", ".cpp", ".hpp", ".py", ".pl", ".pm", ".go", ".rs", ".sh"}
_IAC_EXT = _DOC | _CODE | {".j2", ".cfg", ".xml", ".ini"}
_SKIP_DIR = {".git", ".venv", "node_modules", "__pycache__"}
# Query/golden fixtures pollute FTS with the query strings themselves.
# Do not skip journals or experiment evidence trees (those paths do not
# start with these prefixes and are not these basenames).
SKIP_PREFIXES = (
    "tools/research_index/golden/",
    "evidence/",
)
SKIP_BASENAMES = (
    "incident_questions.json",
)
MAX_FILE_BYTES = 1_500_000

IAC_KINDS = frozenset({"site_iac", "ansible_role"})
UPSTREAM_TEXT_KIND = "upstream_text"
CONTENT_SCANNED_KINDS = IAC_KINDS | {UPSTREAM_TEXT_KIND}
SOURCE_KINDS = frozenset({"research_doc", "upstream_code", UPSTREAM_TEXT_KIND}) | IAC_KINDS
# Applied only to site_iac / ansible_role. Do not add these to research trees:
# research journals under experiments/ stay indexable.
IAC_SKIP_PREFIXES = (
    "inventory/vault/",
)
IAC_SKIP_DIR_NAMES = frozenset(
    {
        "evidence",
        "artifacts",
        "vault",
        "molecule",
    }
)
IAC_ROOT_FILES = frozenset(
    {
        ".gitlab-ci.yml",
        "ansible.cfg",
        ".ansible-lint",
        ".yamllint",
        "requirements.yml",
        "requirements.platform.yml",
        "requirements-dev.txt",
    }
)
DISK_IMAGE_SUFFIXES = frozenset(
    {".qcow2", ".qcow", ".img", ".iso", ".raw", ".vmdk"}
)
SECRET_NAME_MARKERS = ("secret", "credential", ".env", "id_rsa", "id_ed25519")


def is_indexable(path: str, *, kind: str, explicitly_included: bool = False) -> bool:
    parts = Path(path).parts
    skip_hidden = kind != UPSTREAM_TEXT_KIND
    if any(p in _SKIP_DIR or (skip_hidden and p.startswith(".")) for p in parts[:-1]):
        return False
    name = Path(path).name.lower()
    if any(s in name for s in SECRET_NAME_MARKERS):
        return False
    if Path(path).suffix.lower() in DISK_IMAGE_SUFFIXES:
        return False
    if any(path.startswith(p) for p in SKIP_PREFIXES):
        return False
    if Path(path).name in SKIP_BASENAMES:
        return False
    if kind == UPSTREAM_TEXT_KIND:
        return True
    if kind in IAC_KINDS:
        if any(path.startswith(p) for p in IAC_SKIP_PREFIXES):
            return False
        if any(p in IAC_SKIP_DIR_NAMES for p in parts[:-1]):
            return False
        ext = Path(path).suffix.lower()
        if path in IAC_ROOT_FILES or Path(path).name in IAC_ROOT_FILES:
            return True
        return ext in _IAC_EXT or name in {"readme", "readme.md"}
    ext = Path(path).suffix.lower()
    if kind == "research_doc":
        if ext == ".c" and path.startswith("experiments/retrieval-fixture/"):
            return True
        return ext in _DOC or name in {"readme", "readme.md", "plan.md"}
    if kind == "upstream_code":
        if ext in {".rst", ".js", ".html"}:
            return explicitly_included
        return ext in _CODE or ext in {".md", ".pod"}
    return False
