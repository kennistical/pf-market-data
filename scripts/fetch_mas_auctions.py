#!/usr/bin/env python3
# Keep the Singapore T-bill and SGS (Market Development) bond AUCTION history up to date.
#
# Source:   MAS statistics API (public, no key)
#           https://eservices.mas.gov.sg/statistics/api/v1/bondsandbills/m/listauctionbondsandbills
# Master:   data/history/sg_auctions.csv  one row per auction, key = (Auction_Date, Issue_Code).
#           Columns follow the "SG Govt. Sec. Historical Yields" tab of PF.xlsx. Term_At_Auction is
#           in DAYS for T-bills (182 = 6M, 364 = 1Y) and in YEARS for SGS (MD) bonds (2, 5, 7 ...).
# Derived:  data/history/sg_auction_yields.csv  one row per auction date with the cut-off yield of
#           TBILL_6M, TBILL_1Y, SGS_2Y, SGS_5Y, SGS_7Y, SGS_10Y, SGS_15Y, SGS_20Y, SGS_30Y
#           (same rules as the workbook chart names).
# Log:      data/history/_corrections_mas_auctions.csv (only if MAS changes a stored value)
# Schedule: weekdays 11:30 UTC (19:30 SGT), see .github/workflows/mas_auctions_group.yml
#
# TWO MODES
#   A. BOOTSTRAP (master file does not exist yet; manual run only, never scheduled)
#      Builds the whole master from the MAS API. The API result is checked against
#      data/reference/sg_auctions_reference.json (118 auctions copied from PF.xlsx plus a census of
#      how many auctions PF.xlsx holds per product, term and year). If the API lacks old history,
#      the missing rows can be supplied in data/reference/sg_auctions_extra.csv.
#      A WRITE is refused unless every reference auction is present and the master would hold at
#      least 99.5% of the auctions in PF.xlsx.
#   B. DAILY (master exists)
#      Joins the API to the stored master on (Auction_Date, Issue_Code), re-validates, and appends
#      new priced auctions (newer than newest stored auction minus 14 days). Older API auctions
#      missing from the master are LISTED, never added automatically.
#
# Environment: WRITE=true writes, anything else is a dry run. SCHEDULED=true forbids bootstrap.

import json
import os
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

import requests

import store

API_URL = os.environ.get(
    "MAS_AUCTION_API_URL",
    "https://eservices.mas.gov.sg/statistics/api/v1/bondsandbills/m/listauctionbondsandbills")
OUT_DIR = os.environ.get("OUT_DIR", "data/history")
REF_PATH = os.environ.get("REF_PATH", "data/reference/sg_auctions_reference.json")
EXTRA_PATH = os.environ.get("EXTRA_PATH", "data/reference/sg_auctions_extra.csv")
WRITE = os.environ.get("WRITE", "false").strip().lower() == "true"
SCHEDULED = os.environ.get("SCHEDULED", "false").strip().lower() == "true"
MASTER = "sg_auctions.csv"
DERIVED = "sg_auction_yields.csv"
CORR_FILE = "_corrections_mas_auctions.csv"

TIMEOUT_SECONDS = 90
MAX_ATTEMPTS = 3
HEADERS = {"User-Agent": "Mozilla/5.0 (pf-market-data)", "Accept": "application/json"}

KEY = ["Auction_Date", "Issue_Code"]
HEADER = ["Auction_Date", "Issue_Code", "ISIN_Code", "Product_Type", "Term_At_Auction",
          "Auction_Amount_SGDm", "Issue_Date", "Maturity_Date", "Amount_Applied_SGDm", "Coupon_Pct",
          "Bid_To_Cover", "Cutoff_Yield_Pct", "Cutoff_Price", "Median_Yield_Pct", "Median_Price",
          "Average_Yield_Pct", "Average_Price"]
