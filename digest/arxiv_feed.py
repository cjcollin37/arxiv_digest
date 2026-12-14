"""Fetch today's arXiv announcements from the official RSS feeds."""
from __future__ import annotations

import logging
import re
import time
import unicodedata
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from email.utils import parsedate_to_datetime

import requests

from .texclean import clean_tex

log = logging.getLogger(__name__)

RSS_URL = "https://rss.arxiv.org/rss/{category}"


@dataclass
class Paper:
    id: str
    title_raw: str
    authors: list[str]
    abstract_raw: str
    categories: list[str]
    announce_type: str
    published: datetime | None = None
    listed_in: set[str] = field(default_factory=set)
    score: int = 0
    reason: str = ""
    watched: list[str] = field(default_factory=list)
    priority: bool = False          # main subject is an always-feature topic
    quiet_pick: bool = False        # below the bar, read in full because few papers cleared it
    # Notes from reading the paper (full text, or abstract when that's all there is)
    summary: str = ""
    key_results: list[str] = field(default_factory=list)
    methods: str = ""
    caveats: list[str] = field(default_factory=list)
    why: str = ""
    hook: str = ""
    fulltext_source: str = ""       # "arXiv HTML", "PDF", "abstract", or "" if not read

    @property
    def title(self) -> str:
        return clean_tex(self.title_raw)

    @property
    def abstract(self) -> str:
        return clean_tex(self.abstract_raw)

    @property
    def abs_url(self) -> str:
        return f"https://arxiv.org/abs/{self.id}"

    @property
    def pdf_url(self) -> str:
        return f"https://arxiv.org/pdf/{self.id}"

    @property
    def primary_category(self) -> str:
        return self.categories[0] if self.categories else ""

    def short_authors(self, n: int = 3) -> str:
        if len(self.authors) <= n:
            return ", ".join(self.authors)
        return ", ".join(self.authors[:n]) + " et al."


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


_paren_re = re.compile(r"\s*\([^()]*\)")


def _split_authors(creators: str) -> list[str]:
    """Author names, without the affiliations some submitters add in parentheses:
    "A. Smith (MIT), B. Jones (1 and 2) ((1) Caltech, (2) JPL)" -> ["A. Smith", "B. Jones"]."""
    s, prev = creators.strip(), None
    while s != prev:                     # innermost parentheses first, so nesting works
        prev, s = s, _paren_re.sub("", s)
    parts = re.split(r",\s*|\s+and\s+", s)
    return [n for n in (p.split("(")[0].strip() for p in parts) if n]


def parse_feed(xml_text: str, listed_in: str) -> list[Paper]:
    """Parse an arXiv RSS 2.0 feed. Namespace-agnostic, so small format changes don't break it."""
    root = ET.fromstring(xml_text)
    papers = []
    for item in root.iter():
        if _local(item.tag) != "item":
            continue
        fields: dict[str, str] = {}
        cats: list[str] = []
        for child in item:
            name = _local(child.tag)
            text = (child.text or "").strip()
            if name == "category":
                cats.append(text)
            else:
                fields[name] = text

        desc = fields.get("description", "")
        m = re.search(r"arxiv\.org/abs/([^\s?#]+)", fields.get("link", "")) \
            or re.search(r"arXiv:(\S+)", desc)
        if not m:
            continue
        arxiv_id = re.sub(r"v\d+$", "", m.group(1))

        announce = fields.get("announce_type") or ""
        if not announce:
            m2 = re.search(r"Announce Type:\s*(\S+)", desc)
            announce = m2.group(1) if m2 else "new"

        abstract = desc.split("Abstract:", 1)[1] if "Abstract:" in desc else desc
        published = None
        if fields.get("pubDate"):
            try:
                published = parsedate_to_datetime(fields["pubDate"])
            except (TypeError, ValueError):
                pass

        papers.append(Paper(
            id=arxiv_id,
            title_raw=re.sub(r"\s+", " ", fields.get("title", "")).strip(),
            authors=_split_authors(fields.get("creator", "")),
            abstract_raw=re.sub(r"\s+", " ", abstract).strip(),
            categories=cats,
            announce_type=announce.lower(),
            published=published,
            listed_in={listed_in},
        ))
    return papers


def _get(url: str, contact: str, tries: int = 4) -> str:
    headers = {"User-Agent": f"personal-arxiv-digest/1.0 (mailto:{contact})"}
    for attempt in range(tries):
        try:
            r = requests.get(url, headers=headers, timeout=60)
            if r.status_code == 200:
                return r.text
            log.warning("GET %s -> HTTP %s", url, r.status_code)
        except requests.RequestException as e:
            log.warning("GET %s failed: %s", url, e)
        time.sleep(10 * (attempt + 1))
    raise RuntimeError(f"Could not fetch {url} after {tries} tries")


def fetch_papers(categories: list[str], contact: str, include_cross: bool,
                 include_replacements: bool) -> tuple[list[Paper], date | None]:
    """Return de-duplicated papers from today's listings and the announcement date."""
    allowed = {"new"}
    if include_cross:
        allowed.add("cross")
    if include_replacements:
        allowed |= {"replace", "replace-cross"}

    by_id: dict[str, Paper] = {}
    dates: Counter = Counter()
    for i, cat in enumerate(categories):
        if i:
            time.sleep(3)  # be polite to arXiv
        papers = parse_feed(_get(RSS_URL.format(category=cat), contact), cat)
        log.info("%s: %d items in feed", cat, len(papers))
        for p in papers:
            if p.published:
                dates[p.published.date()] += 1
            if p.announce_type not in allowed:
                continue
            if p.id in by_id:
                by_id[p.id].listed_in |= p.listed_in
            else:
                by_id[p.id] = p

    announce_date = dates.most_common(1)[0][0] if dates else None
    return list(by_id.values()), announce_date


# --------------------------------------------------------------------------
# Watched authors
# --------------------------------------------------------------------------

def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^a-z\s.\-]", "", s.lower()).strip()


def _name_key(name: str) -> tuple[str, str]:
    toks = [t for t in re.split(r"[\s.]+", _norm(name)) if t]
    if not toks:
        return ("", "")
    return (toks[-1], toks[0][0])


def mark_watched(papers: list[Paper], watch: list[str]) -> None:
    keys = {_name_key(w): w for w in watch}
    for p in papers:
        for a in p.authors:
            k = _name_key(a)
            if k in keys and keys[k] not in p.watched:
                p.watched.append(keys[k])
