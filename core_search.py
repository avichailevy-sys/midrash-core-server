#!/usr/bin/env python3
"""
core_search.py — MiDRASH Core V0.1 search.

Search across the whole store (all manuscripts + Genizah fragments) by ANY
identifier (ALMA / IE / FL / C-scan / FGP number) or any catalogue field
(title, library, shelfmark, city, country, genre, script...). Forgiving on
shelfmark input (ignores case / spaces / punctuation). Click a result to see
its full record and page image, plus its joins. A "Joins view" button opens
the original Genizah join crosswalk.

Standard library only.

Usage:
    python core_search.py midrash_core.db
then open http://localhost:8000
"""
import os, sys, sqlite3, json, re, webbrowser, urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

DB = sys.argv[1] if len(sys.argv) > 1 else "midrash_core.db"
PORT = 8000
JOINS_URL = "https://avichailevy-sys.github.io/midrash-core/"

import unicodedata
def norm(s):
    s=(s or '').lower()
    return ''.join(ch for ch in s if not (ch.isspace() or unicodedata.category(ch).startswith('P')))

def connect():
    con = sqlite3.connect(DB, check_same_thread=False); con.row_factory = sqlite3.Row
    con.create_function("normjs", 1, norm)
    return con

def migrate():
    con = connect(); c = con.cursor()
    cols = {r[1] for r in c.execute("PRAGMA table_info(manuscripts)")}
    need = ("shelfmark_norm" not in cols) or ("title_norm" not in cols)
    if "shelfmark_norm" not in cols: c.execute("ALTER TABLE manuscripts ADD COLUMN shelfmark_norm TEXT")
    if "title_norm" not in cols: c.execute("ALTER TABLE manuscripts ADD COLUMN title_norm TEXT")
    if need:
        print("First run: preparing search index (normalising shelfmarks & titles)…", flush=True)
        rows = c.execute("SELECT alma, shelfmark, title FROM manuscripts").fetchall()
        c.executemany("UPDATE manuscripts SET shelfmark_norm=?, title_norm=? WHERE alma=?",
                      [(norm(r["shelfmark"]), norm(r["title"]), r["alma"]) for r in rows])
    for ix in ("CREATE INDEX IF NOT EXISTS ix_ms_snorm ON manuscripts(shelfmark_norm)",
               "CREATE INDEX IF NOT EXISTS ix_ms_tnorm ON manuscripts(title_norm)",
               "CREATE INDEX IF NOT EXISTS ix_ms_fgpinv ON manuscripts(fgp_inventory)",
               "CREATE INDEX IF NOT EXISTS ix_img_scan ON images(fgp_scan)"):
        try: c.execute(ix)
        except sqlite3.OperationalError: pass
    con.commit(); con.close()

def search(term, gz, joinonly, offset, ftitle="", fshelf="", flib="", fplace="",
           scope="", limit=50):
    con = connect(); c = con.cursor()
    term = (term or "").strip()
    almas = set()
    if term:
        # An identifier can reach us in any of the series the NLI uses, so
        # look in all of them. `images` holds only ONE representative FL per
        # scanning; every servable FL is in `manifest_images` and the internal
        # series is in `nli_numbers`. Without those last two, most FL numbers
        # found nothing at all, which is the one thing Core exists to do.
        #
        # No COLLATE NOCASE: these columns are indexed with the default
        # collation, so NOCASE would stop SQLite using the index and scan 27
        # million rows on every keystroke. Identifiers are upper case, so
        # trying the term as typed and upper-cased covers how people type it.
        forms = {term, term.upper()}
        id_hits = set()
        for sql in ("SELECT alma   FROM manuscripts     WHERE alma=?",
                    "SELECT alma   FROM manuscripts     WHERE fgp_inventory=?",
                    "SELECT alma   FROM join_members    WHERE inventory=?",
                    "SELECT alma   FROM images          WHERE fl=?",
                    "SELECT alma   FROM images          WHERE fgp_scan=?",
                    "SELECT alma   FROM scans           WHERE ie=?",
                    "SELECT alma   FROM manifest_images WHERE fl=?",
                    "SELECT alma   FROM manifest_images WHERE ie=?",
                    "SELECT mms_id FROM nli_numbers     WHERE fl_name=?",
                    "SELECT mms_id FROM nli_numbers     WHERE ie=?",
                    "SELECT mms_id FROM nli_numbers     WHERE inventory_id=?"):
            for form in forms:
                try:
                    id_hits.update(r[0] for r in c.execute(sql, (form,)) if r[0])
                except Exception:
                    break
        almas.update(id_hits)
        # former / alternative / cancelled shelfmarks, from MARC 942
        nt_sh = norm(term)
        if nt_sh and 2 <= len(nt_sh) <= 40:
            try:
                almas.update(r[0] for r in c.execute(
                    "SELECT DISTINCT alma FROM shelfmarks WHERE value_norm >= ? "
                    "AND value_norm < ? LIMIT 400",
                    (nt_sh, nt_sh + "\uffff")))
            except Exception:
                pass
        # transcribed text held in Core (see the sections below): a Hebrew
        # phrase typed here finds the manuscripts whose transcription carries
        # it, across both the hand-corrected Rashi cells and the automatic
        # transcriptions of the NLI set
        text_hits = dict(rashi_text_hits(term))
        for _a, _k in tx_text_hits(term).items():
            text_hits[_a] = text_hits.get(_a, 0) + _k
        almas.update(text_hits)
        almas.update(place_hits(term))      # where it was written
        if scope == "text":
            # only the transcribed text: everything else is set aside
            almas = set(text_hits)
        elif scope == "cat":
            almas -= set(text_hits) - place_hits(term)
    else:
        text_hits = {}
        if scope == "text":
            # no search term, but the reader asked for transcribed text only:
            # show the manuscripts that have any
            almas = set(tx_almas())
    where, args = [], []
    if scope == "text":
        # nothing but the text: no title, no library, no shelfmark. With no
        # search term this is every manuscript that has any transcription.
        if almas:
            safe = [a for a in almas if a.isdigit()]
            if len(safe) == len(almas) and len(safe) > 500:
                # thousands of ids: inline them rather than bind them, so this
                # cannot hit SQLite's limit on the number of bound parameters
                where.append("alma IN (%s)" % ",".join(safe))
            else:
                where.append("alma IN (%s)" % ",".join("?" * len(almas)))
                args += list(almas)
        else:
            where.append("1=0")
    elif term and id_hits and IDENT_RE.match(term):
        # An exact identifier already told us the manuscript. Scanning the
        # title, library, place and note of all 576,398 records for a string
        # like FL69514005 costs most of a second and can only ever find the
        # same record, so don't.
        where.append("alma IN (%s)" % ",".join("?" * len(id_hits)))
        args += list(id_hits)
    elif term:
        like = f"%{term}%"; nt = norm(term)
        parts = []
        # The trigram index covers the same columns and matches substrings the
        # same way LIKE does, but without reading all 576,398 records twice.
        # Trigram cannot answer a query shorter than 3 characters, so those
        # still scan.
        if cat_fts_ready(c) and len(term) >= 3:
            cl, arg = fts_clause(term); parts.append(cl); args.append(arg)
            if nt and nt != term and len(nt) >= 3:
                cl, arg = fts_clause(nt); parts.append(cl); args.append(arg)
        else:
            parts += ["title LIKE ?", "library LIKE ?", "city LIKE ?", "country LIKE ?",
                      "genre LIKE ?", "script LIKE ?", "persons LIKE ?",
                      # ownership history and subject headings: real content that
                      # the box was not looking at, 70,902 with provenance alone
                      "provenance LIKE ?", "subject LIKE ?", "material_notes LIKE ?"]
            args += [like] * 10
            if nt:                          # only add normalised matches when non-empty
                parts += ["title_norm LIKE ?", "shelfmark_norm LIKE ?"]; args += [f"%{nt}%", f"%{nt}%"]
        if almas:
            parts.append("alma IN (%s)" % ",".join("?"*len(almas))); args += list(almas)
        sc = script_in_english(term)        # "Ashkenazi square" -> the Hebrew
        if sc:
            parts.append("(" + " AND ".join(["script LIKE ?"]*len(sc)) + ")")
            args += ["%%%s%%" % w for w in sc]
        where.append("(" + " OR ".join(parts) + ")")
    # Per-column filters, ANDed. Each has its own column in the trigram index,
    # so a filter on its own is a lookup rather than a scan of the whole table.
    # Normalised columns are indexed beside their plain ones, so Hebrew
    # punctuation and quote marks do not block a match.
    fast = cat_fts_ready(c)

    def column_filter(value, fts_col, like_sql, like_args, normalise=True):
        v = value.strip()
        if not v:
            return
        nv = norm(v) if normalise else ""
        if fast and max(len(v), len(nv)) >= 3:
            inner = []
            for text in ([v] if not nv or nv == v else [v, nv]):
                if len(text) >= 3:
                    cl, arg = fts_clause(text, fts_col)
                    inner.append(cl); args.append(arg)
            if inner:
                where.append("(" + " OR ".join(inner) + ")")
                return
        where.append(like_sql(nv))
        args.extend(like_args(v, nv))

    column_filter(ftitle, "title",
                  lambda nv: "(title LIKE ? OR title_norm LIKE ?)" if nv else "title LIKE ?",
                  lambda v, nv: [f"%{v}%", f"%{nv}%"] if nv else [f"%{v}%"])
    column_filter(fshelf, "shelf",
                  lambda nv: "shelfmark_norm LIKE ?" if nv else "shelfmark LIKE ?",
                  lambda v, nv: [f"%{nv}%"] if nv else [f"%{v}%"])
    column_filter(flib, "library",
                  lambda nv: "library LIKE ?",
                  lambda v, nv: [f"%{v}%"], normalise=False)
    column_filter(fplace, "place",
                  lambda nv: "(city LIKE ? OR country LIKE ?)",
                  lambda v, nv: [f"%{v}%", f"%{v}%"], normalise=False)
    if gz == "gz":   where.append("is_genizah=1")
    elif gz == "nogz": where.append("(is_genizah IS NULL OR is_genizah=0)")
    if joinonly: where.append("n_joins>0")
    w = ("WHERE " + " AND ".join(where)) if where else ""
    total = c.execute(f"SELECT COUNT(*) FROM manuscripts {w}", args).fetchone()[0]
    rows = c.execute(f"""SELECT alma,shelfmark,title,library,city,country,is_genizah,
                                fgp_inventory,n_scans,n_joins FROM manuscripts {w}
                         ORDER BY (library IS NULL OR library=''), (shelfmark IS NULL OR shelfmark=''), library, shelfmark
                         LIMIT ? OFFSET ?""", args+[limit, offset]).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["scan_types"] = [x[0] for x in c.execute(
            "SELECT DISTINCT scan_type FROM scans WHERE alma=? AND scan_type IS NOT NULL AND scan_type!=''", (r["alma"],))]
        d["n_text"] = text_hits.get(r["alma"], 0)
        out.append(d)
    # Which of these already have their IIIF manifest stored. The page opens
    # the first such result by itself, so the detail panel is never blank, and
    # restricting it to these means that never sets off a live fetch from NLI.
    if out:
        keys = [d["alma"] for d in out]
        try:
            ready = {r[0] for r in c.execute(
                "SELECT alma FROM harvest_log WHERE status='ok' AND alma IN (%s)"
                % ",".join("?" * len(keys)), keys)}
        except Exception:
            ready = set()
        for d in out:
            d["ready"] = 1 if d["alma"] in ready else 0
    con.close()
    return {"total": total, "rows": out, "offset": offset, "limit": limit}

# ------------------------------------------------------------ manifest pages
# The FL numbers in the `images` table come out of NLI's file exports. They are
# the INTERNAL series: they match the filenames on the HPC server, and IIIF
# refuses to serve them. The servable FLs exist only inside the IIIF manifest.
#
# `manifest_images` holds the ones the bulk harvest has collected so far. For a
# manuscript the harvest has not reached yet, we fetch its manifest once, on
# first view, store what comes back, and serve from the table afterwards.
import time, datetime

MANIFEST_URL   = "https://iiif.nli.org.il/IIIFv21/DOCID/PNX_MANUSCRIPTS%s-%d/manifest"
MANIFEST_UA    = "MiDRASH-Core/0.1 (Tel Aviv University; avichaile@tauex.tau.ac.il)"
MANIFEST_PARTS = 12     # most manuscripts have one; a few have several scannings
MANIFEST_TIMEOUT = 8    # seconds per request
MANIFEST_BUDGET  = 20   # seconds for the whole manuscript, so a page never hangs


def _manifest_parse(man):
    """One manifest -> [(ie, seq_no, canvas_no, label, fl), ...]"""
    rows = []
    for si, seq in enumerate(man.get("sequences", []) or []):
        m = re.search(r"(IE\d+)", seq.get("@id", "") or "")
        ie = m.group(1) if m else None
        for ci, cv in enumerate(seq.get("canvases", []) or []):
            label = cv.get("label")
            if isinstance(label, list): label = label[0] if label else None
            if isinstance(label, dict): label = label.get("@value")
            mm = re.search(r"(FL\d+)", cv.get("@id", "") or "")
            if not mm:
                mm = re.search(r"(FL\d+)", json.dumps(cv.get("images", [])))
            rows.append((ie, si + 1, ci + 1, label, mm.group(1) if mm else None))
    return rows


def manifest_fetch(alma):
    """Every part of one manuscript's manifest. [] if NLI has nothing or is
    unreachable. Never raises, never runs longer than MANIFEST_BUDGET."""
    out, deadline = [], time.monotonic() + MANIFEST_BUDGET
    for part in range(1, MANIFEST_PARTS + 1):
        if time.monotonic() > deadline:
            break
        req = urllib.request.Request(MANIFEST_URL % (alma, part),
                                     headers={"User-Agent": MANIFEST_UA})
        try:
            with urllib.request.urlopen(req, timeout=MANIFEST_TIMEOUT) as r:
                man = json.loads(r.read().decode("utf-8", "replace"))
        except Exception:
            break
        rows = _manifest_parse(man)
        if not rows:
            break
        out.extend(rows)
    return out


def _manifest_stored(c, alma):
    return [dict(r) for r in c.execute(
        "SELECT ie,seq_no,canvas_no,label,fl FROM manifest_images "
        "WHERE alma=? ORDER BY seq_no, canvas_no", (alma,))]


def manifest_pages(alma, c):
    """Servable FLs for one manuscript, fetching and storing them on first view
    if the harvest has not reached it yet."""
    if not alma:
        return []
    try:
        c.execute("""CREATE TABLE IF NOT EXISTS manifest_images (
            alma TEXT, ie TEXT, seq_no INTEGER, canvas_no INTEGER,
            label TEXT, fl TEXT)""")
        rows = _manifest_stored(c, alma)
    except Exception:
        return []
    if rows:
        return rows

    fetched = manifest_fetch(alma)
    if not fetched:
        return []

    try:
        # another request may have stored the same manuscript while we waited
        if _manifest_stored(c, alma):
            return _manifest_stored(c, alma)
        c.executemany("INSERT INTO manifest_images VALUES (?,?,?,?,?,?)",
                      [(alma,) + r for r in fetched])
        c.execute("""CREATE TABLE IF NOT EXISTS harvest_log (
            alma TEXT PRIMARY KEY, status TEXT, n_canvases INTEGER,
            n_seqs INTEGER, detail TEXT, fetched_at TEXT)""")
        c.execute("INSERT OR REPLACE INTO harvest_log VALUES (?,?,?,?,?,?)",
                  (alma, "ok", len(fetched), len({r[1] for r in fetched}),
                   "on demand", datetime.datetime.now().isoformat(" ", "seconds")))
        c.connection.commit()
    except Exception:
        pass

    return [{"ie": r[0], "seq_no": r[1], "canvas_no": r[2],
             "label": r[3], "fl": r[4]} for r in fetched]


