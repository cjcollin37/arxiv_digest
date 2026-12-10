"""Fetch a paper's full text: arXiv's HTML version when it exists, otherwise the PDF.

The text is cleaned for reading by Claude: references, acknowledgments, footnotes and
page furniture are dropped, math is kept as LaTeX, figure and table captions are kept
(tables compactly, since they often hold the key numbers). Papers longer than
`max_chars` keep their opening sections and their conclusions.
"""
from __future__ import annotations

import io
import logging
import re
import threading
import time
from dataclasses import dataclass

import requests

log = logging.getLogger(__name__)

HTML_URL = "https://arxiv.org/html/{id}"
PDF_URL = "https://arxiv.org/pdf/{id}"
POLITE_S = 3.0              # arXiv asks automated clients to space out requests
MAX_PDF_BYTES = 40_000_000
MAX_PDF_PAGES = 60
OMITTED = "\n\n[... part of the paper omitted for length ...]\n\n"

_ack_re = re.compile(r"acknowledg", re.I)
_end_re = re.compile(r"conclu|summary|discussion", re.I)
_lock = threading.Lock()
_last_request = 0.0


@dataclass
class FullText:
    text: str
    source: str        # "arXiv HTML" or "PDF"
    chars: int         # length before trimming to max_chars


@dataclass
class _Block:
    title: str
    body: str
    appendix: bool = False

    def render(self) -> str:
        return f"## {self.title}\n{self.body}".strip() if self.title else self.body.strip()


# --------------------------------------------------------------------------
# Fetching
# --------------------------------------------------------------------------

def _get(url: str, contact: str, tries: int = 3) -> requests.Response | None:
    """GET with arXiv-friendly spacing. Returns None on 404 or repeated failure."""
    global _last_request
    agent = "personal-arxiv-digest/1.0" + (f" (mailto:{contact})" if contact else "")
    for attempt in range(tries):
        with _lock:
            wait = _last_request + POLITE_S - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            _last_request = time.monotonic()
        try:
            r = requests.get(url, headers={"User-Agent": agent}, timeout=90)
        except requests.RequestException as e:
            log.warning("GET %s failed: %s", url, e)
        else:
            if r.status_code == 200:
                return r
            if r.status_code == 404:
                return None
            log.warning("GET %s -> HTTP %s", url, r.status_code)
        time.sleep(10 * (attempt + 1))
    return None


def fetch(paper_id: str, contact: str = "", max_chars: int = 100_000) -> FullText | None:
    """Full text of one paper, or None if neither the HTML nor the PDF could be read."""
    r = _get(HTML_URL.format(id=paper_id), contact)
    if r is not None and "ltx_document" in r.text:
        try:
            blocks = html_blocks(r.text)
            if sum(len(b.body) for b in blocks) > 2000:
                text, total = assemble(blocks, max_chars)
                return FullText(text, "arXiv HTML", total)
        except Exception as e:  # malformed HTML: fall back to the PDF
            log.warning("%s: could not parse arXiv HTML (%s); trying the PDF", paper_id, e)

    r = _get(PDF_URL.format(id=paper_id), contact)
    if r is None or not r.content.startswith(b"%PDF"):
        log.warning("%s: no full text available", paper_id)
        return None
    if len(r.content) > MAX_PDF_BYTES:
        log.warning("%s: PDF too large (%.0f MB)", paper_id, len(r.content) / 1e6)
        return None
    try:
        raw = pdf_text(r.content)
    except Exception as e:
        log.warning("%s: could not read the PDF (%s)", paper_id, e)
        return None
    if len(raw) < 2000:
        log.warning("%s: PDF has almost no extractable text (scanned?)", paper_id)
        return None
    text, total = trim_plain(raw, max_chars)
    return FullText(text, "PDF", total)


# --------------------------------------------------------------------------
# arXiv HTML (LaTeXML)
# --------------------------------------------------------------------------

_DROP = ("ltx_bibliography", "ltx_acknowledgements", "ltx_acknowledgement", "ltx_note",
         "ltx_authors", "ltx_dates", "ltx_pagination", "ltx_page_navbar", "ltx_page_footer",
         "ltx_TOC", "ltx_keywords", "ltx_classification")


