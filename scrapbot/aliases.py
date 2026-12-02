"""Work out which institution an unclaimed athletics host belongs to.

``Contact.school_domain`` is the host the coaches run actually fetched.
``School.athletics_domain`` is the host the NCAA/NAIA/NJCAA directory listed.
They disagree far more often than the exact-host join assumed: 20 hosts and
840 people in the current store belong to schools that are present, with a
division, under a different name for the same site. Every one of those rows
exports a blank ``division``.

The fix is not to guess by name — there are two Bethel Universities, two
Columbia Colleges, and the store already holds Brewton-Parker twice. It is to
ask the site itself. An athletics site says who it belongs to in ways that are
mechanical and hard to fake:

* it redirects to the institution's host (``gfubruins.com`` ->
  ``athletics.georgefox.edu``),
* it declares a canonical URL,
* its own pages link back to the campus domain (``cruathletics.com`` ->
  ``umhb.edu``).

So a host is adopted only when the school store already knows one of the hosts
that site points at, and only when exactly one school claims it. A tie is
reported, never broken by guesswork.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from urllib.parse import urljoin

from . import extract
from .models import Contact, School
from .net import Fetcher, Page
from .sources.website import normalize_domain

log = logging.getLogger("scrapbot.aliases")

# A redirect or a canonical tag is the site telling us its own identity; an
# ordinary link is only the site mentioning someone. When both point at a
# school, the stronger signal decides and no tie is reported.
STRONG = 2
WEAK = 1


@dataclass
class Claim:
    """One school's evidence for owning an orphan host."""

    school: School
    strength: int
    via: str

    @property
    def label(self) -> str:
        return f"{self.school.school} (via {self.via})"


@dataclass
class Resolution:
    """What one pass over the orphan hosts concluded."""

    adopted: dict[str, Claim] = field(default_factory=dict)
    """host -> the school that claimed it."""
    ambiguous: dict[str, list[Claim]] = field(default_factory=dict)
    unresolved: list[str] = field(default_factory=list)
    unreachable: dict[str, str] = field(default_factory=dict)
    """host -> why the site could not be read, so a 403 is never filed as
    'nobody owns this'."""


def owners(schools: list[School]) -> dict[str, list[School]]:
    """Every school that claims each host. Usually one; that is the point."""
    out: dict[str, list[School]] = {}
    for school in schools:
        for host in school.hosts:
            out.setdefault(host, []).append(school)
    return out


def contested_hosts(schools: list[School]) -> dict[str, list[School]]:
    """Hosts two schools claim while disagreeing about the division.

    ``goholycross.com`` is on both College of the Holy Cross (DI,
    Massachusetts) and Holy Cross College (NAIA, Indiana) — one of those is
    simply wrong. Left alone the join took whichever sorted first, so 135
    people were exported with a confidently incorrect tier. A blank is a
    question; a wrong division is an answer nobody will re-check.
    """
    return {
        host: claimants
        for host, claimants in owners(schools).items()
        if len({s.division for s in claimants if s.division}) > 1
        and not _one_institution(claimants)
    }


def _one_institution(claimants: list[School]) -> bool:
    """Is this one college filed twice, rather than two colleges?

    ``School.key`` carries the association on purpose — Cottey College really
    does appear in both the NAIA and the NJCAA lists, as does Eastern New
    Mexico. Those are not a contest to be won: the college competes in both,
    so both belong in the column. Only genuinely different institutions
    sharing a host need evidence.
    """
    names = {re.sub(r"[^a-z0-9]+", "", (s.school or "").lower()) for s in claimants}
    return len(names) == 1


def host_index(schools: list[School]) -> dict[str, School]:
    """``gustavus.edu -> Gustavus Adolphus College``, over hosts that identify.

    Any host two different institutions claim is left out, even where they
    agree on the division. Midway University (Kentucky) is stored holding
    ``midlandathletics.com``, which is Midland University's site in Nebraska —
    both NAIA, so a division check waves it through, and it would then serve as
    evidence for whichever of them sorted first. Evidence has to be stricter
    than the export: the export only has to name a tier, this has to name a
    school.
    """
    return {
        host: claimants[0]
        for host, claimants in owners(schools).items()
        if _one_institution(claimants)
    }


