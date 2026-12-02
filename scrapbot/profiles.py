# scrapbot/profiles.py
from __future__ import annotations

import os
import random
import re
import sys
import uuid
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any


# Used only if no real Chrome can be found to read a version off.
FALLBACK_CHROME_MAJOR = 131

UA_TEMPLATES = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36",
]

# Where Chrome installs itself on each platform. Windows is listed with the
# machine-wide path first: a stale per-user copy under LOCALAPPDATA is common
# (it is what Playwright's channel="chrome" picked here, an engine 47 versions
# behind the machine-wide one), so every candidate is version-checked rather
# than taking the first hit.
_CHROME_PATHS = {
    "win32": [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    ],
    "darwin": ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"],
    "linux": ["/usr/bin/google-chrome", "/usr/bin/google-chrome-stable"],
}


def _version_of(path: str) -> tuple[int, ...] | None:
    """Read a Chrome build's version without launching it."""
    if not os.path.exists(path):
        return None
    if sys.platform == "win32":
        # Reading the PE version resource avoids spawning the browser, which
        # on Windows would flash a window and cost ~a second.
        try:
            import subprocess

            out = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    f"(Get-Item '{path}').VersionInfo.ProductVersion",
                ],
                capture_output=True,
                text=True,
                timeout=15,
            ).stdout.strip()
        except Exception:
            return None
    else:
        try:
            import subprocess

            out = subprocess.run(
                [path, "--version"], capture_output=True, text=True, timeout=15
            ).stdout.strip()
        except Exception:
            return None
    found = re.search(r"(\d+)\.(\d+)\.(\d+)(?:\.(\d+))?", out)
    if not found:
        return None
    return tuple(int(g) for g in found.groups() if g is not None)


@lru_cache(maxsize=1)
def find_chrome() -> tuple[str, tuple[int, ...]] | None:
    """The newest real Chrome on this machine, as ``(path, version)``.

    Returns ``None`` when Chrome isn't installed, in which case the caller
    should fall back to Playwright's bundled Chromium.
    """
    candidates = []
    for path in _CHROME_PATHS.get(sys.platform, []):
        version = _version_of(path)
        if version:
            candidates.append((path, version))
    if not candidates:
        return None
    return max(candidates, key=lambda pair: pair[1])


@lru_cache(maxsize=1)
def chrome_major() -> int:
    """Major version to claim in the User-Agent.

    Derived from the browser we will actually launch, so the UA string can't
    contradict the engine reported by Client Hints and feature detection.
    """
    found = find_chrome()
    return found[1][0] if found else FALLBACK_CHROME_MAJOR


def user_agents() -> list[str]:
    return [template.format(major=chrome_major()) for template in UA_TEMPLATES]


# Convenience for callers (and tests) that just want the current pool.
USER_AGENTS = user_agents()

# Every target this crawler has is a US or UK institution. A German or Spanish
# Accept-Language arriving at a US community college is an anomaly a WAF can
# score against us for free, and it bought no diversity that matters: the
# header is only useful for blending in, and blending in here means English.
ACCEPT_LANGUAGES = [
    "en-US,en;q=0.9",
    "en-GB,en;q=0.9",
]

# A browser's timezone is readable from JS and inferable from behaviour, so it
# has to agree with the locale we claim rather than being whatever the VM is
# set to. Only locales in ACCEPT_LANGUAGES need an entry; the fallback covers a
# profile built by hand in a test.
_LOCALE_TIMEZONES = {
    "en-US": "America/New_York",
    "en-GB": "Europe/London",
    "de-DE": "Europe/Berlin",
    "es-ES": "Europe/Madrid",
}
DEFAULT_TIMEZONE = "America/New_York"


def _supported_encodings() -> str:
    """Only advertise what httpx can actually decode.

    Chrome sends ``gzip, deflate, br, zstd``, but brotli/zstd decoding in httpx
    needs optional packages. Claiming ``br`` without them means a server may
    reply with brotli that we hand back as binary garbage.
    """
    encodings = ["gzip", "deflate"]
    try:
        import brotli  # noqa: F401

        encodings.append("br")
    except ImportError:
        try:
            import brotlicffi  # noqa: F401

            encodings.append("br")
        except ImportError:
            pass
    try:
        import zstandard  # noqa: F401

        encodings.append("zstd")
    except ImportError:
        pass
    return ", ".join(encodings)


