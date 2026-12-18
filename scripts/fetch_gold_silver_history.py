#!/usr/bin/env python3
"""Append daily Gold (XAU) and Silver (XAG) spot OHLC bars from gold-api.com to history CSVs."""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Tuple

API_BASE_URL = "https://api.gold-api.com"
EXPECTED_HEADER = ["Date", "Open", "High", "Low", "Close"]

ASSETS: List[Tuple[str, Path]] = [
    ("XAU", Path(os.environ.get("GOLD_HISTORY_CSV", "data/history/gold_usd.csv"))),
    ("XAG", Path(os.environ.get("SILVER_HISTORY_CSV", "data/history/silver_usd.csv"))),
]

DEFAULT_MAX_DAYS_PER_RUN = int(os.environ.get("GOLD_API_MAX_DAYS_PER_RUN", "4"))
DEFAULT_REQUEST_DELAY_SEC = float(os.environ.get("GOLD_API_REQUEST_DELAY_SEC", "2.0"))
DEFAULT_TIMEOUT_SEC = int(os.environ.get("GOLD_API_TIMEOUT_SEC", "20"))
PRICE_DECIMALS = {"XAU": 2, "XAG": 4}
USER_AGENT = "pf-market-data/1.0 (gold-api.com daily OHLC collector)"


class RateLimitError(RuntimeError):
    """Raised when gold-api.com returns HTTP 429."""


class AuthError(RuntimeError):
    """Raised when gold-api.com returns HTTP 401 or 403."""


def redact_secret(text: str, secret: str) -> str:
    return text.replace(secret, "***REDACTED***") if secret else text


def parse_bool_env(val: Optional[str], default: bool = False) -> bool:
    if val is None or str(val).strip() == "":
        return default
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def utc_day_bounds(day: dt.date) -> Tuple[int, int]:
    start = dt.datetime(day.year, day.month, day.day, 0, 0, 0, tzinfo=dt.timezone.utc)
    end = dt.datetime(day.year, day.month, day.day, 23, 59, 59, tzinfo=dt.timezone.utc)
    return int(start.timestamp()), int(end.timestamp())


def load_history_csv(csv_path: Path, allow_create: bool = False) -> Tuple[List[str], Dict[str, Dict[str, str]]]:
    """Load an existing CSV and fail fast on missing file or mismatched header."""
    if not csv_path.exists():
        if allow_create:
            return list(EXPECTED_HEADER), {}
        raise FileNotFoundError(
            f"{csv_path} not found. Verify GOLD_HISTORY_CSV / SILVER_HISTORY_CSV "
            "or pass --allow-create if initializing a new file."
        )

    if csv_path.stat().st_size == 0:
        if allow_create:
            return list(EXPECTED_HEADER), {}
        raise ValueError(f"{csv_path} is empty. Refusing to overwrite without --allow-create.")

    with csv_path.open("r", newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise ValueError(f"{csv_path}: CSV file has no header row.")
        header = [h.strip() for h in reader.fieldnames]
        if header != EXPECTED_HEADER:
            raise ValueError(
                f"{csv_path}: Header mismatch. Found {header}, expected {EXPECTED_HEADER}. "
                "Refusing to modify file to protect schema."
            )
        rows: Dict[str, Dict[str, str]] = {}
        for line_no, raw_row in enumerate(reader, start=2):
            date_str = (raw_row.get("Date") or "").strip()
            if not date_str:
                continue
            try:
                dt.date.fromisoformat(date_str)
            except ValueError as exc:
                raise ValueError(
                    f"{csv_path}:{line_no}: Invalid Date '{date_str}' (expected YYYY-MM-DD)."
                ) from exc
            rows[date_str] = {col: (raw_row.get(col) or "").strip() for col in EXPECTED_HEADER}
        return header, rows


def write_history_csv_atomic(csv_path: Path, header: List[str], rows: Dict[str, Dict[str, str]]) -> None:
    """Write rows sorted ascending by Date via temp file + atomic replace."""
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = csv_path.with_suffix(csv_path.suffix + ".tmp")
    with tmp_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=header, lineterminator="\n")
        writer.writeheader()
        for date_str in sorted(rows.keys()):
            writer.writerow(rows[date_str])
    os.replace(tmp_path, csv_path)


