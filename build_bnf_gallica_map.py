#!/usr/bin/env python3
"""
build_bnf_gallica_map.py — write out the Ktiv-to-BnF page matching.

The BnF viewer stores one JSON file per page under /var/www/bnfplus/data,
in folders named <alma>_<ie>. Each file carries the NLI identifiers and the
Gallica image it was matched to:

    {"i":"IE58044885_P000011_FL58044899", "p":11, "f":"1r",
     "u":"https://gallica.bnf.fr/iiif/ark:/12148/btv1b105493763/f12",
     "w":2454, "h":3564, "l":[ ...the transcription... ]}

This pulls those fields out into one table, leaving the transcriptions behind,
so the matching can be handed to someone else.

Read-only. Standard library only.

Usage, on the server:
    python3 build_bnf_gallica_map.py
    python3 build_bnf_gallica_map.py --data /var/www/bnfplus/data --out data/bnf_gallica_pages.tsv
"""
import argparse
import gzip
import json
import os
import re
import shutil
import sys

HEAD = 3000          # the identifiers sit at the start of each file
PAT = {k: re.compile(r'"%s"\s*:\s*("(?:[^"\\]|\\.)*"|-?\d+)' % k)
       for k in ("i", "p", "f", "u", "w", "h")}
ARK = re.compile(r"ark:/\d+/([A-Za-z0-9]+)")
FOLIO = re.compile(r"/(f\d+)(?:$|[/?])")


def head_fields(path):
    """The six header fields, read from the first part of the file.
    Falls back to parsing the whole file if anything is missing."""
    with open(path, "rb") as fh:
        blob = fh.read(HEAD).decode("utf-8", "replace")
    out = {}
    for k, pat in PAT.items():
        m = pat.search(blob)
        if not m:
            with open(path, encoding="utf-8") as fh:
                d = json.load(fh)
            return {k: d.get(k) for k in PAT}
        v = m.group(1)
        out[k] = json.loads(v) if v.startswith('"') else int(v)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="/var/www/bnfplus/data")
    ap.add_argument("--out", default="data/bnf_gallica_pages.tsv")
    args = ap.parse_args()

    if not os.path.isdir(args.data):
        sys.exit("can't find %s" % args.data)

    folders = sorted(d for d in os.listdir(args.data)
                     if os.path.isdir(os.path.join(args.data, d)) and d[:2] == "99")
    print("manuscript folders: %d" % len(folders))

    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    cols = ["alma", "ie", "page_no", "fl", "folio_label",
            "gallica_ark", "gallica_view", "gallica_url", "width", "height"]

    n_rows = n_bad = 0
    arks = set()
    with open(args.out, "w", encoding="utf-8") as fh:
        fh.write("\t".join(cols) + "\n")
        for i, folder in enumerate(folders, 1):
            alma, _, ie_from_folder = folder.partition("_")
            d = os.path.join(args.data, folder)
            for name in sorted(os.listdir(d)):
                if not name.endswith(".json") or name == "pages.json":
                    continue
                try:
                    r = head_fields(os.path.join(d, name))
                except Exception:
                    n_bad += 1
                    continue
                ident = r.get("i") or name[:-5]
                parts = ident.split("_")
                ie = parts[0] if parts and parts[0].startswith("IE") else ie_from_folder
                fl = next((p for p in parts if p.startswith("FL")), "")
                url = r.get("u") or ""
                m = ARK.search(url)
                ark = m.group(1) if m else ""
                if ark:
                    arks.add(ark)
                mv = FOLIO.search(url)
                fh.write("\t".join(str(x) for x in [
                    alma, ie, r.get("p", ""), fl, r.get("f") or "",
                    ark, mv.group(1) if mv else "", url,
                    r.get("w", ""), r.get("h", "")]) + "\n")
                n_rows += 1
            if i % 50 == 0:
                print("  %d/%d folders, %s rows" % (i, len(folders), format(n_rows, ",")),
                      flush=True)

    gz = args.out + ".gz"
    with open(args.out, "rb") as a, gzip.open(gz, "wb", compresslevel=9) as b:
        shutil.copyfileobj(a, b)

    print("\npages written   : %s" % format(n_rows, ","))
    print("manuscripts     : %d" % len(folders))
    print("distinct arks   : %s" % format(len(arks), ","))
    if n_bad:
        print("unreadable files: %d" % n_bad)
    print("file            : %s  (%.1f MB)" % (args.out, os.path.getsize(args.out) / 1e6))
    print("compressed      : %s  (%.1f MB)  <- attach this one"
          % (gz, os.path.getsize(gz) / 1e6))


if __name__ == "__main__":
    main()
