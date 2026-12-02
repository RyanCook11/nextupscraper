# scrapbot/transport.py
"""The static HTTP path, behind one interface with two implementations.

Headers are the *second* thing a WAF looks at. The first is the TLS handshake:
Python's OpenSSL emits a cipher list, extension order and GREASE pattern that
no browser produces, and Cloudflare, Akamai, DataDome and PerimeterX hash that
into a JA3/JA4 before a single byte of the request is parsed. A perfect Chrome
header set arriving on a Python handshake is still a Python client.

:class:`ImpersonatingTransport` borrows a real Chrome handshake via curl_cffi.
:class:`HttpxTransport` is the original path, kept because curl_cffi is a
compiled wheel and a machine without one must still crawl — degraded, not
broken. Both expose the small surface :mod:`scrapbot.net` actually uses, so
the fetcher never branches on which one it holds.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

import httpx

log = logging.getLogger("scrapbot.transport")


def _hard_deadline(timeout: float) -> float:
    """Our own ceiling on a request, over and above the library's.

    A backend's timeout is a request to that backend, not a guarantee. Measured
    over a 60-host HTTPS sweep, a handful of requests hang past it and never
    return: the crawl then loses one concurrency slot per hung request until
    all of them are gone and the process sits at 0% CPU with its connections
    open, alive but doing nothing. That is not a hypothetical - it is what a
    four-hour sweep died of, stalled with exactly ``concurrency`` connections
    still established.

    Set above the backend's own timeout so that in the normal case the backend
    wins and reports the specific failure; this only catches the hangs.
    """
    return timeout * 1.5 + 5.0


@dataclass
class Response:
    """The parts of a response the fetcher reads, normalised across backends."""

    status_code: int
    headers: dict[str, str]
    text: str
    content: bytes
    url: str


class TransportError(Exception):
    """Any backend's failure to complete a request.

    Both backends raise their own exception types; the fetcher catches this one
    so its retry logic doesn't have to know which library produced the failure.
    """

    def __init__(self, message: str, *, kind: str = "error") -> None:
        super().__init__(message)
        self.kind = kind
        """One of ``dns``, ``tls``, ``timeout``, ``error`` — drives retry policy."""


# Substrings that identify a failure class across both libraries' messages.
# Matching on text is unlovely, but curl_cffi and httpx share no exception
# hierarchy and the alternative is two parallel retry policies.
_DNS_MARKERS = (
    "getaddrinfo failed",
    "name or service not known",
    "nodename nor servname",
    "temporary failure in name resolution",
    "no address associated with hostname",
    "could not resolve host",
    "couldn't resolve host",
)
_TLS_MARKERS = (
    "certificate verify failed",
    "unable to get local issuer",
    "ssl certificate problem",
    "self signed certificate",
    "certificate has expired",
)
_TIMEOUT_MARKERS = (
    "timed out",
    "timeout",
    "operation too slow",
)


def classify(exc: Exception) -> str:
    message = str(exc).lower()
    if any(marker in message for marker in _DNS_MARKERS):
        return "dns"
    if any(marker in message for marker in _TLS_MARKERS):
        return "tls"
    if any(marker in message for marker in _TIMEOUT_MARKERS):
        return "timeout"
    return "error"


class HttpxTransport:
    """The original path, now negotiating HTTP/2 when the extra is installed.

    A Chrome User-Agent over HTTP/1.1 is a contradiction: every real Chrome
    offers h2 in its ALPN. ``http2=True`` needs the ``h2`` package, so it is
    attempted and quietly dropped rather than made a hard requirement.
    """

    name = "httpx"

    def __init__(
        self,
        *,
        timeout: float,
        headers: dict[str, str] | None = None,
        proxy: str | None = None,
        verify: bool = True,
    ) -> None:
        kwargs: dict[str, Any] = {
            "follow_redirects": True,
            "timeout": timeout,
            "headers": headers or {},
            "verify": verify,
        }
        if proxy:
            kwargs["proxy"] = proxy
        try:
            self._client = httpx.AsyncClient(http2=True, **kwargs)
            self.http2 = True
        except ImportError:
            log.debug("h2 not installed; falling back to HTTP/1.1")
            self._client = httpx.AsyncClient(**kwargs)
            self.http2 = False
        self._deadline = _hard_deadline(timeout)

    async def get(self, url: str, headers: dict[str, str] | None = None) -> Response:
        try:
            resp = await asyncio.wait_for(
                self._client.get(url, headers=headers), timeout=self._deadline
            )
        except asyncio.TimeoutError as exc:
            raise TransportError(
                f"hung past {self._deadline:.0f}s (backend timeout never fired)",
                kind="timeout",
            ) from exc
        except httpx.HTTPError as exc:
            raise TransportError(f"{type(exc).__name__}: {exc}", kind=classify(exc)) from exc
        return Response(
            status_code=resp.status_code,
            headers={k.lower(): v for k, v in resp.headers.items()},
            text=resp.text,
            content=resp.content,
            url=str(resp.url),
        )

    def set_cookie(self, name: str, value: str, domain: str, path: str = "/") -> None:
        self._client.cookies.set(name, value, domain=domain, path=path)

    async def aclose(self) -> None:
        await self._client.aclose()


class ImpersonatingTransport:
    """curl_cffi wearing a real Chrome's TLS and HTTP/2 fingerprint.

    ``impersonate`` sets the whole stack at once — cipher suites, extension
    order, GREASE, ALPN, and the h2 SETTINGS frame and header order — which is
    the part header spoofing structurally cannot reach.
    """

    name = "curl_cffi"
    http2 = True

    def __init__(
        self,
        *,
        timeout: float,
        impersonate: str = "chrome",
        headers: dict[str, str] | None = None,
        proxy: str | None = None,
        verify: bool = True,
    ) -> None:
        from curl_cffi.requests import AsyncSession

        kwargs: dict[str, Any] = {
            "timeout": timeout,
            "impersonate": impersonate,
            "headers": headers or {},
            "verify": verify,
        }
        if proxy:
            kwargs["proxies"] = {"http": proxy, "https": proxy}
        self._session = AsyncSession(**kwargs)
        self._deadline = _hard_deadline(timeout)

    async def get(self, url: str, headers: dict[str, str] | None = None) -> Response:
        try:
            resp = await asyncio.wait_for(
                self._session.get(url, headers=headers, allow_redirects=True),
                timeout=self._deadline,
            )
        except asyncio.TimeoutError as exc:
            raise TransportError(
                f"hung past {self._deadline:.0f}s (backend timeout never fired)",
                kind="timeout",
            ) from exc
        except Exception as exc:  # curl_cffi raises its own CurlError tree
            raise TransportError(f"{type(exc).__name__}: {exc}", kind=classify(exc)) from exc
        return Response(
            status_code=resp.status_code,
            headers={k.lower(): v for k, v in dict(resp.headers).items()},
            text=resp.text,
            content=resp.content,
            url=str(resp.url),
        )

    def set_cookie(self, name: str, value: str, domain: str, path: str = "/") -> None:
        try:
            self._session.cookies.set(name, value, domain=domain, path=path)
        except Exception as exc:  # pragma: no cover - jar internals vary by version
            log.debug("could not set cookie %s for %s: %s", name, domain, exc)

    async def aclose(self) -> None:
        await self._session.close()


def create_transport(
    *,
    timeout: float,
    impersonate: bool,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
    verify: bool = True,
    target: str = "chrome",
):
    """The best available transport, preferring the impersonating one.

    A missing curl_cffi is logged once at info rather than raised: the crawl
    still works over httpx, it just loses more pages to WAFs, and an operator
    reading the run log should be able to see that that is why.
    """
    if impersonate:
        try:
            transport = ImpersonatingTransport(
                timeout=timeout,
                impersonate=target,
                headers=headers,
                proxy=proxy,
                verify=verify,
            )
            log.debug("static transport: curl_cffi impersonating %s", target)
            return transport
        except ImportError:
            log.info(
                "curl_cffi not installed; falling back to httpx. WAF-fronted hosts "
                "will refuse more often. Install with: pip install curl_cffi"
            )
        except Exception as exc:  # pragma: no cover - malformed impersonate target
            log.warning("curl_cffi unavailable (%s); falling back to httpx", exc)

    return HttpxTransport(timeout=timeout, headers=headers, proxy=proxy, verify=verify)
