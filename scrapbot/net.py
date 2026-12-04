# scrapbot/net.py
"""Fetching layer: robots.txt, per-host rate limiting, optional JS rendering."""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from dataclasses import dataclass
from functools import cached_property
from urllib.parse import urlparse, urlunparse
from urllib.robotparser import RobotFileParser

import httpx

from .cache import ResponseCache
from .config import Settings
from .profiles import SessionProfile, create_session_profile, find_chrome


log = logging.getLogger("scrapbot.net")


# Below this much visible text we assume the page is client-rendered and,
# in ``render=auto`` mode, retry it through a real browser.
JS_TEXT_THRESHOLD = 600


# Sentinel statuses for failures that aren't an HTTP response.
ROBOTS_BLOCKED = 999
NETWORK_FAILED = 0


# Bot checks that answer 200 instead of 403. apps.carleton.edu serves Google's
# "Checking your browser - reCAPTCHA" interstitial with a 200, so it read as a
# reachable site with no staff directory, and the blocked-host fallback to the
# college's own site never ran. Judged on the <title> only: a real staff page
# can load the reCAPTCHA script for a contact form, but it never *titles*
# itself as a bot check.
_CHALLENGE_TITLE_RE = re.compile(
    r"checking your browser|just a moment\.\.\.|attention required|"
    r"are you a (?:human|robot)|verify(?:ing)? (?:that )?you are (?:a )?human|"
    r"human verification|security check|pardon our interruption|ddos-guard|"
    r"captcha",
    re.I,
)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
# Google's hosted challenge page announces itself before any <title>.
_CHALLENGE_MARKERS = ("google.com/recaptcha/challengepage",)


def is_challenge_page(html: str) -> bool:
    """True when a 2xx body is a bot-check interstitial, not the page asked for."""
    if not html:
        return False
    match = _TITLE_RE.search(html)
    if match and _CHALLENGE_TITLE_RE.search(match.group(1)):
        return True
    head = html[:4000].lower()
    return any(marker in head for marker in _CHALLENGE_MARKERS)


@dataclass
class Page:
    url: str
    status: int
    html: str
    rendered: bool = False
    error: str = ""
    """Why a non-HTTP failure happened, for the run report."""
    from_cache: bool = False
    """True when this came off disk and cost the far end nothing."""

    @cached_property
    def challenged(self) -> bool:
        """A 2xx whose body is a bot check — a refusal wearing a success code."""
        return 200 <= self.status < 300 and is_challenge_page(self.html)

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300 and bool(self.html) and not self.challenged

    @property
    def blocked(self) -> bool:
        """The server refused an automated client rather than failing."""
        return (
            self.status in (401, 403, 405, 406, 429)
            or self.status == 451
            or self.challenged
        )

    @property
    def robots_blocked(self) -> bool:
        return self.status == ROBOTS_BLOCKED

    @property
    def network_failed(self) -> bool:
        return self.status == NETWORK_FAILED


# robots.txt is the one document a host may change specifically to tell us to
# stop, so it gets a much shorter reuse window than a content page.
ROBOTS_MAX_AGE = 86_400.0

# Longest Retry-After we honour. Beyond this, waiting would stall a sweep for
# the sake of one host, so the response is taken as the final answer instead.
MAX_RETRY_AFTER = 60.0

# Ceiling for a browser call that has no timeout of its own: opening or
# closing a context, reading the DOM, shutting down. Chrome answers these in
# milliseconds. One that takes this long means Chrome has stopped answering
# altogether. Playwright would then wait forever, and every other site
# queues behind the stuck one, so the browser is replaced instead.
BROWSER_CALL_TIMEOUT = 30.0
BROWSER_LAUNCH_TIMEOUT = 60.0


