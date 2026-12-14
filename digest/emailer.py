"""Render the digest as an email and send it over SMTP."""
from __future__ import annotations

import logging
import os
import smtplib
import ssl
from datetime import date
from email.message import EmailMessage
from html import escape
from pathlib import Path

from .arxiv_feed import Paper

log = logging.getLogger(__name__)

MAX_ATTACH_BYTES = 20_000_000


def _authors_html(p: Paper, n: int = 4) -> str:
    shown = p.authors[:n]
    out = []
    for a in shown:
        surname = a.split()[-1].lower() if a.split() else ""
        is_watched = any(w.split()[-1].lower() == surname for w in p.watched)
        out.append(f"<b>{escape(a)}</b>" if is_watched else escape(a))
    more = f" + {len(p.authors) - n} more" if len(p.authors) > n else ""
    return ", ".join(out) + more


def render_html(day: date, digest: dict, featured: list[Paper], also: list[Paper],
                stats: dict, episode_url: str | None, audio_attached: bool,
                audio_note: str | None) -> str:
    cards = []
    for p in featured:
        badges = ""
        if p.priority:
            badges += ('<span style="background:#dcfce7;color:#14532d;border-radius:4px;padding:1px 6px;'
                       'font-size:12px;margin-left:6px;">priority topic</span>')
        if p.watched:
            badges += (f'<span style="background:#fde68a;color:#78350f;border-radius:4px;padding:1px 6px;'
                       f'font-size:12px;margin-left:6px;">watched: {escape(", ".join(p.watched))}</span>')
        if p.quiet_pick:
            badges += ('<span style="background:#e5e7eb;color:#374151;border-radius:4px;padding:1px 6px;'
                       'font-size:12px;margin-left:6px;">quiet-day pick</span>')
        results = ""
        if p.key_results:
            items = "".join(f'<li style="margin-bottom:3px;">{escape(r)}</li>' for r in p.key_results)
            results = (f'<div style="font-size:14px;line-height:1.5;margin-top:8px;"><b>Key results</b>'
                       f'<ul style="margin:4px 0 0;padding-left:20px;">{items}</ul></div>')
        methods = (f'<div style="font-size:14px;line-height:1.5;margin-top:6px;"><b>Methods:</b> {escape(p.methods)}</div>'
                   if p.methods else "")
        caveats = ""
        if p.caveats:
            caveats = (f'<div style="font-size:14px;line-height:1.5;margin-top:6px;color:#7c2d12;"><b>Caveats:</b> '
                       f'{escape(" ".join(p.caveats))}</div>')
        source = {"arXiv HTML": "read in full", "PDF": "read in full (PDF)",
                  "abstract": "abstract only: full text unavailable"}.get(p.fulltext_source, "abstract only")
        cards.append(f"""
<div style="border-left:3px solid #2563eb;padding:4px 0 4px 14px;margin:0 0 26px 0;">
  <div style="font-size:16px;font-weight:600;line-height:1.35;">
    <a href="{p.abs_url}" style="color:#1d4ed8;text-decoration:none;">{escape(p.title)}</a>{badges}
  </div>
  <div style="font-size:13px;color:#555;margin:4px 0 8px;">{_authors_html(p)} · {escape(p.primary_category)} · relevance {p.score}/10 · {source}</div>
  <div style="font-size:14px;line-height:1.5;">{escape(p.summary or p.abstract)}</div>
  {results}{methods}{caveats}
  <div style="font-size:14px;line-height:1.5;margin-top:6px;color:#14532d;"><b>For you:</b> {escape(p.why or p.reason)}</div>
  <div style="font-size:13px;margin-top:6px;"><a href="{p.abs_url}">abstract</a> · <a href="{p.pdf_url}">PDF</a></div>
</div>""")

    also_html = ""
    if also:
        rows = "".join(
            f'<li style="margin-bottom:8px;"><a href="{p.abs_url}" style="color:#1d4ed8;">{escape(p.title)}</a>'
            f'<span style="color:#666;font-size:13px;"> ({escape(p.short_authors(1))}, {p.score}/10)</span><br>'
            f'<span style="font-size:13px;color:#444;">{escape(p.reason)}</span></li>' for p in also)
        also_html = f'<h3 style="font-size:15px;margin:28px 0 10px;">Also worth a look</h3><ul style="padding-left:18px;font-size:14px;">{rows}</ul>'

    quiet = (" Papers marked “quiet-day pick” scored below your usual bar; they were read in full "
             "because few papers cleared it today.") if any(p.quiet_pick for p in featured) else ""

    listen = ""
    if episode_url:
        listen = f'<p style="font-size:14px;">🎧 <a href="{episode_url}">Listen to today\'s episode</a></p>'
    elif audio_attached:
        listen = '<p style="font-size:14px;">🎧 Today\'s audio episode is attached.</p>'
    elif audio_note:
        listen = f'<p style="font-size:13px;color:#92400e;">{escape(audio_note)}</p>'

    return f"""<!doctype html><html><body style="margin:0;background:#f6f7f9;">
<div style="max-width:680px;margin:0 auto;padding:24px 20px;background:#fff;font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;color:#111;">
  <div style="font-size:12px;letter-spacing:.06em;text-transform:uppercase;color:#6b7280;">arXiv digest · {day.strftime('%A %B %-d, %Y')}</div>
  <h1 style="font-size:22px;line-height:1.3;margin:6px 0 10px;">{escape(digest.get('headline', ''))}</h1>
  <p style="font-size:15px;line-height:1.55;color:#333;">{escape(digest.get('overview', ''))}</p>
  {listen}
  <hr style="border:none;border-top:1px solid #e5e7eb;margin:18px 0 22px;">
  {''.join(cards) or '<p>No papers cleared the featured threshold today.</p>'}
  {also_html}
  <hr style="border:none;border-top:1px solid #e5e7eb;margin:24px 0 10px;">
  <div style="font-size:12px;color:#6b7280;">Scanned {stats['scanned']} new papers in {escape(', '.join(stats['categories']))}.
  Featured papers are AI-summarized from their full text (or the abstract where marked); papers are picked from their titles and abstracts. Check the paper before citing.{escape(quiet)}</div>
</div></body></html>"""


