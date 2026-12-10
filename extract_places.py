#!/usr/bin/env python3
"""
extract_places.py — pull the place a manuscript was written out of the Ktiv
MARC export, into a separate database file.

Why this exists
---------------
Core holds `city` and `country`, but those are where a manuscript is HELD
today: England 269,277 is the Cambridge Genizah, Russia 29,622 is Firkovich
in St Petersburg. Where a manuscript was WRITTEN was never ingested, so the
question "show me manuscripts written in Germany" could not be asked.

The export does carry it, in three fields:

    260 $a   place of production, with the old ISBD punctuation ("אשכנז :")
    264 $a   the newer form of the same, production when ind2 = 0
    751 $a   geographic name as an added entry, usually the controlled form

In a 200 MB sample of the export these appeared on 10,166, 1,359 and 4,658
records respectively, so roughly a quarter to a third of records say
something. The 008 country code is no use: 38,852 of 40,157 are "xx",
meaning unknown.

Nothing here writes to midrash_core.db. It writes places.db, which Core
reads alongside it, so this can run while the site is live.

Usage, on the server in /root/midrash_core:
    python3 extract_places.py all_nli_mss.xml.gz
    python3 extract_places.py all_nli_mss.xml.gz data/places.db
"""
import gzip
import os
import re
import sqlite3
import sys
import time
import unicodedata
import xml.etree.ElementTree as ET

SRC = sys.argv[1] if len(sys.argv) > 1 else "all_nli_mss.xml.gz"
OUT = sys.argv[2] if len(sys.argv) > 2 else "data/places.db"

WANT = {"260", "264", "751"}

# ISBD leftovers and cataloguers' brackets: "אשכנז :" -> "אשכנז",
# "[Germany?]" -> "Germany?" ; the uncertainty marker is kept, it is information
ISBD = re.compile(r"^\s+|[\s,;:./]+$")
SQUASH = re.compile(r"\s+")
PAIRS = (("[", "]"), ("(", ")"))


def clean(s):
    """Drop the cataloguer's punctuation without breaking the brackets.

    "[אשכנז] :" becomes "אשכנז", but "Jerusalem (Israel)" stays whole: the
    country in brackets is part of the name as the catalogue gives it. An
    earlier version stripped the closing bracket and left "Jerusalem (Israel".
    """
    s = SQUASH.sub(" ", (s or "").replace(" ", " ")).strip()
    prev = None
    while s and s != prev:
        prev = s
        s = ISBD.sub("", s)
        for a, b in PAIRS:
            # a wrapper counts only if it encloses the whole value
            if len(s) > 1 and s[0] == a and s[-1] == b and s.count(a) == s.count(b) == 1:
                s = s[1:-1].strip()
        for a, b in PAIRS:
            # an opening bracket the punctuation stripping left unclosed
            if s.count(a) == s.count(b) + 1 and s.rfind(a) > s.rfind(b):
                s = s + b
    return s


def norm(s):
    """Same normalisation core_search.py uses, so the two can be compared."""
    s = (s or "").lower()
    return "".join(ch for ch in s
                   if not (ch.isspace() or unicodedata.category(ch).startswith("P")))


def strip_ns(tag):
    return tag.rsplit("}", 1)[-1]


def opener(p):
    return gzip.open(p, "rb") if p.endswith(".gz") else open(p, "rb")


def main():
    if not os.path.exists(SRC):
        sys.exit("can't find %s" % SRC)
    d = os.path.dirname(OUT)
    if d:
        os.makedirs(d, exist_ok=True)
    if os.path.exists(OUT):
        os.remove(OUT)

    con = sqlite3.connect(OUT)
    c = con.cursor()
    c.executescript("""
    CREATE TABLE places(alma TEXT, tag TEXT, ind2 TEXT,
                        value TEXT, value_norm TEXT);
    """)
    c.execute("PRAGMA journal_mode=OFF")
    c.execute("PRAGMA synchronous=OFF")

    n_rec = n_pl = 0
    batch = []
    t0 = time.time()

    with opener(SRC) as fh:
        for _, el in ET.iterparse(fh, events=("end",)):
            if strip_ns(el.tag) != "record":
                continue
            n_rec += 1
            alma = ""
            found = []
            for child in el:
                t = strip_ns(child.tag)
                if t == "controlfield" and child.get("tag") == "001":
                    alma = (child.text or "").strip()
                elif t == "datafield" and child.get("tag") in WANT:
                    tag = child.get("tag")
                    ind2 = (child.get("ind2") or "").strip()
                    # 264 carries several things; ind2=0 is production, the rest
                    # is publication, distribution, manufacture or copyright
                    if tag == "264" and ind2 not in ("0", ""):
                        continue
                    for sf in child:
                        if strip_ns(sf.tag) == "subfield" and sf.get("code") == "a":
                            v = clean(sf.text)
                            # "s.l." and friends say only that nobody knew
                            if v and v.lower().rstrip(".") not in (
                                    "s.l", "sine loco", "חסר מקום", "מקום חסר", "unknown"):
                                found.append((tag, ind2, v))
            if alma:
                for tag, ind2, v in found:
                    batch.append((alma, tag, ind2, v, norm(v)))
                    n_pl += 1
            el.clear()

            if len(batch) >= 50000:
                c.executemany("INSERT INTO places VALUES (?,?,?,?,?)", batch)
                con.commit(); batch = []
                print("  %s records, %s places  (%.0fs)"
                      % (format(n_rec, ","), format(n_pl, ","), time.time() - t0),
                      flush=True)

    if batch:
        c.executemany("INSERT INTO places VALUES (?,?,?,?,?)", batch)
    con.commit()

    print("\nindexing", flush=True)
    c.executescript("""
    CREATE INDEX i_pl_alma ON places(alma);
    CREATE INDEX i_pl_norm ON places(value_norm);
    """)
    con.commit()

    q = lambda s: c.execute(s).fetchone()[0]
    print()
    print("records read      : %s" % format(n_rec, ","))
    print("place statements  : %s" % format(n_pl, ","))
    print("manuscripts with one: %s" % format(q("SELECT COUNT(DISTINCT alma) FROM places"), ","))
    print("file              : %s  (%.1f MB)" % (OUT, os.path.getsize(OUT) / 1e6))
    print()
    print("by field:")
    for r in c.execute("SELECT tag, COUNT(*) FROM places GROUP BY tag ORDER BY 2 DESC"):
        print("   %s  %s" % (r[0], format(r[1], ",")))
    print()
    print("commonest places:")
    for r in c.execute("SELECT value, COUNT(*) n FROM places GROUP BY value_norm "
                       "ORDER BY n DESC LIMIT 25"):
        print("   %6s  %s" % (format(r[1], ","), r[0][:60]))
    con.close()


if __name__ == "__main__":
    main()
