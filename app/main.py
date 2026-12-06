"""FastAPI app: ranked feed, feedback, sources, profile, background refresh."""
import asyncio
import datetime as dt
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import BackgroundTasks, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import db, dives, fetch, llm
from .sanitize import clean_html, safe_url

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
log = logging.getLogger("news")

FETCH_INTERVAL = 60 * 60          # fetch + score hourly
REFLECT_INTERVAL = 24 * 60 * 60   # reflect daily
DIVE_HOUR = 3                     # nightly deep dives from 03:00 local

templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
templates.env.filters["safe_url"] = safe_url

# Extra origins allowed to POST (comma-separated, e.g. "https://host.ts.net:8712").
# Same-origin requests are always allowed.
ALLOWED_ORIGINS = {
    o.strip().rstrip("/") for o in os.environ.get("NEWS_ALLOWED_ORIGINS", "").split(",") if o.strip()
}

# Dive HTML is model output and feed items carry third-party URLs, so the page
# never runs scripts it did not ship itself. Images may come from anywhere.
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src https: http: data:; connect-src 'self'; object-src 'none'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


async def _background_loop():
    last_reflect = 0.0
    while True:
        try:
            await asyncio.to_thread(fetch.fetch_all)
            await asyncio.to_thread(fetch.fetch_hot)
            await asyncio.to_thread(fetch.enrich_pending)
            await asyncio.to_thread(llm.score_pending)
            await asyncio.to_thread(llm.dedupe)
            now = asyncio.get_event_loop().time()
            if now - last_reflect > REFLECT_INTERVAL:
                if await asyncio.to_thread(llm.reflect):
                    await asyncio.to_thread(llm.score_pending)
                last_reflect = now
            # nightly deep dives: from DIVE_HOUR on, fill whatever is missing
            # for today (generate_all skips kinds that already exist)
            if dt.datetime.now().hour >= DIVE_HOUR:
                await asyncio.to_thread(dives.generate_all)
        except Exception:
            log.exception("background loop iteration failed")
        await asyncio.sleep(FETCH_INTERVAL)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init()
    task = asyncio.create_task(_background_loop())
    yield
    task.cancel()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")


def _same_origin(request: Request, origin: str) -> bool:
    if origin.rstrip("/") in ALLOWED_ORIGINS:
        return True
    host = request.headers.get("host", "")
    return bool(host) and urlsplit(origin).netloc == host


@app.middleware("http")
async def security(request: Request, call_next):
    """Reject cross-site state changes (CSRF) and set security headers."""
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        site = request.headers.get("sec-fetch-site")
        origin = request.headers.get("origin")
        # Browsers send Sec-Fetch-Site; "same-site" covers other ports on the
        # same host (other tailnet services), which must not POST here either.
        if site and site not in ("same-origin", "none"):
            return PlainTextResponse("cross-site request blocked", status_code=403)
        if origin and origin != "null" and not _same_origin(request, origin):
            return PlainTextResponse("cross-origin request blocked", status_code=403)
        if origin == "null":
            return PlainTextResponse("opaque origin blocked", status_code=403)
    response = await call_next(request)
    response.headers.setdefault("Content-Security-Policy", CSP)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Frame-Options", "DENY")
    return response


