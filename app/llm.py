"""LLM scoring against the taste profile, and nightly self-reconfiguration.

Providers (NEWS_LLM_PROVIDER):
  claude  (default) — local `claude -p` print mode, uses the machine's Claude login
  openai            — OpenAI chat completions API, needs $OPENAI_API_KEY
"""
import json
import logging
import os
import re
import subprocess

import httpx

from . import db

log = logging.getLogger("news.llm")

PROVIDER = os.environ.get("NEWS_LLM_PROVIDER", "claude")
OPENAI_MODEL = os.environ.get("NEWS_LLM_MODEL", "gpt-5-mini")
CLAUDE_MODEL = os.environ.get("NEWS_CLAUDE_MODEL", "")  # reflection; empty = CLI default
CLAUDE_SCORE_MODEL = os.environ.get("NEWS_CLAUDE_SCORE_MODEL", "sonnet")  # fast batch scoring
API_KEY = os.environ.get("OPENAI_API_KEY", "")


def headless_env() -> dict:
    """Environment for spawned `claude -p` runs.

    `claude -p` loads the user's plugins, including the Telegram channel. A
    second Telegram poller on the same bot token kicks the interactive
    session's poller off (Telegram allows one getUpdates consumer per bot).
    Pointing the plugin at an empty state dir means it finds no token and
    exits immediately.
    """
    return {**os.environ, "TELEGRAM_STATE_DIR": "/nonexistent/news-reader-no-telegram"}


# Flags shared by every headless run. Prompts carry untrusted feed text, so
# no run gets MCP servers, slash commands or a saved session.
CLAUDE_BASE = [
    "claude", "-p", "--output-format", "text",
    "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence",
]


API_URL = "https://api.openai.com/v1/chat/completions"

BATCH = 25


def available() -> bool:
    if PROVIDER == "openai":
        return bool(API_KEY)
    return True  # claude CLI presence is checked at call time


def _extract_json(text: str) -> str:
    """Pull the first JSON object out of a possibly chatty/fenced response."""
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.MULTILINE).strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("no JSON object in response")
    return text[start : end + 1]


def _claude(system: str, user: str, model: str = "") -> str:
    """One-shot `claude -p` call: prompt over stdin, plain text out.

    Scoring, dedupe and reflection only need text in and JSON out, so all
    tools are disabled: an injected feed item cannot read files or run commands.
    """
    cmd = CLAUDE_BASE + ["--tools", ""]
    if model:
        cmd += ["--model", model]
    prompt = f"{system}\n\n---\n\n{user}\n\nRespond with the JSON object only, no prose."
    proc = subprocess.run(
        cmd, input=prompt, capture_output=True, text=True, timeout=300,
        env=headless_env(),
    )
    if proc.returncode != 0:
        raise RuntimeError(f"claude -p failed: {proc.stderr[:300]}")
    return proc.stdout


def _openai(system: str, user: str) -> str:
    r = httpx.post(
        API_URL,
        headers={"Authorization": f"Bearer {API_KEY}"},
        json={
            "model": OPENAI_MODEL,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "response_format": {"type": "json_object"},
        },
        timeout=120,
    )
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]


def _complete_json(system: str, user: str, claude_model: str = "") -> dict:
    if PROVIDER == "openai":
        raw = _openai(system, user)
    else:
        raw = _claude(system, user, model=claude_model)
    return json.loads(_extract_json(raw))


SCORE_SYSTEM = """\
You score news items for one specific reader. You are given their taste profile
and a list of items. For each item return a relevance score 0-100
(100 = drop everything and read this; 50 = mildly interesting; 0 = noise for this reader)
and a very short reason (max 12 words, plain language, in English).
Judge substance, not headline drama. Penalize clickbait and duplicates of well-worn stories.
Return JSON: {"scores": [{"id": <item id>, "score": <int>, "reason": "<why>"}, ...]}
Include every item exactly once."""


