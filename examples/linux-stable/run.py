"""Retrieve Linux stable evidence and verify or generate a cited model answer."""
import argparse
from datetime import datetime, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import subprocess
import tempfile

import psycopg

from ks import CLIENT_VERSION
from ks.import_corpus import Source, import_sources
from ks.store import Store

HERE = Path(__file__).resolve().parent
REPO = "gregkh/linux"
COMMIT = "7fdb7c1824a1f9979d648d7ae28ac446bcee9c6e"
FILES = ("drivers/block/nbd.c", "include/uapi/linux/nbd.h")
QUESTION = "When disconnecting an NBD device with multiple connections, which command does Linux send and on which connections?"
QUERY = "nbd_disconnect send_disconnects NBD_CMD_DISC"
FACTS = {"command": "NBD_CMD_DISC", "connections": "all configured connections"}
REVIEWED_RECORD_SHA256 = "434fafbb641e856b10ac42b59af20de586f4dfe92f13af88a2ac59e1c40985a6"
SYSTEM = ("Answer the question using only the numbered Linux source passages. Return one JSON object "
          "with answer_en and answer_ru (one concise factual sentence each), command (C identifier), "
          "connections (which connections receive it, as a short English phrase), source (passage number), "
          "first_line and last_line (inclusive original file line numbers supporting both answers). Use integers for all three numbers. Cite the contiguous range from the request command initialization through the send inside the loop.")


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True)


def require_empty_database(conn):
    empty = conn.execute("""
        SELECT NOT EXISTS (
            SELECT FROM pg_catalog.pg_namespace
            WHERE nspname NOT IN ('public', 'information_schema') AND nspname !~ '^pg_'
        ) AND NOT EXISTS (
            SELECT FROM pg_catalog.pg_class WHERE relnamespace = 'public'::regnamespace
        ) AND NOT EXISTS (
            SELECT FROM pg_catalog.pg_proc WHERE pronamespace = 'public'::regnamespace
        ) AND NOT EXISTS (
            SELECT FROM pg_catalog.pg_type WHERE typnamespace = 'public'::regnamespace
        ) AND NOT EXISTS (
            SELECT FROM pg_catalog.pg_extension WHERE extname <> 'plpgsql'
        )
    """).fetchone()[0]
    if not empty:
        raise ValueError("use a fresh disposable database with no user objects")


def retrieve(root, dsn):
    if git(root, "rev-parse", COMMIT + "^{commit}").strip() != COMMIT:
        raise ValueError("unexpected source revision")
    with psycopg.connect(dsn) as conn:
        require_empty_database(conn)
    store = Store(dsn)
    store.init()
    source = Source(REPO, COMMIT, str(root), "upstream_code", include_paths=FILES)
    corpus = import_sources(dsn, [source])["corpus_id"]
    hits = store.search(corpus_id=corpus, q=QUERY, mode="fts", limit=5)["hits"]
    passages = []
    for hit in hits:
        location = {k: hit[k] for k in ("repository", "commit_sha", "path", "start_line", "end_line")}
        fragment = store.get_fragment(corpus_id=corpus, **location)
        if location["repository"] != REPO or location["commit_sha"] != COMMIT or location["path"] not in FILES:
            raise ValueError("unexpected retrieval source")
        lines = git(root, "show", COMMIT + ":" + hit["path"]).splitlines()
        body = "\n".join(lines[hit["start_line"] - 1:hit["end_line"]])
        digest = hashlib.sha256(body.encode()).hexdigest()
        if fragment["body"] != body or hit["content_hash"] != digest:
            raise ValueError("retrieved text differs from the pinned Git object")
        passages.append(dict(path=hit["path"], start=hit["start_line"], end=hit["end_line"],
                             sha256=digest, body=body))
    if not passages:
        raise ValueError("no passages found")
    return passages


def messages(passages):
    content = [QUESTION]
    for i, p in enumerate(passages, 1):
        numbered = (f"{n}: {line}" for n, line in enumerate(p["body"].split("\n"), p["start"]))
        content.append(f"Source {i}, {p['path']}\n" + "\n".join(numbered))
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": "\n\n".join(content)}]


