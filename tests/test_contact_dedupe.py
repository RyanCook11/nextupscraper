"""One person at one school is one record, however the sites list them.

Seen in the real store: a staff directory giving one person a profile per role,
the same coach with and without a bio link, and a college scraped under both
its athletics host and its own domain. Each used to become a second record.
"""

from __future__ import annotations

import json

from scrapbot.cli import build_parser, settings_from_args
from scrapbot.models import Contact
from scrapbot.storage import ContactStore


def _settings(tmp_path):
    return settings_from_args(build_parser().parse_args(["stats", "--data-dir", str(tmp_path)]))


def _store(tmp_path, *contacts: Contact) -> ContactStore:
    store = ContactStore(_settings(tmp_path))
    for contact in contacts:
        store.upsert(contact)
    return store


def test_one_profile_per_role_is_one_person(tmp_path):
    ad = Contact(
        name="Ashdone Bailey", school="Arkansas Baptist College",
        school_domain="abcbuffaloes.com", title="Assistant Athletic Director",
        department="Administration",
        profile_url="https://abcbuffaloes.com/staff-directory/ashdone-bailey/17",
        emails=["ashdone.bailey@arkansasbaptist.edu"],
    )
    coach = Contact(
        name="Ashdone Bailey", school="Arkansas Baptist College",
        school_domain="abcbuffaloes.com", title="Head Coach", department="Football",
        profile_url="https://abcbuffaloes.com/staff-directory/ashdone-bailey/4",
        emails=["ashdone.bailey@arkansasbaptist.edu"], is_coach=True,
    )
    store = _store(tmp_path, ad, coach)

    [person] = store.leads.values()
    assert person.department == "Administration; Football"
    assert person.is_coach
    assert store.new_count == 1 and store.updated_count == 1


def test_with_and_without_a_bio_link_is_one_person(tmp_path):
    table_row = Contact(name="Joc Lyons", school="Austin College", school_domain="acroos.com",
                        title="Assistant Coach", emails=["jlyons@austincollege.edu"])
    sport_page = Contact(name="Joc Lyons", school="Austin College", school_domain="acroos.com",
                         title="Asst. Men's Basketball Coach",
                         profile_url="https://acroos.com/sports/mbkb/coaches/Joc_Lyons")
    store = _store(tmp_path, table_row, sport_page)

    [person] = store.leads.values()
    assert person.profile_url == "https://acroos.com/sports/mbkb/coaches/Joc_Lyons"
    assert person.emails == ["jlyons@austincollege.edu"]


def test_a_school_under_two_domains_is_one_person(tmp_path):
    general = Contact(name="Billy Gordy", school="Andrew College",
                      school_domain="andrewcollege.edu", emails=["billygordy@andrewcollege.edu"])
    athletics = Contact(name="Billy Gordy", school="Andrew College",
                        school_domain="andrewfightingtigers.com", title="Head Wrestling Coach",
                        profile_url="https://andrewfightingtigers.com/staff-directory/billy-gordy/30")
    store = _store(tmp_path, general, athletics)

    assert len(store.leads) == 1


def test_namesakes_at_different_schools_stay_apart(tmp_path):
    a = Contact(name="Chris Smith", school="Duke University", school_domain="goduke.com")
    b = Contact(name="Chris Smith", school="Drake University", school_domain="godrakebulldogs.com")
    store = _store(tmp_path, a, b)

    assert len(store.leads) == 2


def _write_store(tmp_path, records: list[Contact]) -> None:
    settings = _settings(tmp_path)
    settings.ensure_dirs()
    settings.contacts_path.write_text(
        json.dumps({"leads": [r.to_dict() for r in records]}), encoding="utf-8"
    )


def test_duplicates_already_on_disk_are_merged_on_load(tmp_path):
    older = Contact(
        name="Kristol Williams", school="Alabama A&M University",
        school_domain="aamusports.com", title="Director of Marketing",
        department="Marketing", emails=["kristol.williams@aamu.edu"],
        profile_url="https://aamusports.com/staff-directory/kristol-williams/314",
        first_seen="2026-08-01T00:00:00+00:00", last_seen="2026-08-01T00:00:00+00:00",
    )
    newer = Contact(
        name="Kristol Williams", school="Alabama A&M University",
        school_domain="aamusports.com", title="Executive Assistant to the AD",
        department="Administration", phones=["+1 256-372-0000"],
        profile_url="https://aamusports.com/staff-directory/kristol-williams/463",
        first_seen="2026-12-01T00:00:00+00:00", last_seen="2026-12-03T00:00:00+00:00",
    )
    # Newest written first, to show order on disk doesn't decide who wins.
    _write_store(tmp_path, [newer, older])

    store = ContactStore(_settings(tmp_path)).load()

    [person] = store.leads.values()
    assert person.title == "Executive Assistant to the AD"
    assert person.emails == ["kristol.williams@aamu.edu"]
    assert person.phones == ["+1 256-372-0000"]
    assert person.department == "Marketing; Administration"
    assert person.first_seen.startswith("2026-08-01")
    assert person.last_seen.startswith("2026-12-03")


def test_merging_two_departed_copies_keeps_them_departed(tmp_path):
    common = dict(name="Moved On", school="Duke University", school_domain="goduke.com")
    a = Contact(**common, profile_url="https://goduke.com/staff/moved-on/1",
                departed=True, departed_at="2026-09-01T00:00:00+00:00")
    b = Contact(**common, profile_url="https://goduke.com/staff/moved-on/2",
                departed=True, departed_at="2026-10-01T00:00:00+00:00")
    _write_store(tmp_path, [a, b])

    [person] = ContactStore(_settings(tmp_path)).load().leads.values()
    assert person.departed
    assert person.departed_at.startswith("2026-09-01")


def test_one_live_copy_makes_the_merged_person_current(tmp_path):
    common = dict(name="Still Here", school="Duke University", school_domain="goduke.com")
    gone = Contact(**common, profile_url="https://goduke.com/staff/still-here/1",
                   departed=True, departed_at="2026-09-01T00:00:00+00:00",
                   last_seen="2026-08-01T00:00:00+00:00")
    live = Contact(**common, profile_url="https://goduke.com/staff/still-here/2",
                   last_seen="2026-12-01T00:00:00+00:00")
    _write_store(tmp_path, [gone, live])

    [person] = ContactStore(_settings(tmp_path)).load().leads.values()
    assert not person.departed


def test_listed_under_the_schools_other_domain_is_not_departed(tmp_path):
    person = Contact(name="Billy Gordy", school="Andrew College",
                     school_domain="andrewcollege.edu")
    colleagues = [
        Contact(name=f"Colleague {i}", school="Andrew College", school_domain="andrewcollege.edu")
        for i in range(5)
    ]
    store = _store(tmp_path, person, *colleagues)

    # The college's own directory no longer lists him; the athletics site does.
    store.reconcile({
        "andrewcollege.edu": {c.key for c in colleagues},
        "andrewfightingtigers.com": {person.key},
    })

    assert not person.departed