def score_pending(limit: int = 200) -> int:
    """Score unscored items in batches. Returns number scored."""
    if not available():
        return 0
    con = db.connect()
    profile = db.get_profile(con)
    rows = con.execute(
        "SELECT i.id, i.title, i.summary, s.name AS source FROM items i "
        "JOIN sources s ON s.id = i.source_id "
        "WHERE i.score IS NULL ORDER BY i.id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    scored = 0
    for start in range(0, len(rows), BATCH):
        batch = rows[start : start + BATCH]
        items_txt = "\n".join(
            f'[{r["id"]}] ({r["source"]}) {r["title"]} — {r["summary"][:200]}' for r in batch
        )
        try:
            data = _complete_json(
                SCORE_SYSTEM,
                f"TASTE PROFILE:\n{profile}\n\nITEMS:\n{items_txt}",
                claude_model=CLAUDE_SCORE_MODEL,
            )
            with con:
                for s in data.get("scores", []):
                    con.execute(
                        "UPDATE items SET score = ?, reason = ? WHERE id = ? AND score IS NULL",
                        (max(0, min(100, int(s["score"]))), s.get("reason", ""), s["id"]),
                    )
                    scored += 1
        except Exception:
            log.exception("scoring batch failed")
            db.set_meta(con, "last_error", f"score batch failed at {db.now()} UTC")
            continue
    if rows and scored:
        db.set_meta(con, "last_score_ok", db.now())
    con.close()
    return scored


DEDUPE_SYSTEM = """\
You cluster news items that cover the SAME underlying story or event
(e.g. five outlets reporting the same incident, release, or announcement).
Items about the same broad topic but different stories/angles are NOT duplicates:
an incident report and a later regulatory response are different stories.
You get a list of items as [id] (source) title.
Return JSON: {"groups": [[id, id, ...], ...]} — only groups with 2 or more items
covering the same story. Items that are unique must not appear at all."""


def dedupe(days: int = 2) -> int:
    """Cluster same-story items; keep the best as canonical. Returns items folded."""
    if not available():
        return 0
    con = db.connect()
    rows = con.execute(
        "SELECT i.id, i.title, i.score, s.name AS source FROM items i "
        "JOIN sources s ON s.id = i.source_id "
        "WHERE i.hidden = 0 AND i.dup_of IS NULL AND i.score >= 40 "
        "AND i.fetched_at > datetime('now', ?) ORDER BY i.id",
        (f"-{days} days",),
    ).fetchall()
    if len(rows) < 2:
        con.close()
        return 0
    items_txt = "\n".join(f'[{r["id"]}] ({r["source"]}) {r["title"]}' for r in rows)
    folded = 0
    try:
        data = _complete_json(DEDUPE_SYSTEM, f"ITEMS:\n{items_txt}", claude_model=CLAUDE_SCORE_MODEL)
        by_id = {r["id"]: r for r in rows}
        with con:
            for group in data.get("groups", []):
                members = [by_id[i] for i in group if i in by_id]
                if len(members) < 2:
                    continue
                canonical = max(members, key=lambda r: (r["score"] or 0))
                for m in members:
                    if m["id"] != canonical["id"]:
                        con.execute(
                            "UPDATE items SET dup_of = ? WHERE id = ?",
                            (canonical["id"], m["id"]),
                        )
                        folded += 1
    except Exception:
        log.exception("dedupe failed")
    con.close()
    return folded


REFLECT_SYSTEM = """\
You maintain a reader's taste profile for a personal news reader.
You get the current profile and their recent explicit feedback. There are three signals:
👍 INTERESTED — topic and article both hit; strengthen this interest.
👌 TOPIC YES, ARTICLE NO — the topic belongs in the profile, but this particular
article wasn't worth reading (too shallow, duplicate, wrong angle, churn).
Keep or strengthen the topic, but capture what made the article skippable
so scoring can penalize that style of coverage.
👎 NOT INTERESTED — neither topic nor article; weaken or add to dislikes.
Rewrite the profile so future scoring matches their taste better:
strengthen patterns confirmed by feedback, weaken or remove guesses that were contradicted,
and add newly visible interests. Be specific (topics, angles, sources, depth) not generic.
Keep it under 250 words, plain text, same overall structure
(a short intro line, Interests, Dislikes). It must remain human-readable —
the reader can inspect and edit it. Return JSON: {"profile": "<new profile text>"}"""


def reflect() -> bool:
    """Rewrite the taste profile from unconsumed feedback. Returns True if updated."""
    if not available():
        return False
    con = db.connect()
    fb = con.execute(
        "SELECT f.id, f.verdict, i.title, i.summary, s.name AS source "
        "FROM feedback f JOIN items i ON i.id = f.item_id "
        "JOIN sources s ON s.id = i.source_id WHERE f.reflected = 0 ORDER BY f.id"
    ).fetchall()
    if len(fb) < 3:  # not enough signal to bother
        con.close()
        return False
    profile = db.get_profile(con)
    labels = {1: "👍 INTERESTED", 0: "👌 TOPIC YES, ARTICLE NO", -1: "👎 NOT INTERESTED"}
    fb_txt = "\n".join(
        f'{labels.get(r["verdict"], "👎 NOT INTERESTED")}: '
        f'({r["source"]}) {r["title"]} — {r["summary"][:150]}'
        for r in fb
    )
    try:
        data = _complete_json(
            REFLECT_SYSTEM,
            f"CURRENT PROFILE:\n{profile}\n\nRECENT FEEDBACK:\n{fb_txt}",
            claude_model=CLAUDE_MODEL,
        )
        new_profile = data["profile"].strip()
        if not new_profile:
            con.close()
            return False
        db.set_profile(con, new_profile)
        with con:
            con.execute(
                "UPDATE feedback SET reflected = 1 WHERE id IN (%s)"
                % ",".join(str(r["id"]) for r in fb)
            )
        db.set_meta(con, "last_reflect", db.now())
        con.close()
        return True
    except Exception:
        log.exception("reflection failed")
        con.close()
        return False
