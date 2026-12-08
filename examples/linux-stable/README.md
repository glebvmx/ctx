# Linux stable · recorded RAG answer

What happens when a Linux Network Block Device (NBD) with multiple connections disconnects? This example retrieves passages from the Linux 6.12.113 driver and protocol header, gives them to a language model, and links the answer to the exact lines the model cited. Open [the recording](record.json) to inspect the English and Russian answers, provider model, CTX version, time, passage ranges and SHA-256 hashes.

**По-русски.** Вопрос один: какую команду драйвер отправляет при отключении сетевого блочного устройства и по каким соединениям? CTX извлекает фрагменты двух файлов на закреплённом коммите Linux stable. Модель получает пронумерованные строки и возвращает ответ со ссылкой. Для просмотра и повторной проверки ключ не нужен.

**Gemini 3.8 Flash** answered “When disconnecting, Linux sends the NBD_CMD_DISC command across all configured connections.” The driver sets the request type at line 1335 and sends it inside the loop at line 1346. [Check the source lines](https://github.com/gregkh/linux/blob/7fdb7c1824a1f9979d648d7ae28ac446bcee9c6e/drivers/block/nbd.c#L1333-L1346)

## Verify the recording

Use a CTX release checkout containing this example, Git, Python 3.10+, Bash, Docker and access to GitHub, PyPI and Docker Hub. The script uses the same PostgreSQL import, full-text search and fragment reads as the public CTX package. Only the two allowlisted source files are indexed. Git fetches the pinned commit and trees with a blob filter.

```sh
python3 -m venv .venv &&
  . .venv/bin/activate &&
  python -m pip install . &&
  bash examples/linux-stable/replay.sh
```

The answer and citation URL are printed after verification. CTX runs the recorded lexical query over both files, checks each returned passage against its pinned Git blob and reproduces the ordered evidence hashes. It checks that the cited lines contain the request command, connection loop and send call. The bundled replay also checks the fingerprint of the reviewed bilingual answer and its model metadata.

## Generate another answer

Store your OpenRouter key in a private file outside the checkout. The command starts a fresh demonstration database and sends the question, instructions and retrieved public source passages to OpenRouter. CTX checks the command and connection scope returned in structured fields. Use the source link to review how the model expressed those facts in each language. The optional model argument accepts an OpenRouter model ID.

```sh
bash examples/linux-stable/replay.sh record \
  --key-file /path/to/openrouter-key --model google/gemini-3.8-flash \
  --record-file ./local-linux-answer.json
```

Use a new output filename for each recording. Run `bash examples/linux-stable/replay.sh verify --record-file ./local-linux-answer.json` to verify the retrieved passages, citation and structured fields of your recording. For retrieval alone, pass `retrieve`. Each mode accepts `--source /path/to/linux` to reuse a local Git repository containing the pinned commit. [Upstream Linux stable](https://github.com/gregkh/linux) · [OpenRouter](https://openrouter.ai/docs/quickstart)