class RobotsCache:
    """One RobotFileParser per host, fetched at most once."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        user_agent: str,
        disk: ResponseCache | None = None,
    ) -> None:
        self._client = client
        self._ua = user_agent
        self._disk = disk
        self._parsers: dict[str, RobotFileParser | None] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, host: str) -> asyncio.Lock:
        return self._locks.setdefault(host, asyncio.Lock())

    async def allowed(self, url: str) -> bool:
        parts = urlparse(url)
        host = parts.netloc
        if not host:
            return False
        async with self._lock(host):
            if host not in self._parsers:
                self._parsers[host] = await self._load(parts.scheme or "https", host)
        parser = self._parsers[host]
        if parser is None:
            # No reachable robots.txt — the convention is that everything is allowed.
            return True
        return parser.can_fetch(self._ua, url)

    async def crawl_delay(self, url: str) -> float | None:
        host = urlparse(url).netloc
        parser = self._parsers.get(host)
        if parser is None:
            return None
        try:
            value = parser.crawl_delay(self._ua)
        except Exception:  # pragma: no cover - stdlib is quirky on odd files
            return None
        return float(value) if value else None

    async def _load(self, scheme: str, host: str) -> RobotFileParser | None:
        robots_url = urlunparse((scheme, host, "/robots.txt", "", "", ""))

        if self._disk is not None:
            cached = self._disk.get(robots_url)
            if (
                cached is not None
                and cached.age <= ROBOTS_MAX_AGE
                and isinstance(cached.body, str)
            ):
                parser = RobotFileParser()
                parser.parse(cached.body.splitlines())
                return parser

        try:
            resp = await self._client.get(robots_url)
        except httpx.HTTPError as exc:
            log.debug("robots.txt unreachable for %s: %s", host, exc)
            return None
        if resp.status_code >= 400:
            return None
        if self._disk is not None:
            self._disk.put(robots_url, status=resp.status_code, body=resp.text)
        parser = RobotFileParser()
        parser.parse(resp.text.splitlines())
        return parser


class Fetcher:
    """Polite HTTP fetcher with a lazily started Playwright fallback.

    Use as an async context manager so the browser and HTTP client are
    always torn down::

        async with Fetcher(settings) as fetcher:
            page = await fetcher.get("https://example.com")
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._robots_client: httpx.AsyncClient | None = None
        self._robots: RobotsCache | None = None
        self._host_locks: dict[str, asyncio.Lock] = {}
        self._host_last_hit: dict[str, float] = {}
        # Per-host delay multiplier, grown when a host pushes back and eased
        # off again while it is answering normally. See ``_penalize``.
        self._host_penalty: dict[str, float] = {}
        # Absolute monotonic deadlines from a ``Retry-After``: no request to
        # the host goes out before this, however many pages want one.
        self._host_cooldown: dict[str, float] = {}
        self.cache = ResponseCache(settings.cache_dir, settings.cache_ttl)
        self._playwright = None
        self._browser = None
        self._browser_lock = asyncio.Lock()
        self._stealth_unavailable = False
        # Hosts whose bot challenge the browser failed to clear, so we stop
        # paying for a render on every subsequent page of that site.
        self._unsolvable_hosts: set[str] = set()
        self.stats = {
            "requests": 0,
            "rendered": 0,
            "blocked": 0,
            "errors": 0,
            "cache_hits": 0,
            "throttled": 0,
            "browser_restarts": 0,
        }

        # Human-mimicry: small random jitter added to delays
        self._jitter_min = getattr(settings, "jitter_min", 0.2)
        self._jitter_max = getattr(settings, "jitter_max", 0.8)

    async def __aenter__(self) -> "Fetcher":
        # Create a default profile for the robots.txt client
        self._default_profile = create_session_profile()
        headers = self._default_profile.to_httpx_headers()

        self._robots_client = httpx.AsyncClient(
            follow_redirects=True,
            timeout=self.settings.timeout,
            headers=headers,
        )
        self._robots = RobotsCache(
            self._robots_client, self._default_profile.user_agent, disk=self.cache
        )
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        # Bounded: an unanswering browser must not stop the run from writing
        # its report on the way out.
        await _shut_down_browser(self._browser, self._playwright)
        self._browser = self._playwright = None
        if self._robots_client is not None:
            await self._robots_client.aclose()

    # -- rate limiting ----------------------------------------------------
    async def _throttle(self, host: str, delay: float) -> None:
        lock = self._host_locks.setdefault(host, asyncio.Lock())
        async with lock:
            # An explicit ``--delay 0`` means the operator wants no pacing at
            # all (the tests rely on it against a local fixture server), so a
            # penalty multiplier must not resurrect one.
            if delay > 0:
                delay *= self._host_penalty.get(host, 1.0)

            now = time.monotonic()
            waits = []

            cooldown = self._host_cooldown.get(host)
            if cooldown is not None and cooldown > now:
                # A server that sent Retry-After has told us exactly how long
                # to go away for. Honouring it is both the polite answer and
                # the one least likely to escalate into a hard block.
                waits.append(cooldown - now)

            last = self._host_last_hit.get(host)
            if last is not None:
                gap = delay - (now - last)
                if gap > 0:
                    # Jitter so we aren't a metronome, but only when we were
                    # going to wait anyway.
                    waits.append(gap + random.uniform(self._jitter_min, self._jitter_max))

            if waits:
                self.stats["throttled"] += 1
                await asyncio.sleep(max(waits))

            self._host_last_hit[host] = time.monotonic()

    def _penalize(self, host: str, retry_after: float | None = None) -> None:
        """Back off from a host that just pushed back.

        Called on 429/503 and on the refusal statuses a WAF answers with. The
        multiplier is deliberately sticky for the rest of the run: a host that
        rate-limited us once at this pace will do it again at this pace, and
        the whole point is to stop asking hard enough to get challenged.
        """
        current = self._host_penalty.get(host, 1.0)
        grown = min(current * self.settings.backoff_factor, self.settings.max_backoff)
        self._host_penalty[host] = grown
        if retry_after and retry_after > 0:
            self._host_cooldown[host] = time.monotonic() + min(retry_after, MAX_RETRY_AFTER)
        log.debug(
            "%s pushed back; delay multiplier now %.1fx%s",
            host,
            grown,
            f", holding off {retry_after:.0f}s" if retry_after else "",
        )

    def _relax(self, host: str) -> None:
        """Ease a host's penalty back toward normal after a clean response.

        Recovery is slower than escalation on purpose — one 200 in the middle
        of a rate-limiting streak is not evidence the limit has lifted.
        """
        current = self._host_penalty.get(host)
        if current is None or current <= 1.0:
            return
        eased = max(1.0, current / (self.settings.backoff_factor ** 0.5))
        if eased <= 1.0:
            self._host_penalty.pop(host, None)
        else:
            self._host_penalty[host] = eased

    # -- human-like delay helper -----------------------------------------
    async def _human_delay(self, min_sec: float = 0.5, max_sec: float = 2.0) -> None:
        # ``--delay 0`` is an explicit "go as fast as you can" from the
        # operator (the tests rely on it against a local fixture server).
        # Mimicking a human is pointless there, so honour the setting.
        if self.settings.delay <= 0:
            return
        await asyncio.sleep(random.uniform(min_sec, max_sec))

    # -- public API -------------------------------------------------------
    async def get(self, url: str) -> Page:
        assert self._robots_client is not None and self._robots is not None, "use as async context manager"
        host = urlparse(url).netloc

        if self.settings.respect_robots and not await self._robots.allowed(url):
            self.stats["blocked"] += 1
            log.info("robots.txt disallows %s — skipping", url)
            return Page(
                url=url, status=ROBOTS_BLOCKED, html="", error="robots.txt disallow"
            )

        # Served from disk before anything else costs the far end a request —
        # and before the pacing delay, so a cached sweep runs at full speed.
        cached = self.cache.get(url)
        # A bot check cached by an older build would replay the block forever;
        # ask again instead.
        if cached is not None and not (
            isinstance(cached.body, str) and is_challenge_page(cached.body)
        ):
            self.stats["cache_hits"] += 1
            log.debug("cache hit for %s (%.0fh old)", url, cached.age / 3600)
            return Page(
                url=cached.final_url,
                status=cached.status,
                html=cached.body if isinstance(cached.body, str) else "",
                rendered=cached.rendered,
                from_cache=True,
            )

        # Fresh profile per request (UA + headers), sent over the shared,
        # pooled client. Building a client per request cost ~0.28s each and
        # threw away connection and TLS reuse; it also made us *less*
        # browser-like, since a real Chrome keeps connections alive rather
        # than opening a new one for every page.
        profile = create_session_profile()
        headers = profile.to_httpx_headers()
        client = self._robots_client

        delay = self.settings.delay
        robots_delay = await self._robots.crawl_delay(url)
        if robots_delay:
            delay = max(delay, robots_delay)

        # Optional extra human-like pause before each fetch
        await self._human_delay(0.3, 1.2)

        if self.settings.render == "always":
            await self._throttle(host, delay)
            return await self._render(url, profile=profile)

        page = await self._get_static(url, host, delay, client=client, headers=headers)

        if self.settings.render == "auto":
            looks_client_rendered = (
                page.ok and _visible_text_length(page.html) < JS_TEXT_THRESHOLD
            )
            # A JS challenge (AWS WAF, Cloudflare) answers 403/405 rather than
            # 200, so the `page.ok` test above never fires for exactly the case
            # a browser is most likely to solve. Retry those too — but at most
            # once per host: when the challenge beats the browser as well,
            # every further page on that host would pay a browser launch to
            # fail in the same way.
            challenged = page.blocked and host not in self._unsolvable_hosts

            if looks_client_rendered or challenged:
                reason = "looks client-rendered" if looks_client_rendered else "was challenged"
                log.debug("%s %s, retrying with a browser", url, reason)
                await self._throttle(host, delay)
                rendered = await self._render(url, profile=profile)
                if rendered.ok:
                    return rendered
                if challenged:
                    log.info(
                        "%s: browser could not clear the challenge either; "
                        "skipping browser retries for this host",
                        host,
                    )
                    self._unsolvable_hosts.add(host)
        return page

    async def get_rendered(self, url: str) -> Page:
        """Fetch a page through a real browser, whatever ``render`` is set to.

        For the caller that has already read the static HTML and found nothing
        on it: "reachable but parsed to nobody" is the signal that the content
        is script-built, and it's a far better trigger than guessing from how
        much visible text came back. ``render=never`` is still honoured — that
        one is the operator saying no browsers, full stop.
        """
        assert self._robots is not None, "use as async context manager"
        if self.settings.render == "never":
            return Page(url=url, status=NETWORK_FAILED, html="", error="render disabled")
        if self.settings.respect_robots and not await self._robots.allowed(url):
            self.stats["blocked"] += 1
            return Page(url=url, status=ROBOTS_BLOCKED, html="", error="robots.txt disallow")

        host = urlparse(url).netloc
        delay = max(self.settings.delay, await self._robots.crawl_delay(url) or 0)
        await self._throttle(host, delay)
        return await self._render(url)

    async def get_bytes(self, url: str, max_bytes: int = 2_000_000) -> bytes | None:
        """Fetch a binary asset (a headshot) under the same rules as a page.

        Same robots check and same per-host delay as :meth:`get` — an image is
        still a request to someone's server. No retries and no browser: a
        missing photo is not worth a second round trip.
        """
        assert self._robots_client is not None and self._robots is not None, "use as async context manager"
        if self.settings.respect_robots and not await self._robots.allowed(url):
            self.stats["blocked"] += 1
            return None

        cached = self.cache.get(url)
        if cached is not None and isinstance(cached.body, bytes):
            self.stats["cache_hits"] += 1
            return cached.body[:max_bytes] if cached.body else None

        host = urlparse(url).netloc
        delay = max(self.settings.delay, await self._robots.crawl_delay(url) or 0)
        await self._throttle(host, delay)

        # Fresh profile for this request
        profile = create_session_profile()
        try:
            self.stats["requests"] += 1
            resp = await self._robots_client.get(
                url,
                headers=profile.to_httpx_headers(),
            )
        except httpx.HTTPError as exc:
            log.debug("photo %s failed: %s", url, exc)
            self.stats["errors"] += 1
            return None

        if resp.status_code in (429, 503):
            self._penalize(host)
        if resp.status_code != 200:
            return None
        ctype = resp.headers.get("content-type", "")
        if not ctype.startswith("image/"):
            return None
        data = resp.content
        if not data:
            return None
        self.cache.put(
            url,
            status=resp.status_code,
            body=data[:max_bytes],
            final_url=str(resp.url),
            content_type=ctype,
        )
        return data[:max_bytes]

    async def _get_static(
        self,
        url: str,
        host: str,
        delay: float,
        client: httpx.AsyncClient,
        headers: dict[str, str] | None = None,
    ) -> Page:
        last_error: Exception | None = None
        for attempt in range(self.settings.max_retries + 1):
            await self._throttle(host, delay)
            try:
                self.stats["requests"] += 1
                resp = await client.get(url, headers=headers)
            except httpx.HTTPError as exc:
                last_error = exc
                if _is_permanent(exc):
                    # A name that doesn't resolve won't resolve on retry, and a
                    # seed list of a few hundred schools usually holds a few
                    # dead domains. Backing off on those wastes minutes.
                    log.debug("%s failed permanently: %s", url, exc)
                    break
                await asyncio.sleep(min(2**attempt, 8))
                continue

            retry_after_hdr = resp.headers.get("retry-after")
            retry_after = (
                float(retry_after_hdr) if (retry_after_hdr or "").isdigit() else None
            )

            if resp.status_code in (429, 503):
                # The two statuses that mean "you are asking too often". Slow
                # this host down for the rest of the run, not just for the
                # length of one sleep.
                self._penalize(host, retry_after)
            elif resp.status_code in (401, 403, 405, 406, 451):
                # A refusal rather than a rate limit, but hammering through it
                # is what turns a soft block into a hard one.
                self._penalize(host)
            elif 200 <= resp.status_code < 400:
                self._relax(host)

            if retry_after is not None and retry_after > MAX_RETRY_AFTER:
                # A server asking for an hour (or a day) is a refusal in all
                # but name. Sleeping on it stalls the whole sweep silently.
                log.info(
                    "%s asked us to wait %.0fs — not waiting, giving up on it",
                    url, retry_after,
                )
            elif resp.status_code in (429, 500, 502, 503, 504) and attempt < self.settings.max_retries:
                sleep_for = retry_after if retry_after is not None else min(2**attempt, 8)
                log.debug("%s returned %s, backing off %.1fs", url, resp.status_code, sleep_for)
                await asyncio.sleep(sleep_for)
                continue

            ctype = resp.headers.get("content-type", "")
            if "html" not in ctype and "xml" not in ctype:
                return Page(url=str(resp.url), status=resp.status_code, html="")
            html = resp.text[: self.settings.max_bytes_per_page]
            page = Page(url=str(resp.url), status=resp.status_code, html=html)
            if page.challenged:
                # Same treatment as a 403: back off, and don't cache it — a
                # cached bot check would stand in for the real page next run.
                log.debug("%s answered %s with a bot check", url, resp.status_code)
                self._penalize(host)
                return page
            self.cache.put(
                url,
                status=resp.status_code,
                body=html,
                final_url=str(resp.url),
                content_type=ctype,
            )
            return page

        self.stats["errors"] += 1
        log.info("giving up on %s: %s", url, last_error)
        return Page(
            url=url,
            status=NETWORK_FAILED,
            html="",
            error=f"{type(last_error).__name__}: {last_error}" if last_error else "no response",
        )

    async def _ensure_browser(self):
        async with self._browser_lock:
            if self._browser is None:
                from playwright.async_api import async_playwright

                self._playwright = await async_playwright().start()
                args = [
                    "--disable-blink-features=AutomationControlled",
                    "--disable-features=IsolateOrigins,site-per-process",
                ]

                # Launch by explicit path rather than channel="chrome". The
                # channel lookup takes the first Chrome it finds, which on a
                # machine with both a machine-wide and a per-user install can
                # be a badly outdated one — and the UA we claim is derived from
                # whatever we launch, so picking the newest keeps the two
                # consistent.
                chrome = find_chrome()
                launch_opts: dict = {"headless": self.settings.headless, "args": args}
                if chrome is not None:
                    path, version = chrome
                    log.debug("using Chrome %s at %s", ".".join(map(str, version)), path)
                    launch_opts["executable_path"] = path
                else:
                    log.debug("no system Chrome found; using bundled Chromium")
                try:
                    self._browser = await asyncio.wait_for(
                        self._playwright.chromium.launch(**launch_opts),
                        BROWSER_LAUNCH_TIMEOUT,
                    )
                except BaseException:
                    playwright, self._playwright = self._playwright, None
                    await _shut_down_browser(None, playwright)
                    raise
            return self._browser

    async def _discard_browser(self, browser, during: str) -> None:
        """Drop a browser that stopped answering, so the next render starts fresh.

        Renders still in flight on the old browser time out on their own calls.
        When they get here the browser is already replaced, and they do nothing.
        """
        async with self._browser_lock:
            if browser is None or self._browser is not browser:
                return
            playwright = self._playwright
            self._browser = self._playwright = None
            self.stats["browser_restarts"] += 1
        log.warning(
            "browser stopped responding while %s; starting a fresh one", during
        )
        await _shut_down_browser(browser, playwright)

    async def _apply_stealth(self, context) -> None:
        """Patch the headless tells, if playwright-stealth is installed.

        The package renamed its entry point in 2.0 (``stealth_async`` became
        ``Stealth.apply_stealth_async``), so both spellings are tried. A plain
        ``except ImportError`` here would hide a version mismatch and leave the
        crawler silently unstealthed, which is how this went unnoticed before —
        so a missing package is logged once, at debug level.
        """
        if self._stealth_unavailable:
            return
        try:
            from playwright_stealth import Stealth
        except ImportError:
            try:
                from playwright_stealth import stealth_async  # type: ignore[attr-defined]
            except ImportError:
                self._stealth_unavailable = True
                log.debug(
                    "playwright-stealth not installed; rendering without stealth patches"
                )
                return
            await stealth_async(context)
            return

        await Stealth().apply_stealth_async(context)

    async def _render(self, url: str, profile: SessionProfile | None = None) -> Page:
        if profile is None:
            profile = create_session_profile()

        try:
            browser = await self._ensure_browser()
        except TimeoutError:
            # Slow to start this once; not a reason to give up on browsers.
            log.warning("browser took over %.0fs to start; skipping render of %s",
                        BROWSER_LAUNCH_TIMEOUT, url)
            return Page(url=url, status=NETWORK_FAILED, html="", error="browser launch timed out")
        except Exception as exc:  # playwright missing / browser not installed
            log.warning(
                "browser rendering unavailable (%s). Run: playwright install chromium", exc
            )
            self.settings.render = "never"
            return Page(
                url=url, status=NETWORK_FAILED, html="", error=f"browser unavailable: {exc}"
            )

        # Every call below goes through bounded(). Playwright's own timeouts
        # are enforced by the browser, so they never fire once Chrome itself
        # has stopped answering. Python's timeouts still do.
        def bounded(aw, seconds: float = BROWSER_CALL_TIMEOUT):
            return asyncio.wait_for(aw, seconds)

        unresponsive = False
        context_opts = profile.to_playwright_context_options()
        try:
            context = await bounded(browser.new_context(**context_opts))
        except TimeoutError:
            await self._discard_browser(browser, f"opening a page for {url}")
            return Page(url=url, status=NETWORK_FAILED, html="", error="browser stopped responding")

        try:
            # Optional stealth patches (pip install playwright-stealth). Applied
            # to the *context*, so the init scripts land on every page it opens
            # rather than only the first one. Without this, headless Chrome has
            # no ``window.chrome`` and no ``navigator.plugins`` — both are the
            # first things a detector looks at after ``navigator.webdriver``.
            await bounded(self._apply_stealth(context))

            page = await bounded(context.new_page())

            resp = await bounded(
                page.goto(
                    url, wait_until="domcontentloaded", timeout=self.settings.timeout * 1000
                ),
                self.settings.timeout + BROWSER_CALL_TIMEOUT,
            )
            try:
                await bounded(page.wait_for_load_state("networkidle", timeout=5000))
            except TimeoutError:
                raise
            except Exception:
                pass  # networkidle is a nice-to-have, not a requirement

            html = await bounded(page.content())
            self.stats["requests"] += 1
            self.stats["rendered"] += 1
            status = resp.status if resp else 200
            html = html[: self.settings.max_bytes_per_page]
            result = Page(url=page.url, status=status, html=html, rendered=True)
            # Worth caching more than a static page is: a render costs a
            # browser launch on our side and a full asset load on theirs.
            # Unless the browser got the bot check too.
            if not result.challenged:
                self.cache.put(
                    url, status=status, body=html, final_url=page.url, rendered=True
                )
            return result
        except TimeoutError:
            # Ours, not Playwright's: playwright raises its own TimeoutError
            # class, which is not the builtin.
            unresponsive = True
            self.stats["errors"] += 1
            return Page(url=url, status=NETWORK_FAILED, html="", error="browser stopped responding")
        except Exception as exc:
            self.stats["errors"] += 1
            log.info("render failed for %s: %s", url, exc)
            return Page(
                url=url, status=NETWORK_FAILED, html="",
                error=f"render failed: {type(exc).__name__}: {exc}",
            )
        finally:
            # Also runs when the site's own time limit cancels us. An unbounded
            # close here kept cancelled sites stuck and their worker slots taken.
            try:
                await bounded(context.close())
            except TimeoutError:
                unresponsive = True
            except Exception:
                pass
            if unresponsive:
                await self._discard_browser(browser, f"rendering {url}")


