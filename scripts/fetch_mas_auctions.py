#!/usr/bin/env python3
"""Keep the Singapore T-bill and SGS (Market Development) bond AUCTION history up to date.

Source:   MAS statistics API (public, no key)
            https://eservices.mas.gov.sg/statistics/api/v1/bondsandbills/m/listauctionbondsandbills
Master:   data/history/sg_auctions.csv       one row per auction, key = (Auction_Date, Issue_Code)
          Columns follow the "SG Govt. Sec. Historical Yields" tab of PF.xlsx. Term_At_Auction is
          in DAYS for T-bills (182 = 6M, 364 = 1Y) and in YEARS for SGS (MD) bonds (2,5,7,...).
Derived:  data/history/sg_auction_yields.csv one row per auction date with the cut-off yield of
          TBILL_6M, TBILL_1Y, SGS_2Y, SGS_5Y, SGS_7Y, SGS_10Y, SGS_15Y, SGS_20Y, SGS_30Y
          (same rules as the workbook chart names: bills by term in days 179-186 / 363-367,
          bonds by term in years, Product Type "SGS (MD)").
Log:      data/history/_corrections_mas_auctions.csv (only if MAS changes a stored value)
Schedule: weekdays 11:30 UTC (19:30 SGT), see .github/workflows/mas_auctions_group.yml

TWO MODES
  A. BOOTSTRAP (master file does not exist yet; manual run only, never scheduled)
       Builds the whole master from the MAS API. Nothing needs to be uploaded: the API result is
       checked against data/reference/sg_auctions_reference.json (118 auctions copied from
       PF.xlsx plus a census of how many auctions PF.xlsx holds per product, term and year).
       The reference file proves that (1) the record types, (2) the tenor field and (3) every
       value column of the API mean what the workbook says, and that the result is COMPLETE.
       If the API lacks old history, the missing rows can be supplied in
       data/reference/sg_auctions_extra.csv (same columns as the master); they are merged first.
       A WRITE is refused unless every reference auction is present and the master would hold at
       least 99.5% of the workbook's auctions.
  B. DAILY (master exists)
       Joins the API to the stored master on (Auction_Date, Issue_Code), re-validates the same
       three things against it, and appends new priced auctions
       (newer than newest stored auction - 14 days). Older API auctions missing from the master
       are LISTED, never added automatically.

Modes (environment variable WRITE): false = dry run (report only), true = write.
SCHEDULED=true (set by the scheduled workflow) forbids bootstrap.
"""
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
# master column -> API field (Term is decided at run time from TERM_FIELDS)
FIELDS = {
    "ISIN_Code": "isin_code", "Auction_Amount_SGDm": "auction_amt", "Issue_Date": "issue_date",
    "Maturity_Date": "maturity_date", "Amount_Applied_SGDm": "total_bids",
    "Coupon_Pct": "rate", "Bid_To_Cover": "bid_to_cover", "Cutoff_Yield_Pct": "cutoff_yield",
    "Cutoff_Price": "cutoff_price", "Median_Yield_Pct": "median_yield",
    "Median_Price": "median_price", "Average_Yield_Pct": "avg_yield", "Average_Price": "avg_price",
}
DATE_COLS = {"Issue_Date", "Maturity_Date"}
ZERO_IS_BLANK = {"Median_Yield_Pct", "Median_Price"}      # older auctions store 0 = not published
TERM_FIELDS = ["raw_tenor", "auction_tenor"]
COMPARE = ["Term_At_Auction"] + [c for c in FIELDS if c not in ("ISIN_Code",)]

DERIVED_HEADER = ["Date", "TBILL_6M", "TBILL_1Y", "SGS_2Y", "SGS_5Y", "SGS_7Y", "SGS_10Y",
                  "SGS_15Y", "SGS_20Y", "SGS_30Y"]
MIN_JOINED = 200          # daily mode: API auctions that must match the stored master
MIN_REF_JOINED = 30       # bootstrap: reference auctions that must be found in the API
MATCH_MIN = 0.99
PURITY_MIN = 0.98
SHORT_MAX = 0.005         # bootstrap: master may hold at most 0.5% fewer auctions than PF.xlsx
LOOKBACK_DAYS = 14
STALE_DAYS = 35


class JobError(Exception):
    def __init__(self, message, fatal=False):
        super().__init__(message)
        self.fatal = fatal


