#!/usr/bin/env python3
"""Build cmhyett.github.io and the CV PDF from the files in data/.

    python build.py              check the data, write the site to _build/site/
                                 and the CV to _build/cv/cv.tex, then run latexmk
    python build.py --no-pdf     skip latexmk (the site links to cv.pdf anyway)
    python build.py --check      only run the checks
    python build.py --today 2027-06-01   run the date checks as of another day

The build stops with a list of problems if any check fails. Nothing in _build/
is committed; GitHub Actions runs this script and deploys _build/site/.
"""

from __future__ import annotations

import argparse
import datetime as dt
import difflib
import html
import json
import re
import shutil
import subprocess
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

import jinja2
import markdown
import yaml
from pybtex.database import parse_file

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
TEMPLATES = ROOT / "templates"
CONTENT = ROOT / "content"
OUT = ROOT / "_build"
SITE = OUT / "site"
CVDIR = OUT / "cv"

MONTHS = ["jan", "feb", "mar", "apr", "may", "jun",
          "jul", "aug", "sep", "oct", "nov", "dec"]
MONTH_NAMES = ["January", "February", "March", "April", "May", "June", "July",
               "August", "September", "October", "November", "December"]
KNOWN_FLAGS = {"selected", "first-author"}
PENDING_WORDS = re.compile(r"\b(expected|to appear|in preparation|in press|forthcoming|submitted)\b", re.I)


# ---------------------------------------------------------------- dates

@dataclass(frozen=True, order=True)
class Date:
    """A YYYY, YYYY-MM or YYYY-MM-DD date. `present` sorts after everything."""
    year: int
    month: int = 0
    day: int = 0
    present: bool = False

    @classmethod
    def parse(cls, value, where: str, problems: list[str]) -> "Date | None":
        if value is None:
            return None
        if isinstance(value, dt.date):
            return cls(value.year, value.month, value.day)
        if isinstance(value, int):
            return cls(value)
        text = str(value).strip()
        if text.lower() == "present":
            return cls(9999, present=True)
        m = re.fullmatch(r"(\d{4})(?:-(\d{1,2}))?(?:-(\d{1,2}))?", text)
        if not m:
            problems.append(f"{where}: can't read the date {text!r} (use YYYY, YYYY-MM or YYYY-MM-DD)")
            return None
        y, mo, d = (int(g) if g else 0 for g in m.groups())
        try:
            dt.date(y, mo or 1, d or 1)
        except ValueError:
            problems.append(f"{where}: {text!r} is not a real date")
            return None
        return cls(y, mo, d)

    def first_day(self) -> dt.date:
        return dt.date(self.year, self.month or 1, self.day or 1)

    def last_day(self) -> dt.date:
        if self.day:
            return dt.date(self.year, self.month, self.day)
        if self.month:
            nxt = dt.date(self.year + (self.month == 12), self.month % 12 + 1, 1)
            return nxt - dt.timedelta(days=1)
        return dt.date(self.year, 12, 31)

    def short(self) -> str:
        if self.present:
            return "present"
        if self.month:
            return f"{MONTH_NAMES[self.month - 1][:3]} {self.year}"
        return str(self.year)

    def iso(self) -> str:
        if self.day:
            return f"{self.year:04d}-{self.month:02d}-{self.day:02d}"
        if self.month:
            return f"{self.year:04d}-{self.month:02d}"
        return f"{self.year:04d}"


def date_range(start: Date | None, end: Date | None) -> str:
    if start is None:
        return ""
    if end is None or end == start:
        return start.short()
    if not start.month and not end.month and not end.present:
        return f"{start.year}–{end.year}"
    return f"{start.short()} – {end.short()}"


# ---------------------------------------------------------------- names

def plain(text: str) -> str:
    """Lowercase, accents removed, letters only: for comparing names."""
    text = unicodedata.normalize("NFKD", text)
    return re.sub(r"[^a-z ]", "", "".join(c for c in text if not unicodedata.combining(c)).lower()).strip()


