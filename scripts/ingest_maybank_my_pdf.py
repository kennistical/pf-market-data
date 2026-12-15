#!/usr/bin/env python3
"""Render Maybank MY FCArates.pdf, dynamically anchor columns/rows, and write USD/SGD Fixed rates to FD_Quotes.csv."""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import os
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import pypdfium2 as pdfium
import pytesseract
from PIL import Image, ImageEnhance, ImageOps

HARDCODED_PDF_PATH = Path("data/bootstrap/FCArates.pdf")
HARDCODED_DROP_DIR = Path("data/bootstrap")
DEFAULT_CSV = Path(os.environ.get("FD_QUOTES_CSV", "data/history/FD_Quotes.csv"))

MIN_REQUIRED_TENORS = 12

CSV_COLUMNS = [
    "Date Quoted",
    "Bank",
    "Ccy",
    "Type",
    "Min Deposit",
    "Valid Until",
    "1D",
    "1W",
    "1M",
    "2M",
    "3M",
    "4M",
    "5M",
    "6M",
    "7M",
    "8M",
    "9M",
    "10M",
    "11M",
    "1Y",
    "Conditions / Notes",
    "Status",
    "Retention",
]

TENOR_TO_COL: Dict[str, str] = {
    "overnight": "1D",
    "1 week": "1W",
    "1 month": "1M",
    "2 months": "2M",
    "3 months": "3M",
    "4 months": "4M",
    "5 months": "5M",
    "6 months": "6M",
    "7 months": "7M",
    "8 months": "8M",
    "9 months": "9M",
    "10 months": "10M",
    "11 months": "11M",
    "1 year": "1Y",
}

ORDERED_TENOR_KEYS = [
    "overnight",
    "1 week",
    "2 weeks",
    "3 weeks",
    "1 month",
    "2 months",
    "3 months",
    "4 months",
    "5 months",
    "6 months",
    "7 months",
    "8 months",
    "9 months",
    "10 months",
    "11 months",
    "1 year",
]


def get_sgt_now() -> dt.datetime:
    try:
        return dt.datetime.now(ZoneInfo("Asia/Singapore"))
    except Exception:
        return dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))


def parse_bool_env(val: Optional[str], default: bool = True) -> bool:
    if val is None or str(val).strip() == "":
        return default
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def resolve_target_pdfs(explicit_path: Optional[str]) -> List[Path]:
    if explicit_path:
        p = Path(explicit_path)
        return [p] if p.exists() and p.is_file() else []
    if HARDCODED_PDF_PATH.exists() and HARDCODED_PDF_PATH.is_file():
        return [HARDCODED_PDF_PATH]
    if HARDCODED_DROP_DIR.exists():
        matches = sorted(HARDCODED_DROP_DIR.glob("*.pdf"))
        return [m for m in matches if m.is_file()]
    return []


def render_first_page(pdf_path: Path, scale: float = 3.0) -> Optional[Image.Image]:
    doc = pdfium.PdfDocument(str(pdf_path))
    try:
        if len(doc) == 0:
            return None
        page = doc[0]
        bitmap = page.render(scale=scale)
        img = bitmap.to_pil().convert("RGB")
        page.close()
        return img
    finally:
        doc.close()


def prep_cell_for_ocr(crop_img: Image.Image, upscale: int = 2, contrast: float = 1.4, pad: int = 16) -> Image.Image:
    gray = ImageOps.grayscale(crop_img)
    boosted = ImageEnhance.Contrast(gray).enhance(contrast)
    resized = boosted.resize(
        (max(1, boosted.width * upscale), max(1, boosted.height * upscale)),
        Image.Resampling.LANCZOS,
    )
    return ImageOps.expand(resized, border=pad, fill=255) if pad > 0 else resized


def extract_rate_date(text: str, query_date_str: str) -> Tuple[str, bool]:
    m = re.search(
        r"\b(\d{1,2})\s*[-–—/\s]+\s*(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s*[-–—/\s]+\s*(\d{4})\b",
        text,
        re.I,
    )
    if m:
        day = int(m.group(1))
        mon = m.group(2).capitalize()[:3]
        yr = m.group(3)
        return f"{day:02d} {mon} {yr}", False
    return query_date_str, True


