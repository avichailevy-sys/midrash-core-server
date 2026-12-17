#!/usr/bin/env python3
"""
Extract line text from Kraken ALTO v4 files into one compact SQLite database.

Reads a list of ALTO paths (one per line) and writes one row per page,
keyed by ALMA / IE / page number / FL, which are the same identifiers
MiDRASH Core already uses.

Takes <String CONTENT="..."> only. Ignores <Glyph>, which repeats every
character with its own coordinates and makes the files ~100x larger than
their text.

Keeps main text and marginalia in separate columns. Orders the right-hand
column before the left-hand one on two-column pages, as Hebrew is read.

Usage:
  python3 alto_extract.py --list 02-Kraken.xmllist --db transcriptions.db
  python3 alto_extract.py --list 02-Kraken.xmllist --db try.db --limit 200
  nohup python3 alto_extract.py --list 02-Kraken.xmllist --db transcriptions.db \
        --workers 8 > extract.log 2>&1 &

Safe to re-run: pages already in the database are skipped.
"""

import argparse
import os
import re
import sqlite3
import sys
import time
from multiprocessing import Pool

from lxml import etree

# Two file layouts so far.
#   Ktiv / NLI scans :  .../<ALMA>/<IE>/<IE>_P000106_FL35461220-reco.xml
#   Vatican          :  .../MSS_Vat.ebr.47/IM<ALMA>_00409_Vat.ebr.47_0409_fa_0203r-reco...xml
# The second carries no IE and no FL, but it does carry the folio label, which
# the first does not. Both carry the ALMA, which is what Core joins on.
IDS_RE = re.compile(r"(IE\d+)_P(\d+)_(FL\d+)")
ALMA_RE = re.compile(r"/(\d{15,20})/IE\d+")
VAT_RE = re.compile(r"IM(\d{15,20})_(\d+)_([^/]+)")
MARGINAL = ("Margin", "NotMain", "Marginal")


def ns_of(root):
    t = root.tag
    return t[: t.index("}") + 1] if t.startswith("{") else ""


def label_for(tagrefs, tags):
    if not tagrefs:
        return ""
    for ref in tagrefs.split():
        if ref in tags:
            return tags[ref]
    return ""


def ids_from(text):
    """Pull ALMA, IE, page, FL, folio label and shelfmark out of a path."""
    alma = ie = fl = label = shelf = ""
    page = -1
    m = IDS_RE.search(text)
    if m:
        ie, page_s, fl = m.group(1), m.group(2), m.group(3)
        try:
            page = int(page_s)
        except ValueError:
            page = -1
        m = ALMA_RE.search(text)
        if m:
            alma = m.group(1)
        return alma, ie, page, fl, label, shelf

    m = VAT_RE.search(text)
    if m:
        alma = m.group(1)
        try:
            page = int(m.group(2))
        except ValueError:
            page = -1
        rest = m.group(3)
        for suf in ("\u2014reco", ".jpg", ".xml"):   # same name, image or ALTO
            i = rest.find(suf)
            if i > 0:
                rest = rest[:i]
        # "Vat.ebr.47_0409_fa_0203r" -> folio label is the last piece
        if "_" in rest:
            label = rest.rsplit("_", 1)[-1]
        # the shelfmark is the folder, "MSS_Vat.ebr.47"
        parts = [x for x in text.split("/") if x]
        for x in reversed(parts[:-1]):
            if x.startswith("MSS_"):
                shelf = x[4:]
                break
    return alma, ie, page, fl, label, shelf


def parse_alto(path):
    """Return a dict for one page, or raise."""
    root = etree.parse(path).getroot()
    ns = ns_of(root)

    tags = {}
    for ot in root.iter(ns + "OtherTag"):
        tid, lab = ot.get("ID"), ot.get("LABEL")
        if tid and lab:
            tags[tid] = lab

    img = ""
    fn = root.find(".//" + ns + "fileName")
    if fn is not None and fn.text:
        img = fn.text.strip()

    blocks = []  # (block_label, [(line_label, text), ...])
    for tb in root.iter(ns + "TextBlock"):
        blab = label_for(tb.get("TAGREFS"), tags)
        lines = []
        for tl in tb.iter(ns + "TextLine"):
            llab = label_for(tl.get("TAGREFS"), tags)
            words = [s.get("CONTENT") for s in tl.iter(ns + "String")]
            words = [w for w in words if w]
            if words:
                lines.append((llab, " ".join(words)))
        if lines:
            blocks.append((blab, lines))

    labels = set(b[0] for b in blocks)
    two_col = ("MainRight" in labels) and ("MainLeft" in labels)
    if two_col:
        order = {"MainRight": 0, "MainLeft": 1}
        blocks = sorted(blocks, key=lambda b: order.get(b[0], 2))

    main, margin = [], []
    for blab, lines in blocks:
        side = margin if blab in MARGINAL else None
        for llab, text in lines:
            if side is not None or llab in MARGINAL:
                margin.append(text)
            else:
                main.append(text)

    main_t = "\n".join(main)
    margin_t = "\n".join(margin)

    alma, ie, page, fl, label, shelf = ids_from(img)
    a2, i2, p2, f2, l2, s2 = ids_from(path)
    alma = alma or a2
    ie = ie or i2
    fl = fl or f2
    label = label or l2
    shelf = shelf or s2
    if page < 0:
        page = p2

    return {
        "alma": alma,
        "ie": ie,
        "page": page,
        "fl": fl,
        "label": label,
        "shelfmark": shelf,
        "two_col": 1 if two_col else 0,
        "n_lines": len(main) + len(margin),
        "n_words": len(main_t.split()) + len(margin_t.split()),
        "main": main_t,
        "margin": margin_t,
        "img": img,
    }


