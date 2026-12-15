"""Import the platform's current coach lists into the contact store.

The platform (Firestore ``colleges/{id}``) holds coach data the scraper never
produced: Ryan's December 2026 list, the Van Dril email fixes and the sport
label fixes. This merges it in, so the store starts from the same coaches the
app shows.

Input is a read-only export of every college: a JSON list of
``{id, school, state, landingPage, coaches: [...], departed: [...]}`` where the
coach objects carry the Firestore ``coachInfo`` fields (firstName, lastName,
position, emailAddress, phoneNumber, sportCode, profileUrl, sourceUrl, ...).

What it does, per college:

* Finds the school: a name the contact store already uses, then the school
  store by name + state, a unique name, the athletics host, and last the
  coaches' email domain. A college that matches nothing is still imported,
  under the platform's own name.
* Finds the person at that school: the store key (school + full name), else
  a unique first + last word match ("Dawn E. Brown" = "Dawn Brown").
* ``departed`` coaches first: a stored person still current is marked
  departed; one the store has never seen is added as departed.
* ``coaches`` next, merged like a fresh scrape: newer title / URLs win,
  sports and phones are joined, and the platform's email goes first in the
  list (earlier addresses are kept after it). A person the store had marked
  departed becomes current again. New people are tagged ``source =
  "platform-<date>"``; merged records keep their own source.

    python scripts/import_platform_coaches.py EXPORT.json            # report only
    python scripts/import_platform_coaches.py EXPORT.json --apply    # write, keeping a backup
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scrapbot import extract, importer, storage  # noqa: E402
from scrapbot.config import Settings  # noqa: E402
from scrapbot.models import Contact  # noqa: E402
from scrapbot.sources.coaches import normalize_person_name  # noqa: E402

SOURCE = f"platform-{date.today():%Y-%m}"

# Mail hosts that say nothing about which school a coach works at.
GENERIC_MAIL = {
    "gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "aol.com", "icloud.com",
    "comcast.net", "msn.com", "live.com", "me.com",
}


def host_of(value: str | None) -> str:
    """``https://www.GoDuke.com/x`` -> ``goduke.com``; a bare host passes through."""
    text = (value or "").strip().lower()
    if not text:
        return ""
    if "://" not in text:
        text = "http://" + text
    host = urlparse(text).hostname or ""
    return host[4:] if host.startswith("www.") else host


def mail_domain(email: str) -> str:
    domain = email.rpartition("@")[2].lower()
    return "" if domain in GENERIC_MAIL else domain


def clean(value) -> str:
    return str(value).strip() if value is not None else ""


def short_name(name: str) -> str:
    """First and last word only, so "Dawn E. Brown" and "Dawn Brown" meet."""
    words = "".join(ch for ch in name.lower() if ch.isalpha() or ch == " ").split()
    return f"{words[0]} {words[-1]}" if len(words) >= 2 else ""


class PersonIndex:
    """Find a stored person under a slightly different spelling of the name.

    Only first + last word at the same school, and only when exactly one
    stored person fits. Email is deliberately not used: a shared team inbox
    sits on many people's rows, and would merge different people.
    """

    def __init__(self, contacts) -> None:
        self.keys: dict[tuple[str, str], set[str]] = defaultdict(set)
        for contact in contacts:
            self.keys[(contact.school or "", short_name(contact.name))].add(contact.key)

    def find(self, contact: Contact) -> str | None:
        found = self.keys.get((contact.school or "", short_name(contact.name)), set())
        return next(iter(found)) if len(found) == 1 else None


