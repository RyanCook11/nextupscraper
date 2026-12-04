"""Site-builder staff pages: one free-text box per person, no telling classes.

Bevill State lists its coaches on a Wix "Contact Us" page and came back "site
reachable but no staff directory found". Discovery never looked at a contact
page, and once pointed there, every parser came up empty — they key on tables,
Sidearm's card classes, or a "staff"/"person"/"coach" class name, and Wix has
none of them.
"""

from __future__ import annotations

from scrapbot import extract
from scrapbot.sources.coaches import (
    _directory_links,
    _looks_like_directory,
    _parse_text_blocks,
    is_athletics_directory,
    parse_directory,
)
from tests.fixtures import WIX_TEXT_BLOCKS

BASE = "https://athletics.bscc.edu/contact-us"
DOMAIN = "athletics.bscc.edu"


def _parse():
    tree = extract.parse(WIX_TEXT_BLOCKS)
    return parse_directory(tree, BASE, DOMAIN, "Bevill State Community College", "coaches")


def _by_name():
    return {p.name: p for p in _parse()}


def test_a_wix_staff_page_is_recognised_as_a_directory():
    assert _looks_like_directory(WIX_TEXT_BLOCKS)


def test_every_person_is_found_and_nobody_else():
    """The donation blurb and the footer carry an address and a phone too;
    neither is a person."""
    assert sorted(_by_name()) == [
        "Beth Borders",
        "Billy Conner",
        "Bobby Daniels",
        "Chris Harris",
        "Mike Avery",
        "Steve Woodard",
    ]


def test_the_email_is_the_one_shown_not_the_stale_link_behind_it():
    """Wix keeps a mailto's target when the text is edited. Steve Woodard's
    address links to the previous coach's inbox."""
    people = _by_name()
    assert people["Steve Woodard"].emails == ["steve.woodard@bscc.edu"]
    assert people["Billy Conner"].emails == ["billy.conner@bscc.edu"]
    assert people["Beth Borders"].emails == ["beth.borders@bscc.edu"]


def test_a_hidden_link_in_an_empty_line_is_not_a_second_address():
    assert _by_name()["Bobby Daniels"].emails == ["coach.daniels@bscc.edu"]


def test_the_sport_after_the_name_and_the_section_make_the_title():
    people = _by_name()
    assert people["Steve Woodard"].sport == "Baseball"
    assert people["Steve Woodard"].title == "Baseball Head Coach"
    assert people["Steve Woodard"].is_coach


def test_programs_outside_the_sport_list_are_still_sports():
    """Cheer and Esports have head coaches like any other program."""
    people = _by_name()
    assert people["Beth Borders"].sport == "Cheer"
    assert people["Beth Borders"].title == "Cheer Head Coach"
    assert people["Mike Avery"].sport == "Esports"
    assert all(p.is_coach for p in people.values())


def test_the_extension_is_kept_on_a_shared_switchboard():
    people = _by_name()
    assert people["Billy Conner"].phones == ["+1 800 648 3271 x5807"]
    assert people["Mike Avery"].phones == ["+1 800 648 3271 x5309"]
    assert people["Steve Woodard"].phones == ["+1 256 214 1277"]


def test_a_person_listed_under_two_sections_is_one_record():
    harris = _by_name()["Chris Harris"]
    assert harris.sport == "Softball"
    assert harris.department == "Athletic Director"
    assert harris.emails == ["chris.harris@bscc.edu"]


def test_the_page_reads_as_an_athletics_directory():
    assert is_athletics_directory(_parse())


def test_the_link_is_used_only_when_the_box_shows_no_address():
    html = """<html><body>
    <div data-testid="richTextElement"><p>HEAD COACHES</p></div>
    <div data-testid="richTextElement">
      <p>Jane Doe - Golf</p><p>555.123.4567</p>
      <p><a href="mailto:jane.doe@x.edu">Email Coach</a></p>
    </div></body></html>"""
    people = _parse_text_blocks(extract.parse(html), "https://x.edu/", "x.edu", None, "coaches")
    assert [p.emails for p in people] == [["jane.doe@x.edu"]]


def test_a_role_after_the_name_is_the_title_not_a_sport():
    html = """<html><body>
    <div data-testid="richTextElement">
      <p>Pat Lee - Athletic Trainer</p><p>pat.lee@x.edu</p>
    </div></body></html>"""
    (person,) = _parse_text_blocks(
        extract.parse(html), "https://x.edu/", "x.edu", None, "coaches"
    )
    assert person.title == "Athletic Trainer"
    assert person.sport is None


def test_pages_without_text_boxes_are_untouched():
    html = "<html><body><p>Jane Doe</p><p>jane@x.edu</p></body></html>"
    assert _parse_text_blocks(extract.parse(html), "https://x.edu/", "x.edu", None, "c") == []


# --- discovery ----------------------------------------------------------------


def test_a_contact_us_link_is_a_directory_candidate():
    home = extract.parse(
        '<html><body><a href="https://www.athletics.bscc.edu/contact-us">CONTACT US</a>'
        "</body></html>"
    )
    links = _directory_links(home, "https://athletics.bscc.edu/", DOMAIN)
    assert [url for _s, url in links] == ["https://www.athletics.bscc.edu/contact-us"]


def test_a_real_staff_directory_link_still_comes_first():
    home = extract.parse(
        '<html><body><a href="/contact-us">Contact Us</a>'
        '<a href="/staff-directory">Staff Directory</a></body></html>'
    )
    links = _directory_links(home, "https://x.edu/", "x.edu")
    assert [url for _s, url in links] == [
        "https://x.edu/staff-directory",
        "https://x.edu/contact-us",
    ]
