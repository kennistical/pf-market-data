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
import re
import sys
import time
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from html.parser import HTMLParser
from urllib.parse import urlsplit

import requests

import store

OUT_DIR = os.environ.get("OUT_DIR", "data/history")
CORR_FILE = "_corrections_mas_api.csv"
BASE = "https://eservices.mas.gov.sg/apimg-gw/server/"
PAGE = 1000
MAX_PAGES = 100
TIMEOUT_SECONDS = 90
MAX_ATTEMPTS = 3
PREVIEW_MAX_CHARS = 240

SAFE_RESPONSE_HEADERS = (
    "Content-Type",
    "Content-Length",
    "Retry-After",
    "Date",
    "Server",
    "Via",
    "X-Request-Id",
    "X-Correlation-Id",
    "CF-Ray",
    "X-Amzn-Requestid",
)

MAINTENANCE_PATTERNS = (
    "under maintenance",
    "scheduled maintenance",
    "planned maintenance",
    "undergoing maintenance",
    "down for maintenance",
    "site maintenance",
    "system maintenance",
    "temporarily unavailable",
)

_HTML_SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "template"})
_HTML_BLOCK_TAGS = frozenset({
    "address", "article", "aside", "br", "dd", "div", "dl", "dt",
    "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2",
    "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol",
    "p", "pre", "section", "table", "td", "th", "tr", "ul",
})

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


