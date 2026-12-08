"""Maintain a small podcast RSS feed in ./site, published to GitHub Pages by the workflow."""
from __future__ import annotations

import json
import os
import shutil
from datetime import date, datetime, time, timezone
from email.utils import format_datetime
from html import escape as h
from pathlib import Path
from xml.sax.saxutils import escape

from .arxiv_feed import Paper


def _hms(seconds: float) -> str:
    s = int(round(seconds))
    return f"{s // 3600:d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def site_url(feed_cfg: dict) -> str:
    """The GitHub Pages address. Worked out from the repo name unless set in config.yaml."""
    url = (feed_cfg.get("site_url") or "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "")      # "owner/name", set by GitHub Actions
    if not url and "/" in repo:
        owner, name = repo.split("/", 1)
        url = f"https://{owner.lower()}.github.io/{name}"
    if not url:
        raise RuntimeError("Set podcast.feed.site_url in config.yaml (or run on GitHub Actions)")
    return url.rstrip("/")


def update_site(site: Path, feed_cfg: dict, author: str, mp3: Path, day: date,
                headline: str, featured: list[Paper], duration_s: float) -> str:
    base = site_url(feed_cfg)
    site.mkdir(parents=True, exist_ok=True)
    (site / "episodes").mkdir(exist_ok=True)
    (site / ".nojekyll").touch()

    fname = f"{day.isoformat()}.mp3"
    shutil.copy(mp3, site / "episodes" / fname)
    url = f"{base}/episodes/{fname}"

    notes = "\n".join(f"• {p.title} ({p.short_authors(1)}): {p.abs_url}" for p in featured)
    meta_path = site / "episodes.json"
    episodes = json.loads(meta_path.read_text()) if meta_path.exists() else []
    episodes = [e for e in episodes if e["date"] != day.isoformat()]
    episodes.insert(0, {
        "date": day.isoformat(),
        "title": f"{day.strftime('%b %-d')}: {headline}",
        "notes": notes,
        "url": url,
        "bytes": (site / "episodes" / fname).stat().st_size,
        "duration": _hms(duration_s),
    })
    keep = int(feed_cfg.get("keep_episodes", 15))
    for old in episodes[keep:]:
        (site / "episodes" / f"{old['date']}.mp3").unlink(missing_ok=True)
    episodes = episodes[:keep]
    meta_path.write_text(json.dumps(episodes, indent=2))

    title = feed_cfg.get("title", "arXiv Daily")
    items = []
    for e in episodes:
        d = datetime.combine(date.fromisoformat(e["date"]), time(11, 0), tzinfo=timezone.utc)
        items.append(f"""    <item>
      <title>{escape(e['title'])}</title>
      <description>{escape(e['notes'])}</description>
      <enclosure url="{escape(e['url'])}" length="{e['bytes']}" type="audio/mpeg"/>
      <guid isPermaLink="false">arxiv-digest-{e['date']}</guid>
      <pubDate>{format_datetime(d)}</pubDate>
      <itunes:duration>{e['duration']}</itunes:duration>
      <itunes:explicit>false</itunes:explicit>
    </item>""")
    cover = feed_cfg.get("cover_url")
    cover_file = feed_cfg.get("cover_file")
    if cover_file and not cover:
        src = site.parent / cover_file          # path relative to the repo root
        if src.exists():
            shutil.copy(src, site / src.name)
            cover = f"{base}/{src.name}"
    cover_tag = f'\n    <itunes:image href="{escape(cover)}"/>' if cover else ""
    (site / "feed.xml").write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
  <channel>
    <title>{escape(title)}</title>
    <link>{escape(base)}/</link>
    <description>A personal, AI-generated daily briefing on new arXiv papers for {escape(author)}.</description>
    <language>en-us</language>
    <itunes:author>{escape(author)}</itunes:author>
    <itunes:explicit>false</itunes:explicit>
    <itunes:block>Yes</itunes:block>{cover_tag}
{chr(10).join(items)}
  </channel>
</rss>
""")

    rows = "".join(f'<li><a href="{h(e["url"])}">{h(e["title"])}</a> ({e["duration"]})</li>' for e in episodes)
    (site / "index.html").write_text(f"""<!doctype html><meta charset="utf-8">
<meta name="robots" content="noindex"><title>{h(title)}</title>
<body style="font-family:system-ui;max-width:640px;margin:40px auto;padding:0 16px">
<h1>{h(title)}</h1><p>Podcast feed: <code>{h(base)}/feed.xml</code></p><ul>{rows}</ul></body>""")
    return url