@app.get("/api/status")
def status():
    """Machine-readable health and headline summary (for dashboards)."""
    con = db.connect()
    q = lambda sql, *a: con.execute(sql, a).fetchone()[0]
    today = dt.date.today().isoformat()
    data = {
        "now": db.now(),
        "last_fetch_ok": db.get_meta(con, "last_fetch_ok") or None,
        "last_score_ok": db.get_meta(con, "last_score_ok") or None,
        "last_reflect": db.get_meta(con, "last_reflect") or None,
        "last_error": db.get_meta(con, "last_error") or None,
        "newest_item": q("SELECT MAX(fetched_at) FROM items"),
        "items_24h": q("SELECT COUNT(*) FROM items WHERE fetched_at > datetime('now','-1 day')"),
        "unscored": q("SELECT COUNT(*) FROM items WHERE score IS NULL AND hidden = 0"),
        "unscored_old": q(
            "SELECT COUNT(*) FROM items WHERE score IS NULL AND hidden = 0 "
            "AND fetched_at < datetime('now','-2 hours')"
        ),
        "unread_top": q(
            "SELECT COUNT(*) FROM items WHERE read = 0 AND hidden = 0 AND dup_of IS NULL "
            "AND score >= 70 AND fetched_at > datetime('now','-2 days')"
        ),
        "sources_active": q("SELECT COUNT(*) FROM sources WHERE active = 1"),
        "pending_feedback": q("SELECT COUNT(*) FROM feedback WHERE reflected = 0"),
        "dives_expected": len(dives.KINDS),
        "dive_hour": DIVE_HOUR,
        "today": today,
        "dives_today": [
            dict(r) for r in con.execute(
                "SELECT id, kind, title, created_at FROM deep_dives WHERE day = ? ORDER BY id",
                (today,),
            )
        ],
        "headlines": [
            dict(r) for r in con.execute(
                "SELECT i.id, i.title, i.link, i.score, s.name AS source FROM items i "
                "JOIN sources s ON s.id = i.source_id WHERE i.read = 0 AND i.hidden = 0 "
                "AND i.dup_of IS NULL AND i.score IS NOT NULL "
                "AND i.fetched_at > datetime('now','-1 day') "
                "ORDER BY i.score DESC, i.id DESC LIMIT 6"
            )
        ],
        # newest first, for "what came in since I last looked"; the dashboard decides what counts as new
        "recent": [
            dict(r) for r in con.execute(
                "SELECT i.id, i.title, i.link, i.score, i.read, i.fetched_at, s.name AS source FROM items i "
                "JOIN sources s ON s.id = i.source_id WHERE i.hidden = 0 AND i.dup_of IS NULL "
                "AND i.score >= 40 AND i.fetched_at > datetime('now','-1 day') "
                "ORDER BY i.fetched_at DESC, i.score DESC LIMIT 40"
            )
        ],
        # what Hacker News talks about most, whatever the taste profile makes of it
        "discussed": [
            dict(r) for r in con.execute(
                "SELECT h.title, h.link, h.comments_url, h.points, h.comments, h.published, "
                "(SELECT i.id FROM items i WHERE i.link = h.link LIMIT 1) AS id, "
                "(SELECT i.score FROM items i WHERE i.link = h.link LIMIT 1) AS score, "
                "(SELECT i.read FROM items i WHERE i.link = h.link LIMIT 1) AS read "
                "FROM hn_hot h WHERE h.published > datetime('now','-36 hours') "
                "ORDER BY h.points DESC LIMIT 12"
            )
        ],
    }
    con.close()
    for h in data["headlines"]:
        h["link"] = safe_url(h["link"])
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


def _feedback_map(con):
    # dict comprehension keeps the last (most recent) verdict per item
    return {
        r["item_id"]: r["verdict"]
        for r in con.execute("SELECT item_id, verdict FROM feedback ORDER BY id")
    }


