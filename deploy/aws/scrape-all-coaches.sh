#!/usr/bin/env bash
# Linux port of scripts/scrape-all-coaches.ps1: scrape every host in a seed
# file in batches. The store is only saved when a run finishes, so batching
# means a crash or a power-off costs one batch, not the whole three days.
#
#   deploy/aws/scrape-all-coaches.sh --seeds data/seeds/all-schools.txt
#   deploy/aws/scrape-all-coaches.sh --seeds FILE --batch-size 50 --start-at 7
#   deploy/aws/scrape-all-coaches.sh --seeds FILE --limit 50   # first 50 hosts only
#
# Concurrency comes from SCRAPBOT_CONCURRENCY in .env, as on the PC.

set -uo pipefail

APP_DIR=$(cd "$(dirname "$0")/../.." && pwd)
PYTHON=${PYTHON:-$APP_DIR/.venv/bin/python}
SEEDS=""
BATCH_SIZE=100
START_AT=1
LIMIT=0
while [ $# -gt 0 ]; do
    case "$1" in
        --seeds) SEEDS=$2; shift ;;
        --batch-size) BATCH_SIZE=$2; shift ;;
        --start-at) START_AT=$2; shift ;;
        --limit) LIMIT=$2; shift ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
    shift
done

if [ -z "$SEEDS" ] || [ ! -f "$SEEDS" ]; then
    echo "No seed file at '$SEEDS'. Generate one first:" >&2
    echo "  $PYTHON -m scrapbot.cli seeds --out data/seeds/all-schools.txt" >&2
    exit 1
fi

# Drop comments, blanks and Windows line endings so batch numbers match real work.
hosts=$(mktemp)
sed -e 's/\r$//' -e 's/^[[:space:]]*//' "$SEEDS" | grep -v -e '^$' -e '^#' > "$hosts"
if [ "$LIMIT" -gt 0 ]; then
    head -n "$LIMIT" "$hosts" > "$hosts.limited" && mv "$hosts.limited" "$hosts"
fi
total=$(wc -l < "$hosts")
batches=$(( (total + BATCH_SIZE - 1) / BATCH_SIZE ))

batch_dir=$(dirname "$SEEDS")/batches
mkdir -p "$batch_dir"
rm -f "$batch_dir"/batch-*.txt

echo "$total host(s) -> $batches batch(es) of $BATCH_SIZE"

failed=0
for (( i = START_AT; i <= batches; i++ )); do
    file=$(printf '%s/batch-%03d.txt' "$batch_dir" "$i")
    sed -n "$(( (i - 1) * BATCH_SIZE + 1 )),$(( i * BATCH_SIZE ))p" "$hosts" > "$file"

    echo
    echo "=== batch $i / $batches  ($(wc -l < "$file") sites) ==="
    started=$(date +%s)
    (cd "$APP_DIR" && "$PYTHON" -m scrapbot.cli run coaches --seeds "$file")
    code=$?
    mins=$(( ($(date +%s) - started) / 60 ))
    if [ "$code" -ne 0 ]; then
        # Keep going: one bad batch should not stop the other 2,000 schools.
        echo "batch $i exited $code after $mins min -- continuing"
        failed=$((failed + 1))
    else
        echo "batch $i done in $mins min"
    fi
    echo "resume from here with: --start-at $((i + 1))"
done

rm -f "$hosts"
echo
echo "All batches finished ($failed failed)."
