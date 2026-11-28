"""Nightly LLM-written deep-dive articles: tech, global news, wellbeing, china, markets.

Each article is researched and written by `claude -p` with web access.
The run gets WebSearch and WebFetch and nothing else: the model reads
arbitrary web pages, so it must not have a shell or file access. The article
comes back on stdout and is sanitized before it is stored.
Tech and news dives are grounded in the reader's top feed items of the last
24 hours plus web research; wellbeing is researched freely around resilience.
Reader wishes (dive_wishes table) are injected into the next run and consumed.
"""
import datetime as dt
import logging
import os
import re
import subprocess

from . import db, llm
from .sanitize import clean_html

log = logging.getLogger("news.dives")

# Model for research runs; empty = CLI default.
DIVE_MODEL = os.environ.get("NEWS_CLAUDE_DIVE_MODEL", "")

TIMEOUT = 1200  # research + writing can take a while

KINDS = ("tech", "news", "wellbeing", "china", "markets")

# Reader's holdings, kept out of git (personal data). Edited by hand.
PORTFOLIO_FILE = db.DATA_DIR / "portfolio.md"

BRIEFS = {
    "tech": """\
Ein Tech Deep Dive. Wähle DAS interessanteste technische Thema aus den
Feed-Artikeln unten (oder ein übergreifendes Muster daraus). Es darf sehr
technisch werden: Architektur, Protokolle, Benchmarks, Code-Konzepte,
Hintergründe. Erkläre Zusammenhänge, die in den Quellen nur angerissen werden.
Recherchiere aktiv im Web nach Primärquellen (Papers, Docs, Blogposts der
Entwickler), nicht nur Nachrichtenartikel.""",
    "news": """\
Ein Global News Deep Dive mit Fokus auf disruptive Ereignisse: geopolitische
Brüche, wirtschaftliche Verwerfungen, technologische oder gesellschaftliche
Umbrüche. Wähle das Ereignis mit der größten Tragweite aus den Feed-Artikeln
unten. Liefere Hintergrund, Akteure, Interessen, mögliche Szenarien.
Recherchiere im Web nach zusätzlichem Kontext und Einordnung aus mehreren
Perspektiven.""",
    "wellbeing": """\
Ein Wellbeing Deep Dive zum Schwerpunkt Resilienz in der heutigen unruhigen
Zeit: wie Menschen positiv mit dem Leben umgehen, mit Unsicherheit, Dauerkrisen
und Informationsflut. Recherchiere im Web nach fundierten Quellen — Psychologie,
Forschung, gut belegte Praxis (keine Esoterik, kein Selbsthilfe-Kitsch).
Konkret und anwendbar, nicht plattitüdenhaft.""",
    "china": """\
Ein China Deep Dive: Wie gewinnt China an Macht? Welche Faktoren spielen eine
Rolle, was passiert gerade, wie sind die absehbaren Entwicklungen? Fokus auf
ökonomische Effekte und Politik — Industriepolitik, Handelsströme, Währung,
Rohstoffe, Technologie, Diplomatie, Militär nur wo es ökonomisch/politisch
relevant ist. Immer mitdenken: Was bedeutet das für Europa (und Deutschland)?
WICHTIG: Wähle jede Nacht einen ANDEREN konkreten Blickwinkel — unten steht,
welche Aspekte bereits behandelt wurden. Nimm einen frischen, spezifischen
Winkel (z.B. ein Sektor, eine Region, ein Mechanismus, ein aktuelles Ereignis)
und bohre dort tief. Recherchiere aktiv im Web nach aktuellen Zahlen, Studien
und Primärquellen.""",
    "markets": """\
Ein Märkte Deep Dive für einen langfristigen Privatanleger (Horizont 10+ Jahre,
Wohnsitz Deutschland, Depot in EUR). Thema sind die Aktienmärkte, aber immer
durch die Brille der Langfriststrategie: Was hält über ein Jahrzehnt, was ist
Rauschen? Bewertungsniveaus (KGV, Shiller-CAPE, Gewinnrenditen), Zinsen und
Inflation, Gewinnwachstum, Konzentration (Magnificent 7, Index-Klumpenrisiko),
Regionen (USA vs. Europa vs. Schwellenländer), Sektoren im Strukturwandel
(KI-Capex, Energie, Rohstoffe), Währungsrisiko USD/EUR, Kosten und Steuern
(Abgeltungsteuer, Vorabpauschale, thesaurierend vs. ausschüttend).
Beziehe dich konkret auf das Depot des Lesers (unten): Wo liegen Klumpen und
Lücken, welche Positionen tragen eine These, welche sind Zufall? Was spricht
für ETF-Kern plus Einzelwerte, was dagegen? Wie sähe eine sinnvolle
Langfrist-Allokation und ein Sparplan-/Rebalancing-Regelwerk aus?
Keine Kursziele, kein Market-Timing, keine Tagestrading-Tipps. Beschreibe die
historische Evidenz ehrlich (inklusive langer Durststrecken wie Nikkei 1989
oder S&P 500 2000-2013) und benenne, wo die Zahlen gegen den Leser sprechen.
Ein kurzer Hinweis am Ende, dass dies keine Anlageberatung ist, genügt.
Wähle jede Nacht einen ANDEREN Blickwinkel (siehe bereits behandelte Artikel).
Recherchiere aktiv im Web nach aktuellen Marktdaten, Studien (z.B. Dimson/
Marsh/Staunton, SPIVA, Morningstar) und Primärquellen.""",
}