def validate_ohlc_payload(symbol: str, day: dt.date, payload: object) -> Optional[Dict[str, float]]:
    """Validate gold-api.com /ohlc/{symbol} JSON response; return float dict or None if empty."""
    if not isinstance(payload, dict):
        raise ValueError(f"{symbol} {day}: Unexpected JSON type {type(payload).__name__}.")

    keys = ("open", "high", "low", "close")
    if any(payload.get(k) is None for k in keys):
        return None

    vals: Dict[str, float] = {}
    for k in keys:
        try:
            num = float(payload[k])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{symbol} {day}: Non-numeric '{k}'={payload.get(k)!r}.") from exc
        if not math.isfinite(num) or num <= 0:
            raise ValueError(f"{symbol} {day}: Out-of-range '{k}'={num}.")
        vals[k] = num

    if vals["low"] > vals["high"]:
        raise ValueError(f"{symbol} {day}: low ({vals['low']}) > high ({vals['high']}).")
    if not (vals["low"] <= vals["open"] <= vals["high"]):
        raise ValueError(
            f"{symbol} {day}: open ({vals['open']}) outside [low={vals['low']}, high={vals['high']}]."
        )
    if not (vals["low"] <= vals["close"] <= vals["high"]):
        raise ValueError(
            f"{symbol} {day}: close ({vals['close']}) outside [low={vals['low']}, high={vals['high']}]."
        )
    return vals


