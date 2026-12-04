"""A college's own site, athletics as one of its sections, one page per sport.

Central Alabama Community College (cacc.edu) came back "site reachable but no
staff directory found" on every run. It has no staff directory and no
athletics host: the homepage links Athletics to /cacc-life/athletics, that page
links each sport, and each sport's page lists its coaches in a "Contacts" box,
one <p> per person, under a player roster table.
"""

from __future__ import annotations

import asyncio
from urllib.parse import urlparse

from scrapbot import extract
from scrapbot.cli import build_parser, settings_from_args
from scrapbot.net import Page
from scrapbot.sources.coaches import (
    CoachesSource,
    _athletics_section_links,
    _sport_page_links,
    parse_directory,
)
from tests.fixtures import (
    CACC_ATHLETICS,
    CACC_BASEBALL,
    CACC_HOME,
    CACC_PAGES,
    CACC_VOLLEYBALL,
)

DOMAIN = "cacc.edu"


def _parse(html: str, url: str = "https://cacc.edu/cacc-life/baseball"):
    people = parse_directory(extract.parse(html), url, DOMAIN, "CACC", "coaches")
    return {p.name: p for p in people}


class FakeFetcher:
    """Serves CACC_PAGES for any host spelling; everything else is a 404."""

    def __init__(self) -> None:
        self.tried: list[str] = []

    async def get(self, url: str) -> Page:
        self.tried.append(url)
        path = urlparse(url).path.rstrip("/") or "/"
        body = CACC_PAGES.get(path)
        if body is None:
            return Page(url=url, status=404, html="<h1>404</h1>")
        return Page(url=url, status=200, html=body)

    async def get_rendered(self, url: str) -> Page:
        return Page(url=url, status=404, html="")


def _discover():
    args = build_parser().parse_args(["stats"])
    source = CoachesSource(settings_from_args(args), args)
    fetcher = FakeFetcher()
    found = asyncio.run(source._find_directory(fetcher, DOMAIN))
    return found, fetcher


# --- parsing -------------------------------------------------------------

def test_the_roster_is_not_read_as_staff():
    """The player table has a Name column. Read as staff, it hid the coaches."""
    people = _parse(CACC_BASEBALL)
    assert "Dalton Fink" not in people and "Chance Lumpkin" not in people
    assert sorted(people) == ["Larry Thomas", "Toby Thomas", "Zachary Dew"]


def test_role_then_name_paragraphs_are_people():
    people = _parse(CACC_BASEBALL)
    assert people["Larry Thomas"].title == "Head Baseball Coach"
    assert people["Larry Thomas"].emails == ["lthomas29@cacc.edu"]
    assert people["Zachary Dew"].title == "Assistant Coach"
    assert all(p.source_url == "https://cacc.edu/cacc-life/baseball" for p in people.values())


def test_a_volunteer_coach_with_no_contact_details_is_kept():
    toby = _parse(CACC_BASEBALL)["Toby Thomas"]
    assert toby.title == "Volunteer Assistant Baseball Coach"
    assert toby.emails == [] and toby.phones == []


def test_the_phone_shown_wins_over_the_tel_links_behind_it():
    """256-215-4320 on screen, built from two tel: links, one of them 4323."""
    assert _parse(CACC_BASEBALL)["Zachary Dew"].phones == ["+1 256 215 4320"]


def test_the_address_shown_wins_over_a_stale_mailto():
    """'j' links to jdaniels@ (a previous coach); the text reads jmathews@."""
    coach = _parse(CACC_VOLLEYBALL)["Julianne Mathews"]
    assert coach.emails == ["jmathews@cacc.edu"]


# --- discovery -----------------------------------------------------------

def test_the_athletics_section_is_found_wherever_it_is_filed():
    links = _athletics_section_links(extract.parse(CACC_HOME), "https://cacc.edu/", DOMAIN)
    assert links == ["https://cacc.edu/cacc-life/athletics"]


def test_sport_pages_are_read_off_the_section_with_their_sport():
    links = dict(
        _sport_page_links(
            extract.parse(CACC_ATHLETICS), "https://cacc.edu/cacc-life/athletics", DOMAIN
        )
    )
    assert links == {
        "https://cacc.edu/cacc-life/baseball": "Baseball",
        "https://cacc.edu/cacc-life/volleyball": "Volleyball",
        "https://cacc.edu/cacc-life/tennis": "Men's Tennis",
        "https://cacc.edu/cacc-life/women-tennis": "Women's Tennis",
    }


def test_news_posts_and_schedules_are_not_sport_pages():
    urls = [
        u for u, _ in _sport_page_links(
            extract.parse(CACC_ATHLETICS), "https://cacc.edu/cacc-life/athletics", DOMAIN
        )
    ]
    assert not any("news" in u or "Schedule" in u for u in urls)


def test_the_whole_site_is_found_from_the_homepage():
    found, fetcher = _discover()

    assert found is not None
    assert found.athletics
    assert found.page.url == "https://cacc.edu/cacc-life/athletics"
    people = {p.name: p for p in found.contacts}
    assert sorted(people) == [
        "Julianne Mathews", "Justin McQueen", "Larry Thomas", "Toby Thomas", "Zachary Dew",
    ]
    # An assistant whose title names no sport is filed under the page's.
    assert people["Zachary Dew"].sport == "Baseball"
    assert all(p.is_coach for p in people.values())
    # Never asked for the theatre page or the news post.
    assert not any("theatre" in u or "news" in u for u in fetcher.tried)


def test_one_coach_on_both_tennis_pages_coaches_both_teams():
    found, _ = _discover()
    coach = {p.name: p for p in found.contacts}["Justin McQueen"]
    assert coach.sport == "Men's Tennis; Women's Tennis"
    assert coach.emails == ["jmcqueen@cacc.edu"]
