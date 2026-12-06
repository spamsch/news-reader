"""Nightly LLM-written deep-dive articles: tech, global news, wellbeing, china, markets.

Each article is researched and written by `claude -p` with web access.
The run gets WebSearch and WebFetch and nothing else: the model reads
arbitrary web pages, so it must not have a shell or file access. The article
comes back on stdout and is sanitized before it is stored.
Tech and news dives are grounded in the reader's top feed items of the last
24 hours plus web research; wellbeing, china and markets are researched freely.
Each run is told what the section wrote before (titles and two-line summaries),
what the other sections wrote today, and how the reader assessed earlier
articles of the section (dive_feedback table).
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
MIN_WORDS = 1700         # below this the article goes back once to be deepened
FEEDLESS = ("wellbeing", "china", "markets")   # no feed to steer them: they get their whole history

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
Perspektiven. Reine Technik- und IT-Sicherheitsthemen gehören in den Tech
Deep Dive: Nimm sie hier nur, wenn die politische oder wirtschaftliche Folge
das eigentliche Thema ist, und schreib dann über diese Folge.
Quellen: Nachrichtenagenturen, amtliche Dokumente, die Originalrecherche,
Fachinstitute. Wikipedia höchstens für Hintergrund, nie als Beleg für das
Ereignis selbst. Keine SEO-Portale und Aggregatoren.""",
    "wellbeing": """\
Ein Wellbeing Deep Dive: wie ein Mensch mit Beruf, Familie und zu wenig Zeit
gut lebt, körperlich und im Kopf. Das Feld ist weit, nutze es:
Schlaf und Erholung; Bewegung, Kraft und Ausdauer; Ernährung, soweit sie belegt
ist; Aufmerksamkeit, Fokus und der Umgang mit Geräten und Nachrichten;
Stress, Resilienz und Umgang mit Unsicherheit; Freundschaft, Partnerschaft und
Elternsein; Arbeit, Sinn und Erschöpfung; Älterwerden und was die
Langlebigkeitsforschung tatsächlich hergibt; Gewohnheiten und wie sie sich
ändern lassen; Natur, Musik, Muße; praktische Philosophie der Lebensführung.
Wähle jede Nacht einen ANDEREN Bereich als in den letzten Artikeln (Liste
unten) und darin eine konkrete, enge Frage. Resilienz ist ein Bereich unter
vielen, kein Dauerthema.
Recherchiere im Web nach fundierten Quellen: Studien, Metaanalysen, gut belegte
Praxis. Nenne Effektgrößen und Stichproben, wo es sie gibt, und sag, wenn die
Evidenz dünn ist. Keine Esoterik, kein Selbsthilfe-Kitsch. Am Ende steht, was
man konkret tun kann und was es kostet.""",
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
Das Depot unten hat ein Stand-Datum: Nenne es, wenn du dich auf Positionen
beziehst, und rechne nicht mit Werten, als wären sie von heute.
Quellen: Indexanbieter, Notenbanken, Studien, Geschäftsberichte. Keine
SEO-Finanzportale, keine anonymen Analyse-Seiten.
Wähle jede Nacht einen ANDEREN Blickwinkel (siehe bereits behandelte Artikel).
Recherchiere aktiv im Web nach aktuellen Marktdaten, Studien (z.B. Dimson/
Marsh/Staunton, SPIVA, Morningstar) und Primärquellen.""",
}

SYSTEM = """\
Du bist Journalist und schreibst einen recherchierten Deep-Dive-Artikel für
einen einzelnen anspruchsvollen Leser (Simon, Software-Ingenieur, Deutschland).
Sprache: Deutsch. Wo du den Leser ansprichst, mit du, nie mit Sie.
Länge: mindestens 2000 Wörter Fließtext, höchstens 3000 (Grafiken, Quellen und
Überschriften zählen nicht mit). Tiefe ist ausdrücklich erwünscht: Die
bisherigen Artikel waren im Schnitt zu kurz.
Geh ins Detail: Mechanismen statt Überblick, Zahlen statt Adjektive, konkrete
Beispiele, Randfälle und Gegenargumente. Lieber ein Thema gründlich sezieren
als drei anreißen.