@dataclass
class Name:
    first: str
    last: str

    @property
    def full(self) -> str:
        return f"{self.first} {self.last}".strip()

    def is_me(self, me: "Name") -> bool:
        return plain(self.last) == plain(me.last) and plain(self.first)[:1] == plain(me.first)[:1]


def name_from_text(text: str) -> Name:
    text = " ".join(text.split())
    if "," in text:
        last, first = (p.strip() for p in text.split(",", 1))
        return Name(first, last)
    parts = text.split(" ")
    return Name(" ".join(parts[:-1]), parts[-1])


def latex_to_text(text: str) -> str:
    """Strip the few bits of LaTeX that appear in bib titles."""
    text = text.replace("--", "–").replace("\\&", "&")
    return re.sub(r"[{}]", "", text)


# ---------------------------------------------------------------- loading

@dataclass
class Publication:
    key: str
    kind: str
    title: str
    authors: list[Name]
    year: int
    month: int
    venue: str
    details: str
    doi: str = ""
    eprint: str = ""
    url: str = ""
    code: str = ""
    status: str = ""
    flags: set[str] = field(default_factory=set)
    old_permalinks: list[str] = field(default_factory=list)

    @property
    def date(self) -> Date:
        return Date(self.year, self.month)

    @property
    def links(self) -> list[tuple[str, str]]:
        out = []
        if self.doi:
            out.append(("DOI", f"https://doi.org/{self.doi}"))
        if self.eprint:
            out.append(("arXiv", f"https://arxiv.org/abs/{self.eprint}"))
        if self.url and not self.doi:
            out.append(("Link", self.url))
        if self.code:
            out.append(("Code", self.code))
        return out

    @property
    def main_link(self) -> str:
        return self.links[0][1] if self.links else ""

    @property
    def peer_reviewed(self) -> bool:
        return self.kind in {"article", "inproceedings"} and not self.status


def load_publications(problems: list[str]) -> list[Publication]:
    bib = parse_file(str(DATA / "publications.bib"), "bibtex")
    pubs = []
    for key, entry in bib.entries.items():
        where = f"publications.bib {key}"
        f = {k.lower(): v for k, v in entry.fields.items()}
        authors = [Name(" ".join(p.first_names + p.middle_names), " ".join(p.prelast_names + p.last_names))
                   for p in entry.persons.get("author", [])]
        for req in ("title", "year"):
            if req not in f:
                problems.append(f"{where}: missing {req}")
        if not authors:
            problems.append(f"{where}: missing author")
        month = 0
        if "month" in f:
            mtext = f["month"].strip().lower()[:3]
            if mtext.isdigit():
                month = int(mtext)
            elif mtext in MONTHS:
                month = MONTHS.index(mtext) + 1
            else:
                problems.append(f"{where}: can't read month {f['month']!r}")
        kind = entry.type.lower()
        eprint = f.get("eprint", "")
        if kind == "article":
            venue = f.get("journal", "")
            bits = [f.get("volume", "")]
            if f.get("number"):
                bits[0] += f"({f['number']})"
            if f.get("pages"):
                bits.append(f["pages"])
            details = ", ".join(b for b in bits if b)
        elif kind == "inproceedings":
            venue = f.get("booktitle", "")
            bits = []
            if f.get("number"):
                bits.append(f["number"])
            if f.get("pages"):
                bits.append(f"pp. {f['pages']}")
            details = ", ".join(bits)
        else:
            venue = f"arXiv:{eprint}" if eprint else f.get("howpublished", f.get("publisher", ""))
            details = ""
        flags = {k.strip().lower() for k in f.get("keywords", "").split(",") if k.strip()}
        for flag in flags - KNOWN_FLAGS:
            problems.append(f"{where}: unknown keyword {flag!r} (known: {', '.join(sorted(KNOWN_FLAGS))})")
        try:
            year = int(f.get("year", "0"))
        except ValueError:
            problems.append(f"{where}: can't read year {f.get('year')!r}")
            year = 0
        pubs.append(Publication(
            key=key, kind=kind, title=latex_to_text(f.get("title", "")), authors=authors,
            year=year, month=month, venue=latex_to_text(venue), details=latex_to_text(details),
            doi=f.get("doi", ""), eprint=eprint, url=f.get("url", ""), code=f.get("code", ""),
            status=f.get("status", "").lower(), flags=flags,
            old_permalinks=f.get("old_permalinks", "").split(),
        ))
    pubs.sort(key=lambda p: (p.year, p.month), reverse=True)
    return pubs


