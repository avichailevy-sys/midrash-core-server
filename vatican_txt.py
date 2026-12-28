#!/usr/bin/env python3
"""
vatican_txt.py — write one plain-text file per Vatican manuscript.

The transcriptions on this server are one JSON file per page, under
/var/www/bnfplus/data/<folder>/. This turns a folder into a single .txt a
reader can open, keeping the page boundaries and the folio labels so a
passage can be traced back to the image.

The JSON is read exactly as bnf_load.py reads it:
    d["l"]  list of lines; each line is a list where
            [4] is 1 for the main text block and anything else for a margin
            [5] is the line confidence
            [6] is the text
    d["p"]  page number (the canvas position in the scanning)
    d["f"]  folio label, when the file carries one

Read-only. Standard library only. Nothing is written outside --out.

Usage, on the server in /root/midrash_core:

    # one manuscript
    python3 vatican_txt.py MSS_Vat.ebr.226

    # several
    python3 vatican_txt.py MSS_Vat.ebr.226 MSS_Vat.ebr.206

    # every folder whose Core title contains a word, read from vatican_core.tsv
    python3 vatican_txt.py --title זהר

    # main text only, no marginal notes
    python3 vatican_txt.py MSS_Vat.ebr.226 --no-margins
"""
import argparse
import json
import os
import sys

DATA = "/var/www/bnfplus/data"
TSV = "data/vatican_core.tsv"
OUT = "data/txt"

# columns of vatican_core.tsv, as vatican_lookup.py writes them
C_FOLDER, C_ALMA, C_PAGES = 0, 3, 5
C_SHELF, C_LIB, C_TITLE, C_DATE = 6, 7, 8, 9

HEADER = """{shelf}, {title}
{library}
ALMA {alma}   folder {folder}   {npages} pages

Automatic transcription (Kraken HTR). It has not been corrected by hand and
contains recognition errors throughout. Line and page order follow the
scanning. {marg}
{rule}
"""


def read_tsv(path):
    """{folder: row} from vatican_core.tsv, or {} if it is not there."""
    rows = {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            next(fh, None)                      # header
            for line in fh:
                f = line.rstrip("\n").split("\t")
                if f and f[0]:
                    rows[f[0]] = f
    except OSError:
        pass
    return rows


def col(row, i):
    return row[i] if row and len(row) > i else ""


def page_text(path, margins=True):
    """(page_no, folio_label, text) for one page JSON. Text may be empty."""
    with open(path, "r", encoding="utf-8") as fh:
        d = json.load(fh)
    main, margin = [], []
    for a in d.get("l") or []:
        if not isinstance(a, list) or len(a) < 7:
            continue
        t = a[6]
        if not t:
            continue
        (main if a[4] == 1 else margin).append(t)
    out = "\n".join(main)
    if margins and margin:
        out += ("\n" if out else "") + "[margin]\n" + "\n".join(margin)
    p = d.get("p")
    return (p if isinstance(p, int) else -1), str(d.get("f") or ""), out


def one_folder(folder, rows, outdir, margins=True, quiet=False):
    src = os.path.join(DATA, folder)
    if not os.path.isdir(src):
        print("  no such folder: %s" % src, file=sys.stderr)
        return None
    names = sorted(n for n in os.listdir(src) if n.endswith(".json"))
    if not names:
        print("  no page files in %s" % src, file=sys.stderr)
        return None

    pages, blank, bad = [], 0, 0
    for n in names:
        try:
            pno, folio, txt = page_text(os.path.join(src, n), margins)
        except Exception as exc:                 # noqa: BLE001
            bad += 1
            if not quiet:
                print("  unreadable: %s (%s)" % (n, exc), file=sys.stderr)
            continue
        if not txt.strip():
            blank += 1
        pages.append((pno, folio, n, txt))

    row = rows.get(folder)
    body = [HEADER.format(
        shelf=col(row, C_SHELF) or folder,
        title=col(row, C_TITLE) or "(no catalogue title)",
        library=col(row, C_LIB) or "Vatican Library",
        alma=col(row, C_ALMA) or "unknown",
        folder=folder,
        npages=len(pages),
        marg=("Marginal text is marked [margin]."
              if margins else "Marginal text is left out."),
        rule="=" * 70)]


    for pno, folio, name, txt in pages:
        label = folio or (("page %d" % pno) if pno >= 0 else name)
        body.append("[%s]\n%s\n" % (label, txt))

    os.makedirs(outdir, exist_ok=True)
    dest = os.path.join(outdir, folder + ".txt")
    with open(dest, "w", encoding="utf-8") as fh:
        fh.write("\n".join(body))

    words = sum(len(t.split()) for _, _, _, t in pages)
    print("  %-26s %5d pages  %8d words  %d blank  %d unreadable  -> %s"
          % (folder, len(pages), words, blank, bad, dest))
    return dest


def main():
    global DATA
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folders", nargs="*", help="folder names, e.g. MSS_Vat.ebr.226")
    ap.add_argument("--title", help="instead: every folder whose Core title contains this")
    ap.add_argument("--subject", help="instead: every folder whose Core subject contains this")
    ap.add_argument("--data", default=DATA, help="where the page folders are")
    ap.add_argument("--tsv", default=TSV, help="vatican_core.tsv, for the headers")
    ap.add_argument("--out", default=OUT, help="where to write the .txt files")
    ap.add_argument("--no-margins", action="store_true", help="main text only")
    ap.add_argument("--list", action="store_true", help="show what would be written, write nothing")
    a = ap.parse_args()

    DATA = a.data
    rows = read_tsv(a.tsv)

    picked = list(a.folders)
    if a.title or a.subject:
        if not rows:
            print("need %s for --title/--subject; run vatican_lookup.py first"
                  % a.tsv, file=sys.stderr)
            return 1
        for folder, r in sorted(rows.items()):
            if a.title and a.title in col(r, C_TITLE):
                picked.append(folder)
            elif a.subject and a.subject in " ".join(r[13:15]):
                picked.append(folder)
    if not picked:
        ap.print_help()
        return 1

    seen, order = set(), []
    for f in picked:
        if f not in seen:
            seen.add(f); order.append(f)

    if a.list:
        for f in order:
            r = rows.get(f)
            print("%-26s %6s pages  %s" % (f, col(r, C_PAGES) or "?", col(r, C_TITLE)))
        print("\n%d folders" % len(order))
        return 0

    print("writing %d file(s) to %s/" % (len(order), a.out))
    ok = 0
    for f in order:
        if one_folder(f, rows, a.out, not a.no_margins):
            ok += 1
    print("done: %d of %d" % (ok, len(order)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
