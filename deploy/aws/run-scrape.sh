#!/usr/bin/env bash
# The scheduled job on the EC2 server. systemd runs it on every boot
# (scrapbot-scrape.service), so the whole run is:
#
#   EventBridge Scheduler starts the instance
#     -> this script: pull code, take files from the S3 inbox, scrape every
#        school in batches, back up data/ to S3, power the instance off.
#
# The instance costs nothing for compute while it is stopped, so it must never
# be left running: every exit path except a manual `systemctl stop` powers off.
#
# Not every boot is a scheduled run. If the last run started less than
# MIN_DAYS_BETWEEN_RUNS days ago, this is a maintenance boot (someone started
# the server by hand): nothing is scraped, and the server powers itself off
# after MAINTENANCE_HOURS in case it is forgotten.
#
# Manual use (on the server):
#   deploy/aws/run-scrape.sh --force                 # full run now
#   deploy/aws/run-scrape.sh --force --limit 50      # test: first 50 schools
#   deploy/aws/run-scrape.sh --force --start-at 7    # resume after batch 6
#   deploy/aws/run-scrape.sh --force --no-shutdown   # stay on afterwards
# Run those inside tmux: a closed SSH session would kill them.

set -uo pipefail

CONF=${SCRAPBOT_AWS_CONF:-/etc/scrapbot/aws.env}
# shellcheck disable=SC1090
[ -f "$CONF" ] && . "$CONF"

APP_DIR=${APP_DIR:-$(cd "$(dirname "$0")/../.." && pwd)}
DATA_DIR=${SCRAPBOT_DATA_DIR:-$APP_DIR/data}
LOG_DIR=${LOG_DIR:-$HOME/scrapbot-logs}
S3_BUCKET=${S3_BUCKET:-}
MIN_DAYS_BETWEEN_RUNS=${MIN_DAYS_BETWEEN_RUNS:-45}
MAX_RUN_HOURS=${MAX_RUN_HOURS:-120}
MAINTENANCE_HOURS=${MAINTENANCE_HOURS:-4}
BATCH_SIZE=${BATCH_SIZE:-100}
GIT_PULL=${GIT_PULL:-1}
AUTO_SHUTDOWN=${AUTO_SHUTDOWN:-1}
# Overridable so the script can be smoke-tested off the server.
PYTHON=${PYTHON:-$APP_DIR/.venv/bin/python}
AWS=${AWS:-aws}
SUDO=${SUDO:-sudo}

FORCE=0
LIMIT=0
START_AT=1
while [ $# -gt 0 ]; do
    case "$1" in
        --force) FORCE=1 ;;
        --limit) LIMIT=$2; shift ;;
        --start-at) START_AT=$2; shift ;;
        --no-shutdown) AUTO_SHUTDOWN=0 ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
    shift
done

STAMP=$(date -u +%Y%m%dT%H%M%SZ)
MARKER=$DATA_DIR/.last-aws-run
mkdir -p "$LOG_DIR"
LOG=$LOG_DIR/run-$STAMP.log
# Everything below goes to the log file and to the journal. tee ignores the
# stop signal, so it is still there to log the S3 backup after a stop.
exec > >(trap '' TERM INT; exec tee -a "$LOG") 2>&1
trap '' PIPE

say() { echo "[$(date -u +%H:%M:%S)] $*"; }

s3() { [ -n "$S3_BUCKET" ] && "$AWS" s3 "$@"; }

# --- is this a scheduled run or a maintenance boot? ---------------------
if [ "$FORCE" -eq 0 ] && [ -f "$MARKER" ]; then
    last=$(cat "$MARKER" 2>/dev/null || echo 0)
    age_days=$(( ($(date +%s) - last) / 86400 ))
    if [ "$age_days" -lt "$MIN_DAYS_BETWEEN_RUNS" ]; then
        say "last run started $age_days day(s) ago (< $MIN_DAYS_BETWEEN_RUNS): maintenance boot, not scraping"
        if [ "$MAINTENANCE_HOURS" -gt 0 ] && [ "$AUTO_SHUTDOWN" -eq 1 ]; then
            $SUDO shutdown -h "+$((MAINTENANCE_HOURS * 60))" \
                "scrapbot: idle server powers off in $MAINTENANCE_HOURS h. Cancel with: sudo shutdown -c"
            say "powering off in $MAINTENANCE_HOURS h unless cancelled (sudo shutdown -c)"
        fi
        exit 0
    fi
fi

