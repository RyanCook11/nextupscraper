# Running the scraper on AWS

The scraper runs on one EC2 server that is **stopped almost all the time**.
Every 2 months, EventBridge Scheduler starts it. On boot it:

1. pulls the latest code from GitHub (`master`),
2. takes any files waiting in the S3 inbox (e.g. a new `schools.json`),
3. scrapes every school in batches of 100 (about 3 days),
4. backs up `data/` to S3 and saves a dated `contacts.csv` export,
5. powers itself off.

A stopped server only costs its disk. Rough cost (us-east-1): about **$3 per
run** for the server plus **about $2.50 a month** for the 30 GB disk.

| File | What it is |
| --- | --- |
| `run-scrape.sh` | The job. Runs on every boot. |
| `scrape-all-coaches.sh` | Batch loop, the Linux version of `scripts/scrape-all-coaches.ps1`. |
| `scrapbot-scrape.service` | systemd unit that starts the job on boot. |
| `setup.sh` | One-time server setup. |
| `aws.env.example` | Job settings. Lives at `/etc/scrapbot/aws.env` on the server. |
| `iam/*.json` | IAM policies for the server and the scheduler. |

Below, replace `BUCKET_NAME`, `ACCOUNT_ID`, `REGION` and `INSTANCE_ID` with
the real values.

---

## 1. S3 bucket

S3 console → **Create bucket**:

- Name: e.g. `nextup-scraper-data`, in the same region as the server.
- **Block all public access: ON** (the data has ~43k coach emails).
- **Bucket versioning: Enable.** Every backup overwrites `contacts.json`;
  versioning keeps the older copies.

Layout the job uses:

| Prefix | Contents |
| --- | --- |
| `data/` | Copy of the server's `data/` (without `cache/`) |
| `exports/contacts-<time>.csv` | Contacts after each run |
| `logs/run-<time>.log` | Full log of each run |
| `inbox/` | Put files here to replace the server's copy on the next run |

## 2. IAM role for the server

IAM console → **Roles → Create role**:

- Trusted entity: **AWS service → EC2**.
- Skip the managed policies, create the role as `scrapbot-ec2`.
- Open the role → **Add permissions → Create inline policy → JSON**, paste
  `iam/ec2-role-policy.json` with `BUCKET_NAME` replaced. Name it `scrapbot-s3`.

The server gets S3 access from this role. No access keys go on the server.

## 3. Launch the server

EC2 console → **Launch instance**:

- Name: `scrapbot`
- AMI: **Ubuntu Server 24.04 LTS**, 64-bit (x86)
- Type: **t3.medium**
- Key pair: create one, keep the `.pem` file safe
- Network: default VPC, **auto-assign public IP: enable**. Security group:
  **SSH (22) from My IP only.** Nothing else needs to be open.
- Storage: **30 GiB gp3**
- Advanced details:
  - IAM instance profile: `scrapbot-ec2`
  - Shutdown behavior: **Stop** (the default; never Terminate)
  - Termination protection: **Enable**

Do **not** attach an Elastic IP. It is charged while the server is stopped.
The public IP changes on every start; read it from the console when you need SSH.

## 4. Set up the server

SSH in (`ssh -i scrapbot.pem ubuntu@PUBLIC_IP`), then:

```bash
# Read-only deploy key so the job can `git pull`
ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519 -C scrapbot-ec2
cat ~/.ssh/id_ed25519.pub
```

Add that key on GitHub: **RyanCook11/nextupscraper → Settings → Deploy keys →
Add deploy key**, read-only. (Needs repo admin.) Then:

```bash
ssh -o StrictHostKeyChecking=accept-new -T git@github.com   # "successfully authenticated"
git clone git@github.com:RyanCook11/nextupscraper.git ~/scraper
```

From the **PC** (PowerShell, in the scraper folder), copy `.env` and the data.
The cache and the old `.bak` / `.before-*` copies stay behind:

```powershell
tar -czf data-upload.tgz --exclude=data/cache --exclude="*.bak*" --exclude="*.before-*" data
scp -i scrapbot.pem .env data-upload.tgz ubuntu@PUBLIC_IP:~/
```

Back on the **server**:

```bash
mv ~/.env ~/scraper/.env
tar -xzf ~/data-upload.tgz -C ~/scraper && rm ~/data-upload.tgz
cd ~/scraper
bash deploy/aws/setup.sh --bucket BUCKET_NAME
```

`setup.sh` ends with checks. All three must say `ok`.

## 5. Test run

Some athletics sites may block AWS addresses even though they let the PC in.
Test on 50 schools before the first full run:

```bash
tmux new -s scrape
~/scraper/deploy/aws/run-scrape.sh --force --limit 50 --no-shutdown
```

(`Ctrl+B` then `D` leaves tmux running; `tmux attach -t scrape` comes back.)

When it finishes, look at the `sites` line in the newest
`data/runs/*/meta.json`: `ok` vs `blocked`. If many more are `blocked` than on
the PC, stop here and talk about a proxy before going on.

A `--limit` run does not count as the scheduled run.

## 6. Turn it on

```bash
sudo systemctl enable scrapbot-scrape
```

From now on **every boot runs the job** (see "Starting the server by hand"
below). Stop the server from the EC2 console.

## 7. Schedule: every 2 months

IAM console → **Roles → Create role → Custom trust policy**: paste
`iam/scheduler-trust-policy.json` (with `ACCOUNT_ID`). Name it
`scrapbot-scheduler`, then add `iam/scheduler-role-policy.json` (with
`REGION`, `ACCOUNT_ID`, `INSTANCE_ID`) as an inline policy.

EventBridge console → **Scheduler → Schedules → Create schedule**:

- Name: `scrapbot-every-2-months`
- Recurring, **cron-based**: `0 6 1 1/2 ? *`
  (06:00 on the 1st of Jan, Mar, May, Jul, Sep, Nov), time zone UTC
- Flexible time window: Off
- Target: **All APIs → Amazon EC2 → StartInstances**, input:
  `{ "InstanceIds": ["INSTANCE_ID"] }`
- Permissions: use existing role `scrapbot-scheduler`

The same with the AWS CLI:

```bash
aws scheduler create-schedule --name scrapbot-every-2-months \
  --schedule-expression "cron(0 6 1 1/2 ? *)" --schedule-expression-timezone UTC \
  --flexible-time-window Mode=OFF \
  --target '{"Arn":"arn:aws:scheduler:::aws-sdk:ec2:startInstances","RoleArn":"arn:aws:iam::ACCOUNT_ID:role/scrapbot-scheduler","Input":"{\"InstanceIds\":[\"INSTANCE_ID\"]}"}'
```

---

## Day to day

**Results.** S3 → `exports/contacts-<time>.csv` is the newest contacts file.
`data/contacts.csv` is the same thing. Getting it into the app is still a
manual step: download it and run `sync-coaches.js --presence` from the web repo
as before.

**Watching a run.** Start → SSH in → `journalctl -u scrapbot-scrape -f`, or
`tail -f ~/scrapbot-logs/run-*.log`.

**Run now, outside the schedule.** In tmux:
`~/scraper/deploy/aws/run-scrape.sh --force` (powers off at the end).

**Resume a run** that stopped at batch 7: `run-scrape.sh --force --start-at 7`.

**Starting the server by hand.** If the last run started less than 45 days
ago, the boot is treated as maintenance: nothing is scraped, and the server
powers off by itself after 4 hours (`sudo shutdown -c` cancels that). If it is
more than 45 days, the boot **starts a full run**. To take over instead:
`sudo systemctl stop scrapbot-scrape`. That backs up to S3 and leaves the
server on.

**New school list.** NCAA/NAIA directories block AWS, so `scrapbot run
schools` stays on the PC. Upload the result to the inbox and the next run
uses it (the old copy is kept as `schools.json.before-inbox-<time>`):

```powershell
aws s3 cp data\schools.json s3://BUCKET_NAME/inbox/schools.json
```

Any file in `inbox/` works the same way, e.g. `contacts.json` after a cleanup
on the PC. **S3 is now the main copy of the data**: before scraping on the PC,
download `data/` from S3 first, or the PC overwrites newer results.

**Dashboard.** It has no login, so never open port 8000 to the internet.
While the server is on, use an SSH tunnel:
`ssh -i scrapbot.pem -L 8000:127.0.0.1:8000 ubuntu@PUBLIC_IP`, then
`cd ~/scraper && .venv/bin/scrapbot dashboard` and open http://127.0.0.1:8000.

**Settings** are in `/etc/scrapbot/aws.env` (see `aws.env.example`). Scraper
settings such as `SCRAPBOT_CONCURRENCY` stay in `~/scraper/.env`.

**Safety limits.** A run powers off after 5 days even if unfinished
(`MAX_RUN_HOURS`). A failed run still backs up and powers off.

**CPU credits.** t3 instances are "unlimited" by default. A 3-day Chromium run
above the baseline adds a few dollars per run. That is expected.

**Rebuilding the server.** Launch a new one (steps 3-6), skip the data upload:
when `data/contacts.json` is missing, the job restores `data/` from S3 first.
