"""Feed fetching: pull active sources, insert new items."""
import html
import logging
import re
import time

import feedparser

from . import db
from .sanitize import safe_url

log = logging.getLogger("news.fetch")


BOILERPLATE = re.compile(
    r"(Article URL:|Comments URL:|Points:\s*\d+|#\s*Comments:\s*\d+|https?://news\.ycombinator\.com)"
)


def _clean(text: str, limit: int = 700) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(re.sub(r"\s+", " ", text)).strip()
    return text[:limit]


def _strip_title(text: str, title: str) -> str:
    """Drop a leading repeat of the article title from extracted page text."""
    if not text or not title:
        return text
    # normalize both sides for a fuzzy prefix match
    norm = lambda s: re.sub(r"[^a-z0-9]+", "", s.lower())
    nt, nx = norm(title), norm(text[: len(title) + 20])
    if nt and nx.startswith(nt):
        # cut original text at the character position where the title ends
        consumed = 0
        matched = 0
        for i, ch in enumerate(text):
            if re.match(r"[a-zA-Z0-9]", ch):
                matched += 1
            consumed = i + 1
            if matched >= len(nt):
                break
        return text[consumed:].lstrip(" -–—:|.").strip()
    return text


def _image_from_entry(e) -> str:
    """Best-effort image URL from a feed entry."""
    for m in list(e.get("media_content", [])) + list(e.get("media_thumbnail", [])):
        u = safe_url(m.get("url", ""))
        if u:
            return u
    for enc in e.get("enclosures", []):
        if enc.get("type", "").startswith("image") and safe_url(enc.get("href", "")):
            return enc["href"].strip()
    m = re.search(r'<img[^>]+src=["\'](https?://[^"\']+)', e.get("summary", ""))
    return m.group(1) if m else ""


OG_IMAGE = re.compile(
    r'<meta[^>]+(?:property|name)=["\']og:image(?::url)?["\'][^>]+content=["\'](https?://[^"\']+)["\']'
    r'|<meta[^>]+content=["\'](https?://[^"\']+)["\'][^>]+(?:property|name)=["\']og:image(?::url)?["\']',
    re.I,
)


def _image_from_html(html_text: str) -> str:
    m = OG_IMAGE.search(html_text or "")
    if m:
        return (m.group(1) or m.group(2) or "").strip()
    return ""


def _clean_summary(text: str) -> str:
    """Clean a feed summary; drop aggregator boilerplate (HN, Lobsters)."""
    text = _clean(text)
    if BOILERPLATE.search(text):
        return ""
    return text


def enrich_pending(limit: int = 60, min_len: int = 120) -> int:
    """Fetch article pages for items with thin summaries and extract readable text."""
    import trafilatura

    con = db.connect()
    rows = con.execute(
        "SELECT id, link, title FROM items WHERE (LENGTH(summary) < ? OR image = '') "
        "AND enriched = 0 AND hidden = 0 ORDER BY id DESC LIMIT ?",
        (min_len, limit),
    ).fetchall()
    done = 0
    for r in rows:
        text, image = "", ""
        try:
            downloaded = trafilatura.fetch_url(r["link"])
            if downloaded:
                extracted = trafilatura.extract(
                    downloaded, include_comments=False, include_tables=False
                )
                text = _strip_title(_clean(extracted or ""), r["title"])
                image = _image_from_html(downloaded)
        except Exception:
            log.warning("enrich failed for item %s", r["id"], exc_info=True)
        with con:
            con.execute(
                "UPDATE items SET enriched = 1, "
                "summary = CASE WHEN LENGTH(?) > LENGTH(summary) THEN ? ELSE summary END, "
                "image = CASE WHEN image = '' THEN ? ELSE image END "
                "WHERE id = ?",
                (text, text, image, r["id"]),
            )
        done += 1
    con.close()
    return done


def fetch_all() -> int:
    """Fetch all active sources. Returns number of new items."""
    con = db.connect()
    sources = con.execute("SELECT * FROM sources WHERE active = 1").fetchall()
    new = 0
    for src in sources:
        if not safe_url(src["url"]):
            log.warning("skipping source %s: not an http(s) URL", src["id"])
            continue
        try:
            feed = feedparser.parse(src["url"])
        except Exception:
            log.warning("feed %s failed", src["url"], exc_info=True)
            continue
        for e in feed.entries[:40]:
            guid = e.get("id") or e.get("link")
            link = safe_url(e.get("link", ""))
            if not guid or not e.get("title") or not link:
                continue
            published = ""
            for key in ("published_parsed", "updated_parsed"):
                if e.get(key):
                    published = time.strftime("%Y-%m-%d %H:%M:%S", e[key])
                    break
            try:
                with con:
                    cur = con.execute(
                        "INSERT OR IGNORE INTO items (source_id, guid, title, link, summary, published, image) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            src["id"],
                            guid,
                            _clean(e["title"], 300),
                            link,
                            _clean_summary(e.get("summary", "")),
                            published,
                            _image_from_entry(e),
                        ),
                    )
                    new += cur.rowcount
            except Exception:
                log.warning("insert failed for %s", guid, exc_info=True)
                continue
    db.set_meta(con, "last_fetch_ok", db.now())
    con.close()
    return new


HOT_FEED = "https://hnrss.org/frontpage?points=250"   # front-page stories above 250 points, with their counts (a larger count makes hnrss answer 502)


def fetch_hot() -> int:
    """Refresh the much-discussed Hacker News stories and their point and comment counts. Returns rows seen."""
    try:
        feed = feedparser.parse(HOT_FEED)
    except Exception:
        log.warning("hot feed failed", exc_info=True)
        return 0
    if getattr(feed, "status", 200) >= 400:   # hnrss answers 502 now and then: keep what we have, try again next hour
        log.warning("hot feed answered %s", feed.status)
        return 0
    num = lambda pat, text: int(m.group(1)) if (m := re.search(pat, text)) else 0
    con = db.connect()
    seen = 0
    for e in feed.entries[:30]:
        guid, link = e.get("id") or e.get("link"), safe_url(e.get("link", ""))
        if not guid or not e.get("title") or not link:
            continue
        raw = e.get("summary", "")
        published = time.strftime("%Y-%m-%d %H:%M:%S", e["published_parsed"]) if e.get("published_parsed") else ""
        with con:
            con.execute(
                "INSERT INTO hn_hot (guid, title, link, comments_url, points, comments, published) VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(guid) DO UPDATE SET points = excluded.points, comments = excluded.comments, "
                "title = excluded.title, updated_at = datetime('now')",
                (guid, _clean(e["title"], 300), link, safe_url(e.get("comments", "")) or "",
                 num(r"Points:\s*(\d+)", raw), num(r"#\s*Comments:\s*(\d+)", raw), published),
            )
        seen += 1
    with con:
        con.execute("DELETE FROM hn_hot WHERE first_seen < datetime('now', '-14 days')")
    con.close()
    return seen
