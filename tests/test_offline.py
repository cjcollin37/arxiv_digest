"""Offline end-to-end test: real parsing/rendering, fake Claude/TTS/arXiv responses."""
import contextlib, io, json, math, struct, subprocess, sys, tempfile, wave
from collections import Counter
from datetime import datetime as _datetime
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from digest import arxiv_feed, emailer, fulltext, llm, tts  # noqa: E402
import run  # noqa: E402

FEED = (ROOT / "tests" / "sample_feed.xml").read_text()


def fake_get(url, contact, tries=4):
    return FEED  # same feed for every category, exercises de-duplication


NO_FULLTEXT = "2612.01002"      # pretend this paper has neither HTML nor a readable PDF
PRIORITY = "2612.01003"         # low score, but an always-feature topic
SCORES = {"2612.01001": (10, False), "2612.01002": (9, False),   # id -> (score, priority)
          "2612.01004": (8, False), PRIORITY: (3, True)}
READ_PROMPTS = {}
PROMPTS = {}                    # last system/user prompt per call kind
CALLS = Counter()


def fake_fetch(paper_id, contact="", max_chars=100_000):
    if paper_id == NO_FULLTEXT:
        return None
    return fulltext.FullText(f"FULL TEXT OF {paper_id}. " + "Body. " * 500, "arXiv HTML", 5000)


def fake_json_call(model, system, user, schema, max_tokens, effort):
    props = schema["properties"]
    ids = [l.split('"')[1] for l in user.splitlines() if l.startswith("<paper id=")]
    kind = next(k for k in ("scores", "key_results", "headline", "segments", "x") if k in props or k == "x")
    CALLS[kind] += 1
    PROMPTS[kind] = (system, user)
    if "scores" in props:
        assert "Always-feature topics" in system and "Astrobiology" in system
        return {"scores": [{"id": i, "score": SCORES.get(i, (3, False))[0], "reason": f"reason for {i}",
                            "priority": SCORES.get(i, (3, False))[1]} for i in ids]}
    if "key_results" in props:
        READ_PROMPTS[ids[0]] = user
        return {"summary": f"Summary {ids[0]}.", "key_results": [f"Result A {ids[0]}", "Result B"],
                "methods": "Methods text.", "caveats": ["Caveat one."], "why_it_matters": f"Why {ids[0]}.",
                "discussion_hook": "Hook?"}
    if "headline" in props:
        assert "papers" not in props
        assert "<notes" in user and "Result A" in user        # overview is written from the notes
        return {"headline": "Helium escape and magma-ocean redox", "overview": "Two core papers today."}
    if "segments" in props:
        assert "<notes" in user                                # podcast is written from the notes
        names = props["segments"]["items"]["properties"]["turns"]["items"]["properties"]["speaker"]["enum"]
        seg = lambda t: {"title": t, "turns": [
            {"speaker": names[0].upper(), "text": "Hello there <short pause> " * 3, "style": ""},
            {"speaker": names[1], "text": "Indeed " * 40, "style": "wry"}]}
        return {"segments": [seg("Intro"), seg("Paper 1"), seg("Outro")]}
    raise AssertionError("unexpected schema")


def fake_synth(parts, speech_config, model, api_key):
    assert all("text" in p for p in parts)
    if "multiSpeakerVoiceConfig" in speech_config:
        assert all("speaker" in p["speechMetadata"] for p in parts)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000)
        n = 24000 // 2
        w.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * 440 * i / 24000))) for i in range(n)))
    return buf.getvalue()


class FakeKokoro:
    def __init__(self):
        self.calls = []

    def create(self, text, voice, speed, lang):
        import numpy as np
        assert "<" not in text, text          # pause tags must be stripped
        self.calls.append((voice, text))
        n = 2400
        return (0.2 * np.sin(2 * np.pi * 440 * np.arange(n) / 24000)).astype("float32"), 24000


def test_json_call():
    """The claude -p wrapper: command line, env scrubbing, retry, structured_output."""
    calls = []

    def fake_run(cmd, input, capture_output, text, timeout, cwd, env):
        calls.append((cmd, env))
        assert "ANTHROPIC_API_KEY" not in env
        assert cmd[:2] == ["claude", "-p"] and "--json-schema" in cmd and input == "hi"
        if len(calls) == 1:   # first attempt fails, second succeeds
            return subprocess.CompletedProcess(cmd, 1, json.dumps({"is_error": True, "result": "overloaded"}), "")
        return subprocess.CompletedProcess(cmd, 0, json.dumps(
            {"is_error": False, "structured_output": {"ok": True}, "usage": {"input_tokens": 3}}), "")

    with mock.patch("digest.llm.subprocess.run", fake_run), \
         mock.patch("digest.llm.time.sleep"), \
         mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "sk-should-be-removed"}):
        assert llm._json_call("m", "sys", "hi", {"type": "object"}, 10, "low") == {"ok": True}
    assert len(calls) == 2


