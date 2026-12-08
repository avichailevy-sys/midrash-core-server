#!/usr/bin/env python3
"""
load_rashi.py — load the Lekh Lekha synopsis spreadsheet into a database for Core.

Input is synopsis_lech_lecha_v7.xlsx: one row per Rashi comment, with four
reference texts (Leipzig, AlHaTorah, the RP"H print, the Rome print) and four
manuscript witnesses, each with its text, where the text came from (hand
corrected or automatic), the anchor in the biblical verse, the page and column,
and the comment's running number inside that manuscript.

Writes rashi.db with:
    witnesses  one row per manuscript: key, label, IE, ALMA
    comments   one row per comment: the verse and the four reference texts
    cells      one row per manuscript per comment
    ftx        a full-text index over everything searchable

The index holds a normalised form of each text: Hebrew letters only, no
punctuation, final letters folded to their ordinary form. Queries are
normalised the same way, so a search is not defeated by an apostrophe in
אמ' or by ך at the end of a word.

Nothing here touches midrash_core.db.

Usage:
    python3 load_rashi.py synopsis_lech_lecha_v7.xlsx
    python3 load_rashi.py synopsis_lech_lecha_v7.xlsx --out rashi.db
"""
import argparse
import os
import re
import sqlite3
import sys
import unicodedata

try:
    import openpyxl
except ImportError:
    sys.exit("needs openpyxl:  pip3 install --break-system-packages openpyxl")

HEB = "א-ת"
POINTS = re.compile(r"[֑-ׇ]")           # vowels and cantillation
KEEP = re.compile(r"[^%sA-Za-z0-9]+" % HEB)
FINALS = str.maketrans("ךםןףץ",
                       "כמנפצ")

# short keys so the page and the URLs stay readable
KEYS = {"וינה": "vienna", "פריס": "paris", "ב״ל": "bl", "פרמה": "parma"}


def norm(s):
    """Hebrew letters only, finals folded, for matching."""
    s = unicodedata.normalize("NFC", s or "")
    s = POINTS.sub("", s)
    s = KEEP.sub(" ", s)
    return " ".join(s.translate(FINALS).split())