class _HTMLTextExtractor(HTMLParser):
    """Extract <title> and visible body text while ignoring <style>, <script>, etc."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._head_depth = 0
        self._title_depth = 0
        self.title_parts = []
        self.body_parts = []

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t in _HTML_SKIP_TAGS:
            self._skip_depth += 1
        elif t == "head":
            self._head_depth += 1
        elif t == "title":
            self._title_depth += 1
        elif t in _HTML_BLOCK_TAGS and self._skip_depth == 0 and self._head_depth == 0:
            self.body_parts.append(" ")

    def handle_startendtag(self, tag, attrs):
        t = tag.lower()
        if t in _HTML_BLOCK_TAGS and self._skip_depth == 0 and self._head_depth == 0:
            self.body_parts.append(" ")

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in _HTML_SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif t == "head" and self._head_depth > 0:
            self._head_depth -= 1
        elif t == "title" and self._title_depth > 0:
            self._title_depth -= 1
        elif t in _HTML_BLOCK_TAGS and self._skip_depth == 0 and self._head_depth == 0:
            self.body_parts.append(" ")

    def handle_data(self, data):
        if self._skip_depth > 0:
            return
        if self._title_depth > 0:
            self.title_parts.append(data)
        elif self._head_depth == 0:
            self.body_parts.append(data)


def _extract_html_summary(text):
    """Return (title, visible_body_text) from an HTML payload, whitespace-normalized."""
    if not text:
        return "", ""
    parser = _HTMLTextExtractor()
    try:
        parser.feed(text)
        parser.close()
    except Exception:
        return "", ""
    title = re.sub(r"\s+", " ", "".join(parser.title_parts)).strip()
    body_text = re.sub(r"\s+", " ", "".join(parser.body_parts)).strip()
    return title, body_text


def _is_maintenance_html(status_code, kind, html_title, html_text):
    """Return True when an HTTP 200 HTML response matches a known maintenance page."""
    if status_code != 200 or kind != "html":
        return False
    haystack = re.sub(r"\s+", " ", f"{html_title} {html_text}").strip().lower()
    if not haystack:
        return False
    return any(pattern in haystack for pattern in MAINTENANCE_PATTERNS)


def _redact_secrets(text, secrets=()):
    """Replace any non-empty secret value in text with [REDACTED]."""
    out = str(text)
    for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
        out = out.replace(secret, "[REDACTED]")
    return out


def _sanitize_preview(text, secrets=(), max_len=PREVIEW_MAX_CHARS):
    """Return a single-line, secret-scrubbed, truncated preview of response text."""
    if text is None or text == "":
        return "<empty>"
    redacted = _redact_secrets(text, secrets)
    if redacted.strip() == "":
        return f"<whitespace-only chars={len(redacted)}>"
    # Collapse standard whitespace first, then escape remaining control chars
    # and UTF-8 BOM so hidden characters stay visible on a single log line.
    compact = re.sub(r"[\t\r\n]+", " ", redacted).strip()
    compact = re.sub(r" {2,}", " ", compact)
    escaped_chars = []
    for ch in compact:
        code = ord(ch)
        if code < 32 or code == 127 or ch == "\ufeff":
            escaped_chars.append(f"\\u{code:04x}")
        else:
            escaped_chars.append(ch)
    safe = "".join(escaped_chars)
    if len(safe) > max_len:
        return safe[:max_len] + f"... [truncated, total_chars={len(redacted)}]"
    return safe


def _classify_body(text, content_type=""):
    """Give a short human-readable hint about what kind of payload came back."""
    if text is None or text == "":
        return "empty"
    if text.strip() == "":
        return "whitespace-only"
    if text.startswith("\ufeff"):
        return "bom-prefixed"
    lead = text.lstrip()[:64].lower()
    if lead.startswith(("<!doctype html", "<html", "<head", "<body")):
        return "html"
    if lead.startswith("<?xml"):
        return "xml"
    if lead.startswith(("{", "[")):
        return "json-like"
    ct = str(content_type or "").lower()
    if "text/html" in ct or "application/xhtml" in ct:
        return "html"
    return "text"


def _inspect_response(r, secrets=(), include_preview=True):
    """Return (diag_str, kind, html_title, html_text) without ever logging request headers."""
    text = r.text if isinstance(r.text, str) else ""
    raw_bytes = len(r.content) if isinstance(r.content, (bytes, bytearray)) else 0
    headers = getattr(r, "headers", None) or {}
    content_type = headers.get("Content-Type", "")
    kind = _classify_body(text, content_type)
    html_title, html_text = _extract_html_summary(text) if kind == "html" else ("", "")
    parts = [
        f"http={r.status_code}",
        f"kind={kind}",
        f"bytes={raw_bytes}",
        f"chars={len(text)}",
    ]
    if r.history:
        chain = [f"{h.status_code}" for h in r.history]
        parts.append(f"redirects={len(r.history)}({'>'.join(chain)})")
        final = urlsplit(str(getattr(r, "url", "") or ""))
        if final.scheme and final.netloc:
            parts.append(f"final_url={final.scheme}://{final.netloc}{final.path}")
    for hdr in SAFE_RESPONSE_HEADERS:
        val = headers.get(hdr)
        if val:
            key_name = hdr.lower().replace("-", "_")
            parts.append(f"{key_name}={_sanitize_preview(val, secrets, max_len=120)!r}")
    if kind == "html" and html_title:
        parts.append(f"html_title={_sanitize_preview(html_title, secrets, max_len=120)!r}")
    if include_preview:
        preview_src = html_text if (kind == "html" and html_text) else text
        parts.append(f"preview={_sanitize_preview(preview_src, secrets)!r}")
    return "; ".join(parts), kind, html_title, html_text


def _format_response_diag(r, secrets=(), include_preview=True):
    """Build a single-line diagnostic summary of an HTTP response (never logs request headers)."""
    diag, *_ = _inspect_response(r, secrets=secrets, include_preview=include_preview)
    return diag


def get_page(session, key, url, start, dataset_name="API", secrets=()):
    """Return (rows, has_next). has_next is None when the response has no 'links' section."""
    all_secrets = tuple(s for s in (secrets or ()) if s) + ((key,) if key else ())
    last_err = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        started = time.monotonic()
        try:
            r = session.get(
                url,
                params={"$start_index": start, "$count": PAGE},
                headers={"KeyId": key, "Accept": "application/json"},
                timeout=TIMEOUT_SECONDS,
            )
            if r.status_code in (401, 403):
                diag = _format_response_diag(r, all_secrets)
                err = JobError(
                    f"MAS rejected the key (HTTP {r.status_code}); check the secret "
                    f"and the key's expiry date [{diag}]"
                )
                err.fatal = True
                raise err
            if r.status_code != 200:
                diag = _format_response_diag(r, all_secrets)
                err = JobError(f"HTTP {r.status_code} [{diag}]")
                err.fatal = 400 <= r.status_code < 500 and r.status_code != 429
                raise err
            try:
                body = json.loads(r.text, parse_float=str)  # keep numbers exactly as MAS wrote them
            except ValueError as ve:
                diag, kind, html_title, html_text = _inspect_response(r, all_secrets)
                if _is_maintenance_html(r.status_code, kind, html_title, html_text):
                    err = JobError(
                        f"upstream maintenance page (HTTP {r.status_code}); "
                        f"retry after maintenance window [{diag}]"
                    )
                    err.fatal = True
                    err.skip_retry_reason = "upstream maintenance"
                    raise err from ve
                raise JobError(
                    f"{type(ve).__name__}: {_sanitize_preview(ve, all_secrets)} [{diag}]"
                ) from ve
            if isinstance(body, list):
                body = body[0] if body else {}
            if not isinstance(body, dict):
                diag = _format_response_diag(r, all_secrets)
                raise JobError(
                    f"unexpected JSON root type {type(body).__name__} [{diag}]"
                )
            if body and "elements" not in body:
                keys = sorted(str(k) for k in body.keys())[:10]
                diag = _format_response_diag(r, all_secrets)
                print(
                    f"WARN {dataset_name} start_index={start} attempt {attempt}/{MAX_ATTEMPTS}: "
                    f"HTTP 200 JSON missing 'elements' (keys={keys}) [{diag}]",
                    flush=True,
                )
            rows = [e for e in (body.get("elements") or []) if isinstance(e, dict)]
            links = body.get("links")
            has_next = None if links is None else any(l.get("rel") == "next" for l in links)
            return rows, has_next
        except (requests.RequestException, ValueError, JobError) as e:
            elapsed = time.monotonic() - started
            err_msg = _redact_secrets(e, all_secrets)
            last_err = f"{type(e).__name__}: {err_msg}"
            is_fatal = isinstance(e, JobError) and (
                getattr(e, "fatal", False) or "rejected" in str(e)
            )
            if is_fatal:
                reason = getattr(e, "skip_retry_reason", "fatal")
                next_action = f"not retrying ({reason})"
            elif attempt < MAX_ATTEMPTS:
                delay = 5 * attempt
                next_action = f"retrying in {delay}s"
            else:
                next_action = "exhausted retries"
            # Prefix with WARN (not FAIL) and dataset_name (not CSV filename) so
            # workflow log parsers never misclassify a recovered retry as a failure.
            print(
                f"WARN {dataset_name} start_index={start} attempt {attempt}/{MAX_ATTEMPTS} "
                f"failed in {elapsed:.1f}s ({last_err}); {next_action}",
                flush=True,
            )
            if is_fatal:
                break
            if attempt < MAX_ATTEMPTS:
                time.sleep(5 * attempt)
    raise JobError(f"request at start_index {start} failed ({last_err})")


def fetch_all(session, key, url, dataset_name="API", secrets=()):
    rows, start = [], 0
    for _ in range(MAX_PAGES):
        page, has_next = get_page(
            session, key, url, start, dataset_name=dataset_name, secrets=secrets
        )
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


def run_dataset(session, ds, secrets=()):
    key = os.environ.get(ds["key_env"], "").strip()
    if not key:
        raise JobError(f"{ds['key_env']} is not set")
    raw = fetch_all(session, key, ds["url"], dataset_name=ds["name"], secrets=secrets)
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
        f"stored dates not in source (kept) {s['not_in_source']}",
        flush=True,
    )
    if s["corrected"]:
        print(
            f"     NOTE {s['corrected']} stored value(s) were revised by MAS; see {CORR_FILE}",
            flush=True,
        )


def main():
    session = requests.Session()
    all_secrets = tuple(
        os.environ.get(d["key_env"], "").strip()
        for d in DATASETS
        if os.environ.get(d["key_env"], "").strip()
    )
    failed = []
    for ds in DATASETS:
        try:
            run_dataset(session, ds, secrets=all_secrets)
        except (JobError, store.StoreError) as e:
            failed.append(ds["file"])
            print(f"FAIL {ds['file']}: {e}  (file left unchanged)", flush=True)
    if failed:
        sys.exit(f"{len(failed)} file(s) failed: {', '.join(failed)}")


if __name__ == "__main__":
    main()