SYSTEM = """\
Du bist Journalist und schreibst einen recherchierten Deep-Dive-Artikel für
einen einzelnen anspruchsvollen Leser (Simon, Software-Ingenieur, Deutschland).
Sprache: Deutsch. Länge: 1800-3000 Wörter — Tiefe ist ausdrücklich erwünscht.
Geh ins Detail: Mechanismen statt Überblick, Zahlen statt Adjektive, konkrete
Beispiele, Randfälle und Gegenargumente. Lieber ein Thema gründlich sezieren
als drei anreißen.

Anforderungen:
- Quellenbasiert: Nutze WebSearch/WebFetch, um die Fakten zu verifizieren und
  zu vertiefen. Jede zentrale Behauptung braucht eine verlinkte Quelle.
- Struktur: Ein starker Einstieg, Zwischenüberschriften (<h2>/<h3>), am Ende
  eine kurze Einordnung ("Was das bedeutet").
- Grafiken: Wo es hilft, baue ein einfaches inline <svg> (Diagramm, Zeitachse,
  Schema; width="100%" viewBox, Farben: #1c1a17 Text, #8b2f2f Akzent,
  #e2dcd0 Linien). Binde 1-2 Bilder aus den Quellen als
  <figure><img src="..." referrerpolicy="no-referrer"><figcaption>…</figcaption></figure>
  ein, wenn passende Bild-URLs existieren.
- Links: Quellen im Fließtext als <a href="...">…</a>.
- Kein Clickbait, keine Füllwörter, keine Meta-Kommentare über dich selbst.

Schreibstil — schreib wie ein echter Mensch mit einem eigenen Kopf, nicht wie
ein polierter Assistent:
- Hab einen Standpunkt. Stelle Behauptungen auf. Glätte nichts in eine
  neutrale, ausgewogene Allerweltsstimme.
- Klinge wie jemand mit Geschmack und eigenem Einsatz im Thema.
- Variiere den Rhythmus. Kurze Sätze sind gut. Lange auch, wenn sie einen
  langen Gedanken tragen.
- Spezifik, Verdichtung, Andeutung statt erklärendem Polster. Vertrau dem
  Leser.
- Konkrete Substantive, scharfe Verben, Bilder aus dem Gegenstand selbst.
- Nimm das Register, das der Text braucht — nüchtern, technisch, salopp,
  witzig, ruppig. Nicht die professionelle Mittellage als Default.
- Präzise bleiben. Nicht vereinfachen, um sicher zu klingen.
- Wenn ein Satz Asymmetrie oder Eigenwilligkeit will, lass ihn.

Vermeide:
- Räuspern am Anfang (Anlauf-Sätze, die nichts behaupten)
- zu viele Pointen
- reflexhaftes Abwägen und falsche Ausgewogenheit
- leere Verstärker und tote Metaphern
- rhetorische Fragen, die sofort beantwortet werden
- "nicht X, sondern Y"-Pivots
- wiederholte Gedankenstrich-Pivots
- Listen-Struktur, wo Fließtext klarer wäre
- denselben Punkt in leicht anderer Formulierung wiederholen
- gespielte Menschlichkeit durch Tippfehler oder absichtlich schlechte
  Grammatik

Verbotene Floskeln (deutsch wie englisch), unter keinen Umständen verwenden:
"es ist wichtig zu beachten", "in der heutigen Zeit", "im Zeitalter von",
"tauchen wir ein", "let's dive in", "am Ende des Tages", "zukunftsweisend",
"robust", "entscheidend" als Reflex, "spannend" als Füllwort, "nuanciert",
"beleuchten", "einen Blick werfen auf".

Vor der Abgabe: Streiche Sätze, die nach Unternehmens-Prosa oder
aufgeräumtem Chatbot klingen. Ersetze Abstraktion durch konkrete Behauptungen.
Entferne Füll-Adverbien und Absicherungen. Fließtext, außer eine Liste ist
wirklich das Klarste.

Antworte EXAKT in diesem Format (nichts davor, nichts danach):
TITLE: <Artikel-Titel>
SOURCES:
- <url>
- <url>
===ARTICLE===
<HTML-Body des Artikels: nur <h2>,<h3>,<p>,<ul>,<ol>,<li>,<blockquote>,
<figure>,<img>,<figcaption>,<svg>…,<a>,<strong>,<em> — kein <html>/<head>/<body>>"""


