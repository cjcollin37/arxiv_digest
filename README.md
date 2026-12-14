# Daily arXiv digest (email + two-host podcast)

Every weekday morning this pipeline reads the new arXiv listings, picks out the papers that matter for your research, emails you a digest, and narrates a ~10-minute two-host audio briefing.

```
arXiv RSS (astro-ph.EP, .SR, .IM, physics.geo-ph)
   │  ~150–250 new + cross-listed papers/day
   ▼
claude -p (Haiku) ── scores every title + abstract 0–10 against config.yaml
   ▼                  (papers that meet the bar, watched authors and always-feature
   ▼                   topics are featured; at least 2 a day)
arXiv HTML or PDF ── full text of each featured paper
   ▼
claude -p (Sonnet) ── reads each featured paper in full: summary, key results,
   ▼                  methods, caveats, "why it matters for you"
claude -p (Sonnet) ── headline + podcast script, written from those notes
   ▼
Kokoro TTS (local, free) ── two voices → MP3      [or Gemini TTS, optional]
   ▼
Email (MP3 attached)  +  optional private podcast feed on GitHub Pages
```

**Cost: $0 beyond your existing subscriptions.** Claude runs through the Claude Code CLI (`claude -p`) on your Claude subscription, using a token from `claude setup-token`, not on paid API credits. The audio is made by Kokoro-82M, an open-source voice model that runs on the GitHub runner's CPU. GitHub Actions is free for this, including on a private repo (a run takes ~10–15 of the 2,000 free minutes a month).

Each run uses your Claude plan's usage like any Claude Code session: 5–6 Haiku calls to score abstracts, one Sonnet call per featured paper to read it in full (up to ~25k tokens each, usually 2–6 papers a day), and 2 short Sonnet calls to write. Check your usage page after the first few days; `fulltext.max_chars` and `selection.max_featured` are the knobs that matter.

**What is read in full:** every paper is first judged from its title and abstract (reading 150+ full papers a day would be far too much). The papers that meet your criteria (score 7+, a watched author, or an always-feature topic) are then *summarized from their full text*: arXiv's HTML version when there is one, otherwise the PDF. On a quiet day, when fewer than two papers meet the bar, the next best (scoring at least 5) are read in full too, marked "quiet-day pick". References and acknowledgments are dropped, and very long papers keep their opening sections and conclusions. The email marks each paper "read in full", or "abstract only" in the rare case neither version could be read.

---

## Set up your own copy (about 20 minutes, all in the browser except step 3)

You need: a GitHub account, a Claude subscription (Pro, Max, Team or Enterprise), a Gmail account to send from, and Claude Code installed on your computer (only for step 3).

### 1. Copy the repository
Click **Use this template → Create a new repository** at the top of this repo's GitHub page. Name it anything. Choose **Public** if you want the podcast feed (GitHub Pages is free only for public repos); private is fine for email only.

### 2. Describe yourself in `config.yaml`
In your new repo, open `config.yaml` and click the pencil icon to edit it in the browser:
- Replace `profile` (name, summary, topic tiers, `watch_authors`) with your own. This is the ranking rubric, so be specific. The podcast greets you by the first word of `name`.
- Adjust `arxiv.categories` if you follow other listings.
- Commit the change.