VALUE_COLS = [c for c in HEADER if c not in KEY]
PRODUCTS = ("T-bills", "SGS (MD)")
# master column -> API field (the term field is decided at run time from TERM_FIELDS)
FIELDS = {
    "ISIN_Code": "isin_code", "Auction_Amount_SGDm": "auction_amt", "Issue_Date": "issue_date",
    "Maturity_Date": "maturity_date", "Amount_Applied_SGDm": "total_bids",
    "Coupon_Pct": "rate", "Bid_To_Cover": "bid_to_cover", "Cutoff_Yield_Pct": "cutoff_yield",
    "Cutoff_Price": "cutoff_price", "Median_Yield_Pct": "median_yield",
    "Median_Price": "median_price", "Average_Yield_Pct": "avg_yield", "Average_Price": "avg_price",
}
DATE_COLS = {"Issue_Date", "Maturity_Date"}
ZERO_IS_BLANK = {"Median_Yield_Pct", "Median_Price"}
TERM_FIELDS = ["raw_tenor", "auction_tenor"]
COMPARE = ["Term_At_Auction"] + [c for c in FIELDS if c != "ISIN_Code"]

DERIVED_HEADER = ["Date", "TBILL_6M", "TBILL_1Y", "SGS_2Y", "SGS_5Y", "SGS_7Y", "SGS_10Y",
                  "SGS_15Y", "SGS_20Y", "SGS_30Y"]
# The workbook stores the amount applied rounded to 1 decimal for most auctions (3381.6), MAS gives 3 (3381.613).
TOLERANCE = {"Amount_Applied_SGDm": Decimal("0.05")}
# A record type is trusted as a whole only with this many reference auctions (or half of its API auctions).
MIN_TYPE_EVIDENCE = 3
WEAK_TYPES = {}
MIN_JOINED = 200
MIN_REF_JOINED = 30
MATCH_MIN = 0.99
PURITY_MIN = 0.98
SHORT_MAX = 0.005
LOOKBACK_DAYS = 14
STALE_DAYS = 35


class JobError(Exception):
    def __init__(self, message, fatal=False):
        super().__init__(message)
        self.fatal = fatal


# ---------------------------------------------------------------- helpers
def num(v):
    # Plain decimal text without trailing zeros (empty text for empty values).
    s = "" if v is None else str(v).strip()
    if s.lower() in ("", "none", "null", "n/a"):
        return ""
    try:
        d = Decimal(s)
    except InvalidOperation:
        raise JobError("non-numeric value %r" % (v,))
    if not d.is_finite():
        raise JobError("non-finite value %r" % (v,))
    out = format(d.normalize(), "f")
    if out == "-0":
        return "0"
    return out


def day(v):
    s = "" if v is None else str(v).strip()[:10]
    if not s:
        return ""
    try:
        datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        raise JobError("bad date %r" % (v,))
    return s


def text(v):
    if v is None:
        return ""
    return str(v).strip()


def triple(rec):
    return (text(rec.get("bill_bond_ind")), text(rec.get("product_type")), text(rec.get("sgs_type")))


def is_priced(rec):
    try:
        bids = Decimal(text(rec.get("total_bids")) or "0")
    except InvalidOperation:
        return False
    return bids > 0 and text(rec.get("cutoff_yield")) != ""


def series_name(product, term):
    # Workbook chart rules (defined names TBill_Yield_6M, TBill_Yield_1Y and SGS_Yield_nY).
    try:
        t = Decimal(term)
    except InvalidOperation:
        return None
    if product == "T-bills":
        if 179 <= t <= 186:
            return "TBILL_6M"
        if 363 <= t <= 367:
            return "TBILL_1Y"
    elif product == "SGS (MD)":
        if t == t.to_integral_value() and int(t) in (2, 5, 7, 10, 15, 20, 30):
            return "SGS_%dY" % int(t)
    return None


