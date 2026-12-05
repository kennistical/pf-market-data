#!/usr/bin/env python3
"""One-off, READ-ONLY probe of the two MAS API datasets used by fetch_sora.py and fetch_fx.py.

Purpose: find out how far back each dataset goes, how rows are ordered, how many rows one call
may return, and which columns exist, so history can be loaded in full.
Writes no files and commits nothing. Keys come from the environment and are never printed.
The log contains only public MAS data, so it is safe to paste back.
Run: Actions > Probe MAS API > Run workflow.
"""
import json
import os
import sys
import time

import requests

BASE = "https://eservices.mas.gov.sg/apimg-gw/server/"
DATASETS = [
    {
        "label": "SORA (domestic_interest_rates_daily)",
        "url": BASE + "monthly_statistical_bulletin_non610mssql/"
                      "domestic_interest_rates_daily/views/domestic_interest_rates_daily",
        "key_env": "MAS_SORA_API_KEY",
        "watch": ["sora", "comp_sora_1m", "comp_sora_3m", "comp_sora_6m"],
    },
    {
        "label": "FX (exchange_rates_end_of_period_daily)",
        "url": BASE + "monthly_statistical_bulletin_non610ora/"
                      "exchange_rates_end_of_period_daily/views/exchange_rates_end_of_period_daily",
        "key_env": "MAS_API_KEY",
        "watch": ["usd_sgd", "myr_sgd_100"],
    },
]
TIMEOUT = 90
BIG_COUNT = 1000      # ask for a lot; the log shows what MAS really returns
MAX_CALLS = 60        # safety cap per dataset
PAUSE = 0.5


def page(session, url, key, start, count):
    r = session.get(url, params={"$start_index": start, "$count": count},
                    headers={"KeyId": key, "Accept": "application/json"}, timeout=TIMEOUT)
    if r.status_code != 200:
        return None, f"HTTP {r.status_code}"
    body = r.json()
    if isinstance(body, list):
        body = body[0] if body else {}
    rows = [e for e in (body.get("elements") or []) if isinstance(e, dict)]
    links = body.get("links")
    has_next = None if links is None else any(l.get("rel") == "next" for l in links)
    return (rows, has_next, body), None


def probe(ds):
    print(f"\n=== {ds['label']} ===")
    key = os.environ.get(ds["key_env"], "").strip()
    if not key:
        print(f"{ds['key_env']} is not set; skipped.")
        return
    s = requests.Session()
    # 1. first rows: ordering and column names
    try:
        res, err = page(s, ds["url"], key, 0, 3)
    except (requests.RequestException, ValueError) as e:
        print(f"FAILED {type(e).__name__}: {e}")
        return
    if err:
        print(f"first call: {err}")
        return
    rows, has_next, body = res
    print(f"top-level keys of response: {sorted(body.keys())}")
    if not rows:
        print("no rows at start_index 0")
        return
    print(f"columns: {sorted(rows[0].keys())}")
    print("rows at start_index 0..2 (end_of_day):", [r.get("end_of_day") for r in rows])
    print("first row in full:", json.dumps(rows[0], sort_keys=True))
    # 2. page through everything
    allrows, start, calls, sizes = [], 0, 0, []
    while calls < MAX_CALLS:
        try:
            res, err = page(s, ds["url"], key, start, BIG_COUNT)
        except (requests.RequestException, ValueError) as e:
            print(f"paging stopped at start_index {start}: {type(e).__name__}: {e}")
            break
        calls += 1
        if err:
            print(f"paging stopped at start_index {start}: {err}")
            break
        rows, has_next, _ = res
        sizes.append(len(rows))
        allrows.extend(rows)
        start += len(rows)
        if not rows or has_next is False:
            break
        time.sleep(PAUSE)
    print(f"calls made: {calls}; rows per call: {sizes[:6]}{' ...' if len(sizes) > 6 else ''}")
    print(f"total rows fetched: {len(allrows)}")
    days = [r.get("end_of_day") for r in allrows if r.get("end_of_day")]
    if not days:
        return
    print(f"oldest end_of_day: {min(days)}   newest end_of_day: {max(days)}")
    print(f"order in API: {'oldest first' if days[0] < days[-1] else 'newest first'} "
          f"(first {days[0]}, last {days[-1]})")
    print(f"duplicate dates: {len(days) - len(set(days))}")
    prelim = sum(1 for r in allrows if str(r.get("preliminary", "0")) not in ("0", "None"))
    print(f"rows flagged preliminary: {prelim}")
    for col in ds["watch"]:
        filled = sorted(r["end_of_day"] for r in allrows
                        if r.get(col) not in (None, "") and r.get("end_of_day"))
        if filled:
            print(f"  {col}: {len(filled)} populated rows, {filled[0]} to {filled[-1]}")
        else:
            print(f"  {col}: no populated rows")


def main():
    for ds in DATASETS:
        probe(ds)
    print("\nProbe finished (this step never fails; read the lines above).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
