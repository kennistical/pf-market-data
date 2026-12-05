#!/usr/bin/env python3
"""Fetch Singapore public series (no API key) and write two CSV files.

Sources:
  SGS benchmark yields  https://eservices.mas.gov.sg/Statistics/fdanet/SgsBenchmarkIssuePrices.aspx
                        (MAS "Daily SGS Prices" page; it shows only the latest ~6 trading days)
  Singapore CPI         https://tablebuilder.singstat.gov.sg/api/table/tabledata/M213751
                        (SingStat Table Builder, CPI 2024=100, monthly, series 1 = All Items)
Outputs:  data/history/sgs_yields.csv, data/history/sg_cpi.csv
Schedule: weekdays 11:00 UTC (19:00 SGT), see .github/workflows/mas_singstat_group.yml

Rules: newest row first; blank where the source has no value; each file is checked before it
is written; a failed file is left untouched, the other file still updates, and the run ends red.
SGS yields are MERGED into the existing CSV (the page only shows ~6 days), so history grows
each day and a day already stored is overwritten by the latest published value.
"""
import csv
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

import requests

OUT_DIR = os.environ.get("OUT_DIR", "data/history")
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

SGS_START = date(2026, 1, 1)
CPI_START = date(2020, 1, 1)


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


def write_csv(filename, header, rows):
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, filename)
    tmp = path + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
    os.replace(tmp, path)
    return path


def check_range(label, values, lo, hi):
    for d, v in values:
        try:
            x = Decimal(v)
        except InvalidOperation:
            raise JobError(f"{label}: non-numeric value {v!r} on {d}")
        if not (lo <= x <= hi):
            raise JobError(f"{label}: value {v} on {d} outside {lo} to {hi}")


# ---------------------------------------------------------------- SGS yields (MAS)
def parse_sgs(html):
    """Return {date: [9 yield strings]} from the MAS Daily SGS Prices page."""
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))
    a = text.find("Closing Levels")
    b = text.find("High / Low Levels")
    if a < 0 or b < 0 or b < a:
        raise JobError("SGS: 'Closing Levels' / 'High / Low Levels' markers not found (page changed?)")
    section = text[a:b]
    # Header order check: guards against MAS adding/removing a tenor
    pos = [section.find(lbl) for lbl in SGS_EXPECTED_ORDER]
    if -1 in pos or pos != sorted(pos):
        raise JobError("SGS: column header order differs from expected 6M,1Y,2Y,5Y,10Y,15Y,20Y,30Y,50Y")
    out = {}
    for m in SGS_ROW.finditer(section):
        d = datetime.strptime(m.group(1), "%d %b %Y").date()
        tokens = m.group(2).split()
        yields = ["" if tokens[i] == "-" else tokens[i] for i in SGS_YIELD_INDEX]
        out[d] = yields
    if not out:
        raise JobError("SGS: no data rows parsed (page changed?)")
    # every date followed by a number must have parsed as a full 16-value row
    loose = re.findall(r"\d{2} [A-Z][a-z]{2} 20\d{2}(?=\s+(?:-|\d+\.\d+)(?!\S))", section)
    if len(loose) != len(out):
        raise JobError(f"SGS: {len(loose)} dated rows seen but {len(out)} parsed (column count changed?)")
    return out


def run_sgs():
    html = http_get("SGS page", MAS_URL).text
    new = parse_sgs(html)
    for d, ys in new.items():
        check_range("SGS yield", [(d, v) for v in ys if v], Decimal("-1"), Decimal("15"))
    newest = max(new)
    if newest < date.today() - timedelta(days=10):
        raise JobError(f"SGS: newest observation {newest} is older than 10 days")
    path = os.path.join(OUT_DIR, "sgs_yields.csv")
    merged = {}
    if os.path.exists(path):
        with open(path, newline="", encoding="utf-8") as f:
            rd = csv.reader(f)
            hdr = next(rd, None)
            if hdr != SGS_HEADER:
                raise JobError(f"SGS: existing {path} has unexpected header {hdr!r}")
            for row in rd:
                if len(row) == len(SGS_HEADER):
                    merged[datetime.strptime(row[0], "%Y-%m-%d").date()] = row[1:]
    merged.update(new)  # latest published value wins for days seen again
    dates = sorted((d for d in merged if d >= SGS_START), reverse=True)
    rows = [[d.isoformat()] + merged[d] for d in dates]
    write_csv("sgs_yields.csv", SGS_HEADER, rows)
    print(f"OK   sgs_yields.csv: {len(rows)} rows ({len(new)} on page), newest {rows[0][0]}, "
          f"first row {rows[0][1:]}")


# ---------------------------------------------------------------- Singapore CPI (SingStat)
def run_cpi():
    r = http_get("SingStat CPI", SS_URL,
                 params={"seriesNoORrowNo": "1", "limit": "3000"},
                 )
    try:
        payload = r.json()
        series = payload["Data"]["row"][0]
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
        d = datetime.strptime(c["key"], "%Y %b").date()  # e.g. "2026 Oct" -> 2026-10-01
        if d >= CPI_START:
            data[d] = v
    if not data:
        raise JobError("CPI: no observations")
    check_range("CPI", data.items(), Decimal("50"), Decimal("200"))
    newest = max(data)
    if newest < date.today() - timedelta(days=100):
        raise JobError(f"CPI: newest observation {newest} is older than 100 days")
    rows = [[d.isoformat(), data[d]] for d in sorted(data, reverse=True)]
    write_csv("sg_cpi.csv", ["Date", "SG_CPI_All_Items"], rows)
    print(f"OK   sg_cpi.csv: {len(rows)} rows, newest {rows[0][0]}, first row {rows[0][1:]}")


def main():
    failed = []
    for name, fn in (("sgs_yields.csv", run_sgs), ("sg_cpi.csv", run_cpi)):
        try:
            fn()
        except (JobError, ValueError) as e:
            failed.append(name)
            print(f"FAIL {name}: {e}  (file left unchanged)")
    if failed:
        sys.exit(f"{len(failed)} file(s) failed: {', '.join(failed)}")


if __name__ == "__main__":
    main()