def key_for(label):
    for frag, k in KEYS.items():
        if frag in label:
            return k
    return re.sub(r"[^a-z0-9]+", "", label.lower())[:12] or "ms"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("xlsx")
    ap.add_argument("--out", default="rashi.db")
    ap.add_argument("--sheet", default=None, help="defaults to the first sheet")
    args = ap.parse_args()

    wb = openpyxl.load_workbook(args.xlsx, read_only=True, data_only=True)
    ws = wb[args.sheet] if args.sheet else wb[wb.sheetnames[0]]
    rows = list(ws.iter_rows(values_only=True))
    if len(rows) < 3:
        sys.exit("the sheet has no data rows")
    hdr, sub, data = rows[0], rows[1], rows[2:]

    def cell(v):
        return "" if v is None else str(v).strip()

    # ---- find the manuscript blocks by their "source" column -------------
    # each block is: dh | text | source | anchor | page/col | order
    blocks = []
    for i, h in enumerate(hdr):
        if h and "מקור" in str(h):
            label = str(h).split("—")[0].strip()
            ie = alma = ""
            m = re.search(r"(IE\d+)", cell(sub[i - 1]))
            if m:
                ie = m.group(1)
            m = re.search(r"(99\d{16})", cell(sub[i - 1]))
            if m:
                alma = m.group(1)
            blocks.append({"label": label, "key": key_for(label), "ie": ie,
                           "alma": alma, "dh": i - 2, "text": i - 1, "src": i,
                           "anchor": i + 1, "page": i + 2, "seq": i + 3})
    if not blocks:
        sys.exit("no manuscript columns found (looked for a header with מקור)")

    # ---- the reference texts are the (dh, text) pairs before the first block
    first = blocks[0]["dh"]
    refs = []
    j = 1
    while j + 1 < first:
        refs.append({"label": cell(hdr[j + 1]) or cell(hdr[j]),
                     "key": "ref%d" % (len(refs) + 1),
                     "dh": j, "text": j + 1})
        j += 2
    # readable keys for the ones we know
    for r in refs:
        for frag, k in (("לייפציג", "leipzig"), ("התורה", "alhatorah"),
                        ("רפ״ה", "rph"), ("רומא", "rome")):
            if frag in r["label"]:
                r["key"] = k

    print("manuscripts: " + ", ".join("%s (%s)" % (b["label"], b["key"]) for b in blocks))
    print("references : " + ", ".join("%s (%s)" % (r["label"], r["key"]) for r in refs))
    print("comments   : %d" % len(data))

    if os.path.exists(args.out):
        os.remove(args.out)
    con = sqlite3.connect(args.out)
    c = con.cursor()
    c.executescript("""
    CREATE TABLE witnesses (key TEXT PRIMARY KEY, label TEXT, ie TEXT, alma TEXT, pos INTEGER);
    CREATE TABLE refs      (key TEXT PRIMARY KEY, label TEXT, pos INTEGER);
    CREATE TABLE comments  (row_no INTEGER PRIMARY KEY, verse TEXT);
    CREATE TABLE ref_cells (row_no INTEGER, ref_key TEXT, dh TEXT, text TEXT);
    CREATE TABLE cells     (row_no INTEGER, wit_key TEXT, dh TEXT, text TEXT,
                            src TEXT, by_hand INTEGER, anchor TEXT, page TEXT, seq TEXT);
    CREATE INDEX i_ref  ON ref_cells(row_no);
    CREATE INDEX i_cell ON cells(row_no);
    CREATE VIRTUAL TABLE ftx USING fts5(
        norm, row_no UNINDEXED, kind UNINDEXED, src_key UNINDEXED,
        label UNINDEXED, text UNINDEXED, by_hand UNINDEXED);
    """)

    c.executemany("INSERT INTO witnesses VALUES (?,?,?,?,?)",
                  [(b["key"], b["label"], b["ie"], b["alma"], n)
                   for n, b in enumerate(blocks)])
    c.executemany("INSERT INTO refs VALUES (?,?,?)",
                  [(r["key"], r["label"], n) for n, r in enumerate(refs)])

    n_ref = n_cell = n_hand = 0
    for row_no, r in enumerate(data, 1):
        verse = cell(r[0])
        if not verse and not any(cell(x) for x in r):
            continue
        c.execute("INSERT INTO comments VALUES (?,?)", (row_no, verse))

        for ref in refs:
            dh, text = cell(r[ref["dh"]]), cell(r[ref["text"]])
            if not (dh or text):
                continue
            c.execute("INSERT INTO ref_cells VALUES (?,?,?,?)",
                      (row_no, ref["key"], dh, text))
            n_ref += 1
            body = (dh + " " + text).strip()
            c.execute("INSERT INTO ftx VALUES (?,?,?,?,?,?,?)",
                      (norm(body), row_no, "ref", ref["key"], ref["label"], text, 1))

        for b in blocks:
            dh, text = cell(r[b["dh"]]), cell(r[b["text"]])
            src = cell(r[b["src"]])
            if not (dh or text or src):
                continue
            hand = 1 if "ביד" in src else 0
            n_hand += hand
            c.execute("INSERT INTO cells VALUES (?,?,?,?,?,?,?,?,?)",
                      (row_no, b["key"], dh, text, src, hand,
                       cell(r[b["anchor"]]), cell(r[b["page"]]), cell(r[b["seq"]])))
            n_cell += 1
            body = (dh + " " + text).strip()
            c.execute("INSERT INTO ftx VALUES (?,?,?,?,?,?,?)",
                      (norm(body), row_no, "ms", b["key"], b["label"], text, hand))

    con.commit()

    q = lambda s: c.execute(s).fetchone()[0]
    print()
    print("written: %s  (%.1f MB)" % (args.out, os.path.getsize(args.out) / 1e6))
    print("  comments        : %s" % format(q("SELECT COUNT(*) FROM comments"), ","))
    print("  reference cells : %s" % format(n_ref, ","))
    print("  manuscript cells: %s  (%s hand corrected)"
          % (format(n_cell, ","), format(n_hand, ",")))
    print("  search entries  : %s" % format(q("SELECT COUNT(*) FROM ftx"), ","))
    print()
    print("  hand corrected by manuscript:")
    for r in c.execute("""SELECT w.label, SUM(c.by_hand), COUNT(*) FROM cells c
                          JOIN witnesses w ON w.key=c.wit_key
                          GROUP BY c.wit_key ORDER BY MIN(w.pos)"""):
        print("    %-22s %3d of %3d" % (r[0], r[1], r[2]))
    allfour = q("""SELECT COUNT(*) FROM (SELECT row_no FROM cells
                   GROUP BY row_no HAVING SUM(by_hand)=COUNT(*) AND COUNT(*)=%d)"""
                % len(blocks))
    print("  comments where every manuscript is hand corrected: %d" % allfour)
    con.close()


if __name__ == "__main__":
    main()
