#!/usr/bin/env bash
# One-time setup of a fresh Ubuntu 24.04 EC2 instance. Run it as the ubuntu
# user from the cloned repo:
#
#   bash deploy/aws/setup.sh --bucket nextup-scraper-data
#
# It installs Python, the scraper, Chromium and the AWS CLI, writes
# /etc/scrapbot/aws.env and installs the boot service. The service is NOT
# enabled: do that after a test run (see deploy/aws/README.md).
# Safe to run again.

set -euo pipefail

APP_DIR=$(cd "$(dirname "$0")/../.." && pwd)
APP_USER=$(id -un)
BUCKET=""
while [ $# -gt 0 ]; do
    case "$1" in
        --bucket) BUCKET=$2; shift ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
    shift
done

echo "== system packages"
sudo apt-get update -q
sudo apt-get install -y -q python3-venv python3-pip git unzip curl tmux

echo "== AWS CLI"
if ! command -v aws >/dev/null; then
    tmp=$(mktemp -d)
    curl -fsSL "https://awscli.amazonaws.com/awscli-exe-linux-$(uname -m).zip" -o "$tmp/awscli.zip"
    unzip -q "$tmp/awscli.zip" -d "$tmp"
    sudo "$tmp/aws/install"
    rm -rf "$tmp"
fi
aws --version

echo "== scraper"
cd "$APP_DIR"
[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -e .
# Headless runs use chrome-headless-shell, which `install chromium` alone omits.
sudo .venv/bin/playwright install-deps chromium
.venv/bin/playwright install chromium chromium-headless-shell
chmod +x deploy/aws/*.sh

echo "== settings"
sudo mkdir -p /etc/scrapbot
if [ ! -f /etc/scrapbot/aws.env ]; then
    sudo cp deploy/aws/aws.env.example /etc/scrapbot/aws.env
fi
if [ -n "$BUCKET" ]; then
    sudo sed -i "s/^S3_BUCKET=.*/S3_BUCKET=$BUCKET/" /etc/scrapbot/aws.env
fi
grep '^S3_BUCKET=' /etc/scrapbot/aws.env

echo "== boot service"
sed -e "s#__APP_DIR__#$APP_DIR#g" -e "s#__APP_USER__#$APP_USER#g" \
    deploy/aws/scrapbot-scrape.service | sudo tee /etc/systemd/system/scrapbot-scrape.service >/dev/null
sudo systemctl daemon-reload

echo
echo "== checks"
[ -f .env ] && echo "ok   .env" || echo "MISSING .env -- copy it from the PC (scp)"
[ -f data/contacts.json ] && echo "ok   data/contacts.json" || echo "MISSING data/ -- upload it (see README)"
bucket=$(sed -n 's/^S3_BUCKET=//p' /etc/scrapbot/aws.env)
if [ -n "$bucket" ] && aws s3 ls "s3://$bucket" >/dev/null 2>&1; then
    echo "ok   s3://$bucket is reachable"
else
    echo "FAIL s3://$bucket not reachable -- check the bucket name and the instance's IAM role"
fi
echo
echo "Next: a test run, then 'sudo systemctl enable scrapbot-scrape'. See deploy/aws/README.md."
