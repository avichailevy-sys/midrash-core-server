#!/usr/bin/env python3
"""Measure how much traffic Core can take.

Run it on the server:   python3 loadtest.py

It hits the app directly on 127.0.0.1:8000, so it measures the application
itself, with nginx and Cloudflare out of the way. That is deliberate: those two
can only ever make things faster, so whatever this reports is the floor.

It is read-only. Nothing is written and no state changes.
"""
import http.client
import statistics
import sys
import threading
import time

HOST, PORT = "127.0.0.1", 8000

# A spread of the things people actually do, cheapest first. The broad
# single-word searches are the expensive ones, which is the point.
REQUESTS = [
    ("the front page", "/"),
    ("a specific shelfmark", "/search?q=Ms.%20BR%2087"),
    ("an ALMA number", "/search?q=990001978600205171"),
    ("a broad word", "/search?q=italy"),
    ("a script in English", "/search?q=Ashkenazi%20square"),
    ("one record", "/ms?alma=990001978600205171"),
]


def hit(path):
    t0 = time.perf_counter()
    try:
        c = http.client.HTTPConnection(HOST, PORT, timeout=30)
        c.request("GET", path)
        r = c.getresponse()
        r.read()
        c.close()
        return time.perf_counter() - t0, r.status
    except Exception:
        return time.perf_counter() - t0, 0


def measure_one(label, path):
    ms, st = hit(path)
    print("   %-24s %6.0f ms   HTTP %s" % (label, ms * 1000, st))
    return ms


def run_concurrent(path, workers, per_worker):
    times, bad = [], 0
    lock = threading.Lock()

    def work():
        nonlocal bad
        local = []
        for _ in range(per_worker):
            dt, st = hit(path)
            local.append(dt)
            if st != 200:
                with lock:
                    bad += 1
        with lock:
            times.extend(local)

    threads = [threading.Thread(target=work) for _ in range(workers)]
    t0 = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall = time.perf_counter() - t0
    return times, bad, wall


def report(label, times, bad, wall):
    times.sort()
    n = len(times)
    p50 = statistics.median(times) * 1000
    p95 = times[int(n * 0.95)] * 1000
    worst = times[-1] * 1000
    print("   %-14s %5.1f req/sec   median %5.0f ms   95th %6.0f ms   "
          "worst %6.0f ms   failures %d"
          % (label, n / wall, p50, p95, worst, bad))


def main():
    print()
    print("One request at a time, nothing else running:")
    for label, path in REQUESTS:
        measure_one(label, path)

    print()
    print("Now many people at once, on the front page:")
    for workers in (5, 20, 50):
        times, bad, wall = run_concurrent("/", workers, 10)
        report("%d at once" % workers, times, bad, wall)

    print()
    print("And many people at once, all searching:")
    for workers in (5, 20, 50):
        times, bad, wall = run_concurrent("/search?q=italy", workers, 5)
        report("%d at once" % workers, times, bad, wall)

    print()
    print("Reading: 'median' is the typical wait. '95th' is the slow end, what")
    print("one visitor in twenty sees. Anything under about 1000 ms is fine.")
    print("Failures should be 0. If they are not, the server ran out of room.")
    print()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(1)
