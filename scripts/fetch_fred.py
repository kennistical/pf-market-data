#!/usr/bin/env python3
"""Fetch public US series from the official FRED API and merge them into master CSV files.

Source:   https://api.stlouisfed.org/fred/series/observations  (one call per series)
Key:      free FRED API key, read from the environment variable FRED_API_KEY
Outputs:  data/history/ust_yields.csv, fed_target_rate.csv, crude_oil.csv, us_cpi.csv,
          us_core_pce.csv, djia.csv, sp500.csv, nasdaqcom.csv, dxy_fred-h10_derived.csv,
          and _corrections_fred.csv (only when FRED revises a stored value)
Schedule: weekdays 22:13 UTC (about 6:13 AM SGT next day), see .github/workflows/fred_group.yml

How history works
  * First run (file absent or short): every series is requested from its very first observation
    (start 1900 = "everything FRED has"), so the master holds earliest-to-latest.
  * Every later run requests the same full range (FRED serves it in one call per series) and
    MERGES it into the master: new dates are appended, nothing is ever deleted, blanks never
    erase stored values. A value FRED has revised (typical for CPI/PCE) is updated in place
    and logged in _corrections_fred.csv.
  * All-or-nothing per file: if a series fails, that file is left untouched; other files still
    update and the run ends red.
"""
import os
import sys
import time
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext

import requests

import store

FRED_URL = "https://api.stlouisfed.org/fred/series/observations"
OUT_DIR = os.environ.get("OUT_DIR", "data/history")
CORR_FILE = "_corrections_fred.csv"
API_KEY = os.environ.get("FRED_API_KEY", "").strip()

TIMEOUT_SECONDS = 30
MAX_ATTEMPTS = 3
EARLIEST = date(1900, 1, 1)   # earlier than any FRED series, so "start" = full history

DXY_CONSTANT = Decimal("50.14348112")
DXY_START = date(1999, 1, 4)  # first trading day of EUR (DEXUSEU)

# kind "wide":      one row per date, one column per series
# kind "changes":   only dates on which the Fed target range changed (FOMC decisions)
# kind "dxy_proxy": ICE geometric DXY formula over complete 6-leg FRED H.10 dates >= 1999-01-04
JOBS = [
    {
        "file": "ust_yields.csv", "kind": "wide", "date_header": "Date",
        "series": [("DGS1MO", "UST_1M"), ("DGS3MO", "UST_3M"), ("DGS6MO", "UST_6M"),
                   ("DGS1", "UST_1Y"), ("DGS2", "UST_2Y"), ("DGS5", "UST_5Y"),
                   ("DGS10", "UST_10Y"), ("DGS30", "UST_30Y")],
        "stale_days": 10, "lo": Decimal("-1"), "hi": Decimal("25"),
    },
    {
        "file": "fed_target_rate.csv", "kind": "changes", "date_header": "Effective_Date",
        "series": [("DFEDTARL", "Target_Lower"), ("DFEDTARU", "Target_Upper")],
        "stale_days": 10, "lo": Decimal("0"), "hi": Decimal("20"),
    },
    {
        "file": "crude_oil.csv", "kind": "wide", "date_header": "Date",
        "series": [("DCOILBRENTEU", "Brent_USD"), ("DCOILWTICO", "WTI_USD")],
        "stale_days": 21, "lo": Decimal("-100"), "hi": Decimal("300"),
    },
    {
        "file": "us_cpi.csv", "kind": "wide", "date_header": "Date",
        "series": [("CPIAUCSL", "US_CPI_SA")],
        "stale_days": 100, "lo": Decimal("1"), "hi": Decimal("1000"),
    },
    {
        "file": "us_core_pce.csv", "kind": "wide", "date_header": "Date",
        "series": [("PCEPILFE", "US_Core_PCE")],
        "stale_days": 100, "lo": Decimal("1"), "hi": Decimal("1000"),
    },
    {
        "file": "djia.csv", "kind": "wide", "date_header": "Date",
        "series": [("DJIA", "DJIA")],
        "stale_days": 10, "lo": Decimal("100"), "hi": Decimal("250000"),
    },
    {
        "file": "sp500.csv", "kind": "wide", "date_header": "Date",
        "series": [("SP500", "SP500")],
        "stale_days": 10, "lo": Decimal("10"), "hi": Decimal("50000"),
    },
    {
        "file": "nasdaqcom.csv", "kind": "wide", "date_header": "Date",
        "series": [("NASDAQCOM", "NASDAQCOM")],
        "stale_days": 10, "lo": Decimal("10"), "hi": Decimal("100000"),
    },
    {
        "file": "dxy_fred-h10_derived.csv", "kind": "dxy_proxy", "date_header": "Date",
        "series": [("DEXUSEU", "EURUSD"), ("DEXJPUS", "USDJPY"), ("DEXUSUK", "GBPUSD"),
                   ("DEXCAUS", "USDCAD"), ("DEXSDUS", "USDSEK"), ("DEXSZUS", "USDCHF")],
        "weights": {
            "DEXUSEU": Decimal("-0.576"),
            "DEXJPUS": Decimal("0.136"),
            "DEXUSUK": Decimal("-0.119"),
            "DEXCAUS": Decimal("0.091"),
            "DEXSDUS": Decimal("0.042"),
            "DEXSZUS": Decimal("0.036"),
        },
        "stale_days": 21, "lo": Decimal("0.1"), "hi": Decimal("500"),
    },
]


