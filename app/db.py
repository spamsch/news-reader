"""SQLite persistence for the news reader."""
import datetime as dt
import os
import sqlite3
from pathlib import Path

# Runtime data (news.db, portfolio.md). Defaults to the repo root; set
# NEWS_DATA_DIR to keep data out of the code directory (e.g. /var/lib/news-reader).
DATA_DIR = Path(os.environ.get("NEWS_DATA_DIR") or Path(__file__).resolve().parent.parent)
DB_PATH = DATA_DIR / "news.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    url TEXT NOT NULL UNIQUE,
    category TEXT DEFAULT '',
    active INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY,
    source_id INTEGER REFERENCES sources(id),
    guid TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    link TEXT NOT NULL,
    summary TEXT DEFAULT '',
    published TEXT DEFAULT '',
    fetched_at TEXT DEFAULT (datetime('now')),
    score INTEGER,            -- 0..100, NULL = not yet scored
    reason TEXT DEFAULT '',
    read INTEGER DEFAULT 0,
    hidden INTEGER DEFAULT 0,
    enriched INTEGER DEFAULT 0,
    image TEXT DEFAULT '',
    dup_of INTEGER DEFAULT NULL     -- points at the canonical item for the same story
);
CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY,
    item_id INTEGER REFERENCES items(id),
    verdict INTEGER NOT NULL,          -- +1 interested, 0 topic-yes/article-no, -1 not interested
    created_at TEXT DEFAULT (datetime('now')),
    reflected INTEGER DEFAULT 0        -- consumed by a reflection run
);
CREATE TABLE IF NOT EXISTS profile (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    text TEXT NOT NULL,
    updated_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS profile_history (
    id INTEGER PRIMARY KEY,
    text TEXT NOT NULL,
    created_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS deep_dives (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,               -- tech | news | wellbeing | china | markets
    day TEXT NOT NULL,                -- YYYY-MM-DD the article belongs to
    title TEXT NOT NULL,
    html TEXT NOT NULL,               -- article body HTML (may contain inline SVG / imgs)
    sources TEXT DEFAULT '',          -- newline-separated source URLs
    created_at TEXT DEFAULT (datetime('now')),
    UNIQUE(kind, day)
);
CREATE TABLE IF NOT EXISTS hn_hot (           -- what Hacker News discusses most, whatever the taste profile says
    guid TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    link TEXT NOT NULL,
    comments_url TEXT DEFAULT '',
    points INTEGER DEFAULT 0,
    comments INTEGER DEFAULT 0,
    published TEXT DEFAULT '',
    first_seen TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS dive_feedback (   -- the reader's quick assessment of one deep dive; shapes later ones
    dive_id INTEGER PRIMARY KEY,
    overall TEXT DEFAULT '',          -- more | ok | less
    topic TEXT DEFAULT '',            -- hit | meh | miss
    depth TEXT DEFAULT '',            -- shallow | ok | deep
    length TEXT DEFAULT '',           -- short | ok | long
    note TEXT DEFAULT '',
    updated_at TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS dive_wishes (      -- no longer used (replaced by dive_feedback); kept for its rows
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'all', -- tech | news | wellbeing | all
    text TEXT NOT NULL,
    created_at TEXT DEFAULT (datetime('now')),
    consumed INTEGER DEFAULT 0        -- picked up by a generation run
);
"""

SEED_SOURCES = [
    ("Hacker News", "https://hnrss.org/frontpage", "tech"),
    ("Lobsters", "https://lobste.rs/rss", "tech"),
    ("Ars Technica", "https://feeds.arstechnica.com/arstechnica/index", "tech"),
    ("The Verge", "https://www.theverge.com/rss/index.xml", "tech"),
    ("heise online", "https://www.heise.de/rss/heise-atom.xml", "german"),
    ("tagesschau", "https://www.tagesschau.de/xml/rss2/", "german"),
    ("SPIEGEL Schlagzeilen", "https://www.spiegel.de/schlagzeilen/index.rss", "german"),
    ("BBC World", "https://feeds.bbci.co.uk/news/world/rss.xml", "world"),
    ("Guardian World", "https://www.theguardian.com/world/rss", "world"),
]

INITIAL_PROFILE = """\
This is the reader's taste profile. It is rewritten automatically from feedback.

Interests (initial guess, to be refined):
- Software engineering, systems, programming languages, developer tools
- AI/LLM developments with technical substance
- Significant German and world news; prefers analysis over breaking-news churn

Dislikes (initial guess):
- Celebrity/entertainment gossip, sports results
- Clickbait, minor product rumors, incremental gadget refreshes
"""


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    return con


def init() -> None:
    con = connect()
    with con:
        con.executescript(SCHEMA)
        if "summary" not in {r[1] for r in con.execute("PRAGMA table_info(deep_dives)")}:
            con.execute("ALTER TABLE deep_dives ADD COLUMN summary TEXT DEFAULT ''")   # two lines, for later runs
        if con.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 0:
            con.executemany(
                "INSERT INTO sources (name, url, category) VALUES (?, ?, ?)",
                SEED_SOURCES,
            )
        if con.execute("SELECT COUNT(*) FROM profile").fetchone()[0] == 0:
            con.execute("INSERT INTO profile (id, text) VALUES (1, ?)", (INITIAL_PROFILE,))
    con.close()


def get_profile(con: sqlite3.Connection) -> str:
    return con.execute("SELECT text FROM profile WHERE id = 1").fetchone()["text"]


def set_profile(con: sqlite3.Connection, text: str) -> None:
    with con:
        con.execute("INSERT INTO profile_history (text) SELECT text FROM profile WHERE id = 1")
        con.execute(
            "UPDATE profile SET text = ?, updated_at = datetime('now') WHERE id = 1", (text,)
        )


def now() -> str:
    """UTC timestamp in the same format SQLite's datetime('now') produces."""
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%d %H:%M:%S")


def get_meta(con: sqlite3.Connection, key: str, default: str = "") -> str:
    row = con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(con: sqlite3.Connection, key: str, value: str) -> None:
    with con:
        con.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