async def _shut_down_browser(browser, playwright) -> None:
    """Close a browser and its Playwright driver, without waiting forever.

    When Chrome has stopped answering, close() and stop() hang like every other
    call. Killing the driver process closes the pipe Chrome was launched on, and
    that makes Chrome exit as well.
    """
    if browser is not None:
        try:
            await asyncio.wait_for(browser.close(), BROWSER_CALL_TIMEOUT)
        except Exception:  # shutting down; nothing to recover
            pass
    if playwright is None:
        return
    try:
        await asyncio.wait_for(playwright.stop(), BROWSER_CALL_TIMEOUT)
    except Exception:  # shutting down; nothing to recover
        pass
    try:
        proc = playwright._impl_obj._connection._transport._proc
        if proc.returncode is None:
            proc.kill()
    except Exception:  # private API; best effort only
        pass


# DNS answers don't change between two attempts a second apart.
_PERMANENT_ERRORS = (
    "getaddrinfo failed",
    "name or service not known",
    "nodename nor servname",
    "temporary failure in name resolution",
    "no address associated with hostname",
)


def _is_permanent(exc: Exception) -> bool:
    """True when retrying this failure cannot plausibly help."""
    if not isinstance(exc, httpx.ConnectError):
        return False
    message = str(exc).lower()
    return any(marker in message for marker in _PERMANENT_ERRORS)


def _visible_text_length(html: str) -> int:
    """How much readable copy a page has, for the ``render=auto`` decision.

    Shares :func:`extract.visible_text` rather than reimplementing it — the
    private copy that used to live here deleted script/noscript subtrees, which
    on a malformed page takes the real content with it and reports an empty
    page that then gets pointlessly re-fetched through a browser.
    """
    from . import extract

    try:
        tree = extract.parse(html)
    except Exception:
        return len(html)
    return len(extract.visible_text(tree))