class SchoolIndex:
    """Ways to find the school a platform college is stored under.

    ``find`` returns ``(school name, athletics host, how)``. The name is the
    one the contact store already uses for that school when there is one --
    it is part of every stored person's key -- else the school store's.
    """

    def __init__(self, schools, contacts) -> None:
        self.by_name_state: dict[tuple[str, str], object] = {}
        self.by_name: dict[str, list] = defaultdict(list)
        self.by_host: dict[str, object] = {}
        # School names already used in the contact store -> their usual host.
        hosts: dict[str, Counter] = defaultdict(Counter)
        for contact in contacts:
            if contact.school:
                hosts[contact.school][contact.school_domain.lower()] += 1
        self.contact_schools = {name: c.most_common(1)[0][0] for name, c in hosts.items()}
        self.people = {name: sum(c.values()) for name, c in hosts.items()}
        for school in schools:
            name = importer.normalize_name(school.school)
            self.by_name_state.setdefault((name, (school.state or "").lower()), school)
            self.by_name[name].append(school)
            for host in [school.athletics_domain, host_of(school.website), *getattr(school, "domain_aliases", [])]:
                if host:
                    self.by_host.setdefault(host_of(host), school)
        by_school_name = {s.school: s for s in schools}
        # Email domain -> school, from who the store already has at each school.
        votes: dict[str, Counter] = defaultdict(Counter)
        for contact in contacts:
            school = by_school_name.get(contact.school)
            if not school:
                continue
            for email in contact.emails:
                domain = mail_domain(email)
                if domain:
                    votes[domain][school.school] += 1
        self.by_mail: dict[str, object] = {}
        for domain, counter in votes.items():
            (top, n), *rest = counter.most_common(2) + [("", 0)]
            if n >= 3 and n >= 3 * rest[0][1]:
                self.by_mail[domain] = by_school_name[top]

    def find(self, college: dict) -> tuple[str, str, str]:
        exact = clean(college.get("school"))
        school, how = self._find_school(college)
        # A school can sit in the contacts under two names (an old import used
        # the platform's spelling); join the one holding more people.
        if exact in self.contact_schools and (
            school is None or self.people[exact] >= self.people.get(school.school, 0)
        ):
            return exact, self.contact_schools[exact], "name already in contacts"
        if school is None:
            return "", "", how
        # The contact store may know this school under its own spelling.
        name = school.school
        return name, self.contact_schools.get(name) or school.athletics_domain or host_of(school.website), how

    def _find_school(self, college: dict):
        name = importer.normalize_name(college.get("school", ""))
        state = clean(college.get("state")).lower()
        if (name, state) in self.by_name_state:
            return self.by_name_state[(name, state)], "name+state"
        if len(self.by_name.get(name, [])) == 1:
            return self.by_name[name][0], "name"
        host = host_of(college.get("landingPage"))
        if host and host in self.by_host:
            return self.by_host[host], "athletics host"
        domains = Counter(
            mail_domain(clean(c.get("emailAddress")))
            for c in college.get("coaches", [])
            if clean(c.get("emailAddress"))
        )
        for domain, _ in domains.most_common():
            if domain and domain in self.by_mail:
                return self.by_mail[domain], "email domain"
        return None, "unmatched"