def ocr_words_in_box(
    img: Image.Image,
    box: Tuple[float, float, float, float],
    psms: Tuple[int, ...] = (11, 6),
    include_inverted: bool = True,
) -> List[Dict[str, object]]:
    """Run image_to_data on a fractional box (un-upscaled grayscale + optional inverted) in full-page coords."""
    w, h = img.size
    x0, y0, x1, y1 = box
    px0, py0, px1, py1 = int(w * x0), int(h * y0), int(w * x1), int(h * y1)
    gray = ImageOps.grayscale(img.crop((px0, py0, px1, py1)))
    variants = [gray, ImageOps.invert(gray)] if include_inverted else [gray]

    cw = float(max(1, px1 - px0))
    ch = float(max(1, py1 - py0))

    seen = set()
    words: List[Dict[str, object]] = []
    for variant in variants:
        for psm in psms:
            try:
                data = pytesseract.image_to_data(
                    variant,
                    config=f"--psm {psm}",
                    output_type=pytesseract.Output.DICT,
                )
            except Exception:
                continue
            for i in range(len(data["text"])):
                tok = (data["text"][i] or "").strip()
                if not tok:
                    continue
                alnum = re.sub(r"[^a-z0-9]", "", tok.lower())
                if not alnum:
                    continue
                lx = int(data["left"][i])
                ty = int(data["top"][i])
                ww = int(data["width"][i])
                hh = int(data["height"][i])
                cx = x0 + ((lx + ww / 2.0) / cw) * (x1 - x0)
                cy = y0 + ((ty + hh / 2.0) / ch) * (y1 - y0)
                key = (alnum, round(cx, 3), round(cy, 3))
                if key in seen:
                    continue
                seen.add(key)
                words.append({"text": tok, "alnum": alnum, "cx": cx, "cy": cy})
    return words


def detect_date_from_page(img: Image.Image, query_date_str: str) -> Tuple[str, bool]:
    gray = ImageOps.grayscale(img)
    for psm in (11, 6):
        try:
            txt = pytesseract.image_to_string(gray, config=f"--psm {psm}")
        except Exception:
            txt = ""
        rate_date, used_query = extract_rate_date(txt, query_date_str)
        if not used_query:
            return rate_date, False
    return query_date_str, True


def infer_tenor_row_bounds(tenor_words: List[Dict[str, object]]) -> Tuple[Optional[float], Optional[float], List[Tuple[int, float]]]:
    """Match left-column tenor labels to row indices (0..15) and return (y_first, y_last, matched_pairs)."""
    anchors: Dict[int, List[float]] = {}

    for w in tenor_words:
        alnum = str(w["alnum"])
        cy = float(w["cy"])
        cx = float(w["cx"])
        if "overnight" in alnum:
            anchors.setdefault(0, []).append(cy)
        elif alnum == "year" or alnum == "1year":
            anchors.setdefault(15, []).append(cy)
        elif alnum in ("week", "weeks", "month", "months"):
            same_row_nums = [
                o for o in tenor_words
                if abs(float(o["cy"]) - cy) < 0.015
                and float(o["cx"]) < cx
                and re.fullmatch(r"\d{1,2}", str(o["alnum"]))
            ]
            if same_row_nums:
                num = int(str(min(same_row_nums, key=lambda o: abs(cx - float(o["cx"])))["alnum"]))
                if "week" in alnum and 1 <= num <= 3:
                    anchors.setdefault(num, []).append(cy)
                elif "month" in alnum and 1 <= num <= 11:
                    anchors.setdefault(3 + num, []).append(cy)
        else:
            m_wk = re.fullmatch(r"([1-3])weeks?", alnum)
            m_mo = re.fullmatch(r"(\d{1,2})months?", alnum)
            if m_wk:
                anchors.setdefault(int(m_wk.group(1)), []).append(cy)
            elif m_mo:
                num = int(m_mo.group(1))
                if 1 <= num <= 11:
                    anchors.setdefault(3 + num, []).append(cy)

    matched = sorted((idx, sum(ys) / len(ys)) for idx, ys in anchors.items())
    if len(matched) < 2:
        return None, None, matched

    idx_min, y_min = matched[0]
    idx_max, y_max = matched[-1]
    if idx_max - idx_min < 4 or y_max <= y_min + 0.08:
        return None, None, matched

    step_y = (y_max - y_min) / float(idx_max - idx_min)
    y_first = y_min - idx_min * step_y
    y_last = y_first + 15.0 * step_y
    return y_first, y_last, matched


