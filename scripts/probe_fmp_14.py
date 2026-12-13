import datetime as dt
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

BASE_URL = "https://financialmodelingprep.com/stable/historical-price-eod/light"

CANDIDATES = [
    ("DXY", "DX-Y.NYB"),
    ("DJI", "^DJI"),
    ("S&P500", "^GSPC"),
    ("NASDAQ", "^IXIC"),
    ("STI", "^STI"),
    ("KLSE", "^KLSE"),
    ("JKT", "^JKSE"),
    ("TAIEX", "^TWII"),
    ("BTC", "BTCUSD"),
    ("ETH", "ETHUSD"),
    ("XAUUSD", "XAUUSD"),
    ("XAGUSD", "XAGUSD"),
    ("Brent", "BZUSD"),
    ("WTI", "CLUSD"),
]


def probe_symbol(api_key: str, symbol: str, date_from: str, date_to: str) -> dict:
    params = urllib.parse.urlencode(
        {
            "symbol": symbol,
            "from": date_from,
            "to": date_to,
            "apikey": api_key,
        }
    )
    url = f"{BASE_URL}?{params}"
    req = urllib.request.Request(url, headers={"User-Agent": "pf-market-data-probe/1.0"})

    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            status = resp.getcode()
            raw_text = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        return {
            "status": f"HTTP {exc.code}",
            "rows": 0,
            "min_date": "-",
            "max_date": "-",
            "latest_price": "-",
            "note": body[:140].replace("\n", " "),
        }
    except Exception as exc:
        return {
            "status": "ERR",
            "rows": 0,
            "min_date": "-",
            "max_date": "-",
            "latest_price": "-",
            "note": str(exc)[:140].replace("\n", " "),
        }

    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError:
        return {
            "status": f"HTTP {status} (Non-JSON)",
            "rows": 0,
            "min_date": "-",
            "max_date": "-",
            "latest_price": "-",
            "note": raw_text[:140].replace("\n", " "),
        }

    if isinstance(payload, dict):
        msg = (
            payload.get("Error Message")
            or payload.get("message")
            or json.dumps(payload)[:140]
        )
        return {
            "status": f"HTTP {status} (Msg)",
            "rows": 0,
            "min_date": "-",
            "max_date": "-",
            "latest_price": "-",
            "note": str(msg)[:140].replace("\n", " "),
        }

    if not isinstance(payload, list) or len(payload) == 0:
        return {
            "status": f"HTTP {status} (Empty)",
            "rows": 0,
            "min_date": "-",
            "max_date": "-",
            "latest_price": "-",
            "note": "No records in window",
        }

    dated_rows = [r for r in payload if isinstance(r, dict) and r.get("date")]
    dated_rows.sort(key=lambda r: str(r["date"]))

    if not dated_rows:
        return {
            "status": f"HTTP {status} (NoDate)",
            "rows": len(payload),
            "min_date": "-",
            "max_date": "-",
            "latest_price": "-",
            "note": str(payload[0])[:140],
        }

    min_date = str(dated_rows[0]["date"])
    max_date = str(dated_rows[-1]["date"])
    latest_price = dated_rows[-1].get("price", dated_rows[-1].get("close", "-"))

    return {
        "status": f"HTTP {status} (OK)",
        "rows": len(dated_rows),
        "min_date": min_date,
        "max_date": max_date,
        "latest_price": latest_price,
        "note": "Valid series",
    }


def main() -> int:
    api_key = os.environ.get("FMP_API_KEY", "").strip()
    if not api_key:
        print("ERROR: FMP_API_KEY environment variable is missing or empty.")
        return 1

    today_utc = dt.datetime.now(dt.timezone.utc).date()
    date_to = today_utc.isoformat()
    date_from = (today_utc - dt.timedelta(days=14)).isoformat()

    print(f"Probing {len(CANDIDATES)} FMP candidates for window {date_from} to {date_to} (1 API call each)...")
    print("-" * 105)
    print(f"{'Label':<8} {'Symbol':<10} {'Status':<18} {'Rows':<5} {'Min Date':<11} {'Max Date':<11} {'Latest':<10} {'Note'}")
    print("-" * 105)

    calls_used = 0
    for label, symbol in CANDIDATES:
        calls_used += 1
        res = probe_symbol(api_key, symbol, date_from, date_to)
        print(
            f"{label:<8} {symbol:<10} {res['status']:<18} {str(res['rows']):<5} "
            f"{res['min_date']:<11} {res['max_date']:<11} {str(res['latest_price']):<10} {res['note']}"
        )

    print("-" * 105)
    print(f"Total FMP API calls made in this run: {calls_used} / 250 daily limit")
    return 0


if __name__ == "__main__":
    sys.exit(main())
