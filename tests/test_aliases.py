"""A coach host the athletics directory never listed still finds its division.

The join from a contact to its school is by hostname, and the two sides
disagree often: 20 hosts and 840 people in the live store were scraped from an
athletics site the NCAA/NAIA/NJCAA directory does not name, so they exported a
blank division while their school sat in the store with one on it.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import io

import pytest
from fastapi.testclient import TestClient

from scrapbot import aliases, cli, storage
from scrapbot.config import Settings
from scrapbot.models import Contact, School
from scrapbot.net import Page
from scrapbot.web.app import create_app


GEORGE_FOX = School(
    school="George Fox University",
    division="DIII",
    association="NCAA",
    ncaa_org_id=248,
    athletics_domain="gfubruins.com",
    website="https://www.georgefox.edu/",
)


def test_hosts_covers_every_spelling_of_the_same_school():
    school = School(
        school="Gustavus Adolphus College",
        athletics_domain="gustavus.edu",
        website="https://www.gustavus.edu/",
        domain_aliases=["gogusties.com"],
    )
    # The campus domain appears as both fields; it must not appear twice.
    assert school.hosts == ["gustavus.edu", "gogusties.com"]


def test_hosts_survives_a_school_with_no_web_presence():
    assert School(school="Somewhere College").hosts == []


def test_moving_the_athletics_site_demotes_the_old_host_instead_of_dropping_it():
    """The refresh that records a move must not orphan everyone already stored."""
    moved = School.from_dict({**GEORGE_FOX.to_dict(), "athletics_domain": "athletics.georgefox.edu"})
    merged = GEORGE_FOX.merge(moved)

    assert merged.athletics_domain == "athletics.georgefox.edu"
    assert "gfubruins.com" in merged.domain_aliases
    # The live host is never also listed as an alias of itself.
    assert "athletics.georgefox.edu" not in merged.domain_aliases


def test_merge_unions_aliases_without_repeating_them():
    a = School.from_dict({**GEORGE_FOX.to_dict(), "domain_aliases": ["one.com"]})
    b = School.from_dict({**GEORGE_FOX.to_dict(), "domain_aliases": ["one.com", "two.com"]})
    assert a.merge(b).domain_aliases == ["one.com", "two.com"]


def test_aliases_stay_out_of_the_origin_schema():
    """``domain_aliases`` is ours; the origin database must never see it."""
    school = School.from_dict({**GEORGE_FOX.to_dict(), "domain_aliases": ["x.com"]})
    assert "domain_aliases" not in school.to_origin_dict()
    assert "domain_aliases" not in school.to_row()


def test_orphan_hosts_counts_the_people_the_join_is_losing():
    schools = [GEORGE_FOX]
    contacts = [
        Contact(name="A", school_domain="athletics.georgefox.edu"),
        Contact(name="B", school_domain="athletics.georgefox.edu"),
        Contact(name="C", school_domain="gfubruins.com"),  # already claimed
        Contact(name="D", school_domain="georgefox.edu"),  # claimed via website
    ]
    assert aliases.orphan_hosts(schools, contacts) == {"athletics.georgefox.edu": 2}


# --- resolving ------------------------------------------------------------

class FakeFetcher:
    """Serves canned pages, so the resolver is tested without the network."""

    def __init__(self, pages: dict[str, Page], settings: Settings) -> None:
        self.pages = pages
        self.settings = settings

    async def get(self, url: str) -> Page:
        return self.pages.get(url, Page(url=url, status=404, html=""))


def page(url: str, html: str, status: int = 200) -> Page:
    return Page(url=url, status=status, html=html)


@pytest.fixture
def settings(tmp_path):
    s = Settings()
    s.data_dir = tmp_path
    s.concurrency = 2
    return s


def test_a_link_back_to_the_campus_domain_claims_the_host(settings):
    """``cruathletics.com`` links to ``umhb.edu``, and that is the whole proof."""
    fetcher = FakeFetcher(
        {
            "https://athletics.georgefox.edu/": page(
                "https://athletics.georgefox.edu/",
                '<a href="https://www.georgefox.edu/admissions">Admissions</a>',
            )
        },
        settings,
    )
    result = asyncio.run(aliases.resolve(fetcher, [GEORGE_FOX], ["athletics.georgefox.edu"]))

    claim = result.adopted["athletics.georgefox.edu"]
    assert claim.school.school == "George Fox University"
    assert claim.via == "link georgefox.edu"
    assert not result.ambiguous and not result.unresolved


def test_a_redirect_outranks_a_link_so_a_shared_footer_is_not_a_tie(settings):
    """Two schools mentioned, one redirected to — that is not ambiguous."""
    other = School(school="Mid-South Community College", athletics_domain="midsouthcc.edu")
    fetcher = FakeFetcher(
        {
            "https://gfubruins.com/": page(
                "https://www.georgefox.edu/",  # the final URL after redirects
                '<a href="https://midsouthcc.edu/">Conference partner</a>',
            )
        },
        settings,
    )
    result = asyncio.run(aliases.resolve(fetcher, [GEORGE_FOX, other], ["gfubruins.com"]))

    assert result.adopted["gfubruins.com"].school.school == "George Fox University"
    assert result.adopted["gfubruins.com"].via == "redirect georgefox.edu"


def test_two_equally_good_claims_are_reported_not_guessed(settings):
    """The store holds Brewton-Parker twice; picking one at random is worse."""
    a = School(school="Brewton-Parker College", athletics_domain="bpc.edu")
    b = School(school="Brewton-Parker Christian University", athletics_domain="bpcu.edu")
    fetcher = FakeFetcher(
        {
            "https://bpcuathletics.com/": page(
                "https://bpcuathletics.com/",
                '<a href="https://bpc.edu/">a</a><a href="https://bpcu.edu/">b</a>',
            )
        },
        settings,
    )
    result = asyncio.run(aliases.resolve(fetcher, [a, b], ["bpcuathletics.com"]))

    assert "bpcuathletics.com" not in result.adopted
    assert len(result.ambiguous["bpcuathletics.com"]) == 2


def test_a_blocked_host_is_unreadable_not_unowned(settings):
    """PrestoSports answers 403 to everything; filing that as 'no owner' would
    make a later re-run look like it found nothing new."""
    blocked = page("https://canyons.prestosports.com/", "", status=403)
    fetcher = FakeFetcher(
        {
            "https://canyons.prestosports.com/": blocked,
            "http://canyons.prestosports.com/": blocked,
        },
        settings,
    )
    result = asyncio.run(aliases.resolve(fetcher, [GEORGE_FOX], ["canyons.prestosports.com"]))

    assert "canyons.prestosports.com" in result.unreachable
    assert not result.unresolved


def test_a_site_naming_nobody_we_hold_is_left_alone(settings):
    fetcher = FakeFetcher(
        {
            "https://mystery.com/": page(
                "https://mystery.com/", '<a href="https://facebook.com/x">fb</a>'
            )
        },
        settings,
    )
    result = asyncio.run(aliases.resolve(fetcher, [GEORGE_FOX], ["mystery.com"]))
    assert result.unresolved == ["mystery.com"]


def test_apply_adds_the_alias_to_the_right_school():
    school = School.from_dict(GEORGE_FOX.to_dict())
    resolution = aliases.Resolution(
        adopted={
            "athletics.georgefox.edu": aliases.Claim(
                school=school, strength=aliases.WEAK, via="link georgefox.edu"
            )
        }
    )
    changed = aliases.apply(resolution, [school])

    assert [s.school for s in changed] == ["George Fox University"]
    assert "athletics.georgefox.edu" in changed[0].hosts


def test_apply_ignores_a_host_the_school_already_knows():
    school = School.from_dict(GEORGE_FOX.to_dict())
    resolution = aliases.Resolution(
        adopted={
            "gfubruins.com": aliases.Claim(school=school, strength=aliases.STRONG, via="redirect")
        }
    )
    assert aliases.apply(resolution, [school]) == []


# --- two schools claiming one host ----------------------------------------

HOLY_CROSS_MA = School(school="College of the Holy Cross", division="DI",
                       state="Massachusetts", athletics_domain="goholycross.com")
HOLY_CROSS_IN = School(school="Holy Cross College", division="NAIA",
                       state="Indiana", athletics_domain="goholycross.com")


def test_a_contested_host_exports_blank_rather_than_a_coin_toss():
    """135 people held a confidently wrong tier, decided by sort order."""
    schools = [HOLY_CROSS_MA, HOLY_CROSS_IN]
    assert "goholycross.com" in aliases.contested_hosts(schools)
    assert aliases.division_by_host(schools) == {}


def test_two_records_that_agree_are_not_contested():
    """Duplicate records are a de-duplication problem, not a division one."""
    a = School(school="Cottey College", division="NAIA", athletics_domain="cottey.edu")
    b = School(school="Cottey College", division="NAIA", website="https://cottey.edu/",
               ncaa_org_id=9001)
    assert aliases.contested_hosts([a, b]) == {}
    assert aliases.division_by_host([a, b]) == {"cottey.edu": "NAIA"}


def test_one_college_in_two_associations_gets_both_divisions():
    """Cottey really is in the NAIA and the NJCAA lists — that is not a clash."""
    a = School(school="Cottey College", division="NAIA", association="NAIA",
               athletics_domain="cottey.edu")
    b = School(school="Cottey College", division="NJCAA", association="NJCAA",
               athletics_domain="cottey.edu")
    assert aliases.contested_hosts([a, b]) == {}
    assert aliases.division_by_host([a, b]) == {"cottey.edu": "NAIA; NJCAA"}


def test_punctuation_does_not_split_one_college_into_two():
    a = School(school="Texas A&M University-Texarkana", division="DII",
               athletics_domain="tamut.edu")
    b = School(school="Texas A&M University - Texarkana", division="NAIA",
               athletics_domain="tamut.edu")
    assert aliases.division_by_host([a, b]) == {"tamut.edu": "DII; NAIA"}


def test_a_host_two_different_colleges_claim_is_never_evidence():
    """Midway (Kentucky) holds Midland's site (Nebraska) — both NAIA, so a
    division check waves it through, yet it names the wrong school."""
    midway = School(school="Midway University", division="NAIA", state="Kentucky",
                    athletics_domain="midlandathletics.com", website="https://midway.edu/")
    midland = School(school="Midland University", division="NAIA", state="Nebraska",
                     athletics_domain="midlandathletics.com")

    index = aliases.host_index([midway, midland])
    assert "midlandathletics.com" not in index
    # Each college's own campus domain still identifies it.
    assert index["midway.edu"].school == "Midway University"


def test_settling_a_contest_takes_the_host_off_the_loser(settings):
    """Adopting alone would leave it contested, so the join would stay silent."""
    schools = [
        School.from_dict(HOLY_CROSS_MA.to_dict()),
        School.from_dict(HOLY_CROSS_IN.to_dict()),
    ]
    # A third school is the one the site actually points at.
    fetcher = FakeFetcher(
        {"https://goholycross.com/": page("https://goholycross.com/",
                                         '<a href="https://holycross.edu/">home</a>')},
        settings,
    )
    schools[0].website = "https://holycross.edu/"
    result = asyncio.run(aliases.resolve(fetcher, schools, ["goholycross.com"]))
    aliases.apply(result, schools)

    assert "goholycross.com" in schools[0].hosts
    assert "goholycross.com" not in schools[1].hosts
    assert aliases.division_by_host(schools)["goholycross.com"] == "DI"


def test_a_tie_whose_claimants_agree_on_division_is_settled(settings):
    """Brewton-Parker is stored twice, both NAIA in Georgia."""
    a = School(school="Brewton-Parker College", division="NAIA",
               athletics_domain="bpcathletics.com")
    b = School(school="Brewton-Parker Christian University", division="NAIA",
               athletics_domain="bpc.edu")
    fetcher = FakeFetcher(
        {"https://bpcuathletics.com/": page(
            "https://bpcuathletics.com/",
            '<a href="https://bpcathletics.com/">a</a><a href="https://bpc.edu/">b</a>')},
        settings,
    )
    result = asyncio.run(aliases.resolve(fetcher, [a, b], ["bpcuathletics.com"]))

    assert result.adopted["bpcuathletics.com"].school.division == "NAIA"
    assert not result.ambiguous


def test_a_tie_whose_claimants_disagree_is_still_refused(settings):
    a = School(school="One College", division="NAIA", athletics_domain="one.edu")
    b = School(school="Two College", division="NJCAA", athletics_domain="two.edu")
    fetcher = FakeFetcher(
        {"https://mystery.com/": page(
            "https://mystery.com/",
            '<a href="https://one.edu/">a</a><a href="https://two.edu/">b</a>')},
        settings,
    )
    result = asyncio.run(aliases.resolve(fetcher, [a, b], ["mystery.com"]))
    assert "mystery.com" not in result.adopted
    assert len(result.ambiguous["mystery.com"]) == 2


# --- asking from the other end --------------------------------------------

def test_the_reverse_pass_catches_a_site_that_never_names_itself(settings):
    """fnusports.com does not link to fnu.edu, but fnu.edu links to it."""
    fnu = School(school="Florida National University", division="NAIA",
                 athletics_domain="fnu.edu")
    fetcher = FakeFetcher(
        {"https://fnu.edu/": page("https://fnu.edu/",
                                  '<a href="https://fnusports.com/">Athletics</a>')},
        settings,
    )
    # Read from the orphan's own side it is hopeless: nothing to go on.
    forward = asyncio.run(aliases.resolve(fetcher, [fnu], ["fnusports.com"]))
    assert "fnusports.com" not in forward.adopted

    back = asyncio.run(aliases.resolve_reverse(fetcher, [fnu], ["fnusports.com"]))
    assert back.adopted["fnusports.com"].school.school == "Florida National University"


def test_only_schools_missing_their_coaches_are_worth_asking():
    """A school whose staff are already stored is not the missing owner."""
    has = School(school="Has Coaches", athletics_domain="has.edu")
    lacks = School(school="Lacks Coaches", athletics_domain="lacks.edu")
    contacts = [Contact(name="A", school_domain="has.edu")]

    result = aliases.schools_without_contacts([has, lacks], contacts)
    assert [s.school for s in result] == ["Lacks Coaches"]


# --- the export the whole thing exists for --------------------------------

def test_an_aliased_host_exports_its_division(tmp_path):
    settings = Settings()
    settings.data_dir = tmp_path

    contacts = storage.ContactStore(settings)
    contacts.upsert(
        Contact(name="Aiyana Henderson", school_domain="athletics.georgefox.edu",
                school="George Fox University", title="Assistant Coach", is_coach=True)
    )
    contacts.save()

    schools = storage.SchoolStore(settings)
    schools.upsert(School.from_dict(GEORGE_FOX.to_dict()))
    schools.save()

    client = TestClient(create_app(settings))

    # Before the alias: the school is right there, with a division, and the
    # contact still exports blank. That is the bug in one assertion.
    assert client.get("/api/contacts").json()["contacts"][0]["division"] is None

    aliased = School.from_dict(
        {**GEORGE_FOX.to_dict(), "domain_aliases": ["athletics.georgefox.edu"]}
    )
    store = storage.SchoolStore(settings).load()
    store.upsert(aliased)
    store.save()

    client = TestClient(create_app(settings))
    body = client.get("/api/contacts").json()
    assert body["contacts"][0]["division"] == "DIII"

    # ...and the filter and the download agree with the table.
    assert client.get("/api/contacts?division=DIII").json()["total"] == 1
    csv_body = client.get("/api/export.csv?dataset=contacts&division=DIII").text
    row = next(csv.DictReader(io.StringIO(csv_body)))
    assert row["division"] == "DIII"


# --- the other export, which had no division column at all ----------------

def _stores(tmp_path) -> Settings:
    settings = Settings()
    settings.data_dir = tmp_path

    contacts = storage.ContactStore(settings)
    contacts.upsert(Contact(name="Aiyana Henderson", school_domain="athletics.georgefox.edu",
                            school="George Fox University", is_coach=True))
    contacts.upsert(Contact(name="Someone Else", school_domain="unknown.edu", school="Nowhere"))
    contacts.save()

    schools = storage.SchoolStore(settings)
    schools.upsert(School.from_dict(
        {**GEORGE_FOX.to_dict(), "domain_aliases": ["athletics.georgefox.edu"]}
    ))
    schools.save()
    return settings


def _export(tmp_path, settings, **flags):
    out = tmp_path / "out.csv"
    args = argparse.Namespace(
        **{
            "out": out, "has_email": False, "has_phone": False, "sport": None,
            "coaches_only": False, "direct_email": False, "search": None,
            "include_departed": False, "departed_only": False, "division": None,
            **flags,
        }
    )
    cli._export_contacts(args, settings)
    return list(csv.DictReader(io.StringIO(out.read_text(encoding="utf-8-sig"))))


def test_cli_export_carries_the_division_like_the_dashboard_does(tmp_path):
    """The two exports disagreed: the dashboard had the column, this had none."""
    settings = _stores(tmp_path)
    rows = _export(tmp_path, settings)

    assert "division" in rows[0]
    by_name = {r["name"]: r["division"] for r in rows}
    assert by_name["Aiyana Henderson"] == "DIII"
    # A contact whose school we do not hold still exports, just without one.
    assert by_name["Someone Else"] == ""


def test_cli_export_division_filter_is_no_longer_ignored(tmp_path):
    """``--division`` is advertised on this command; it used to do nothing."""
    settings = _stores(tmp_path)
    rows = _export(tmp_path, settings, division=["DIII"])
    assert [r["name"] for r in rows] == ["Aiyana Henderson"]


def test_cli_export_division_filter_accepts_loose_spelling(tmp_path):
    settings = _stores(tmp_path)
    assert len(_export(tmp_path, settings, division=["d3"])) == 1
    assert len(_export(tmp_path, settings, division=["DI"])) == 0


# --- the store's own CSV, which never had the column at all ---------------

def _contacts_csv(settings) -> list[dict]:
    text = settings.contacts_csv_path.read_text(encoding="utf-8-sig")
    return list(csv.DictReader(io.StringIO(text)))


def test_the_stored_contacts_csv_carries_the_division(tmp_path):
    """Opening data/contacts.csv directly is a real workflow, and that file
    had no division column at all — only the two exporters did."""
    settings = _stores(tmp_path)
    storage.ContactStore(settings).load().save()

    rows = {r["name"]: r["division"] for r in _contacts_csv(settings)}
    assert rows["Aiyana Henderson"] == "DIII"
    assert rows["Someone Else"] == ""


def test_the_division_is_joined_at_write_time_not_frozen_onto_the_person(tmp_path):
    """A school moving up must not leave its coaches holding last season."""
    settings = _stores(tmp_path)
    storage.ContactStore(settings).load().save()
    assert {r["division"] for r in _contacts_csv(settings)} == {"DIII", ""}

    promoted = School.from_dict(
        {**GEORGE_FOX.to_dict(), "division": "DII",
         "domain_aliases": ["athletics.georgefox.edu"]}
    )
    schools = storage.SchoolStore(settings).load()
    schools.leads[promoted.key] = promoted  # replace, not merge: a move, not a find
    schools.save()

    # Nothing rewrote the people, yet the next write of the same store is right.
    storage.ContactStore(settings).load().save()
    rows = {r["name"]: r["division"] for r in _contacts_csv(settings)}
    assert rows["Aiyana Henderson"] == "DII"


def test_the_person_store_itself_stays_free_of_the_joined_column(tmp_path):
    """contacts.json holds what was scraped; a joined value there could rot."""
    settings = _stores(tmp_path)
    store = storage.ContactStore(settings).load()
    store.save()

    person = next(iter(store.leads.values()))
    assert "division" not in person.to_dict()
    assert "division" not in settings.contacts_path.read_text(encoding="utf-8")


def test_a_missing_school_store_costs_the_column_not_the_write(tmp_path):
    settings = _stores(tmp_path)
    settings.schools_path.unlink()

    storage.ContactStore(settings).load().save()
    rows = _contacts_csv(settings)
    assert len(rows) == 2
    assert {r["division"] for r in rows} == {""}


def test_no_exporter_emits_the_division_column_twice(tmp_path):
    """Both exporters used to append it by hand; now it is in the schema."""
    from scrapbot.models import CONTACT_CSV_COLUMNS

    assert CONTACT_CSV_COLUMNS.count("division") == 1

    settings = _stores(tmp_path)
    storage.ContactStore(settings).load().save()
    header = settings.contacts_csv_path.read_text(encoding="utf-8-sig").splitlines()[0]
    assert header.split(",").count("division") == 1

    client = TestClient(create_app(settings))
    assert client.get("/api/contacts").json()["columns"].count("division") == 1
    body = client.get("/api/export.csv?dataset=contacts").text
    assert body.splitlines()[0].split(",").count("division") == 1

    rows = _export(tmp_path, settings)
    assert list(rows[0]).count("division") == 1

