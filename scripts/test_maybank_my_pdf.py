#!/usr/bin/env python3
"""Standalone testing script for Maybank MY FCArates.pdf (USD & SGD)."""

from __future__ import annotations

import io
import os
import re
import sys
from typing import Dict, List, Optional

import requests
from bs4 import BeautifulSoup

PDF_URL = os.environ.get(
    "MBMY_PDF_URL",
    "https://www.maybank2u.com.my/iwov-resources/pdf/personal/rates/FCArates.pdf",
)
PAGE_URL = os.environ.get(
    "MBMY_PAGE_URL",
    "https://www.maybank2u.com.my/maybank2u/malaysia/en/business/rates/fca_rates.page",
)
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
TENORS = ["1D", "1W", "1M", "2M", "3M", "4M", "5M", "6M", "7M", "8M", "9M", "10M", "11M", "1Y"]


def normalize_tenor(label: str) -> Optional[str]:
    s = re.sub(r"\s+", " ", str(label or "")).strip().lower()
    s = re.sub(r"mths?|months?", "m", s)
    s = re.sub(r"wks?|weeks?", "w", s)
    s = re.sub(r"days?", "d", s)
    s = re.sub(r"years?|yrs?", "y", s)
    m = re.search(r"\b(\d{1,2})\s*-?\s*([dwmy])\b", s)
    if not m:
        return None
    n, u = int(m.group(1)), m.group(2).upper()
    if u == "D":
        return "1D" if n == 1 else None
    if u == "W":
        return "1W" if n == 1 else None
    if u == "Y":
        return "1Y" if n == 1 else None
    if n == 12:
        return "1Y"
    return f"{n}M" if 1 <= n <= 11 else None


def extract_pdf_pages_text(pdf_bytes: bytes) -> List[str]:
    pages_text: List[str] = []
    try:
        from pypdf import PdfReader  # type: ignore

        reader = PdfReader(io.BytesIO(pdf_bytes))
        for page in reader.pages:
            pages_text.append(page.extract_text() or "")
        return pages_text
    except Exception as exc:
        print(f"WARN: pypdf extraction unavailable/failed ({exc}); trying pdfplumber/pypdfium2 fallback.")

    try:
        import pdfplumber  # type: ignore

        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for page in pdf.pages:
                pages_text.append(page.extract_text() or "")
        return pages_text
    except Exception as exc:
        print(f"WARN: pdfplumber extraction failed ({exc})")
    return pages_text


def parse_currency_lines(text: str, ccy: str) -> Dict[str, str]:
    found: Dict[str, str] = {}
    for line in text.splitlines():
        cleaned = re.sub(r"\s+", " ", line).strip()
        if not cleaned or not re.search(rf"\b{re.escape(ccy)}\b", cleaned, re.I):
            continue
        tk = normalize_tenor(cleaned)
        pcts = re.findall(r"\b(\d{1,2}\.\d{1,4})\s*%?", cleaned)
        if tk and pcts:
            found[tk] = f"{float(pcts[0]):.2f}%"
    return found


def fetch_pdf_via_requests(url: str) -> Optional[bytes]:
    headers = {
        "User-Agent": UA,
        "Accept": "application/pdf,application/octet-stream,*/*;q=0.8",
        "Accept-Language": "en-MY,en;q=0.9",
        "Referer": PAGE_URL,
        "Connection": "close",
    }
    try:
        resp = requests.get(url, headers=headers, timeout=(15, 45), allow_redirects=True)
        print(f"requests status={resp.status_code}, content-type={resp.headers.get('Content-Type', '')}, bytes={len(resp.content)}")
        if resp.status_code == 200 and (resp.content.startswith(b"%PDF") or "pdf" in resp.headers.get("Content-Type", "").lower()):
            return resp.content
    except Exception as exc:
        print(f"requests error: {type(exc).__name__}: {exc}")
    return None


def main() -> int:
    print(f"Testing Maybank MY FCArates.pdf from: {PDF_URL}")
    pdf_bytes = fetch_pdf_via_requests(PDF_URL)
    if not pdf_bytes:
        print("RESULT: Direct requests PDF download blocked/timed out/non-PDF. Manual/browser check needed.")
        return 1

    pages = extract_pdf_pages_text(pdf_bytes)
    full_text = "\n".join(pages)
    print(f"Extracted PDF pages: {len(pages)}, total text chars: {len(full_text)}")
    if len(full_text.strip()) < 50:
        print("RESULT: PDF has little/no embedded text layer (likely scanned/image board); inspect PDF visually.")
        return 2

    for ccy in ("USD", "SGD"):
        parsed = parse_currency_lines(full_text, ccy)
        print(f"Parsed {ccy} matches: {parsed if parsed else 'None (check table/image layout in sample)'}")

    print("\n--- Sample PDF Text (first 1200 chars) ---")
    print(full_text[:1200])
    return 0


if __name__ == "__main__":
    sys.exit(main())