@app.get("/", response_class=HTMLResponse)
def index(
    request: Request,
    view: str = "unread",
    days: int = 2,
    cat: str = "all",
    refreshing: int = 0,
):
    con = db.connect()
    where = "i.hidden = 0 AND i.dup_of IS NULL AND i.fetched_at > datetime('now', ?)"
    if view == "unread":
        where += " AND i.read = 0"
    # "news" = classic news outlets (german/world); "tech" = everything else
    # (tech, security, blogs, AI). Fine-grained categories live on the sources.
    if cat == "tech":
        where += " AND s.category NOT IN ('german', 'world')"
    elif cat == "news":
        where += " AND s.category IN ('german', 'world')"
    rows = con.execute(
        f"SELECT i.*, s.name AS source, s.category FROM items i "
        f"JOIN sources s ON s.id = i.source_id WHERE {where} "
        f"ORDER BY (i.score IS NULL), i.score DESC, i.id DESC LIMIT 120",
        (f"-{days} days",),
    ).fetchall()
    dups = {}
    if rows:
        ids = ",".join(str(r["id"]) for r in rows)
        for d in con.execute(
            f"SELECT i.dup_of, i.link, s.name AS source FROM items i "
            f"JOIN sources s ON s.id = i.source_id WHERE i.dup_of IN ({ids})"
        ):
            dups.setdefault(d["dup_of"], []).append(d)
    fb = _feedback_map(con)
    profile_updated = con.execute(
        "SELECT updated_at FROM profile WHERE id = 1"
    ).fetchone()["updated_at"]
    con.close()
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "items": rows,
            "dups": dups,
            "fb": fb,
            "view": view,
            "days": days,
            "cat": cat,
            "refreshing": refreshing,
            "profile_updated": profile_updated,
            "today": dt.date.today().strftime("%A, %d %B %Y"),
        },
    )


@app.post("/feedback/{item_id}", response_class=HTMLResponse)
def feedback(
    request: Request,
    item_id: int,
    verdict: int = Form(...),
    variant: str = Form("compact"),
):
    con = db.connect()
    with con:
        con.execute(
            "INSERT INTO feedback (item_id, verdict) VALUES (?, ?)", (item_id, verdict)
        )
        con.execute("UPDATE items SET read = 1 WHERE id = ?", (item_id,))
    row = con.execute(
        "SELECT i.*, s.name AS source, s.category FROM items i "
        "JOIN sources s ON s.id = i.source_id WHERE i.id = ?",
        (item_id,),
    ).fetchone()
    con.close()
    return templates.TemplateResponse(
        request, "_item.html", {"item": row, "fb": {item_id: verdict}, "variant": variant}
    )


@app.post("/read/{item_id}")
def mark_read(item_id: int):
    con = db.connect()
    with con:
        con.execute("UPDATE items SET read = 1 WHERE id = ?", (item_id,))
    con.close()
    return HTMLResponse("")


@app.post("/refresh")
def refresh(background_tasks: BackgroundTasks):
    def job():
        fetch.fetch_all()
        fetch.enrich_pending()
        llm.score_pending()
        llm.dedupe()

    background_tasks.add_task(job)
    return RedirectResponse("/?refreshing=1", status_code=303)


@app.get("/sources", response_class=HTMLResponse)
def sources(request: Request):
    con = db.connect()
    rows = con.execute(
        "SELECT s.*, COUNT(i.id) AS n FROM sources s "
        "LEFT JOIN items i ON i.source_id = s.id GROUP BY s.id ORDER BY s.category, s.name"
    ).fetchall()
    con.close()
    return templates.TemplateResponse(request, "sources.html", {"sources": rows})


@app.post("/sources")
def add_source(name: str = Form(...), url: str = Form(...), category: str = Form("")):
    # feedparser also opens local paths and file:// URLs; only accept web feeds.
    if not safe_url(url):
        return PlainTextResponse("feed URL must start with http:// or https://", status_code=400)
    con = db.connect()
    with con:
        con.execute(
            "INSERT OR IGNORE INTO sources (name, url, category) VALUES (?, ?, ?)",
            (name.strip(), url.strip(), category.strip()),
        )
    con.close()
    return RedirectResponse("/sources", status_code=303)


@app.post("/sources/{source_id}/toggle")
def toggle_source(source_id: int):
    con = db.connect()
    with con:
        con.execute("UPDATE sources SET active = 1 - active WHERE id = ?", (source_id,))
    con.close()
    return RedirectResponse("/sources", status_code=303)