def test_json_call_auth_fails_fast():
    def fake_run(cmd, input, capture_output, text, timeout, cwd, env):
        return subprocess.CompletedProcess(cmd, 1, json.dumps(
            {"is_error": True, "result": "Not logged in · Please run /login", "api_error_status": None}), "")
    with mock.patch("digest.llm.subprocess.run", fake_run), \
         mock.patch("digest.llm.time.sleep", side_effect=AssertionError("should not retry")):
        try:
            llm._json_call("m", "sys", "hi", {"type": "object"}, 10, "low")
        except RuntimeError as e:
            assert "CLAUDE_CODE_OAUTH_TOKEN" in str(e)
        else:
            raise AssertionError("expected RuntimeError")


def test_gemini_engine():
    segs = [{"title": "Intro", "turns": [{"speaker": "Maya", "text": "Hi " * 10, "style": ""},
                                         {"speaker": "Theo", "text": "Yo " * 10, "style": "wry"}]}]
    hosts = [{"name": "Maya", "gemini_voice": "Kore"}, {"name": "Theo", "gemini_voice": "Charon"}]
    out = ROOT / "output" / "gemini_test.mp3"
    out.parent.mkdir(exist_ok=True)
    with mock.patch.object(tts, "_synthesize", fake_synth), \
         mock.patch.dict("os.environ", {"GEMINI_API_KEY": "x"}):
        dur = tts.render_podcast(segs, hosts, out, model="m", mode="multi_speaker",
                                 title="t", artist="a", engine="gemini")
    assert dur > 0.4 and out.stat().st_size > 1000
    out.unlink()


LATEXML = """<html><body><article class="ltx_document">
<h1 class="ltx_title ltx_title_document">A title</h1><div class="ltx_authors">Some One</div>
<div class="ltx_abstract"><h6 class="ltx_title ltx_title_abstract">Abstract</h6>
<p class="ltx_p">We find <math alttext="M_{p}=5M_{\\oplus}"><mi>junk</mi></math> planets.</p></div>
<section class="ltx_section"><h2 class="ltx_title ltx_title_section">1 Introduction</h2>
<div class="ltx_para"><p class="ltx_p">Intro text<span class="ltx_note ltx_role_footnote">footnote junk</span> here.</p></div>
<section class="ltx_subsection"><h3 class="ltx_title ltx_title_subsection">1.1 Sub</h3>
<div class="ltx_para"><p class="ltx_p">Sub text.</p></div></section>
<figure class="ltx_figure"><img src="x.png"/><figcaption class="ltx_caption">Figure 1: A caption.</figcaption></figure>
<figure class="ltx_table"><figcaption class="ltx_caption">Table 1: Params.</figcaption>
<table class="ltx_tabular"><tr><td>a</td><td>1</td></tr><tr><td>b</td><td>2</td></tr></table></figure>
</section>
<section class="ltx_section"><h2 class="ltx_title ltx_title_section">5 Conclusions</h2>
<div class="ltx_para"><p class="ltx_p">Concluding text.</p></div></section>
<section class="ltx_section"><h2 class="ltx_title ltx_title_section">Acknowledgements</h2><p class="ltx_p">Thanks all.</p></section>
<div class="ltx_acknowledgements">We thank NASA.</div>
<section class="ltx_appendix"><h2 class="ltx_title ltx_title_appendix">Appendix A Details</h2>
<div class="ltx_para"><p class="ltx_p">Appendix text.</p></div></section>
<section class="ltx_bibliography"><h2 class="ltx_title ltx_title_bibliography">References</h2>
<ul><li class="ltx_bibitem">Ref 1</li></ul></section>
</article></body></html>"""


