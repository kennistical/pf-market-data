#!/usr/bin/env python3
"""Fetch MAS end-of-period daily exchange rates (USD/SGD and MYR/SGD per 100 MYR)
and write them to data/history/fx_history.csv, newest first, in the same layout as
USDMYRvSGD.csv (Date like 27-Nov-26, USDSGD, MYRSGD).

Source:   MAS API, exchange_rates_end_of_period_daily
Output:   data/history/fx_history.csv (rewritten each run, rows from KEEP_FROM onward)
Schedule: weekdays 10:30 UTC (about 6:30 PM SGT), see .github/workflows/fx_history.yml
The API key is read from the MAS_API_KEY environment variable and is never printed.
"""
import csv
import os
import sys
import time
from datetime import date, datetime, timedelta

import requests

BASE_URL = os.environ.get(
    "MAS_BASE_URL",
    "https://eservices.mas.gov.sg/apimg-gw/server/monthly_statistical_bulletin_non610ora/"
    "exchange_rates_end_of_period_daily/views/exchange_rates_end_of_period_daily",
)
OUT_FILE = os.environ.get("OUT_FILE", "data/history/fx_history.csv")
KEEP_FROM = date(2026, 1, 1)   # earliest date kept in the output file
START_HINT = 3400              # row number to start looking from (rows are oldest first)
STEP_BACK = 500                # how far to step back if the hint is too recent
PAGE = 200                     # rows requested per call
STALE_DAYS = 10                # fail if the newest row is older than this


def get_page(session, key, start, count):
    """Return (rows, has_next) for one page. Retries a few times, never prints the key.
    has_next is None when the response has no 'links' section."""
    last_err = None
    for attempt in range(1, 4):
        try:
            r = session.get(
                BASE_URL,
                params={"$start_index": start, "$count": count},
                headers={"KeyId": key, "Accept": "application/json"},
                timeout=90,
            )
            if r.status_code in (401, 403):
                sys.exit(f"MAS rejected the key (HTTP {r.status_code}). "
                         "Check the MAS_API_KEY secret and the key's expiry date.")
            r.raise_for_status()
            body = r.json()
            rows = body.get("elements", []) or []
            links = body.get("links")
            has_next = None if links is None else any(l.get("rel") == "next" for l in links)
            return rows, has_next
        except (requests.RequestException, ValueError) as e:
            last_err = type(e).__name__
            time.sleep(5 * attempt)
    sys.exit(f"MAS request failed after 3 attempts ({last_err}).")


def parse_day(text):
    return datetime.strptime(text, "%Y-%m-%d").date()


def fmt_day(d):
    return f"{d.day}-{d.strftime('%b-%y')}"   # e.g. 5-Nov-26, matches USDMYRvSGD.csv


def find_start(session, key):
    """Find a start row whose date is on or before KEEP_FROM (or row 0)."""
    start = START_HINT
    while start > 0:
        rows, _ = get_page(session, key, start, 1)
        if rows and parse_day(rows[0]["end_of_day"]) <= KEEP_FROM:
            return start
        start = max(0, start - STEP_BACK)
    return 0


def main():
    key = os.environ.get("MAS_API_KEY", "").strip()
    if not key:
        sys.exit("MAS_API_KEY is not set.")

    session = requests.Session()
    start = find_start(session, key)
    collected = {}
    while True:
        rows, has_next = get_page(session, key, start, PAGE)
        for row in rows:
            d = parse_day(row["end_of_day"])
            if d < KEEP_FROM or str(row.get("preliminary", "0")) != "0":
                continue
            usd, myr = row.get("usd_sgd"), row.get("myr_sgd_100")
            if usd in (None, "") or myr in (None, ""):
                continue
            collected[d] = (usd, myr)
        start += len(rows)
        if not rows or has_next is False or (has_next is None and len(rows) < PAGE):
            break

    if not collected:
        sys.exit("No usable rows returned by MAS.")

    newest = max(collected)
    if newest < date.today() - timedelta(days=STALE_DAYS):
        sys.exit(f"Newest row is {newest}, older than {STALE_DAYS} days. "
                 "The API may have returned a partial result; file not updated.")

    os.makedirs(os.path.dirname(OUT_FILE) or ".", exist_ok=True)
    tmp = OUT_FILE + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Date", "USDSGD", "MYRSGD"])
        for d in sorted(collected, reverse=True):
            w.writerow([fmt_day(d), collected[d][0], collected[d][1]])
    os.replace(tmp, OUT_FILE)
    print(f"Wrote {len(collected)} rows, newest {newest}.")


if __name__ == "__main__":
    main()