def _parse_profile(text: str) -> dict:
    """Split the free-text profile into intro / interests / dislikes for display."""
    intro, interests, dislikes = [], [], []
    bucket = intro
    for line in text.splitlines():
        stripped = line.strip()
        low = stripped.lower().rstrip(":")
        if low.startswith("interests"):
            bucket = interests
            continue
        if low.startswith("dislikes"):
            bucket = dislikes
            continue
        if not stripped:
            continue
        # bullet lines become entries; continuation lines are appended
        if stripped[0] in "-•*" or (stripped[:2].rstrip(".)").isdigit() if stripped[:1].isdigit() else False):
            bucket.append(stripped.lstrip("-•* ").lstrip("0123456789.) "))
        elif bucket is not intro and bucket:
            bucket[-1] += " " + stripped
        else:
            intro.append(stripped)
    return {"intro": " ".join(intro), "interests": interests, "dislikes": dislikes}


@app.get("/profile", response_class=HTMLResponse)
def profile(request: Request):
    con = db.connect()
    text = db.get_profile(con)
    updated_at = con.execute(
        "SELECT updated_at FROM profile WHERE id = 1"
    ).fetchone()["updated_at"]
    history = con.execute(
        "SELECT created_at FROM profile_history ORDER BY id DESC LIMIT 10"
    ).fetchall()
    pending_fb = con.execute(
        "SELECT COUNT(*) FROM feedback WHERE reflected = 0"
    ).fetchone()[0]
    votes = {
        r["verdict"]: r["n"]
        for r in con.execute(
            "SELECT verdict, COUNT(*) AS n FROM feedback GROUP BY verdict"
        )
    }
    loved = con.execute(
        "SELECT i.title, i.link, s.name AS source FROM feedback f "
        "JOIN items i ON i.id = f.item_id JOIN sources s ON s.id = i.source_id "
        "WHERE f.verdict = 1 ORDER BY f.id DESC LIMIT 6"
    ).fetchall()
    top_sources = con.execute(
        "SELECT s.name, SUM(CASE WHEN f.verdict = 1 THEN 1 ELSE 0 END) AS ups, COUNT(*) AS n "
        "FROM feedback f JOIN items i ON i.id = f.item_id "
        "JOIN sources s ON s.id = i.source_id GROUP BY s.id "
        "ORDER BY ups DESC, n DESC LIMIT 5"
    ).fetchall()
    con.close()
    return templates.TemplateResponse(
        request,
        "profile.html",
        {
            "text": text,
            "parsed": _parse_profile(text),
            "updated_at": updated_at,
            "history": history,
            "pending_fb": pending_fb,
            "votes": votes,
            "loved": loved,
            "top_sources": top_sources,
            "reflections": len(history),
        },
    )


@app.post("/profile")
def save_profile(text: str = Form(...)):
    con = db.connect()
    db.set_profile(con, text.strip())
    con.close()
    return RedirectResponse("/profile", status_code=303)


KIND_LABELS = {
    "tech": "Tech",
    "news": "Global News",
    "wellbeing": "Wellbeing",
    "china": "China",
    "markets": "Märkte",
}


@app.get("/dives", response_class=HTMLResponse)
def dives_index(request: Request):
    con = db.connect()
    rows = con.execute(
        "SELECT id, kind, day, title, created_at FROM deep_dives "
        "ORDER BY day DESC, CASE kind WHEN 'tech' THEN 0 WHEN 'news' THEN 1 "
        "WHEN 'wellbeing' THEN 2 WHEN 'china' THEN 3 ELSE 4 END"
    ).fetchall()
    con.close()
    days = {}
    for r in rows:
        days.setdefault(r["day"], []).append(r)
    return templates.TemplateResponse(
        request,
        "dives.html",
        {"days": days, "labels": KIND_LABELS},
    )


@app.get("/dives/{dive_id}", response_class=HTMLResponse)
def dive_detail(request: Request, dive_id: int):
    con = db.connect()
    row = con.execute("SELECT * FROM deep_dives WHERE id = ?", (dive_id,)).fetchone()
    fb = _dive_feedback(con, dive_id)
    con.close()
    if not row:
        return RedirectResponse("/dives", status_code=303)
    return templates.TemplateResponse(
        request,
        "dive.html",
        {
            "dive": row,
            "fb": fb,
            "questions": ASSESS_QUESTIONS,
            "saved": False,
            "body": clean_html(row["html"]),
            "label": KIND_LABELS.get(row["kind"], row["kind"]),
            "source_urls": [
                u for u in (safe_url(x) for x in (row["sources"] or "").splitlines()) if u
            ],
        },
    )


