#!/usr/bin/env python3
"""Fetch daily FTSE ST All-Share REIT index (FT Markets/LSEG via ftgo) and
SRT.SI / CLR.SI / ES3.SI (Yahoo Finance) into data/history/S-REIT.csv.

Seeds data/history/S-REIT.csv from data/bootstrap/S-REIT.csv on first run
(preserving exact column names, converting BOM/CRLF to clean UTF-8 LF), then
merges recent trading days via scripts/store.py without deleting history.

Outputs:
  data/history/S-REIT.csv
  data/history/_corrections_sreit.csv  (only when stored values change)

Schedule: Mon-Fri 10:37 UTC (18:37 SGT), see .github/workflows/fetch_sreit.yml
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
import time
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Dict
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import store  # noqa: E402

BOOTSTRAP_DIR = Path(os.environ.get("BOOTSTRAP_DIR", REPO_ROOT / "data" / "bootstrap"))
HISTORY_DIR = Path(os.environ.get("HISTORY_DIR", REPO_ROOT / "data" / "history"))

CSV_FILE = "S-REIT.csv"
CORRECTIONS_FILE = "_corrections_sreit.csv"

# Exact header matching data/bootstrap/S-REIT.csv (note capital 'I' in 'Index')
HEADER = [
    "Date",
    "FTSE ST REIT Index close",
    "SRT close",
    "SRT adj close",
    "CLR close",
    "CLR adj close",
    "ES3 close",
    "ES3 adj close",
]
VALUE_COLS = HEADER[1:]

FTSE_XID = "962960043"
ETFS = [("SRT.SI", "SRT"), ("CLR.SI", "CLR"), ("ES3.SI", "ES3")]
INCEPT = {
    "INDEX": date(2025, 2, 5),
    "SRT": date(2021, 11, 18),
    "CLR": date(2017, 11, 1),
    "ES3": date(2008, 1, 2),
}
PLACES = {
    "FTSE ST REIT Index close": 2,
    "SRT close": 3,
    "SRT adj close": 4,
    "CLR close": 3,
    "CLR adj close": 4,
    "ES3 close": 3,
    "ES3 adj close": 4,
}

CUTOFF_HOUR_SGT = 18
DEFAULT_LOOKBACK_DAYS = 30
SGT = ZoneInfo("Asia/Singapore")


def retry(fn, label: str, tries: int = 3):
    for i in range(1, tries + 1):
        try:
            return fn()
        except Exception as exc:
            if i == tries:
                raise
            print(f"  {label}: {type(exc).__name__} ({exc}) - retry {i}/{tries - 1}")
            time.sleep(2 ** i)


def seed_and_normalize_history() -> None:
    """Seed data/history/S-REIT.csv from data/bootstrap/ if missing; normalize BOM/CRLF."""
    hist_path = HISTORY_DIR / CSV_FILE
    boot_path = BOOTSTRAP_DIR / CSV_FILE

    if not hist_path.exists():
        if not boot_path.exists():
            print(f"No seed file at {boot_path}; starting {hist_path} fresh from sources.")
            return
        raw_text = boot_path.read_text(encoding="utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        rows = list(csv.reader(raw_text.splitlines()))
        if not rows or rows[0] != HEADER:
            raise RuntimeError(
                f"{boot_path}: header mismatch.\n  got:      {rows[0] if rows else []}\n  expected: {HEADER}"
            )
        HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        tmp_path = hist_path.with_suffix(".csv.tmp")
        with tmp_path.open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f, lineterminator="\n")
            writer.writerows(rows)
        os.replace(tmp_path, hist_path)
        print(f"Seeded {hist_path} from {boot_path} ({len(rows) - 1} data rows).")
        return

    raw_bytes = hist_path.read_bytes()
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    has_cr = b"\r" in raw_bytes
    text = raw_bytes.decode("utf-8-sig")
    rows = list(csv.reader(text.replace("\r\n", "\n").replace("\r", "\n").splitlines()))
    if not rows or rows[0] != HEADER:
        raise RuntimeError(
            f"{hist_path}: header mismatch.\n  got:      {rows[0] if rows else []}\n  expected: {HEADER}"
        )
    if has_bom or has_cr:
        tmp_path = hist_path.with_suffix(".csv.tmp")
        with tmp_path.open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f, lineterminator="\n")
            writer.writerows(rows)
        os.replace(tmp_path, hist_path)
        print(f"Normalized {hist_path} (removed BOM/CR).")


def clean_index(df: pd.DataFrame) -> pd.DataFrame:
    idx = pd.to_datetime(df.index)
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    df = df.copy()
    df.index = idx.normalize()
    return df[~df.index.duplicated(keep="last")]


def fmt_dec(val, places: int) -> str:
    if pd.isna(val):
        return ""
    quant = Decimal("10") ** (-places)
    return str(Decimal(str(float(val))).quantize(quant, rounding=ROUND_HALF_UP))


def fetch_ftse_reit(start_date: date, end_date: date) -> pd.DataFrame:
    from ftgo import get_historical_prices

    def _pull():
        ix = get_historical_prices(
            FTSE_XID,
            start_date.strftime("%d%m%Y"),
            end_date.strftime("%d%m%Y"),
        )
        if ix is None or len(ix) == 0:
            raise ValueError("no rows returned")
        return ix

    ix = retry(_pull, "INDEX")
    ix.columns = [str(c).strip().title() for c in ix.columns]
    if "Date" not in ix.columns:
        ix = ix.reset_index()
        ix.columns = [str(c).strip().title() for c in ix.columns]
    ix["Date"] = pd.to_datetime(ix["Date"], dayfirst=True, errors="coerce")
    ix["Close"] = pd.to_numeric(ix["Close"].astype(str).str.replace(",", "", regex=False), errors="coerce")
    ix = ix.dropna(subset=["Date", "Close"])
    if ix.empty:
        raise ValueError("no valid Date/Close rows after parsing")
    return clean_index(ix.set_index("Date")[["Close"]].rename(columns={"Close": VALUE_COLS[0]}))


def fetch_etf(ticker: str, prefix: str, start_date: date, end_date: date) -> pd.DataFrame:
    def _pull():
        d = yf.download(
            ticker,
            start=start_date,
            end=end_date + timedelta(days=1),
            auto_adjust=False,
            progress=False,
            threads=False,
        )
        if d is None or d.empty:
            raise ValueError("no rows returned")
        return d

    d = retry(_pull, prefix)
    if isinstance(d.columns, pd.MultiIndex):
        d.columns = d.columns.get_level_values(0)
    if "Close" not in d.columns:
        raise ValueError(f"{ticker}: missing 'Close' column (got {list(d.columns)})")
    close_s = pd.to_numeric(d["Close"], errors="coerce")
    adj_s = pd.to_numeric(d["Adj Close"], errors="coerce") if "Adj Close" in d.columns else pd.Series(float("nan"), index=d.index)
    out = pd.DataFrame({f"{prefix} close": close_s, f"{prefix} adj close": adj_s}, index=d.index)
    out = out.dropna(subset=[f"{prefix} close"])
    if out.empty:
        raise ValueError(f"{ticker}: no valid Close rows after parsing")
    return clean_index(out)


def parse_args() -> argparse.Namespace:
    env_lb = os.environ.get("SREIT_LOOKBACK_DAYS", str(DEFAULT_LOOKBACK_DAYS)).strip()
    default_lb = int(env_lb) if env_lb.isdigit() and int(env_lb) >= 1 else DEFAULT_LOOKBACK_DAYS
    parser = argparse.ArgumentParser(description="Fetch daily S-REIT and ES3 history.")
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=default_lb,
        help="Calendar days to look back from latest finished SGX session (default: 30).",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.lookback_days < 1:
        raise SystemExit("--lookback-days must be >= 1")

    now_sgt = datetime.now(SGT)
    end_date = now_sgt.date() if now_sgt.hour >= CUTOFF_HOUR_SGT else now_sgt.date() - timedelta(days=1)
    start_date = end_date - timedelta(days=args.lookback_days)

    print(f"Run time SGT : {now_sgt.strftime('%a %d %b %Y %H:%M')}")
    print(f"Fetch window : {start_date.isoformat()} -> {end_date.isoformat()} (lookback={args.lookback_days}d)")
    if now_sgt.hour < CUTOFF_HOUR_SGT:
        print(f"Note         : today's SGX session held back until {CUTOFF_HOUR_SGT}:00 SGT.")

    seed_and_normalize_history()

    frames: Dict[str, pd.DataFrame] = {}
    failed_sources = []

    try:
        eff_ix = max(start_date, INCEPT["INDEX"])
        if eff_ix <= end_date:
            frames["INDEX"] = fetch_ftse_reit(eff_ix, end_date)
            print(f"INDEX  OK  {len(frames['INDEX'])} rows")
    except Exception as exc:
        msg = f"INDEX (FT Markets/ftgo) failed: {type(exc).__name__}: {exc}"
        print(f"::warning::{msg}")
        failed_sources.append("INDEX")

    for ticker, name in ETFS:
        try:
            eff_start = max(start_date, INCEPT[name])
            if eff_start <= end_date:
                frames[name] = fetch_etf(ticker, name, eff_start, end_date)
                print(f"{name:<6} OK  {len(frames[name])} rows")
        except Exception as exc:
            msg = f"{name} ({ticker}) failed: {type(exc).__name__}: {exc}"
            print(f"::warning::{msg}")
            failed_sources.append(name)

    if not frames:
        print("::error::All sources failed; aborting without modifying S-REIT.csv.")
        return 1

    combined = pd.concat(frames.values(), axis=1).reindex(columns=VALUE_COLS)
    combined = combined[(combined.index.day_of_week < 5) & (combined.index <= pd.Timestamp(end_date))]
    combined = combined.dropna(how="all").sort_index(ascending=False)

    new_rows: Dict[str, Dict[str, str]] = {}
    blank_notes = []
    for ts, row in combined.iterrows():
        d_iso = ts.strftime("%Y-%m-%d")
        rec = {}
        for col in VALUE_COLS:
            formatted = fmt_dec(row[col], PLACES[col])
            rec[col] = formatted
            if formatted == "":
                blank_notes.append(f"{d_iso}:{col}")
        new_rows[d_iso] = rec

    if not new_rows:
        print("::warning::No weekday rows returned in the fetch window.")
        return 0

    summary = store.merge_master(
        str(HISTORY_DIR),
        CSV_FILE,
        HEADER,
        new_rows,
        CORRECTIONS_FILE,
    )

    print(
        f"Merged {CSV_FILE}: created={summary['created']}, total={summary['total']}, "
        f"added={summary['added']}, filled={summary['filled']}, "
        f"corrected={summary['corrected']}, changed={summary['changed']}, "
        f"range={summary['oldest']}..{summary['newest']}"
    )

    if blank_notes:
        print(f"Blank cells in window (never filled/overwritten, count={len(blank_notes)}): {', '.join(blank_notes[:12])}")
        if len(blank_notes) > 12:
            print(f"  ... and {len(blank_notes) - 12} more")

    wdays = [d.strftime("%Y-%m-%d") for d in pd.bdate_range(combined.index.min(), combined.index.max())]
    missing_wdays = [d for d in wdays if d not in new_rows]
    if missing_wdays:
        print(f"Weekdays with no print in window (SGX holiday or source gap): {', '.join(missing_wdays)}")

    if failed_sources:
        print(f"::warning::Partial source failure ({', '.join(failed_sources)}); successful series were still merged.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