def division_by_host(schools: list[School]) -> dict[str, str]:
    """``goduke.com -> "DI"``, over every host each school answers on.

    A contact has no division of its own — it belongs to the institution — so
    every exporter has to perform this join, and each one that wrote its own
    copy was a place the alias fix could fail to reach. There is one copy.
    """
    contested = contested_hosts(schools)
    out: dict[str, str] = {}
    for host, claimants in owners(schools).items():
        if host in contested:
            continue
        divisions = {s.division for s in claimants if s.division}
        if divisions:
            # One college in two associations gets both, the way School.merge
            # already joins a junior college that plays at two levels.
            out[host] = "; ".join(sorted(divisions))
    return out


def orphan_hosts(schools: list[School], contacts: list[Contact]) -> Counter[str]:
    """Coach hosts that no school claims, commonest first.

    Counted rather than listed because the count is the size of the hole: it is
    how many exported rows currently carry no division.

    Measured against the division join, not :func:`host_index`. The two differ
    on purpose — naming a school is stricter than naming a tier, and a host
    like ``miamihurricanes.com`` that two near-identically named records share
    cannot identify one of them but answers "DI" without any doubt. Judging
    orphans by the strict index sent the resolver out to fetch thirty sites
    whose division was never in question, then reported them as failures.
    """
    known = division_by_host(schools)
    orphans: Counter[str] = Counter()
    for contact in contacts:
        host = contact.school_domain
        if host and host not in known:
            orphans[host] += 1
    return orphans


def _claim_hosts(page: Page, host: str) -> list[tuple[str, int, str]]:
    """Hosts this page points at, each with how strongly it points there."""
    out: list[tuple[str, int, str]] = []

    final = normalize_domain(page.url)
    if final and final != host:
        out.append((final, STRONG, "redirect"))

    tree = extract.parse(page.html)
    node = tree.css_first('link[rel="canonical"]')
    canonical = normalize_domain(urljoin(page.url, node.attributes.get("href") or "")) if node else None
    if canonical and canonical != host:
        out.append((canonical, STRONG, "canonical"))

    for anchor in tree.css("a[href]"):
        linked = normalize_domain(urljoin(page.url, anchor.attributes.get("href") or ""))
        if linked and linked != host:
            out.append((linked, WEAK, "link"))
    return out


async def _resolve_one(
    fetcher: Fetcher, host: str, known: dict[str, School]
) -> tuple[str, list[Claim], str | None]:
    """Read one orphan host and collect every school it points at."""
    page = await fetcher.get(f"https://{host}/")
    if not page.ok:
        page = await fetcher.get(f"http://{host}/")
    if not page.ok:
        # A blocked or dead host is a different answer from an unowned one, and
        # collapsing the two is what makes a re-run look like it found nothing.
        why = page.error or f"HTTP {page.status}"
        return host, [], why

    best: dict[str, Claim] = {}
    for linked, strength, via in _claim_hosts(page, host):
        school = known.get(linked)
        if school is None:
            continue
        current = best.get(school.key)
        if current is None or strength > current.strength:
            best[school.key] = Claim(school=school, strength=strength, via=f"{via} {linked}")
    return host, list(best.values()), None


async def resolve(
    fetcher: Fetcher, schools: list[School], orphans: list[str]
) -> Resolution:
    """Ask each orphan host which institution it belongs to."""
    known = host_index(schools)
    result = Resolution()
    semaphore = asyncio.Semaphore(fetcher.settings.concurrency)

    async def worker(host: str):
        async with semaphore:
            try:
                return await _resolve_one(fetcher, host, known)
            except Exception as exc:  # one dead host must not end the pass
                log.exception("unhandled error resolving %s", host)
                return host, [], f"{type(exc).__name__}: {exc}"

    for finished in asyncio.as_completed([worker(h) for h in orphans]):
        host, claims, why = await finished
        if why:
            result.unreachable[host] = why
            log.info("%s: could not read the site (%s)", host, why)
            continue
        if not claims:
            result.unresolved.append(host)
            continue
        _settle(result, host, claims)
    return result


