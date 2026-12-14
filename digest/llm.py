"""All calls to Claude live here (via the Claude Code CLI, on your subscription)."""
from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from xml.sax.saxutils import escape

from .arxiv_feed import Paper
from .fulltext import FullText

log = logging.getLogger(__name__)

# Claude is called through the Claude Code CLI in print mode (`claude -p`), so the
# run uses your Claude subscription (CLAUDE_CODE_OAUTH_TOKEN from `claude setup-token`,
# or your normal `claude` login when run locally) instead of paid API credits.
CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "claude")
CALL_TIMEOUT_S = 900


def _claude_env() -> dict:
    env = dict(os.environ)
    # An API key in the environment would take precedence over the subscription.
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        env.pop(k, None)
    return env


def _json_call(model: str, system: str, user: str, schema: dict,
               max_tokens: int, effort: str) -> dict:
    """One `claude -p` call whose answer must be JSON matching `schema`.

    `max_tokens` is kept for interface compatibility; the CLI manages output length.
    """
    cmd = [CLAUDE_BIN, "-p",
           "--model", model,
           "--effort", effort,
           "--system-prompt", system,
           "--json-schema", json.dumps(schema),
           "--output-format", "json",
           "--tools", "",            # no tools: pure text-in, JSON-out
           "--safe-mode",            # ignore CLAUDE.md, skills, hooks, MCP servers, plugins
           "--strict-mcp-config",
           "--no-session-persistence"]
    last = ""
    for attempt in range(4):
        with tempfile.TemporaryDirectory() as cwd:  # empty dir: no project files leak in
            try:
                r = subprocess.run(cmd, input=user, capture_output=True, text=True,
                                   timeout=CALL_TIMEOUT_S, cwd=cwd, env=_claude_env())
            except subprocess.TimeoutExpired:
                last = f"timed out after {CALL_TIMEOUT_S}s"
            else:
                try:
                    out = json.loads(r.stdout)
                except json.JSONDecodeError:
                    out = None
                if out and not out.get("is_error") and out.get("structured_output") is not None:
                    usage = out.get("usage", {})
                    log.info("%s: %s in (+%s cached) / %s out tokens, %.0fs", model,
                             usage.get("input_tokens"),
                             (usage.get("cache_read_input_tokens") or 0)
                             + (usage.get("cache_creation_input_tokens") or 0),
                             usage.get("output_tokens"), (out.get("duration_ms") or 0) / 1000)
                    return out["structured_output"]
                detail = (out or {}).get("result") or (out or {}).get("subtype") or r.stderr or r.stdout
                last = f"exit {r.returncode}: {str(detail).strip()[:500]}"
                text = str(detail).lower()
                if (out or {}).get("api_error_status") in (401, 403) or any(
                        k in text for k in ("not logged in", "/login", "failed to authenticate",
                                            "invalid api key", "oauth")):
                    raise RuntimeError(
                        f"Claude login failed ({str(detail).strip()[:300]}). Check the "
                        "CLAUDE_CODE_OAUTH_TOKEN secret, or make a new one with `claude setup-token`.")
        wait = 30 * (attempt + 1)
        log.warning("claude -p attempt %d failed (%s); retrying in %ss", attempt + 1, last, wait)
        time.sleep(wait)
    raise RuntimeError(f"claude -p failed repeatedly: {last}")


def profile_block(profile: dict) -> str:
    def bullets(key):
        return "\n".join(f"- {t}" for t in profile.get(key, [])) or "- (none)"
    return f"""<researcher>
Name: {profile['name']}
{profile['summary'].strip()}

Core interests (score 9-10):
{bullets('core_topics')}

Strong interests (score 7-8):
{bullets('strong_topics')}

Adjacent interests (score 5-6):
{bullets('adjacent_topics')}

Usually not of interest (score 0-4 unless clearly tied to the above):
{bullets('deprioritize')}
</researcher>"""


def _notes_xml(p: Paper) -> str:
    src = p.fulltext_source or "abstract"
    items = lambda xs: "".join(f"\n<item>{escape(x)}</item>" for x in xs)
    return (f'<notes from="{escape(src)}">\n<summary>{escape(p.summary)}</summary>\n'
            f"<key_results>{items(p.key_results)}\n</key_results>\n"
            f"<methods>{escape(p.methods)}</methods>\n"
            f"<caveats>{items(p.caveats)}\n</caveats>\n"
            f"<why_it_matters>{escape(p.why)}</why_it_matters>\n"
            f"<discussion_hook>{escape(p.hook)}</discussion_hook>\n</notes>")