ACCEPT_ENCODING = _supported_encodings()


@dataclass
class SessionProfile:
    """One consistent browser identity, used across every transport.

    The whole value of this object is that the HTTP path, the browser path and
    the TLS handshake all claim *the same* thing. A profile is meant to be held
    for the life of a host's crawl, not rebuilt per request: rotating the
    User-Agent between two requests that share a keep-alive connection is a
    sharper bot signal than never rotating at all.
    """

    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    user_agent: str = field(default_factory=lambda: random.choice(user_agents()))
    accept_language: str = field(default_factory=lambda: random.choice(ACCEPT_LANGUAGES))
    proxy: str | None = None
    """Fully-qualified proxy URL, or ``None`` for a direct connection.

    Threaded through both transports so a proxied run needs no other change.
    Datacenter egress is scored against us before a single header is read, so
    this is the lever that matters once the fingerprint work is exhausted.
    """

    # -- derived identity --------------------------------------------------
    @property
    def locale(self) -> str:
        return self.accept_language.split(",", 1)[0]

    @property
    def timezone_id(self) -> str:
        return _LOCALE_TIMEZONES.get(self.locale, DEFAULT_TIMEZONE)

    @property
    def platform(self) -> str:
        """Client-hint platform token, read back off the UA it must agree with."""
        return "macOS" if "Mac OS X" in self.user_agent else "Windows"

    @property
    def major(self) -> str:
        found = re.search(r"Chrome/(\d+)", self.user_agent)
        return found.group(1) if found else str(FALLBACK_CHROME_MAJOR)

    @property
    def impersonate(self) -> str:
        """curl_cffi target whose TLS/h2 fingerprint to borrow.

        curl_cffi ships a fixed set of impersonation targets, so the newest one
        it knows is used rather than the exact major we claim — the handshake
        being *a* real Chrome's matters far more than it being this one's.
        """
        return "chrome"

    # -- transports --------------------------------------------------------
    def to_httpx_headers(self, referer: str | None = None) -> dict[str, str]:
        """Chrome's document-request headers, in Chrome's order.

        Order is part of the fingerprint: httpx preserves insertion order, and
        a WAF that hashes the header sequence sees a browser rather than a
        library. ``referer`` marks a request as an in-site navigation, which is
        what a crawl six pages deep actually is — every request arriving as a
        cold address-bar hit is its own pattern.
        """
        same_site = referer is not None
        headers = {
            # Client Hints. Chrome 100+ sends these on every request; a Chrome
            # UA without them contradicts itself.
            "sec-ch-ua": (
                f'"Chromium";v="{self.major}", '
                f'"Google Chrome";v="{self.major}", '
                f'"Not?A_Brand";v="24"'
            ),
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": f'"{self.platform}"',
            "Upgrade-Insecure-Requests": "1",
            "User-Agent": self.user_agent,
            "Accept": (
                "text/html,application/xhtml+xml,application/xml;q=0.9,"
                "image/avif,image/webp,image/apng,*/*;q=0.8"
            ),
            "Sec-Fetch-Site": "same-origin" if same_site else "none",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-User": "?1",
            "Sec-Fetch-Dest": "document",
            "Accept-Encoding": ACCEPT_ENCODING,
            "Accept-Language": self.accept_language,
        }
        if referer:
            headers["Referer"] = referer
        return headers

    def to_playwright_context_options(self) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "user_agent": self.user_agent,
            "locale": self.locale,
            # Claiming a locale while the VM's clock says UTC is a two-line
            # contradiction any fingerprinting script reads for free.
            "timezone_id": self.timezone_id,
            "viewport": {"width": 1366, "height": 768},
            # A viewport exactly equal to the screen is a headless tell: a real
            # window has browser chrome and usually sits on a larger display.
            "screen": {"width": 1920, "height": 1080},
            "device_scale_factor": 1,
        }
        if self.proxy:
            opts["proxy"] = {"server": self.proxy}
        return opts


def create_session_profile(proxy: str | None = None) -> SessionProfile:
    """Create a fresh random fingerprint profile."""
    return SessionProfile(proxy=proxy)