#!/usr/bin/env python3
"""One-off source probe: can a GitHub runner reach the MAS / SingStat data sources?

Read-only. Writes no files and commits nothing. Run it manually from the Actions tab
(workflow: Probe sources) and paste the log back to your PM. Needs no secrets.
"""
import re
import sys

import requests

UA = {"User-Agent": "Mozilla/5.0 (pf-market-data source probe)"}
TIMEOUT = 30

MAS_DAILY = "https://eservices.mas.gov.sg/Statistics/fdanet/SgsBenchmarkIssuePrices.aspx"
MAS_HIST = "https://eservices.mas.gov.sg/statistics/fdanet/BenchmarkPricesAndYields.aspx"
SS_META = "https://tablebuilder.singstat.gov.sg/api/table/metadata/M213751"
SS_DATA = "https://tablebuilder.singstat.gov.sg/api/table/tabledata/M213751"

DATE_ROW = re.compile(r"\b\d{2} [A-Z][a-z]{2} 20\d{2}\b[^A-Za-z]{5,}")


def get(label, url, **kw):
    try:
        r = requests.get(url, headers=UA, timeout=TIMEOUT, **kw)
        print(f"[{label}] HTTP {r.status_code}, {len(r.content)} bytes")
        return r
    except requests.RequestException as e:
        print(f"[{label}] FAILED {type(e).__name__}: {e}")
        return None


def probe_singstat():
    r = get("SingStat metadata", SS_META)
    if r is not None and r.status_code == 200:
        try:
            rec = r.json()["Data"]["records"]
            print(f"   title: {rec.get('title')}")
            print(f"   period: {rec.get('startPeriod')} to {rec.get('endPeriod')}, "
                  f"last updated {rec.get('dataLastUpdated')}")
            print(f"   series 1: {rec['row'][0].get('rowText')} ({rec['row'][0].get('uoM')})")
        except Exception as e:
            print(f"   could not parse JSON: {type(e).__name__}: {e}")
    r = get("SingStat tabledata", SS_DATA, params={"seriesNoORrowNo": "1", "timeFilter": "2026"})
    if r is not None and r.status_code == 200:
        try:
            cols = r.json()["Data"]["row"][0]["columns"]
            print(f"   {len(cols)} observations for 2026, last 3: "
                  f"{[(c['key'], c['value']) for c in cols[-3:]]}")
        except Exception as e:
            print(f"   could not parse JSON: {type(e).__name__}: {e}")


def probe_mas():
    r = get("MAS daily SGS benchmark page", MAS_DAILY)
    if r is not None and r.status_code == 200:
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", r.text))
        print(f"   contains 'Closing Levels': {'Closing Levels' in text}")
        rows = DATE_ROW.findall(text)
        print(f"   date rows found: {len(rows)}")
        for row in rows[:3]:
            print(f"   {row.strip()}")
        if not rows:
            print(f"   page start: {text[:200]!r}")
    r = get("MAS historical SGS benchmark page", MAS_HIST)
    if r is not None and r.status_code == 200:
        print(f"   has form field __VIEWSTATE: {'__VIEWSTATE' in r.text}")


def main():
    probe_singstat()
    probe_mas()
    print("Probe finished (this step never fails; read the lines above).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
