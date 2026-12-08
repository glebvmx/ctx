#!/usr/bin/env bash
set -euo pipefail

script_dir=$(dirname -- "${BASH_SOURCE[0]}")
if [ "$#" -eq 0 ]; then
    set -- verify
fi

container=$(docker run --rm -d -e POSTGRES_PASSWORD=demo \
    -e POSTGRES_DB=ctx_linux -p 127.0.0.1::5432 postgres:16-alpine)
trap 'docker stop "$container" >/dev/null' EXIT
address=$(docker port "$container" 5432/tcp)

for ((attempt = 1; attempt <= 30; attempt++)); do
    if docker exec "$container" pg_isready -t 1 -h 127.0.0.1 -U postgres -d ctx_linux >/dev/null; then
        KS_PG_DSN="postgresql://postgres:demo@$address/ctx_linux" python "$script_dir/run.py" "$@"
        exit
    fi
    sleep 1
done

echo "PostgreSQL did not become ready" >&2
exit 1
