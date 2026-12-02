# scrapbot

Company / lead data scraper for NextUp Recruitment. Give it a list of company
domains (or a directory page to harvest them from) and it returns structured
leads — company name, emails, phones, location, socials, industry hints and
whether the site shows signs of hiring — as JSON + CSV, with a local dashboard
for review.

## Setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .

# Only needed for JavaScript-rendered sites. Both packages are required:
# headless runs use chrome-headless-shell, which `install chromium` alone omits.
playwright install chromium chromium-headless-shell
```

On a Linux VM, add the shared libraries Chromium links against — a bare
container image has none of them and the launch fails on a missing `.so`:

```bash
playwright install-deps chromium
```

Optional, for the test suite: `pip install -e ".[dev]"` then `pytest`.

## Not getting blocked

The fetcher's job is to be indistinguishable from a browser, and most of that
happens below the headers. In rough order of how much each one buys:

| Lever | Where |
| --- | --- |
| Chrome TLS/JA3 + HTTP/2 fingerprint via `curl_cffi` | `scrapbot/transport.py` |
| One stable identity per host (UA, locale, timezone, client hints) | `scrapbot/profiles.py` |
| Cookies carried back from a solved challenge to the HTTP path | `Fetcher._adopt_cookies` |
| Per-host delay, backoff on pushback, `Retry-After` cooldowns | `Fetcher._throttle` |
| Residential proxy | `SCRAPBOT_PROXY` |

A WAF hashes the TLS handshake before it reads a single header, so Python's
OpenSSL gives the crawler away no matter how good its headers are. `curl_cffi`
is what fixes that, and it is a hard dependency for exactly that reason — if it
is missing the crawler still runs on `httpx` and says so in the log, but it
will lose more pages.

Rotation belongs *between* hosts, never within one. The requests to a single
host share a pooled keep-alive connection, so changing User-Agent per request
means one TCP connection introducing itself under several names — a sharper
signal than never rotating at all.

Not every refusal is worth a browser. A Cloudflare interstitial is — that is
what `render=auto` is for. **AWS WAF Bot Control**, served through CloudFront as
a 405 titled "Human Verification", is not: measured against a sample of these
hosts, the challenge script runs to completion and does issue a valid
`aws-waf-token`, and the request is still refused under an impersonated TLS
handshake, under headless Chrome with stealth, and under a real headful Chrome.
Bot Control scores the client address, not the browser. The fetcher recognises
that one interstitial by the globals its script defines and skips the render, so
a 650-site run doesn't spend hundreds of launches rediscovering it; the run
report names the cause and the remedy. `scrapbot stats` counts these separately
as `waf_blocked`.

When a run still comes back blocked, the remaining variable is usually the IP.
Datacenter ASNs carry a standing reputation penalty that no fingerprint work
overcomes, so a VM run against WAF-fronted hosts wants a residential endpoint:

```powershell
$env:SCRAPBOT_PROXY = "http://user:pass@residential.example:8000"
```

Useful knobs, all `SCRAPBOT_`-prefixed: `IMPERSONATE=0` forces the plain httpx
transport when you need to tell whether impersonation is at fault,
`INSECURE_SSL_FALLBACK=0` refuses hosts whose certificate chain doesn't build
(common on `.edu`, where the intermediate is simply not served), `RENDER` is
`never` / `auto` / `always`, and `PROXY` applies to both the HTTP and browser
paths.

Diagnose before tuning — `blocked`, `network` and `no_directory` are three
different problems and only the first is about fingerprinting:

```powershell
scrapbot stats                      # per-site outcomes
cat data/runs/<run-id>/failed.txt   # what failed, and why
```

## Use

```powershell
# 1. put your targets in seeds/domains.txt (one domain per line), then:
scrapbot run website --seeds seeds/domains.txt

# quick one-off, nothing written to disk
scrapbot run website --domains acme.com.au globex.com.au --dry-run

# harvest companies off a directory / member-list page, then crawl each one
scrapbot run directory --listing https://example-chamber.org/members --limit 25

# schools: division, conference, cost, academics — from official sources
scrapbot run schools                                  # NCAA + NAIA + NJCAA
scrapbot run schools --association njcaa              # junior colleges only
scrapbot seeds --out seeds/schools.txt --division I   # -> athletics hosts

# people, not companies: athletics staff directories, one record per person
scrapbot run coaches --seeds seeds/schools.txt
scrapbot run coaches --sites goduke.com --coaches-only

# a coach is joined to their division by hostname, and a college whose coaches
# were scraped from a host the athletics directory does not list exports a
# blank division. This asks each unclaimed host which school it belongs to.
scrapbot resolve-domains --dry-run                    # report, write nothing
scrapbot resolve-domains

# see what you have
scrapbot stats
scrapbot stats --contacts
scrapbot export --out hot-leads.csv --has-email --industry construction
scrapbot export --contacts --coaches-only --sport basketball --out coaches.csv

# browse and filter in the browser — tabs for Coaches / Schools / Companies
scrapbot dashboard        # http://127.0.0.1:8000
```

`scrapbot sources` lists the sources; `scrapbot run <source> --help` shows the
flags for one.

## Output

| Path | What it is |
| --- | --- |
| `data/leads.json` | Merged, de-duplicated store — one record per domain, the source of truth |
| `data/leads.csv` | The same store as a spreadsheet |
| `data/contacts.json` | People store — one record per person, written by the `coaches` source |
| `data/contacts.csv` | The same store as a spreadsheet |
| `data/schools.json` | Institution store, written by the `schools` source |
| `data/schools.csv` | The same store as a spreadsheet |
| `data/runs/<run-id>/` | Immutable snapshot of a single run: `leads.json`, `leads.csv`, `meta.json` |

Re-running a domain **updates** its record rather than duplicating it: scalars
take the newest non-empty value, while emails, phones, socials and industry
hints are unioned, so nothing found on an earlier run is lost. `first_seen` and
`last_seen` track the record's history. Contacts merge the same way, keyed on
the staff profile URL, so a person listed under two departments is one record
carrying both.


```powershell
scrapbot run coaches --seeds data/runs/<run-id>/failed.txt
```