# The reader's quick assessment under a deep dive: one tap per line, a second tap on the same answer clears it.
ASSESS_QUESTIONS = [
    ("overall", "Insgesamt", [("more", "Mehr davon"), ("ok", "In Ordnung"), ("less", "Nicht meins")]),
    ("topic", "Themenwahl", [("hit", "Treffer"), ("meh", "Egal"), ("miss", "Daneben")]),
    ("depth", "Tiefe", [("shallow", "Zu flach"), ("ok", "Passt"), ("deep", "Zu detailliert")]),
    ("length", "Länge", [("short", "Zu kurz"), ("ok", "Passt"), ("long", "Zu lang")]),
]
ASSESS_VALUES = {field: {v for v, _ in opts} for field, _, opts in ASSESS_QUESTIONS}


def _dive_feedback(con, dive_id: int) -> dict:
    row = con.execute("SELECT * FROM dive_feedback WHERE dive_id = ?", (dive_id,)).fetchone()
    return {k: (row[k] if row else "") or "" for k in ("overall", "topic", "depth", "length", "note")}


@app.post("/dives/{dive_id}/assess", response_class=HTMLResponse)
def assess_dive(request: Request, dive_id: int, field: str = Form(...), value: str = Form("")):
    con = db.connect()
    row = con.execute("SELECT id, kind FROM deep_dives WHERE id = ?", (dive_id,)).fetchone()
    if not row or not (field == "note" or (field in ASSESS_VALUES and value in ASSESS_VALUES[field] | {""})):
        con.close()
        return HTMLResponse("", status_code=400)
    value = " ".join(value.split())[:400] if field == "note" else value
    with con:
        con.execute("INSERT OR IGNORE INTO dive_feedback (dive_id) VALUES (?)", (dive_id,))
        con.execute(f"UPDATE dive_feedback SET {field} = ?, updated_at = datetime('now') WHERE dive_id = ?", (value, dive_id))
    fb = _dive_feedback(con, dive_id)
    con.close()
    return templates.TemplateResponse(
        request,
        "_assess.html",
        {"dive": row, "fb": fb, "questions": ASSESS_QUESTIONS, "saved": True,
         "label": KIND_LABELS.get(row["kind"], row["kind"])},
    )


@app.post("/dives/generate")
def generate_dives(background_tasks: BackgroundTasks):
    background_tasks.add_task(dives.generate_all)
    return RedirectResponse("/dives", status_code=303)


@app.post("/profile/reflect", response_class=HTMLResponse)
def trigger_reflect(request: Request, background_tasks: BackgroundTasks):
    """Run reflection synchronously so the UI can show progress and the outcome."""
    con = db.connect()
    pending_before = con.execute(
        "SELECT COUNT(*) FROM feedback WHERE reflected = 0"
    ).fetchone()[0]
    con.close()

    if pending_before < 3:
        status, ok = (
            f"Not enough feedback yet ({pending_before} of 3 needed). "
            "Vote on a few more items first.",
            False,
        )
    elif llm.reflect():
        status, ok = (
            f"Profile rewritten from {pending_before} feedback item(s). "
            "Re-scoring items in the background.",
            True,
        )
        background_tasks.add_task(llm.score_pending)
    else:
        status, ok = "Reflection failed — check the server log.", False

    con = db.connect()
    text = db.get_profile(con)
    pending_fb = con.execute(
        "SELECT COUNT(*) FROM feedback WHERE reflected = 0"
    ).fetchone()[0]
    con.close()
    return templates.TemplateResponse(
        request,
        "_profile_body.html",
        {"text": text, "pending_fb": pending_fb, "status": status, "status_ok": ok},
    )