def _paper_xml(p: Paper, with_reason: bool = False, with_notes: bool = False,
               max_authors: int = 8) -> str:
    authors = ", ".join(p.authors[:max_authors]) + (" et al." if len(p.authors) > max_authors else "")
    extra = f"\n<relevance_note>{escape(p.reason)}</relevance_note>" if with_reason and p.reason else ""
    watched = f"\n<watched_authors>{escape(', '.join(p.watched))}</watched_authors>" if p.watched else ""
    quiet = "\n<quiet_day_pick>true</quiet_day_pick>" if with_notes and p.quiet_pick else ""
    body = _notes_xml(p) if with_notes and p.summary else f"<abstract>{escape(p.abstract_raw)}</abstract>"
    return (f'<paper id="{p.id}">\n<title>{escape(p.title_raw)}</title>\n'
            f"<authors>{escape(authors)}</authors>{watched}{quiet}\n"
            f"<categories>{', '.join(p.categories)}</categories>\n"
            f"{body}{extra}\n</paper>")


# --------------------------------------------------------------------------
# 1. Score every abstract (cheap model)
# --------------------------------------------------------------------------

SCORE_SCHEMA = {
    "type": "object",
    "properties": {
        "scores": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "score": {"type": "integer", "description": "0 to 10"},
                    "reason": {"type": "string",
                               "description": "One short sentence tying the paper to the researcher's interests."},
                    "priority": {"type": "boolean",
                                 "description": "True only if an always-feature topic is a main subject of the paper."},
                },
                "required": ["id", "score", "reason", "priority"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["scores"],
    "additionalProperties": False,
}


def score_papers(papers: list[Paper], profile: dict, model: str, batch_size: int = 40) -> None:
    always = "\n".join(f"- {t}" for t in profile.get("always_feature", [])) or "- (none)"
    system = f"""You triage the day's new arXiv papers for one researcher.

{profile_block(profile)}

Always-feature topics (set priority to true when one of these is a main subject of the paper, not a passing mention):
{always}

Score every paper from 0 to 10 for how much this researcher would want to read it today, using the tiers above. Judge the substance of the abstract, not keyword overlap: a paper that only mentions "habitability" in passing is not a biosignatures paper, while a giant-planet paper that measures metastable helium escape is squarely core. When a paper fits both a listed interest and a deprioritized area, the interest wins. Novel observations or new physical mechanisms in a core area deserve the top of the range; incremental or tangential work sits lower in its tier. Return a score and priority flag for every paper id you are given."""

    for start in range(0, len(papers), batch_size):
        batch = papers[start:start + batch_size]
        user = "<papers>\n" + "\n\n".join(_paper_xml(p) for p in batch) + "\n</papers>"
        out = _json_call(model, system, user, SCORE_SCHEMA, max_tokens=12000, effort="low")
        got = {s["id"].strip(): s for s in out["scores"]}
        for p in batch:
            s = got.get(p.id)
            if s:
                p.score = max(0, min(10, int(s["score"])))
                p.reason = s["reason"].strip()
                p.priority = bool(s.get("priority")) and bool(profile.get("always_feature"))
        missing = [p.id for p in batch if p.id not in got]
        if missing:
            log.warning("No score returned for %d papers: %s", len(missing), missing)


# --------------------------------------------------------------------------
# 2. Read each featured paper in full (stronger model)
# --------------------------------------------------------------------------

READ_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string",
                    "description": "Four to six sentences: the question, what they did, and what they found."},
        "key_results": {"type": "array", "items": {"type": "string"},
                        "description": "Three to six concrete findings, each with its numbers and uncertainties."},
        "methods": {"type": "string",
                    "description": "One or two sentences on the data, model or experiment and its key assumptions."},
        "caveats": {"type": "array", "items": {"type": "string"},
                    "description": "One to three limitations: the authors' own, plus important ones you notice."},
        "why_it_matters": {"type": "string",
                           "description": "One or two sentences connecting it to this researcher's work."},
        "discussion_hook": {"type": "string",
                            "description": "The most interesting open question or tension the paper raises."},
    },
    "required": ["summary", "key_results", "methods", "caveats", "why_it_matters", "discussion_hook"],
    "additionalProperties": False,
}


