#!/usr/bin/env python3
"""Download the partner and funder logos from midrash.eu into static/logos/.

Run it on the server, once:   python3 fetch_logos.py

The file names on midrash.eu do not match the institutions: three different
logos are all called BIU_Logo. The mapping below was taken from the rendered
page, not from the file names.
"""
import os
import sys
import urllib.request

BASE = "https://www.midrash.eu/wp-content/uploads/2025/10/"

LOGOS = [
    ("ERC_Logo-1.png",   "erc.png",     "Funded by the European Union / ERC"),
    ("EPHA_Logo-2.png",  "ephe.png",    "Ecole Pratique des Hautes Etudes, PSL"),
    ("TAU_Logo-3.png",   "tau.png",     "Tel Aviv University"),
    ("BIU_Logo-4-1.png", "biu.png",     "Bar-Ilan University"),
    ("BIU_Logo-5.png",   "haifa.png",   "University of Haifa"),
    ("BIU_Logo-6.png",   "nli.png",     "The National Library of Israel"),
    ("Logo-2.png",       "midrash.png", "MiDRASH"),
]

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "static", "logos")


def main():
    os.makedirs(OUT, exist_ok=True)
    failed = []
    for remote, local, label in LOGOS:
        dest = os.path.join(OUT, local)
        try:
            req = urllib.request.Request(
                BASE + remote,
                headers={"User-Agent": "Mozilla/5.0 (MiDRASH Core)"})
            with urllib.request.urlopen(req, timeout=30) as r:
                data = r.read()
            if not data.startswith(b"\x89PNG"):
                raise ValueError("not a PNG (%d bytes)" % len(data))
            with open(dest, "wb") as fh:
                fh.write(data)
            print("  ok   %-12s %7d bytes   %s" % (local, len(data), label))
        except Exception as e:
            failed.append(local)
            print("  FAIL %-12s %s" % (local, e))

    print()
    if failed:
        print("%d of %d failed: %s" % (len(failed), len(LOGOS), ", ".join(failed)))
        sys.exit(1)
    print("All %d logos are in %s" % (len(LOGOS), OUT))
    print("Now run: systemctl restart midrash")


if __name__ == "__main__":
    main()
