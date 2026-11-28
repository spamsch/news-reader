# news-reader

A personal news reader where an LLM does the editing. Feeds come in over RSS,
every item gets scored 0–100 against a taste profile written in plain prose,
and the front page looks like a newspaper instead of a timeline. The profile
rewrites itself from your votes. At night it researches and writes long-form
deep-dive articles about whatever mattered that day.

Built for one reader. No accounts, no cloud, one SQLite file.

## How it works

**Scoring.** An hourly loop fetches all enabled RSS sources and hands new items
to `claude -p` (Sonnet) in batches. Each item gets a 0–100 relevance score
against the taste profile — a freeform text document, not a keyword list. Thin
summaries (Hacker News and Lobsters boilerplate) are enriched first with real
article text and an og:image via trafilatura.

**Feedback.** Three buttons per item: 👍 more of this, 👌 right topic but this
article wasted my time, 👎 wrong topic entirely. That distinction is the point —
most rating systems can't express "good call, bad article."

**Reflection.** Nightly (and on demand) the LLM reads your recent votes and
rewrites the taste profile itself. You can also edit the profile directly at
`/profile` — it's just text.

**Deep dives.** From 03:00 the server writes four German long-form articles
(1800–3000 words) via `claude -p` with live web research: tech, global news,
wellbeing/resilience, and China. Each is grounded in the day's top feed items,
cites its sources, embeds inline SVG charts where they help, and follows a
writing-style contract that bans corporate prose. Prior titles are injected so
every night takes a fresh angle. Reader wishes (a small text box on `/dives`)
steer the next run and are consumed once used.

**Front page.** Lead story, tier, grid — ranked by score. Category tabs for
All/Tech/News (`?cat=`). Eager images with `referrerpolicy="no-referrer"`.

## Running it

Requires Python 3.12+, [uv](https://docs.astral.sh/uv/), and the
[Claude Code CLI](https://docs.anthropic.com/en/docs/claude-code) logged in
(scoring and dives shell out to `claude -p`).

```bash
uv run uvicorn app.main:app --host 127.0.0.1 --port 8712
```

Open http://127.0.0.1:8712, add sources under `/sources`, write a first taste
profile under `/profile`, done. The database (`news.db`) is created on first
start.

### Configuration

| Variable | Default | Purpose |
|---|---|---|
| `NEWS_LLM_PROVIDER` | `claude` | `claude` (CLI) or `openai` (API fallback) |
| `NEWS_CLAUDE_SCORE_MODEL` | `sonnet` | model for batch scoring |
| `NEWS_CLAUDE_MODEL` | CLI default | model for reflection |
| `NEWS_CLAUDE_DIVE_MODEL` | CLI default | model for deep-dive research runs |
| `NEWS_DATA_DIR` | repo root | directory for `news.db` and `portfolio.md` |
| `NEWS_ALLOWED_ORIGINS` | (none) | extra origins allowed to POST, comma-separated; same-origin always works |
| `NEWS_LLM_MODEL` | `gpt-5-mini` | model when provider is `openai` |
| `OPENAI_API_KEY` | — | only needed for the openai provider |

### Run as a service (macOS)

launchd keeps it alive and restarts it on reboot. Example
`~/Library/LaunchAgents/com.example.news-reader.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.example.news-reader</string>
  <key>ProgramArguments</key>
  <array>
    <string>/path/to/uv</string>
    <string>run</string><string>uvicorn</string><string>app.main:app</string>
    <string>--host</string><string>127.0.0.1</string>
    <string>--port</string><string>8712</string>
  </array>
  <key>WorkingDirectory</key><string>/path/to/news-reader</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>/path/to/news-reader/server.log</string>
  <key>StandardErrorPath</key><string>/path/to/news-reader/server.log</string>
</dict>
</plist>
```

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.news-reader.plist
```

Prefer `tailscale serve --https=8712 http://127.0.0.1:8712` over binding to `0.0.0.0`.

### Security model

The reader feeds untrusted text (RSS items, fetched articles, web pages) to
`claude -p`, so the model runs are locked down:

- Scoring, dedupe and reflection run with `--tools ""`: no tools at all, text
  in, JSON out.
- Deep dives run with `--tools WebSearch,WebFetch` and `--permission-mode
  dontAsk`. The model can research the web but has no shell and no file access.
- All runs use `--strict-mcp-config --disable-slash-commands
  --no-session-persistence`.
- Dive HTML is model output and is sanitized with `nh3` (allowlist of the tags
  the prompt asks for plus a small SVG subset) when stored and when rendered.
- Every response carries a CSP without inline scripts; htmx is vendored in
  `app/static`, not loaded from a CDN.
- Feed, item and image URLs must be `http(s)`. `javascript:` links and local
  feed paths are dropped.
- POSTs from other origins are rejected (`Sec-Fetch-Site` / `Origin` check),
  including other ports on the same host.

There is no login. Run it on localhost or behind a private network
(Tailscale `serve`, for example).

### Run as a service (Linux)

Run it as its own user with the data outside the checkout, for example
`NEWS_DATA_DIR=/var/lib/news-reader` and `TZ=Europe/Berlin` (the nightly dives
start at 03:00 local time). `claude -p` authenticates with
`CLAUDE_CODE_OAUTH_TOKEN` from `claude setup-token`.

## Endpoints

| Route | What |
|---|---|
| `/` | front page (`?cat=tech\|news`) |
| `/sources` | manage RSS sources |
| `/profile` | view/edit taste profile, trigger reflection |
| `/dives` | deep-dive archive, wishes, manual generation |
| `POST /refresh` | fetch + score now |
| `/api/status` | JSON health and headline summary for dashboards |

## Stack

FastAPI, SQLite (stdlib `sqlite3`), Jinja2 + htmx, feedparser, trafilatura.
No JS build, no ORM, no queue. The background loop is one asyncio task.