def read_paper(p: Paper, full: FullText | None, profile: dict, model: str) -> None:
    """Write detailed notes on one paper from its full text (or abstract, if that's all there is)."""
    system = f"""You read new arXiv papers in full for one researcher and write the notes they would want before deciding whether to read the paper themselves.

{profile_block(profile)}

The reader is an expert. Skip textbook background and write in precise technical language. Use the full text, not just the abstract: report the specific numbers (with uncertainties and units), targets, instruments, data, model choices and assumptions that the paper gives. Separate what the authors demonstrate from what they speculate, and say when a headline result rests on a strong assumption. Never invent results. Write symbols in Unicode (Å, M⊕, 10⁻⁵, H₂), never LaTeX, and no markdown."""

    authors = ", ".join(p.authors[:12]) + (" et al." if len(p.authors) > 12 else "")
    if full is not None:
        text = full.text.replace("</full_text", "</ full_text")
        body = f'<full_text source="{full.source}">\n{text}\n</full_text>'
        scope = "Base your notes on the full text above."
    else:
        body = f"<abstract>{escape(p.abstract_raw)}</abstract>"
        scope = ("Only the abstract is available; the full text could not be retrieved. Keep the notes to what the "
                 "abstract supports, and make the first caveat say that these notes come from the abstract only.")
    user = f"""<paper id="{p.id}">
<title>{escape(p.title_raw)}</title>
<authors>{escape(authors)}</authors>
<categories>{', '.join(p.categories)}</categories>
<why_selected>{escape(p.reason)}</why_selected>
{body}
</paper>

{scope} Write:
- summary: four to six sentences on the question, what they did, and what they found.
- key_results: three to six concrete findings, each with its numbers.
- methods: one or two sentences on the data, model or experiment and its key assumptions.
- caveats: one to three limitations, the authors' own plus any important ones you notice (mark those as your assessment).
- why_it_matters: one or two sentences connecting it to this researcher's work. Be concrete: a model assumption it tests, a target worth following up, a result that supports or competes with theirs. If the link is loose, say so plainly.
- discussion_hook: one sentence with the most interesting open question or tension the paper raises."""

    out = _json_call(model, system, user, READ_SCHEMA, max_tokens=6000, effort="medium")
    clean = lambda xs: [x.strip() for x in xs if x and x.strip()]
    p.summary = out["summary"].strip()
    p.key_results = clean(out["key_results"])
    p.methods = out["methods"].strip()
    p.caveats = clean(out["caveats"])
    p.why = out["why_it_matters"].strip()
    p.hook = out["discussion_hook"].strip()
    p.fulltext_source = full.source if full is not None else "abstract"


def read_papers(featured: list[Paper], texts: dict[str, FullText | None], profile: dict,
                model: str, workers: int = 3) -> None:
    """Read the featured papers in parallel. A paper whose full-text read fails is retried
    from its abstract; one that fails both ways keeps its abstract in the email."""
    def one(p: Paper) -> None:
        full = texts.get(p.id)
        try:
            read_paper(p, full, profile, model)
        except Exception as e:
            if full is None:
                raise
            log.warning("%s: full-text read failed (%s); using the abstract", p.id, e)
            read_paper(p, None, profile, model)

    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        futures = {ex.submit(one, p): p for p in featured}
        for f in as_completed(futures):
            p = futures[f]
            try:
                f.result()
                log.info("Read %s (%s)", p.id, p.fulltext_source)
            except Exception as e:
                log.warning("%s: could not write notes (%s)", p.id, e)


# --------------------------------------------------------------------------
# 3. Headline and overview for the email
# --------------------------------------------------------------------------

DIGEST_SCHEMA = {
    "type": "object",
    "properties": {
        "headline": {"type": "string", "description": "Today's main theme in at most 12 words."},
        "overview": {"type": "string", "description": "Two or three sentences on what stands out today and why."},
    },
    "required": ["headline", "overview"],
    "additionalProperties": False,
}


def _quiet_note(featured: list[Paper]) -> str:
    if not any(p.quiet_pick for p in featured):
        return ""
    return ("\n\nPapers marked quiet_day_pick did not clear the reader's usual relevance bar; they are "
            "the closest matches on a quiet day. Say so briefly instead of overselling them.")