def load_yaml(name: str):
    with open(DATA / name, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


# ---------------------------------------------------------------- checks

def check_everything(profile, cv, talks, pubs, settings, today: dt.date) -> tuple[list[str], list[str]]:
    problems: list[str] = []
    notes: list[str] = []
    max_age = int(settings.get("present_max_age_days", 365))

    # Dates, ranges and stale "present" entries in cv.yml
    for section in ("education", "research", "positions", "awards", "service", "teaching"):
        for i, item in enumerate(cv.get(section) or []):
            label = item.get("title") or item.get("degree") or item.get("course") or f"item {i + 1}"
            where = f"cv.yml {section}: {label}"
            start = Date.parse(item.get("start"), where, problems)
            end = Date.parse(item.get("end"), where, problems)
            if start is None:
                problems.append(f"{where}: missing start")
                continue
            item["_start"], item["_end"] = start, end
            item["_range"] = item.get("dates") or date_range(start, end)
            if end and not end.present and end < start:
                problems.append(f"{where}: ends before it starts")
            if start.first_day() > today:
                problems.append(f"{where}: starts in the future ({start.iso()})")
            if end and not end.present and section != "education" and end.first_day() > today:
                problems.append(f"{where}: end date {end.iso()} is in the future; use `end: present` with `confirmed:`")
            if end and end.present:
                confirmed = Date.parse(item.get("confirmed"), where, problems)
                if confirmed is None:
                    problems.append(f"{where}: says present but has no `confirmed:` date")
                elif (today - confirmed.first_day()).days > max_age:
                    problems.append(f"{where}: says present, last confirmed {confirmed.iso()}; "
                                    "check it and update `confirmed:` or set an end date")
            if section == "education" and end and end.present:
                problems.append(f"{where}: a degree can't end 'present'; give the year it was or will be awarded")
            if section == "education" and end and end.last_day() < today and item.get("status"):
                problems.append(f"{where}: marked {item['status']!r} but {end.iso()} has passed")

    ids = [p.get("id") for p in cv.get("positions", [])]
    if profile.get("current_position") not in ids:
        problems.append(f"profile.yml: current_position {profile.get('current_position')!r} is not a position id in cv.yml")
    else:
        cur = next(p for p in cv["positions"] if p.get("id") == profile["current_position"])
        if not (cur.get("_end") and cur["_end"].present):
            problems.append(f"profile.yml: current_position {cur['id']!r} has ended in cv.yml")

    # "expected", "to appear" and the like next to a year that has passed
    def scan(text: str, where: str):
        if not isinstance(text, str):
            return
        for m in PENDING_WORDS.finditer(text):
            years = [int(y) for y in re.findall(r"\b(19\d\d|20\d\d)\b", text)]
            if years and max(years) < today.year:
                problems.append(f"{where}: says {m.group(0)!r} for {max(years)}, which has passed")
            elif not years:
                notes.append(f"{where}: says {m.group(0)!r} with no date")

    def walk(obj, where):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if not str(k).startswith("_"):
                    walk(v, f"{where}.{k}")
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                walk(v, f"{where}[{i}]")
        else:
            scan(obj, where)

    walk(profile, "profile.yml")
    walk(cv, "cv.yml")
    walk(talks, "talks.yml")

    # Publications: a link each, sensible status, dates not in the future
    keys_seen = set()
    for p in pubs:
        where = f"publications.bib {p.key}"
        if not (p.doi or p.eprint or p.url):
            problems.append(f"{where}: no doi, eprint or url, so the paper has no link")
        if p.year and Date(p.year, p.month).first_day() > today:
            problems.append(f"{where}: dated {Date(p.year, p.month).iso()}, which is in the future")
        if p.status and p.status not in {"preprint", "in-review", "to-appear"}:
            problems.append(f"{where}: unknown status {p.status!r}")
        if p.status == "to-appear" and p.year < today.year:
            problems.append(f"{where}: still 'to appear' from {p.year}")
        if p.kind == "inproceedings" and re.search(r"\bto appear\b", p.venue, re.I):
            problems.append(f"{where}: venue says 'to appear'")
        if p.eprint and not re.fullmatch(r"\d{4}\.\d{4,5}(v\d+)?", p.eprint):
            problems.append(f"{where}: eprint {p.eprint!r} doesn't look like an arXiv id")
        if p.month == 0:
            notes.append(f"{where}: no month, so it is shown and sorted by year only")
        scan(p.venue, where)
        keys_seen.add(p.key)

    # Talks
    talk_ids = set()
    for i, t in enumerate(talks):
        where = f"talks.yml {t.get('id') or i + 1}"
        if not t.get("id"):
            problems.append(f"{where}: missing id")
        elif t["id"] in talk_ids or t["id"] in keys_seen:
            problems.append(f"{where}: id used twice")
        talk_ids.add(t.get("id"))
        for req in ("title", "authors", "venue", "date"):
            if not t.get(req):
                problems.append(f"{where}: missing {req}")
        d = Date.parse(t.get("date"), where, problems)
        t["_date"] = d
        if d and d.first_day() > today and not t.get("upcoming"):
            problems.append(f"{where}: dated in the future; add `upcoming: true` if that's intended")

    # The same co-author spelled two ways
    spellings: dict[str, set[str]] = {}
    for p in pubs:
        for a in p.authors:
            spellings.setdefault(plain(a.last), set()).add(a.full)
    for t in talks:
        for a in t.get("authors") or []:
            n = name_from_text(a)
            spellings.setdefault(plain(n.last), set()).add(n.full)
    accepted = [{plain(s) for s in group} for group in settings.get("accepted_name_variants") or []]
    lasts = sorted(spellings)
    groups: list[set[str]] = []
    used = set()
    for i, a in enumerate(lasts):
        if a in used:
            continue
        group = set(spellings[a])
        for b in lasts[i + 1:]:
            if b not in used and difflib.SequenceMatcher(None, a, b).ratio() >= 0.85:
                group |= spellings[b]
                used.add(b)
        groups.append(group)
    for group in groups:
        by_initial: dict[str, set[str]] = {}
        for full in group:
            by_initial.setdefault(plain(full)[:1], set()).add(full)
        for variants in by_initial.values():
            if len(variants) < 2:
                continue
            shown = " / ".join(sorted(variants))
            if any({plain(v) for v in variants} <= acc for acc in accepted):
                notes.append(f"co-author spelled more than one way, accepted in checks.yml: {shown}")
            else:
                problems.append(f"co-author spelled more than one way: {shown} "
                                "(fix the spelling, or list them under accepted_name_variants in checks.yml)")

    return problems, notes


# ---------------------------------------------------------------- rendering helpers

LATEX_ESCAPES = {
    "\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$", "#": r"\#",
    "_": r"\_", "{": r"\{", "}": r"\}", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}",
}


