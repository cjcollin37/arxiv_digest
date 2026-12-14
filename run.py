#!/usr/bin/env python3
"""Daily arXiv digest: fetch, rank, summarize, narrate, deliver.

    python run.py                 # normal daily run
    python run.py --dry-run       # write everything to ./output, send nothing
    python run.py --force         # run even if today's arXiv feed looks stale
    python run.py --no-audio      # skip the podcast
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from digest import emailer, fulltext, llm, podcast_feed, tts
from digest.arxiv_feed import fetch_papers, mark_watched

log = logging.getLogger("digest")
ROOT = Path(__file__).parent
SITE = ROOT / "site"   # published to gh-pages by the workflow: podcast feed + sent.json


def annotate(level: str, title: str, msg: str) -> None:
    """Show a message at the top of the GitHub Actions run page (readable without the log)."""
    if os.environ.get("GITHUB_ACTIONS"):
        msg = msg.replace("%", "%25").replace("\r", "").replace("\n", " ")
        print(f"::{level} title={title}::{msg}", flush=True)


def last_sent() -> str:
    """Announcement date (YYYY-MM-DD) of the last digest sent, or "" if none is recorded."""
    try:
        return str(json.loads((SITE / "sent.json").read_text()).get("announced") or "")
    except FileNotFoundError:
        return ""
    except Exception as e:
        log.warning("Ignoring unreadable %s: %s", SITE / "sent.json", e)
        return ""


def mark_sent(day: date) -> None:
    """Record that this announcement's digest went out, so later triggers skip it."""
    SITE.mkdir(parents=True, exist_ok=True)
    (SITE / "sent.json").write_text(json.dumps(
        {"announced": day.isoformat(),
         "sent_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}, indent=2) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=ROOT / "config.yaml", type=Path)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--no-audio", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    cfg = yaml.safe_load(args.config.read_text())
    prof, ax, sel = cfg["profile"], cfg["arxiv"], cfg["selection"]
    pod, mail = cfg.get("podcast", {}), cfg.get("email", {})
    out = ROOT / "output"
    out.mkdir(exist_ok=True)

    # 1. Fetch today's listings -------------------------------------------------
    # arXiv asks automated clients for a contact address; keep it out of the repo.
    contact = os.environ.get("ARXIV_CONTACT_EMAIL") or os.environ.get("EMAIL_TO") or ax.get("contact_email", "")
    papers, announced = fetch_papers(ax["categories"], contact,
                                     ax.get("include_cross_lists", True),
                                     ax.get("include_replacements", False))
    today = datetime.now(ZoneInfo("America/New_York")).date()
    if not papers:
        log.info("No new announcements today (weekend or arXiv holiday). Nothing to send.")
        annotate("notice", "Nothing to send", "arXiv made no announcement today (weekend or holiday).")
        return 0
    if announced and announced != today and not args.force:
        log.info("Feed is from %s, not today (%s); arXiv probably skipped a day. "
                 "Use --force to run anyway.", announced, today)
        annotate("notice", "Nothing to send",
                 f"The arXiv feed is from {announced}, not today ({today}): no announcement today.")
        return 0
    day = announced or today
    # One digest per arXiv announcement, however many times the workflow is triggered.
    if not args.force and last_sent() >= day.isoformat():
        log.info("The digest for %s already went out. Use --force to send it again.", day)
        annotate("notice", "Already sent", f"The digest for arXiv's {day} announcement already went out.")
        return 0
    log.info("%d unique papers announced %s", len(papers), day)

    # 2. Score everything with the cheap model --------------------------------
    mark_watched(papers, prof.get("watch_authors", []))
    llm.score_papers(papers, prof, cfg["models"]["scorer"])
    papers.sort(key=lambda p: (-p.score, p.id))

    featured = [p for p in papers if p.score >= sel["featured_min_score"]][: sel["max_featured"]]
    featured_ids = {p.id for p in featured}
    for p in papers:  # watched authors and always-feature topics are always featured
        if (p.watched or p.priority) and p.id not in featured_ids:
            featured.append(p)
            featured_ids.add(p.id)
    # Quiet days: read at least min_featured papers in full, taking the best of the rest
    # (never anything below also_min_score). They're flagged as quiet-day picks.
    for p in papers:
        if len(featured) >= int(sel.get("min_featured", 0)):
            break
        if p.id not in featured_ids and p.score >= sel["also_min_score"]:
            p.quiet_pick = True
            featured.append(p)
            featured_ids.add(p.id)
    featured.sort(key=lambda p: (-p.score, p.id))
    also = [p for p in papers if p.id not in featured_ids
            and p.score >= sel["also_min_score"]][: sel["max_also"]]
    log.info("Featured %d (%d quiet-day picks), also-worth-a-look %d",
             len(featured), sum(p.quiet_pick for p in featured), len(also))

    # 3. Read the featured papers in full, then write the digest --------------
    if featured:
        ft = cfg.get("fulltext", {})
        texts: dict = {}
        if ft.get("enabled", True):
            for p in featured:
                try:
                    texts[p.id] = fulltext.fetch(p.id, contact, int(ft.get("max_chars", 100_000)))
                except Exception as e:
                    log.warning("%s: full-text fetch failed: %s", p.id, e)
                    texts[p.id] = None
                got = texts[p.id]
                log.info("%s: %s", p.id, f"{got.source}, {len(got.text):,} of {got.chars:,} chars"
                         if got else "no full text; will use the abstract")
        llm.read_papers(featured, texts, prof, cfg["models"]["writer"], workers=int(ft.get("workers", 3)))
        digest = llm.write_digest(featured, prof, cfg["models"]["writer"])
    else:
        digest = {"headline": "A quiet day for your topics",
                  "overview": "Nothing cleared the featured threshold. The closest matches are below."}
        also = papers[:5]

    # 4. Podcast -----------------------------------------------------------------
    mp3: Path | None = None
    episode_url = None
    audio_note = None
    if pod.get("enabled") and featured and not args.no_audio:
        try:
            script = llm.write_podcast_script(
                featured, also, digest, prof, pod["hosts"], int(pod.get("target_minutes", 10)),
                day, cfg["models"]["writer"])
            (out / "script.json").write_text(json.dumps(script, indent=2, ensure_ascii=False))
            mp3 = out / f"arxiv-digest-{day.isoformat()}.mp3"
            duration = tts.render_podcast(
                script, pod["hosts"], mp3, model=pod.get("tts_model", "gemini-3.8-flash-tts"),
                mode=pod.get("mode", "multi_speaker"), engine=pod.get("tts_engine", "kokoro"),
                speed=float(pod.get("kokoro_speed", 1.0)),
                title=f"arXiv digest {day.isoformat()}", artist=pod.get("feed", {}).get("title", "arXiv digest"))
            feed_cfg = pod.get("feed", {})
            if feed_cfg.get("enabled") and not args.dry_run:
                episode_url = podcast_feed.update_site(
                    SITE, feed_cfg, prof["name"], mp3, day, digest["headline"], featured, duration)
        except Exception as e:  # the email still goes out without audio
            log.exception("Podcast step failed")
            audio_note = f"(Audio wasn't generated today: {type(e).__name__}. The run log has details.)"
            mp3 = None

    # 5. Email --------------------------------------------------------------------
    stats = {"scanned": len(papers), "categories": ax["categories"]}
    attach = bool(mp3 and mail.get("attach_audio", True)
                  and mp3.stat().st_size <= emailer.MAX_ATTACH_BYTES)
    html = emailer.render_html(day, digest, featured, also, stats, episode_url, attach, audio_note)
    text = emailer.render_text(day, digest, featured, also, episode_url)
    (out / "digest.html").write_text(html)
    (out / "digest.json").write_text(json.dumps({
        "date": day.isoformat(), **digest,
        "featured": [{"id": p.id, "title": p.title, "score": p.score, "priority": p.priority,
                      "quiet_pick": p.quiet_pick,
                      "source": p.fulltext_source, "summary": p.summary, "key_results": p.key_results,
                      "methods": p.methods, "caveats": p.caveats, "why": p.why, "hook": p.hook,
                      "watched": p.watched} for p in featured],
        "also": [{"id": p.id, "title": p.title, "score": p.score, "reason": p.reason} for p in also],
        "all_scores": [{"id": p.id, "score": p.score, "priority": p.priority, "reason": p.reason}
                       for p in papers],
    }, indent=2, ensure_ascii=False))

    n = len(featured)
    subject = f"{mail.get('subject_prefix', 'arXiv digest')} · {day.strftime('%a %b %-d')} · {n} paper{'s' * (n != 1)}: {digest['headline']}"
    if args.dry_run:
        log.info("Dry run: wrote %s, sent nothing", out)
        return 0
    if mail.get("enabled", True):
        emailer.send(subject, html, text, mp3 if attach else None)
    mark_sent(day)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        log.exception("Digest run failed")
        annotate("error", "arXiv digest failed", f"{type(e).__name__}: {e}")
        sys.exit(1)