def write_digest(featured: list[Paper], profile: dict, model: str) -> dict:
    system = f"""You write the opening of a daily research digest of new arXiv papers for one researcher.

{profile_block(profile)}

The reader is an expert. Write in precise technical language, Unicode symbols rather than LaTeX, and no markdown. Never claim more than the notes support.{_quiet_note(featured)}"""

    user = f"""Here are today's featured papers, most relevant first, each with notes from reading the paper.

<papers>
{chr(10).join(_paper_xml(p, with_reason=True, with_notes=True) for p in featured)}
</papers>

Write a headline and a short overview of the day's themes for this reader."""

    out = _json_call(model, system, user, DIGEST_SCHEMA, max_tokens=2000, effort="low")
    return {"headline": out["headline"].strip(), "overview": out["overview"].strip()}


# --------------------------------------------------------------------------
# 4. Write the two-host podcast script
# --------------------------------------------------------------------------

def _script_schema(host_names: list[str]) -> dict:
    return {
        "type": "object",
        "properties": {
            "segments": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "turns": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "speaker": {"type": "string", "enum": host_names},
                                    "text": {"type": "string"},
                                    "style": {"type": "string",
                                              "description": "A few words of delivery direction, or empty."},
                                },
                                "required": ["speaker", "text", "style"],
                                "additionalProperties": False,
                            },
                        },
                    },
                    "required": ["title", "turns"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["segments"],
        "additionalProperties": False,
    }


def write_podcast_script(featured: list[Paper], also: list[Paper], digest: dict,
                         profile: dict, hosts: list[dict], minutes: int,
                         day: date, model: str) -> list[dict]:
    a, b = hosts[0]["name"], hosts[1]["name"]
    words = minutes * 150
    first_name = profile["name"].split()[0]
    system = f"""You write the script for a short daily audio briefing on new arXiv papers, made for exactly one listener.

{profile_block(profile)}

Two AI hosts, {a} and {b}, are sharp planetary scientists who talk like colleagues over coffee: quick, curious, a little wry, and allowed to be skeptical. The listener, {first_name}, is a specialist, so skip basics and get into mechanisms, assumptions, and numbers. Avoid filler like "Great point!" or "Absolutely!", and avoid hype.

The script goes straight to a text-to-speech engine, so write for the ear:
- No LaTeX, markdown, URLs, or arXiv numbers.
- Say numbers and units the way a scientist would aloud: "about two Earth radii", "ten to the minus five", "the ten-eight-thirty helium line".
- Spell molecules the way people say them ("C O two", "water", "H two"). Acronyms are fine where people say them as letters (JWST, HST, XUV).
- Name the first author by surname ("Cherubim and collaborators"), never full author lists.
- Each turn is one to four sentences. You may write <short pause> occasionally; use no other tags.
- Put delivery directions only in the style field, never in the spoken text.

Stick to what the papers say: each featured paper comes with notes from reading its full text (or only its abstract, where the notes say so). Go beyond the abstract: the methods, the key numbers, and the caveats. If a host speculates, make that clear.{_quiet_note(featured)}"""

    also_lines = "\n".join(f"- {p.title} ({p.authors[0].split()[-1] if p.authors else 'anon'} et al.)"
                           for p in also[:6]) or "- (none today)"
    user = f"""Date: {day.strftime('%A, %B %-d, %Y')}
Today's headline: {digest['headline']}
Overview: {digest['overview']}

Featured papers, most relevant first:
<papers>
{chr(10).join(_paper_xml(p, with_reason=True, with_notes=True) for p in featured)}
</papers>

Also worth a look (titles only):
{also_lines}

Write about {words} words in total, split into segments:
1. An intro segment of about 30 seconds. {a} opens by greeting {first_name}, giving the date, and noting in a few words that this is an AI-generated briefing. Then preview the day's themes.
2. One segment per featured paper, in the order given. Give more time to the top papers and less to the bottom ones. Cover what was done and how, the key results with their numbers, the main caveat, and what it means for {first_name}'s research; the discussion hook is a good thing for the hosts to argue about. If a watched author wrote it, mention that.
3. A closing segment that runs quickly through the "also worth a look" titles, about one sentence each, then signs off.

Alternate speakers naturally; both hosts should carry substance."""

    out = _json_call(model, system, user, _script_schema([a, b]), max_tokens=16000, effort="medium")
    # Normalise speaker casing (structured outputs don't guarantee enum case).
    names = {a.lower(): a, b.lower(): b}
    for seg in out["segments"]:
        for t in seg["turns"]:
            t["speaker"] = names.get(t["speaker"].strip().lower(), a)
            t["text"] = t["text"].strip()
            t["style"] = t.get("style", "").strip()
        seg["turns"] = [t for t in seg["turns"] if t["text"]]
    return [s for s in out["segments"] if s["turns"]]