def record(passages, key_file, model):
    chat = messages(passages)
    fields = {
        "answer_en": {"type": "string"}, "answer_ru": {"type": "string"},
        "command": {"type": "string"}, "connections": {"type": "string"},
        "source": {"type": "integer"}, "first_line": {"type": "integer"}, "last_line": {"type": "integer"},
    }
    schema = {
        "type": "object", "additionalProperties": False,
        "properties": fields, "required": list(fields),
    }
    conn = http.client.HTTPSConnection("openrouter.ai", timeout=90)
    try:
        conn.request("POST", "/api/v1/chat/completions", headers={
            "Authorization": "Bearer " + key_file.read_text().strip(), "Content-Type": "application/json",
        }, body=json.dumps({"model": model, "messages": chat, "max_tokens": 3072, "reasoning": {"effort": "low"},
                            "response_format": {"type": "json_schema", "json_schema": {
                                "name": "cited_answer", "strict": True, "schema": schema}}}))
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"OpenRouter returned HTTP {response.status}")
        completion = json.load(response)
    finally:
        conn.close()
    choice = completion["choices"][0]
    if choice.get("finish_reason") != "stop" or not choice["message"].get("content"):
        raise ValueError(f"model returned an incomplete answer ({choice.get('finish_reason')})")
    answer = json.loads(choice["message"]["content"])
    return {"provider": "OpenRouter", "model": completion["model"], "ctx_version": CLIENT_VERSION,
            "usage": {k: completion.get("usage", {}).get(k) for k in ("prompt_tokens", "completion_tokens", "cost")},
            "recorded_at": datetime.fromtimestamp(completion["created"], timezone.utc).isoformat(),
            "question": QUESTION, "query": QUERY, "commit": COMMIT, "answer": answer,
            "evidence": [{k: v for k, v in p.items() if k != "body"} for p in passages]}


def verify_reviewed_record(result):
    canonical = json.dumps(result, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    if hashlib.sha256(canonical).hexdigest() != REVIEWED_RECORD_SHA256:
        raise ValueError("the published model recording differs from the reviewed recording")


def verify(result, passages, *, reviewed=False):
    if reviewed:
        verify_reviewed_record(result)
    evidence = [{k: v for k, v in p.items() if k != "body"} for p in passages]
    if (result["commit"], result["question"], result["query"], result["evidence"]) != (COMMIT, QUESTION, QUERY, evidence):
        raise ValueError("record differs from the current retrieval")
    a = result["answer"]
    fields = {"answer_en", "answer_ru", "source", "first_line", "last_line"}
    if not reviewed:
        fields.update(FACTS)
    if set(a) != fields:
        raise ValueError("unexpected answer fields")
    if not reviewed and {key: a[key] for key in FACTS} != FACTS:
        raise ValueError("the model must identify NBD_CMD_DISC on all configured connections")
    if any(type(a[k]) is not int for k in ("source", "first_line", "last_line")) or not 1 <= a["source"] <= len(passages):
        raise ValueError("unknown source")
    p = passages[a["source"] - 1]
    if not p["start"] <= a["first_line"] <= a["last_line"] <= p["end"]:
        raise ValueError("citation falls outside the retrieved passage")
    cited = p["body"].split("\n")[a["first_line"] - p["start"]:a["last_line"] - p["start"] + 1]
    driver = "\n".join(cited)
    lines = (".type = htonl(NBD_CMD_DISC)", "for (i = 0; i < config->num_connections; i++)",
             "sock_xmit(nbd, i, 1, &from, 0, NULL)")
    command, loop, send = (driver.find(line) for line in lines)
    if p["path"] != FILES[0] or not 0 <= command < loop < send:
        raise ValueError("citation lacks the command, connection loop or send operation")
    if not all(isinstance(a[k], str) and "NBD_CMD_DISC" in a[k] for k in ("answer_en", "answer_ru")):
        raise ValueError("answer does not identify the command")
    return f"https://github.com/{REPO}/blob/{COMMIT}/{p['path']}#L{a['first_line']}-L{a['last_line']}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["retrieve", "verify", "record"])
    parser.add_argument("--source", type=Path, help="existing Linux Git checkout containing the pinned commit")
    parser.add_argument("--record-file", type=Path, default=HERE / "record.json")
    parser.add_argument("--key-file", type=Path, help="OpenRouter API key (record mode only)")
    parser.add_argument("--model", default="google/gemini-3.8-flash")
    args = parser.parse_args()
    if args.mode == "record" and not args.key_file:
        parser.error("record requires --key-file")
    if args.mode == "record" and args.record_file.exists():
        parser.error("select a new --record-file to preserve the existing recording")
    with tempfile.TemporaryDirectory() as tmp:
        root = args.source or Path(tmp)
        if not args.source:
            git(root, "init", "-q")
            git(root, "remote", "add", "origin", "https://github.com/" + REPO + ".git")
            git(root, "config", "remote.origin.promisor", "true")
            git(root, "config", "remote.origin.partialclonefilter", "blob:none")
            git(root, "fetch", "-q", "--no-tags", "--depth=1", "--filter=blob:none", "origin", COMMIT)
        passages = retrieve(root, os.environ["KS_PG_DSN"])
    if args.mode == "retrieve":
        print(json.dumps(messages(passages), ensure_ascii=False, indent=2))
        return
    result = (record(passages, args.key_file, args.model) if args.mode == "record"
              else json.loads(args.record_file.read_text()))
    reviewed = args.mode == "verify" and args.record_file.resolve() == HERE / "record.json"
    source = verify(result, passages, reviewed=reviewed)
    if args.mode == "record":
        with args.record_file.open("x") as dest:
            json.dump(result, dest, ensure_ascii=False, indent=2)
            dest.write("\n")
    print(result["answer"]["answer_en"], result["answer"]["answer_ru"], source, sep="\n")


if __name__ == "__main__":
    main()
