#!/usr/bin/env python3
"""
Load the BnFplus per-page JSON already on the server into the transcription
database, in the same shape alto_extract.py produces.

No transfer and no XML: /var/www/bnfplus/data holds one folder per scanning,
named <ALMA>_<IE>, with one small JSON per page:

  {"i":"IE..._P000011_FL...","p":11,"f":"1r","u":"<gallica iiif url>",
   "w":2454,"h":3564,
   "l":[[x,y,w,h,type,confidence,"text"], ...]}

type 1 is main text (the viewer reads it as `main: a[4] === 1`); anything
else is marginalia or stray. Index 5 is Kraken's confidence for the line,
which the ALTO files did not carry, so this is the one corpus where we can
tell good lines from bad.

Usage:
  python3 bnf_load.py --root /var/www/bnfplus/data --db /root/bnf.db
  python3 bnf_load.py --root /var/www/bnfplus/data --db /root/try.db --limit 500
"""

import argparse
import json
import os
import re
import sqlite3
import time

# Two ways a page is named, matching the two corpora in this folder:
#   BnF     <ALMA>_<IE>/IE..._P000011_FL....json
#   Vatican MSS_<shelfmark>/IM<ALMA>_00005_Vat.ebr.108_0005_fa_0001r.json
NAME_RE = re.compile(r"(IE\d+)_P(\d+)_(FL\d+)")
VAT_RE = re.compile(r"IM(\d{15,20})_(\d+)_")

DDL = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS pages(
  id        INTEGER PRIMARY KEY,
  alma      TEXT NOT NULL DEFAULT '',
  ie        TEXT NOT NULL DEFAULT '',
  page      INTEGER NOT NULL DEFAULT -1,
  fl        TEXT NOT NULL DEFAULT '',
  label     TEXT NOT NULL DEFAULT '',
  shelfmark TEXT NOT NULL DEFAULT '',
  corpus    TEXT NOT NULL DEFAULT '',
  url       TEXT NOT NULL DEFAULT '',
  conf      REAL NOT NULL DEFAULT 0,
  two_col   INTEGER NOT NULL DEFAULT 0,
  n_lines   INTEGER NOT NULL DEFAULT 0,
  n_words   INTEGER NOT NULL DEFAULT 0,
  main      TEXT NOT NULL DEFAULT '',
  margin    TEXT NOT NULL DEFAULT '',
  src       TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS pages_alma   ON pages(alma, ie, page);
CREATE INDEX IF NOT EXISTS pages_corpus ON pages(corpus);
CREATE TABLE IF NOT EXISTS errors(src TEXT PRIMARY KEY, error TEXT);
"""

INSERT = """INSERT OR REPLACE INTO pages
 (alma, ie, page, fl, label, shelfmark, corpus, url, conf, two_col,
  n_lines, n_words, main, margin, src)
 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""


def one_page(path, alma, ie_dir, corpus, shelf=""):
    with open(path, "r", encoding="utf-8") as fh:
        d = json.load(fh)

    fname = os.path.basename(path)
    ie, page, fl = ie_dir, -1, ""
    m = NAME_RE.search(fname)
    if m:
        ie = m.group(1) or ie_dir
        try:
            page = int(m.group(2))
        except ValueError:
            page = -1
        fl = m.group(3)
    else:
        m = VAT_RE.search(fname)
        if m:
            alma = alma or m.group(1)
            ie = ""
            try:
                page = int(m.group(2))
            except ValueError:
                page = -1
    if isinstance(d.get("p"), int):
        page = d["p"]

    main, margin, confs = [], [], []
    for a in d.get("l") or []:
        if not isinstance(a, list) or len(a) < 7:
            continue
        text = a[6]
        if not text:
            continue
        if a[4] == 1:
            main.append(text)
            try:
                confs.append(float(a[5]))
            except (TypeError, ValueError):
                pass
        else:
            margin.append(text)

    main_t = "\n".join(main)
    margin_t = "\n".join(margin)
    return (alma, ie, page, fl, str(d.get("f") or ""), shelf, corpus,
            str(d.get("u") or ""),
            round(sum(confs) / len(confs), 4) if confs else 0.0,
            0, len(main) + len(margin),
            len(main_t.split()) + len(margin_t.split()),
            main_t, margin_t, path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="/var/www/bnfplus/data")
    ap.add_argument("--db", required=True)
    ap.add_argument("--corpus", default="bnfplus", help="tag for the BnF rows")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    con = sqlite3.connect(args.db)
    con.executescript(DDL)
    done = set(r[0] for r in con.execute("SELECT src FROM pages"))
    if done:
        print("already loaded: %d" % len(done), flush=True)

    folders = []
    for e in os.scandir(args.root):
        if not e.is_dir():
            continue
        if e.name.startswith("MSS_"):                 # Vatican, by shelfmark
            folders.append((e.path, "", "", e.name[4:], "vatican_run04"))
        elif "_IE" in e.name:                         # BnF, <ALMA>_<IE>
            alma, _, ie = e.name.partition("_")
            folders.append((e.path, alma, ie, "", args.corpus))
    folders.sort()
    nv = sum(1 for f in folders if f[4] == "vatican_run04")
    print("folders: %d  (BnF %d, Vatican %d)"
          % (len(folders), len(folders) - nv, nv), flush=True)

    t0 = time.time()
    n = ok = bad = empty = 0
    batch = []
    stop = False
    for path, alma, ie, shelf, corpus in folders:
        if stop:
            break
        try:
            names = sorted(os.listdir(path))
        except OSError as exc:
            con.execute("INSERT OR REPLACE INTO errors VALUES (?,?)", (path, str(exc)))
            continue
        for name in names:
            if not name.endswith(".json"):
                continue
            fp = os.path.join(path, name)
            if fp in done:
                continue
            n += 1
            try:
                row = one_page(fp, alma, ie, corpus, shelf)
            except Exception as exc:  # noqa: BLE001
                bad += 1
                con.execute("INSERT OR REPLACE INTO errors VALUES (?,?)",
                            (fp, "%s: %s" % (type(exc).__name__, exc)))
                continue
            if not row[12] and not row[13]:
                empty += 1
            batch.append(row)
            ok += 1
            if len(batch) >= 2000:
                con.executemany(INSERT, batch); con.commit(); batch = []
                el = time.time() - t0
                print("  %d pages  %.0f/s  ok=%d empty=%d bad=%d"
                      % (n, n / el if el else 0, ok, empty, bad), flush=True)
            if args.limit and n >= args.limit:
                stop = True
                break
    if batch:
        con.executemany(INSERT, batch)
    con.commit()

    q = lambda s: con.execute(s).fetchone()
    pages, mss, ies, words = q("SELECT COUNT(*),COUNT(DISTINCT alma),"
                               "COUNT(DISTINCT ie),COALESCE(SUM(n_words),0) FROM pages")
    print("\ndone in %.1f min" % ((time.time() - t0) / 60))
    print("pages %d  manuscripts %d  scannings %d  words %d" % (pages, mss, ies, words))
    print("empty %d  failed %d" % (empty, bad))
    print("mean line confidence %.3f" %
          (q("SELECT AVG(conf) FROM pages WHERE conf>0")[0] or 0))
    con.close()


if __name__ == "__main__":
    main()
