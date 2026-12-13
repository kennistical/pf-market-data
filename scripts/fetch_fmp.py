#!/usr/bin/env python3
"""Seed crypto_price_history.csv from bootstrap CSVs and merge daily FMP prices.

Metadata: Daily closing prices for BTC and ETH (one row per Date, newest first).
Bootstrap: data/bootstrap/BTCUSD.csv, data/bootstrap/ETHUSD.csv (optional seed inputs)
Source:    https://financialmodelingprep.com/stable/historical-price-eod/light
Key:       FMP API key read from environment variable FMP_API_KEY
Output:    data/history/crypto_price_history.csv (default OUT_DIR=data/history)
Columns:   Date,BTC,ETH (keyed by Date via store.merge_master)
"""

import csv
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

import requests

import store

FMP_LIGHT_URL = "https://financialmodelingprep.com/stable/historical-price-eod/light"
BOOTSTRAP_DIR = os.environ.get("BOOTSTRAP_DIR", "data/bootstrap")
OUT_DIR = os.environ.get("OUT_DIR", "data/history")
OUT_FILE = "crypto_price_history.csv"
CORR_FILE = "_corrections_fmp.csv"
API_KEY = os.environ.get("FMP_API_KEY", "").strip()

HEADER = ["Date", "BTC", "ETH"]

TIMEOUT_SECONDS = 30
MAX_ATTEMPTS = 3
DEFAULT_LOOKBACK_DAYS = 14

SYMBOLS = [
    {
        "symbol": "BTCUSD",
        "column": "BTC",
        "bootstrap_file": "BTCUSD.csv",
        "stale_days": 3,
        "lo": Decimal("0.001"),
        "hi": Decimal("5000000"),
    },
    {
        "symbol": "ETHUSD",
        "column": "ETH",
        "bootstrap_file": "ETHUSD.csv",
        "stale_days": 3,
        "lo": Decimal("0.001"),
        "hi": Decimal("250000"),
    },
]


class JobError(Exception):
    pass


def redact(text):
    """Never allow FMP_API_KEY to appear in logs or exceptions."""
    s = str(text)
    return s.replace(API_KEY, "***") if API_KEY else s


def parse_obs_date(raw_date):
    if not isinstance(raw_date, str):
        raise JobError(f"non-string date field: {raw_date!r}")
    s = raw_date.strip()
    try:
        d = datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError as exc:
        raise JobError(f"invalid ISO date {s!r}") from exc
    if d.isoformat() != s:
        raise JobError(f"non-canonical date string {s!r}")
    return d


def check_values(cfg, series_map):
    symbol = cfg["symbol"]
    for obs_date, val_str in series_map.items():
        try:
            num = Decimal(val_str)
        except InvalidOperation as exc:
            raise JobError(f"{symbol}: non-numeric price {val_str!r} on {obs_date}") from exc
        if not num.is_finite() or not (cfg["lo"] <= num <= cfg["hi"]):
            raise JobError(
                f"{symbol}: price {val_str} on {obs_date} outside bounds [{cfg['lo']}, {cfg['hi']}]"
            )


def load_bootstrap_symbol(cfg):
    """Read optional bootstrap CSV and return {date: close_str} without fabricating rows."""
    bfile = cfg.get("bootstrap_file")
    if not bfile:
        return {}
    path = os.path.join(BOOTSTRAP_DIR, bfile)
    if not os.path.exists(path):
        return {}

    symbol = cfg["symbol"]
    out = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise JobError(f"{path}: missing CSV header")
        col_map = {name.strip().lower(): name for name in reader.fieldnames if name}
        date_col = col_map.get("date")
        close_col = col_map.get("close")
        if not date_col or not close_col:
            raise JobError(
                f"{path}: expected 'Date' and 'Close' columns, found {reader.fieldnames}"
            )
        for row in reader:
            raw_d = (row.get(date_col) or "").strip()
            raw_c = (row.get(close_col) or "").strip()
            if not raw_d or raw_c == "" or raw_c.lower() in ("nan", "null", "none", "."):
                continue
            obs_date = parse_obs_date(raw_d)
            out[obs_date] = raw_c

    check_values(cfg, out)
    return out


