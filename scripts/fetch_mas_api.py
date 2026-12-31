#!/usr/bin/env python3
"""Fetch SORA and SGD exchange rates from the MAS API and merge them into master CSV files.

Source:   MAS API (key in env MAS_SORA_API_KEY / MAS_API_KEY, never printed)
            SORA  domestic_interest_rates_daily
            FX    exchange_rates_end_of_period_daily
Outputs:  data/history/sora_history.csv   (Date, SORA_Overnight, SORA_1M/3M/6M_Compounded)
          data/history/fx_sgd_history.csv (BREAKING CHANGE: 14 columns — keeps USDSGD, MYRSGD,
                                           EURSGD, AUD_PER_SGD, JPY_PER_SGD, CNH_PER_SGD,
                                           THB_PER_SGD, IDR_PER_SGD, TWD_PER_SGD + adds
                                           GBPSGD, HKD_PER_SGD, KRW_PER_SGD, VND_PER_SGD)
          data/history/_corrections_mas_api.csv (only when MAS revises a stored value)
Schedule: weekdays 11:23 UTC (about 7:23 PM SGT), see .github/workflows/mas_api_group.yml
"""
import json
import os
import sys
import time
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import requests

import store

OUT_DIR = os.environ.get("OUT_DIR", "data/history")
CORR_FILE = "_corrections_mas_api.csv"
BASE = "https://eservices.mas.gov.sg/apimg-gw/server/"
PAGE = 1000
MAX_PAGES = 100
TIMEOUT_SECONDS = 90
MAX_ATTEMPTS = 3

FX_DERIVED_SPECS = [
    # (target_col, source_api_key, mode, unit_scale, lo, hi)
    # mode="direct"  -> target = raw
    # mode="inv_per" -> target = unit_scale / raw  (e.g., 1 SGD = ? X)
    ("EURSGD", "eur_sgd", "direct", Decimal("1"), Decimal("0"), Decimal("100")),
    ("AUD_PER_SGD", "aud_sgd", "inv_per", Decimal("1"), Decimal("0"), Decimal("100")),
    ("JPY_PER_SGD", "jpy_sgd_100", "inv_per", Decimal("100"), Decimal("0"), Decimal("1000")),
    # Note: MAS publishes official CNY (cny_sgd_100), used here as proxy for CNH.
    ("CNH_PER_SGD", "cny_sgd_100", "inv_per", Decimal("100"), Decimal("0"), Decimal("100")),
    ("THB_PER_SGD", "thb_sgd_100", "inv_per", Decimal("100"), Decimal("0"), Decimal("1000")),
    ("IDR_PER_SGD", "idr_sgd_100", "inv_per", Decimal("100"), Decimal("0"), Decimal("100000")),
    ("TWD_PER_SGD", "twd_sgd_100", "inv_per", Decimal("100"), Decimal("0"), Decimal("1000")),
    ("GBPSGD", "gbp_sgd", "direct", Decimal("1"), Decimal("0"), Decimal("100")),
    ("HKD_PER_SGD", "hkd_sgd_100", "inv_per", Decimal("100"), Decimal("0"), Decimal("100")),
    ("KRW_PER_SGD", "krw_sgd_100", "inv_per", Decimal("100"), Decimal("0"), Decimal("10000")),
    ("VND_PER_SGD", "vnd_sgd_100", "inv_per", Decimal("100"), Decimal("0"), Decimal("100000")),
]

DATASETS = [
    {
        "name": "SORA",
        "file": "sora_history.csv",
        "key_env": "MAS_SORA_API_KEY",
        "url": BASE
        + "monthly_statistical_bulletin_non610mssql/"
        "domestic_interest_rates_daily/views/domestic_interest_rates_daily",
        "columns": [
            ("SORA_Overnight", "sora"),
            ("SORA_1M_Compounded", "comp_sora_1m"),
            ("SORA_3M_Compounded", "comp_sora_3m"),
            ("SORA_6M_Compounded", "comp_sora_6m"),
        ],
        "stale_days": 10,
        "lo": Decimal("-5"),
        "hi": Decimal("30"),
    },
    {
        "name": "FX",
        "file": "fx_sgd_history.csv",
        "key_env": "MAS_API_KEY",
        "url": BASE
        + "monthly_statistical_bulletin_non610ora/"
        "exchange_rates_end_of_period_daily/views/exchange_rates_end_of_period_daily",
        "columns": [("USDSGD", "usd_sgd"), ("MYRSGD", "myr_sgd_100")],
        "derived_columns": FX_DERIVED_SPECS,
        "stale_days": 10,
        "lo": Decimal("0"),
        "hi": Decimal("1000"),
    },
]


class JobError(Exception):
    pass


def get_page(session, key, url, start):
    """Return (rows, has_next). has_next is None when the response has no 'links' section."""
    last_err = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            r = session.get(
                url,
                params={"$start_index": start, "$count": PAGE},
                headers={"KeyId": key, "Accept": "application/json"},
                timeout=TIMEOUT_SECONDS,
            )
            if r.status_code in (401, 403):
                raise JobError(
                    f"MAS rejected the key (HTTP {r.status_code}); check the secret "
                    f"and the key's expiry date"
                )
            if r.status_code != 200:
                err = JobError(f"HTTP {r.status_code}")
                err.fatal = 400 <= r.status_code < 500 and r.status_code != 429
                raise err
            body = json.loads(r.text, parse_float=str)  # keep numbers exactly as MAS wrote them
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


def _format_decimal(val: Decimal) -> str:
    q = val.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    return format(q, "f")


def build_rows(ds, raw):
    """Turn raw API rows into {iso_date: {column: value}} (sorted later by the store)."""
    out, dupes = {}, 0
    derived_specs = ds.get("derived_columns") or []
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

        for target_col, src_key, mode, unit_scale, lo, hi in derived_specs:
            raw_v = row.get(src_key)
            raw_s = "" if raw_v is None else str(raw_v).strip()
            if raw_s == "":
                vals[target_col] = ""
                continue
            try:
                raw_dec = Decimal(raw_s)
            except InvalidOperation:
                raise JobError(f"{target_col}: non-numeric source {src_key}={raw_s!r} on {day}")
            if mode == "direct":
                converted = raw_dec
            elif mode == "inv_per":
                if raw_dec <= 0:
                    raise JobError(f"{target_col}: non-positive source {src_key}={raw_s!r} on {day}")
                converted = _format_decimal(unit_scale / raw_dec)
                converted = Decimal(converted)
            else:
                raise JobError(f"{target_col}: unknown mode {mode!r}")
            if not (lo <= converted <= hi):
                raise JobError(f"{target_col}: value {converted} on {day} outside {lo} to {hi}")
            vals[target_col] = raw_s if mode == "direct" else _format_decimal(converted)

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
        raise JobError(
            f"newest row {newest} is older than {ds['stale_days']} days "
            f"(partial result?); file not updated"
        )
    derived_cols = [c for c, *_ in (ds.get("derived_columns") or [])]
    header = ["Date"] + [c for c, _ in ds["columns"]] + derived_cols
    s = store.merge_master(OUT_DIR, ds["file"], header, new, CORR_FILE)
    mode = "SEEDED" if s["created"] else "merged"
    print(
        f"OK   {ds['file']} {mode}: {s['total']} rows, oldest {s['oldest']}, newest {s['newest']}; "
        f"source {len(new)} dates (duplicate dates in source: {dupes}); "
        f"added {s['added']}, filled {s['filled']}, corrected {s['corrected']}, "
        f"stored dates not in source (kept) {s['not_in_source']}"
    )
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
