# Which connections receive the Linux NBD disconnect command?

**English** · [Русский](README.ru.md)

A Network Block Device (NBD) can have several connections to its server. In Linux 6.12.113, line 1335 of `drivers/block/nbd.c` sets the request type to `NBD_CMD_DISC`. The loop starting at line 1341 goes through every configured connection and calls `sock_xmit` at line 1346. [Read the cited Linux source](https://github.com/gregkh/linux/blob/7fdb7c1824a1f9979d648d7ae28ac446bcee9c6e/drivers/block/nbd.c#L1333-L1346)

> When disconnecting, Linux sends the NBD_CMD_DISC command across all configured connections.

OpenRouter returned this answer from `google/gemini-3.8-flash` on 8 December 2026. CTX 0.1.2 retrieved five passages from `drivers/block/nbd.c` and `include/uapi/linux/nbd.h` at commit `7fdb7c1824a1f9979d648d7ae28ac446bcee9c6e`. The model cited lines 1333–1346 of the first passage. The recording contains the English and Russian answers, the query, the model ID, the timestamp and a SHA-256 digest for each passage. Release v0.1.3 includes the recording and replay script. [Inspect the recording](record.json) · [Get v0.1.3](https://github.com/glebvmx/ctx/releases/tag/v0.1.3)

## Verify the recording

From the root of the v0.1.3 checkout, run the commands below. You need Python 3.10+, Git, Bash, Docker and access to GitHub, PyPI and Docker Hub. Verification runs locally without a model API key.

```sh
python3 -m venv .venv &&
  . .venv/bin/activate &&
  python -m pip install . &&
  bash examples/linux-stable/replay.sh
```

The script starts a disposable PostgreSQL database, fetches the pinned Git commit with a blob filter, and imports just the two source files. It repeats the full-text query `nbd_disconnect send_disconnects NBD_CMD_DISC`, reads each result from CTX and checks its text against Git. It matches the ordered paths, line ranges and hashes against the recording, checks the command, loop and send call in the cited range, and verifies the fingerprint of the bundled recording. On success it prints both answers and the source URL, then stops the database.

For retrieval alone, run `bash examples/linux-stable/replay.sh retrieve`. The output shows the question, instructions and numbered lines that the model receives. Each mode accepts `--source /path/to/linux` to reuse a local Git repository containing the pinned commit and blobs.

## Generate another answer

Store your OpenRouter API key in a private file outside the checkout. This command starts a fresh database and sends the question, instructions and retrieved public passages to OpenRouter. Select a new filename for each recording. The optional `--model` takes an OpenRouter model ID.

```sh
bash examples/linux-stable/replay.sh record \
  --key-file /path/to/openrouter-key --model google/gemini-3.8-flash \
  --record-file ./local-linux-answer.json
bash examples/linux-stable/replay.sh verify --record-file ./local-linux-answer.json
```

For a new recording the script also checks the model's `command` and `connections` fields against `NBD_CMD_DISC` and `all configured connections`. Follow the printed citation to review the wording of both answers. [OpenRouter documentation](https://openrouter.ai/docs/quickstart) · [CTX quick start](../../README.md)
