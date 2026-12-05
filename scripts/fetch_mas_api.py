#!/usr/bin/env python3
"""Fetch SORA and SGD exchange rates from the MAS API and merge them into master CSV files.

Source:   MAS API (key in env MAS_SORA_API_KEY / MAS_API_KEY, never printed)
            SORA  domestic_interest_rates_daily
            FX    exchange_rates_end_of_period_daily
Outputs:  data/history/sora_history.csv   (Date, SORA_Overnight, SORA_1M/3M/6M_Compounded)
          data/history/fx_sgd_history.csv (Date, USDSGD, MYRSGD  = SGD per 100 MYR)
          data/history/_corrections_mas_api.csv (only when MAS revises a stored value)
Schedule: weekdays 11:23 UTC (about 7:23 PM SGT), see .github/workflows/mas_api_group.yml

How history works
  * The MAS API does NOT return rows in date order (probe: first rows were 2026-12-02,
    2026-12-03, 2026-11-26), so this script never relies on row position. Every run reads the
    whole dataset (about 18 small calls), sorts it by date itself, and MERGES it into the master.
  * First run (file absent): builds the full history, earliest to latest.
  * Later runs: only new dates are appended; nothing is ever deleted or overwritten blindly.
    A changed value for an old date is updated and logged in the corrections file.
  * Dates are ISO (yyyy-mm-dd) and numbers are plain (no % sign, as MAS publishes them).
  * All-or-nothing per dataset: if any page fails, that file is left untouched.
To add a column later (e.g. sora_index or another currency), add one line to "columns"; the
next run fills it for the whole history.
"""
import json
import os
import sys
import time
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

import requests

import store

OUT_DIR = os.environ.get("OUT_DIR", "data/history")
CORR_FILE = "_corrections_mas_api.csv"
BASE = "https://eservices.mas.gov.sg/apimg-gw/server/"
PAGE = 1000
MAX_PAGES = 100
TIMEOUT_SECONDS = 90
MAX_ATTEMPTS = 3

DATASETS = [
    {
        "name": "SORA", "file": "sora_history.csv", "key_env": "MAS_SORA_API_KEY",
        "url": BASE + "monthly_statistical_bulletin_non610mssql/"
                      "domestic_interest_rates_daily/views/domestic_interest_rates_daily",
        "columns": [("SORA_Overnight", "sora"), ("SORA_1M_Compounded", "comp_sora_1m"),
                    ("SORA_3M_Compounded", "comp_sora_3m"), ("SORA_6M_Compounded", "comp_sora_6m")],
        "stale_days": 10, "lo": Decimal("-5"), "hi": Decimal("30"),
    },
    {
        "name": "FX", "file": "fx_sgd_history.csv", "key_env": "MAS_API_KEY",
        "url": BASE + "monthly_statistical_bulletin_non610ora/"
                      "exchange_rates_end_of_period_daily/views/exchange_rates_end_of_period_daily",
        "columns": [("USDSGD", "usd_sgd"), ("MYRSGD", "myr_sgd_100")],
        "stale_days": 10, "lo": Decimal("0"), "hi": Decimal("1000"),
    },
]


class JobError(Exception):
    pass


def get_page(session, key, url, start):
    """Return (rows, has_next). has_next is None when the response has no 'links' section."""
    last_err = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            r = session.get(url, params={"$start_index": start, "$count": PAGE},
                            headers={"KeyId": key, "Accept": "application/json"},
                            timeout=TIMEOUT_SECONDS)
            if r.status_code in (401, 403):
                raise JobError(f"MAS rejected the key (HTTP {r.status_code}); check the secret "
                               f"and the key's expiry date")
            if r.status_code != 200:
                err = JobError(f"HTTP {r.status_code}")
                err.fatal = 400 <= r.status_code < 500 and r.status_code != 429
                raise err
            body = json.loads(r.text, parse_float=str)   # keep numbers exactly as MAS wrote them
            if isinstance(body, list):
                body = body[0] if body else {}
            rows = [e for e in (body.get("elements") or []) if isinstance(e, dict)]
            links = body.get("links")
            has_next = None if links is None else any(l.get("rel") == "next" for l in links)
            return rows, has_next
        except (requests.RequestException, ValueError, JobError) as e:
            last_err = f"{type(e).__name__}: {e}"
            if isinstance(e, JobError) and (getattr(e, "fatal", False) or "rejected" in str(e)):
                break
            if attempt < MAX_ATTEMPTS:
                time.sleep(5 * attempt)
    raise JobError(f"request at start_index {start} failed ({last_err})")