def render_text(day: date, digest: dict, featured: list[Paper], also: list[Paper],
                episode_url: str | None) -> str:
    lines = [f"arXiv digest, {day.isoformat()}", "", digest.get("headline", ""), "",
             digest.get("overview", ""), ""]
    if episode_url:
        lines += [f"Listen: {episode_url}", ""]
    for p in featured:
        tags = ((" [priority topic]" if p.priority else "") + (f" [watched: {', '.join(p.watched)}]" if p.watched else "")
                + (" [quiet-day pick]" if p.quiet_pick else ""))
        source = "full text" if p.fulltext_source in ("arXiv HTML", "PDF") else "abstract only"
        lines += [f"* {p.title}{tags}", f"  {p.short_authors()}  ({p.score}/10, {source})", "",
                  f"  {p.summary or p.abstract}"]
        if p.key_results:
            lines += ["", "  Key results:"] + [f"   - {r}" for r in p.key_results]
        if p.methods:
            lines += ["", f"  Methods: {p.methods}"]
        if p.caveats:
            lines += [f"  Caveats: {' '.join(p.caveats)}"]
        lines += [f"  For you: {p.why or p.reason}", f"  {p.abs_url}", ""]
    if also:
        lines += ["Also worth a look:"] + [f"- {p.title} {p.abs_url}" for p in also]
    return "\n".join(lines)


def send(subject: str, html: str, text: str, mp3: Path | None) -> None:
    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    port = int(os.environ.get("SMTP_PORT", "465"))
    user = os.environ["SMTP_USER"]
    password = os.environ["SMTP_PASSWORD"]
    to = os.environ.get("EMAIL_TO", user)

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ.get("EMAIL_FROM", user)
    msg["To"] = to
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    if mp3 and mp3.exists():
        if mp3.stat().st_size <= MAX_ATTACH_BYTES:
            msg.add_attachment(mp3.read_bytes(), maintype="audio", subtype="mpeg", filename=mp3.name)
        else:
            log.warning("MP3 too large to attach (%.1f MB)", mp3.stat().st_size / 1e6)

    ctx = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=60) as s:
            s.login(user, password)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=60) as s:
            s.starttls(context=ctx)
            s.login(user, password)
            s.send_message(msg)
    log.info("Email sent to %s", to)
