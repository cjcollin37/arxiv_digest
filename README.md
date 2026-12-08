# Daily arXiv digest (email + two-host podcast)

Every weekday morning this pipeline reads the new arXiv listings, picks out the papers that matter for your research, emails you a digest, and narrates a ~10-minute two-host audio briefing.

```
arXiv RSS (astro-ph.EP, .SR, .IM, physics.geo-ph)
   │  ~150–250 new + cross-listed papers/day
   ▼
claude -p (Haiku) ── scores every abstract 0–10 against config.yaml
   ▼
claude -p (Sonnet) ── writes summaries + "why it matters for you" + podcast script
   ▼
Kokoro TTS (local, free) ── two voices → MP3      [or Gemini TTS, optional]
   ▼
Email (MP3 attached)  +  optional private podcast feed on GitHub Pages
```

**Cost: $0 beyond your existing subscriptions.** Claude runs through the Claude Code CLI (`claude -p`) on your Claude subscription, using a token from `claude setup-token`, not on paid API credits. The audio is made by Kokoro-82M, an open-source voice model that runs on the GitHub runner's CPU. GitHub Actions is free for this, including on a private repo (a run takes ~10–15 of the 2,000 free minutes a month).

Each run uses your Claude plan's usage like any Claude Code session. That's 5–6 Haiku calls to score abstracts plus 2 Sonnet calls to write. It's small, but check your usage page after the first few days.

---

## Setup (about 20 minutes)

### 1. Create the repository
Create a new GitHub repository (e.g. `arxiv-digest`) and push these files, including `.github/workflows/daily.yml`.

*Public or private?* Either works for email. The podcast feed (step 6) uses GitHub Pages, which on a free account needs a **public** repo. Your tokens stay private either way because they live in encrypted secrets. The only personal thing in a public repo is `config.yaml` (your research interests).

### 2. Make a Claude subscription token
On your own machine, run:

```bash
claude setup-token
```

It opens a browser login and prints a long-lived (one-year) token. It needs a Pro, Max, Team or Enterprise plan. Save the token as the `CLAUDE_CODE_OAUTH_TOKEN` secret (step 4). When it expires, run the command again and update the secret.

### 3. Set up the sending email account
Use a Gmail account you control:
1. Turn on 2-Step Verification for the Google account.
2. Create an app password at <https://myaccount.google.com/apppasswords>.
3. Use that 16-character password as `SMTP_PASSWORD` below (not your normal password).

You can send *to* any address, such as your UChicago email.

### 4. Add repository secrets
Go to **Settings → Secrets and variables → Actions → New repository secret** and add:

| Secret | Value |
|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | the token from `claude setup-token` |
| `SMTP_USER` | the sending Gmail address |
| `SMTP_PASSWORD` | the Gmail app password |
| `EMAIL_TO` | where the digest goes (defaults to `SMTP_USER`) |
| `ARXIV_CONTACT_EMAIL` | optional; the contact address arXiv asks bots to send (defaults to `EMAIL_TO`) |
| `GEMINI_API_KEY` | optional; only for `tts_engine: gemini` |
| `SMTP_HOST`, `SMTP_PORT` | optional; default `smtp.gmail.com` / `465` |

Do **not** add an `ANTHROPIC_API_KEY` secret. If one is set, it overrides the subscription and gets billed.

### 5. Test
- Read through `profile` in `config.yaml`. This is the ranking rubric, so the better it describes you, the better the picks.
- Go to the **Actions** tab, choose **Daily arXiv digest → Run workflow**. The "force" box is ticked by default so a test works at any time on a weekday. (arXiv's feeds are empty on weekends, so a weekend test finds nothing to send.)
- A digest should land in your inbox in ~10–15 minutes. The first run also downloads the ~350 MB voice model, which is cached afterwards. Each run saves its outputs (HTML, script, MP3, every paper's score) as a downloadable artifact on the run page for 7 days.

After that it runs automatically Monday–Friday at 11:30 UTC (5:30 am Chicago time in winter, 6:30 am in summer). GitHub's scheduler can run late by a few minutes to an hour at busy times.

### 6. Optional: subscribe in your podcast app
1. In `config.yaml`, set `podcast.feed.enabled: true` and `site_url: https://<your-username>.github.io/<repo-name>`.
2. Run the workflow once by hand. It creates a `gh-pages` branch.
3. In **Settings → Pages**, set Source to *Deploy from a branch*, branch `gh-pages`, folder `/ (root)`.
4. Within a minute or two, `https://<your-username>.github.io/<repo-name>/feed.xml` is live. Add it in your podcast app:
   - **Apple Podcasts:** Library → ⋯ → *Follow a Show by URL*
   - **Overcast / Pocket Casts:** Add podcast → paste the URL

The feed keeps the last 15 episodes. It's unlisted and marked `itunes:block` so directories won't index it, but anyone with the URL could listen.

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
| Scan more listings | add to `arxiv.categories` (e.g. `physics.ao-ph`, `physics.chem-ph`) |
| Longer or shorter audio | `podcast.target_minutes` |
| Faster or slower speech (Kokoro) | `podcast.kokoro_speed` |
| Different voices | `podcast.hosts[].kokoro_voice` / `gemini_voice` |
| Email only | `podcast.enabled: false` |

To see *why* something was or wasn't picked, download the run artifact and open `digest.json`. It lists every paper's score and one-line reason. If papers you care about keep scoring low, add a more specific line to the right tier in `profile`.

## Running locally

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt   # also needs ffmpeg and the claude CLI
.venv/bin/python run.py --dry-run --force   # uses your normal `claude` login; writes output/, sends nothing
.venv/bin/python tests/test_offline.py      # offline test with mocked Claude/TTS/arXiv
```

## Troubleshooting

- **"Claude Code is not logged in" / 401 in the log:** the `CLAUDE_CODE_OAUTH_TOKEN` secret is missing or expired. Run `claude setup-token` again.
- **Usage-limit errors:** the run hit your plan's usage limits (for example, after a heavy day of interactive use). It retries a few times and then fails without sending. Lower `max_featured` or `target_minutes`, or switch `models.writer` to Haiku.
- **No email on a weekday:** arXiv doesn't announce on some holidays. The log will say the feed is stale, and nothing is sent.
- **Gmail login error:** you need an app password (step 3), not your account password.
- **Audio failed but email arrived:** the email says so, and the run log shows the TTS error. The digest is never held back by audio problems.
- **Workflow stopped running:** GitHub disables scheduled workflows in repositories with no activity for 60 days and emails you first. Re-enable it from the Actions tab with one click.
- **Model names change:** models are set in `config.yaml` (`models.*`), so updating is a one-line edit. Aliases like `haiku` and `sonnet` also work.

## Files

```
run.py                     orchestration and CLI flags
config.yaml                your profile, categories, thresholds, voices
digest/arxiv_feed.py       RSS fetch, parsing, de-duplication, watched-author matching
digest/llm.py              Claude prompts, structured-output schemas, the `claude -p` wrapper
digest/tts.py              Kokoro (local) and Gemini TTS, WAV joining, MP3 encoding
digest/emailer.py          HTML/text email and SMTP
digest/podcast_feed.py     RSS podcast feed and episode pruning
digest/texclean.py         LaTeX → Unicode for titles and abstracts
.github/workflows/daily.yml  the weekday schedule
```
