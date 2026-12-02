# scrapbot/net.py
"""Fetching layer: robots.txt, per-host rate limiting, optional JS rendering."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse, urlunparse
from urllib.robotparser import RobotFileParser

from .cache import ResponseCache
from .config import Settings
from .profiles import SessionProfile, create_session_profile, find_chrome
from .transport import TransportError, create_transport


log = logging.getLogger("scrapbot.net")


# Below this much visible text we assume the page is client-rendered and,
# in ``render=auto`` mode, retry it through a real browser.
JS_TEXT_THRESHOLD = 600

# How many failed browser retries before a host stops earning them. One strike
# was too eager: a goto timeout on the first URL of a 200-page athletics site
# disabled rendering for the whole site. Three still bounds the waste at three
# launches per host rather than one per page.
MAX_CHALLENGE_FAILURES = 3

# Live browser contexts kept at once. One per host is what lets a solved
# challenge's cookies serve the rest of that site, but unbounded it would mean
# a context per host for the whole run. Only a handful are ever in play at
# once, since rendering is the exception rather than the rule.
MAX_BROWSER_CONTEXTS = 8


# Sentinel statuses for failures that aren't an HTTP response.
ROBOTS_BLOCKED = 999
NETWORK_FAILED = 0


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

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300 and bool(self.html)

    @property
    def blocked(self) -> bool:
        """The server refused an automated client rather than failing."""
        return self.status in (401, 403, 405, 406, 429) or self.status == 451

    @property
    def robots_blocked(self) -> bool:
        return self.status == ROBOTS_BLOCKED

    @property
    def network_failed(self) -> bool:
        return self.status == NETWORK_FAILED


# robots.txt is the one document a host may change specifically to tell us to
# stop, so it gets a much shorter reuse window than a content page.
ROBOTS_MAX_AGE = 86_400.0


class RobotsCache:
    """One RobotFileParser per host, fetched at most once."""

    def __init__(
        self,
        client: Any,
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
        except TransportError as exc:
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
        self._robots_client: Any = None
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
        # One identity per host, held for the run. Rebuilding it per request
        # sent three different User-Agents down one keep-alive connection,
        # which is a sharper bot signal than never rotating at all.
        self._host_profiles: dict[str, SessionProfile] = {}
        # One browser context per host rather than per page, so a cleared
        # challenge and its cookies survive to the next page of the same site.
        self._host_contexts: dict[str, Any] = {}
        # How many times a browser retry failed to clear a host's challenge.
        # A count rather than a flag: a single goto timeout is not evidence
        # that the WAF is unbeatable, and treating it as such used to cost the
        # whole remaining site.
        self._challenge_failures: dict[str, int] = {}
        # Hosts whose TLS chain does not verify, so the insecure retry is only
        # attempted (and logged) once each.
        self._insecure_hosts: set[str] = set()
        # Hosts behind a challenge a browser provably cannot clear, mapped to
        # the explanation the run report should carry.
        self._js_challenge_hosts: dict[str, str] = {}
        self.stats = {
            "requests": 0,
            "rendered": 0,
            "blocked": 0,
            "errors": 0,
            "cache_hits": 0,
            "throttled": 0,
            "waf_blocked": 0,
        }

        # Human-mimicry: small random jitter added to delays
        self._jitter_min = getattr(settings, "jitter_min", 0.2)
        self._jitter_max = getattr(settings, "jitter_max", 0.8)

    async def __aenter__(self) -> "Fetcher":
        # Create a default profile for the robots.txt client
        self._default_profile = create_session_profile(proxy=self.settings.proxy)
        headers = self._default_profile.to_httpx_headers()

        self._robots_client = create_transport(
            timeout=self.settings.timeout,
            impersonate=self.settings.impersonate,
            headers=headers,
            proxy=self.settings.proxy,
            target=self._default_profile.impersonate,
        )
        log.debug("static transport: %s", self._robots_client.name)
        self._robots = RobotsCache(
            self._robots_client, self._default_profile.user_agent, disk=self.cache
        )
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        for context in self._host_contexts.values():
            try:
                await context.close()
            except Exception as exc:  # pragma: no cover - teardown is best-effort
                log.debug("could not close browser context: %s", exc)
        self._host_contexts.clear()
        if self._browser is not None:
            await self._browser.close()
        if self._playwright is not None:
            await self._playwright.stop()
        if self._robots_client is not None:
            await self._robots_client.aclose()

    # -- identity ---------------------------------------------------------
    def _profile_for(self, host: str) -> SessionProfile:
        """The identity this host sees, stable for the whole run.

        Rotation still happens — across hosts, which is where it is plausible.
        Within one host it is only a way to contradict ourselves.
        """
        profile = self._host_profiles.get(host)
        if profile is None:
            profile = create_session_profile(proxy=self.settings.proxy)
            self._host_profiles[host] = profile
        return profile

    def _note_unsolvable(self, host: str, page: Page) -> bool:
        """Flag a host behind a challenge no render will clear.

        Annotates the page so the run report says *why* it was refused — the
        remedy for this one is a different egress address, which is a decision
        for the operator and not something the crawler can retry its way out
        of. Logged once per host so a 650-site run says it 650 times at most.
        """
        if host in self._js_challenge_hosts:
            page.error = page.error or self._js_challenge_hosts[host]
            return True
        if not is_unsolvable_challenge(page.html):
            return False

        # Plain ASCII: this string reaches a Windows console, which is cp1252
        # by default and turns an em dash into a replacement character.
        detail = (
            "AWS WAF bot challenge (CloudFront); a browser cannot clear it - "
            "this one is scored on the client IP, so it needs SCRAPBOT_PROXY"
        )
        self._js_challenge_hosts[host] = detail
        self.stats["waf_blocked"] += 1
        page.error = page.error or detail
        log.info("%s: %s", host, detail)
        return True

    async def _reset_identity(self, host: str) -> None:
        """Discard a host's identity so the next request builds a fresh one.

        The browser context goes with it. Keeping a context built from the old
        profile would leave the two paths claiming different User-Agents for
        the same host, which is the exact inconsistency the per-host profile
        exists to prevent.
        """
        self._host_profiles.pop(host, None)
        context = self._host_contexts.pop(host, None)
        if context is not None:
            try:
                await context.close()
            except Exception as exc:  # pragma: no cover - best-effort cleanup
                log.debug("could not close browser context for %s: %s", host, exc)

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
            self._host_cooldown[host] = time.monotonic() + retry_after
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
    async def get(self, url: str, referer: str | None = None) -> Page:
        """Fetch ``url``, optionally as a navigation from ``referer``.

        Passing the page we found the link on lets the request carry a
        ``Referer`` and ``Sec-Fetch-Site: same-origin``, which is what an
        in-site click actually looks like. Six pages deep into a staff
        directory with every request presenting as a cold address-bar hit is a
        pattern in its own right.
        """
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
        if cached is not None:
            self.stats["cache_hits"] += 1
            log.debug("cache hit for %s (%.0fh old)", url, cached.age / 3600)
            return Page(
                url=cached.final_url,
                status=cached.status,
                html=cached.body if isinstance(cached.body, str) else "",
                rendered=cached.rendered,
                from_cache=True,
            )

        # One identity per host, sent over the shared, pooled client. Building
        # a client per request cost ~0.28s each and threw away connection and
        # TLS reuse; it also made us *less* browser-like, since a real Chrome
        # keeps connections alive rather than opening a new one per page. The
        # profile is now stable per host for the same reason: the connection
        # is reused, so a rotating User-Agent would travel down a connection
        # that already introduced itself under a different name.
        profile = self._profile_for(host)
        # A referer only makes sense from the same site; carrying one across
        # origins would be its own inconsistency.
        same_origin = bool(referer) and urlparse(referer).netloc == host
        headers = profile.to_httpx_headers(referer=referer if same_origin else None)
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
            # a bounded number of times per host: when the challenge beats the
            # browser as well, every further page on that host would pay a
            # browser launch to fail in the same way.
            if page.blocked and self._note_unsolvable(host, page):
                # A challenge we have measured the browser losing to. Returning
                # now skips the render entirely rather than spending the
                # per-host strike budget rediscovering it on every site.
                return page

            strikes = self._challenge_failures.get(host, 0)
            challenged = page.blocked and strikes < MAX_CHALLENGE_FAILURES

            if looks_client_rendered or challenged:
                reason = "looks client-rendered" if looks_client_rendered else "was challenged"
                log.debug("%s %s, retrying with a browser", url, reason)
                await self._throttle(host, delay)
                rendered = await self._render(url, profile=profile, referer=referer)
                if rendered.ok:
                    # The browser got through, so whatever it learned — a
                    # cf_clearance cookie above all — is worth keeping and the
                    # host has earned back the benefit of the doubt.
                    self._challenge_failures.pop(host, None)
                    return rendered
                if challenged:
                    strikes += 1
                    self._challenge_failures[host] = strikes
                    if strikes >= MAX_CHALLENGE_FAILURES:
                        log.info(
                            "%s: browser could not clear the challenge in %d attempts; "
                            "no further browser retries for this host",
                            host,
                            strikes,
                        )
                    else:
                        log.debug(
                            "%s: browser retry %d/%d did not clear the challenge",
                            host,
                            strikes,
                            MAX_CHALLENGE_FAILURES,
                        )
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

        known = self._js_challenge_hosts.get(urlparse(url).netloc)
        if known is not None:
            # Reached here because the static HTML parsed to nobody — but on
            # this host that is the challenge page, not a script-built one, and
            # the browser has already been shown to lose to it.
            return Page(url=url, status=NETWORK_FAILED, html="", error=known)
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

        # The host's established identity, not a new one: an image is fetched
        # by the same "browser" that just read the page it appears on.
        profile = self._profile_for(host)
        try:
            self.stats["requests"] += 1
            resp = await self._robots_client.get(
                url,
                headers=profile.to_httpx_headers(),
            )
        except TransportError as exc:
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
            final_url=resp.url,
            content_type=ctype,
        )
        return data[:max_bytes]

    async def _get_static(
        self,
        url: str,
        host: str,
        delay: float,
        client: Any,
        headers: dict[str, str] | None = None,
    ) -> Page:
        last_error: Exception | None = None
        for attempt in range(self.settings.max_retries + 1):
            await self._throttle(host, delay)
            try:
                self.stats["requests"] += 1
                resp = await client.get(url, headers=headers)
            except TransportError as exc:
                last_error = exc
                if exc.kind == "dns":
                    # A name that doesn't resolve won't resolve on retry, and a
                    # seed list of a few hundred schools usually holds a few
                    # dead domains. Backing off on those wastes minutes.
                    log.debug("%s failed permanently: %s", url, exc)
                    break
                if exc.kind == "tls":
                    # Incomplete certificate chains are endemic on .edu hosts:
                    # the leaf is valid but the server omits the intermediate,
                    # so verification fails on a site any browser would show
                    # (browsers cache intermediates and chase AIA; we don't).
                    recovered = await self._retry_without_verification(
                        url, host, headers=headers
                    )
                    if recovered is not None:
                        return recovered
                    break
                await asyncio.sleep(min(2**attempt, 8))
                continue

            retry_after_hdr = resp.headers.get("retry-after") or resp.headers.get(
                "Retry-After"
            )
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

            if resp.status_code in (429, 500, 502, 503, 504) and attempt < self.settings.max_retries:
                sleep_for = retry_after if retry_after is not None else min(2**attempt, 8)
                log.debug("%s returned %s, backing off %.1fs", url, resp.status_code, sleep_for)
                await asyncio.sleep(sleep_for)
                continue

            # A 403 is the WAF signature and our single most common failure, so
            # it earns one more try under a fresh identity before we give up on
            # the static path. The browser retry above it is host-budgeted, so
            # without this a transient refusal is simply terminal.
            if resp.status_code == 403 and attempt < self.settings.max_retries:
                await self._reset_identity(host)
                headers = self._profile_for(host).to_httpx_headers()
                log.debug("%s returned 403, retrying under a new identity", url)
                await asyncio.sleep(min(2**attempt, 8))
                continue

            ctype = resp.headers.get("content-type", "")
            html = resp.text[: self.settings.max_bytes_per_page]
            if not _is_markup(ctype, html):
                # Recorded with a reason rather than as an empty 200: an empty
                # body with no error reads as a silent failure in the run
                # report, which is how mislabelled HTML went unnoticed.
                return Page(
                    url=resp.url,
                    status=resp.status_code,
                    html="",
                    error=f"not markup (content-type: {ctype or 'none'})",
                )
            self.cache.put(
                url,
                status=resp.status_code,
                body=html,
                final_url=str(resp.url),
                content_type=ctype,
            )
            return Page(url=str(resp.url), status=resp.status_code, html=html)

        self.stats["errors"] += 1
        log.info("giving up on %s: %s", url, last_error)
        # TransportError already carries the originating exception's type name,
        # so prefixing our own wrapper's name would read "TransportError:
        # ConnectError: ..." in every run report.
        return Page(
            url=url,
            status=NETWORK_FAILED,
            html="",
            error=str(last_error) if last_error else "no response",
        )

    async def _retry_without_verification(
        self, url: str, host: str, headers: dict[str, str] | None
    ) -> Page | None:
        """One unverified retry for a host with a broken certificate chain.

        Endemic on ``.edu``: the leaf certificate is valid and the site opens
        fine in a browser, but the server omits the intermediate and we have no
        cached copy to bridge it with. Refusing the page loses real data to a
        server misconfiguration.

        The trade is deliberate and narrow: these are public, unauthenticated
        directory pages and we send no credentials or cookies of value, so the
        exposure is a spoofed page of coach names rather than a leaked secret.
        Set ``SCRAPBOT_INSECURE_SSL_FALLBACK=0`` to refuse instead, and note
        that every use is logged at warning with the host named.
        """
        if not self.settings.insecure_ssl_fallback:
            return None
        if host in self._insecure_hosts:
            return None
        self._insecure_hosts.add(host)

        log.warning(
            "%s: certificate chain does not verify (server is likely missing an "
            "intermediate); retrying once without verification",
            host,
        )
        transport = create_transport(
            timeout=self.settings.timeout,
            impersonate=self.settings.impersonate,
            proxy=self.settings.proxy,
            verify=False,
        )
        try:
            self.stats["requests"] += 1
            resp = await transport.get(url, headers=headers)
        except TransportError as exc:
            log.debug("%s: unverified retry also failed: %s", url, exc)
            return None
        finally:
            await transport.aclose()

        ctype = resp.headers.get("content-type", "")
        html = resp.text[: self.settings.max_bytes_per_page]
        if not _is_markup(ctype, html):
            return Page(
                url=resp.url,
                status=resp.status_code,
                html="",
                error=f"not markup (content-type: {ctype or 'none'})",
            )
        self.cache.put(
            url,
            status=resp.status_code,
            body=html,
            final_url=resp.url,
            content_type=ctype,
        )
        return Page(url=resp.url, status=resp.status_code, html=html)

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
                if chrome is not None:
                    path, version = chrome
                    log.debug("using Chrome %s at %s", ".".join(map(str, version)), path)
                    self._browser = await self._playwright.chromium.launch(
                        executable_path=path,
                        headless=self.settings.headless,
                        args=args,
                    )
                else:
                    log.debug("no system Chrome found; using bundled Chromium")
                    self._browser = await self._playwright.chromium.launch(
                        headless=self.settings.headless,
                        args=args,
                    )
            return self._browser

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

    async def _context_for(self, browser, host: str, profile: SessionProfile):
        """One browser context per host, reused for the rest of the run.

        A context per page threw away the cookie jar each time, which meant a
        cleared Cloudflare challenge — the expensive thing a render buys — was
        discarded the moment it was earned, and the next page of the same site
        was challenged from scratch. Reusing it also keeps one stable
        fingerprint per host and skips context setup on every render.
        """
        context = self._host_contexts.pop(host, None)
        if context is not None:
            self._host_contexts[host] = context  # most recently used
            return context

        # Bounded, least-recently-used. Keeping one context per host for the
        # life of a run is what makes the cookie hand-back work, but a 652-site
        # sweep would then hold 652 live Chromium contexts at once. The cap
        # keeps the working set - a crawl only ever renders a handful of hosts
        # at a time - while bounding what the browser has to carry.
        while len(self._host_contexts) >= MAX_BROWSER_CONTEXTS:
            oldest, victim = next(iter(self._host_contexts.items()))
            self._host_contexts.pop(oldest, None)
            try:
                await victim.close()
            except Exception as exc:  # pragma: no cover - best-effort cleanup
                log.debug("could not close context for %s: %s", oldest, exc)

        context = await browser.new_context(**profile.to_playwright_context_options())
        # Optional stealth patches (pip install playwright-stealth). Applied to
        # the *context*, so the init scripts land on every page it opens rather
        # than only the first one. Without this, headless Chrome has no
        # ``window.chrome`` and no ``navigator.plugins`` — both are the first
        # things a detector looks at after ``navigator.webdriver``.
        await self._apply_stealth(context)
        self._host_contexts[host] = context
        return context

    async def _adopt_cookies(self, context, host: str) -> None:
        """Copy the browser's cookies onto the static transport.

        This is the point of rendering a challenge at all. The host answers a
        solved challenge with a clearance cookie; without handing it back, we
        pay a full browser launch to prove we are human and then make the next
        request as a stranger.
        """
        try:
            cookies = await context.cookies()
        except Exception as exc:  # pragma: no cover - context torn down mid-run
            log.debug("could not read cookies for %s: %s", host, exc)
            return
        for cookie in cookies:
            name, value = cookie.get("name"), cookie.get("value")
            if not name or value is None:
                continue
            self._robots_client.set_cookie(
                name,
                value,
                domain=cookie.get("domain") or host,
                path=cookie.get("path") or "/",
            )

    async def _render(
        self,
        url: str,
        profile: SessionProfile | None = None,
        referer: str | None = None,
    ) -> Page:
        host = urlparse(url).netloc
        if profile is None:
            profile = self._profile_for(host)

        try:
            browser = await self._ensure_browser()
        except Exception as exc:
            # Distinguish "there is no browser on this machine" from "this one
            # launch failed". The old code disabled rendering process-wide for
            # either, so a single launch timeout under memory pressure — routine
            # on a small VM — silently cost every remaining site its JS pages.
            if _is_missing_browser(exc):
                log.warning(
                    "browser rendering unavailable (%s); disabling it for this run. "
                    "Run: playwright install chromium chromium-headless-shell",
                    exc,
                )
                self.settings.render = "never"
            else:
                log.warning("browser launch failed for %s (%s); will retry later", host, exc)
            return Page(
                url=url, status=NETWORK_FAILED, html="", error=f"browser unavailable: {exc}"
            )

        try:
            context = await self._context_for(browser, host, profile)
        except Exception as exc:
            self.stats["errors"] += 1
            log.info("could not open a browser context for %s: %s", host, exc)
            return Page(
                url=url, status=NETWORK_FAILED, html="",
                error=f"context failed: {type(exc).__name__}: {exc}",
            )

        page = None
        try:
            page = await context.new_page()

            resp = await page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=self.settings.timeout * 1000,
                referer=referer if referer and urlparse(referer).netloc == host else None,
            )
            try:
                await page.wait_for_load_state("networkidle", timeout=5000)
            except Exception:
                pass  # networkidle is a nice-to-have, not a requirement

            html = await page.content()
            self.stats["requests"] += 1
            self.stats["rendered"] += 1
            status = resp.status if resp else 200
            html = html[: self.settings.max_bytes_per_page]

            if 200 <= status < 300:
                await self._adopt_cookies(context, host)

            # Worth caching more than a static page is: a render costs a
            # browser launch on our side and a full asset load on theirs.
            self.cache.put(
                url, status=status, body=html, final_url=page.url, rendered=True
            )
            return Page(url=page.url, status=status, html=html, rendered=True)
        except Exception as exc:
            self.stats["errors"] += 1
            log.info("render failed for %s: %s", url, exc)
            return Page(
                url=url, status=NETWORK_FAILED, html="",
                error=f"render failed: {type(exc).__name__}: {exc}",
            )
        finally:
            # The page closes; the context outlives it so the cookies do too.
            if page is not None:
                try:
                    await page.close()
                except Exception as exc:  # pragma: no cover - best-effort cleanup
                    log.debug("could not close page for %s: %s", url, exc)


# Launch failures that mean the machine has no usable browser, as opposed to
# one attempt going wrong. Only the former justifies disabling rendering for
# the whole run. The "headless shell" wording catches the most common VM
# mistake: `playwright install chromium` without `chromium-headless-shell`.
_MISSING_BROWSER_MARKERS = (
    "executable doesn't exist",
    "please run the following command to download new browsers",
    "playwright install",
    "headless shell",
    "no module named 'playwright'",
    "cannot find module",
)


# AWS WAF Bot Control's JS interstitial, served through CloudFront as a 405 or
# 403 titled "Human Verification". Identified by the globals its challenge
# script defines — the title alone is too generic to key off.
#
# Unlike a Cloudflare challenge, a browser does not get past this one. Measured
# against a sample of these hosts: the challenge script runs to completion and
# does issue a valid ``aws-waf-token``, and the request is still refused —
# under an impersonated TLS handshake, under headless Chrome with stealth, and
# under a real headful Chrome. Bot Control is scoring the client address, not
# the browser, so a render cannot win and only costs a launch to find out.
_AWS_WAF_MARKERS = (
    "awswafcookiedomainlist",
    "gokuprops",
    "aws-waf-token",
)


def is_unsolvable_challenge(html: str) -> bool:
    """True for a bot challenge no browser of ours will clear.

    Deliberately narrow. Cloudflare and most JS interstitials *are* worth a
    render, and widening this to "looks like a challenge" would throw away the
    pages the browser path exists to recover.
    """
    if not html:
        return False
    head = html[:4096].lower()
    return any(marker in head for marker in _AWS_WAF_MARKERS)


def _is_missing_browser(exc: Exception) -> bool:
    if isinstance(exc, ImportError):
        return True
    message = str(exc).lower()
    return any(marker in message for marker in _MISSING_BROWSER_MARKERS)


def _is_markup(content_type: str, body: str) -> bool:
    """Whether a response is worth parsing, header first and body second.

    Trusting ``Content-Type`` alone silently dropped real pages: a school host
    serving its directory as ``text/plain``, ``application/octet-stream`` or
    with no type at all is misconfigured, not useless. Sniffing the opening
    bytes recovers those while still rejecting the PDFs and images that a
    crawl of an athletics site turns up constantly.
    """
    if "html" in content_type or "xml" in content_type:
        return True
    if content_type and not content_type.startswith(("text/", "application/")):
        return False  # image/*, audio/*, font/* — never markup
    head = body[:2048].lstrip().lower()
    return head.startswith(("<!doctype html", "<html", "<?xml", "<rss", "<feed"))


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