# ---------------------------------------------------------------- fetching
def get_result(params):
    # One request to the MAS API, with retries. Returns the records and the total count.
    last_err = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            r = requests.get(API_URL, params=params, headers=HEADERS, timeout=TIMEOUT_SECONDS)
            if r.status_code in (401, 403):
                raise JobError("MAS API refused the request (HTTP %d); it may block GitHub or now need a key" % r.status_code, fatal=True)
            if r.status_code != 200:
                client_error = 400 <= r.status_code < 500 and r.status_code != 429
                raise JobError("HTTP %d" % r.status_code, fatal=client_error)
            payload = json.loads(r.text, parse_float=str)
            result = payload.get("result") if isinstance(payload, dict) else None
            if not isinstance(result, dict) or not payload.get("success"):
                raise JobError("response is not the expected success/result shape", fatal=True)
            records = [x for x in (result.get("records") or []) if isinstance(x, dict)]
            return {"records": records, "total": result.get("total")}
        except (requests.RequestException, ValueError, JobError) as e:
            last_err = "%s: %s" % (type(e).__name__, e)
            if getattr(e, "fatal", False):
                break
            if attempt < MAX_ATTEMPTS:
                time.sleep(5 * attempt)
    raise JobError("MAS API request failed (%s)" % last_err)


def page_params(name, index, page_size, sort_text):
    # Build the query for page number 'index' (0 = first page).
    params = {"rows": page_size}
    if name == "page":
        params["page"] = index + 1
    else:
        params[name] = index * page_size
    if sort_text:
        params["sort"] = sort_text
    return params


def fetch_records():
    # The MAS API sends only 10 records unless told how many rows to send.
    # Step 1: ask for everything in one call. Step 2: if the API caps the answer, page through it.
    sort_choices = ["auction_date desc,issue_code asc", "auction_date desc", ""]
    first = None
    used_sort = ""
    asked = 0
    last_problem = ""
    for asked_rows in (20000, 2000):
        for sort_text in sort_choices:
            params = {"rows": asked_rows}
            if sort_text:
                params["sort"] = sort_text
            try:
                first = get_result(params)
            except JobError as err:
                last_problem = str(err)
                if "refused" in last_problem:
                    raise
                continue
            used_sort = sort_text
            asked = asked_rows
            break
        if first is not None:
            break
    if first is None:
        raise JobError(last_problem)

    records = list(first["records"])
    total = first["total"] if isinstance(first["total"], int) else len(records)
    print("API: asked for rows=%d (sort '%s') and received %d of %d records" % (asked, used_sort, len(records), total))
    if len(records) == 0:
        raise JobError("no records returned", fatal=True)
    tolerance = max(2, int(total * 0.005))
    if total - len(records) <= tolerance:
        if len(records) < total:
            print("API: %d records fewer than the stated total (within tolerance)" % (total - len(records)))
        return records

    page_size = len(records)
    seen = set(json.dumps(x, sort_keys=True) for x in records)
    print("API: the answer is capped at %d records; paging for the rest" % page_size)
    working = ""
    for name in ("start", "offset", "page"):
        res = get_result(page_params(name, 1, page_size, used_sort))
        fresh = [x for x in res["records"] if json.dumps(x, sort_keys=True) not in seen]
        print("  paging test with '%s': %d records returned, %d new" % (name, len(res["records"]), len(fresh)))
        if fresh:
            working = name
            for x in fresh:
                seen.add(json.dumps(x, sort_keys=True))
                records.append(x)
            break
    if not working:
        raise JobError("the API did not page with start, offset or page; paging parameters still unknown", fatal=True)

    index = 2
    while len(records) < total and index < 1000:
        res = get_result(page_params(working, index, page_size, used_sort))
        fresh = [x for x in res["records"] if json.dumps(x, sort_keys=True) not in seen]
        if not fresh:
            break
        for x in fresh:
            seen.add(json.dumps(x, sort_keys=True))
            records.append(x)
        index += 1
        time.sleep(0.2)
    missing = total - len(records)
    print("API: paging with '%s' collected %d of %d records in %d calls" % (working, len(records), total, index))
    if missing > tolerance:
        raise JobError("collected only %d of %d records after paging" % (len(records), total), fatal=True)
    return records


# ---------------------------------------------------------------- the self-check
def priced_index(records):
    # Return a dict of priced auctions by (date, issue code), and the set of ALL keys in the API.
    by_key = {}
    all_keys = set()
    for rec in records:
        try:
            k = (day(rec.get("auction_date")), text(rec.get("issue_code")))
        except JobError:
            continue
        all_keys.add(k)
        if is_priced(rec):
            by_key[k] = rec
    return by_key, all_keys