def detect_column_and_row_anchors(
    img: Image.Image,
) -> Tuple[Optional[float], Optional[float], float, Optional[float], Optional[float], str]:
    """Dynamically find USD Fixed X, SGD Fixed X, half_w_frac, Overnight Y, and 1-year Y."""
    hdr_words = ocr_words_in_box(img, (0.0, 0.05, 1.0, 0.42), psms=(11, 6), include_inverted=True)
    tenor_words = ocr_words_in_box(img, (0.0, 0.15, 0.30, 0.96), psms=(11, 6), include_inverted=True)

    usd_hits = [w for w in hdr_words if str(w["alnum"]) == "usd"]
    sgd_hits = [w for w in hdr_words if str(w["alnum"]) == "sgd"]

    usd_hdr_x = sum(float(w["cx"]) for w in usd_hits) / len(usd_hits) if usd_hits else None
    sgd_hdr_x = sum(float(w["cx"]) for w in sgd_hits) / len(sgd_hits) if sgd_hits else None

    usd_fixed_x: Optional[float] = None
    sgd_fixed_x: Optional[float] = None
    half_w_frac = 0.0145

    if usd_hdr_x is not None and sgd_hdr_x is not None and sgd_hdr_x > usd_hdr_x + 0.25:
        col_w = (sgd_hdr_x - usd_hdr_x) / 14.5
        usd_fixed_x = usd_hdr_x
        sgd_fixed_x = sgd_hdr_x - 0.5 * col_w
        half_w_frac = max(0.011, min(0.018, col_w * 0.42))

    y_first, y_last, matched_rows = infer_tenor_row_bounds(tenor_words)

    diag_parts = [
        f"usd_hdr={round(usd_hdr_x, 4) if usd_hdr_x else None}",
        f"sgd_hdr={round(sgd_hdr_x, 4) if sgd_hdr_x else None}",
        f"matched_rows={[(i, round(y, 4)) for i, y in matched_rows[:8]]}",
    ]
    if usd_fixed_x is None or sgd_fixed_x is None:
        sample_hdr = [(w["text"], round(float(w["cx"]), 3), round(float(w["cy"]), 3)) for w in hdr_words[:25]]
        diag_parts.append(f"hdr_sample={sample_hdr}")
    if y_first is None or y_last is None:
        sample_ten = [(w["text"], round(float(w["cx"]), 3), round(float(w["cy"]), 3)) for w in tenor_words[:25]]
        diag_parts.append(f"tenor_sample={sample_ten}")

    return usd_fixed_x, sgd_fixed_x, half_w_frac, y_first, y_last, " | ".join(diag_parts)


def parse_cell_rate(raw: str) -> Optional[str]:
    txt = (raw or "").strip().replace(",", ".")
    m = re.search(r"\b(\d{1,2}\.\d{2})\b", txt)
    if m:
        val = float(m.group(1))
        if 0.05 <= val <= 25.0:
            return f"{val:.2f}%"
    digits_only = re.sub(r"[^0-9]", "", txt)
    if len(digits_only) == 3:
        val = float(f"{digits_only[0]}.{digits_only[1:]}")
        if 0.05 <= val <= 25.0:
            return f"{val:.2f}%"
    return None