class JobError(Exception):
    pass


def redact(text):
    """Never let the API key appear in logs."""
    return str(text).replace(API_KEY, "***") if API_KEY else str(text)


def fetch_series(session, sid):
    """Return {date: value_string} for one FRED series. Empty or '.' values are skipped."""
    params = {
        "series_id": sid,
        "api_key": API_KEY,
        "file_type": "json",
        "observation_start": EARLIEST.isoformat(),
        "sort_order": "asc",
        "limit": 100000,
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
            total = payload.get("count")
            if isinstance(total, int) and total > len(obs):
                raise JobError(f"{sid}: response truncated ({len(obs)} of {total} observations)")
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
    header = [job["date_header"]] + [name for _, name in job["series"]]
    dates = {d for s in got.values() for d in s}
    rows = {}
    for d in dates:
        vals = {name: got[sid].get(d, "") for sid, name in job["series"]}
        if any(vals.values()):
            rows[d.isoformat()] = vals
    return header, rows


def build_changes(job, got):
    (lo_id, _), (hi_id, _) = job["series"]
    lows, highs = got[lo_id], got[hi_id]
    header = [job["date_header"], "Target_Lower", "Target_Upper", "Change_bps"]
    rows, prev = {}, None
    for d in sorted(x for x in lows if x in highs):
        cur = (lows[d], highs[d])
        if prev is None:
            rows[d.isoformat()] = {"Target_Lower": cur[0], "Target_Upper": cur[1], "Change_bps": ""}
        elif (Decimal(cur[0]), Decimal(cur[1])) != (Decimal(prev[0]), Decimal(prev[1])):
            bps = (Decimal(cur[1]) - Decimal(prev[1])) * 100
            rows[d.isoformat()] = {"Target_Lower": cur[0], "Target_Upper": cur[1],
                                   "Change_bps": f"{bps:+.0f}"}
        prev = cur
    return header, rows


def build_dxy_proxy(job, got):
    """Compute ICE geometric DXY proxy for dates >= 1999-01-04 where all 6 H.10 legs exist."""
    header = [job["date_header"], "DXY_Proxy"] + [name for _, name in job["series"]]
    common_dates = set.intersection(*(set(s) for s in got.values()))
    weights = job["weights"]
    rows = {}
    with localcontext() as ctx:
        ctx.prec = 50
        for d in sorted(common_dates):
            if d < DXY_START:
                continue
            ln_sum = Decimal("0")
            vals = {}
            for sid, name in job["series"]:
                raw = got[sid][d]
                vals[name] = raw
                ln_sum += weights[sid] * Decimal(raw).ln()
            dxy = (DXY_CONSTANT * ln_sum.exp()).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
            if not (Decimal("40") <= dxy <= Decimal("200")):
                raise JobError(f"DXY_Proxy: value {dxy} on {d} outside 40 to 200")
            row = {"DXY_Proxy": f"{dxy:.3f}"}
            row.update(vals)
            rows[d.isoformat()] = row
    return header, rows


def run_job(session, job):
    got = {}
    for sid, _ in job["series"]:
        got[sid] = fetch_series(session, sid)
        check_values(job, sid, got[sid])
    newest = max(max(s) for s in got.values())
    if newest < date.today() - timedelta(days=job["stale_days"]):
        raise JobError(f"newest observation {newest} is older than {job['stale_days']} days")
    if job["kind"] == "changes":
        header, rows = build_changes(job, got)
    elif job["kind"] == "dxy_proxy":
        header, rows = build_dxy_proxy(job, got)
    else:
        header, rows = build_wide(job, got)
    if not rows:
        raise JobError("no rows to write")
    if job["kind"] == "dxy_proxy":
        newest_complete = date.fromisoformat(max(rows))
        if newest_complete < date.today() - timedelta(days=job["stale_days"]):
            raise JobError(
                f"newest complete observation {newest_complete} is older than {job['stale_days']} days"
            )
    s = store.merge_master(OUT_DIR, job["file"], header, rows, CORR_FILE)
    mode = "SEEDED" if s["created"] else "merged"
    print(f"OK   {job['file']} {mode}: {s['total']} rows, oldest {s['oldest']}, newest {s['newest']}; "
          f"added {s['added']}, filled {s['filled']}, corrected {s['corrected']}, "
          f"stored dates not in source (kept) {s['not_in_source']}")
    if s["corrected"]:
        print(f"     NOTE {s['corrected']} stored value(s) were revised by FRED; see {CORR_FILE}")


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
        except (JobError, store.StoreError) as e:
            failed.append(job["file"])
            print(f"FAIL {job['file']}: {redact(e)}  (file left unchanged)")
    if failed:
        sys.exit(f"{len(failed)} file(s) failed: {', '.join(failed)}")


if __name__ == "__main__":
    main()