def worker(path):
    try:
        row = parse_alto(path)
        row["src"] = path
        return row
    except Exception as exc:  # noqa: BLE001
        return {"src": path, "error": "%s: %s" % (type(exc).__name__, exc)}


DDL = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS pages(
  id       INTEGER PRIMARY KEY,
  alma     TEXT NOT NULL DEFAULT '',
  ie       TEXT NOT NULL DEFAULT '',
  page     INTEGER NOT NULL DEFAULT -1,
  fl       TEXT NOT NULL DEFAULT '',
  label    TEXT NOT NULL DEFAULT '',
  shelfmark TEXT NOT NULL DEFAULT '',
  corpus   TEXT NOT NULL DEFAULT '',
  two_col  INTEGER NOT NULL DEFAULT 0,
  n_lines  INTEGER NOT NULL DEFAULT 0,
  n_words  INTEGER NOT NULL DEFAULT 0,
  main     TEXT NOT NULL DEFAULT '',
  margin   TEXT NOT NULL DEFAULT '',
  src      TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS pages_alma ON pages(alma, ie, page);
CREATE INDEX IF NOT EXISTS pages_fl   ON pages(fl);
CREATE TABLE IF NOT EXISTS errors(
  src TEXT PRIMARY KEY, error TEXT
);
"""

INSERT = """INSERT OR REPLACE INTO pages
 (alma, ie, page, fl, label, shelfmark, corpus, two_col, n_lines, n_words,
  main, margin, src)
 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", required=True, help="file of ALTO paths, one per line")
    ap.add_argument("--db", required=True, help="output SQLite file")
    ap.add_argument("--base", default="", help="prefix for relative paths in the list")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--limit", type=int, default=0, help="stop after N files (for a trial run)")
    ap.add_argument("--corpus", default="", help="tag these rows, e.g. vatican_run04")
    args = ap.parse_args()

    base = args.base or os.path.dirname(os.path.abspath(args.list))

    paths = []
    with open(args.list, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            p = line.strip()
            if not p:
                continue
            if not os.path.isabs(p):
                p = os.path.join(base, p)
            paths.append(p)
    total_listed = len(paths)

    con = sqlite3.connect(args.db)
    con.executescript(DDL)
    done = set(r[0] for r in con.execute("SELECT src FROM pages"))
    if done:
        paths = [p for p in paths if p not in done]
        print("already in database: %d" % len(done), flush=True)

    if args.limit:
        paths = paths[: args.limit]

    print("listed %d, to do %d, workers %d" % (total_listed, len(paths), args.workers),
          flush=True)
    if not paths:
        con.close()
        return

    t0 = time.time()
    ok = bad = empty = 0
    batch = []
    with Pool(args.workers) as pool:
        for i, row in enumerate(pool.imap_unordered(worker, paths, chunksize=32), 1):
            if "error" in row:
                bad += 1
                con.execute("INSERT OR REPLACE INTO errors VALUES (?,?)",
                            (row["src"], row["error"]))
            else:
                if not row["main"] and not row["margin"]:
                    empty += 1
                batch.append((row["alma"], row["ie"], row["page"], row["fl"],
                              row["label"], row["shelfmark"], args.corpus,
                              row["two_col"], row["n_lines"], row["n_words"],
                              row["main"], row["margin"], row["src"]))
                ok += 1
            if len(batch) >= 2000:
                con.executemany(INSERT, batch)
                con.commit()
                batch = []
            if i % 5000 == 0:
                el = time.time() - t0
                rate = i / el if el else 0
                left = (len(paths) - i) / rate if rate else 0
                print("%d/%d  %.0f files/s  %.0f min left  ok=%d empty=%d bad=%d"
                      % (i, len(paths), rate, left / 60, ok, empty, bad), flush=True)

    if batch:
        con.executemany(INSERT, batch)
    con.commit()

    n_pages, n_alma, n_ie, n_words = con.execute(
        "SELECT COUNT(*), COUNT(DISTINCT alma), COUNT(DISTINCT ie), "
        "COALESCE(SUM(n_words),0) FROM pages").fetchone()
    con.execute("CREATE INDEX IF NOT EXISTS pages_corpus ON pages(corpus)")
    print("\ndone in %.1f min" % ((time.time() - t0) / 60))
    print("pages %d  manuscripts %d  scannings %d  words %d"
          % (n_pages, n_alma, n_ie, n_words))
    print("empty pages %d  failed files %d" % (empty, bad))
    con.close()


if __name__ == "__main__":
    main()