def tex(value) -> str:
    text = "" if value is None else str(value)
    text = "".join(LATEX_ESCAPES.get(c, c) for c in text)
    return text.replace("–", "--").replace("—", "---")


def author_list(authors: list[Name], me: Name, fmt: str) -> str:
    """Comma-separated authors with mine emphasised, as HTML or LaTeX."""
    out = []
    for a in authors:
        if fmt == "html":
            s = html.escape(a.full)
            out.append(f"<strong>{s}</strong>" if a.is_me(me) else s)
        else:
            s = tex(a.full)
            out.append(rf"\textbf{{{s}}}" if a.is_me(me) else s)
    if len(out) > 2:
        return ", ".join(out[:-1]) + ", and " + out[-1]
    return " and ".join(out)


def talk_authors(t: dict) -> list[Name]:
    return [name_from_text(a) for a in t.get("authors", [])]


def json_ld(profile, cv, pubs) -> tuple[str, str]:
    me = profile["name"]
    current = next(p for p in cv["positions"] if p.get("id") == profile["current_position"])
    links = profile["links"]
    same_as = [f"https://github.com/{links['github']}"] if links.get("github") else []
    if links.get("google_scholar"):
        same_as.append(f"https://scholar.google.com/citations?user={links['google_scholar']}")
    if links.get("orcid"):
        same_as.append(f"https://orcid.org/{links['orcid']}")
    person = {
        "@context": "https://schema.org",
        "@type": "Person",
        "name": f"{me['first']} {me['last']}",
        "url": profile["site_url"],
        "jobTitle": current["title"],
        "worksFor": {"@type": "Organization", "name": current["organization"]},
        "description": " ".join(profile["description"].split()),
        "alumniOf": sorted({e["institution"] for e in cv.get("education", [])}),
        "address": {"@type": "PostalAddress", "addressLocality": profile.get("location", "")},
        "sameAs": same_as,
    }
    articles = []
    for p in pubs:
        art = {
            "@type": "ScholarlyArticle",
            "headline": p.title,
            "name": p.title,
            "author": [{"@type": "Person", "name": a.full} for a in p.authors],
            "datePublished": p.date.iso(),
            "url": p.main_link,
        }
        if p.venue and p.kind != "misc":
            art["isPartOf"] = {"@type": "Periodical" if p.kind == "article" else "PublicationEvent", "name": p.venue}
        if p.doi:
            art["identifier"] = {"@type": "PropertyValue", "propertyID": "DOI", "value": p.doi}
        articles.append(art)
    graph = {"@context": "https://schema.org", "@graph": articles}
    return (json.dumps(person, indent=2, ensure_ascii=False),
            json.dumps(graph, indent=2, ensure_ascii=False))


