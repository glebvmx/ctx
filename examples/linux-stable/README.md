# Linux stable · recorded RAG answer

What happens when a Linux Network Block Device (NBD) with multiple connections disconnects? This example retrieves passages from the Linux 6.12.113 driver and protocol header, gives them to a language model, and links the answer to the exact lines the model cited. Open [the recording](record.json) to inspect the English and Russian answers, provider model, CTX version, time, passage ranges and SHA-256 hashes.

**По-русски.** Вопрос один: какую команду драйвер отправляет при отключении сетевого блочного устройства и по каким соединениям? CTX извлекает фрагменты двух файлов на закреплённом коммите Linux stable. Модель получает пронумерованные строки и возвращает ответ со ссылкой. Для просмотра и повторной проверки ключ не нужен.

**Gemini 3.8 Flash** answered “When disconnecting, Linux sends the NBD_CMD_DISC command across all configured connections.” The driver sets the request type at line 1335 and sends it inside the loop at line 1346. [Check the source lines](https://github.com/gregkh/linux/blob/7fdb7c1824a1f9979d648d7ae28ac446bcee9c6e/drivers/block/nbd.c#L1333-L1346)

## Verify the recording

Use the checkout that contains this example, Git, Python 3.10+, Docker and access to GitHub and PyPI. The script uses the same PostgreSQL import, full-text search and fragment reads as the public CTX package. Only the two allowlisted source files are indexed. Git downloads the pinned commit and trees with a blob filter. The upstream kernel and model weights are not bundled.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
docker run --rm -d --name ctx-linux-db -e POSTGRES_PASSWORD=demo \
  -e POSTGRES_DB=ctx_linux -p 127.0.0.1:55432:5432 postgres:16-alpine
until docker exec ctx-linux-db pg_isready -h 127.0.0.1 -U postgres -d ctx_linux >/dev/null; do sleep 1; done
export KS_PG_DSN=postgresql://postgres:demo@127.0.0.1:55432/ctx_linux
python examples/linux-stable/run.py verify
docker stop ctx-linux-db
```

The answer and citation URL are printed after verification. CTX runs the recorded lexical query over both files, checks each returned passage against its pinned Git blob and reproduces the ordered evidence hashes. It checks that the cited lines contain the request command, connection loop and send call. A reader can follow the link to assess the interpretation. The replay checks recorded output; regeneration may produce different wording or a different citation range.

## Generate another answer

Start a fresh demonstration database as above. Store your OpenRouter key in a private file outside the checkout. The recording step sends the question, instructions and retrieved public source passages to OpenRouter. The optional model argument accepts an OpenRouter model ID; provider pricing and availability depend on your choice.

```sh
python examples/linux-stable/run.py record \
  --key-file /path/to/openrouter-key --model google/gemini-3.8-flash \
  --record-file ./local-linux-answer.json
```

Use a new output filename for each recording. For retrieval alone, run `python examples/linux-stable/run.py retrieve` on a fresh demonstration database. Each mode accepts `--source /path/to/linux` to reuse an existing local Git repository containing the pinned commit. [Upstream Linux stable](https://github.com/gregkh/linux) · [OpenRouter](https://openrouter.ai/docs/quickstart)
