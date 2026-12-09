#!/usr/bin/env python3
"""Fetch Singapore CPI series (no API key) and merge into the master CSV file.

Source:
  Singapore CPI         https://tablebuilder.singstat.gov.sg/api/table/tabledata/M213751
                        (SingStat Table Builder, CPI 2024=100, monthly, series 1 = All Items)
Outputs:  data/history/sg_cpi.csv,
          data/history/_corrections_singstat.csv (only when a stored value is revised)
Schedule: weekdays 11:00 UTC (19:00 SGT), see .github/workflows/mas_singstat_group.yml

How history works
- Singapore CPI: SingStat serves the full series (from 1961) in one call; each run merges it
    into the master (new months appended, revisions logged, nothing deleted).
"""
import os
import sys
import time
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

import requests

import store

OUT_DIR = os.environ.get("OUT_DIR", "data/history")
CORR_FILE = "_corrections_singstat.csv"
HEADERS = {"User-Agent": "Mozilla/5.0 (pf-market-data)", "Accept": "*/*"}
TIMEOUT_SECONDS = 30
MAX_ATTEMPTS = 3

SS_URL = "https://tablebuilder.singstat.gov.sg/api/table/tabledata/M213751"
CPI_HEADER = ["Date", "SG_CPI_All_Items"]


class JobError(Exception):
    pass


def http_get(label, url, **kw):
    last_err = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            r = requests.get(url, headers=HEADERS, timeout=TIMEOUT_SECONDS, **kw)
            if r.status_code == 200:
                return r
            err = JobError(f"{label}: HTTP {r.status_code}")
            err.fatal = 400 <= r.status_code < 500 and r.status_code != 429
            raise err
        except (requests.RequestException, JobError) as e:
            last_err = f"{type(e).__name__}: {e}"
            if getattr(e, "fatal", False):
                break
            if attempt < MAX_ATTEMPTS:
                time.sleep(5 * attempt)
    raise JobError(f"{label} failed after retries ({last_err})")


def check_range(label, values, lo, hi):
    for d, v in values:
        try:
            x = Decimal(v)
        except InvalidOperation:
            raise JobError(f"{label}: non-numeric value {v!r} on {d}")
        if not (lo <= x <= hi):
            raise JobError(f"{label}: value {v} on {d} outside {lo} to {hi}")


def report(file, s, source_count):
    mode = "SEEDED" if s["created"] else "merged"
    print(f"OK   {file} {mode}: {s['total']} rows, oldest {s['oldest']}, newest {s['newest']}; "
          f"source {source_count} dates; added {s['added']}, filled {s['filled']}, "
          f"corrected {s['corrected']}, stored dates not in source (kept) {s['not_in_source']}")
    if s["corrected"]:
        print(f"     NOTE {s['corrected']} stored value(s) were revised; see {CORR_FILE}")


# ---------------------------------------------------------------- Singapore CPI (SingStat)
def run_cpi():
    r = http_get("SingStat CPI", SS_URL, params={"seriesNoORrowNo": "1", "limit": "3000"})
    try:
        series = r.json()["Data"]["row"][0]
        cols = series["columns"]
    except (ValueError, KeyError, IndexError) as e:
        raise JobError(f"CPI: unexpected response ({type(e).__name__}: {e})")
    if series.get("rowText") != "All Items":
        raise JobError(f"CPI: series 1 is {series.get('rowText')!r}, expected 'All Items'")
    data = {}
    for c in cols:
        v = str(c.get("value", "")).strip()
        if v in ("", "-", "na", "NA"):
            continue
        d = datetime.strptime(c["key"], "%Y %b").date()   # "2026 Oct" -> 2026-10-01
        data[d] = v
    if not data:
        raise JobError("CPI: no observations")
    check_range("CPI", data.items(), Decimal("1"), Decimal("200"))
    if max(data) < date.today().replace(day=1) - date.resolution * 100:
        raise JobError(f"CPI: newest observation {max(data)} is older than 100 days")
    rows = {d.isoformat(): {"SG_CPI_All_Items": v} for d, v in data.items()}
    s = store.merge_master(OUT_DIR, "sg_cpi.csv", CPI_HEADER, rows, CORR_FILE)
    report("sg_cpi.csv", s, len(rows))


def main():
    try:
        run_cpi()
    except (JobError, store.StoreError, ValueError) as e:
        print(f"FAIL sg_cpi.csv: {e}  (file left unchanged)")
        sys.exit(f"1 file(s) failed: sg_cpi.csv")


if __name__ == "__main__":
    main()