# ---------------------------------------------------------------- helpers
def num(v):
    """Plain decimal text without trailing zeros ('' for empty)."""
    s = "" if v is None else str(v).strip()
    if s.lower() in ("", "none", "null", "n/a"):
        return ""
    try:
        d = Decimal(s)
    except InvalidOperation:
        raise JobError(f"non-numeric value {v!r}")
    if not d.is_finite():
        raise JobError(f"non-finite value {v!r}")
    out = format(d.normalize(), "f")
    return "0" if out == "-0" else out


def day(v):
    s = "" if v is None else str(v).strip()[:10]
    if not s:
        return ""
    try:
        datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        raise JobError(f"bad date {v!r}")
    return s


def text(v):
    return "" if v is None else str(v).strip()


def triple(rec):
    return (text(rec.get("bill_bond_ind")), text(rec.get("product_type")), text(rec.get("sgs_type")))


def is_priced(rec):
    try:
        return Decimal(text(rec.get("total_bids")) or "0") > 0 and text(rec.get("cutoff_yield")) != ""
    except InvalidOperation:
        return False


def series_name(product, term):
    """Workbook chart rules (defined names TBill_Yield_6M/1Y and SGS_Yield_nY)."""
    try:
        t = Decimal(term)
    except InvalidOperation:
        return None
    if product == "T-bills":
        if 179 <= t <= 186:
            return "TBILL_6M"
        if 363 <= t <= 367:
            return "TBILL_1Y"
    elif product == "SGS (MD)" and t == t.to_integral_value() and int(t) in (2, 5, 7, 10, 15, 20, 30):
        return f"SGS_{int(t)}Y"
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
    """Return ({key: record} for priced auctions, set of ALL keys in the API)."""
    by_key, all_keys = {}, set()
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
    """Learn from the rows that exist in both the API and `ref` (the stored master or the
    reference file): which record types are T-bills / SGS (MD), and which API field is the term."""
    lines = []
    joined = [k for k in by_key if k in ref]
    lines.append(f"API: {n_records:,} records, {len(by_key):,} priced; {ref_name}: {len(ref):,} rows; "
                 f"joined on (date, issue code): {len(joined):,}")
    if len(joined) < min_joined:
        raise JobError(f"only {len(joined)} API auctions match the {ref_name} (need {min_joined}); "
                       f"cannot validate the mapping")
    tally = defaultdict(Counter)
    api_count = Counter(triple(rec) for rec in by_key.values())
    for k in joined:
        tally[triple(by_key[k])][ref[k]["Product_Type"]] += 1
    included, ambiguous = {}, False
    lines.append("record types (bill_bond_ind, product_type, sgs_type):")
    for t in sorted(api_count, key=lambda x: -api_count[x]):
        prods = tally.get(t, Counter())
        n = sum(prods.values())
        verdict = "excluded"
        if n:
            top, cnt = prods.most_common(1)[0]
            if cnt / n >= PURITY_MIN and top in PRODUCTS and n >= 3:
                included[t] = top
                verdict = f"INCLUDED as {top}"
            else:
                verdict = f"AMBIGUOUS {dict(prods)}"
                ambiguous = True
        lines.append(f" {t}: {api_count,} priced, {n:,} in {ref_name} -> {verdict}")
    if ambiguous:
        raise JobError(f"a record type maps to more than one product in the {ref_name}; cannot classify")
    if set(included.values()) != set(PRODUCTS):
        raise JobError(f"could not learn both products from the join (found {sorted(set(included.values()))})")

    term_field = {}
    for product in PRODUCTS:
        ks = [k for k in joined if included.get(triple(by_key[k])) == product]
        best, best_n = None, -1
        for fld in TERM_FIELDS:
            n = 0
            for k in ks:
                try:
                    if num(by_key[k].get(fld)) == num(ref[k]["Term_At_Auction"]):
                        n += 1
                except JobError:
                    pass
            lines.append(f"  term check {product}: API field '{fld}' equals {ref_name} term on {n:,} of {len(ks):,}")
            if n > best_n:
                best, best_n = fld, n
        if not ks or best_n / len(ks) < PURITY_MIN:
            ex = [(k[1], ref[k]["Term_At_Auction"], {f: by_key[k].get(f) for f in TERM_FIELDS}) for k in ks[:5]]
            raise JobError(f"no API tenor field reproduces the {ref_name} term for {product}; examples "
                           f"(code, {ref_name}, api): {ex}")
        term_field[product] = best
    return included, term_field, lines