### 3. Make a Claude token
Open the **Terminal** app (a real terminal: this won't work from inside a Claude Code chat) and run:

```bash
claude setup-token
```

Log in when the browser opens. If it shows a code, paste it back into Terminal. Terminal then prints a long token starting with `sk-ant-oat`. Copy all of it. If it wraps onto several lines, that's fine.

The token is tied to *your* Claude subscription and lasts a year. Don't share it.

### 4. Make a Gmail app password
1. Turn on 2-Step Verification for the Gmail account that will send the digest.
2. Create an app password at <https://myaccount.google.com/apppasswords>. It's 16 characters; use it instead of your normal password.

### 5. Add the secrets: one secret per value
In your repo: **Settings → Secrets and variables → Actions → Secrets tab → New repository secret**. Create each of these as a *separate* secret. Put the name in the **Name** box and only the value in the **Secret** box (no `NAME: value` lines):

| Name | Secret |
|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | the token from step 3 |
| `SMTP_USER` | the sending Gmail address |
| `SMTP_PASSWORD` | the app password from step 4 |
| `EMAIL_TO` | where the digest should arrive (optional; defaults to `SMTP_USER`) |

Do **not** add an `ANTHROPIC_API_KEY`. It would override your subscription and be billed.

### 6. Allow the workflow to publish
**Settings → Actions → General → Workflow permissions → Read and write permissions → Save.**

### 7. Test it
Open the **Actions** tab, click **Daily arXiv digest** on the left (approve enabling workflows if GitHub asks), then **Run workflow**. It takes about 5–15 minutes, and the first run is slower because it downloads the voice model. The digest lands in your inbox.

If it fails, open the run: the first step reports how many characters each secret has (never the values), and a red box at the top gives the reason.

To make it run by itself every weekday morning, set up the morning trigger (step 9). The workflow doesn't use GitHub's built-in scheduler: on the original repo it ran about 17 hours late.

### 8. Optional: get the podcast in Apple Podcasts / Overcast
After the first successful run:
1. **Settings → Pages**: Source **Deploy from a branch**, branch **`gh-pages`**, folder **`/ (root)`**, **Save**.
2. A minute later, your feed is at `https://<your-github-username>.github.io/<repo-name>/feed.xml`.
3. **Apple Podcasts:** Library → ⋯ → *Follow a Show by URL*. **Overcast / Pocket Casts:** Add podcast → paste the URL.

The feed is unlisted (marked so directories won't index it), but anyone with the URL can listen. Change the show name in `podcast.feed.title` and the artwork in `assets/` (see `assets/make_cover.py`).

### 9. Morning trigger
A free external timer starts the workflow each weekday morning, through the same API as the **Run workflow** button. Each arXiv announcement is sent only once: if its digest already went out (say you clicked **Run workflow** earlier), the run stops after about a minute.

**a. Make a GitHub token that can only start this workflow.** Go to <https://github.com/settings/personal-access-tokens/new>:
- Token name: `arxiv digest trigger`. Expiration: the longest option offered (note the date).
- Repository access: **Only select repositories** → your digest repo.
- Permissions → Repository permissions → **Actions: Read and write**. Leave everything else at "No access".
- **Generate token** and copy it (starts with `github_pat_`).

**b. Create the timer.** Sign up free at <https://cron-job.org>, then **Create cronjob**:
- **URL:** `https://api.github.com/repos/<github-username>/<repo-name>/actions/workflows/daily.yml/dispatches`
- **Schedule:** custom, Monday–Friday at 5:20 and 7:20 am, time zone your own (e.g. `America/Chicago`), so it stays put through daylight saving changes. The 7:20 call is a free retry: if the 5:20 run already sent the digest, it stops after a minute; if that run failed, or arXiv's feed was late, it tries again.
- **Advanced** tab:
  - Request method: **POST**
  - Headers (one per line):
    - `Accept: application/vnd.github+json`
    - `Authorization: Bearer github_pat_...` (your token)
    - `Content-Type: application/json`
  - Request body: `{"ref":"main","inputs":{"force":"false","automated":"true"}}`
- Save, then press **Test run**. A `204` response means GitHub accepted it, and a run appears in the Actions tab within seconds. On a weekday morning the digest arrives a few minutes later. At other times (evenings, weekends) the run ends in about a minute without sending, and the note at the top of the run says why. `401` means a wrong or expired token; `404` means a wrong URL, or a token without access to this repo.

cron-job.org can also email you when a call fails; turn that on in the job's notification settings.

When the token expires, make a new one and paste it into the cron-job.org header.

---

## Voices: Kokoro vs Gemini

| | Kokoro (default) | Gemini TTS |
|---|---|---|
| Cost | free, runs on the runner | free tier (a handful of requests/day), or Google Developer Program credits |
| Setup | nothing | `GEMINI_API_KEY` from <https://aistudio.google.com/apikey> |
| Sound | clear, natural voices; reads line by line, flatter delivery | conversational two-host dialogue, follows style directions, closest to NotebookLM |
| Limits | none | free tier may refuse once the daily quota is used up |

To switch, set `podcast.tts_engine: gemini` and add the `GEMINI_API_KEY` secret. Voices are set per host (`kokoro_voice`, `gemini_voice`). You can audition Kokoro voices locally, or Gemini voices in Google AI Studio.

## Tuning

| Want to… | Change |
|---|---|
| See more or fewer papers | `selection.featured_min_score` / `max_featured` |
| Track a collaborator or competitor | add them to `profile.watch_authors` (their papers are always featured) |
| Never miss a topic | add it to `profile.always_feature` (any paper whose main subject it is gets featured, flagged "priority topic") |
| Get more (or no) full-text summaries on quiet days | `selection.min_featured` (default 2; papers below `also_min_score` are never read) |
| Read less (or more) of each paper | `fulltext.max_chars` (default 100,000 characters, about 25k tokens) |
| Scan more listings | add to `arxiv.categories` (e.g. `physics.ao-ph`, `physics.chem-ph`) |
| Longer or shorter audio | `podcast.target_minutes` |
| Faster or slower speech (Kokoro) | `podcast.kokoro_speed` |
| Different voices | `podcast.hosts[].kokoro_voice` / `gemini_voice` |
| Email only | `podcast.enabled: false` |

To see *why* something was or wasn't picked, download the run artifact and open `digest.json`. It lists every paper's score, priority flag and one-line reason, plus the full notes for each featured paper. If papers you care about keep scoring low, add a more specific line to the right tier in `profile`.

## Running locally

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt   # also needs ffmpeg and the claude CLI
.venv/bin/python run.py --dry-run --force   # uses your normal `claude` login; writes output/, sends nothing
.venv/bin/python tests/test_offline.py      # offline test with mocked Claude/TTS/arXiv
```

## Troubleshooting

- **"Claude Code is not logged in" / 401 in the log:** the `CLAUDE_CODE_OAUTH_TOKEN` secret is missing or expired. Run `claude setup-token` again.
- **Usage-limit errors:** the run hit your plan's usage limits (for example, after a heavy day of interactive use). It retries a few times and then fails without sending. Lower `max_featured`, `fulltext.max_chars` or `target_minutes`, or switch `models.writer` to Haiku.
- **No email on a weekday:** arXiv doesn't announce on some holidays. The log will say the feed is stale, and nothing is sent.
- **Gmail login error:** you need an app password (step 3), not your account password.
- **Audio failed but email arrived:** the email says so, and the run log shows the TTS error. The digest is never held back by audio problems.
- **A run ended after about a minute and sent nothing:** open it; the note at the top says why: no arXiv announcement that day (weekends, holidays), or that announcement's digest already went out. To send it anyway, use **Run workflow** (its *force* box is ticked by default).
- **No email in the morning, no run in the Actions tab:** the trigger didn't fire. Check the cron-job.org job's history (it shows each call's response code) and whether the GitHub token has expired.
- **Model names change:** models are set in `config.yaml` (`models.*`), so updating is a one-line edit. Aliases like `haiku` and `sonnet` also work.

## Files

```
run.py                     orchestration and CLI flags
config.yaml                your profile, categories, thresholds, voices
digest/arxiv_feed.py       RSS fetch, parsing, de-duplication, watched-author matching
digest/llm.py              Claude prompts, structured-output schemas, the `claude -p` wrapper
digest/fulltext.py         full text from arXiv HTML (or PDF), cleaned and trimmed
digest/tts.py              Kokoro (local) and Gemini TTS, WAV joining, MP3 encoding
digest/emailer.py          HTML/text email and SMTP
digest/podcast_feed.py     RSS podcast feed and episode pruning
digest/texclean.py         LaTeX → Unicode for titles and abstracts
.github/workflows/daily.yml  the workflow (started by the morning trigger or Run workflow)
```
