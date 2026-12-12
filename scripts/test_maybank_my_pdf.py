#!/usr/bin/env python3
"""Standalone testing script for Maybank MY FCArates.pdf (USD & SGD)."""

from __future__ import annotations

import io
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional

import requests

PDF_URL = os.environ.get(
    "MBMY_PDF_URL",
    "https://www.maybank2u.com.my/iwov-resources/pdf/personal/rates/FCArates.pdf",
)
PAGE_URL = os.environ.get(
    "MBMY_PAGE_URL",
    "https://www.maybank2u.com.my/maybank2u/malaysia/en/business/rates/fca_rates.page",
)
LOCAL_PDF_PATH = os.environ.get("MBMY_PDF_PATH", "").strip()
EXIT_ZERO_ON_BLOCK = os.environ.get("MBMY_EXIT_ZERO_ON_BLOCK", "true").strip().lower() in (
    "1",
    "true",
    "yes",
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
        if any(t.strip() for t in pages_text):
            return pages_text
    except Exception as exc:
        print(f"WARN: pypdf extraction unavailable/failed ({exc}); trying pdfplumber fallback.")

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


def is_pdf_bytes(data: bytes, content_type: str = "") -> bool:
    return bool(data) and (data.startswith(b"%PDF") or "pdf" in (content_type or "").lower())


def load_local_pdf(path_str: str) -> Optional[bytes]:
    p = Path(path_str)
    if not p.exists() or not p.is_file():
        print(f"Local PDF not found: {p}")
        return None
    data = p.read_bytes()
    print(f"Loaded local PDF {p} ({len(data)} bytes)")
    return data if is_pdf_bytes(data, "application/pdf") else None


def fetch_pdf_fast(url: str) -> Optional[bytes]:
    headers = {
        "User-Agent": UA,
        "Accept": "application/pdf,application/octet-stream,*/*;q=0.8",
        "Accept-Language": "en-MY,en;q=0.9",
        "Referer": PAGE_URL,
        "Connection": "close",
    }
    t0 = time.time()
    try:
        resp = requests.get(url, headers=headers, timeout=(5, 10), allow_redirects=True)
        ct = resp.headers.get("Content-Type", "")
        print(f"requests ({round(time.time() - t0, 2)}s): status={resp.status_code}, ct={ct}, bytes={len(resp.content)}")
        if resp.status_code == 200 and is_pdf_bytes(resp.content, ct):
            return resp.content
    except Exception as exc:
        print(f"requests error ({round(time.time() - t0, 2)}s): {type(exc).__name__}: {exc}")

    t1 = time.time()
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = resp.read()
            ct = resp.headers.get("Content-Type", "")
            print(f"urllib ({round(time.time() - t1, 2)}s): status={resp.status}, ct={ct}, bytes={len(data)}")
            if is_pdf_bytes(data, ct):
                return data
    except Exception as exc:
        print(f"urllib error ({round(time.time() - t1, 2)}s): {type(exc).__name__}: {exc}")

    t2 = time.time()
    try:
        proc = subprocess.run(
            [
                "curl",
                "-sS",
                "-L",
                "--http1.1",
                "--connect-timeout",
                "5",
                "--max-time",
                "10",
                "-A",
                UA,
                "-e",
                PAGE_URL,
                url,
            ],
            capture_output=True,
            timeout=12,
        )
        out = proc.stdout or b""
        err = (proc.stderr or b"").decode("utf-8", errors="ignore").strip()
        print(f"curl --http1.1 ({round(time.time() - t2, 2)}s): rc={proc.returncode}, bytes={len(out)}, err={err[:120]}")
        if proc.returncode == 0 and is_pdf_bytes(out, ""):
            return out
    except Exception as exc:
        print(f"curl --http1.1 error ({round(time.time() - t2, 2)}s): {type(exc).__name__}: {exc}")

    return None


def main() -> int:
    if LOCAL_PDF_PATH:
        pdf_bytes = load_local_pdf(LOCAL_PDF_PATH)
    else:
        print(f"Testing Maybank MY FCArates.pdf from: {PDF_URL}")
        pdf_bytes = fetch_pdf_fast(PDF_URL)

    if not pdf_bytes:
        print(
            "RESULT: Maybank MY FCArates.pdf timed out/blocked on automated cloud runner. "
            "Keep Maybank MY as manual / local entry."
        )
        return 0 if EXIT_ZERO_ON_BLOCK else 1

    pages = extract_pdf_pages_text(pdf_bytes)
    full_text = "\n".join(pages)
    print(f"Extracted PDF pages: {len(pages)}, total text chars: {len(full_text)}")
    if len(full_text.strip()) < 50:
        print(
            "RESULT: PDF downloaded, but little/no selectable text layer was found "
            "(likely an image/scanned rate board); manual/visual check required."
        )
        return 0 if EXIT_ZERO_ON_BLOCK else 2

    for ccy in ("USD", "SGD"):
        parsed = parse_currency_lines(full_text, ccy)
        print(f"Parsed {ccy} matches: {parsed if parsed else 'None (check table/image layout in sample)'}")

    print("\n--- Sample PDF Text (first 1200 chars) ---")
    print(full_text[:1200])
    return 0


if __name__ == "__main__":
    sys.exit(main())
