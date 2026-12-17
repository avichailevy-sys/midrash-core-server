#!/usr/bin/env python3
"""
Add a Hebrew full-text index to the database written by alto_extract.py.

The normalisation here must stay identical to rashi_norm() in core_search.py,
or a phrase typed in the search box will match one corpus and not the other.

The index is contentless (content=''), so the normalised text is indexed but
not stored a second time. Its rowid is pages.id.

Indexing is per page, not per line, so a phrase running across a line break
still matches. The matching line is located at display time.

Usage:
  python3 build_tx_fts.py --db transcriptions.db
  python3 build_tx_fts.py --db transcriptions.db --check "להנאתך ולטובתך"
"""

import argparse
import re
import sqlite3
import time
import unicodedata

# --- identical to core_search.py -------------------------------------------
_HEB_POINTS = re.compile("[֑-ׇ]")
_HEB_KEEP = re.compile("[^א-תA-Za-z0-9]+")
_HEB_FINALS = str.maketrans("ךםןףץ",
                            "כמנפצ")


def heb_norm(s):
    s = unicodedata.normalize("NFC", s or "")
    s = _HEB_POINTS.sub("", s)
    s = _HEB_KEEP.sub(" ", s)
    return " ".join(s.translate(_HEB_FINALS).split())
# ---------------------------------------------------------------------------


def build(db):
    con = sqlite3.connect(db)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("DROP TABLE IF EXISTS ftx")
    con.execute("CREATE VIRTUAL TABLE ftx USING fts5("
                "main_n, margin_n, content='', tokenize='unicode61')")
    total = con.execute("SELECT COUNT(*) FROM pages").fetchone()[0]
    print("pages to index: %d" % total, flush=True)

    t0 = time.time()
    read = con.cursor()
    write = con.cursor()
    batch = []
    n = 0
    for pid, main, margin in read.execute("SELECT id, main, margin FROM pages"):
        batch.append((pid, heb_norm(main), heb_norm(margin)))
        n += 1
        if len(batch) >= 5000:
            write.executemany(
                "INSERT INTO ftx(rowid, main_n, margin_n) VALUES (?,?,?)", batch)
            con.commit()
            batch = []
            el = time.time() - t0
            print("  %d/%d  %.0f pages/s" % (n, total, n / el if el else 0), flush=True)
    if batch:
        write.executemany(
            "INSERT INTO ftx(rowid, main_n, margin_n) VALUES (?,?,?)", batch)
    con.commit()

    print("optimising", flush=True)
    con.execute("INSERT INTO ftx(ftx) VALUES('optimize')")
    con.commit()
    con.close()
    print("indexed %d pages in %.1f min" % (n, (time.time() - t0) / 60))


def locate(norm_phrase, text):
    """Find a normalised phrase in a page's raw text.

    Returns (where, snippet) with the matching line, or the two adjacent lines
    joined when the phrase runs across a line break. (None, "") if not found.
    Used at display time only, for the handful of pages actually shown.
    """
    if not (norm_phrase and text):
        return None, ""
    lines = text.split("\n")
    norms = [heb_norm(ln) for ln in lines]
    for i, nl in enumerate(norms):
        if norm_phrase in nl:
            return "line %d of %d" % (i + 1, len(lines)), lines[i]
    for i in range(len(lines) - 1):
        joined = (norms[i] + " " + norms[i + 1]).strip()
        if norm_phrase in joined:
            return ("lines %d-%d of %d" % (i + 1, i + 2, len(lines)),
                    lines[i] + " / " + lines[i + 1])
    return None, ""


def check(db, phrase):
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    n = heb_norm(phrase)
    print("phrase     :", phrase)
    print("normalised :", n)
    rows = con.execute(
        "SELECT p.alma, p.ie, p.page, p.fl FROM ftx JOIN pages p ON p.id=ftx.rowid "
        "WHERE ftx MATCH ? LIMIT 10", ('"%s"' % n,)).fetchall()
    print("pages matched (first 10):")
    for r in rows:
        print("   ", r)
    hits = con.execute(
        "SELECT COUNT(DISTINCT p.alma) FROM ftx JOIN pages p ON p.id=ftx.rowid "
        "WHERE ftx MATCH ?", ('"%s"' % n,)).fetchone()[0]
    print("manuscripts matched:", hits)
    if rows:
        main, margin = con.execute(
            "SELECT main, margin FROM pages WHERE alma=? AND ie=? AND page=?",
            (rows[0][0], rows[0][1], rows[0][2])).fetchone()
        for label, body in (("main text", main), ("margin", margin)):
            where, snip = locate(n, body)
            if where:
                print("found in %s, %s:" % (label, where))
                print("   ", snip)
                break
        else:
            print("(matched the page but no line located)")
    con.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--check", default="", help="look a phrase up instead of building")
    args = ap.parse_args()
    if args.check:
        check(args.db, args.check)
    else:
        build(args.db)


if __name__ == "__main__":
    main()