# --- from here on, always back up and power off --------------------------
TERMINATED=0
finish() {
    status=$?
    trap - EXIT
    say "run ended (exit $status)"
    if [ -n "$S3_BUCKET" ]; then
        say "backing up $DATA_DIR to s3://$S3_BUCKET/data/"
        s3 sync "$DATA_DIR" "s3://$S3_BUCKET/data/" \
            --exclude ".scrapbot.lock" --exclude "cache/*" --only-show-errors \
            || say "WARNING: S3 backup failed"
        s3 cp "$LOG" "s3://$S3_BUCKET/logs/run-$STAMP.log" --only-show-errors || true
    fi
    # A TERM means either the machine is already going down (the run-time
    # watchdog) or someone ran `systemctl stop` to take over by hand. Neither
    # wants a power-off from us.
    if [ "$AUTO_SHUTDOWN" -eq 1 ] && [ "$TERMINATED" -eq 0 ]; then
        say "powering off"
        $SUDO shutdown -h now
    elif [ "$AUTO_SHUTDOWN" -eq 1 ]; then
        say "stopped by a signal: not powering off"
    else
        $SUDO shutdown -c 2>/dev/null || true
        say "--no-shutdown: server stays on. Stop it from the EC2 console when done."
    fi
}
trap finish EXIT
trap 'TERMINATED=1; exit 143' TERM INT

say "scrapbot run $STAMP (force=$FORCE limit=$LIMIT start-at=$START_AT)"

# Watchdog: power off even if a batch hangs. Replaces any maintenance timer.
$SUDO shutdown -c 2>/dev/null || true
if [ "$AUTO_SHUTDOWN" -eq 1 ]; then
    $SUDO shutdown -h "+$((MAX_RUN_HOURS * 60))" "scrapbot: run-time limit of $MAX_RUN_HOURS h reached"
fi

# --- code ------------------------------------------------------------------
if [ "$GIT_PULL" -eq 1 ]; then
    if git -C "$APP_DIR" pull --ff-only; then
        "$PYTHON" -m pip install -q -e "$APP_DIR" || say "WARNING: pip install failed, using installed code"
    else
        say "WARNING: git pull failed, scraping with the code already on the server"
    fi
fi

# --- data ------------------------------------------------------------------
mkdir -p "$DATA_DIR"

# A rebuilt server starts with an empty disk: take the store back from S3
# rather than scraping into a fresh one and overwriting the backup with it.
if [ ! -f "$DATA_DIR/contacts.json" ] && [ -n "$S3_BUCKET" ]; then
    say "no contacts.json here: restoring data/ from s3://$S3_BUCKET/data/"
    s3 sync "s3://$S3_BUCKET/data/" "$DATA_DIR" --only-show-errors
fi
for required in contacts.json schools.json; do
    if [ ! -f "$DATA_DIR/$required" ]; then
        say "ERROR: $DATA_DIR/$required is missing. Upload the data first (see deploy/aws/README.md)."
        exit 1
    fi
done

# Files dropped in s3://BUCKET/inbox/ from another machine replace ours, e.g.
# a schools.json refreshed on the office PC (NCAA/NAIA block AWS addresses).
if [ -n "$S3_BUCKET" ]; then
    inbox=$(mktemp -d)
    s3 sync "s3://$S3_BUCKET/inbox/" "$inbox" --only-show-errors
    for file in "$inbox"/*; do
        [ -f "$file" ] || continue
        name=$(basename "$file")
        [ -f "$DATA_DIR/$name" ] && cp "$DATA_DIR/$name" "$DATA_DIR/$name.before-inbox-$STAMP"
        mv "$file" "$DATA_DIR/$name"
        s3 rm "s3://$S3_BUCKET/inbox/$name" --only-show-errors
        say "took $name from the S3 inbox (old copy kept as $name.before-inbox-$STAMP)"
    done
    rm -rf "$inbox"
fi

# A test run (--limit) must not push the next scheduled run back.
if [ "$LIMIT" -eq 0 ] && [ "$START_AT" -eq 1 ]; then
    date +%s > "$MARKER"
fi

# --- scrape ----------------------------------------------------------------
seeds=$DATA_DIR/seeds/all-schools.txt
mkdir -p "$(dirname "$seeds")"
say "writing the seed list from the school store"
(cd "$APP_DIR" && "$PYTHON" -m scrapbot.cli seeds --out "$seeds") || exit 1

PYTHON="$PYTHON" bash "$APP_DIR/deploy/aws/scrape-all-coaches.sh" \
    --seeds "$seeds" --batch-size "$BATCH_SIZE" --start-at "$START_AT" --limit "$LIMIT"

# --- results ---------------------------------------------------------------
(cd "$APP_DIR" && "$PYTHON" -m scrapbot.cli stats --contacts) || true
if [ -n "$S3_BUCKET" ] && [ -f "$DATA_DIR/contacts.csv" ]; then
    # A dated copy is easy to find and download; data/ always holds the latest.
    s3 cp "$DATA_DIR/contacts.csv" "s3://$S3_BUCKET/exports/contacts-$STAMP.csv" --only-show-errors \
        && say "export: s3://$S3_BUCKET/exports/contacts-$STAMP.csv"
fi