# One manuscript shown on the opening page, with every identifier it carries.
# A search box alone reads as another search engine; seeing one record with its
# current shelfmark, its former shelfmark, its ALMA, its Rosetta IE and its two
# FL series says in two seconds what Core actually is. Read from the live
# database rather than written into the page, so it can never go stale, and
# built once then kept. Every step is guarded: if anything is missing the page
# simply leaves the block out.
EXAMPLE_SHELFMARK = "Ms. BR 87"   # a former shelfmark, MARC 942 indicator 5
_EXAMPLE = None

# The picture on the opening page: the illuminated opening of the Worms Mahzor,
# chosen by looking through its 228 pages. Its own record supplies the caption,
# so nothing about it is written into the page by hand except which page.
HERO_ALMA = "990000445600205171"
HERO_FL = "FL21042245"            # canvas 3, the archway with the display word
_HERO = None

def hero_card():
    global _HERO
    if _HERO is not None:
        return _HERO
    card = {}
    try:
        con = connect(); c = con.cursor()
        try:
            m = c.execute("SELECT shelfmark,title,date,library,city "
                          "FROM manuscripts WHERE alma=?", (HERO_ALMA,)).fetchone()
            if m:
                card = {"alma": HERO_ALMA, "fl": HERO_FL,
                        "shelfmark": m["shelfmark"], "title": m["title"],
                        "date": m["date"], "library": m["library"], "city": m["city"]}
        finally:
            con.close()
    except Exception:
        card = {}
    _HERO = card
    return _HERO