def test_fulltext_extraction():
    blocks = fulltext.html_blocks(LATEXML)
    assert [b.title for b in blocks] == ["Abstract", "1 Introduction", "5 Conclusions", "Appendix A Details"]
    text, _ = fulltext.assemble(blocks, 100_000)
    assert "$M_{p}=5M_{\\oplus}$" in text and "junk" not in text          # math kept as LaTeX
    assert "### 1.1 Sub" in text and "[Figure 1: A caption.]" in text and "a | 1" in text
    for gone in ("footnote junk", "Thanks all", "We thank NASA", "Ref 1", "Some One"):
        assert gone not in text, gone
    assert "Appendix text." in text                                        # room left: appendix kept
    short, _ = fulltext.assemble(blocks, 140)                              # too long: start + conclusions
    assert fulltext.OMITTED.strip() in short and "Concluding text." in short and "Appendix" not in short

    plain = "Intro about plan-\nets.\n" + "Body text. " * 200 + "\nREFERENCES\nRef A 2020\nRef B 2021"
    trimmed, total = fulltext.trim_plain(plain, 100_000)
    assert "planets" in trimmed and "Ref A" not in trimmed and total > len(trimmed)


def test_parse():
    ps = arxiv_feed.parse_feed(FEED, "astro-ph.EP")
    assert len(ps) == 5
    p = ps[0]
    assert p.id == "2612.01001" and p.announce_type == "new"
    assert p.authors == ["A. Researcher", "David Charbonneau", "B. Student"]
    assert "Å" in p.abstract and "R⊕" in p.abstract
    assert ps[1].authors == ["C. Modeler", "D. Theorist"]
    arxiv_feed.mark_watched(ps, ["Robin Wordsworth", "David Charbonneau"])
    assert ps[0].watched == ["David Charbonneau"]
    assert ps[3].watched == []            # Paul Charbonneau is not David
    assert ps[4].watched == ["Robin Wordsworth"]  # middle initial OK
    # Affiliations in parentheses must not hide a watched author (or become extra "authors")
    names = arxiv_feed._split_authors(
        "Tait W. Oberg (Princeton University), David Charbonneau (Harvard, CfA), "
        "R. D. Wordsworth (1 and 2) ((1) SEAS, (2) EPS), Paul Charbonneau")
    assert names == ["Tait W. Oberg", "David Charbonneau", "R. D. Wordsworth", "Paul Charbonneau"], names
    q = arxiv_feed.Paper("x", "t", names, "a", [], "new")
    arxiv_feed.mark_watched([q], ["Robin Wordsworth", "David Charbonneau"])
    assert q.watched == ["David Charbonneau", "Robin Wordsworth"], q.watched


def test_pipeline(tmp_path=None):
    kokoro = FakeKokoro()
    with mock.patch.object(arxiv_feed, "_get", fake_get), \
         mock.patch("digest.arxiv_feed.time.sleep"), \
         mock.patch.object(llm, "_json_call", fake_json_call), \
         mock.patch.object(fulltext, "fetch", fake_fetch), \
         mock.patch.object(tts, "_kokoro_model", lambda: kokoro), \
         mock.patch.object(sys, "argv", ["run.py", "--dry-run", "--force"]):
        assert run.main() == 0
    assert {v for v, _ in kokoro.calls} == {"af_heart", "am_michael"}
    out = ROOT / "output"
    d = json.loads((out / "digest.json").read_text())
    ids = [f["id"] for f in d["featured"]]
    assert ids == ["2612.01001", "2612.01002", "2612.01004", PRIORITY], ids   # priority joins despite 3/10
    src = {f["id"]: f["source"] for f in d["featured"]}
    assert src[NO_FULLTEXT] == "abstract" and src["2612.01001"] == "arXiv HTML", src
    assert "FULL TEXT OF 2612.01001" in READ_PROMPTS["2612.01001"]           # Claude got the full text
    assert "<abstract>" in READ_PROMPTS[NO_FULLTEXT] and "FULL TEXT" not in READ_PROMPTS[NO_FULLTEXT]
    assert all(f["key_results"] and f["caveats"] for f in d["featured"])
    assert all(s["id"] != "2611.09999" for s in d["all_scores"])  # replacement excluded
    assert len(d["all_scores"]) == 4                               # de-duplicated
    html = (out / "digest.html").read_text()
    assert "watched: David Charbonneau" in html and "attached" in html
    assert "priority topic" in html and "Key results" in html and "Caveats:" in html
    assert "read in full" in html and "abstract only: full text unavailable" in html
    assert not any(f["quiet_pick"] for f in d["featured"]) and "quiet-day pick" not in html
    mp3s = list(out.glob("*.mp3"))
    assert mp3s and mp3s[0].stat().st_size > 10_000
    print("pipeline ok:", ids, mp3s[0].name, mp3s[0].stat().st_size, "bytes")