def learn(by_key, n_records, ref, ref_name, min_joined):
    # Learn from the auctions found in both the API and 'ref' (the reference file or the stored master):
    # which API record types are T-bills or SGS (MD) bonds, and which API field holds the term.
    lines = []

    def fail(message):
        # Print the table built so far, so the log shows what was found, then stop.
        print("\n".join(lines))
        raise JobError(message)

    joined = [k for k in by_key if k in ref]
    lines.append("API: %s records, %s priced; %s: %s rows; joined on (date, issue code): %s" % (
        format(n_records, ","), format(len(by_key), ","), ref_name, format(len(ref), ","), format(len(joined), ",")))
    if len(joined) < min_joined:
        fail("only %d API auctions match the %s (need %d); cannot validate the mapping" % (len(joined), ref_name, min_joined))
    tally = defaultdict(Counter)
    api_count = Counter(triple(rec) for rec in by_key.values())
    for k in joined:
        tally[triple(by_key[k])][ref[k]["Product_Type"]] += 1
    included = {}
    weak = {}
    impure = []
    lines.append("record types (bill_bond_ind, product_type, sgs_type):")
    ordered = sorted(api_count, key=api_count.get, reverse=True)
    for t in ordered:
        prods = tally.get(t, Counter())
        n = sum(prods.values())
        if n == 0:
            verdict = "excluded (none of its auctions are in the %s)" % ref_name
        else:
            top, cnt = prods.most_common(1)[0]
            n_api = api_count[t]
            enough = n >= MIN_TYPE_EVIDENCE or n >= 0.5 * n_api
            if top in PRODUCTS and cnt >= PURITY_MIN * n:
                if enough:
                    included[t] = top
                    verdict = "INCLUDED as %s" % top
                else:
                    weak[t] = top
                    verdict = "PARTLY TRACKED as %s (only %d of its priced auctions are in the %s; just those are kept)" % (top, n, ref_name)
            else:
                verdict = "AMBIGUOUS %s" % dict(prods)
                impure.append(t)
        lines.append("  %s: %s priced in the API, %d in the %s -> %s" % (str(t), format(api_count[t], ","), n, ref_name, verdict))
        if t in impure or t in weak:
            examples = [(k[0], k[1], ref[k]["Product_Type"]) for k in joined if triple(by_key[k]) == t][:8]
            lines.append("    auctions of this type that are in the %s (date, code, product): %s" % (ref_name, examples))
    if impure:
        fail("a record type maps to more than one product in the %s; cannot classify" % ref_name)
    if set(included.values()) != set(PRODUCTS):
        fail("could not learn both products from the join (found %s)" % sorted(set(included.values())))
    WEAK_TYPES.clear()
    WEAK_TYPES.update(weak)

    term_field = {}
    for product in PRODUCTS:
        ks = [k for k in joined if included.get(triple(by_key[k])) == product]
        best = None
        best_n = -1
        for fld in TERM_FIELDS:
            n = 0
            for k in ks:
                try:
                    if num(by_key[k].get(fld)) == num(ref[k]["Term_At_Auction"]):
                        n += 1
                except JobError:
                    pass
            lines.append("  term check %s: API field '%s' equals %s term on %d of %d" % (product, fld, ref_name, n, len(ks)))
            if n > best_n:
                best = fld
                best_n = n
        if not ks or best_n < PURITY_MIN * len(ks):
            examples = [(k[1], ref[k]["Term_At_Auction"], {f: by_key[k].get(f) for f in TERM_FIELDS}) for k in ks[:5]]
            fail("no API tenor field reproduces the %s term for %s; examples (code, %s, api): %s" % (ref_name, product, ref_name, examples))
        term_field[product] = best
    return included, term_field, lines


import re


def kept_types_of(included):
    # Market development bonds and T-bills only: any infrastructure record type is dropped, however it was learned.
    kept = {}
    for t, product in included.items():
        if "infra" in text(t[2]).lower():
            continue
        kept[t] = product
    return kept


