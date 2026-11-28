"""FastAPI app: ranked feed, feedback, sources, profile, background refresh."""
import asyncio
import datetime as dt
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from . import db, dives, fetch, llm

FETCH_INTERVAL = 60 * 60          # fetch + score hourly
REFLECT_INTERVAL = 24 * 60 * 60   # reflect daily
DIVE_HOUR = 3                     # nightly deep dives from 03:00 local

templates = Jinja2Templates(directory=Path(__file__).parent / "templates")


async def _background_loop():
    last_reflect = 0.0
    while True:
        try:
            await asyncio.to_thread(fetch.fetch_all)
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
            pass
        await asyncio.sleep(FETCH_INTERVAL)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init()
    task = asyncio.create_task(_background_loop())
    yield
    task.cancel()


app = FastAPI(lifespan=lifespan)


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
    pending = con.execute(
        "SELECT COUNT(*) FROM dive_wishes WHERE consumed = 0"
    ).fetchone()[0]
    con.close()
    days = {}
    for r in rows:
        days.setdefault(r["day"], []).append(r)
    return templates.TemplateResponse(
        request,
        "dives.html",
        {"days": days, "labels": KIND_LABELS, "pending_wishes": pending},
    )


@app.get("/dives/{dive_id}", response_class=HTMLResponse)
def dive_detail(request: Request, dive_id: int):
    con = db.connect()
    row = con.execute("SELECT * FROM deep_dives WHERE id = ?", (dive_id,)).fetchone()
    con.close()
    if not row:
        return RedirectResponse("/dives", status_code=303)
    return templates.TemplateResponse(
        request,
        "dive.html",
        {
            "dive": row,
            "label": KIND_LABELS.get(row["kind"], row["kind"]),
            "source_urls": [u for u in (row["sources"] or "").splitlines() if u.strip()],
        },
    )


@app.post("/dives/wish")
def add_wish(kind: str = Form("all"), text: str = Form(...)):
    text = text.strip()
    if text:
        con = db.connect()
        with con:
            con.execute(
                "INSERT INTO dive_wishes (kind, text) VALUES (?, ?)",
                (kind if kind in dives.KINDS else "all", text),
            )
        con.close()
    return RedirectResponse("/dives", status_code=303)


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