def to_row(rec, product, term_field):
    row = {"Product_Type": product, "Term_At_Auction": num(rec.get(term_field[product]))}
    for col, fld in FIELDS.items():
        row[col] = day(rec.get(fld)) if col in DATE_COLS else (text(rec.get(fld)) if col == "ISIN_Code" else num(rec.get(fld)))
    if product == "T-bills":
        row["Coupon_Pct"] = ""            # bills pay no coupon (the workbook shows N/A)
    return row


def same(col, a, b):
    if col in ZERO_IS_BLANK:
        a = "" if a in ("", "0") else a
        b = "" if b in ("", "0") else b
    if a == b:
        return True
    try:
        return Decimal(a) == Decimal(b)
    except InvalidOperation:
        return False


def compare(by_key, included, term_field, ref, ref_name):
    lines, diffs = [], {}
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
    lines.append(f"column agreement (API vs {ref_name}, joined rows):")
    bad = []
    for c in COMPARE:
        ok, n = stats[c]
        pct = ok / n if n else 0
        lines.append(f"  {c:22s} {ok:5,} / {n:5,}  {pct:6.1%}")
        if pct < MATCH_MIN:
            bad.append(c)
    if bad:
        ex = [f"{k[0]} {k[1]} {c}: {ref_name} {a!r} vs api {b!r}"
              for k, lst in list(diffs.items())[:40] for (c, a, b) in lst if c in bad][:12]
        raise JobError("these columns disagree on more than 1% of joined rows (mapping suspect): "
                       f"{bad}. Examples: {ex}")
    return lines, diffs


# ---------------------------------------------------------------- derived series
def derived_rows(master_rows):
    out, clash = defaultdict(dict), 0
    for (d, code), r in sorted(master_rows.items(), key=lambda kv: kv[0][1]):
        s = series_name(r["Product_Type"], r["Term_At_Auction"])
        y = r["Cutoff_Yield_Pct"]
        if s and y != "":
            seen = out[d]
            if s in seen:
                clash += 1
                continue
            out[d][s] = y
    return dict(out), clash


def write_derived(master_path):
    full = store.read_keyed(master_path, HEADER, KEY)
    d, clash = derived_rows(full)
    s2 = store.merge_master(OUT_DIR, DERIVED, DERIVED_HEADER, d, CORR_FILE)
    print(f"OK   {DERIVED}: {s2['total']:,} dates, oldest {s2['oldest']}, newest {s2['newest']}; "
          f"added {s2['added']}, filled {s2['filled']}, corrected {s2['corrected']}"
          + (f"; same-day clashes skipped {clash}" if clash else ""))