def relabel(lines):
    # Make the record-type table say plainly what is kept and what is not.
    out = []
    for ln in lines:
        ln = re.sub(r"PARTLY TRACKED as .*?\(only (\d+) of its priced auctions are in the (\w+); just those are kept\)",
                    r"NOT KEPT (not a market development bond; only \1 of its auctions are in the \2)", ln)
        if "infra" in ln.lower() and "INCLUDED as" in ln:
            ln = ln.replace("INCLUDED as", "NOT KEPT (infrastructure bond); looks like")
        out.append(ln)
    return out


def to_row(rec, product, term_field):
    row = {"Product_Type": product, "Term_At_Auction": num(rec.get(term_field[product]))}
    for col, fld in FIELDS.items():
        if col in DATE_COLS:
            row[col] = day(rec.get(fld))
        elif col == "ISIN_Code":
            row[col] = text(rec.get(fld))
        else:
            row[col] = num(rec.get(fld))
    if product == "T-bills":
        row["Coupon_Pct"] = ""
    return row


def same(col, a, b):
    if col in ZERO_IS_BLANK:
        a = "" if a in ("", "0") else a
        b = "" if b in ("", "0") else b
    if a == b:
        return True
    try:
        gap = abs(Decimal(a) - Decimal(b))
    except InvalidOperation:
        return False
    return gap <= TOLERANCE.get(col, Decimal(0))


def compare(by_key, included, term_field, ref, ref_name):
    lines = []
    diffs = {}
    stats = {c: [0, 0] for c in COMPARE}
    for k, rec in by_key.items():
        if k not in ref or triple(rec) not in included:
            continue
        api = to_row(rec, included[triple(rec)], term_field)
        for c in COMPARE:
            stats[c][1] += 1
            if same(c, ref[k].get(c, ""), api.get(c, "")):
                stats[c][0] += 1
            else:
                diffs.setdefault(k, []).append((c, ref[k].get(c, ""), api.get(c, "")))
    lines.append("column agreement (API vs %s, joined rows):" % ref_name)
    bad = []
    for c in COMPARE:
        ok, n = stats[c]
        pct = ok / n if n else 0
        lines.append("  %-22s %5d / %5d  %6.1f%%" % (c, ok, n, pct * 100))
        if pct < MATCH_MIN:
            bad.append(c)
    if bad:
        print("\n".join(lines))
        examples = []
        sample = list(diffs.items())[:40]
        for k, lst in sample:
            for (c, a, b) in lst:
                if c in bad:
                    examples.append("%s %s %s: %s %r vs api %r" % (k[0], k[1], c, ref_name, a, b))
        raise JobError("these columns disagree on more than 1%% of joined rows (mapping suspect): %s. Examples: %s" % (bad, examples[:12]))
    return lines, diffs


# ---------------------------------------------------------------- derived series
def derived_rows(master_rows):
    out = defaultdict(dict)
    clash = 0
    for key, r in sorted(master_rows.items(), key=lambda kv: kv[0][1]):
        d = key[0]
        s = series_name(r["Product_Type"], r["Term_At_Auction"])
        y = r["Cutoff_Yield_Pct"]
        if s and y != "":
            taken = out[d]
            if s in taken:
                clash += 1
                continue
            taken[s] = y
    return dict(out), clash


def write_derived(master_path):
    full = store.read_keyed(master_path, HEADER, KEY)
    d, clash = derived_rows(full)
    s2 = store.merge_master(OUT_DIR, DERIVED, DERIVED_HEADER, d, CORR_FILE)
    note = ""
    if clash:
        note = "; same-day clashes skipped %d" % clash
    print("OK   %s: %d dates, oldest %s, newest %s; added %d, filled %d, corrected %d%s" % (
        DERIVED, s2["total"], s2["oldest"], s2["newest"], s2["added"], s2["filled"], s2["corrected"], note))