def _settle(result: Resolution, host: str, claims: list[Claim]) -> None:
    strongest = max(c.strength for c in claims)
    winners = [c for c in claims if c.strength == strongest]
    if len(winners) == 1:
        result.adopted[host] = winners[0]
        log.info("%s belongs to %s", host, winners[0].label)
        return
    # The store holds Brewton-Parker twice, both NAIA in Georgia. Which record
    # wins is a de-duplication question; the division is not in doubt, and
    # refusing to answer it would be pedantry rather than caution.
    divisions = {c.school.division for c in winners}
    if len(divisions) == 1 and None not in divisions:
        result.adopted[host] = winners[0]
        log.info(
            "%s is one of %d records that agree it is %s",
            host,
            len(winners),
            winners[0].school.division,
        )
        return
    result.ambiguous[host] = winners
    log.warning(
        "%s could be any of: %s — left alone",
        host,
        ", ".join(c.label for c in winners),
    )


async def resolve_reverse(
    fetcher: Fetcher, schools: list[School], orphans: list[str]
) -> Resolution:
    """The same question asked from the other end.

    ``fnusports.com`` does not link back to ``fnu.edu``, but ``fnu.edu`` links
    to it — so reading the orphan alone can never settle it. Only schools that
    have no coaches at all are worth asking: a school whose staff are already
    stored under its own host is not the missing owner of anything.
    """
    wanted = set(orphans)
    result = Resolution()
    semaphore = asyncio.Semaphore(fetcher.settings.concurrency)
    claims: dict[str, list[Claim]] = {}

    async def worker(school: School):
        async with semaphore:
            found: list[tuple[str, School, int, str]] = []
            for host in school.hosts:
                try:
                    page = await fetcher.get(f"https://{host}/")
                except Exception:
                    log.exception("unhandled error reading %s", host)
                    continue
                if not page.ok:
                    continue
                for linked, strength, via in _claim_hosts(page, host):
                    if linked in wanted:
                        found.append((linked, school, strength, f"{via} from {host}"))
            return found

    for finished in asyncio.as_completed([worker(s) for s in schools]):
        for orphan, school, strength, via in await finished:
            claims.setdefault(orphan, []).append(
                Claim(school=school, strength=strength, via=via)
            )

    for host, found in claims.items():
        _settle(result, host, found)
    return result


def schools_without_contacts(
    schools: list[School], contacts: list[Contact]
) -> list[School]:
    """Schools none of whose hosts any stored coach was scraped from."""
    seen = {c.school_domain for c in contacts if c.school_domain}
    return [s for s in schools if s.hosts and not (set(s.hosts) & seen)]


def apply(resolution: Resolution, schools: list[School]) -> list[School]:
    """Record each adoption on the schools, in place. Returns those changed.

    Adopting is only half of it. When the evidence says a host belongs to one
    school, every *other* school claiming it is holding a host that is not
    theirs — and leaving that in place would keep the host contested, so the
    join would go on refusing to answer for it.
    """
    by_key = {school.key: school for school in schools}
    changed: dict[str, School] = {}

    for host, claim in resolution.adopted.items():
        winner = by_key.get(claim.school.key)
        if winner is None:
            continue
        for other in schools:
            if other.key == winner.key or host not in other.hosts:
                continue
            _disown(other, host)
            changed[other.key] = other
            log.info("%s is not %s — dropped", host, other.school)
        if host not in winner.hosts:
            winner.domain_aliases = [*winner.domain_aliases, host]
            changed[winner.key] = winner
    return list(changed.values())


def _disown(school: School, host: str) -> None:
    """Take a host off a school the evidence says does not own it."""
    if school.athletics_domain == host:
        school.athletics_domain = None
    if normalize_domain(school.website or "") == host:
        school.website = None
    school.domain_aliases = [h for h in school.domain_aliases if h != host]
