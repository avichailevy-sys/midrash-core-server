#!/usr/bin/env python3
"""
backfill_extra.py — fill extra_json on records that never got it.

ingest_full_ktiv.py puts every MARC datafield it does not lift into a typed
column into an extra_json column, so Core already holds the whole catalogue
record. But it only writes extra_json on rows it CREATES. Rows that were
already in Core from the earlier ingests (build_core_db.py, add_genizah.py,
add_ktiv.py) were only topped up with the mapped fields, so their remaining
tags were never stored.

Measured on the live database, 20 Dec 2026:
    576,398 manuscripts, 167,475 with extra_json  (29%)

This reads the same Ktiv export again and fills extra_json where it is NULL.
It touches nothing else: no inserts, no changes to any other column, and a row
that already has extra_json is left exactly as it is.

ALWAYS back up first:
    cp midrash_core.db midrash_core.db.bak-preextra

Usage:
    python3 backfill_extra.py all_nli_mss.xml.gz --dry-run   # report only
    python3 backfill_extra.py all_nli_mss.xml.gz             # do it
"""
import sys, gzip, json, sqlite3, time
import xml.etree.ElementTree as ET

SRC = None
DRY = False
for a in sys.argv[1:]:
    if a == "--dry-run":
        DRY = True
    else:
        SRC = a
if not SRC:
    print(__doc__); sys.exit(1)

DB = "midrash_core.db"

# must stay identical to MAPPED in ingest_full_ktiv.py, or the rows filled here
# would carry a different set of tags from the rows filled there
MAPPED = {'001', '245', '260', '008', '041', '655', '300', '943', '340', '090',
          '561', '999', '952', '966', '942', '907', '005', '035',
          '958', '650', '700', '773', '710', '091', '093', '751'}


def strip_ns(tag):
    return tag.rsplit('}', 1)[-1]


def sub_map(df):
    d = {}
    for sf in df:
        if strip_ns(sf.tag) != 'subfield':
            continue
        d.setdefault(sf.get('code'), []).append((sf.text or '').strip())
    return d


def opener(p):
    return gzip.open(p, 'rb') if p.endswith('.gz') else open(p, 'rb')


con = sqlite3.connect(DB)
c = con.cursor()

cols = {r[1] for r in c.execute("PRAGMA table_info(manuscripts)")}
if "extra_json" not in cols:
    print("manuscripts has no extra_json column; nothing to do."); sys.exit(1)

need = set(r[0] for r in c.execute(
    "SELECT alma FROM manuscripts WHERE extra_json IS NULL"))
total_rows = c.execute("SELECT COUNT(*) FROM manuscripts").fetchone()[0]
print("%s manuscripts, %s without extra_json"
      % (format(total_rows, ","), format(len(need), ",")))
if not need:
    print("nothing to fill."); sys.exit(0)

t0 = time.time()
n = matched = filled = empty = 0
batch = []


def flush():
    global batch
    if batch and not DRY:
        c.executemany(
            "UPDATE manuscripts SET extra_json=? WHERE alma=? AND extra_json IS NULL",
            batch)
        con.commit()
    batch = []


with opener(SRC) as fh:
    for event, el in ET.iterparse(fh, events=('end',)):
        if strip_ns(el.tag) != 'record':
            continue
        n += 1

        alma = ''
        dfs = {}
        for child in el:
            t = strip_ns(child.tag)
            if t == 'controlfield' and child.get('tag') == '001':
                alma = (child.text or '').strip()
            elif t == 'datafield':
                dfs.setdefault(child.get('tag'), []).append(sub_map(child))

        if alma and alma in need:
            matched += 1
            extra = {t: ms for t, ms in dfs.items() if t not in MAPPED}
            if extra:
                batch.append((json.dumps(extra, ensure_ascii=False), alma))
                filled += 1
            else:
                empty += 1
            need.discard(alma)
            if len(batch) >= 2000:
                flush()

        el.clear()
        if n % 50000 == 0:
            print("  %s records read, %s matched, %s filled, %.1f min"
                  % (format(n, ","), format(matched, ","), format(filled, ","),
                     (time.time() - t0) / 60), flush=True)

flush()
con.close()

print()
print("records in the export      %s" % format(n, ","))
print("matched a row needing it   %s" % format(matched, ","))
print("filled                     %s" % format(filled, ","))
print("matched but no extra tags  %s" % format(empty, ","))
print("still without extra_json   %s  (not in this export)" % format(len(need), ","))
print("%.1f min%s" % ((time.time() - t0) / 60, "  (dry run, nothing written)" if DRY else ""))
