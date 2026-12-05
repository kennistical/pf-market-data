#!/usr/bin/env python3
"""Fetch Singapore public series (no API key) and merge them into two master CSV files.

Sources:
  SGS benchmark yields  https://eservices.mas.gov.sg/Statistics/fdanet/SgsBenchmarkIssuePrices.aspx
                        (MAS "Daily SGS Prices" page; it shows only the latest ~6 trading days)
  Singapore CPI         https://tablebuilder.singstat.gov.sg/api/table/tabledata/M213751
                        (SingStat Table Builder, CPI 2024=100, monthly, series 1 = All Items)
Outputs:  data/history/sgs_yields.csv, data/history/sg_cpi.csv,
          data/history/_corrections_singstat.csv (only when a stored value is revised)
Schedule: weekdays 11:00 UTC (19:00 SGT), see .github/workflows/mas_singstat_group.yml

How history works
  * SGS yields: the page only shows ~6 days, so the CSV on GitHub is the permanent store.
    Each run merges the page into it (new days appended, nothing deleted). History BEFORE the
    first run must be loaded once from the MAS historical database (see project plan).
  * Singapore CPI: SingStat serves the full series (from 1961) in one call; each run merges it
    into the master (new months appended, revisions logged, nothing deleted).
  * All-or-nothing per file; the other file still updates and the run ends red.
"""
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

import requests

import store

OUT_DIR = os.environ.get("OUT_DIR", "data/history")
CORR_FILE = "_corrections_singstat.csv"
HEADERS = {"User-Agent": "Mozilla/5.0 (pf-market-data)", "Accept": "*/*"}
TIMEOUT_SECONDS = 30
MAX_ATTEMPTS = 3

MAS_URL = "https://eservices.mas.gov.sg/Statistics/fdanet/SgsBenchmarkIssuePrices.aspx"
SS_URL = "https://tablebuilder.singstat.gov.sg/api/table/tabledata/M213751"

# MAS page columns, left to right, after the date (16 values):
#   6M yield, 1Y yield, then Price/Yield pairs for 2Y 5Y 10Y 15Y 20Y 30Y 50Y.
SGS_EXPECTED_ORDER = ["6-Mth", "1-Year", "2-Year", "5-Year", "10-Year", "15-Year",
                      "20-Year", "30-Year", "50-Year"]
SGS_YIELD_INDEX = [0, 1, 3, 5, 7, 9, 11, 13, 15]
SGS_HEADER = ["Date", "SGS_6M", "SGS_1Y", "SGS_2Y", "SGS_5Y", "SGS_10Y",
              "SGS_15Y", "SGS_20Y", "SGS_30Y", "SGS_50Y"]
SGS_ROW = re.compile(r"(\d{2} [A-Z][a-z]{2} 20\d{2})((?:\s+(?:-|\d+\.\d+)(?!\S)){16})(?!\s+(?:-|\d+\.\d+))")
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


# ---------------------------------------------------------------- SGS yields (MAS)
def parse_sgs(html):
    """Return {date: [9 yield strings]} from the MAS Daily SGS Prices page."""
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))
    a = text.find("Closing Levels")
    b = text.find("High / Low Levels")
    if a < 0 or b < 0 or b < a:
        raise JobError("SGS: 'Closing Levels' / 'High / Low Levels' markers not found (page changed?)")
    section = text[a:b]
    pos = [section.find(lbl) for lbl in SGS_EXPECTED_ORDER]
    if -1 in pos or pos != sorted(pos):
        raise JobError("SGS: column header order differs from expected 6M,1Y,2Y,5Y,10Y,15Y,20Y,30Y,50Y")
    out = {}
    for m in SGS_ROW.finditer(section):
        d = datetime.strptime(m.group(1), "%d %b %Y").date()
        tokens = m.group(2).split()
        out[d] = ["" if tokens[i] == "-" else tokens[i] for i in SGS_YIELD_INDEX]
    if not out:
        raise JobError("SGS: no data rows parsed (page changed?)")
    loose = re.findall(r"\d{2} [A-Z][a-z]{2} 20\d{2}(?=\s+(?:-|\d+\.\d+)(?!\S))", section)
    if len(loose) != len(out):
        raise JobError(f"SGS: {len(loose)} dated rows seen but {len(out)} parsed (column count changed?)")
    return out


def run_sgs():
    html = http_get("SGS page", MAS_URL).text
    parsed = parse_sgs(html)
    for d, ys in parsed.items():
        check_range("SGS yield", [(d, v) for v in ys if v], Decimal("-1"), Decimal("15"))
    if max(parsed) < date.today() - timedelta(days=10):
        raise JobError(f"SGS: newest observation {max(parsed)} is older than 10 days")
    rows = {d.isoformat(): dict(zip(SGS_HEADER[1:], ys)) for d, ys in parsed.items()}
    s = store.merge_master(OUT_DIR, "sgs_yields.csv", SGS_HEADER, rows, CORR_FILE)
    report("sgs_yields.csv", s, len(rows))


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
    if max(data) < date.today() - timedelta(days=100):
        raise JobError(f"CPI: newest observation {max(data)} is older than 100 days")
    rows = {d.isoformat(): {"SG_CPI_All_Items": v} for d, v in data.items()}
    s = store.merge_master(OUT_DIR, "sg_cpi.csv", CPI_HEADER, rows, CORR_FILE)
    report("sg_cpi.csv", s, len(rows))


def main():
    failed = []
    for name, fn in (("sgs_yields.csv", run_sgs), ("sg_cpi.csv", run_cpi)):
        try:
            fn()
        except (JobError, store.StoreError, ValueError) as e:
            failed.append(name)
            print(f"FAIL {name}: {e}  (file left unchanged)")
    if failed:
        sys.exit(f"{len(failed)} file(s) failed: {', '.join(failed)}")


if __name__ == "__main__":
    main()
