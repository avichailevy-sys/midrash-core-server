#!/usr/bin/env python3
"""
Build a trigram full-text index over the catalogue, so a word search stops
scanning all 576,398 records.

Today every search runs twelve LIKE '%term%' conditions over the whole
manuscripts table, twice (once to count, once to fetch), which costs about a
second. This builds one FTS5 index over the same columns.

Trigram, not the usual word tokenizer, on purpose: trigram matches substrings
the way LIKE does. A word index would match "ירושלים" but not "בירושלים",
and Hebrew attaches its prepositions to the front of the word, so that would
have been a real loss. The cost is a larger index.

Queries shorter than 3 characters cannot use a trigram index; the app keeps
the old LIKE path for those.

Safe to run on the live database: it only adds a table, and the app ignores
it until the matching code is deployed.

Usage:
  python3 build_cat_fts.py --db midrash_core.db
  python3 build_cat_fts.py --db midrash_core.db --check italy
"""

import argparse
import os
import sqlite3
import time

# One indexed column per thing the interface can filter by, so the column
# filter boxes (title, shelfmark, library, place) become index lookups too,
# not just the main search box.
GROUPS = [
    ("title",   ["title", "title_norm"]),
    ("shelf",   ["shelfmark", "shelfmark_norm", "call_no"]),
    ("library", ["library"]),
    ("place",   ["city", "country"]),
    ("other",   ["genre", "script", "persons", "provenance", "subject",
                 "material_notes"]),
]


def build(db):
    con = sqlite3.connect(db)
    print("sqlite", sqlite3.sqlite_version)
    if tuple(int(x) for x in sqlite3.sqlite_version.split(".")[:2]) < (3, 34):
        print("this sqlite is too old for the trigram tokenizer (needs 3.34)")
        return

    have = [r[1] for r in con.execute("PRAGMA table_info(manuscripts)")]
    groups, exprs = [], []
    for name, cols in GROUPS:
        use = [c for c in cols if c in have]
        skip = [c for c in cols if c not in have]
        if skip:
            print("not in this table, skipping:", skip)
        if not use:
            continue
        groups.append(name)
        exprs.append(" || char(10) || ".join("COALESCE(%s,'')" % c for c in use))
        print("  %-8s <- %s" % (name, ", ".join(use)))

    before = os.path.getsize(db)
    con.execute("DROP TABLE IF EXISTS cat_fts")
    con.execute("CREATE VIRTUAL TABLE cat_fts USING fts5(%s, content='', "
                "tokenize='trigram')" % ", ".join(groups))

    total = con.execute("SELECT COUNT(*) FROM manuscripts").fetchone()[0]
    print("records:", total, flush=True)
    ins = "INSERT INTO cat_fts(rowid, %s) VALUES (%s)" % (
        ", ".join(groups), ",".join("?" * (len(groups) + 1)))

    t0 = time.time()
    read, write = con.cursor(), con.cursor()
    batch, n = [], 0
    for row in read.execute("SELECT rowid, %s FROM manuscripts" % ", ".join(exprs)):
        batch.append(row)
        n += 1
        if len(batch) >= 20000:
            write.executemany(ins, batch)
            con.commit(); batch = []
            el = time.time() - t0
            print("  %d/%d  %.0f/s" % (n, total, n / el if el else 0), flush=True)
    if batch:
        write.executemany(ins, batch)
    con.commit()

    print("optimising", flush=True)
    con.execute("INSERT INTO cat_fts(cat_fts) VALUES('optimize')")
    con.commit()
    con.close()
    after = os.path.getsize(db)
    print("\nindexed %d records in %.1f min" % (n, (time.time() - t0) / 60))
    print("database grew %.0f MB, now %.0f MB"
          % ((after - before) / 1e6, after / 1e6))


def check(db, term):
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    q = '"%s"' % term.replace('"', '""')
    t = time.time()
    n = con.execute("SELECT COUNT(*) FROM cat_fts WHERE cat_fts MATCH ?", (q,)).fetchone()[0]
    fts = time.time() - t
    like = "%" + term + "%"
    t = time.time()
    m = con.execute(
        "SELECT COUNT(*) FROM manuscripts WHERE title LIKE ? OR library LIKE ? "
        "OR city LIKE ? OR country LIKE ? OR genre LIKE ? OR script LIKE ? "
        "OR persons LIKE ? OR provenance LIKE ? OR subject LIKE ? "
        "OR material_notes LIKE ?", [like] * 10).fetchone()[0]
    old = time.time() - t
    print("%-18s  index %6d in %.3fs   scan %6d in %.3fs   %.0fx faster"
          % (term, n, fts, m, old, (old / fts) if fts else 0))
    con.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="midrash_core.db")
    ap.add_argument("--check", default="")
    a = ap.parse_args()
    check(a.db, a.check) if a.check else build(a.db)


if __name__ == "__main__":
    main()
