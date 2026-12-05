#!/usr/bin/env python3
"""Fetch public US series from the official FRED API and write four CSV files.

Source:   https://api.stlouisfed.org/fred/series/observations  (one call per series)
Key:      free FRED API key, read from the environment variable FRED_API_KEY
          (GitHub: repo Settings > Secrets and variables > Actions > FRED_API_KEY)
Outputs:  data/history/ust_yields.csv, fed_target_rate.csv, crude_oil.csv, us_cpi.csv
Schedule: weekdays 22:13 UTC (about 6:13 AM SGT next day), see .github/workflows/fred_group.yml

Rules: newest row first; blank where FRED has no value; each file is checked before it is
written; a failed file is left untouched, the other files still update, and the run ends red.
"""
import csv
import os
import sys
import time
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

import requests

FRED_URL = "https://api.stlouisfed.org/fred/series/observations"
OUT_DIR = os.environ.get("OUT_DIR", "data/history")
API_KEY = os.environ.get("FRED_API_KEY", "").strip()

TIMEOUT_SECONDS = 30
MAX_ATTEMPTS = 3

# kind "wide":    one row per date, one column per series
# kind "changes": only dates on which the Fed target range changed (FOMC decisions)
JOBS = [
    {
        "file": "ust_yields.csv", "kind": "wide", "date_header": "Date",
        "series": [("DGS1MO", "UST_1M"), ("DGS3MO", "UST_3M"), ("DGS6MO", "UST_6M"),
                   ("DGS1", "UST_1Y"), ("DGS2", "UST_2Y"), ("DGS5", "UST_5Y"),
                   ("DGS10", "UST_10Y"), ("DGS30", "UST_30Y")],
        "start": date(2024, 1, 1), "stale_days": 10, "lo": Decimal("-1"), "hi": Decimal("20"),
    },
    {
        "file": "fed_target_rate.csv", "kind": "changes", "date_header": "Effective_Date",
        "series": [("DFEDTARL", "Target_Lower"), ("DFEDTARU", "Target_Upper")],
        "start": date(2008, 12, 16), "stale_days": 10, "lo": Decimal("0"), "hi": Decimal("20"),
    },
    {
        "file": "crude_oil.csv", "kind": "wide", "date_header": "Date",
        "series": [("DCOILBRENTEU", "Brent_USD"), ("DCOILWTICO", "WTI_USD")],
        "start": date(2024, 1, 1), "stale_days": 21, "lo": Decimal("-100"), "hi": Decimal("300"),
    },
    {
        "file": "us_cpi.csv", "kind": "wide", "date_header": "Date",
        "series": [("CPIAUCSL", "US_CPI_SA")],
        "start": date(2020, 1, 1), "stale_days": 100, "lo": Decimal("100"), "hi": Decimal("1000"),
    },
]


class JobError(Exception):
    pass


def redact(text):
    """Never let the API key appear in logs."""
    return str(text).replace(API_KEY, "***") if API_KEY else str(text)


def fetch_series(session, sid, start):
    """Return {date: value_string} for one FRED series. Empty or '.' values are skipped."""
    params = {
        "series_id": sid,
        "api_key": API_KEY,
        "file_type": "json",
        "observation_start": start.isoformat(),
        "sort_order": "asc",
    }
    last_err = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            r = session.get(FRED_URL, params=params, timeout=TIMEOUT_SECONDS)
            if r.status_code != 200:
                msg = ""
                try:
                    msg = r.json().get("error_message", "")
                except ValueError:
                    pass
                err = JobError(f"{sid}: HTTP {r.status_code} {msg}".strip())
                # 4xx other than 429 (bad key, bad series ID, bad request) will not fix itself
                err.fatal = 400 <= r.status_code < 500 and r.status_code != 429
                raise err
            payload = r.json()
            obs = payload.get("observations")
            if obs is None:
                raise JobError(f"{sid}: no 'observations' in response")
            out = {}
            for o in obs:
                v = str(o.get("value", "")).strip()
                if v in ("", "."):
                    continue
                out[datetime.strptime(o["date"], "%Y-%m-%d").date()] = v
            if not out:
                raise JobError(f"{sid}: no observations")
            return out
        except (requests.RequestException, ValueError, KeyError, JobError) as e:
            last_err = redact(f"{type(e).__name__}: {e}")
            if getattr(e, "fatal", False):
                break
            if attempt < MAX_ATTEMPTS:
                time.sleep(5 * attempt)
    raise JobError(f"{sid} failed after retries ({last_err})")


def check_values(job, sid, data):
    for d, v in data.items():
        try:
            x = Decimal(v)
        except InvalidOperation:
            raise JobError(f"{sid}: non-numeric value {v!r} on {d}")
        if not (job["lo"] <= x <= job["hi"]):
            raise JobError(f"{sid}: value {v} on {d} outside {job['lo']} to {job['hi']}")


def build_wide(job, got):
    dates = sorted({d for s in got.values() for d in s if d >= job["start"]}, reverse=True)
    header = [job["date_header"]] + [name for _, name in job["series"]]
    rows = []
    for d in dates:
        vals = [got[sid].get(d, "") for sid, _ in job["series"]]
        if any(vals):
            rows.append([d.isoformat()] + vals)
    return header, rows


def build_changes(job, got):
    (lo_id, _), (hi_id, _) = job["series"]
    lows, highs = got[lo_id], got[hi_id]
    dates = sorted(d for d in lows if d in highs and d >= job["start"])
    header = [job["date_header"], "Target_Lower", "Target_Upper", "Change_bps"]
    rows, prev = [], None
    for d in dates:
        cur = (lows[d], highs[d])
        if prev is None:
            rows.append([d.isoformat(), cur[0], cur[1], ""])
        elif (Decimal(cur[0]), Decimal(cur[1])) != (Decimal(prev[0]), Decimal(prev[1])):
            bps = (Decimal(cur[1]) - Decimal(prev[1])) * 100
            rows.append([d.isoformat(), cur[0], cur[1], f"{bps:+.0f}"])
        prev = cur
    rows.reverse()
    return header, rows


def run_job(session, job):
    got = {}
    for sid, _ in job["series"]:
        got[sid] = fetch_series(session, sid, job["start"])
        check_values(job, sid, got[sid])
    newest = max(max(s) for s in got.values())
    if newest < date.today() - timedelta(days=job["stale_days"]):
        raise JobError(f"newest observation {newest} is older than {job['stale_days']} days")
    header, rows = (build_changes if job["kind"] == "changes" else build_wide)(job, got)
    if not rows:
        raise JobError("no rows to write")
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, job["file"])
    tmp = path + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
    os.replace(tmp, path)
    print(f"OK   {job['file']}: {len(rows)} rows, newest {rows[0][0]}, first row {rows[0][1:]}")


def main():
    if len(API_KEY) != 32:
        sys.exit("FRED_API_KEY is missing or not 32 characters. Check the repo secret "
                 "FRED_API_KEY and the 'env:' block in the workflow file.")
    session = requests.Session()
    session.headers.update({"User-Agent": "pf-market-data"})
    failed = []
    for job in JOBS:
        try:
            run_job(session, job)
        except JobError as e:
            failed.append(job["file"])
            print(f"FAIL {job['file']}: {redact(e)}  (file left unchanged)")
    if failed:
        sys.exit(f"{len(failed)} file(s) failed: {', '.join(failed)}")


if __name__ == "__main__":
    main()