# ---------------------------------------------------------------- bootstrap (no master yet)
def load_reference():
    if not os.path.exists(REF_PATH):
        raise JobError("%s not found; create it first (it validates the API result)" % REF_PATH)
    try:
        with open(REF_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except ValueError as e:
        raise JobError("%s is not valid JSON (%s); re-copy it from the instructions" % (REF_PATH, e))
    if data.get("header") != HEADER:
        raise JobError("%s: 'header' does not match the master columns" % REF_PATH)
    ref = {}
    for arr in data.get("rows", []):
        if len(arr) != len(HEADER):
            raise JobError("%s: a row has %d values, expected %d" % (REF_PATH, len(arr), len(HEADER)))
        d = dict(zip(HEADER, ["" if v is None else str(v) for v in arr]))
        ref[(d["Auction_Date"], d["Issue_Code"])] = {c: d[c] for c in VALUE_COLS}
    census = data.get("census") or {}
    by_year = data.get("by_year") or {}
    if len(ref) < MIN_REF_JOINED or not census or not by_year:
        raise JobError("%s looks incomplete (%d rows, %d census groups)" % (REF_PATH, len(ref), len(census)))
    return ref, census, by_year


def bootstrap():
    if SCHEDULED:
        raise JobError("%s does not exist; the first build must be run manually (Actions > Run workflow)" % os.path.join(OUT_DIR, MASTER))
    print("mode: %s; BOOTSTRAP (no master file yet)" % ("WRITE" if WRITE else "DRY RUN (nothing written)"))
    ref, census, by_year = load_reference()
    census_total = sum(v["n"] for v in census.values())
    print("reference: %d auctions; census: %s auctions in %d product/term groups" % (len(ref), format(census_total, ","), len(census)))
    records = fetch_records()
    by_key, all_keys = priced_index(records)

    absent = [k for k in ref if k not in all_keys]
    unpriced = [k for k in ref if k in all_keys and k not in by_key]
    print("reference auctions in the API: priced %d, present but NOT priced %d, absent %d" % (
        len(ref) - len(absent) - len(unpriced), len(unpriced), len(absent)))
    if absent or unpriced:
        yrs = Counter(k[0][:4] for k in absent + unpriced)
        print("  missing / unpriced reference auctions by year: " + ", ".join("%s:%d" % (y, n) for y, n in sorted(yrs.items())))

    included, term_field, lines = learn(by_key, len(records), ref, "reference", MIN_REF_JOINED)
    print("\n".join(relabel(lines)))
    print("term field used: %s" % term_field)
    kept = kept_types_of(included)
    cmp_lines, unused = compare(by_key, kept, term_field, ref, "reference")
    print("\n".join(cmp_lines))

    api_rows = {}
    off_census = Counter()
    excluded_types = 0
    for k, rec in by_key.items():
        t = triple(rec)
        if t not in kept:
            excluded_types += 1
            continue
        row = to_row(rec, kept[t], term_field)
        ck = "%s|%s" % (row["Product_Type"], row["Term_At_Auction"])
        if ck not in census:
            off_census[ck] += 1
            continue
        api_rows[k] = row
    print("API auctions kept: %s; excluded by record type: %s; excluded because the product/term is not in PF.xlsx: %d" % (
        format(len(api_rows), ","), format(excluded_types, ","), sum(off_census.values())))
    left_out = [k for k in ref if k in by_key and triple(by_key[k]) not in kept]
    if left_out:
        print("workbook auctions left out because their record type is not a market development bond: %d %s" % (len(left_out), sorted(left_out)))
    for ck, n in off_census.most_common(12):
        print("  not in PF.xlsx: %s: %d" % (ck, n))

    extras = {}
    if os.path.exists(EXTRA_PATH):
        extras = store.read_keyed(EXTRA_PATH, HEADER, KEY)
        overlap = [k for k in extras if k in api_rows]
        clash = 0
        for k in overlap:
            for c in VALUE_COLS:
                if not same(c, extras[k][c], api_rows[k][c]):
                    clash += 1
        print("extra rows from %s: %d (also in the API: %d; differing values on those: %d)" % (EXTRA_PATH, len(extras), len(overlap), clash))
    else:
        print("no %s (optional: rows the API lacks)" % EXTRA_PATH)
    combined = dict(extras)
    combined.update(api_rows)

    cnt = Counter("%s|%s" % (r["Product_Type"], r["Term_At_Auction"]) for r in combined.values())
    short_total = 0
    differing = []
    for ck in sorted(census):
        n_w = census[ck]["n"]
        n_m = cnt.get(ck, 0)
        short_total += max(0, n_w - n_m)
        if n_w != n_m:
            differing.append((ck, n_w, n_m))
    print("product/term groups: %d of %d hold exactly the PF.xlsx number of auctions" % (len(census) - len(differing), len(census)))
    shown = differing[:40]
    for ck, n_w, n_m in shown:
        flag = "   <-- fewer than PF.xlsx" if n_m < n_w else "   (more than PF.xlsx)"
        print("  %-16s PF.xlsx %5d  master %5d  difference %+d%s" % (ck, n_w, n_m, n_m - n_w, flag))
    not_in_census = sorted(set(cnt) - set(census))
    if not_in_census:
        print("groups in the master but not in PF.xlsx: %s" % not_in_census)
    yr = defaultdict(Counter)
    for key, r in combined.items():
        yr[r["Product_Type"]][key[0][:4]] += 1
    gaps = []
    for p in by_year:
        for y, n_w in by_year[p].items():
            if yr[p].get(y, 0) < n_w:
                gaps.append((p, y, n_w, yr[p].get(y, 0)))
    if gaps:
        print("years with fewer auctions than PF.xlsx (product, year, PF.xlsx, master):")
        shown_gaps = gaps[:60]
        for p, y, n_w, n_m in shown_gaps:
            print("  %s %s: %d vs %d" % (p, y, n_w, n_m))
    missing_ref = [k for k in ref if k not in combined and k not in left_out]
    problems = []
    if missing_ref:
        problems.append("%d reference auctions would be missing from the master (e.g. %s)" % (len(missing_ref), sorted(missing_ref)[:3]))
    if short_total > SHORT_MAX * census_total:
        problems.append("the master would hold %d fewer auctions than PF.xlsx (limit %d)" % (short_total, int(SHORT_MAX * census_total)))
    newest_priced = max((k[0] for k in api_rows), default="")
    if not newest_priced or datetime.strptime(newest_priced, "%Y-%m-%d").date() < date.today() - timedelta(days=STALE_DAYS):
        problems.append("newest priced auction is %s, older than %d days" % (newest_priced or "none", STALE_DAYS))
    print("newest priced auction in the API: %s" % (newest_priced or "none"))
    print("master would hold %s auctions; reference auctions present: %d of %d (%d left out by the market development rule)" % (
        format(len(combined), ","), len(ref) - len(missing_ref) - len(left_out), len(ref), len(left_out)))
    d, clash = derived_rows(combined)
    print("derived series would hold %s auction dates (same-day clashes: %d)" % (format(len(d), ","), clash))

    if problems:
        print("BOOTSTRAP CHECK FAILED: " + "; ".join(problems))
        if WRITE:
            raise JobError("bootstrap refused (see above); nothing written")
        print("DRY RUN finished: a WRITE would be refused until this is fixed (see above).")
        return
    if not WRITE:
        print("DRY RUN finished: all checks passed, nothing written. Run again with 'write' ticked.")
        return
    if extras:
        store.merge_keyed(OUT_DIR, MASTER, HEADER, KEY, extras, CORR_FILE)
    s = store.merge_keyed(OUT_DIR, MASTER, HEADER, KEY, api_rows, CORR_FILE)
    n_corr = s["corrected"]
    print("OK   %s SEEDED: %s rows, oldest %s, newest %s; corrected %d" % (MASTER, format(s["total"], ","), s["oldest"], s["newest"], n_corr))
    if n_corr:
        print("     NOTE %d extra-file value(s) were replaced by MAS's value; see %s" % (n_corr, CORR_FILE))
    write_derived(os.path.join(OUT_DIR, MASTER))


# ---------------------------------------------------------------- daily mode (master exists)
def daily(path):
    master = store.read_keyed(path, HEADER, KEY)
    master_max = max(k[0] for k in master)
    print("mode: %s; master %s rows, newest auction %s" % ("WRITE" if WRITE else "DRY RUN (nothing written)", format(len(master), ","), master_max))
    records = fetch_records()
    by_key, all_keys = priced_index(records)
    included, term_field, lines = learn(by_key, len(records), master, "master", MIN_JOINED)
    print("\n".join(relabel(lines)))
    print("term field used: %s" % term_field)
    kept = kept_types_of(included)
    cmp_lines, diffs = compare(by_key, kept, term_field, master, "master")
    print("\n".join(cmp_lines))

    cutoff = (datetime.strptime(master_max, "%Y-%m-%d").date() - timedelta(days=LOOKBACK_DAYS)).isoformat()
    to_add = {}
    old_missing = []
    for k, rec in by_key.items():
        if k in master or triple(rec) not in kept:
            continue
        if k[0] >= cutoff:
            to_add[k] = to_row(rec, kept[triple(rec)], term_field)
        else:
            old_missing.append(k)
    newest_priced = max((k[0] for k, r in by_key.items() if triple(r) in kept), default="")
    if not newest_priced or datetime.strptime(newest_priced, "%Y-%m-%d").date() < date.today() - timedelta(days=STALE_DAYS):
        raise JobError("newest priced auction in the API is %s, older than %d days" % (newest_priced or "none", STALE_DAYS))
    print("newest priced auction in the API: %s" % newest_priced)

    changes = {}
    for k, lst in diffs.items():
        api = to_row(by_key[k], kept[triple(by_key[k])], term_field)
        changes[k] = {c: api[c] for (c, a, b) in lst}
    print("joined rows with a differing value (API will win, each logged): %d" % len(diffs))
    first_diffs = list(diffs.items())[:10]
    for k, lst in first_diffs:
        print("  " + k[0] + " " + k[1] + ": " + "; ".join("%s %r -> %r" % (c, a, b) for c, a, b in lst))
    print("API auctions older than %s that are not in the master (listed, NOT added): %d" % (cutoff, len(old_missing)))
    listed = sorted(old_missing, reverse=True)[:25]
    for k in listed:
        print("  %s %s %s" % (k[0], k[1], triple(by_key[k])))
    print("new auctions to add: %d" % len(to_add))
    newest_added = sorted(to_add, reverse=True)[:20]
    for k in newest_added:
        r = to_add[k]
        print("  %s %s %s term %s cut-off %s" % (k[0], k[1], r["Product_Type"], r["Term_At_Auction"], r["Cutoff_Yield_Pct"]))
    not_in_api = sum(1 for k in master if k not in by_key)
    print("master rows not in the API (kept): %s" % format(not_in_api, ","))
    skipped_infra = [k for k, rec in by_key.items() if "infra" in text(triple(rec)[2]).lower() and k not in master and k[0] >= cutoff]
    if skipped_infra:
        print("NOTE: %d recent infrastructure bond auction(s) skipped (market development bonds only): %s" % (len(skipped_infra), sorted(skipped_infra, reverse=True)[:10]))

    updates = dict(to_add)
    for k, vals in changes.items():
        updates[k] = vals
    if not WRITE:
        preview = dict(master)
        for k, v in to_add.items():
            preview[k] = {c: v.get(c, "") for c in VALUE_COLS}
        d, clash = derived_rows(preview)
        print("derived series would hold %s auction dates (same-day clashes: %d)" % (format(len(d), ","), clash))
        print("DRY RUN finished: all checks passed, nothing written. Run again with 'write' ticked.")
        return
    s = store.merge_keyed(OUT_DIR, MASTER, HEADER, KEY, updates, CORR_FILE)
    n_corr = s["corrected"]
    print("OK   %s: %s rows, oldest %s, newest %s; added %d, filled %d, corrected %d" % (
        MASTER, format(s["total"], ","), s["oldest"], s["newest"], s["added"], s["filled"], n_corr))
    if n_corr:
        print("     NOTE %d stored value(s) were changed to MAS's value; see %s" % (n_corr, CORR_FILE))
    write_derived(path)


def run():
    path = os.path.join(OUT_DIR, MASTER)
    if os.path.exists(path):
        daily(path)
    else:
        bootstrap()


def main():
    try:
        run()
    except (JobError, store.StoreError, OSError) as e:
        print("FAIL %s  (nothing written)" % e)
        sys.exit(1)


if __name__ == "__main__":
    main()