def fetch_daily_ohlc(
    symbol: str, day: dt.date, api_key: str, timeout: int = DEFAULT_TIMEOUT_SEC
) -> Optional[Dict[str, float]]:
    start_ts, end_ts = utc_day_bounds(day)
    params = urllib.parse.urlencode({"startTimestamp": start_ts, "endTimestamp": end_ts})
    url = f"{API_BASE_URL}/ohlc/{urllib.parse.quote(symbol)}?{params}"
    req = urllib.request.Request(
        url,
        headers={
            "x-api-key": api_key,
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        safe_body = redact_secret(err_body, api_key)
        if exc.code == 429:
            raise RateLimitError(f"HTTP 429 rate-limited on {symbol} {day}: {safe_body}") from exc
        if exc.code in (401, 403):
            raise AuthError(f"HTTP {exc.code} auth error on {symbol} {day}: {safe_body}") from exc
        if exc.code == 404:
            print(f"  NOTE {symbol} {day}: HTTP 404 (no OHLC data returned); skipping.")
            return None
        raise RuntimeError(f"HTTP {exc.code} on {symbol} {day}: {safe_body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(redact_secret(f"Network error on {symbol} {day}: {exc}", api_key)) from exc

    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"{symbol} {day}: Invalid JSON response: {redact_secret(body[:200], api_key)}"
        ) from exc

    return validate_ohlc_payload(symbol, day, payload)


def determine_target_dates(
    existing_rows: Dict[str, Dict[str, str]],
    last_completed_utc: dt.date,
    explicit_date: Optional[dt.date],
    include_weekends: bool,
    max_days: int,
) -> List[dt.date]:
    if explicit_date is not None:
        if explicit_date > last_completed_utc:
            print(f"  NOTE: Requested date {explicit_date} is not yet a completed UTC day; skipping.")
            return []
        return [explicit_date]

    if not existing_rows:
        return [last_completed_utc] if (include_weekends or last_completed_utc.weekday() < 5) else []

    latest_existing = dt.date.fromisoformat(max(existing_rows.keys()))
    candidates: List[dt.date] = []
    cur = latest_existing + dt.timedelta(days=1)
    while cur <= last_completed_utc:
        if include_weekends or cur.weekday() < 5:
            candidates.append(cur)
        cur += dt.timedelta(days=1)
    return candidates[:max_days]


def main() -> int:
    parser = argparse.ArgumentParser(description="Append daily XAU/XAG OHLC from gold-api.com to CSVs.")
    parser.add_argument("--date", default="", help="Optional specific completed UTC date (YYYY-MM-DD).")
    parser.add_argument(
        "--max-days",
        type=int,
        default=DEFAULT_MAX_DAYS_PER_RUN,
        help="Max missing days per asset per run (default 4 -> max 8 calls/run).",
    )
    parser.add_argument(
        "--include-weekends",
        action="store_true",
        default=parse_bool_env(os.environ.get("GOLD_API_INCLUDE_WEEKENDS"), False),
        help="Include Saturday/Sunday UTC dates when catching up.",
    )
    parser.add_argument("--overwrite", action="store_true", help="Allow overwriting an existing row with --date.")
    parser.add_argument("--allow-create", action="store_true", help="Create CSV if missing instead of failing.")
    parser.add_argument("--dry-run", action="store_true", help="Preview planned calls without fetching or writing.")
    args = parser.parse_args()

    api_key = (os.environ.get("GOLD_API_COM_KEY") or "").strip()
    if not api_key and not args.dry_run:
        print("ERROR: GOLD_API_COM_KEY environment variable is not set.", file=sys.stderr)
        return 1

    explicit_date: Optional[dt.date] = None
    if args.date.strip():
        explicit_date = dt.date.fromisoformat(args.date.strip())

    now_utc = dt.datetime.now(dt.timezone.utc)
    last_completed_utc = (now_utc - dt.timedelta(days=1)).date()
    print(f"UTC now: {now_utc.strftime('%Y-%m-%d %H:%M:%SZ')} | Last completed UTC day: {last_completed_utc.isoformat()}")

    if args.max_days < 1:
        print("ERROR: --max-days must be >= 1.", file=sys.stderr)
        return 1

    # Validate all target CSVs before spending any API quota
    loaded: Dict[str, Tuple[Path, List[str], Dict[str, Dict[str, str]], List[dt.date]]] = {}
    total_calls = 0
    for symbol, csv_path in ASSETS:
        header, rows = load_history_csv(csv_path, allow_create=args.allow_create)
        targets = determine_target_dates(rows, last_completed_utc, explicit_date, args.include_weekends, args.max_days)
        if explicit_date is not None and explicit_date.isoformat() in rows and not args.overwrite:
            print(f"{symbol}: {explicit_date} already exists in {csv_path}; pass --overwrite to replace.")
            targets = []
        latest_str = max(rows.keys()) if rows else "NONE"
        print(f"{symbol} -> {csv_path} (rows={len(rows)}, latest={latest_str}, planned={[d.isoformat() for d in targets]})")
        loaded[symbol] = (csv_path, header, rows, targets)
        total_calls += len(targets)

    if total_calls == 0:
        print("All history CSVs are already up to date. 0 API calls needed.")
        return 0

    if args.dry_run:
        print(f"DRY RUN: Would make {total_calls} API call(s). Exiting without changes.")
        return 0

    if total_calls > 10:
        print(
            f"WARN: Planned {total_calls} API call(s) exceeds the 10 req/hr free-tier limit.",
            file=sys.stderr,
        )

    calls_made = 0
    had_error = False
    rate_limited = False

    for symbol, _ in ASSETS:
        if rate_limited:
            break
        csv_path, header, rows, targets = loaded[symbol]
        if not targets:
            continue

        added = 0
        decimals = PRICE_DECIMALS.get(symbol, 4)
        for day in targets:
            if calls_made > 0 and DEFAULT_REQUEST_DELAY_SEC > 0:
                time.sleep(DEFAULT_REQUEST_DELAY_SEC)
            calls_made += 1
            try:
                ohlc = fetch_daily_ohlc(symbol, day, api_key)
            except RateLimitError as exc:
                print(f"ERROR: {redact_secret(str(exc), api_key)}", file=sys.stderr)
                had_error = True
                rate_limited = True
                break
            except AuthError as exc:
                print(f"ERROR: {redact_secret(str(exc), api_key)}", file=sys.stderr)
                return 1
            except Exception as exc:
                print(f"ERROR: {redact_secret(str(exc), api_key)}", file=sys.stderr)
                had_error = True
                continue

            if ohlc is None:
                print(f"  SKIP {symbol} {day.isoformat()}: no OHLC values returned (missing remains missing).")
                continue

            d_str = day.isoformat()
            new_row = {
                "Date": d_str,
                "Open": f"{ohlc['open']:.{decimals}f}",
                "High": f"{ohlc['high']:.{decimals}f}",
                "Low": f"{ohlc['low']:.{decimals}f}",
                "Close": f"{ohlc['close']:.{decimals}f}",
            }

            prev_dates = [k for k in rows.keys() if k < d_str]
            if prev_dates:
                prev_key = max(prev_dates)
                prev = rows[prev_key]
                if all(new_row[k] == prev.get(k) for k in ("Open", "High", "Low", "Close")):
                    print(f"  NOTE {symbol} {d_str}: OHLC identical to {prev_key} (check if holiday/closed).")

            rows[d_str] = new_row
            added += 1
            print(
                f"  OK {symbol} {d_str}: O={new_row['Open']} H={new_row['High']} "
                f"L={new_row['Low']} C={new_row['Close']}"
            )

        if added > 0:
            write_history_csv_atomic(csv_path, header, rows)
            print(f"Saved {csv_path}: +{added} row(s) (total={len(rows)}).")

    print(f"Completed with {calls_made} API call(s).")
    return 1 if had_error else 0


if __name__ == "__main__":
    sys.exit(main())
