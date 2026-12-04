"""A bot check served with a 200, and athletics sites on a college subdomain.

Carleton College came back "site reachable but no staff directory found" while
its directory was one click away. Two things had to be wrong at once:

* The athletics host on record, apps.carleton.edu, answers 200 with Google's
  reCAPTCHA interstitial. Read as a real page, the host looked reachable and
  merely empty, so the blocked-host fallback to the college's own site never ran.
* Even from carleton.edu, the "Athletics" link goes to athletics.carleton.edu —
  a subdomain of the college — and only links to *another* domain were followed.
"""

from __future__ import annotations

import asyncio

from scrapbot import extract
from scrapbot.config import Settings
from scrapbot.models import SiteOutcome
from scrapbot.net import Fetcher, Page, is_challenge_page
from scrapbot.sources.coaches import _athletics_host, _failure_outcome
from tests.fixtures import BOT_CHECK, FixtureSite

CLOUDFLARE = """<!doctype html><html><head><title>Just a moment...</title></head>
<body><div id="cf-wrapper">Checking if the site connection is secure</div></body></html>"""

# A real staff page can load reCAPTCHA for its contact form. Only a page that
# *titles* itself as a bot check is one.
STAFF_PAGE_WITH_FORM_CAPTCHA = """<!doctype html><html><head>
<title>Staff Directory - Knights Athletics</title>
<script src="https://www.google.com/recaptcha/api.js" async defer></script>
</head><body><h1>Staff Directory</h1>
<form><div class="g-recaptcha" data-sitekey="abc"></div></form></body></html>"""


# --- recognising the bot check ------------------------------------------------


def test_googles_hosted_recaptcha_page_is_a_bot_check():
    assert is_challenge_page(BOT_CHECK)


def test_cloudflares_interstitial_is_a_bot_check():
    assert is_challenge_page(CLOUDFLARE)


def test_a_staff_page_that_merely_loads_recaptcha_is_not():
    assert not is_challenge_page(STAFF_PAGE_WITH_FORM_CAPTCHA)


def test_a_bot_check_with_a_200_is_blocked_not_ok():
    page = Page(url="https://apps.carleton.edu/", status=200, html=BOT_CHECK)
    assert page.challenged
    assert page.blocked
    assert not page.ok


def test_an_ordinary_page_is_unaffected():
    page = Page(url="https://x.edu/", status=200, html=STAFF_PAGE_WITH_FORM_CAPTCHA)
    assert page.ok
    assert not page.blocked
    assert not page.challenged


def test_the_same_markup_on_an_error_status_is_judged_by_the_status():
    """``challenged`` is about a refusal wearing a success code. A 403 is
    already blocked on its status; a 404 is not a block at all."""
    assert Page(url="u", status=403, html=BOT_CHECK).blocked
    assert not Page(url="u", status=404, html=BOT_CHECK).challenged


def test_the_run_report_says_it_was_a_bot_check():
    outcome = _failure_outcome(
        "apps.carleton.edu",
        [Page(url="https://apps.carleton.edu/", status=200, html=BOT_CHECK)],
    )
    assert outcome.status == SiteOutcome.BLOCKED
    assert "bot-check page" in outcome.detail
    assert "HTTP 200" not in outcome.detail


def test_a_bot_check_is_never_cached(tmp_path):
    """A cached bot check would stand in for the real page on every later run,
    long after the host stopped challenging us."""
    settings = Settings()
    settings.data_dir = tmp_path
    settings.delay = 0
    settings.render = "never"
    settings.respect_robots = False
    settings.cache_ttl = 3600.0
    settings.max_retries = 0
    settings.ensure_dirs()

    async def run() -> list[Page]:
        async with Fetcher(settings) as fetcher:
            return [await fetcher.get(url) for url in [url_] * 2]

    site = FixtureSite()
    with site as netloc:
        url_ = f"http://{netloc}/bot-check"
        pages = asyncio.run(run())

    assert all(p.blocked and not p.ok for p in pages)
    assert not any(p.from_cache for p in pages)
    hits = [p for p, _h in site.requests if p.rstrip("/") == "/bot-check"]
    assert len(hits) == 2


# --- following the athletics link to a subdomain -------------------------------


def _home(*links: tuple[str, str]):
    anchors = "".join(f'<a href="{href}">{label}</a>' for href, label in links)
    return extract.parse(f"<html><body><nav>{anchors}</nav></body></html>")


def test_an_athletics_subdomain_of_the_college_is_followed():
    tree = _home(("https://athletics.carleton.edu/", "Athletics"))
    assert _athletics_host(tree, "https://www.carleton.edu/", "carleton.edu") == (
        "athletics.carleton.edu"
    )


def test_a_mascot_subdomain_is_followed_when_the_link_is_its_front_page():
    tree = _home(("https://bobcats.phsc.edu/", "Athletics"))
    assert _athletics_host(tree, "https://www.phsc.edu/", "phsc.edu") == "bobcats.phsc.edu"


def test_a_deep_link_into_some_other_subdomain_is_not():
    """calendar.x.edu/athletics is a feed of games, not the athletics site."""
    tree = _home(("https://calendar.carleton.edu/athletics/events", "Athletics events"))
    assert _athletics_host(tree, "https://www.carleton.edu/", "carleton.edu") is None


def test_a_path_on_the_college_host_itself_is_still_not_another_site():
    tree = _home(("https://www.carleton.edu/athletics/", "Athletics"))
    assert _athletics_host(tree, "https://www.carleton.edu/", "carleton.edu") is None


def test_the_host_that_just_refused_us_is_not_picked_back_up():
    tree = _home(
        ("https://apps.carleton.edu/athletics/", "Athletics"),
        ("https://athletics.carleton.edu/", "Varsity Athletics"),
    )
    found = _athletics_host(
        tree, "https://www.carleton.edu/", "carleton.edu", avoid={"apps.carleton.edu"}
    )
    assert found == "athletics.carleton.edu"


def test_a_separate_athletics_domain_still_works():
    tree = _home(("https://www.jaxstatesports.com/", "Athletics"))
    assert _athletics_host(tree, "https://www.jsu.edu/", "jsu.edu") == "jaxstatesports.com"
