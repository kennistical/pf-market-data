#!/usr/bin/env python3
"""Fetch recent SORA rates from the MAS API.

Source:   MAS API, domestic_interest_rates_daily
Output:   data/history/sora_recent.csv (rewritten each run, newest 30 value dates first)
Schedule: weekdays 11:23 UTC (about 7:23 PM SGT), see .github/workflows/sora.yml
The API key is read from the MAS_SORA_API_KEY environment variable and is never printed.
"""
import csv
import json
import os
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

API_URL = (
    "https://eservices.mas.gov.sg/apimg-gw/server/"
    "monthly_statistical_bulletin_non610mssql/"
    "domestic_interest_rates_daily/views/domestic_interest_rates_daily"
)
OUT_PATH = Path("data/history/sora_recent.csv")
MAX_RECENT_ROWS = 30
FETCH_COUNT = 50
FOUR_DP = Decimal("0.0001")


def format_value_date(iso_date: str) -> str:
    """Convert MAS end_of_day ('2026-11-26') -> '26-Nov-2026' (DD-Mon-YYYY)."""
    dt = datetime.strptime(iso_date.strip(), "%Y-%m-%d")
    return dt.strftime("%d-%b-%Y")


def format_pct_4dp(val: object) -> str:
    """Format numeric rate to 4 decimal places with '%' (e.g. 1.556 -> '1.5560%')."""
    if val is None:
        return ""
    text = str(val).strip().rstrip("%")
    if not text:
        return ""
    quantized = Decimal(text).quantize(FOUR_DP, rounding=ROUND_HALF_UP)
    return f"{quantized:.4f}%"


def fetch_elements(api_key, count):
    query = urlencode({"$start_index": 0, "$count": count})
    sep = "&" if "?" in API_URL else "?"
    url = f"{API_URL}{sep}{query}"
    req = Request(
        url,
        headers={
            "KeyId": api_key,
            "Accept": "application/json; charset=UTF-8",
            "User-Agent": "Mozilla/5.0",
        },
    )
    with urlopen(req, timeout=30) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    record = payload[0] if isinstance(payload, list) and payload else payload
    if not isinstance(record, dict):
        return []
    elems = record.get("elements") or []
    return [e for e in elems if isinstance(e, dict)]


def build_recent_rows(elements: list[dict], max_rows: int) -> list[list[str]]:
    by_date: dict[datetime, list[str]] = {}

    for item in elements:
        if item.get("preliminary") not in (0, "0", None):
            continue

        # Always use end_of_day (value date), never published_date
        end_of_day = str(item.get("end_of_day") or "").strip()
        if not end_of_day:
            continue

        rates = [
            format_pct_4dp(item.get("sora")),
            format_pct_4dp(item.get("comp_sora_1m")),
            format_pct_4dp(item.get("comp_sora_3m")),
            format_pct_4dp(item.get("comp_sora_6m")),
        ]
        if not any(rates):
            continue

        dt = datetime.strptime(end_of_day, "%Y-%m-%d")
        by_date[dt] = [format_value_date(end_of_day), *rates]

    sorted_rows = [row for _, row in sorted(by_date.items(), key=lambda pair: pair[0], reverse=True)]
    return sorted_rows[:max_rows]


def main() -> None:
    api_key = os.environ.get("MAS_SORA_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Missing MAS_SORA_API_KEY environment variable.")

    elements = fetch_elements(api_key, FETCH_COUNT)
    rows = build_recent_rows(elements, MAX_RECENT_ROWS)
    if not rows:
        raise RuntimeError("No populated SORA rows returned by MAS API.")

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    headers = [
        "Value_Date",
        "SORA_Overnight",
        "SORA_1M_Compounded",
        "SORA_3M_Compounded",
        "SORA_6M_Compounded",
    ]
    with OUT_PATH.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, lineterminator="\r\n")
        writer.writerow(headers)
        writer.writerows(rows)

    print(f"Wrote {len(rows)} recent rows to {OUT_PATH}")


if __name__ == "__main__":
    main()