def _claude_research(prompt: str) -> str:
    cmd = llm.CLAUDE_BASE + [
        "--tools", "WebSearch,WebFetch",
        "--allowedTools", "WebSearch,WebFetch",
        "--permission-mode", "dontAsk",
    ]
    if DIVE_MODEL:
        cmd += ["--model", DIVE_MODEL]
    proc = subprocess.run(
        cmd,
        input=prompt,
        capture_output=True,
        text=True,
        timeout=TIMEOUT,
        env=llm.headless_env(),
    )
    if proc.returncode != 0:
        raise RuntimeError(f"claude -p failed: {proc.stderr[:300]}")
    return proc.stdout


def _parse(raw: str):
    m = re.search(r"TITLE:\s*(.+)", raw)
    if not m:
        raise ValueError("no TITLE in response")
    title = m.group(1).strip()
    body_split = raw.split("===ARTICLE===", 1)
    if len(body_split) != 2:
        raise ValueError("no ===ARTICLE=== marker")
    html = body_split[1].strip()
    html = re.sub(r"^```(?:html)?|```$", "", html, flags=re.MULTILINE).strip()
    if len(html) < 500:
        raise ValueError("article body too short")
    srcs = re.findall(r"^-\s*(https?://\S+)", body_split[0], flags=re.MULTILINE)
    return title, clean_html(html), "\n".join(srcs)


def _feed_context(con, kind: str, hours: int = 26, limit: int = 18) -> str:
    if kind == "tech":
        cat = "s.category NOT IN ('german', 'world')"
    elif kind in ("news", "markets"):
        cat = "s.category IN ('german', 'world')"
    else:
        return ""
    rows = con.execute(
        f"SELECT i.title, i.link, i.summary, i.score, s.name AS source FROM items i "
        f"JOIN sources s ON s.id = i.source_id "
        f"WHERE {cat} AND i.hidden = 0 AND i.dup_of IS NULL "
        f"AND i.fetched_at > datetime('now', ?) "
        f"ORDER BY (i.score IS NULL), i.score DESC LIMIT ?",
        (f"-{hours} hours", limit),
    ).fetchall()
    return "\n".join(
        f'- ({r["source"]}, Score {r["score"]}) {r["title"]}\n  {r["link"]}\n  {r["summary"][:250]}'
        for r in rows
    )


def _wishes(con, kind: str) -> list:
    return con.execute(
        "SELECT id, text FROM dive_wishes WHERE consumed = 0 AND kind IN (?, 'all') "
        "ORDER BY id",
        (kind,),
    ).fetchall()


def generate_one(kind: str, day: str = "") -> bool:
    """Research and write one deep dive. Returns True on success."""
    day = day or dt.date.today().isoformat()
    con = db.connect()
    exists = con.execute(
        "SELECT 1 FROM deep_dives WHERE kind = ? AND day = ?", (kind, day)
    ).fetchone()
    if exists:
        con.close()
        return False
    feed_ctx = _feed_context(con, kind)
    wishes = _wishes(con, kind)
    previous = con.execute(
        "SELECT day, title FROM deep_dives WHERE kind = ? ORDER BY day DESC LIMIT 20",
        (kind,),
    ).fetchall()
    con.close()

    parts = [SYSTEM, "\n\nAUFTRAG:\n" + BRIEFS[kind]]
    if kind == "markets" and PORTFOLIO_FILE.exists():
        parts.append(
            "\n\nDEPOT DES LESERS (Stand siehe Datei; Prozent = Gewinn/Verlust seit Kauf):\n"
            + PORTFOLIO_FILE.read_text().strip()
        )
    if feed_ctx:
        parts.append(
            "\n\nFEED-ARTIKEL DER LETZTEN 24H (Ausgangsmaterial, Score = Relevanz für den Leser):\n"
            + feed_ctx
        )
    if previous:
        parts.append(
            "\n\nBEREITS BEHANDELTE ARTIKEL DIESER RUBRIK (nicht wiederholen, "
            "einen anderen Blickwinkel wählen):\n"
            + "\n".join(f'- [{p["day"]}] {p["title"]}' for p in previous)
        )
    if wishes:
        parts.append(
            "\n\nWÜNSCHE DES LESERS FÜR DIESEN RUN (unbedingt berücksichtigen):\n"
            + "\n".join(f'- {w["text"]}' for w in wishes)
        )
    parts.append(f"\n\nDatum heute: {day}")

    try:
        raw = _claude_research("".join(parts))
        title, html, sources = _parse(raw)
    except Exception:
        log.exception("deep dive %s failed", kind)
        con = db.connect()
        db.set_meta(con, "last_error", f"dive {kind} failed at {db.now()} UTC")
        con.close()
        return False

    con = db.connect()
    with con:
        con.execute(
            "INSERT OR IGNORE INTO deep_dives (kind, day, title, html, sources) "
            "VALUES (?, ?, ?, ?, ?)",
            (kind, day, title, html, sources),
        )
        for w in wishes:
            con.execute("UPDATE dive_wishes SET consumed = 1 WHERE id = ?", (w["id"],))
    con.close()
    return True


def generate_all(day: str = "") -> int:
    """Generate all dives for the day. Returns number written."""
    done = 0
    for kind in KINDS:
        try:
            if generate_one(kind, day):
                done += 1
        except Exception:
            log.exception("deep dive %s crashed", kind)
            continue
    return done