def example_card():
    global _EXAMPLE
    if _EXAMPLE is not None:
        return _EXAMPLE
    card = {}
    try:
        con = connect(); c = con.cursor()
        try:
            alma = None
            n = norm(EXAMPLE_SHELFMARK)
            r = c.execute("SELECT alma FROM shelfmarks WHERE value_norm=? LIMIT 1",
                          (n,)).fetchone()
            if r:
                alma = r[0]
            if alma:
                m = c.execute("SELECT alma,shelfmark,library,city,country,n_scans "
                              "FROM manuscripts WHERE alma=?", (alma,)).fetchone()
                if m:
                    card = {"alma": m["alma"], "shelfmark": m["shelfmark"],
                            "library": m["library"], "city": m["city"],
                            "country": m["country"], "n_scans": m["n_scans"] or 0}
                    def one(sql, args):
                        try:
                            r = c.execute(sql, args).fetchone()
                            return r[0] if r and r[0] else ""
                        except Exception:
                            return ""
                    card["former"] = [
                        {"kind": v["kind"], "value": v["value"]}
                        for v in c.execute(
                            "SELECT kind,value FROM shelfmarks WHERE alma=? "
                            "AND value_norm!=? ORDER BY ind LIMIT 3",
                            (alma, norm(m["shelfmark"] or "")))]
                    card["ie"] = (one("SELECT ie FROM scans WHERE alma=? AND ie!=''", (alma,))
                                  or one("SELECT ie FROM manifest_images WHERE alma=? AND ie!=''", (alma,)))
                    card["fl_internal"] = one(
                        "SELECT fl FROM images WHERE alma=? AND fl!=''", (alma,))
                    card["fl_servable"] = one(
                        "SELECT fl FROM manifest_images WHERE alma=? AND fl!=''", (alma,))
                    # a page to show. Not the first, which is nearly always the
                    # binding or a colour card, and not a fixed offset either,
                    # because a manuscript with several scannings would land on
                    # the cover of the second. Take the middle of one scanning.
                    img = ""
                    try:
                        ie = one("SELECT ie FROM manifest_images WHERE alma=? "
                                 "AND fl!='' AND ie!='' LIMIT 1", (alma,))
                        if ie:
                            n_im = c.execute(
                                "SELECT COUNT(*) FROM manifest_images "
                                "WHERE alma=? AND ie=? AND fl!=''", (alma, ie)).fetchone()[0]
                            img = one("SELECT fl FROM manifest_images WHERE alma=? "
                                      "AND ie=? AND fl!='' ORDER BY canvas_no LIMIT 1 OFFSET ?",
                                      (alma, ie, max(0, n_im // 2)))
                        if not img:
                            n_im = c.execute(
                                "SELECT COUNT(*) FROM manifest_images "
                                "WHERE alma=? AND fl!=''", (alma,)).fetchone()[0]
                            img = one("SELECT fl FROM manifest_images WHERE alma=? "
                                      "AND fl!='' ORDER BY canvas_no LIMIT 1 OFFSET ?",
                                      (alma, max(0, n_im // 2)))
                    except Exception:
                        img = ""
                    card["fl_image"] = img or card["fl_servable"]
        finally:
            con.close()
    except Exception:
        card = {}
    _EXAMPLE = card
    return _EXAMPLE


def detail(alma, q=""):
    con = connect(); c = con.cursor()
    m = c.execute("SELECT * FROM manuscripts WHERE alma=?", (alma,)).fetchone()
    if not m: con.close(); return {}
    d = dict(m)
    try:
        d["variants"] = [dict(r) for r in c.execute(
            "SELECT kind,value,owner FROM shelfmarks WHERE alma=? ORDER BY ind", (alma,))]
    except Exception:
        d["variants"] = []
    d["scans"] = [dict(r) for r in c.execute("SELECT ie,scan_type,image_count FROM scans WHERE alma=?", (alma,))]
    d["images"] = [dict(r) for r in c.execute(
        "SELECT fl,folio_label,fgp_scan FROM images WHERE alma=? LIMIT 12", (alma,))]
    try:
        d["pages"] = manifest_pages(alma, c)
    except Exception:
        d["pages"] = []
    # passages of transcribed text in Core that match the current search
    d["passages"] = rashi_passages(alma, q) + tx_passages(alma, q, c)
    d["written"] = place_written(alma)
    d["joins"] = [dict(r) for r in c.execute("""
        SELECT DISTINCT j.join_id, j.join_type, j.scholar, j.confidence
        FROM join_members jm JOIN joins j ON j.join_id=jm.join_id WHERE jm.alma=?""", (alma,))]
    jids = [j["join_id"] for j in d["joins"]]
    d["partners"] = []
    if jids:
        q = ("SELECT jm.alma, MIN(jm.inventory) inventory, m.shelfmark, m.library, m.title "
             "FROM join_members jm LEFT JOIN manuscripts m ON m.alma=jm.alma "
             "WHERE jm.join_id IN (%s) AND jm.alma!=? GROUP BY jm.alma "
             "ORDER BY m.shelfmark" % ",".join("?"*len(jids)))
        d["partners"] = [dict(r) for r in c.execute(q, jids+[alma])]
    con.close()
    return d

PAGE = r"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>MiDRASH Core — search</title>
<meta name="referrer" content="no-referrer">
<style>
 body{font-family:system-ui,sans-serif;margin:0;background:#FBFAF6;color:#1F2B3A}
 header{padding:13px 22px;border-bottom:1px solid #D2CBB8;background:#fff;display:flex;align-items:baseline;gap:14px;flex-wrap:wrap}
 h1{font-size:18px;margin:0;font-family:Georgia,serif}
 h1 button{all:unset;cursor:pointer;color:inherit;font:inherit}
 body.home h1 button{cursor:default}
 h1 button:hover{color:#26456B}
 body.home h1 button:hover{color:inherit}
 .stat{color:#5A6473;font-size:12px}
 .txtb{display:inline-block;font-size:10.5px;padding:1px 6px;border-radius:999px;
   background:#EFEAF6;color:#4B3B78;border:1px solid #DCD2EC;direction:rtl}
 .viewer{margin:6px 0 12px}
 .vnav{display:flex;align-items:center;gap:8px;margin-top:6px}
 .vb{font:inherit;font-size:17px;line-height:1;padding:2px 11px;border-radius:7px;
   border:1px solid #D9D3C2;background:#fff;color:#26456B;cursor:pointer}
 .vb:disabled{color:#C3C7CC;cursor:default}
 .vb:not(:disabled):hover{background:#F3F0E7}
 #vsl{flex:1;min-width:70px;accent-color:#26456B}
 .vlab{font-size:11.5px;color:#5A6473;white-space:nowrap}
 .psg{margin:4px 0 10px}
 .p1{border:1px solid #E7E2D6;border-radius:9px;background:#FFFDF7;
   padding:8px 11px;margin-bottom:7px}
 .p1 .pm{font-size:11px;color:#5A6473;margin-bottom:3px;direction:rtl;text-align:right}
 .p1 .pt{direction:rtl;text-align:right;font-size:14.5px;line-height:1.7}
 .p1 .pt b{color:#26456B}
 .p1.jump{cursor:pointer}
 .p1.jump:hover{border-color:#26456B;background:#FFF}
 .bh{color:#1E7A46;background:#E8F3ED;border:1px solid #CFE4D8;border-radius:999px;padding:0 6px}
 .ba{color:#A96A12;background:#F8F1E3;border:1px solid #EADFC6;border-radius:999px;padding:0 6px}
 nav.vw{margin-left:auto;display:flex;align-items:center;gap:4px;flex-wrap:wrap}
 nav.vw a{display:inline-flex;align-items:center;gap:5px;font-size:12.5px;
   text-decoration:none;color:#26456B;padding:5px 11px;border-radius:7px;
   border:1px solid #D9D3C2;background:#fff;white-space:nowrap}
 nav.vw a:hover{background:#F3F0E7;border-color:#C2BAA4}
 nav.vw .sep{width:1px;height:17px;background:#E0DAC9;margin:0 5px}
 nav.vw a.proj{color:#26456B;border-color:#C2CBD8;background:#F7F9FC}
 nav.vw a.proj:hover{background:#EDF2F9;border-color:#A8B6C9}
 /* this used to be a yellow strip, which read as a warning rather than an
    invitation. On the opening page it is replaced by a friendly line further
    down, near the bottom, where it reads as an offer and not an alarm. */
 .newbar{background:#F6F4EC;border-bottom:1px solid #E6E0D0;color:#5A6473;
   font-size:13.5px;padding:10px 22px;line-height:1.45}
 .newbar a{color:#26456B;font-weight:600}
 nav.vw svg.lk{width:9px;height:11px;color:#9AA0A8;flex:none}
 .bar{padding:11px 22px;display:flex;gap:9px;flex-wrap:wrap;align-items:center;border-bottom:1px solid #ECE7D9;background:#fff}
 input,select{font-size:14px;padding:8px 11px;border:1px solid #D2CBB8;border-radius:8px;background:#fff;color:#1F2B3A}
 input#q{flex:1;min-width:300px}
 label{font-size:13px;color:#5A6473;display:inline-flex;gap:5px;align-items:center}
 main{display:grid;grid-template-columns:1fr 400px;align-items:start}
 .list{overflow:auto}
 /* The opening state, shown until the first search. Core used to drop the
    reader straight into 576,398 rows, which reads as an internal tool rather
    than something to use. Nothing is removed: the table and its filters come
    back the moment anything is searched. */
 #introTop,#introBottom{display:none}
 body.home #introTop{display:flex}
 body.home #introBottom{display:block}
 body.home main{display:none}
 /* on the opening page the big line below the box already gives the counts */
 body.home header .stat{display:none}
 body.home .newbar{display:none}
 .hello{margin-top:20px;font-size:15.5px;color:#4A5565;line-height:1.6}
 .hello a{color:#26456B;font-weight:600}
 body.home .bar{border-bottom:none;background:transparent;padding:0 22px;
   max-width:800px;margin:0 auto}
 body.home .bar select,body.home .bar label{display:none}
 body.home input#q{font-size:19px;padding:16px 19px;min-width:0}
 #introTop{max-width:1060px;margin:0 auto;padding:52px 22px 26px;
   gap:46px;align-items:center;justify-content:center}
 #introTop .introwords{flex:1 1 520px;max-width:620px}
 #introTop h2{font-family:Georgia,serif;font-size:37px;font-weight:600;
   margin:0 0 16px;letter-spacing:-.3px;line-height:1.2}
 #introTop p{margin:0;font-size:18px;line-height:1.65;color:#434E5E}
 #hero{flex:0 0 330px;margin:0}
 #hero .heroim{border:1px solid #D2CBB8;border-radius:10px;overflow:hidden;
   background:#F4F2EB;line-height:0;box-shadow:0 2px 14px rgba(60,50,30,.10)}
 #hero img{width:100%;height:auto;display:block}
 #hero figcaption{margin-top:9px;font-size:13px;line-height:1.5;color:#737B88}
 @media (max-width:900px){
   body.home #introTop{flex-direction:column;gap:26px;text-align:center}
   #introTop .introwords{flex:1 1 auto}
   #hero{flex:0 0 auto;max-width:330px;order:2}
 }
 #introBottom{max-width:800px;margin:0 auto;padding:20px 22px 56px;text-align:center}
 #homestat{font-size:16px;color:#4A5565;line-height:1.7}
 .tryline{margin-top:30px;font-size:16px;color:#4A5565}
 .try{display:flex;flex-wrap:wrap;gap:10px;justify-content:center;margin-top:13px}
 .try button{border:1px solid #D2CBB8;background:#fff;border-radius:999px;
   padding:9px 19px;font-size:16px;cursor:pointer;font-family:inherit;color:#26456B}
 .try button:hover{background:#F3F0E7;border-color:#C2BAA4}
 .try button .w{color:#7E858E;font-size:14px;margin-inline-start:9px}
 .scopeline{margin-top:30px;font-size:14.5px;color:#737B88;line-height:1.6}
 #example{margin-top:38px;text-align:start}
 .exlab{font-size:14px;color:#737B88;text-align:center;margin-bottom:11px}
 .excard{border:1px solid #D2CBB8;border-radius:12px;background:#fff;
   padding:18px 20px;display:flex;gap:22px;align-items:flex-start}
 .excard .exbody{flex:1;min-width:0}
 .exim{flex:0 0 190px;border:1px solid #E3DDCC;border-radius:7px;overflow:hidden;
   background:#F4F2EB;line-height:0}
 .exim img{width:100%;height:auto;display:block}
 @media (max-width:620px){
   .excard{flex-direction:column}
   .exim{flex:0 0 auto;align-self:center;max-width:230px}
 }
 .excard .exhead{font-size:19px;font-weight:600;margin-bottom:2px}
 .excard .exwhere{font-size:14.5px;color:#5A6473;margin-bottom:14px}
 .exrow{display:flex;gap:14px;padding:7px 0;border-top:1px solid #F0ECE0;
   font-size:15px;align-items:baseline;flex-wrap:wrap}
 .exrow .k{flex:0 0 160px;color:#737B88;font-size:14px}
 .exrow .v{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:15px;
   color:#1F2B3A;word-break:break-all}
 .exrow .v.plain{font-family:inherit}
 .exfoot{font-size:14.5px;color:#5A6473;text-align:center;margin-top:11px}
 @media (max-width:560px){ .exrow .k{flex:0 0 100%} }
 @media (max-width:640px){
   #introTop{padding:34px 18px 20px}
   #introTop h2{font-size:28px}
   #introTop p{font-size:16.5px}
   #homestat,.tryline,.try button{font-size:15px}
 }
 .count{padding:7px 22px;color:#5A6473;font-size:12px;display:flex;gap:12px;align-items:center}
 /* a search over the transcribed text can take a moment: say so, rather than
    leaving the reader wondering whether their return key did anything */
 /* not .bar: that name is already the search bar above */
 .busybar{height:2px;overflow:hidden;position:relative;background:transparent}
 .busybar.on{background:#EDE7D7}
 .busybar.on::after{content:"";position:absolute;top:0;bottom:0;left:0;width:30%;
   background:#26456B;animation:barslide 1.1s infinite linear}
 @keyframes barslide{from{transform:translateX(-110%)}to{transform:translateX(440%)}}
 table.busy{opacity:.45}
 .count .wait{color:#8A6D2B}
 .busymsg{color:#5A6473;padding:34px 22px;font-size:13px}
 .busymsg .dots::after{content:"";animation:dots 1.2s steps(4,end) infinite}
 @keyframes dots{0%{content:""}25%{content:"."}50%{content:".."}75%{content:"..."}}
 table{width:100%;border-collapse:collapse;font-size:13px}
 th,td{text-align:left;padding:8px 22px;border-bottom:1px solid #ECE7D9;vertical-align:top}
 th{position:sticky;top:0;background:#F3F0E7;font-size:10.5px;text-transform:uppercase;letter-spacing:.4px;color:#5A6473}
 tr.filters th{top:33px;padding:5px 22px;background:#F8F6EF}
 .cf{width:100%;font-size:12px;padding:5px 8px;border:1px solid #D9D3C2;border-radius:6px;text-transform:none;letter-spacing:0;font-weight:400}
 tr.r{cursor:pointer} tr.r:hover{background:#fff}
 tr.sel{background:#E8EEF6;box-shadow:inset 4px 0 0 #26456B}
 .mono{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:11px;color:#8a8f98}
 .shelf{font-family:Georgia,serif;font-size:14px}
 .heb{font-size:14px}
 .type{font-size:10px;font-weight:700;padding:1px 8px;border-radius:99px}
 .type.gz{background:#E7F3EE;color:#0F6E56} .type.ms{background:#E9EEF6;color:#26456B}
 .tag{display:inline-block;background:#F1F2F4;border-radius:5px;padding:0 6px;margin:1px;font-size:10.5px;color:#54606F}
 .jn{background:#F8EEDD;color:#7a4e00;border-radius:99px;padding:0 7px;font-size:11px;font-weight:700}
 .muted{color:#b3b8bf}
 .btn{padding:5px 12px;border:1px solid #D2CBB8;border-radius:7px;background:#fff;cursor:pointer;font-size:13px}
 .btn:disabled{opacity:.4;cursor:default}
 .detail{border-left:1px solid #D2CBB8;background:#fff;padding:18px 20px;position:sticky;top:0;align-self:start;max-height:calc(100vh - 108px);overflow:auto}
 .detail h2{font-family:Georgia,serif;font-size:17px;margin:0 0 2px;line-height:1.2}
 .detail .k{font-size:10px;text-transform:uppercase;letter-spacing:.4px;color:#5A6473;margin:14px 0 4px;font-weight:700;border-bottom:1px solid #ECE7D9;padding-bottom:3px}
 .kv{font-size:13px;margin:3px 0} .kv b{color:#5A6473;font-weight:600}
 .img{margin:10px 0;border:1px solid #E2DDD0;border-radius:8px;overflow:hidden;background:#F3F0E7}
 .img img{display:block;width:100%;max-height:340px;object-fit:contain;background:#F3F0E7}
 .empty{color:#b3b8bf;padding:40px;text-align:center}
 .partner{padding:6px 0;border-bottom:1px solid #F0ECE0;font-size:12.5px;cursor:pointer}
 .partner:hover{color:#0F6E56}
 #joinsPanel{display:none;position:fixed;inset:0;background:#fff;z-index:50;flex-direction:column}
 footer.credits{border-top:1px solid #D2CBB8;background:#fff;
   padding:20px 22px 26px;margin-top:30px}
 footer.credits .logos{display:flex;flex-wrap:wrap;align-items:center;
   gap:16px 30px;margin-bottom:14px}
 footer.credits .logos img{height:40px;width:auto}
 footer.credits p{margin:0;font-size:11.5px;line-height:1.55;
   color:#5A6473;max-width:960px}
</style></head><body class="home">
<header><h1><button type="button" id="homeBtn" title="back to the start">MiDRASH Core</button></h1><span class="stat" id="stat">…</span>
 <nav class="vw">
  <a href="/notes">Catalogue notes</a>
  <a href="/dating">Dating lookup</a>
  <a href="/vatican" title="download the Vatican transcriptions">Vatican texts</a>
  <span class="sep"></span>
  <a href="/bnfplus/" target="_blank" rel="noopener">BnF viewer</a>
  <a href="/geniza/" target="_blank" rel="noopener">GenizaNexus</a>
  <span class="sep"></span>
  <a href="/project" class="proj" title="for MiDRASH project members">MiDRASH project<svg class="lk" viewBox="0 0 10 12"><path d="M2.2 5.2V3.3a2.8 2.8 0 0 1 5.6 0v1.9" fill="none" stroke="currentColor" stroke-width="1.3"/><rect x="1" y="5" width="8" height="6.3" rx="1.2" fill="currentColor"/></svg></a>
 </nav></header>
<div class="newbar">MiDRASH Core is new and still growing.
 <a href="mailto:avichaile@tauex.tau.ac.il?subject=MiDRASH%20Core">Tell me what you
 find, what is missing, or what would help your work</a>.</div>
<div id="introTop">
 <figure id="hero" hidden><div class="heroim"><img id="heroImg" alt=""></div>
  <figcaption id="heroCap"></figcaption></figure>
 <div class="introwords">
 <h2>An index of every Hebrew manuscript, its catalogue record and its text</h2>
 <p>MiDRASH Core holds one entry for each manuscript in the National Library of
 Israel's Ktiv catalogue, from libraries worldwide. An entry gathers the
 catalogue record, what the manuscript is called now and what it was called
 before, the numbers its scans and images carry, and its text where there is
 any. Start from any one of them.</p>
 </div>
</div>
<div class="bar">
 <input id="q" placeholder="Search everything, or any ID (ALMA / IE / FL / C-scan / FGP no.)" autocomplete="off">
 <select id="scope" title="what to search in"><option value="">search everything</option><option value="cat">catalogue only</option><option value="text">transcribed text only</option></select>
 <select id="gz"><option value="">all manuscripts</option><option value="gz">from the Cairo Genizah</option><option value="nogz">not from the Genizah</option></select>
 <label><input type="checkbox" id="joinonly"> in a join</label>
</div>
<div id="introBottom">
 <div id="homestat">…</div>
 <div class="tryline">Try
  <div class="try">
   <button type="button" data-try="Ms. BR 87">Ms. BR 87<span class="w">a former shelfmark</span></button>
   <button type="button" data-try="990001981090205171">990001981090205171<span class="w">an ALMA number</span></button>
   <button type="button" data-try="&#1489;&#1512;&#1493;&#1498; &#1488;&#1514;&#1492; &#1500;&#1497;&#1492;&#1493;&#1492;">&#1489;&#1512;&#1493;&#1498; &#1488;&#1514;&#1492; &#1500;&#1497;&#1492;&#1493;&#1492;<span class="w">in the transcribed text</span></button>
  </div>
 </div>
 <div id="example" hidden>
  <div class="exlab">One manuscript, as Core holds it</div>
  <div class="excard" id="excard"></div>
  <div class="exfoot">Searching any one of these finds this manuscript.</div>
 </div>
 <div class="scopeline">Transcriptions are produced automatically and have not
  been corrected by hand.</div>
 <div class="hello">MiDRASH Core is new and still growing. Tell me what you
  find, what is missing, or what would help your work:
  <a href="mailto:avichaile@tauex.tau.ac.il?subject=MiDRASH%20Core">avichaile@tauex.tau.ac.il</a></div>
</div>
<main>
 <div class="list">
  <div class="count"><span id="count"></span>
    <button class="btn" id="prev">‹ prev</button><button class="btn" id="next">next ›</button></div>
  <div class="busybar" id="busybar"></div>
  <table><thead>
  <tr><th></th><th>Shelfmark</th><th>Title</th><th>Library</th><th>Place</th><th>Scans</th><th>Joins</th></tr>
  <tr class="filters"><th></th>
    <th><input class="cf" id="fshelf" placeholder="filter shelfmark"></th>
    <th><input class="cf" id="ftitle" placeholder="filter title (e.g. רש״י)"></th>
    <th><input class="cf" id="flib" placeholder="filter library"></th>
    <th><input class="cf" id="fplace" placeholder="filter place"></th>
    <th></th><th></th></tr>
  </thead>
  <tbody id="rows"></tbody></table>
 </div>
 <div class="detail" id="detail"><div class="empty">Select a result to see its full record and image.</div></div>
</main>
<script>
let off=0, total=0;
const JOINS_URL="https://avichailevy-sys.github.io/midrash-core/";
const esc=s=>(s==null?'':String(s)).replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
const IIIF=fl=>`https://nli-proxy.avichai-levy.workers.dev/IIIFv21/${fl}/full/max/0/default.jpg`;
// a page at full size is several megabytes, far too slow to turn pages with
const VIEW=fl=>`https://nli-proxy.avichai-levy.workers.dev/IIIFv21/${fl}/full/900,/0/default.jpg`;
async function stats(){const d=await (await fetch('/stats')).json();
 document.getElementById('stat').textContent=d.total.toLocaleString()+' catalogue records · '+d.genizah.toLocaleString()+' Genizah records · '+d.joins.toLocaleString()+' joins';
 const h=document.getElementById('homestat');
 if(h) h.textContent=d.total.toLocaleString()+' catalogue records: about 105,000 manuscripts '
   +'and about 290,000 Cairo Genizah fragments, from every library Ktiv covers.'
   +(d.text?' '+d.text.toLocaleString()+' manuscripts also have searchable transcribed text.':'');}
function params(){const p=new URLSearchParams();p.set('q',document.getElementById('q').value);
 p.set('gz',document.getElementById('gz').value);p.set('joinonly',document.getElementById('joinonly').checked?'1':'');
 p.set('scope',document.getElementById('scope').value);
 p.set('ftitle',document.getElementById('ftitle').value);p.set('fshelf',document.getElementById('fshelf').value);
 p.set('flib',document.getElementById('flib').value);p.set('fplace',document.getElementById('fplace').value);
 p.set('offset',off);return p;}
let runSeq=0;
// The bar appears at once, but the wording only after a moment, so a quick
// search does not flash "searching" at the reader for 80 milliseconds.
let waitTimer=null;
function busy(on){
 const b=document.getElementById('busybar'); if(b) b.classList.toggle('on',on);
 const t=document.querySelector('.list table'); if(t) t.classList.toggle('busy',on);
 clearTimeout(waitTimer);
 if(on){
   waitTimer=setTimeout(function(){
     const c=document.getElementById('count');
     if(c) c.innerHTML='<span class="wait">searching the catalogue and the '
       + 'transcribed text<span class="dots"></span></span>';
   },400);
 }
}
async function run(){const my=++runSeq;
 busy(true);
 let d;
 try{ d=await (await fetch('/search?'+params())).json(); }
 catch(err){
   if(my===runSeq){busy(false);
     document.getElementById('count').textContent='the search did not come back. try again.';}
   return;
 }
 if(my!==runSeq)return;
 busy(false);
 total=d.total;
 const from=d.rows.length?off+1:0,to=off+d.rows.length;
 document.getElementById('count').textContent=d.total.toLocaleString()+' results'+(d.total?`  ·  ${from}–${to}`:'');
 document.getElementById('prev').disabled=off<=0;document.getElementById('next').disabled=to>=d.total;
 document.getElementById('rows').innerHTML=d.rows.map(x=>`<tr class="r" data-a="${esc(x.alma)}" data-ready="${x.ready?1:0}">
  <td>${x.is_genizah?'<span class="type gz">Cairo Genizah</span>':''}</td>
  <td><div class="shelf">${esc(x.shelfmark)||'<span class=muted>—</span>'}</div><div class="mono">${esc(x.alma)}</div>${x.n_text?`<div><span class="txtb" title="found in the transcribed text of this manuscript">\u05d8\u05e7\u05e1\u05d8 · ${x.n_text}</span></div>`:''}</td>
  <td class="heb">${esc(x.title)||''}</td>
  <td>${esc(x.library)||'<span class=muted>—</span>'}</td>
  <td>${[x.city,x.country].filter(Boolean).map(esc).join(', ')||'<span class=muted>—</span>'}</td>
  <td>${x.n_scans||0}${(x.scan_types||[]).map(t=>` <span class="tag">${esc(t)}</span>`).join('')}</td>
  <td>${x.n_joins?`<span class="jn">${x.n_joins}</span>`:'<span class=muted>—</span>'}</td></tr>`).join('');
 autoOpen();
}

// The detail panel used to sit empty until the reader clicked something, which
// reads as a broken page. Open the first result whose manifest is already
// stored, so a manuscript and its image are on screen from the start. Only
// those, so this never sets off a live manifest fetch from NLI. If the
// manuscript already on screen is still among the results, it is left alone.
let shownAlma="";
function autoOpen(){
 let still=false;
 document.querySelectorAll('#rows tr.r').forEach(function(t){
   if(shownAlma&&t.dataset.a===shownAlma) still=true;});
 if(still){
   document.querySelectorAll('tr.r').forEach(function(t){
     t.classList.toggle('sel',t.dataset.a===shownAlma);});
   return;
 }
 const tr=document.querySelector('#rows tr.r[data-ready="1"]');
 if(tr) openMs(tr.dataset.a);
}
async function gotoPartner(alma, shelf){
  // navigate the left list to this fragment (as if searched), then open + select it
  document.getElementById('q').value = shelf || alma;
  ['ftitle','fshelf','flib','fplace'].forEach(id=>document.getElementById(id).value='');
  document.getElementById('gz').value=''; document.getElementById('joinonly').checked=false;
  document.getElementById('scope').value='';
  off=0;
  await run();
  await openMs(alma);
  const row=document.querySelector('tr.r[data-a="'+alma+'"]');
  if(row) row.scrollIntoView({block:'center'});
}
let msSeq=0;
async function openMs(alma){
 const mine=++msSeq;
 document.querySelectorAll('tr.r').forEach(t=>t.classList.toggle('sel',t.dataset.a===alma));
 const det=document.getElementById('detail');
 // the first view of a manuscript may have to fetch its IIIF manifest
 det.innerHTML='<div class="busymsg">opening<span class="dots"></span></div>';
 det.scrollTop=0;
 let d;
 try{ d=await (await fetch('/ms?alma='+encodeURIComponent(alma)+'&q='+encodeURIComponent(document.getElementById('q').value||''))).json(); }
 catch(err){
   if(mine===msSeq) det.innerHTML='<div class="busymsg">could not open this manuscript. try again.</div>';
   return;
 }
 if(mine!==msSeq) return;
 shownAlma=alma;
 const kv=(k,v)=>v?`<div class="kv"><b>${k}:</b> ${esc(v)}</div>`:'';
 VPG=(d.pages||[]).filter(function(p){return p.fl;});
 VI=firstRealPage(VPG);
 const psg=d.passages||[];
 // A text hit knows which canvas it sits on, so the viewer opens on that page
 // rather than on the cover. Rashi passages carry no canvas and are skipped.
 const pageIndexOf=function(x){
   if(!x||!x.canvas) return -1;
   for(let i=0;i<VPG.length;i++){
     if(VPG[i].canvas_no===x.canvas&&(!x.ie||VPG[i].ie===x.ie)) return i;
   }
   return -1;
 };
 for(let i=0;i<psg.length;i++){
   const k=pageIndexOf(psg[i]);
   if(k>=0){VI=k;break;}
 }
 const fallbackFl=(d.images&&d.images[0])?d.images[0].fl:null;
 const imgHtml=VPG.length
  ? `<div class="viewer">
      <div class="img" id="vbox"><a id="vlink" target="_blank" rel="noopener"><img id="vimg" referrerpolicy="no-referrer" onerror="vFailed()" onload="this.style.opacity=1"></a><div class="empty" id="vmsg" style="display:none;padding:20px">image restricted by the NLI — not available for display</div></div>
      <div class="vnav">
        <button class="vb" id="vprev" title="previous page">‹</button>
        <input type="range" id="vsl" min="0" max="${VPG.length-1}" step="1">
        <button class="vb" id="vnext" title="next page">›</button>
        <span class="vlab" id="vlab"></span>
      </div>
     </div>`
  : (fallbackFl?`<div class="img"><a href="https://nli-proxy.avichai-levy.workers.dev/IIIFv21/${fallbackFl}/full/max/0/default.jpg" target="_blank" rel="noopener"><img loading="lazy" referrerpolicy="no-referrer" src="${IIIF(fallbackFl)}" onerror="this.closest('.img').innerHTML='<div class=empty style=padding:20px>image restricted by the NLI — not available for display</div>'"></a></div>`:'');
 const psgHtml=psg.length?`<div class="k">Transcribed text matching your search (${psg.length})</div>
  <div class="psg">`+psg.map(function(x){
    const k=pageIndexOf(x);
    return '<div class="p1'+(k>=0?' jump':'')+'"'+(k>=0?' data-vi="'+k+'" title="show this page"':'')
      +'><div class="pm">'+esc(x.witness)+' \u00b7 '+esc(x.verse)
      +(x.page?' \u00b7 '+esc(x.page):'')
      +' <span class="'+(x.by_hand?'bh':'ba')+'">'+(x.by_hand?'\u05ea\u05d5\u05e7\u05df \u05d1\u05d9\u05d3':'\u05d0\u05d5\u05d8\u05d5\u05de\u05d8\u05d9')+'</span></div>'
      +'<div class="pt heb">'+(x.dh?'<b>'+esc(x.dh)+'</b> ':'')+esc(x.text||'')+'</div></div>';
  }).join('')+`</div>`:'';
 document.getElementById('detail').innerHTML=`<h2 class="heb">${esc(d.shelfmark||d.alma)}</h2>
  <div class="kv heb">${esc(d.title||'')}</div>
  ${d.is_genizah?'<div class="kv"><b>Origin:</b> Cairo Genizah</div>':''}
  ${imgHtml}
  ${psgHtml}
  <div class="k">Where it is</div>
  ${kv('Library',d.library)}${kv('Place',[d.city,d.country].filter(Boolean).join(', '))}${kv('Shelfmark',d.shelfmark)}
  ${(d.written||[]).length?`<div class="kv"><b>Written in:</b> ${(d.written||[]).map(w=>esc(w.value)).join(' · ')} <span class=muted style="font-size:11px">(from the catalogue)</span></div>`:''}
  <div class="k">Identifiers</div>
  ${kv('ALMA',d.alma)}${kv('FGP number',d.fgp_inventory)}
  ${(d.variants&&d.variants.length>1)?'<div class="k">Also known as</div>'+d.variants.filter(function(v){return v.kind!=='current';}).map(function(v){return '<div class="kv"><b>'+esc(v.value)+'</b> <span class=muted>'+esc(v.kind.replace(/_/g,' '))+(v.owner?' \u00b7 '+esc(v.owner):'')+'</span></div>';}).join(''):''}
  <div class="k">Description</div>
  ${kv('Date',d.date)}${kv('Language',d.language)}${kv('Script',d.script)}${kv('Genre',d.genre)}${kv('Subject',d.subject)}
  ${kv('Extent',d.extent)}${kv('Dimensions',d.dimensions)}${kv('Material',d.material_notes)}${kv('People',d.persons)}${kv('Provenance',d.provenance)}
  <div class="k">Scans (${d.scans.length})</div>
  ${d.scans.map(s=>`<div class="kv mono">${esc(s.ie)} · ${esc(s.scan_type||'?')} · ${s.image_count||'?'} img</div>`).join('')||'<div class=muted>—</div>'}
  <div class="k">Pages${VPG.length?' ('+VPG.length+')':''}</div>
  ${VPG.length?VPG.slice(0,12).map(function(p){return '<div class="kv mono">'+esc(p.fl)+' '+esc(p.label||'')+'</div>';}).join('')+(VPG.length>12?'<div class="kv muted">and '+(VPG.length-12)+' more</div>':''):'<div class=muted>no IIIF manifest</div>'}
  <div class="k">File numbers in the NLI export (first ${d.images.length})</div>
  ${d.images.map(i=>`<div class="kv mono">${esc(i.fl)} ${esc(i.folio_label||'')} ${i.fgp_scan?'· '+esc(i.fgp_scan):''}</div>`).join('')||'<div class=muted>—</div>'}
  <div class="k">Joins (${d.joins.length})</div>
  ${d.joins.map(j=>{const clean=v=>{v=esc(v||'');return /^NULL$/i.test(v)?'':v;};const bits=['join '+esc(j.join_id)];[clean(j.join_type),clean(j.scholar),clean(j.confidence)].forEach(x=>{if(x)bits.push(x);});return `<div class="kv">${bits.join(' · ')}</div>`;}).join('')||'<div class=muted>none</div>'}
  ${d.partners.length?'<div class="k">Join partners ('+d.partners.length+')</div>'+d.partners.map(function(p){var label=esc(p.shelfmark||p.title||('FGP '+(p.inventory||''))||p.alma);var sub=esc(p.library||'')+(p.alma?'  \u00b7  '+esc(p.alma):'')+(p.inventory?'  \u00b7  FGP '+esc(p.inventory):'');var sh=(p.shelfmark||'').replace(/'/g,'');var click=p.alma?('gotoPartner("'+esc(p.alma)+'","'+esc(sh)+'")'):'';return '<div class="partner"'+(p.alma?' onclick=\''+click+'\'':'')+' title="'+(p.alma?'go to this fragment':'not resolvable')+'">'+'<div>'+label+(p.alma?' <span style="color:#0F6E56;font-size:11px">\u21b5 open</span>':'')+'</div>'+'<div class="mono" style="font-size:10.5px">'+sub+'</div></div>';}).join(''):''}`;
 vMount();
 // clicking a matching passage turns the viewer to that page
 const pc=document.querySelector('#detail .psg');
 if(pc) pc.addEventListener('click',function(e){
   const el=e.target.closest('.p1.jump'); if(!el) return;
   VI=+el.dataset.vi; vRender();
   const v=document.querySelector('#detail .viewer');
   if(v&&v.scrollIntoView) v.scrollIntoView({block:'nearest'});
 });
 document.getElementById('detail').scrollTop=0;
}

// ---- page viewer -----------------------------------------------------------
// Manifests begin with the binding and blank leaves, so opening on the first
// canvas shows a cover. Where the labels name folios we start at the first one;
// where they do not we start at the beginning and let the reader move.
let VPG=[], VI=0;
const FOLIO=/\d\s?[arvb]\]?$/i;
const FRONT=/cover|binding|spine|board|flyleaf|fly leaf|guard|blank|endpaper|piatto|risguardia|colou?r chart|ruler|target|\u05db\u05e8\u05d9\u05db\u05d4/i;
function firstRealPage(pages){
  for(let i=0;i<pages.length;i++){
    if(FOLIO.test((pages[i].label||'').trim())) return i;
  }
  for(let i=0;i<pages.length;i++){
    const l=(pages[i].label||'').trim();
    if(l && !FRONT.test(l)) return i;
  }
  return 0;
}
function vFailed(){
  // keep the element: replacing it would break the page controls
  const i=document.getElementById('vimg'); if(i) i.style.display='none';
  const m=document.getElementById('vmsg'); if(m) m.style.display='';
}
function vRender(){
  if(!VPG.length) return;
  const p=VPG[VI], n=VPG.length;
  const img=document.getElementById('vimg'); if(!img) return;
  const msg=document.getElementById('vmsg'); if(msg) msg.style.display='none';
  img.style.display='';
  img.style.opacity='.3';          // dim until the new page has arrived
  img.src=VIEW(p.fl);
  document.getElementById('vlink').href='https://nli-proxy.avichai-levy.workers.dev/IIIFv21/'+p.fl+'/full/max/0/default.jpg';
  document.getElementById('vlab').textContent=(p.label?p.label+'  \u00b7  ':'')+(VI+1)+' / '+n;
  document.getElementById('vsl').value=VI;
  document.getElementById('vprev').disabled=(VI<=0);
  document.getElementById('vnext').disabled=(VI>=n-1);
}
function vGo(step){
  if(!VPG.length) return;
  VI=Math.max(0,Math.min(VPG.length-1,VI+step));
  vRender();
}
function vMount(){
  if(!VPG.length) return;
  const prev=document.getElementById('vprev'); if(!prev) return;
  prev.onclick=function(){vGo(-1);};
  document.getElementById('vnext').onclick=function(){vGo(1);};
  document.getElementById('vsl').oninput=function(e){VI=+e.target.value;vRender();};
  vRender();
}
let t;document.getElementById('rows').addEventListener('click',e=>{const r=e.target.closest('tr.r');if(r)openMs(r.dataset.a);});

// Search as you type, but only from three characters. The catalogue index
// works on three-character sequences, so one or two characters fall back to
// reading every record, which takes seconds and returns tens of thousands of
// rows that help nobody. Enter still searches whatever is typed, so nothing
// is forbidden, it just does not happen by itself.
const MIN_CHARS = 3;
function tooShort(){
  const vals = ['q','ftitle','fshelf','flib','fplace']
        .map(id => document.getElementById(id).value.trim());
  return vals.some(v => v.length > 0 && v.length < MIN_CHARS);
}
function sayTooShort(){
  const c = document.getElementById('count');
  if (c) c.innerHTML = '<span class="wait">type at least ' + MIN_CHARS
      + ' letters, or press Enter to search anyway</span>';
}
function typed(force){
  clearTimeout(t);
  leaveHome();
  if (!force && tooShort()) { busy(false); sayTooShort(); return; }
  t = setTimeout(() => { off = 0; run(); }, force ? 0 : 220);
}
['q','gz','scope','joinonly','ftitle','fshelf','flib','fplace'].forEach(id => {
  const el = document.getElementById(id);
  el.addEventListener('input', () => typed(false));
  el.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); typed(true); } });
});
document.getElementById('prev').onclick=()=>{off=Math.max(0,off-50);run();};
document.getElementById('next').onclick=()=>{if(off+50<total){off+=50;run();}};

// The page opens on the introduction instead of on the whole catalogue. The
// first search of any kind puts the table and its filters back, and from then
// on the page behaves exactly as before.
function leaveHome(){document.body.classList.remove('home');}
// Clicking the name goes back to the start: clears the box and every filter,
// empties the results and the detail panel, and shows the introduction again.
function goHome(){
  ['q','ftitle','fshelf','flib','fplace'].forEach(function(id){
    var e=document.getElementById(id); if(e) e.value='';});
  document.getElementById('gz').value='';
  document.getElementById('scope').value='';
  document.getElementById('joinonly').checked=false;
  clearTimeout(t); runSeq++; busy(false);
  off=0; total=0; shownAlma='';
  document.getElementById('rows').innerHTML='';
  document.getElementById('count').textContent='';
  document.getElementById('detail').innerHTML=
    '<div class="empty">Select a result to see its full record and image.</div>';
  try{history.replaceState(null,'',location.pathname);}catch(e){}
  document.body.classList.add('home');
  window.scrollTo(0,0);
}
document.getElementById('homeBtn').addEventListener('click',goHome);

// The worked example under the box. If the server has nothing for it, the
// block stays hidden and the page is exactly as it would have been.
async function example(){
 let d; try{ d=await (await fetch('/example')).json(); }catch(e){ return; }
 if(!d||!d.alma) return;
 const rows=[];
 const add=(k,v,plain)=>{ if(v) rows.push(
   `<div class="exrow"><div class="k">${esc(k)}</div><div class="v${plain?' plain':''}">${esc(v)}</div></div>`); };
 // the kind column holds the MARC 942 indicator as a machine word
 const KIND={current:'current shelfmark',duplicate_elsewhere:'duplicate copy elsewhere',
   catalogue_number:'catalogue number',alternative:'alternative number in use',
   former_collection:'former shelfmark',cancelled:'cancelled old number',
   copyist:'copied by hand'};
 const kindLabel=k=>KIND[k]||String(k||'also catalogued as').replace(/_/g,' ');
 (d.former||[]).forEach(f=>add(kindLabel(f.kind),f.value,true));
 add('ALMA, the catalogue record',d.alma);
 add('IE, the Rosetta scanning',d.ie);
 add('FL, internal image number',d.fl_internal);
 add('FL, servable image number',d.fl_servable);
 if(!rows.length) return;
 const where=[d.library,d.city,d.country].filter(Boolean).map(esc).join(', ');
 // the page image, if there is one. NLI's image service is often down
 // overnight, so a failure removes the picture and leaves the rest.
 const im=d.fl_image
   ?`<div class="exim" id="exim"><img src="${esc(VIEW(d.fl_image).replace('/full/900,/','/full/400,/'))}" alt="A page of ${esc(d.shelfmark)||'the manuscript'}" loading="lazy" onerror="var e=document.getElementById('exim');if(e)e.remove();"></div>`
   :'';
 document.getElementById('excard').innerHTML= im+
   `<div class="exbody"><div class="exhead">${esc(d.shelfmark)||'—'}</div>`
   +(where?`<div class="exwhere">${where}${d.n_scans?' · '+d.n_scans+' scanning'+(d.n_scans>1?'s':''):''}</div>`:'')
   +rows.join('')+`</div>`;
 document.getElementById('example').hidden=false;
}
example();

// the picture on the opening page, with its caption from its own record
async function hero(){
 let d; try{ d=await (await fetch('/hero')).json(); }catch(e){ return; }
 if(!d||!d.fl) return;
 const img=document.getElementById('heroImg');
 img.onerror=function(){ const e=document.getElementById('hero'); if(e) e.remove(); };
 img.alt=(d.title||d.shelfmark||'A Hebrew manuscript')+', an illuminated opening';
 img.src=VIEW(d.fl).replace('/full/900,/','/full/700,/');
 const bits=[(d.title||'').replace(/\.\s*$/,''),d.shelfmark,d.date,
             [d.library,d.city].filter(Boolean).join(', ')].filter(Boolean);
 document.getElementById('heroCap').textContent=bits.join(' · ');
 document.getElementById('hero').hidden=false;
}
hero();
document.querySelectorAll('.try button').forEach(function(b){
  b.addEventListener('click',function(){
    document.getElementById('q').value=b.dataset.try;
    document.getElementById('q').focus();
    typed(true);});});
stats();
// ?open=<alma> opens one manuscript straight away, so other pages can link in
(function(){var a=new URLSearchParams(location.search).get('open');
 if(a){leaveHome();run();gotoPartner(a,'');}})();
</script>
<footer class="credits">
 <div class="logos">
  <img src="/static/logos/erc.png" alt="Funded by the European Union, European Research Council">
  <img src="/static/logos/ephe.png" alt="Ecole Pratique des Hautes Etudes, PSL">
  <img src="/static/logos/tau.png" alt="Tel Aviv University">
  <img src="/static/logos/biu.png" alt="Bar-Ilan University">
  <img src="/static/logos/haifa.png" alt="University of Haifa">
  <img src="/static/logos/nli.png" alt="The National Library of Israel">
  <img src="/static/logos/midrash.png" alt="MiDRASH">
 </div>
 <p>MiDRASH Core is part of MiDRASH, Migrations of Textual and Scribal Traditions
 via Large-Scale Computational Analysis of Medieval Manuscripts in Hebrew Script,
 funded by the European Union under ERC Synergy grant agreement 101071829.
 Catalogue records and manuscript images come from the National Library of Israel.</p>
</footer>
</body></html>"""


# --------------------------------------------------- Rashi synopsis, Lekh Lekha
# Rashi's commentary on Parashat Lekh Lekha in four manuscript witnesses, beside
# four reference texts. Built from the synopsis spreadsheet by load_rashi.py.
#
# This is the one place in Core that holds transcribed text rather than
# catalogue data, so it is also where text search is demonstrated. The witnesses
# are in Vienna, Paris, London and Parma; none of them is in BnFplus or the
# Vatican viewer.
_HERE = os.path.dirname(os.path.abspath(DB))
STATIC_DIR = os.path.join(_HERE, "static")
# the file travels in the repository under data/, but also works beside the
# main database if it was put there by hand
RASHI_DB = next((p for p in (os.path.join(_HERE, "data", "rashi.db"),
                             os.path.join(_HERE, "rashi.db"))
                 if os.path.exists(p)), os.path.join(_HERE, "data", "rashi.db"))

# ALMA (18 digits), IE123..., FL123..., or a bare inventory number
IDENT_RE = re.compile(r"^(?:IE|FL)?\d{5,}$", re.I)
_CAT_FTS = None


def cat_fts_ready(c):
    """Whether the catalogue has its trigram index yet.

    Built by build_cat_fts.py. Until it exists the old LIKE scan is used,
    so this code is safe to deploy before the index is built.
    """
    global _CAT_FTS
    if _CAT_FTS is None:
        try:
            _CAT_FTS = bool(c.execute("SELECT 1 FROM sqlite_master WHERE "
                                      "type='table' AND name='cat_fts'").fetchone())
        except Exception:
            _CAT_FTS = False
    return _CAT_FTS


def fts_phrase(text, column=""):
    """An FTS5 phrase query, optionally limited to one indexed column."""
    q = '"%s"' % text.replace('"', '""')
    return ("%s: %s" % (column, q)) if column else q


def fts_clause(text, column=""):
    return ("rowid IN (SELECT rowid FROM cat_fts WHERE cat_fts MATCH ?)",
            fts_phrase(text, column))
_HEB_POINTS = re.compile("[֑-ׇ]")
_HEB_KEEP = re.compile("[^א-תA-Za-z0-9]+")
_HEB_FINALS = str.maketrans("ךםןףץ",
                            "כמנפצ")


def rashi_norm(s):
    """Hebrew letters only, finals folded. Must match load_rashi.py exactly."""
    s = unicodedata.normalize("NFC", s or "")
    s = _HEB_POINTS.sub("", s)
    s = _HEB_KEEP.sub(" ", s)
    return " ".join(s.translate(_HEB_FINALS).split())


def rashi_connect():
    c = sqlite3.connect("file:%s?mode=ro" % RASHI_DB, uri=True)
    c.row_factory = sqlite3.Row
    return c


def rashi_meta():
    con = rashi_connect(); c = con.cursor()
    out = {
        "witnesses": [dict(r) for r in c.execute(
            "SELECT key,label,ie,alma FROM witnesses ORDER BY pos")],
        "refs": [dict(r) for r in c.execute(
            "SELECT key,label FROM refs ORDER BY pos")],
        "n_comments": c.execute("SELECT COUNT(*) FROM comments").fetchone()[0],
        "n_hand": c.execute("SELECT SUM(by_hand) FROM cells").fetchone()[0] or 0,
        "n_cells": c.execute("SELECT COUNT(*) FROM cells").fetchone()[0],
    }
    con.close()
    return out


def _rashi_comments(c, row_nos, hits):
    """Full text of each comment, with the matched cells marked."""
    out = []
    for n in row_nos:
        verse = c.execute("SELECT verse FROM comments WHERE row_no=?", (n,)).fetchone()
        refs = [dict(r) for r in c.execute(
            "SELECT rc.ref_key key, r.label, rc.dh, rc.text FROM ref_cells rc "
            "JOIN refs r ON r.key=rc.ref_key WHERE rc.row_no=? ORDER BY r.pos", (n,))]
        mss = [dict(r) for r in c.execute(
            "SELECT cl.wit_key key, w.label, w.alma, w.ie, cl.dh, cl.text, cl.src, "
            "cl.by_hand, cl.page, cl.seq FROM cells cl "
            "JOIN witnesses w ON w.key=cl.wit_key WHERE cl.row_no=? ORDER BY w.pos", (n,))]
        for lst in (refs, mss):
            for d in lst:
                d["hit"] = (n, d["key"]) in hits
        out.append({"row_no": n, "verse": verse[0] if verse else "",
                    "refs": refs, "mss": mss})
    return out


def rashi_search(q, limit=25):
    con = rashi_connect(); c = con.cursor()
    n = rashi_norm(q)
    if not n:
        con.close()
        return {"q": q, "total": 0, "rows": []}
    try:
        found = c.execute(
            "SELECT row_no, src_key FROM ftx WHERE ftx MATCH ? ORDER BY rank",
            ('"%s"' % n,)).fetchall()
    except sqlite3.OperationalError:
        con.close()
        return {"q": q, "total": 0, "rows": [], "error": "could not read that search"}
    hits = set()
    order = []
    for r in found:
        hits.add((r["row_no"], r["src_key"]))
        if r["row_no"] not in order:
            order.append(r["row_no"])
    rows = _rashi_comments(c, order[:limit], hits)
    con.close()
    return {"q": q, "total": len(order), "shown": len(rows), "rows": rows}


def rashi_text_hits(term):
    """{alma: number of matching passages} for a Hebrew phrase. {} if none."""
    n = rashi_norm(term)
    if not n or len(n) < 2:
        return {}
    try:
        con = rashi_connect(); c = con.cursor()
        rows = c.execute(
            "SELECT w.alma, COUNT(*) FROM ftx JOIN witnesses w ON w.key=ftx.src_key "
            "WHERE ftx MATCH ? AND ftx.kind='ms' AND w.alma!='' GROUP BY w.alma",
            ('"%s"' % n,)).fetchall()
        con.close()
        return {r[0]: r[1] for r in rows}
    except Exception:
        return {}


def rashi_passages(alma, term, limit=12):
    """The matching passages of one manuscript, for the detail panel."""
    n = rashi_norm(term)
    if not (alma and n):
        return []
    try:
        con = rashi_connect(); c = con.cursor()
        rows = c.execute(
            "SELECT ftx.row_no, cm.verse, w.label, cl.dh, cl.text, cl.by_hand, cl.page "
            "FROM ftx JOIN witnesses w ON w.key=ftx.src_key "
            "JOIN cells cl ON cl.row_no=ftx.row_no AND cl.wit_key=w.key "
            "JOIN comments cm ON cm.row_no=ftx.row_no "
            "WHERE ftx MATCH ? AND ftx.kind='ms' AND w.alma=? "
            "ORDER BY ftx.row_no LIMIT ?",
            ('"%s"' % n, alma, limit)).fetchall()
        con.close()
        return [{"verse": r[1], "witness": r[2], "dh": r[3], "text": r[4],
                 "by_hand": r[5], "page": r[6]} for r in rows]
    except Exception:
        return []


def rashi_all_hand(limit=25):
    """The comments where every witness was corrected by hand: the clean set."""
    con = rashi_connect(); c = con.cursor()
    nw = c.execute("SELECT COUNT(*) FROM witnesses").fetchone()[0]
    order = [r[0] for r in c.execute(
        "SELECT row_no FROM cells GROUP BY row_no "
        "HAVING SUM(by_hand)=COUNT(*) AND COUNT(*)=? ORDER BY row_no LIMIT ?",
        (nw, limit))]
    rows = _rashi_comments(c, order, set())
    con.close()
    return {"q": "", "total": len(order), "shown": len(rows), "rows": rows}


# --------------------------------------- automatic transcriptions, Ktiv set
# Kraken output for 120,000 pages: 100 pages from each of 1,200 manuscripts in
# the Ktiv union catalogue, about 54 million words. The manuscripts themselves
# are held mostly in Europe (Parma 361, Paris 307, London 209), and were
# scanned into NLI's Rosetta, which is why they carry ALMA and IE identifiers.
# Built from the ALTO files by alto_extract.py and
# indexed by build_tx_fts.py, which normalises Hebrew exactly as rashi_norm
# does, so one phrase typed in the box searches both corpora the same way.
#
# These are machine transcriptions and have not been corrected, so every
# passage is reported with by_hand=0 and carries the "אוטומטי" badge.
#
# The page number in this database is the canvas position in the scanning, so
# it matches manifest_images.canvas_no and the folio label comes from there.
TX_DB = next((p for p in (os.path.join(_HERE, "data", "transcriptions.db"),
                          os.path.join(_HERE, "transcriptions.db"))
              if os.path.exists(p)), os.path.join(_HERE, "data", "transcriptions.db"))


def tx_connect():
    c = sqlite3.connect("file:%s?mode=ro" % TX_DB, uri=True)
    c.row_factory = sqlite3.Row
    return c


def tx_locate(nphrase, text):
    """The line of a page holding the phrase, or the two lines it runs across.

    Manuscript lines break mid-phrase constantly, which is why the index is
    per page. This finds the line only for the handful of pages on screen.
    """
    if not (nphrase and text):
        return None, ""
    lines = text.split("\n")
    norms = [rashi_norm(ln) for ln in lines]
    for i, nl in enumerate(norms):
        if nphrase in nl:
            return "line %d of %d" % (i + 1, len(lines)), lines[i]
    for i in range(len(lines) - 1):
        if nphrase in (norms[i] + " " + norms[i + 1]).strip():
            return ("lines %d-%d of %d" % (i + 1, i + 2, len(lines)),
                    lines[i] + " / " + lines[i + 1])
    return None, ""


def tx_text_hits(term):
    """{alma: number of matching pages} for a Hebrew phrase. {} if none."""
    n = rashi_norm(term)
    if not n or len(n) < 2:
        return {}
    try:
        con = tx_connect(); c = con.cursor()
        rows = c.execute(
            "SELECT p.alma, COUNT(*) FROM ftx JOIN pages p ON p.id=ftx.rowid "
            "WHERE ftx MATCH ? GROUP BY p.alma", ('"%s"' % n,)).fetchall()
        con.close()
        return {r[0]: r[1] for r in rows}
    except Exception:
        return {}


def tx_passages(alma, term, cur=None, limit=12):
    """The matching pages of one manuscript, shaped like the Rashi passages."""
    n = rashi_norm(term)
    if not (alma and n):
        return []
    try:
        con = tx_connect(); c = con.cursor()
        rows = c.execute(
            "SELECT p.ie, p.page, p.main, p.margin FROM ftx "
            "JOIN pages p ON p.id=ftx.rowid "
            "WHERE ftx MATCH ? AND p.alma=? ORDER BY p.ie, p.page LIMIT ?",
            ('"%s"' % n, alma, limit)).fetchall()
        con.close()
    except Exception:
        return []
    labels = {}
    if cur is not None:
        try:
            labels = {(r[0], r[1]): r[2] for r in cur.execute(
                "SELECT ie, canvas_no, label FROM manifest_images WHERE alma=?",
                (alma,))}
        except Exception:
            labels = {}
    out = []
    for ie, page, main, margin in rows:
        where, snip = tx_locate(n, main)
        if not where:
            where, snip = tx_locate(n, margin)
            if where:
                where = "margin, " + where
        out.append({"witness": labels.get((ie, page)) or ("page %d" % page),
                    "verse": where or "", "page": "", "by_hand": 0,
                    "dh": "", "text": snip or "",
                    # which canvas this is, so the viewer can open on the page
                    # that actually matched instead of on the cover
                    "ie": ie, "canvas": page})
    return out


_TX_ALMAS = None


def tx_almas():
    """Every manuscript that has any transcribed text, read once and kept.

    Used when the reader picks "transcribed text only" with an empty search
    box: the sensible answer there is the manuscripts that have text at all,
    not the whole catalogue.
    """
    global _TX_ALMAS
    if _TX_ALMAS is None:
        try:
            con = tx_connect()
            _TX_ALMAS = [r[0] for r in con.execute(
                "SELECT DISTINCT alma FROM pages WHERE alma!=''")]
            con.close()
        except Exception:
            _TX_ALMAS = []
    return _TX_ALMAS


def tx_meta():
    """Size of the transcription corpus, for the front page. {} if absent."""
    try:
        con = tx_connect(); c = con.cursor()
        n_pages, n_mss, n_words = c.execute(
            "SELECT COUNT(*), COUNT(DISTINCT alma), COALESCE(SUM(n_words),0) "
            "FROM pages").fetchone()
        con.close()
        return {"pages": n_pages, "manuscripts": n_mss, "words": n_words}
    except Exception:
        return {}


RASHI_PAGE = """<!doctype html><html lang=he dir=rtl><meta charset=utf-8>
<title>MiDRASH Core — רש״י, לך לך</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<style>
 :root{--paper:#FBFAF6;--panel:#F3F0E7;--rule:#E2DDD0;--rule2:#D2CBB8;
   --ink:#1F2B3A;--muted:#5A6473;--accent:#26456B;
   --hand:#1E7A46;--hand-bg:#E8F3ED;--auto:#A96A12;--auto-bg:#F8F1E3;--hit:#FFF6D8}
 *{box-sizing:border-box}
 body{margin:0;background:var(--paper);color:var(--ink);
   font:15px/1.65 "Frank Ruhl Libre","Times New Roman",Georgia,serif}
 header{display:flex;align-items:baseline;gap:14px;flex-wrap:wrap;
   padding:14px 22px;border-bottom:1px solid var(--rule2);background:var(--panel)}
 h1{font-size:19px;margin:0;font-weight:600}
 .sub{color:var(--muted);font-size:12.5px}
 header a.back{margin-inline-start:auto;color:var(--accent);text-decoration:none;font-size:13px}
 header a.back:hover{text-decoration:underline}
 main{max-width:1180px;margin:0 auto;padding:20px 22px 60px}
 .bar{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:6px}
 input#q{flex:1;min-width:260px;padding:11px 14px;font:inherit;font-size:16px;
   border:1px solid var(--rule2);border-radius:9px;background:#fff;color:inherit}
 input#q:focus{outline:none;border-color:var(--accent)}
 button{font:inherit;font-size:13.5px;padding:9px 15px;border-radius:9px;
   border:1px solid var(--rule2);background:#fff;color:var(--accent);cursor:pointer}
 button:hover{background:var(--panel)}
 .hint{color:var(--muted);font-size:12.5px;margin:8px 0 18px}
 .hint b{font-weight:600;color:var(--ink);cursor:pointer;border-bottom:1px dotted var(--rule2)}
 .count{color:var(--muted);font-size:13px;margin:16px 0 10px}
 .cmt{border:1px solid var(--rule);border-radius:12px;background:#fff;
   margin-bottom:18px;overflow:hidden}
 .cmt > .top{display:flex;gap:12px;align-items:baseline;flex-wrap:wrap;
   padding:10px 16px;background:var(--panel);border-bottom:1px solid var(--rule)}
 .verse{font-weight:600}
 .dh{color:var(--accent)}
 .grp{padding:4px 0}
 .grp h2{font-size:12px;letter-spacing:.04em;color:var(--muted);font-weight:600;
   margin:12px 16px 4px;text-transform:uppercase}
 .cell{display:grid;grid-template-columns:168px 1fr;gap:14px;
   padding:7px 16px;border-top:1px solid #F0EDE4;align-items:start}
 .cell:first-of-type{border-top:none}
 .cell.hit{background:var(--hit)}
 .lab{font-size:13px;color:var(--muted)}
 .lab .nm{color:var(--ink);display:block}
 .badge{display:inline-block;font-size:11px;padding:1px 7px;border-radius:999px;
   margin-top:3px;border:1px solid transparent}
 .b-hand{color:var(--hand);background:var(--hand-bg);border-color:#CFE4D8}
 .b-auto{color:var(--auto);background:var(--auto-bg);border-color:#EADFC6}
 .pg{font-size:11.5px;color:var(--muted);margin-top:2px}
 .pg a{color:var(--accent);text-decoration:none}
 .pg a:hover{text-decoration:underline}
 .txt{font-size:16px;line-height:1.75}
 .txt .d{color:var(--accent);font-weight:600}
 .none{color:#9AA0A8;font-size:13px}
 .empty{color:var(--muted);padding:28px 4px}
</style>
<header>
 <h1>רש״י על פרשת לך לך</h1>
 <span class=sub id=sub>טוען…</span>
 <a class=back href="/">↶ חזרה ל־MiDRASH Core</a>
</header>
<main>
 <div class=bar>
  <input id=q placeholder="חיפוש בטקסט: מילה או צירוף מתוך רש״י" autocomplete=off>
  <button id=clean>רק קטעים שתוקנו ביד בכל העדים</button>
 </div>
 <div class=hint>
  החיפוש מתעלם מניקוד, מפיסוק ומאותיות סופיות. נסו
  <b data-q="להנאתך ולטובתך">להנאתך ולטובתך</b> ·
  <b data-q="פריה ורביה">פריה ורביה</b> ·
  <b data-q="ואגדלה שמך">ואגדלה שמך</b>
 </div>
 <div id=out class=empty>הקלידו צירוף מילים כדי לראות אותו בכל עדי הנוסח זה לצד זה.</div>
</main>
<script>
const esc=s=>(s==null?'':String(s)).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
let META=null;

function cellHtml(d, isMs){
  const lab = '<div class=lab><span class=nm>'+esc(d.label)+'</span>'
    + (isMs ? '<span class="badge '+(d.by_hand?'b-hand':'b-auto')+'">'
              + (d.by_hand?'תוקן ביד':'אוטומטי') + '</span>' : '')
    + (isMs && (d.page||d.alma) ? '<div class=pg>'
        + (d.page?esc(d.page)+' ':'')
        + (d.alma?'<a href="/?open='+encodeURIComponent(d.alma)+'" target="_blank" rel="noopener">בקטלוג ↗</a>':'')
        + '</div>' : '')
    + '</div>';
  const body = (d.text && d.text.trim())
    ? '<div class=txt>' + (d.dh?'<span class=d>'+esc(d.dh)+'</span> ':'') + esc(d.text) + '</div>'
    : '<div class="txt none">לא אותר</div>';
  return '<div class="cell'+(d.hit?' hit':'')+'">'+lab+body+'</div>';
}

function render(data){
  const out=document.getElementById('out');
  if(data.error){out.className='empty';out.textContent='שגיאה: '+data.error;return;}
  if(!data.rows||!data.rows.length){
    out.className='empty';
    out.textContent = data.q ? 'לא נמצאו קטעים עבור ' + data.q : 'אין קטעים להצגה.';
    return;
  }
  out.className='';
  const n = data.total;
  const found = (n===1 ? 'נמצא קטע אחד' : 'נמצאו ' + n + ' קטעים');
  const head = data.q
    ? '<div class=count>' + found + (data.shown<n?(', מוצגים '+data.shown):'')
      + ' · השורות המודגשות הן אלה שבהן נמצא הצירוף</div>'
    : '<div class=count>' + n + ' קטעים שתוקנו ביד בכל ארבעת העדים</div>';
  out.innerHTML = head + data.rows.map(function(r){
    return '<div class=cmt>'
      + '<div class=top><span class=verse>בראשית ' + esc(r.verse) + '</span>'
      + '<span class=dh>' + esc((r.refs[0]&&r.refs[0].dh)||'') + '</span></div>'
      + '<div class=grp><h2>נוסחי ייחוס</h2>' + r.refs.map(function(d){return cellHtml(d,false);}).join('') + '</div>'
      + '<div class=grp><h2>כתבי היד</h2>' + r.mss.map(function(d){return cellHtml(d,true);}).join('') + '</div>'
      + '</div>';
  }).join('');
}

async function go(){
  const q=document.getElementById('q').value.trim();
  if(!q){document.getElementById('out').className='empty';
    document.getElementById('out').textContent='הקלידו צירוף מילים כדי לראות אותו בכל עדי הנוסח זה לצד זה.';return;}
  const r=await fetch('/rashi/search?q='+encodeURIComponent(q));
  render(await r.json());
}
let t;
document.getElementById('q').addEventListener('input',function(){clearTimeout(t);t=setTimeout(go,260);});
document.getElementById('clean').onclick=async function(){
  document.getElementById('q').value='';
  render(await (await fetch('/rashi/clean')).json());
};
document.querySelectorAll('.hint b').forEach(function(b){
  b.onclick=function(){document.getElementById('q').value=b.dataset.q;go();};
});
(async function(){
  META=await (await fetch('/rashi/meta')).json();
  document.getElementById('sub').textContent =
    META.n_comments + ' קטעים · ' + META.witnesses.length + ' כתבי יד · '
    + META.refs.length + ' נוסחי ייחוס · ' + META.n_hand + ' תאים תוקנו ביד';
})();
</script></html>"""



# ------------------------------------------------------ where it was written
# city/country say where a manuscript is HELD. Where it was WRITTEN comes from
# MARC 260/264/751 and lives in places.db, built by extract_places.py.
PLACES_DB = next((p for p in (os.path.join(_HERE, "data", "places.db"),
                              os.path.join(_HERE, "places.db"))
                  if os.path.exists(p)), os.path.join(_HERE, "data", "places.db"))


def places_connect():
    c = sqlite3.connect("file:%s?mode=ro" % PLACES_DB, uri=True)
    c.row_factory = sqlite3.Row
    return c


def place_hits(term):
    """ALMAs whose recorded place of writing matches, matching anywhere in the
    value rather than only at the start: the catalogue writes 'Frankfurt am
    Main (Germany)', so a search for Germany has to reach inside. The table is
    about 64,000 rows, so scanning it costs nothing."""
    n = norm(term)
    if not n or len(n) < 3:
        return set()
    try:
        con = places_connect(); c = con.cursor()
        rows = c.execute(
            "SELECT DISTINCT alma FROM places WHERE value_norm LIKE ? LIMIT 20000",
            ("%" + n.replace("%", "").replace("_", "") + "%",)).fetchall()
        con.close()
        return {r[0] for r in rows}
    except Exception:
        return set()


def place_written(alma):
    """What the catalogue says about where this manuscript was written."""
    if not alma:
        return []
    try:
        con = places_connect(); c = con.cursor()
        rows = c.execute("SELECT DISTINCT value, tag FROM places WHERE alma=?",
                         (alma,)).fetchall()
        con.close()
        return [{"value": r[0], "tag": r[1]} for r in rows]
    except Exception:
        return []


# ------------------------------------------------- script names in English
# The script is recorded in Hebrew only, which shuts out anyone who does not
# read it. These are word fragments, not whole values, so "ashkenazi square"
# becomes two conditions and matches אשכנזית מרובעת whatever the word order.
SCRIPT_EN = {
    "ashkenazi": "אשכנזית",
    "ashkenazic": "אשכנזית",
    "sephardi": "ספרדית",
    "sephardic": "ספרדית",
    "sefardi": "ספרדית",
    "spanish": "ספרדית",
    "italian": "איטלקית",
    "oriental": "מזרחית",
    "eastern": "מזרחית",
    "yemenite": "תימנית",
    "yemeni": "תימנית",
    "maghrebi": "מערבית",
    "maghribi": "מערבית",
    "byzantine": "ביזנטית",
    "karaite": "קראית",
    "persian": "פרסית",
    "square": "מרובעת",
    "cursive": "רהוטה",
    "semicursive": "בינונית",
    "intermediate": "בינונית",
    "script": None,          # ignored: "ashkenazi script" is the same request
    "hand": None,
}


def script_in_english(term):
    """['אשכנזית','מרובעת'] for 'Ashkenazi square', or None if this is not a
    script name. Every word must be known, so ordinary searches are untouched."""
    words = re.findall(r"[A-Za-z]+", (term or "").lower().replace("-", ""))
    if not words or len(words) > 4:
        return None
    if re.search(r"[^\sA-Za-z-]", (term or "").strip()):
        return None                      # mixed with digits or Hebrew: leave it
    out = []
    for w in words:
        if w not in SCRIPT_EN:
            return None
        v = SCRIPT_EN[w]
        if v and v not in out:
            out.append(v)
    return out or None

# ----------------------------------------------------------- MARC 500 notes
NOTES_DB = os.path.join(os.path.dirname(os.path.abspath(DB)), "notes.db")
CSV_CAP = 150000

def notes_connect():
    c = sqlite3.connect("file:%s?mode=ro" % NOTES_DB, uri=True)
    c.row_factory = sqlite3.Row
    return c

def notes_where(q, lib, shelf):
    w, p = [], []
    if q:
        w.append("(f500 LIKE ? OR title LIKE ?)"); p += ["%"+q+"%", "%"+q+"%"]
    if lib:
        w.append("library LIKE ?"); p.append("%"+lib+"%")
    if shelf:
        w.append("shelfmark LIKE ?"); p.append("%"+shelf+"%")
    return (" WHERE " + " AND ".join(w) if w else ""), p

def notes_search(q, lib, shelf, offset):
    con = notes_connect(); c = con.cursor()
    where, p = notes_where(q, lib, shelf)
    total = c.execute("SELECT COUNT(*) FROM notes" + where, p).fetchone()[0]
    rows = [dict(r) for r in c.execute(
        "SELECT alma,shelfmark,title,library,note_no,f500 FROM notes" + where +
        " ORDER BY shelfmark, alma, note_no LIMIT 100 OFFSET ?", p + [offset])]
    con.close()
    return {"total": total, "offset": offset, "rows": rows}

def notes_csv(q, lib, shelf):
    import csv, io
    con = notes_connect(); c = con.cursor()
    where, p = notes_where(q, lib, shelf)
    buf = io.StringIO()
    buf.write("\ufeff")                      # BOM, so Excel reads Hebrew
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(["alma", "shelfmark", "title", "library", "genre",
                "language", "date", "note_no", "f500"])
    n = 0
    for r in c.execute("SELECT alma,shelfmark,title,library,genre,language,date,"
                       "note_no,f500 FROM notes" + where +
                       " ORDER BY shelfmark, alma, note_no LIMIT ?", p + [CSV_CAP]):
        w.writerow([r[k] or "" for k in r.keys()]); n += 1
    con.close()
    return buf.getvalue(), n

NOTES_PAGE = r"""<!doctype html><html lang=he dir=rtl><meta charset=utf-8>
<title>MiDRASH Core — הערות קטלוג (MARC 500)</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<style>
:root{--bg:#faf8f3;--ink:#1c1a17;--mut:#5b5449;--line:#c9c2b4;--acc:#6a7a52}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
     font:15px/1.5 Georgia,"Times New Roman",serif}
header{padding:14px 18px;border-bottom:1px solid var(--line);display:flex;
       align-items:baseline;gap:14px;flex-wrap:wrap}
h1{font-size:20px;margin:0;font-weight:normal}
.sub{color:var(--mut);font-size:13px}
.bar{padding:12px 18px;display:flex;gap:8px;flex-wrap:wrap;align-items:center}
input{font:14px Georgia,serif;padding:8px 10px;border:1px solid var(--line);
      border-radius:4px;background:#fff}
#q{flex:1;min-width:260px;font-size:16px}
button{font:14px Georgia,serif;padding:8px 14px;border:1px solid var(--acc);
       background:var(--acc);color:#fff;border-radius:4px;cursor:pointer}
button.ghost{background:#fff;color:var(--acc)}
.count{padding:0 18px;color:var(--mut);font-size:13px}
table{width:100%;border-collapse:collapse;font-size:14px}
th{text-align:right;font-size:12px;text-transform:uppercase;letter-spacing:.4px;
   color:var(--mut);padding:8px 10px;border-bottom:1px solid var(--line);
   background:#f2efe7;position:sticky;top:0}
td{padding:8px 10px;border-bottom:1px solid #e8e3d8;vertical-align:top}
tr:hover td{background:#f4f1e9}
.sm{font-size:12px;color:var(--mut)}
.note{max-width:620px}
mark{background:#f3e9a8;padding:0 1px}
.pg{padding:14px 18px;display:flex;gap:8px;align-items:center}
.empty{padding:40px 18px;color:var(--mut);text-align:center}
</style>
<header>
  <h1>הערות קטלוג</h1>
  <span class=sub>שדה MARC 500 — <span id=tot></span> הערות מתוך קטלוג כתיב המלא</span>
  <span class=sub style=margin-right:auto><a href="/">← MiDRASH Core</a></span>
</header>
<div class=bar>
  <input id=q placeholder="חיפוש בהערות ובכותרים (למשל: מדרש)" autofocus>
  <input id=lib placeholder="ספרייה" size=18>
  <input id=shelf placeholder="מספר מדף" size=16>
  <button onclick=go(0)>חפש</button>
  <button class=ghost onclick=dl()>הורדה ל-CSV</button>
</div>
<div class=count id=count></div>
<div id=out></div>
<div class=pg id=pg></div>
<script>
var OFF=0;
function esc(s){return (s||"").replace(/[&<>]/g,function(c){
  return {"&":"&amp;","<":"&lt;",">":"&gt;"}[c];});}
function hl(s,q){ if(!q) return esc(s);
  try{ return esc(s).replace(new RegExp(q.replace(/[.*+?^${}()|[\]\\]/g,"\\$&"),"g"),
       function(m){return "<mark>"+m+"</mark>";}); }catch(e){ return esc(s); } }
function params(){
  return "q="+encodeURIComponent(q.value.trim())
       +"&lib="+encodeURIComponent(lib.value.trim())
       +"&shelf="+encodeURIComponent(shelf.value.trim()); }
function go(off){
  OFF=off||0;
  out.innerHTML="<div class=empty>טוען…</div>"; pg.innerHTML="";
  fetch("/notes/search?"+params()+"&offset="+OFF).then(function(r){return r.json();})
  .then(function(d){
    count.textContent = d.total.toLocaleString()+" הערות";
    if(!d.rows.length){ out.innerHTML="<div class=empty>אין תוצאות</div>"; return; }
    var qq=q.value.trim();
    var h="<table><tr><th>מספר מדף</th><th>כותר</th>"
         +"<th>ספרייה</th><th>מס׳</th><th>שדה 500 — הערה</th></tr>";
    d.rows.forEach(function(r){
      h+="<tr><td>"+esc(r.shelfmark)+"<div class=sm>"+esc(r.alma)+"</div></td>"
       +"<td>"+hl(r.title,qq)+"</td><td class=sm>"+esc(r.library)+"</td>"
       +"<td class=sm>"+r.note_no+"</td>"
       +"<td class=note>"+hl(r.f500,qq)+"</td></tr>";
    });
    out.innerHTML=h+"</table>";
    var p="";
    if(OFF>0) p+="<button class=ghost onclick='go("+Math.max(0,OFF-100)+")'>→ הקודם</button>";
    if(OFF+100<d.total) p+="<button class=ghost onclick='go("+(OFF+100)+")'>הבא ←</button>";
    p+="<span class=sm>"+(OFF+1)+"–"+Math.min(OFF+100,d.total)+"</span>";
    pg.innerHTML=p;
  });
}
function dl(){ window.location="/notes/csv?"+params(); }
q.addEventListener("keydown",function(e){ if(e.key==="Enter") go(0); });
lib.addEventListener("keydown",function(e){ if(e.key==="Enter") go(0); });
shelf.addEventListener("keydown",function(e){ if(e.key==="Enter") go(0); });
fetch("/notes/search?q=&lib=&shelf=&offset=0").then(function(r){return r.json();})
  .then(function(d){ tot.textContent=d.total.toLocaleString(); });
go(0);
</script></html>"""



# ---------------------------------------------------------------- dating ---

DATING_DOCS = {
  "date": "MARC field 260 subfield c: the date as the cataloguer wrote it, "
          "usually in Hebrew. Present on about 128,000 of 576,000 records.",
  "date_marc": "MARC field 008, characters 7-14: two four-character dates, "
               "the earliest then the latest, with 'u' for an unknown digit. "
               "So 17uu is somewhere in the 1700s, 17uu18uu a range across "
               "the 1700s and 1800s, 1812 a single year, uuuuuuuu unknown. "
               "Present on about 569,000 of 576,000 records.",
  "caveat": "Both values come from the NLI catalogue as supplied. How the "
            "cataloguer arrived at a date, whether from a colophon, the "
            "script, or an earlier description, is not recorded in the data."
}

def _parse_marc_date(s):
    """008/07-14 -> {'earliest':int|None,'latest':int|None,'precision':str}."""
    out = {"earliest": None, "latest": None, "precision": "unknown"}
    if not s:
        return out
    s = s.strip()
    parts = [s[0:4], s[4:8]] if len(s) >= 8 else [s[0:4], ""]

    def one(p):
        # returns (low, high) or (None, None)
        if not p or len(p) < 4:
            return (None, None)
        if p == "uuuu" or not p[0].isdigit():
            return (None, None)
        lo = p.replace("u", "0")
        hi = p.replace("u", "9")
        try:
            return (int(lo), int(hi))
        except ValueError:
            return (None, None)

    lo1, hi1 = one(parts[0])
    lo2, hi2 = one(parts[1])

    lows  = [v for v in (lo1, lo2) if v is not None]
    highs = [v for v in (hi1, hi2) if v is not None]
    if not lows:
        return out
    out["earliest"] = min(lows)
    out["latest"]   = max(highs) if highs else max(lows)

    if out["earliest"] == out["latest"]:
        out["precision"] = "exact year"
    elif out["latest"] - out["earliest"] == 99:
        out["precision"] = "century"
    else:
        out["precision"] = "range"
    return out


def _dating_con():
    con = connect()
    sp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "shelfmarks.db")
    if os.path.exists(sp):
        try:
            con.execute("ATTACH DATABASE ? AS sm", (sp,))
        except Exception:
            pass
    return con


def dating_lookup(alma="", shelfmark=""):
    alma = (alma or "").strip()
    shelfmark = (shelfmark or "").strip()
    if not alma and not shelfmark:
        return {"found": False, "error": "give an alma number or a shelfmark"}

    con = _dating_con()
    c = con.cursor()
    row = None
    matched_on = ""

    try:
        if alma:
            row = c.execute(
                "SELECT alma,shelfmark,title,date,date_marc,library,city "
                "FROM manuscripts WHERE alma=?", (alma,)).fetchone()
            matched_on = "alma"

        if row is None and shelfmark:
            n = norm(shelfmark)          # the file's own normalisation
            row = c.execute(
                "SELECT alma,shelfmark,title,date,date_marc,library,city "
                "FROM manuscripts WHERE shelfmark_norm=?", (n,)).fetchone()
            if row:
                matched_on = "current shelfmark"
            else:
                # try every recorded variant, including former and cancelled
                hit = None
                try:
                    hit = c.execute(
                        "SELECT alma,kind,value FROM sm.shelfmarks "
                        "WHERE value_norm=? LIMIT 1", (n,)).fetchone()
                except Exception:
                    hit = None
                if hit is None:
                    # value_norm may have been built with other rules
                    try:
                        hit = c.execute(
                            "SELECT alma,kind,value FROM sm.shelfmarks "
                            "WHERE normjs(value)=? LIMIT 1", (n,)).fetchone()
                    except Exception:
                        hit = None
                if hit:
                    row = c.execute(
                        "SELECT alma,shelfmark,title,date,date_marc,library,city "
                        "FROM manuscripts WHERE alma=?", (hit[0],)).fetchone()
                    matched_on = "%s shelfmark (%s)" % (hit[1] or "other", hit[2])
    finally:
        try:
            con.close()
        except Exception:
            pass

    if row is None:
        return {"found": False,
                "error": "no record found",
                "notes": DATING_DOCS}

    alma_v, shelf_v, title, date_v, marc_v, lib, city = row
    parsed = _parse_marc_date(marc_v)

    return {
        "found": True,
        "matched_on": matched_on,
        "alma": alma_v,
        "shelfmark": shelf_v or "",
        "title": title or "",
        "library": lib or "",
        "city": city or "",
        "date": date_v or "",
        "date_marc": marc_v or "",
        "earliest": parsed["earliest"],
        "latest": parsed["latest"],
        "precision": parsed["precision"],
        "notes": DATING_DOCS,
    }


DATING_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MiDRASH Core - dating lookup</title>
<style>
  :root{
    --bg:#faf8f3; --panel:#f4f1e9; --panel-2:#eae5d8; --rule:#c9c2b4;
    --rule-soft:#ddd8cc; --ink:#1c1a17; --muted:#5b5449; --hl:#6a7a52;
    --hl-soft:#e8ecdd;
  }
  *{box-sizing:border-box}
  body{font-family:Georgia,"Times New Roman",serif;background:var(--bg);
       color:var(--ink);margin:0;padding:28px 20px;line-height:1.55}
  .wrap{max-width:720px;margin:0 auto}
  h1{font-size:22px;font-weight:normal;margin:0 0 2px}
  .sub{color:var(--muted);font-size:13px;margin:0 0 24px}
  form{background:var(--panel);border:1px solid var(--rule);padding:16px;
       margin-bottom:20px}
  label{display:block;font-size:12px;text-transform:uppercase;
        letter-spacing:.5px;color:var(--muted);margin-bottom:4px}
  input[type=text]{width:100%;padding:8px 10px;font-size:15px;
       font-family:inherit;border:1px solid var(--rule);background:#fff;
       color:var(--ink)}
  .row{margin-bottom:12px}
  .or{text-align:center;color:var(--muted);font-size:12px;margin:10px 0}
  button{font-family:inherit;font-size:15px;padding:8px 20px;cursor:pointer;
         background:var(--hl);color:#fff;border:none}
  button:hover{background:#5a6a46}
  table{border-collapse:collapse;width:100%;margin:0 0 18px}
  th{text-align:left;font-size:11px;text-transform:uppercase;
     letter-spacing:.5px;color:var(--muted);font-weight:bold;
     padding:6px 12px 6px 0;width:170px;vertical-align:top;
     border-bottom:1px solid var(--rule-soft)}
  td{padding:6px 0;border-bottom:1px solid var(--rule-soft);
     vertical-align:top}
  .mono{font-family:"Courier New",monospace;font-size:14px}
  .big{font-size:17px}
  .empty{color:var(--muted);font-style:italic}
  .msg{padding:12px;background:var(--panel-2);border:1px solid var(--rule)}
  details{margin-top:26px;font-size:13px;color:var(--muted)}
  summary{cursor:pointer;color:var(--hl)}
  details p{margin:10px 0}
  details b{color:var(--ink);font-family:"Courier New",monospace}
  .api{margin-top:22px;font-size:12px;color:var(--muted)}
  .api code{font-family:"Courier New",monospace;background:var(--panel);
            padding:1px 5px;border:1px solid var(--rule-soft)}
</style>
</head>
<body>
<div class="wrap">

<h1>Dating lookup</h1>
<p class="sub">MiDRASH Core &middot; catalogue dates from the NLI Ktiv records</p>

<form id="f">
  <div class="row">
    <label for="alma">ALMA number</label>
    <input type="text" id="alma" placeholder="990001469420205171" autocomplete="off">
  </div>
  <div class="or">or</div>
  <div class="row">
    <label for="shelf">Shelfmark</label>
    <input type="text" id="shelf" placeholder="Ms. Heb. 10429=28" autocomplete="off" dir="auto">
  </div>
  <button type="submit">Look up</button>
</form>

<div id="out"></div>

<details>
  <summary>Where these dates come from</summary>
  <p><b>date</b> &mdash; MARC field 260 subfield c: the date as the cataloguer
  wrote it, usually in Hebrew. Present on about 128,000 of 576,000 records.</p>
  <p><b>date_marc</b> &mdash; MARC field 008, characters 7 to 14: two
  four-character dates, the earliest then the latest, with <b>u</b> for an
  unknown digit. So <b>17uu</b> is somewhere in the 1700s, <b>17uu18uu</b> a
  range across the 1700s and 1800s, <b>1812</b> a single year, and
  <b>uuuuuuuu</b> unknown. Present on about 569,000 of 576,000 records.</p>
  <p>Earliest, latest and precision are worked out here from date_marc. They
  are not in the catalogue.</p>
  <p>Both values come from the NLI catalogue as supplied. How the cataloguer
  arrived at a date, whether from a colophon, the script, or an earlier
  description, is not recorded in the data.</p>
</details>

<p class="api">The same lookup as JSON:
<code>/dating/lookup?alma=...</code> or <code>/dating/lookup?shelfmark=...</code></p>

</div>
<script>
var f=document.getElementById('f'), out=document.getElementById('out');
var ia=document.getElementById('alma'), is=document.getElementById('shelf');

function esc(s){return String(s==null?'':s)
  .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}

function row(label,val,cls){
  var v = (val===null||val===undefined||val==='')
        ? '<span class="empty">not in the catalogue</span>'
        : '<span class="'+(cls||'')+'" dir="auto">'+esc(val)+'</span>';
  return '<tr><th>'+label+'</th><td>'+v+'</td></tr>';
}

function rawRow(label,html){
  return '<tr><th>'+label+'</th><td>'+html+'</td></tr>';
}

function show(d){
  if(!d.found){
    out.innerHTML='<div class="msg">'+esc(d.error||'not found')+'</div>';
    return;
  }
  var span='';
  if(d.earliest!=null){
    span = (d.earliest===d.latest) ? String(d.earliest)
         : d.earliest+' to '+d.latest;
    span += ' <span class="empty">('+esc(d.precision)+')</span>';
  }
  out.innerHTML='<table>'
    + row('Date (catalogue)', d.date, 'big')
    + row('Date (coded)', d.date_marc, 'mono')
    + rawRow('Years', span || '<span class="empty">unknown</span>')
    + row('ALMA', d.alma, 'mono')
    + row('Shelfmark', d.shelfmark)
    + row('Title', d.title)
    + row('Library', [d.library,d.city].filter(Boolean).join(', '))
    + (d.matched_on ? row('Matched on', d.matched_on) : '')
    + '</table>';
  // fill in the other identifier
  if(d.alma) ia.value=d.alma;
  if(d.shelfmark) is.value=d.shelfmark;
}

f.onsubmit=function(e){
  e.preventDefault();
  var a=ia.value.trim(), s=is.value.trim();
  if(!a && !s){ out.innerHTML=''; return; }
  out.innerHTML='<div class="msg">Looking up...</div>';
  var q='/dating/lookup?alma='+encodeURIComponent(a)
       +'&shelfmark='+encodeURIComponent(s);
  fetch(q).then(function(r){return r.json();}).then(show)
   .catch(function(err){
      out.innerHTML='<div class="msg">'+esc(String(err))+'</div>';});
};
</script>
</body>
</html>
"""

# ------------------------------------------------------------ end of block

# ----------------------------------------------- Vatican transcription texts
# A reader finds a manuscript by shelfmark, title or subject and takes its
# transcription away as one plain-text file.
#
# The manuscript list is data/vatican_core.tsv, written by vatican_lookup.py:
# 794 rows, small enough to hold in memory. The text itself is built on
# demand from the page JSON under VAT_DATA, read exactly as bnf_load.py reads
# it, so nothing is duplicated into a database.
#
# The two data endpoints are /vatican-list and /vatican-txt, with a hyphen
# and no slash, because nginx redirects anything under /vatican/ into
# /project/ for the old Vatican viewer.
#
# NOTE ON ACCESS: this route sits on the public side of Core. Whoever can
# open midrash-core.org can download any of these files unless nginx is told
# otherwise. See the deployment note in the reply that shipped this.
VAT_DATA = "/var/www/bnfplus/data"
VAT_TSV = os.path.join(_HERE, "data", "vatican_core.tsv")

try:
    from vatican_txt import page_text as _vat_page, read_tsv as _vat_read
except Exception:                                 # the file is optional
    _vat_page = _vat_read = None

# columns of vatican_core.tsv
_VC = {"folder": 0, "alma": 3, "pages": 5, "shelf": 6, "library": 7,
       "title": 8, "date": 9, "lang": 11, "genre": 12, "subject": 13,
       "extent": 14, "source": 15}

_VAT_ROWS = None


def vat_rows():
    """[{...}] for every Vatican folder, read once and kept."""
    global _VAT_ROWS
    if _VAT_ROWS is None:
        out = []
        if _vat_read:
            for folder, r in sorted(_vat_read(VAT_TSV).items()):
                g = lambda k: r[_VC[k]] if len(r) > _VC[k] else ""
                try:
                    npages = int(g("pages") or 0)
                except ValueError:
                    npages = 0
                out.append({"folder": folder, "alma": g("alma"),
                            "pages": npages, "shelf": g("shelf") or folder,
                            "library": g("library"), "title": g("title"),
                            "date": g("date"), "subject": g("subject"),
                            "genre": g("genre"), "source": g("source")})
        _VAT_ROWS = out
    return _VAT_ROWS


def vatican_list(q="", limit=400):
    """Manuscripts whose shelfmark, title, subject, ALMA or folder match q."""
    rows = vat_rows()
    q = (q or "").strip()
    if q:
        n = q.lower()
        rows = [r for r in rows if n in (
            r["shelf"] + " " + r["title"] + " " + r["subject"] + " " +
            r["genre"] + " " + r["alma"] + " " + r["folder"]).lower()]
    return {"total": len(rows), "corpus": len(vat_rows()),
            "rows": rows[:limit], "truncated": len(rows) > limit}


def vatican_text(folder, margins=True):
    """The whole transcription of one folder as text. Raises on a bad name."""
    if not re.match(r"^[A-Za-z0-9_.\-]+$", folder or "") or ".." in folder:
        raise ValueError("bad folder name")
    src = os.path.join(VAT_DATA, folder)
    if not os.path.isdir(src) or not _vat_page:
        raise ValueError("no such manuscript")
    names = sorted(n for n in os.listdir(src) if n.endswith(".json"))
    meta = next((r for r in vat_rows() if r["folder"] == folder), None)
    pages = []
    for n in names:
        try:
            pno, folio, txt = _vat_page(os.path.join(src, n), margins)
        except Exception:
            continue
        pages.append((folio or (("page %d" % pno) if pno >= 0 else n), txt))
    head = ["%s, %s" % (meta["shelf"] if meta else folder,
                        (meta["title"] if meta else "") or "(no catalogue title)"),
            (meta["library"] if meta else "Vatican Library"),
            "ALMA %s   folder %s   %d pages"
            % ((meta["alma"] if meta else "unknown"), folder, len(pages)),
            "",
            "Automatic transcription (Kraken HTR), produced in the ERC-Synergy",
            "MiDRASH project. It has not been corrected by hand and contains",
            "recognition errors throughout. Line and page order follow the",
            "scanning. " + ("Marginal text is marked [margin]." if margins
                            else "Marginal text is left out."),
            "=" * 70, "", ""]
    body = ["[%s]\n%s\n" % (label, txt) for label, txt in pages]
    return "\n".join(head) + "\n".join(body)


VATICAN_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MiDRASH Core - Vatican transcriptions</title>
<style>
  :root{--bg:#faf8f3;--panel:#f4f1e9;--panel-2:#eae5d8;--rule:#c9c2b4;
    --rule-soft:#ddd8cc;--ink:#1c1a17;--muted:#5b5449;--hl:#6a7a52;}
  *{box-sizing:border-box}
  body{font-family:Georgia,"Times New Roman",serif;background:var(--bg);
       color:var(--ink);margin:0;padding:28px 20px;line-height:1.55}
  .wrap{max-width:900px;margin:0 auto}
  h1{font-size:22px;font-weight:normal;margin:0 0 2px}
  .sub{color:var(--muted);font-size:13px;margin:0 0 22px}
  form{background:var(--panel);border:1px solid var(--rule);padding:16px;
       margin-bottom:8px;display:flex;gap:10px;align-items:flex-end}
  .grow{flex:1}
  label{display:block;font-size:12px;text-transform:uppercase;
        letter-spacing:.5px;color:var(--muted);margin-bottom:4px}
  input[type=text]{width:100%;padding:8px 10px;font-size:15px;
       font-family:inherit;border:1px solid var(--rule);background:#fff;
       color:var(--ink)}
  button{font-family:inherit;font-size:15px;padding:8px 20px;cursor:pointer;
         background:var(--hl);color:#fff;border:none;white-space:nowrap}
  button:hover{background:#5a6a46}
  .opts{font-size:12px;color:var(--muted);margin:0 0 18px}
  .count{font-size:13px;color:var(--muted);margin:14px 0 6px}
  table{border-collapse:collapse;width:100%}
  th{text-align:left;font-size:11px;text-transform:uppercase;
     letter-spacing:.5px;color:var(--muted);font-weight:bold;
     padding:6px 10px 6px 0;border-bottom:1px solid var(--rule)}
  td{padding:7px 10px 7px 0;border-bottom:1px solid var(--rule-soft);
     vertical-align:top;font-size:14px}
  td.num{text-align:right;color:var(--muted);white-space:nowrap}
  a.dl{color:var(--hl);text-decoration:none;white-space:nowrap}
  a.dl:hover{text-decoration:underline}
  .he{direction:rtl;unicode-bidi:plaintext;text-align:left}
  .empty{color:var(--muted);font-style:italic;padding:16px 0}
  details{margin-top:28px;font-size:13px;color:var(--muted)}
  summary{cursor:pointer;color:var(--hl)}
  details p{margin:10px 0;max-width:640px}
  code{font-family:"Courier New",monospace;background:var(--panel);
       padding:1px 5px;border:1px solid var(--rule-soft)}
  a.back{display:inline-block;margin-bottom:14px;font-size:13px;
         color:var(--hl);text-decoration:none}
  a.back:hover{text-decoration:underline}
</style>
</head>
<body>
<div class="wrap">

<a class="back" href="/">&larr; MiDRASH Core</a>
<h1>Vatican transcriptions</h1>
<p class="sub">MiDRASH Core &middot; automatic transcriptions of the Vatican
Library Hebrew manuscripts, one text file per manuscript</p>

<form id="f">
  <div class="grow">
    <label for="q">Search shelfmark, title or subject</label>
    <input type="text" id="q" dir="auto" autocomplete="off"
           placeholder="&#1494;&#1492;&#1512;   or   Vat. ebr. 226   or   Cabala">
  </div>
  <button type="submit">Search</button>
</form>
<p class="opts"><label style="display:inline;text-transform:none;
  letter-spacing:0;font-size:12px"><input type="checkbox" id="nm">
  leave marginal notes out of the download</label></p>

<div id="count" class="count"></div>
<div id="out"></div>

<details>
  <summary>What these files are</summary>
  <p>Each manuscript was transcribed automatically with Kraken. The text has
  <b>not</b> been corrected by hand and contains recognition errors on every
  page. Treat it as a finding aid, not as an edition.</p>
  <p>A downloaded file opens with the shelfmark, catalogue title and ALMA
  number, then the pages in scanning order, each under its folio label in
  square brackets. Marginal text follows the main block under
  <code>[margin]</code> unless you tick the box above.</p>
  <p>The catalogue details come from the National Library of Israel's Ktiv
  records. Where a manuscript is bound in parts, each part is a separate
  file (<code>pt.1</code>, <code>pt.2</code>).</p>
</details>

</div>
<script>
var q=document.getElementById('q'), out=document.getElementById('out'),
    cnt=document.getElementById('count'), nm=document.getElementById('nm');

function esc(s){return (s||'').replace(/[&<>"]/g,function(c){
  return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c];});}

function run(){
  fetch('/vatican-list?q='+encodeURIComponent(q.value))
   .then(function(r){return r.json();})
   .then(function(d){
     if(!d.rows || !d.rows.length){
       cnt.textContent='';
       out.innerHTML='<p class="empty">Nothing matches that.</p>';
       return;
     }
     cnt.textContent = d.total + ' of ' + d.corpus + ' manuscripts' +
       (d.truncated ? ', showing the first ' + d.rows.length : '');
     var h='<table><tr><th>Shelfmark</th><th>Title</th><th>Date</th>'+
           '<th style="text-align:right">Pages</th><th></th></tr>';
     for(var i=0;i<d.rows.length;i++){
       var r=d.rows[i];
       h+='<tr><td>'+esc(r.shelf)+'</td>'+
          '<td class="he">'+esc(r.title)+'</td>'+
          '<td class="he">'+esc(r.date)+'</td>'+
          '<td class="num">'+r.pages+'</td>'+
          '<td><a class="dl" href="/vatican-txt?folder='+
            encodeURIComponent(r.folder)+(nm.checked?'&margins=0':'')+
            '">download text</a></td></tr>';
     }
     out.innerHTML=h+'</table>';
   })
   .catch(function(){out.innerHTML='<p class="empty">Search failed.</p>';});
}
document.getElementById('f').addEventListener('submit',function(e){
  e.preventDefault(); run();});
nm.addEventListener('change',run);
run();
</script>
</body>
</html>
"""

PROJECT_PAGE = """<!doctype html><html lang=en><meta charset=utf-8>
<title>MiDRASH project — MiDRASH Core</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<meta name=robots content="noindex,nofollow">
<style>
 body{margin:0;background:#FBFAF6;color:#1C2430;
   font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Arial,sans-serif}
 header{padding:13px 22px;border-bottom:1px solid #D2CBB8;background:#fff;
   display:flex;align-items:baseline;gap:14px;flex-wrap:wrap}
 header h1{margin:0;font-family:Georgia,serif;font-size:19px;font-weight:600}
 header .tag{font-size:12.5px;color:#5A6473}
 header a.back{margin-left:auto;color:#26456B;text-decoration:none;font-size:13px}
 header a.back:hover{text-decoration:underline}
 main{max-width:860px;margin:0 auto;padding:26px 22px 50px}
 h2{font-family:Georgia,serif;font-size:15px;font-weight:600;margin:30px 0 4px}
 h2:first-of-type{margin-top:6px}
 p.note{margin:0 0 14px;font-size:13px;color:#5A6473}
 .grid{display:flex;flex-wrap:wrap;gap:10px;margin-bottom:6px}
 .tile{display:block;width:205px;padding:12px 14px;border:1px solid #D2CBB8;
   border-radius:9px;background:#fff;text-decoration:none;color:inherit}
 .tile:hover{background:#F3F0E7;border-color:#C2BAA4}
 .tile b{display:block;font-size:13.5px;font-weight:600;margin-bottom:2px}
 .tile span{font-size:12px;color:#5A6473;line-height:1.45}
 .tile.soon{background:#F4F3EF;border-style:dashed;border-color:#DCD7C8;
   color:#9AA0A8;cursor:default}
 .tile.soon b{color:#8A9099}
 .tile.soon span{color:#A6ACB4}
</style>
<header>
 <h1>MiDRASH project</h1>
 <span class="tag">internal area of MiDRASH Core</span>
 <a class="back" href="/">&lsaquo; Back to search</a>
</header>
<main>

<h2>Tools</h2>
<p class="note">Internal tools, not part of the public site.</p>
<div class="grid">
 <a class="tile" href="/project/vatican/" target="_blank" rel="noopener">
   <b>Vatican images</b><span>Page images of the Vatican manuscripts.</span></a>
 <a class="tile" href="/project/vatican-sefaria/" target="_blank" rel="noopener">
   <b>Vatican vs Sefaria</b><span>Compares the automatic transcriptions against Sefaria.</span></a>
 <a class="tile" href="https://avichailevy-sys.github.io/midrash-core/" target="_blank" rel="noopener">
   <b>Joins view</b><span>Genizah join crosswalk.</span></a>
 <div class="tile soon"><b>More tools</b>
   <span>Being collected from the team after the Dead Sea meeting.</span></div>
</div>

<h2>Datasets</h2>
<p class="note">What exists, where it is, and who to ask about it.</p>
<div class="grid">
 <div class="tile soon"><b>Dataset index</b>
   <span>Not built yet. Waiting on the list from the team.</span></div>
</div>

<h2>What is where on the HPC</h2>
<p class="note">A map of the transcriptions, images and exports held on the cluster.</p>
<div class="grid">
 <div class="tile soon"><b>HPC map</b>
   <span>Not built yet. Waiting on the list from the team.</span></div>
</div>

</main>
</html>
"""


class H(BaseHTTPRequestHandler):
    def _s(self, body, ctype="application/json", shared=0):
        b = body.encode("utf-8"); self.send_response(200)
        self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(b)))
        if shared:
            # The page markup is identical for everyone between deploys, so a
            # shared cache (Cloudflare) may hold it for a short while and absorb
            # a burst of visitors. Browsers still revalidate on every view, so a
            # deploy is never more than `shared` seconds from being visible.
            self.send_header("Cache-Control",
                             "no-cache, s-maxage=%d, stale-while-revalidate=60" % shared)
            self.end_headers(); self.wfile.write(b); return
        # Don't let browsers hold on to the pages or the search results. Both are
        # small and the images, which are the heavy part, are fetched separately
        # and still cached. Without this a deployed change can stay invisible for
        # hours behind a stale copy in someone's browser.
        self.send_header("Cache-Control", "no-cache, must-revalidate")
        self.end_headers(); self.wfile.write(b)
    def log_message(self,*a): pass
    def do_GET(self):
        u=urlparse(self.path); qs=parse_qs(u.query); g=lambda k,d="": qs.get(k,[d])[0]
        if u.path=="/": return self._s(PAGE,"text/html; charset=utf-8",shared=120)
        if u.path=="/stats":
            con=connect();c=con.cursor()
            d={"total":c.execute("SELECT COUNT(*) FROM manuscripts").fetchone()[0],
               "genizah":c.execute("SELECT COUNT(*) FROM manuscripts WHERE is_genizah=1").fetchone()[0],
               "images":c.execute("SELECT COUNT(*) FROM images").fetchone()[0],
               "joins":c.execute("SELECT COUNT(*) FROM joins").fetchone()[0]}
            con.close()
            # how many manuscripts have transcribed text, for the opening page.
            # tx_almas() is cached, so this costs nothing after the first call.
            try: d["text"]=len(tx_almas())
            except Exception: d["text"]=0
            return self._s(json.dumps(d))
        if u.path=="/search":
            return self._s(json.dumps(search(g("q"),g("gz"),g("joinonly")=="1",int(g("offset","0") or 0), g("ftitle"),g("fshelf"),g("flib"),g("fplace"), g("scope")), ensure_ascii=False))
        if u.path=="/ms":
            return self._s(json.dumps(detail(g("alma"), g("q")), ensure_ascii=False))
        if u.path=="/img":
            fl=(qs.get("fl",[""])[0] or "").strip()
            size=(qs.get("s",["600"])[0] or "600").strip()
            if not re.match(r"^FL\d+$", fl):
                self.send_response(400); self.end_headers(); return
            spec = "max" if size=="max" else "!%s,%s" % (size, size)
            src = "https://iiif.nli.org.il/IIIFv21/%s/full/%s/0/default.jpg" % (fl, spec)
            req = urllib.request.Request(src, headers={
                "Referer": "https://avichailevy-sys.github.io/",
                "User-Agent": "Mozilla/5.0 (MiDRASH Core image proxy)"})
            try:
                with urllib.request.urlopen(req, timeout=12) as r:
                    data = r.read()
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Cache-Control", "public, max-age=86400")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers(); self.wfile.write(data)
            except Exception:
                self.send_response(404); self.end_headers()
            return
        if u.path.startswith("/static/"):
            rel = u.path[len("/static/"):]
            if not re.match(r"^[A-Za-z0-9_\-/.]+$", rel) or ".." in rel:
                self.send_response(404); self.end_headers(); return
            full = os.path.normpath(os.path.join(STATIC_DIR, rel))
            if not full.startswith(STATIC_DIR + os.sep) or not os.path.isfile(full):
                self.send_response(404); self.end_headers(); return
            ctype = {".png": "image/png", ".jpg": "image/jpeg",
                     ".jpeg": "image/jpeg", ".svg": "image/svg+xml",
                     ".gif": "image/gif", ".ico": "image/x-icon",
                     ".webp": "image/webp"}.get(os.path.splitext(full)[1].lower(),
                                                "application/octet-stream")
            try:
                with open(full, "rb") as fh:
                    data = fh.read()
            except Exception:
                self.send_response(404); self.end_headers(); return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers(); self.wfile.write(data)
            return
        if u.path=="/example":
            try: return self._s(json.dumps(example_card(), ensure_ascii=False))
            except Exception: return self._s("{}")
        if u.path=="/hero":
            try: return self._s(json.dumps(hero_card(), ensure_ascii=False))
            except Exception: return self._s("{}")
        if u.path=="/project" or u.path=="/project/":
            return self._s(PROJECT_PAGE,"text/html; charset=utf-8")
        if u.path=="/vatican" or u.path=="/vatican/":
            return self._s(VATICAN_PAGE,"text/html; charset=utf-8")
        if u.path=="/vatican-list":
            try:
                return self._s(json.dumps(vatican_list(g("q")),
                                          ensure_ascii=False))
            except Exception as e:
                return self._s(json.dumps({"total":0,"corpus":0,"rows":[],
                                           "error":str(e)}, ensure_ascii=False))
        if u.path=="/vatican-txt":
            folder = g("folder")
            try:
                body = vatican_text(folder, g("margins","1") != "0")
            except Exception:
                self.send_response(404); self.end_headers(); return
            b = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type","text/plain; charset=utf-8")
            self.send_header("Content-Disposition",
                             'attachment; filename="%s.txt"'
                             % re.sub(r"[^A-Za-z0-9_.\-]", "_", folder))
            self.send_header("Content-Length",str(len(b)))
            self.end_headers(); self.wfile.write(b); return
        if u.path=="/dating":
            return self._s(DATING_PAGE,"text/html; charset=utf-8")
        if u.path=="/dating/lookup":
            try:
                return self._s(json.dumps(
                    dating_lookup(g("alma"), g("shelfmark")),
                    ensure_ascii=False))
            except Exception as e:
                return self._s(json.dumps({"found":False,"error":str(e)}))
        if u.path=="/rashi":
            return self._s(RASHI_PAGE,"text/html; charset=utf-8")
        if u.path=="/rashi/meta":
            try:
                return self._s(json.dumps(rashi_meta(), ensure_ascii=False))
            except Exception as e:
                return self._s(json.dumps({"error":str(e),"witnesses":[],"refs":[],
                                           "n_comments":0,"n_hand":0}))
        if u.path=="/rashi/search":
            try:
                return self._s(json.dumps(rashi_search(g("q")), ensure_ascii=False))
            except Exception as e:
                return self._s(json.dumps({"total":0,"rows":[],"error":str(e)},
                                          ensure_ascii=False))
        if u.path=="/rashi/clean":
            try:
                return self._s(json.dumps(rashi_all_hand(), ensure_ascii=False))
            except Exception as e:
                return self._s(json.dumps({"total":0,"rows":[],"error":str(e)},
                                          ensure_ascii=False))
        if u.path=="/notes":
            return self._s(NOTES_PAGE,"text/html; charset=utf-8")
        if u.path=="/notes/search":
            try:
                return self._s(json.dumps(notes_search(
                    g("q"), g("lib"), g("shelf"), int(g("offset","0") or 0)),
                    ensure_ascii=False))
            except Exception as e:
                return self._s(json.dumps({"total":0,"rows":[],"error":str(e)}))
        if u.path=="/notes/csv":
            try:
                body, n = notes_csv(g("q"), g("lib"), g("shelf"))
            except Exception as e:
                self.send_response(500); self.end_headers(); return
            b = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type","text/csv; charset=utf-8")
            self.send_header("Content-Disposition",
                             'attachment; filename="ktiv_notes_%d.csv"' % n)
            self.send_header("Content-Length",str(len(b)))
            self.end_headers(); self.wfile.write(b); return
        self._s("{}")

if __name__=="__main__":
    try: connect().execute("SELECT 1 FROM manuscripts LIMIT 1")
    except Exception as e:
        print(f"Can't open '{DB}': {e}"); sys.exit(1)
    migrate()
    url=f"http://localhost:{PORT}"
    print(f"MiDRASH Core search running at {url}   (Ctrl+C to stop)")
    try: webbrowser.open(url)
    except Exception: pass
    ThreadingHTTPServer(("127.0.0.1",PORT),H).serve_forever()
