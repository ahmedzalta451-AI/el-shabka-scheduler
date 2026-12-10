# -*- coding: utf-8 -*-
"""Refuse a feature table that lost rows for a league.

The build downloads a season of CSVs from football-data.co.uk and will happily assemble a table
out of whatever arrived. A league whose file came back short, or did not come back at all, is a
smaller table that passes every freshness assert and then quietly trains the model on less
football than the day before. So the row count per league is compared with the previous build:
more than a 2% drop in any league is a failed run, not a successful one.

Usage: python ft_guard.py --prev OLD.csv --new NEW.csv [--max-drop 0.02]
A missing previous file is not a failure: the first run has nothing to compare against.
"""
import argparse
import csv
import sys
from collections import Counter


def counts(path):
    with open(path, encoding="utf-8", newline="") as f:
        return Counter(row.get("league") or "?" for row in csv.DictReader(f))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prev", required=True)
    ap.add_argument("--new", required=True)
    ap.add_argument("--max-drop", type=float, default=0.02)
    a = ap.parse_args()

    new = counts(a.new)
    try:
        old = counts(a.prev)
    except (OSError, csv.Error):
        print("ft_guard: no previous build to compare, %d leagues, %d rows"
              % (len(new), sum(new.values())))
        return 0

    bad = []
    for league, was in sorted(old.items()):
        now = new.get(league, 0)
        if was and now < was * (1 - a.max_drop):
            bad.append("%s %d->%d (%.1f%%)" % (league, was, now, 100.0 * (now - was) / was))
    total_was, total_now = sum(old.values()), sum(new.values())
    if bad:
        print("ft_guard: FAILED, %d league(s) lost more than %.0f%%: %s | total %d->%d"
              % (len(bad), 100 * a.max_drop, "; ".join(bad), total_was, total_now))
        return 1
    print("ft_guard: ok, %d leagues, total %d->%d" % (len(new), total_was, total_now))
    return 0


if __name__ == "__main__":
    sys.exit(main())