def fetch_symbol(session, symbol, from_date=None, to_date=None):
    """Return {date: price_str} for one FMP symbol using /stable/historical-price-eod/light."""
    params = {
        "symbol": symbol,
        "apikey": API_KEY,
    }
    if from_date is not None:
        params["from"] = from_date.isoformat()
    if to_date is not None:
        params["to"] = to_date.isoformat()

    last_err = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            resp = session.get(FMP_LIGHT_URL, params=params, timeout=TIMEOUT_SECONDS)
            if resp.status_code != 200:
                detail = ""
                try:
                    body = resp.json()
                    if isinstance(body, dict):
                        detail = str(
                            body.get("Error Message")
                            or body.get("error_message")
                            or body.get("message")
                            or ""
                        ).strip()
                except ValueError:
                    detail = resp.text.strip()[:200]
                err = JobError(f"{symbol}: HTTP {resp.status_code} {detail}".strip())
                err.fatal = 400 <= resp.status_code < 500 and resp.status_code != 429
                raise err

            payload = resp.json()
            records = None
            if isinstance(payload, list):
                records = payload
            elif isinstance(payload, dict):
                if isinstance(payload.get("historical"), list):
                    records = payload["historical"]
                elif isinstance(payload.get("data"), list):
                    records = payload["data"]

            if records is None:
                raise JobError(f"{symbol}: unexpected response shape {type(payload).__name__}")

            out = {}
            for item in records:
                if not isinstance(item, dict):
                    raise JobError(f"{symbol}: non-object row in response: {item!r}")
                obs_date = parse_obs_date(item.get("date", ""))
                raw_price = item.get("price")
                if raw_price is None or str(raw_price).strip() == "":
                    continue
                out[obs_date] = str(raw_price).strip()

            if not out:
                raise JobError(f"{symbol}: no valid price observations returned")
            return out
        except (requests.RequestException, ValueError, KeyError, TypeError, JobError) as exc:
            last_err = redact(f"{type(exc).__name__}: {exc}")
            if getattr(exc, "fatal", False):
                break
            if attempt < MAX_ATTEMPTS:
                time.sleep(5 * attempt)

    raise JobError(f"{symbol} failed after retries ({last_err})")


def main():
    if not API_KEY:
        sys.exit(
            "FMP_API_KEY is missing. Add FMP_API_KEY to repository secrets and pass it in the workflow env."
        )

    lookback_raw = os.environ.get("FMP_LOOKBACK_DAYS", str(DEFAULT_LOOKBACK_DAYS)).strip()
    try:
        lookback_days = max(1, int(lookback_raw))
    except ValueError:
        lookback_days = DEFAULT_LOOKBACK_DAYS

    today_utc = datetime.now(timezone.utc).date()
    wide_rows = {}
    errors = []

    def ensure_date_entry(d_iso):
        if d_iso not in wide_rows:
            wide_rows[d_iso] = {"BTC": "", "ETH": ""}
        return wide_rows[d_iso]

    with requests.Session() as session:
        session.headers.update({"User-Agent": "pf-market-data/1.0"})

        for cfg in SYMBOLS:
            sym = cfg["symbol"]
            col = cfg["column"]
            try:
                boot_map = load_bootstrap_symbol(cfg)
                if boot_map:
                    for obs_date, close_str in boot_map.items():
                        ensure_date_entry(obs_date.isoformat())[col] = close_str
                    latest_boot = max(boot_map)
                    from_date = min(
                        today_utc - timedelta(days=lookback_days),
                        latest_boot - timedelta(days=2),
                    )
                    print(
                        f"BOOT OK {sym} -> {col}: {len(boot_map)} rows ({min(boot_map)} to {latest_boot})"
                    )
                else:
                    from_date = today_utc - timedelta(days=lookback_days)
                    print(f"BOOT SKIP {sym}: no bootstrap CSV found; fetching lookback from {from_date}")

                fmp_map = fetch_symbol(session, sym, from_date=from_date, to_date=today_utc)
                check_values(cfg, fmp_map)

                newest = max(fmp_map)
                if newest < date.today() - timedelta(days=cfg["stale_days"]):
                    raise JobError(
                        f"{sym}: newest FMP observation {newest} is older than {cfg['stale_days']} days"
                    )

                for obs_date, price_str in fmp_map.items():
                    ensure_date_entry(obs_date.isoformat())[col] = price_str

                print(
                    f"FMP  OK {sym} -> {col}: {len(fmp_map)} rows ({min(fmp_map)} to {max(fmp_map)})"
                )
            except JobError as exc:
                errors.append(f"{sym}: {redact(exc)}")
                print(f"FAIL {sym}: {redact(exc)}")

    if errors or not wide_rows:
        sys.exit(
            f"Aborted writing {OUT_FILE} due to fetch/validation errors: "
            + ("; ".join(errors) if errors else "no rows fetched")
        )

    try:
        summary = store.merge_master(OUT_DIR, OUT_FILE, HEADER, wide_rows, CORR_FILE)
    except store.StoreError as exc:
        sys.exit(f"FAIL store merge for {OUT_FILE}: {redact(exc)}")

    mode = "SEEDED" if summary["created"] else "merged"
    print(
        f"OK   {OUT_FILE} {mode}: {summary['total']} rows, "
        f"oldest {summary['oldest']}, newest {summary['newest']}; "
        f"added {summary['added']}, filled {summary['filled']}, "
        f"corrected {summary['corrected']}, "
        f"stored dates not in source (kept) {summary['not_in_source']}"
    )
    if summary["corrected"]:
        print(f"     NOTE {summary['corrected']} stored value(s) updated; see {CORR_FILE}")


if __name__ == "__main__":
    main()
