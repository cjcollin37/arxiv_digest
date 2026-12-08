"""All calls to Claude live here (via the Claude Code CLI, on your subscription)."""
from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
import time
from datetime import date
from xml.sax.saxutils import escape

from .arxiv_feed import Paper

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


def _paper_xml(p: Paper, with_reason: bool = False, max_authors: int = 8) -> str:
    authors = ", ".join(p.authors[:max_authors]) + (" et al." if len(p.authors) > max_authors else "")
    extra = f"\n<relevance_note>{escape(p.reason)}</relevance_note>" if with_reason and p.reason else ""
    return (f'<paper id="{p.id}">\n<title>{escape(p.title_raw)}</title>\n'
            f"<authors>{escape(authors)}</authors>\n"
            f"<categories>{', '.join(p.categories)}</categories>\n"
            f"<abstract>{escape(p.abstract_raw)}</abstract>{extra}\n</paper>")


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
                },
                "required": ["id", "score", "reason"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["scores"],
    "additionalProperties": False,
}


def score_papers(papers: list[Paper], profile: dict, model: str, batch_size: int = 40) -> None:
    system = f"""You triage the day's new arXiv papers for one researcher.

{profile_block(profile)}

Score every paper from 0 to 10 for how much this researcher would want to read it today, using the tiers above. Judge the substance of the abstract, not keyword overlap: a paper that only mentions "habitability" in passing is not a biosignatures paper, while a giant-planet paper that measures metastable helium escape is squarely core. Novel observations or new physical mechanisms in a core area deserve the top of the range; incremental or tangential work sits lower in its tier. Return a score for every paper id you are given."""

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
        missing = [p.id for p in batch if p.id not in got]
        if missing:
            log.warning("No score returned for %d papers: %s", len(missing), missing)


# --------------------------------------------------------------------------
# 2. Write the email digest (stronger model)
# --------------------------------------------------------------------------

DIGEST_SCHEMA = {
    "type": "object",
    "properties": {
        "headline": {"type": "string", "description": "Today's main theme in at most 12 words."},
        "overview": {"type": "string", "description": "Two or three sentences on what stands out today and why."},
        "papers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "summary": {"type": "string"},
                    "why_it_matters": {"type": "string"},
                },
                "required": ["id", "summary", "why_it_matters"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["headline", "overview", "papers"],
    "additionalProperties": False,
}


def write_digest(featured: list[Paper], profile: dict, model: str) -> dict:
    system = f"""You write a daily research digest of new arXiv papers for one researcher.

{profile_block(profile)}

The reader is an expert. Skip textbook background and write in precise technical language, keeping the specific numbers, methods, targets, and instruments that the abstract reports. Report only what the abstract supports; never invent results, and flag claims the abstract presents tentatively. Write symbols in Unicode (Å, M⊕, 10⁻⁵), never LaTeX, and no markdown."""

    user = f"""Here are today's featured papers, most relevant first. Each has a short note on why it was selected.

<papers>
{chr(10).join(_paper_xml(p, with_reason=True) for p in featured)}
</papers>

For each paper, in the same order and using the same id:
- summary: two or three sentences on what they did and what they found.
- why_it_matters: one sentence connecting it to this researcher's own work (escape, magma oceans, small-planet evolution, helium, spectroscopy, biosignatures). Be concrete, for example a model assumption it tests, a target worth following up, or a result that competes with or supports theirs. If the link is loose, say so plainly in a few words.

Also write a headline and a short overview of the day's themes."""

    out = _json_call(model, system, user, DIGEST_SCHEMA, max_tokens=12000, effort="medium")
    by_id = {p.id: p for p in featured}
    for item in out["papers"]:
        p = by_id.get(item["id"].strip())
        if p:
            p.summary = item["summary"].strip()
            p.why = item["why_it_matters"].strip()
    return {"headline": out["headline"].strip(), "overview": out["overview"].strip()}


# --------------------------------------------------------------------------
# 3. Write the two-host podcast script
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

Stick to what the abstracts say. If a host speculates or raises a question to check in the full paper, make that clear."""

    also_lines = "\n".join(f"- {p.title} ({p.authors[0].split()[-1] if p.authors else 'anon'} et al.)"
                           for p in also[:6]) or "- (none today)"
    user = f"""Date: {day.strftime('%A, %B %-d, %Y')}
Today's headline: {digest['headline']}
Overview: {digest['overview']}

Featured papers, most relevant first:
<papers>
{chr(10).join(_paper_xml(p, with_reason=True) for p in featured)}
</papers>

Also worth a look (titles only):
{also_lines}

Write about {words} words in total, split into segments:
1. An intro segment of about 30 seconds. {a} opens by greeting {first_name}, giving the date, and noting in a few words that this is an AI-generated briefing. Then preview the day's themes.
2. One segment per featured paper, in the order given. Give more time to the top papers and less to the bottom ones. Cover what was done, the key result, and what it means for {first_name}'s research. If a watched author wrote it, mention that.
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