def _test_config(tmp: Path, **selection) -> Path:
    """config.yaml without watched authors or audio, plus selection overrides."""
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text())
    cfg["profile"]["watch_authors"] = []
    cfg["podcast"]["enabled"] = False
    cfg["selection"].update(selection)
    path = tmp / "config.yaml"
    path.write_text(yaml.safe_dump(cfg))
    return path


def _today(y, m, d):
    """Stand-in for run.datetime with a fixed 'now' (7 am on the given day)."""
    class Fixed(_datetime):
        @classmethod
        def now(cls, tz=None):
            return _datetime(y, m, d, 7, 0, tzinfo=tz)
    return Fixed


def test_quiet_day():
    """Nothing clears the bar: the best of the rest are read in full, but never below also_min_score."""
    tmp = Path(tempfile.mkdtemp())
    cfg = _test_config(tmp, featured_min_score=7, also_min_score=5, min_featured=3)
    quiet = {"2612.01001": (6, False), "2612.01002": (5, False), "2612.01004": (4, False), PRIORITY: (3, False)}
    with mock.patch.object(arxiv_feed, "_get", fake_get), \
         mock.patch("digest.arxiv_feed.time.sleep"), \
         mock.patch.object(llm, "_json_call", fake_json_call), \
         mock.patch.object(fulltext, "fetch", fake_fetch), \
         mock.patch.dict(SCORES, quiet, clear=True), \
         mock.patch.object(sys, "argv", ["run.py", "--dry-run", "--force", "--config", str(cfg)]):
        assert run.main() == 0
    d = json.loads((ROOT / "output" / "digest.json").read_text())
    ids = [f["id"] for f in d["featured"]]
    assert ids == ["2612.01001", "2612.01002"], ids        # 4/10 is below also_min_score: not read
    assert all(f["quiet_pick"] for f in d["featured"])
    assert "FULL TEXT OF 2612.01001" in READ_PROMPTS["2612.01001"]
    system, user = PROMPTS["headline"]
    assert "<quiet_day_pick>true</quiet_day_pick>" in user and "quiet day" in system
    html = (ROOT / "output" / "digest.html").read_text()
    assert html.count(">quiet-day pick</span>") == 2 and "scored below your usual bar" in html
    print("quiet day ok:", ids)


def test_sent_once():
    """One digest per arXiv announcement: repeat triggers skip, --force resends, stale feeds are skipped."""
    tmp = Path(tempfile.mkdtemp())
    cfg = _test_config(tmp)
    site = tmp / "site"
    sent = []
    fake_send = lambda subject, html, text, mp3: sent.append(subject)

    def go(*flags, day=(2026, 12, 8)):            # the sample feed is from Tue Dec 8, 2026
        out = io.StringIO()
        with mock.patch.object(arxiv_feed, "_get", fake_get), \
             mock.patch("digest.arxiv_feed.time.sleep"), \
             mock.patch.object(llm, "_json_call", fake_json_call), \
             mock.patch.object(fulltext, "fetch", fake_fetch), \
             mock.patch.object(emailer, "send", fake_send), \
             mock.patch.object(run, "SITE", site), \
             mock.patch.object(run, "datetime", _today(*day)), \
             mock.patch.dict("os.environ", {"GITHUB_ACTIONS": "true"}), \
             mock.patch.object(sys, "argv", ["run.py", "--config", str(cfg), *flags]), \
             contextlib.redirect_stdout(out):
            assert run.main() == 0
        return out.getvalue()

    go()                                                       # morning trigger: sends, records it
    assert len(sent) == 1 and json.loads((site / "sent.json").read_text())["announced"] == "2026-12-08"
    scored = CALLS["scores"]
    notice = go()                                              # second trigger, same announcement
    assert len(sent) == 1 and CALLS["scores"] == scored        # stopped before any Claude call
    assert "::notice title=Already sent::" in notice and "2026-12-08" in notice
    go("--force")                                              # Run workflow button: sends again
    assert len(sent) == 2
    notice = go(day=(2026, 12, 9))                             # feed not updated (holiday): skip
    assert len(sent) == 2 and "::notice title=Nothing to send::" in notice
    print("sent once ok:", len(sent), "emails for 4 triggers")


if __name__ == "__main__":
    test_parse(); print("parse ok")
    test_fulltext_extraction(); print("full-text extraction ok")
    test_json_call(); print("claude -p wrapper ok")
    test_json_call_auth_fails_fast(); print("auth fail-fast ok")
    test_gemini_engine(); print("gemini engine ok")
    test_pipeline()
    test_quiet_day()
    test_sent_once()