def read_page(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    meta, body = {}, text
    if text.startswith("---"):
        _, fm, body = text.split("---", 2)
        meta = yaml.safe_load(fm) or {}
    meta["html"] = markdown.markdown(body, extensions=["extra", "smarty"])
    meta["source"] = path.name
    return meta


def write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# ---------------------------------------------------------------- build

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="only run the checks")
    ap.add_argument("--no-pdf", action="store_true", help="don't run latexmk")
    ap.add_argument("--today", help="run the date checks as of this day (YYYY-MM-DD)")
    args = ap.parse_args(argv)
    today = dt.date.fromisoformat(args.today) if args.today else dt.date.today()

    problems: list[str] = []
    profile = load_yaml("profile.yml")
    cv = load_yaml("cv.yml")
    talks = load_yaml("talks.yml") or []
    settings = load_yaml("checks.yml") or {}
    pubs = load_publications(problems)
    more, notes = check_everything(profile, cv, talks, pubs, settings, today)
    problems += more

    for n in notes:
        print(f"note: {n}")
    if problems:
        print(f"\n{len(problems)} problem(s) in data/:", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return 1
    print(f"checks passed ({len(pubs)} publications, {len(talks)} talks)")
    if args.check:
        return 0

    me = Name(profile["name"]["first"], profile["name"]["last"])
    current = next(p for p in cv["positions"] if p.get("id") == profile["current_position"])
    talks.sort(key=lambda t: t["_date"], reverse=True)
    for t in talks:
        t["_authors"] = talk_authors(t)
        t["_mine"] = bool(t["_authors"]) and t["_authors"][0].is_me(me)
        t["_when"] = t["_date"].short() if t["_date"].month else str(t["_date"].year)
    person_ld, articles_ld = json_ld(profile, cv, pubs)
    pages = [read_page(p) for p in sorted(CONTENT.glob("*.md"))]
    pages.sort(key=lambda p: str(p.get("date", "")), reverse=True)

    common = dict(
        profile=profile, cv=cv, talks=talks, pubs=pubs, me=me, current=current,
        selected=[p for p in pubs if "selected" in p.flags],
        peer_reviewed=[p for p in pubs if p.peer_reviewed],
        preprints=[p for p in pubs if not p.peer_reviewed],
        my_talks=[t for t in talks if t["_mine"]],
        coauthored_talks=[t for t in talks if not t["_mine"]],
        pages=pages, person_ld=person_ld, articles_ld=articles_ld,
        built=today.isoformat(),
    )

    # Site
    if SITE.exists():
        shutil.rmtree(SITE)
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(TEMPLATES / "site"),
                             autoescape=jinja2.select_autoescape(["html", "xml"]),
                             trim_blocks=True, lstrip_blocks=True, undefined=jinja2.ChainableUndefined)
    env.filters["authors"] = lambda names: jinja2.utils.markupsafe.Markup(author_list(names, me, "html"))
    routes = {
        "index.html": "index.html",
        "cv/index.html": "cv.html",
        "publications/index.html": "publications.html",
        "talks/index.html": "talks.html",
        "teaching/index.html": "teaching.html",
        "portfolio/index.html": "portfolio.html",
        "qr/index.html": "qr.html",
        "404.html": "404.html",
        "sitemap.xml": "sitemap.xml",
        "robots.txt": "robots.txt",
    }
    for out, tpl in routes.items():
        write(SITE / out, env.get_template(tpl).render(**common, path="/" + out.removesuffix("index.html")))
    for page in pages:
        link = page["permalink"].strip("/")
        write(SITE / link / "index.html", env.get_template("page.html").render(**common, page=page, path=page["permalink"]))

    # Old AcademicPages URLs keep working as redirects
    redirect = env.get_template("redirect.html")
    redirects = {
        "/resume": "/cv/", "/about": "/cv/", "/about.html": "/cv/",
        "/talks/2019-08-01-112": "/teaching/", "/talks/2020-01-01-112": "/teaching/",
    }
    for p in pubs:
        for old in p.old_permalinks:
            redirects[old] = f"/publications/#{p.key}"
    for t in talks:
        for old in t.get("old_permalinks") or []:
            redirects[old] = f"/talks/#{t['id']}"
    for old, new in redirects.items():
        target = SITE / (old.strip("/") + ("" if old.endswith(".html") else ".html"))
        if target.exists():
            continue
        write(target, redirect.render(target=new))
    for folder in ("images",):
        shutil.copytree(ROOT / folder, SITE / folder)
    shutil.copytree(ROOT / "static", SITE, dirs_exist_ok=True)
    (SITE / ".nojekyll").touch()
    print(f"site written to {SITE.relative_to(ROOT)}/ ({len(redirects)} redirects)")

    # CV
    texenv = jinja2.Environment(
        loader=jinja2.FileSystemLoader(TEMPLATES / "cv"),
        block_start_string="((*", block_end_string="*))",
        variable_start_string="(((", variable_end_string=")))",
        comment_start_string="((=", comment_end_string="=))",
        trim_blocks=True, lstrip_blocks=True, autoescape=False, undefined=jinja2.ChainableUndefined)
    texenv.filters["tex"] = tex
    texenv.filters["authors"] = lambda names: author_list(names, me, "tex")
    CVDIR.mkdir(parents=True, exist_ok=True)
    write(CVDIR / "cv.tex", texenv.get_template("cv.tex").render(**common))
    print(f"CV source written to {(CVDIR / 'cv.tex').relative_to(ROOT)}")
    if args.no_pdf:
        return 0
    if not shutil.which("latexmk"):
        print("latexmk not found; install TeX Live or run with --no-pdf", file=sys.stderr)
        return 1
    run = subprocess.run(["latexmk", "-pdf", "-interaction=nonstopmode", "-halt-on-error", "cv.tex"],
                         cwd=CVDIR, capture_output=True, text=True)
    if run.returncode != 0:
        print(run.stdout[-4000:], file=sys.stderr)
        print("latexmk failed; see _build/cv/cv.log", file=sys.stderr)
        return 1
    shutil.copy(CVDIR / "cv.pdf", SITE / "cv.pdf")
    print("CV PDF written to _build/site/cv.pdf")
    return 0


if __name__ == "__main__":
    sys.exit(main())