def ocr_single_cell(cell_img: Image.Image) -> Optional[str]:
    prepped = prep_cell_for_ocr(cell_img, upscale=2, contrast=1.5, pad=16)
    configs = [
        "--psm 7",
        "--psm 7 -c tessedit_char_whitelist=0123456789.",
        "--psm 6",
        "--psm 8 -c tessedit_char_whitelist=0123456789.",
    ]
    for cfg in configs:
        try:
            out = pytesseract.image_to_string(prepped, config=cfg)
        except Exception:
            out = ""
        parsed = parse_cell_rate(out)
        if parsed is not None:
            return parsed
    return None


def extract_column_from_anchors(
    img: Image.Image,
    col_cx: float,
    y_first: float,
    y_last: float,
    half_w_frac: float,
) -> Tuple[Dict[str, str], List[str]]:
    w, h = img.size
    num_rows = len(ORDERED_TENOR_KEYS)
    step_y = (y_last - y_first) / float(num_rows - 1)
    half_h_frac = step_y * 0.36

    x0 = max(0, int(w * (col_cx - half_w_frac)))
    x1 = min(w, int(w * (col_cx + half_w_frac)))

    rates: Dict[str, str] = {}
    dbg: List[str] = []
    for idx, tenor_key in enumerate(ORDERED_TENOR_KEYS):
        cy = y_first + idx * step_y
        ry0 = max(0, int(h * (cy - half_h_frac)))
        ry1 = min(h, int(h * (cy + half_h_frac)))
        val = ocr_single_cell(img.crop((x0, ry0, x1, ry1)))
        if val is not None:
            rates[tenor_key] = val
            dbg.append(f"{idx}:{val}")
        else:
            dbg.append(f"{idx}:NA")
    return rates, dbg


def extract_usd_sgd_fixed(
    img: Image.Image,
    query_date_str: str,
) -> Tuple[str, bool, Dict[str, str], Dict[str, str], str]:
    rate_date, used_query_date = detect_date_from_page(img, query_date_str)
    usd_x, sgd_x, half_w, y_first, y_last, anchor_diag = detect_column_and_row_anchors(img)

    usd_rates: Dict[str, str] = {}
    usd_dbg: List[str] = []
    sgd_rates: Dict[str, str] = {}
    sgd_dbg: List[str] = []

    if y_first is not None and y_last is not None and y_last > y_first + 0.15:
        if usd_x is not None:
            usd_rates, usd_dbg = extract_column_from_anchors(img, usd_x, y_first, y_last, half_w)
        if sgd_x is not None:
            sgd_rates, sgd_dbg = extract_column_from_anchors(img, sgd_x, y_first, y_last, half_w)

    diag = (
        f"img={img.width}x{img.height} | "
        f"usd_x={round(usd_x, 4) if usd_x else None} | sgd_x={round(sgd_x, 4) if sgd_x else None} | "
        f"half_w={round(half_w, 4)} | "
        f"y_rows=({round(y_first, 4) if y_first else None}, {round(y_last, 4) if y_last else None}) | "
        f"{anchor_diag} | usd={usd_dbg} | sgd={sgd_dbg}"
    )
    return rate_date, used_query_date, usd_rates, sgd_rates, diag


def build_row(
    rate_date: str,
    used_query_date: bool,
    ccy: str,
    tenor_rates: Dict[str, str],
) -> Dict[str, str]:
    row = {col: "" for col in CSV_COLUMNS}
    row["Date Quoted"] = rate_date
    row["Bank"] = "Maybank MY"
    row["Ccy"] = ccy
    row["Type"] = "Fixed"
    for label, col in TENOR_TO_COL.items():
        if label in tenor_rates:
            row[col] = tenor_rates[label]
    notes_parts = []
    for extra in ("2 weeks", "3 weeks"):
        if extra in tenor_rates:
            notes_parts.append(f"{extra}={tenor_rates[extra]}")
    date_note = "Date=Query Date (SGT)" if used_query_date else "Date=Printed on PDF"
    extra_str = f"; {', '.join(notes_parts)}" if notes_parts else ""
    row["Conditions / Notes"] = f"Automated PDF OCR (Fixed col only; {date_note}{extra_str})"
    row["Status"] = "ACTIVE"
    row["Retention"] = "KEEP"
    return row