def fetch_all(session, key, url):
    rows, start = [], 0
    for _ in range(MAX_PAGES):
        page, has_next = get_page(session, key, url, start)
        rows.extend(page)
        start += len(page)
        if not page or has_next is False or (has_next is None and len(page) < PAGE):
            return rows
    raise JobError(f"more than {MAX_PAGES} pages; stopping")


def build_rows(ds, raw):
    """Turn raw API rows into {iso_date: {column: value}} (sorted later by the store)."""
    out, dupes = {}, 0
    for row in raw:
        if row.get("preliminary") not in (0, "0", None, ""):
            continue
        day = str(row.get("end_of_day") or "").strip()[:10]
        try:
            datetime.strptime(day, "%Y-%m-%d")
        except ValueError:
            raise JobError(f"bad end_of_day {row.get('end_of_day')!r}")
        vals = {}
        for col, src in ds["columns"]:
            v = row.get(src)
            vals[col] = "" if v is None else str(v).strip()
        if not any(vals.values()):
            continue
        for col, v in vals.items():
            if v == "":
                continue
            try:
                x = Decimal(v)
            except InvalidOperation:
                raise JobError(f"{col}: non-numeric value {v!r} on {day}")
            if not (ds["lo"] <= x <= ds["hi"]):
                raise JobError(f"{col}: value {v} on {day} outside {ds['lo']} to {ds['hi']}")
        if day in out:
            dupes += 1
        out[day] = vals
    if not out:
        raise JobError("no usable rows returned")
    return out, dupes


def run_dataset(session, ds):
    key = os.environ.get(ds["key_env"], "").strip()
    if not key:
        raise JobError(f"{ds['key_env']} is not set")
    raw = fetch_all(session, key, ds["url"])
    new, dupes = build_rows(ds, raw)
    newest = max(new)
    if datetime.strptime(newest, "%Y-%m-%d").date() < date.today() - timedelta(days=ds["stale_days"]):
        raise JobError(f"newest row {newest} is older than {ds['stale_days']} days "
                       f"(partial result?); file not updated")
    header = ["Date"] + [c for c, _ in ds["columns"]]
    s = store.merge_master(OUT_DIR, ds["file"], header, new, CORR_FILE)
    mode = "SEEDED" if s["created"] else "merged"
    print(f"OK   {ds['file']} {mode}: {s['total']} rows, oldest {s['oldest']}, newest {s['newest']}; "
          f"source {len(new)} dates (duplicate dates in source: {dupes}); "
          f"added {s['added']}, filled {s['filled']}, corrected {s['corrected']}, "
          f"stored dates not in source (kept) {s['not_in_source']}")
    if s["corrected"]:
        print(f"     NOTE {s['corrected']} stored value(s) were revised by MAS; see {CORR_FILE}")


def main():
    session = requests.Session()
    failed = []
    for ds in DATASETS:
        try:
            run_dataset(session, ds)
        except (JobError, store.StoreError) as e:
            failed.append(ds["file"])
            print(f"FAIL {ds['file']}: {e}  (file left unchanged)")
    if failed:
        sys.exit(f"{len(failed)} file(s) failed: {', '.join(failed)}")


if __name__ == "__main__":
    main()
