"""A browser that stops answering must cost one render, not the whole run.

Playwright's own timeouts are enforced inside the browser, so once Chrome
itself stops answering they never fire. Before these guards, a sweep would sit
idle for hours with every worker waiting on Chrome.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from scrapbot import net
from scrapbot.config import Settings
from scrapbot.net import Fetcher


async def _forever(*_args, **_kwargs):
    await asyncio.Event().wait()


class FakePage:
    url = "https://example.edu/staff"

    async def goto(self, *_a, **_k):
        class Resp:
            status = 200

        return Resp()

    async def wait_for_load_state(self, *_a, **_k):
        return None

    async def content(self):
        return "<html><body>" + "staff " * 200 + "</body></html>"


class FakeContext:
    def __init__(self, hang_close: bool = False, hang_page: bool = False):
        self.hang_close = hang_close
        self.hang_page = hang_page
        self.closed = False

    async def new_page(self):
        if self.hang_page:
            await _forever()
        return FakePage()

    async def close(self):
        if self.hang_close:
            await _forever()
        self.closed = True


class FakeBrowser:
    def __init__(self, *, hang_new_context=False, hang_close=False, hang_page=False):
        self.hang_new_context = hang_new_context
        self.context = FakeContext(hang_close=hang_close, hang_page=hang_page)
        self.closed = False

    async def new_context(self, **_k):
        if self.hang_new_context:
            await _forever()
        return self.context

    async def close(self):
        # A wedged browser doesn't answer close() either.
        await _forever()


def _settings(tmp_path) -> Settings:
    settings = Settings()
    settings.delay = 0
    settings.render = "auto"
    settings.respect_robots = False
    settings.data_dir = tmp_path
    settings.timeout = 1
    return settings


def _render_with(browser: FakeBrowser, tmp_path, monkeypatch):
    monkeypatch.setattr(net, "BROWSER_CALL_TIMEOUT", 0.2)

    async def fake_ensure(self):
        if self._browser is None:
            self._browser = browser
        return self._browser

    async def no_stealth(self, context):
        return None

    monkeypatch.setattr(Fetcher, "_ensure_browser", fake_ensure)
    monkeypatch.setattr(Fetcher, "_apply_stealth", no_stealth)

    async def run():
        async with Fetcher(_settings(tmp_path)) as fetcher:
            started = time.monotonic()
            page = await fetcher._render("https://example.edu/staff")
            elapsed = time.monotonic() - started
            return page, elapsed, fetcher._browser, fetcher.stats["browser_restarts"]

    return asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize(
    "hang",
    [
        {"hang_new_context": True},
        {"hang_page": True},
        {"hang_close": True},
    ],
    ids=["opening a context", "opening a page", "closing the context"],
)
def test_an_unanswering_browser_is_given_up_on_and_replaced(hang, tmp_path, monkeypatch):
    browser = FakeBrowser(**hang)
    page, elapsed, current, restarts = _render_with(browser, tmp_path, monkeypatch)

    assert elapsed < 3, "the render waited on the browser instead of giving up"
    assert current is None, "the wedged browser was kept for the next render"
    assert restarts == 1
    if not hang.get("hang_close"):
        assert not page.ok


def test_a_healthy_render_keeps_the_browser(tmp_path, monkeypatch):
    browser = FakeBrowser()
    page, _elapsed, current, restarts = _render_with(browser, tmp_path, monkeypatch)

    assert page.ok
    assert browser.context.closed
    assert restarts == 0
    # __aexit__ ran, so the fetcher let go of it, but only on shutdown.
    assert current is None or current is browser


def test_a_cancelled_render_does_not_hang_on_cleanup(tmp_path, monkeypatch):
    """The per-site time limit cancels renders; cleanup must not outlive it."""
    browser = FakeBrowser(hang_close=True)
    browser.context.hang_page = True

    async def fake_ensure(self):
        if self._browser is None:
            self._browser = browser
        return self._browser

    async def no_stealth(self, context):
        return None

    monkeypatch.setattr(Fetcher, "_ensure_browser", fake_ensure)
    monkeypatch.setattr(Fetcher, "_apply_stealth", no_stealth)
    # Long enough that the site limit, not the call limit, ends the render.
    monkeypatch.setattr(net, "BROWSER_CALL_TIMEOUT", 0.5)

    async def run():
        async with Fetcher(_settings(tmp_path)) as fetcher:
            started = time.monotonic()
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(fetcher._render("https://example.edu/staff"), 0.1)
            return time.monotonic() - started

    elapsed = asyncio.run(asyncio.wait_for(run(), 10))
    assert elapsed < 3