# ---------------------------------------------------------------- bootstrap (no master yet)
def load_reference():
    if not os.path.exists(REF_PATH):
        raise JobError(f"{REF_PATH} not found; create it first (it validates the API result)")
    try:
        with open(REF_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except ValueError as e:
        raise JobError(f"{REF_PATH} is not valid JSON ({e}); re-copy it from the instructions")
    if data.get("header") != HEADER:
        raise JobError(f"{REF_PATH}: 'header' does not match the master columns")
    ref = {}
    for arr in data.get("rows", []):
        if len(arr) != len(HEADER):
            raise JobError(f"{REF_PATH}: a row has {len(arr)} values, expected {len(HEADER)}")
        d = dict(zip(HEADER, ["" if v is None else str(v) for v in arr]))
        ref[(d["Auction_Date"], d["Issue_Code"])] = {c: d[c] for c in VALUE_COLS}
    census, by_year = data.get("census") or {}, data.get("by_year") or {}
    if len(ref) < MIN_REF_JOINED or not census or not by_year:
        raise JobError(f"{REF_PATH} looks incomplete ({len(ref)} rows, {len(census)} census groups)")
    return ref, census, by_year


def bootstrap():
    if SCHEDULED:
        raise JobError(f"{os.path.join(OUT_DIR, MASTER)} does not exist; the first build must be run "
                       f"manually (Actions > Run workflow)")
    print(f"mode: {'WRITE' if WRITE else 'DRY RUN (nothing written)'}; BOOTSTRAP (no master file yet)")
    ref, census, by_year = load_reference()
    census_total = sum(v["n"] for v in census.values())
    print(f"reference: {len(ref)} auctions; census: {census_total:,} auctions in {len(census)} product/term groups")
    records = fetch_records()
    by_key, all_keys = priced_index(records)

    absent = [k for k in ref if k not in all_keys]
    unpriced = [k for k in ref if k in all_keys and k not in by_key]
    print(f"reference auctions in the API: priced {len(ref) - len(absent) - len(unpriced)}, "
          f"present but NOT priced {len(unpriced)}, absent {len(absent)}")
    if absent or unpriced:
        yrs = Counter(k[0][:4] for k in absent + unpriced)
        print("  missing / unpriced reference auctions by year: "
              + ", ".join(f"{y}:{n}" for y, n in sorted(yrs.items())))

    included, term_field, lines = learn(by_key, len(records), ref, "reference", MIN_REF_JOINED)
    print("\n".join(lines))
    print(f"term field used: {term_field}")
    cmp_lines, _ = compare(by_key, included, term_field, ref, "reference")
    print("\n".join(cmp_lines))

    api_rows, off_census, excluded_types = {}, Counter(), 0
    for k, rec in by_key.items():
        t = triple(rec)
        if t not in included:
            excluded_types += 1
            continue
        row = to_row(rec, included[t], term_field)
        ck = f"{row['Product_Type']}|{row['Term_At_Auction']}"
        if ck not in census:
            off_census[ck] += 1
            continue
        api_rows[k] = row
    print(f"API auctions kept: {len(api_rows):,}; excluded by record type: {excluded_types:,}; "
          f"excluded because the product/term is not in PF.xlsx: {sum(off_census.values()):,}")
    for ck, n in off_census.most_common(12):
        print(f"  not in PF.xlsx: {ck}: {n}")

    extras = {}
    if os.path.exists(EXTRA_PATH):
        extras = store.read_keyed(EXTRA_PATH, HEADER, KEY)
        overlap = [k for k in extras if k in api_rows]
        clash = sum(1 for k in overlap for c in VALUE_COLS if not same(c, extras[k][c], api_rows[k][c]))
        print(f"extra rows from {EXTRA_PATH}: {len(extras):,} (also in the API: {len(overlap):,}; "
              f"differing values on those: {clash})")
    else:
        print(f"no {EXTRA_PATH} (optional: rows the API lacks)")
    combined = {**extras, **api_rows}

    cnt = Counter(f"{r['Product_Type']}|{r['Term_At_Auction']}" for r in combined.values())
    short_total, differing = 0, []
    for ck in sorted(census):
        n_w, n_m = census[ck]["n"], cnt.get(ck, 0)
        short_total += max(0, n_w - n_m)
        if n_w != n_m:
            differing.append((ck, n_w, n_m))
    extra_groups = sorted(set(cnt) - set(census))
    print(f"product/term groups: {len(census) - len(differing)} of {len(census)} hold exactly the PF.xlsx "
          f"number of auctions")
    for ck, n_w, n_m in differing[:40]:
        print(f"  {ck:16s} PF.xlsx {n_w:5,}  master {n_m:5,}  difference {n_m - n_w:+,}"
              + ("   <-- fewer than PF.xlsx" if n_m < n_w else "   (more than PF.xlsx)"))
    yr = defaultdict(Counter)
    for (d, _c), r in combined.items():
        yr[r["Product_Type"]][d[:4]] += 1
    gaps = [(p, y, n_w, yr[p].get(y, 0)) for p in by_year for y, n_w in by_year[p].items()
            if yr[p].get(y, 0) < n_w]
    if gaps:
        print("years with fewer auctions than PF.xlsx (product, year, PF.xlsx, master):")
        for p, y, n_w, n_m in gaps[:60]:
            print(f"  {p} {y}: {n_w} vs {n_m}")
    missing_ref = [k for k in ref if k not in combined]
    problems = []
    if missing_ref:
        problems.append(f"{len(missing_ref)} reference auctions would be missing from the master "
                        f"(e.g. {sorted(missing_ref)[:3]})")
    if short_total > SHORT_MAX * census_total:
        problems.append(f"the master would hold {short_total:,} fewer auctions than PF.xlsx "
                        f"(limit {int(SHORT_MAX * census_total)})")
    newest_priced = max((k[0] for k in api_rows), default="")
    if not newest_priced or datetime.strptime(newest_priced, "%Y-%m-%d").date() < date.today() - timedelta(days=STALE_DAYS):
        problems.append(f"newest priced auction is {newest_priced or 'none'}, older than {STALE_DAYS} days")
    print(f"newest priced auction in the API: {newest_priced or 'none'}")
    print(f"master would hold {len(combined):,} auctions; reference auctions present: "
          f"{len(ref) - len(missing_ref)} of {len(ref)}")
    d, clash = derived_rows(combined)
    print(f"derived series would hold {len(d):,} auction dates (same-day clashes: {clash})")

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
    print(f"OK   {MASTER} SEEDED: {s['total']:,} rows, oldest {s['oldest']}, newest {s['newest']}; "
          f"corrected {s['corrected']}")
    if s["corrected"]:
        print(f"     NOTE {s['corrected']} extra-file value(s) were replaced by MAS's value; see {CORR_FILE}")
    write_derived(os.path.join(OUT_DIR, MASTER))


# ---------------------------------------------------------------- daily mode (master exists)
def daily(path):
    master = store.read_keyed(path, HEADER, KEY)
    master_max = max(k[0] for k in master)
    print(f"mode: {'WRITE' if WRITE else 'DRY RUN (nothing written)'}; master {len(master):,} rows, "
          f"newest auction {master_max}")
    records = fetch_records()
    by_key, _all = priced_index(records)
    included, term_field, lines = learn(by_key, len(records), master, "master", MIN_JOINED)
    print("\n".join(lines))
    print(f"term field used: {term_field}")
    cmp_lines, diffs = compare(by_key, included, term_field, master, "master")
    print("\n".join(cmp_lines))

    cutoff = (datetime.strptime(master_max, "%Y-%m-%d").date() - timedelta(days=LOOKBACK_DAYS)).isoformat()
    to_add, old_missing = {}, []
    for k, rec in by_key.items():
        if k in master or triple(rec) not in included:
            continue
        if k[0] >= cutoff:
            to_add[k] = to_row(rec, included[triple(rec)], term_field)
        else:
            old_missing.append(k)
    newest_priced = max((k[0] for k, r in by_key.items() if triple(r) in included), default="")
    if not newest_priced or datetime.strptime(newest_priced, "%Y-%m-%d").date() < date.today() - timedelta(days=STALE_DAYS):
        raise JobError(f"newest priced auction in the API is {newest_priced or 'none'}, older than {STALE_DAYS} days")
    print(f"newest priced auction in the API: {newest_priced}")

    changes = {}
    for k, lst in diffs.items():
        api = to_row(by_key[k], included[triple(by_key[k])], term_field)
        changes[k] = {c: api[c] for (c, _a, _b) in lst}
    print(f"joined rows with a differing value (API will win, each logged): {len(diffs)}")
    for k, lst in list(diffs.items())[:10]:
        print("  " + k[0] + " " + k[1] + ": " + "; ".join(f"{c} {a!r} -> {b!r}" for c, a, b in lst))
    print(f"API auctions older than {cutoff} that are not in the master (listed, NOT added): {len(old_missing)}")
    for k in sorted(old_missing, reverse=True)[:25]:
        print(f"  {k[0]} {k[1]} {triple(by_key[k])}")
    print(f"new auctions to add: {len(to_add)}")
    for k in sorted(to_add, reverse=True)[:20]:
        r = to_add[k]
        print(f"  {k[0]} {k[1]} {r['Product_Type']} term {r['Term_At_Auction']} cut-off {r['Cutoff_Yield_Pct']}")
    not_in_api = sum(1 for k in master if k not in by_key)
    print(f"master rows not in the API (kept): {not_in_api:,}")

    updates = dict(to_add)
    for k, vals in changes.items():
        updates[k] = vals
    if not WRITE:
        merged_preview = {**master}
        for k, v in to_add.items():
            merged_preview[k] = {c: v.get(c, "") for c in VALUE_COLS}
        d, clash = derived_rows(merged_preview)
        print(f"derived series would hold {len(d):,} auction dates (same-day clashes: {clash})")
        print("DRY RUN finished: all checks passed, nothing written. Run again with 'write' ticked.")
        return
    s = store.merge_keyed(OUT_DIR, MASTER, HEADER, KEY, updates, CORR_FILE)
    print(f"OK   {MASTER}: {s['total']:,} rows, oldest {s['oldest']}, newest {s['newest']}; "
          f"added {s['added']}, filled {s['filled']}, corrected {s['corrected']}")
    if s["corrected"]:
        print(f"     NOTE {s['corrected']} stored value(s) were changed to MAS's value; see {CORR_FILE}")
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
        print(f"FAIL {e}  (nothing written)")
        sys.exit(1)


if __name__ == "__main__":
    main()