def upsert_csv(csv_path: Path, new_rows: List[Dict[str, str]]) -> None:
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    existing: List[Dict[str, str]] = []
    fieldnames = list(CSV_COLUMNS)

    if csv_path.exists() and csv_path.stat().st_size > 0:
        with csv_path.open("r", newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames:
                fieldnames = list(reader.fieldnames)
            for r in reader:
                existing.append({col: (r.get(col) or "") for col in fieldnames})

    replace_keys = {(r["Date Quoted"], r["Bank"], r["Ccy"], r["Type"]) for r in new_rows}
    kept = [
        r
        for r in existing
        if (r.get("Date Quoted", ""), r.get("Bank", ""), r.get("Ccy", ""), r.get("Type", ""))
        not in replace_keys
    ]
    for nr in new_rows:
        kept.append({col: nr.get(col, "") for col in fieldnames})

    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(kept)


def main() -> int:
    parser = argparse.ArgumentParser(description="OCR Maybank MY PDF into FD_Quotes.csv")
    parser.add_argument("--pdf", default=os.environ.get("MBMY_PDF_PATH", ""), help="Optional PDF path")
    parser.add_argument("--csv", default=str(DEFAULT_CSV), help="Target CSV path")
    parser.add_argument(
        "--delete-pdf",
        dest="delete_pdf",
        action="store_true",
        default=parse_bool_env(os.environ.get("MBMY_DELETE_PDF"), default=True),
        help="Delete processed PDF file after successful CSV upsert",
    )
    parser.add_argument(
        "--keep-pdf",
        dest="delete_pdf",
        action="store_false",
        help="Keep processed PDF file after successful CSV upsert",
    )
    args = parser.parse_args()

    query_date_str = get_sgt_now().strftime("%d %b %Y")
    pdfs = resolve_target_pdfs(args.pdf or None)
    if not pdfs:
        print(f"No PDF found at {HARDCODED_PDF_PATH} or in {HARDCODED_DROP_DIR}. Nothing to ingest.")
        return 0

    rows_to_write: List[Dict[str, str]] = []
    processed_pdfs: List[Path] = []

    for pdf_path in pdfs:
        print(f"Rendering {pdf_path}...")
        img = render_first_page(pdf_path, scale=3.0)
        if img is None:
            print(f"WARN: Empty PDF {pdf_path}")
            continue

        rate_date, used_query_date, usd_rates, sgd_rates, diag = extract_usd_sgd_fixed(img, query_date_str)
        print(f"Date Quoted: {rate_date} (fallback_to_query_date={used_query_date})")
        print(f"USD Fixed ({len(usd_rates)}): {usd_rates}")
        print(f"SGD Fixed ({len(sgd_rates)}): {sgd_rates}")
        print(f"OCR Diag: {diag}")

        if len(usd_rates) < MIN_REQUIRED_TENORS or len(sgd_rates) < MIN_REQUIRED_TENORS:
            print(
                f"ERROR: Incomplete extraction (USD={len(usd_rates)}, SGD={len(sgd_rates)}; "
                f"need >= {MIN_REQUIRED_TENORS} each). Leaving {args.csv} untouched and keeping {pdf_path}."
            )
            return 1

        rows_to_write.append(build_row(rate_date, used_query_date, "USD", usd_rates))
        rows_to_write.append(build_row(rate_date, used_query_date, "SGD", sgd_rates))
        processed_pdfs.append(pdf_path)

    if rows_to_write:
        upsert_csv(Path(args.csv), rows_to_write)
        print(f"Updated {args.csv} with {len(rows_to_write)} Maybank MY rows.")
        if args.delete_pdf:
            for pdf_path in processed_pdfs:
                pdf_path.unlink(missing_ok=True)
                print(f"Deleted processed PDF: {pdf_path}")
        else:
            print("Keeping processed PDF(s) (--keep-pdf / MBMY_DELETE_PDF=false).")

    return 0


if __name__ == "__main__":
    sys.exit(main())