def to_contact(coach: dict, school: str, school_domain: str) -> Contact | None:
    name = normalize_person_name(f"{clean(coach.get('firstName'))} {clean(coach.get('lastName'))}")
    if not name or not any(ch.isalpha() for ch in name):
        return None
    contact = Contact(
        name=name,
        school_domain=school_domain,
        school=school,
        title=clean(coach.get("position")) or None,
        sport=clean(coach.get("sportCode")) or None,
        department=clean(coach.get("department")) or None,
        profile_url=clean(coach.get("profileUrl")) or None,
        source_url=clean(coach.get("sourceUrl")) or clean(coach.get("landing page")) or None,
        is_coach=True,
        source=SOURCE,
    )
    email = clean(coach.get("emailAddress")).lower()
    if email and extract.EMAIL_RE.fullmatch(email):
        contact.emails.append(email)
    phone = extract.clean_phone(clean(coach.get("phoneNumber")))
    if phone:
        contact.phones.append(phone)
    return contact


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("export", type=Path, help="JSON export of the platform's colleges.")
    parser.add_argument("--apply", action="store_true", help="Write the store. Without it, report only.")
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--report", type=Path, help="Write unmatched-colleges.csv into this folder.")
    args = parser.parse_args()

    settings = Settings()
    if args.data_dir:
        settings.data_dir = args.data_dir

    colleges = json.loads(args.export.read_text(encoding="utf-8"))
    stats: Counter = Counter()
    unmatched: list[dict] = []

    with storage.StoreLock(settings):
        schools = list(storage.SchoolStore(settings).load().leads.values())
        store = storage.ContactStore(settings).load()
        before = len(store.leads)
        index = SchoolIndex(schools, store.leads.values())
        people = PersonIndex(store.leads.values())
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")

        for college in colleges:
            if not college.get("coaches") and not college.get("departed"):
                continue
            school_name, school_domain, how = index.find(college)
            stats[f"colleges matched by {how}"] += 1
            if not school_name:
                school_name = clean(college.get("school"))
                emails = [clean(c.get("emailAddress")) for c in college.get("coaches", [])]
                school_domain = host_of(college.get("landingPage")) or next(
                    (mail_domain(e) for e in emails if mail_domain(e)), ""
                ) or importer.normalize_name(school_name).replace(" ", "-")
                unmatched.append({
                    "id": college.get("id"), "school": school_name, "state": college.get("state"),
                    "coaches": len(college.get("coaches", [])), "imported_as_domain": school_domain,
                })

            # Who has left, first, so a current entry below wins over an old one.
            for coach in college.get("departed", []):
                contact = to_contact(coach, school_name, school_domain)
                if contact is None:
                    stats["skipped: no name"] += 1
                    continue
                key = contact.key if contact.key in store.leads else people.find(contact)
                existing = store.leads.get(key) if key else None
                if existing is None:
                    contact.departed = True
                    contact.departed_at = clean(coach.get("removedAt")) or now
                    store.leads[contact.key] = contact
                    stats["departed: added"] += 1
                elif existing.mark_departed(now):
                    stats["departed: marked"] += 1
                else:
                    stats["departed: already"] += 1

            for coach in college.get("coaches", []):
                contact = to_contact(coach, school_name, school_domain)
                if contact is None:
                    stats["skipped: no name"] += 1
                    continue
                key = contact.key if contact.key in store.leads else people.find(contact)
                existing = store.leads.get(key) if key else None
                if existing is None:
                    store.leads[contact.key] = contact
                    stats["coaches: new"] += 1
                    continue
                if key != contact.key:
                    # Keep the stored spelling, which is what the staff page shows.
                    contact.name = existing.name
                    stats["coaches: matched by first+last name"] += 1
                if existing.departed:
                    stats["coaches: current again"] += 1
                if contact.emails and contact.emails[0] not in existing.emails:
                    stats["coaches: email added"] += 1
                merged = existing.merge(contact)
                merged.source = existing.source  # keep where the record came from
                if contact.emails:
                    merged.emails = contact.emails + [e for e in merged.emails if e not in contact.emails]
                store.leads[key] = merged
                stats["coaches: merged"] += 1

        print(f"{len(colleges)} college(s) in {args.export}")
        for label in sorted(stats):
            print(f"  {label:<36} {stats[label]}")
        print(f"  {'contacts':<36} {before} -> {len(store.leads)}")

        if args.report:
            args.report.mkdir(parents=True, exist_ok=True)
            out = args.report / "unmatched-colleges.csv"
            with out.open("w", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(fh, fieldnames=["id", "school", "state", "coaches", "imported_as_domain"])
                writer.writeheader()
                writer.writerows(unmatched)
            print(f"  unmatched colleges -> {out}")

        if not args.apply:
            print("\nreport only - nothing written. Re-run with --apply to write.")
            return 0

        stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
        for path in (settings.contacts_path, settings.contacts_csv_path):
            if path.exists():
                shutil.copy2(path, path.with_name(f"{path.name}.before-platform-import-{stamp}"))
        store.save()
        print(f"\nwritten -> {settings.contacts_path} (backup: *.before-platform-import-{stamp})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