Anforderungen:
- Quellenbasiert: Nutze WebSearch/WebFetch, um die Fakten zu verifizieren und
  zu vertiefen. Jede zentrale Behauptung braucht eine verlinkte Quelle.
- Struktur: Ein starker Einstieg, Zwischenüberschriften (<h2>/<h3>), am Ende
  eine kurze Einordnung ("Was das bedeutet").
- Titel: Sag, worum es geht, in der Form, die zu diesem Text passt. Die
  bisherigen Titel folgen fast alle dem Muster "Aufhänger: Wie/Was/Warum …";
  nimm es höchstens gelegentlich. Kein Doppelpunkt als Standard, kein
  "nicht X, sondern Y" und kein "X, kein Y" im Titel, kein Bild und kein
  Aufhänger-Wort, das schon in der Liste früherer Titel steht.
- Grafiken: Ein inline <svg> nur, wenn es Zahlen oder einen Ablauf aus einer
  zitierten Quelle zeigt, die der Text allein schlechter trägt; dann nennt die
  Bildunterschrift die Quelle. Sonst keine Grafik. Zwei, wenn die Daten es
  hergeben. (width="100%" viewBox, Farben: #1c1a17 Text, #8b2f2f Akzent,
  #e2dcd0 Linien.) Binde 1-2 Bilder aus den Quellen als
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
Dann ein eigener Durchgang nur dafür: Suche im Titel und im Text jedes
"nicht …, sondern …" und jedes "X, kein Y" und formuliere es als direkte
Aussage um. In den bisherigen Artikeln stand es ein- bis zweimal pro Text.
Zuletzt: Zähle die Wörter. Unter 2000 ist der Text nicht fertig; vertiefe den
dünnsten Abschnitt mit Mechanismus, Zahl oder Gegenargument, nicht mit Polster.

Antworte EXAKT in diesem Format (nichts davor, nichts danach):
TITLE: <Artikel-Titel>
SUMMARY: <zwei Sätze: welche Frage der Artikel beantwortet und was seine These ist>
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
    sm = re.search(r"^SUMMARY:\s*(.+)", body_split[0], flags=re.MULTILINE)
    return title, clean_html(html), "\n".join(srcs), (sm.group(1).strip()[:500] if sm else "")


def word_count(html: str) -> int:
    """Words of running text: no markup, no chart."""
    text = re.sub(r"<svg.*?</svg>", " ", html, flags=re.S | re.I)
    text = re.sub(r"<figcaption.*?</figcaption>", " ", text, flags=re.S | re.I)
    return len(re.sub(r"<[^>]+>", " ", text).split())


ASSESS = {   # the reader's quick assessment of one article: field -> value -> wording for the prompt
    "overall": ("Gesamt", {"more": "mehr davon", "ok": "in Ordnung", "less": "nicht meins"}),
    "topic": ("Themenwahl", {"hit": "Treffer", "meh": "egal", "miss": "daneben"}),
    "depth": ("Tiefe", {"shallow": "zu flach", "ok": "passt", "deep": "zu detailliert"}),
    "length": ("Länge", {"short": "zu kurz", "ok": "passt", "long": "zu lang"}),
}


def _feedback_context(con, kind: str) -> str:
    """How the reader assessed earlier articles: this section's last ones in full, and the tendency over all."""
    rows = con.execute(
        "SELECT d.day, d.title, f.overall, f.topic, f.depth, f.length, f.note FROM dive_feedback f "
        "JOIN deep_dives d ON d.id = f.dive_id WHERE d.kind = ? ORDER BY d.day DESC LIMIT 12", (kind,)).fetchall()
    lines = []
    for r in rows:
        said = [f"{label}: {words[r[field]]}" for field, (label, words) in ASSESS.items() if r[field] in words]
        note = " ".join((r["note"] or "").split())[:300]
        if said or note:
            lines.append(f'- [{r["day"]}] {r["title"]}\n  ' + "; ".join(said) + (f'; Notiz: "{note}"' if note else ""))
    tend = []
    for field in ("depth", "length"):
        label, words = ASSESS[field]
        got = con.execute(
            f"SELECT {field} AS v, COUNT(*) AS n FROM (SELECT {field} FROM dive_feedback WHERE {field} != '' "
            f"ORDER BY updated_at DESC LIMIT 30) GROUP BY {field}").fetchall()
        if got:
            tend.append(f"{label}: " + ", ".join(f'{words.get(g["v"], g["v"])} {g["n"]}×' for g in got))
    out = ""
    if lines:
        out += "\n".join(lines)
    if tend:
        out += "\nÜber alle Rubriken, letzte 30 Urteile: " + " | ".join(tend)
    return out.strip()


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
    previous = con.execute(
        "SELECT day, title, summary FROM deep_dives WHERE kind = ? ORDER BY day DESC LIMIT ?",
        (kind, 150 if kind in FEEDLESS else 20),
    ).fetchall()
    today = con.execute(
        "SELECT kind, title, summary FROM deep_dives WHERE day = ? AND kind != ?", (day, kind)
    ).fetchall()
    assessed = _feedback_context(con, kind)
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
            "\n\nBEREITS BEHANDELTE ARTIKEL DIESER RUBRIK, neueste zuerst (nicht wiederholen: "
            "weder das Thema noch den Mechanismus noch das Bild im Titel; du darfst auf einem "
            "früheren Artikel aufbauen, wenn es seither Neues gibt, und sagst das dann im Text):\n"
            + "\n".join(
                f'- [{p["day"]}] {p["title"]}' + (f'\n  {p["summary"]}' if i < 30 and p["summary"] else "")
                for i, p in enumerate(previous))
        )
    if today:
        parts.append(
            "\n\nHEUTE SCHON IN ANDEREN RUBRIKEN ERSCHIENEN (dieses Ereignis nicht noch einmal nehmen):\n"
            + "\n".join(f'- ({t["kind"]}) {t["title"]}' + (f'\n  {t["summary"]}' if t["summary"] else "") for t in today)
        )
    if assessed:
        parts.append(
            "\n\nWIE DER LESER FRÜHERE ARTIKEL DIESER RUBRIK BEURTEILT HAT (richte Themenwahl, Tiefe, "
            "Länge und Ton danach aus; eine Notiz ist sein Wunsch für kommende Artikel):\n" + assessed
        )
    parts.append(f"\n\nDatum heute: {day}")
    prompt = "".join(parts)

    try:
        raw = _claude_research(prompt)
        title, html, sources, summary = _parse(raw)
        n = word_count(html)
        if n < MIN_WORDS:   # once: back to the desk with the text; the longer version wins, the first one is never lost
            log.info("deep dive %s has %d words, asking for more depth", kind, n)
            try:
                raw2 = _claude_research(
                    prompt + f"\n\nDEIN ERSTER ENTWURF hat {n} Wörter Fließtext, verlangt sind mindestens 2000. "
                    "Vertiefe ihn: mehr Mechanismus, Zahlen, Gegenargumente und Randfälle an den dünnsten Stellen, "
                    "recherchiere nach, wo dir Belege fehlen. Kein Polster, keine Wiederholung. Gib den ganzen Artikel "
                    "im selben Format zurück.\n\n" + raw[-60000:])
                t2, h2, s2, m2 = _parse(raw2)
                if word_count(h2) > n:
                    title, html, sources, summary = t2, h2, s2 or sources, m2 or summary
            except Exception:
                log.exception("deep dive %s: deepening failed, keeping the first version", kind)
    except Exception:
        log.exception("deep dive %s failed", kind)
        con = db.connect()
        db.set_meta(con, "last_error", f"dive {kind} failed at {db.now()} UTC")
        con.close()
        return False

    con = db.connect()
    with con:
        con.execute(
            "INSERT OR IGNORE INTO deep_dives (kind, day, title, html, sources, summary) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (kind, day, title, html, sources, summary),
        )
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