def _squash(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def _table_text(table, max_rows: int = 40, max_chars: int = 2500) -> str:
    rows = []
    for tr in table.find_all("tr"):
        cells = [_squash(td.get_text("")) for td in tr.find_all(["td", "th"])]
        if any(cells):
            rows.append(" | ".join(cells))
        if len(rows) >= max_rows:
            rows.append("...")
            break
    return "\n".join(rows)[:max_chars]


def _block_text(node) -> str:
    """Headings, paragraphs, captions, tables and short display equations, in reading order."""
    parts = []
    for el in node.find_all(["h3", "h4", "h5", "h6", "p", "figcaption", "table"]):
        classes = el.get("class") or []
        if el.name == "table":
            if el.find_parent("table") is not None:
                continue
            if any(c.startswith(("ltx_equation", "ltx_eqn")) for c in classes):
                eq = _squash(el.get_text(""))
                if eq and len(eq) < 400:
                    parts.append(eq)
            elif "ltx_tabular" in classes:
                t = _table_text(el)
                if t:
                    parts.append(f"[Table]\n{t}")
            continue
        if el.find_parent("table") is not None or (el.name == "p" and el.find_parent("figcaption")):
            continue
        text = _squash(el.get_text(""))
        if not text:
            continue
        if el.name.startswith("h"):
            parts.append(f"### {text}")
        elif el.name == "figcaption":
            parts.append(f"[{text}]")
        else:
            parts.append(text)
    return "\n\n".join(parts)


def html_blocks(html: str) -> list[_Block]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    art = soup.find("article", class_="ltx_document")
    if art is None:
        return []
    for m in art.find_all("math"):                 # keep math as LaTeX
        tex = (m.get("alttext") or "").strip()
        m.replace_with(f"${tex}$" if tex else "")
    for cls in _DROP:
        for el in art.find_all(class_=cls):
            el.decompose()
    for el in art.find_all(["img", "svg", "script", "style", "button", "nav"]):
        el.decompose()

    blocks: list[_Block] = []
    abstract = art.find(class_="ltx_abstract")
    if abstract is not None:
        for h in abstract.find_all(class_="ltx_title"):
            h.decompose()
        blocks.append(_Block("Abstract", _block_text(abstract)))
        abstract.decompose()

    sections = art.find_all("section", class_=["ltx_section", "ltx_appendix"])
    top = [s for s in sections if s.find_parent("section", class_=["ltx_section", "ltx_appendix"]) is None]
    if not top:   # no sectioning (short letters): take everything after the title
        title = art.find(class_="ltx_title_document")
        if title is not None:
            title.decompose()
        blocks.append(_Block("", _block_text(art)))
        return [b for b in blocks if b.body]

    for sec in top:
        head = sec.find(["h2", "h3"], class_="ltx_title")
        title = _squash(head.get_text("")) if head is not None else ""
        if head is not None:
            head.decompose()
        if _ack_re.search(title):
            continue
        body = _block_text(sec)
        if body:
            blocks.append(_Block(title, body, appendix="ltx_appendix" in (sec.get("class") or [])))
    return blocks


def assemble(blocks: list[_Block], max_chars: int) -> tuple[str, int]:
    """Main text first; if it's too long keep the opening sections plus the conclusions;
    appendices only if there is room left. Returns (text, untrimmed length)."""
    main = [b for b in blocks if not b.appendix]
    appendix = [b for b in blocks if b.appendix]
    total = sum(len(b.render()) + 2 for b in blocks)
    sep = "\n\n"

    full_main = sep.join(b.render() for b in main)
    if len(full_main) > max_chars:
        end = next((b for b in reversed(main) if _end_re.search(b.title)), None)
        tail = end.render()[: max_chars // 3] if end is not None else ""
        budget = max_chars - len(tail) - len(OMITTED)
        head = sep.join(b.render() for b in main if b is not end)[:budget]
        return head + OMITTED + tail, total

    text = full_main
    for b in appendix:
        room = max_chars - len(text) - 2
        if room < 500:
            break
        text += sep + b.render()[:room]
    return text, total


# --------------------------------------------------------------------------
# PDF fallback
# --------------------------------------------------------------------------

_refs_re = re.compile(r"^\s*(references|bibliography|references and notes|literature cited)\s*$",
                      re.I | re.M)


def pdf_text(data: bytes) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    pages = []
    for page in reader.pages[:MAX_PDF_PAGES]:
        try:
            pages.append(page.extract_text() or "")
        except Exception:      # one bad page shouldn't lose the paper
            pages.append("")
    return "\n".join(pages)


def trim_plain(text: str, max_chars: int) -> tuple[str, int]:
    """Drop the reference list, then keep the start and the end (conclusions) if too long."""
    text = re.sub(r"-\n(?=[a-z])", "", text)          # re-join hyphenated line breaks
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    total = len(text)
    refs = list(_refs_re.finditer(text))
    if refs and refs[-1].start() > 0.4 * len(text):
        text = text[: refs[-1].start()].rstrip()
    if len(text) > max_chars:
        tail_n = max_chars // 4
        head_n = max_chars - tail_n - len(OMITTED)
        text = text[:head_n] + OMITTED + text[-tail_n:]
    return text, total
