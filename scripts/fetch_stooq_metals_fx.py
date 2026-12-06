import csv
import io
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

from playwright.sync_api import sync_playwright


SGT = ZoneInfo("Asia/Singapore")

HEADERS = [
    "Date",
    "Open",
    "High",
    "Low",
    "Close",
]

BOOTSTRAP_DIR = Path("data/bootstrap")
HISTORY_DIR = Path("data/history")
DEBUG_DIR = Path("/tmp/stooq-diagnostics")

MAX_DX_PAGES = 400
PAGE_TIMEOUT_MS = 60000


@dataclass(frozen=True)
class Instrument:
    name: str
    ticker: str
    bootstrap: Path | None
    output: Path


INSTRUMENTS = (
    Instrument(
        "Gold / USD",
        "xauusd",
        BOOTSTRAP_DIR / "XAUUSD.csv",
        HISTORY_DIR / "gold_usd.csv",
    ),
    Instrument(
        "Silver / USD",
        "xagusd",
        BOOTSTRAP_DIR / "XAGUSD.csv",
        HISTORY_DIR / "silver_usd.csv",
    ),
    Instrument(
        "U.S. Dollar Index",
        "dx.f",
        None,
        HISTORY_DIR / "dollar_index.csv",
    ),
)

DX_REFERENCE = BOOTSTRAP_DIR / "DXF.csv"


def parse_date(value: str) -> date:
    value = value.strip()

    for fmt in (
        "%Y-%m-%d",
        "%d-%b-%y",
        "%d %b %Y",
        "%d %B %Y",
    ):
        try:
            return datetime.strptime(
                value,
                fmt,
            ).date()

        except ValueError:
            pass

    raise ValueError(
        f"Unrecognized date: {value!r}"
    )


def normalize_number(
    value: str,
    field: str,
) -> str:
    cleaned = value.strip().replace(",", "")

    try:
        number = Decimal(cleaned)

    except InvalidOperation as exc:
        raise ValueError(
            f"Invalid {field}: {value!r}"
        ) from exc

    if (
        not number.is_finite()
        or number <= 0
    ):
        raise ValueError(
            f"{field} must be positive: "
            f"{value!r}"
        )

    text = format(
        number,
        "f",
    )

    if "." in text:
        text = text.rstrip("0").rstrip(".")

    return text


def validate_ohlc(
    day: date,
    values: tuple[
        str,
        str,
        str,
        str,
    ],
) -> None:
    open_value = Decimal(values[0])
    high_value = Decimal(values[1])
    low_value = Decimal(values[2])
    close_value = Decimal(values[3])

    if (
        high_value
        < max(
            open_value,
            low_value,
            close_value,
        )
        or low_value
        > min(
            open_value,
            high_value,
            close_value,
        )
    ):
        raise ValueError(
            f"{day}: inconsistent OHLC "
            f"{values}"
        )


def load_ohlc_csv(
    path: Path,
    label: str,
) -> dict[
    date,
    tuple[
        str,
        str,
        str,
        str,
    ],
]:
    if not path.exists():
        raise RuntimeError(
            f"Missing {label}: {path}"
        )

    observations = {}

    with path.open(
        "r",
        newline="",
        encoding="utf-8-sig",
    ) as handle:
        reader = csv.DictReader(handle)

        if reader.fieldnames != HEADERS:
            raise RuntimeError(
                f"{label}: expected "
                f"{HEADERS}, found "
                f"{reader.fieldnames}"
            )

        for line_number, row in enumerate(
            reader,
            start=2,
        ):
            try:
                observation_date = parse_date(
                    row["Date"]
                )

                values = tuple(
                    normalize_number(
                        row[field],
                        field,
                    )
                    for field in HEADERS[1:]
                )

                validate_ohlc(
                    observation_date,
                    values,
                )

            except Exception as exc:
                raise RuntimeError(
                    f"{label}: invalid row "
                    f"{line_number}: "
                    f"{row}; {exc}"
                ) from exc

            if (
                observation_date
                in observations
            ):
                raise RuntimeError(
                    f"{label}: duplicate date "
                    f"{observation_date}"
                )

            observations[
                observation_date
            ] = values

    return observations


def load_existing(
    path: Path,
    label: str,
):
    if path.exists():
        return load_ohlc_csv(
            path,
            label,
        )

    return {}


def load_dx_reference() -> dict[
    date,
    Decimal,
]:
    if not DX_REFERENCE.exists():
        return {}

    reference = {}

    with DX_REFERENCE.open(
        "r",
        newline="",
        encoding="utf-8-sig",
    ) as handle:
        reader = csv.DictReader(handle)

        if (
            not reader.fieldnames
            or len(reader.fieldnames) < 2
        ):
            raise RuntimeError(
                "DXF.csv must contain "
                "Date and value columns"
            )

        date_column = reader.fieldnames[0]
        value_column = reader.fieldnames[1]

        for row in reader:
            raw_date = (
                row.get(date_column)
                or ""
            ).strip()

            raw_value = (
                row.get(value_column)
                or ""
            ).strip()

            if (
                not raw_date
                or not raw_value
            ):
                continue

            reference[
                parse_date(raw_date)
            ] = Decimal(
                raw_value.replace(",", "")
            )

    return reference


def extract_table_rows(
    page,
) -> dict[
    date,
    tuple[
        str,
        str,
        str,
        str,
    ],
]:
    observations = {}

    rows = page.locator("table tr")

    for row_index in range(
        rows.count()
    ):
        cells = (
            rows
            .nth(row_index)
            .locator("th, td")
        )

        texts = [
            re.sub(
                r"\s+",
                " ",
                cells
                .nth(cell_index)
                .inner_text()
                .strip(),
            )
            for cell_index in range(
                cells.count()
            )
        ]

        if len(texts) < 5:
            continue

        candidates = []

        for start in range(
            0,
            len(texts) - 4,
        ):
            try:
                observation_date = (
                    parse_date(
                        texts[start]
                    )
                )

                values = tuple(
                    normalize_number(
                        texts[
                            start + offset
                        ],
                        HEADERS[offset],
                    )
                    for offset
                    in range(1, 5)
                )

                validate_ohlc(
                    observation_date,
                    values,
                )

                candidates.append(
                    (
                        observation_date,
                        values,
                    )
                )

            except Exception:
                continue

        for (
            observation_date,
            values,
        ) in candidates:
            observations[
                observation_date
            ] = values

    return observations


def save_debug(
    page,
    ticker: str,
) -> None:
    DEBUG_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    safe_ticker = ticker.replace(
        ".",
        "_",
    )

    try:
        (
            DEBUG_DIR
            / f"{safe_ticker}.html"
        ).write_text(
            page.content(),
            encoding="utf-8",
        )

        page.screenshot(
            path=str(
                DEBUG_DIR
                / f"{safe_ticker}.png"
            ),
            full_page=True,
        )

    except Exception as exc:
        print(
            f"Could not save "
            f"{ticker} diagnostics: "
            f"{exc}"
        )


def open_history_page(
    page,
    ticker: str,
) -> None:
    url = (
        "https://stooq.com/q/d/"
        f"?s={ticker}"
    )

    response = page.goto(
        url,
        wait_until="domcontentloaded",
        timeout=PAGE_TIMEOUT_MS,
    )

    if (
        response is None
        or response.status >= 400
    ):
        raise RuntimeError(
            f"{ticker}: page returned "
            "no usable response"
        )

    page.wait_for_timeout(2500)


def find_next_control(page):
    selectors = [
        "a[title*='next' i]",
        "button[title*='next' i]",
        "a[aria-label*='next' i]",
        "button[aria-label*='next' i]",
    ]

    for selector in selectors:
        locator = page.locator(selector)

        for index in range(
            locator.count()
        ):
            item = locator.nth(index)

            if (
                item.is_visible()
                and item.get_attribute(
                    "aria-disabled"
                )
                != "true"
            ):
                return item

    links = page.locator(
        "a, button"
    )

    for index in range(
        links.count()
    ):
        item = links.nth(index)

        try:
            text = re.sub(
                r"\s+",
                "",
                item.inner_text(),
            )

            if (
                text
                in (
                    ">",
                    "›",
                    "»",
                )
                and item.is_visible()
            ):
                return item

        except Exception:
            pass

    return None


def scrape_stooq(
    ticker: str,
    full_history: bool,
) -> dict[
    date,
    tuple[
        str,
        str,
        str,
        str,
    ],
]:
    collected = {}

    with sync_playwright() as playwright:
        browser = (
            playwright.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                ],
            )
        )

        context = browser.new_context(
            locale="en-US",
            timezone_id="Asia/Singapore",
        )

        page = context.new_page()

        page.set_default_timeout(
            PAGE_TIMEOUT_MS
        )

        try:
            open_history_page(
                page,
                ticker,
            )

            seen = set()

            if full_history:
                page_limit = MAX_DX_PAGES
            else:
                page_limit = 1

            for page_number in range(
                1,
                page_limit + 1,
            ):
                rows = extract_table_rows(
                    page
                )

                if not rows:
                    save_debug(
                        page,
                        ticker,
                    )

                    raise RuntimeError(
                        f"{ticker}: no OHLC "
                        f"rows found on page "
                        f"{page_number}"
                    )

                signature = (
                    min(rows),
                    max(rows),
                    len(rows),
                )

                if signature in seen:
                    raise RuntimeError(
                        f"{ticker}: pagination "
                        "repeated page "
                        f"{page_number}"
                    )

                seen.add(signature)

                collected.update(rows)

                print(
                    f"{ticker}: page "
                    f"{page_number}, "
                    f"{len(rows)} rows, "
                    f"range {min(rows)} "
                    f"to {max(rows)}, "
                    f"total "
                    f"{len(collected)}"
                )

                if not full_history:
                    break

                next_control = (
                    find_next_control(page)
                )

                if next_control is None:
                    print(
                        f"{ticker}: reached "
                        "final page after "
                        f"{page_number} pages"
                    )
                    break

                previous_oldest = (
                    min(rows).isoformat()
                )

                next_control\
                    .scroll_into_view_if_needed()

                next_control.click()

                page.wait_for_timeout(
                    1200
                )

                new_rows = (
                    extract_table_rows(page)
                )

                if (
                    new_rows
                    and min(
                        new_rows
                    ).isoformat()
                    == previous_oldest
                ):
                    page.wait_for_timeout(
                        1800
                    )

            else:
                raise RuntimeError(
                    f"{ticker}: exceeded "
                    f"{MAX_DX_PAGES} pages"
                )

        except Exception:
            save_debug(
                page,
                ticker,
            )
            raise

        finally:
            context.close()
            browser.close()

    return collected


def merge_recent(
    existing,
    fetched,
    today: date,
):
    eligible = {
        observation_date: values
        for observation_date, values
        in fetched.items()
        if observation_date < today
    }

    dates = sorted(eligible)

    if len(dates) < 2:
        raise RuntimeError(
            "Fewer than two completed "
            "Stooq observations"
        )

    latest_two = dates[-2:]

    merged = existing.copy()

    added = 0
    revised = 0

    if existing:
        latest_existing = max(existing)
    else:
        latest_existing = None

    dates_to_process = {
        observation_date
        for observation_date in dates
        if (
            latest_existing is None
            or observation_date
            > latest_existing
        )
    }

    dates_to_process.update(
        latest_two
    )

    for observation_date in sorted(
        dates_to_process
    ):
        if (
            observation_date
            not in merged
        ):
            merged[
                observation_date
            ] = eligible[
                observation_date
            ]

            added += 1

        elif (
            merged[observation_date]
            != eligible[
                observation_date
            ]
        ):
            print(
                "Revising "
                f"{observation_date}: "
                f"stored="
                f"{merged[observation_date]}, "
                f"Stooq="
                f"{eligible[observation_date]}"
            )

            merged[
                observation_date
            ] = eligible[
                observation_date
            ]

            revised += 1

    return (
        merged,
        added,
        revised,
        latest_two,
    )


def build_csv(rows) -> str:
    output = io.StringIO(
        newline=""
    )

    writer = csv.writer(
        output,
        lineterminator="\n",
    )

    writer.writerow(HEADERS)

    for observation_date in sorted(
        rows
    ):
        writer.writerow(
            [
                observation_date.isoformat(),
                *rows[observation_date],
            ]
        )

    return output.getvalue()


def write_if_changed(
    path: Path,
    rows,
) -> bool:
    new_text = build_csv(rows)

    if path.exists():
        old_text = (
            path.read_text(
                encoding="utf-8-sig",
            )
            .replace(
                "\r\n",
                "\n",
            )
        )
    else:
        old_text = None

    if new_text == old_text:
        print(
            f"{path}: no change"
        )
        return False

    path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    temporary_path = (
        path.with_suffix(".tmp")
    )

    temporary_path.write_text(
        new_text,
        encoding="utf-8",
        newline="",
    )

    temporary_path.replace(path)

    print(
        f"Updated {path}"
    )

    return True


def process_gold_or_silver(
    instrument: Instrument,
    today: date,
) -> None:
    existing = load_existing(
        instrument.output,
        instrument.name,
    )

    if not existing:
        existing = load_ohlc_csv(
            instrument.bootstrap,
            (
                f"{instrument.name} "
                "bootstrap"
            ),
        )

        print(
            f"{instrument.name}: "
            f"bootstrapped "
            f"{len(existing)} rows, "
            f"{min(existing)} "
            f"to {max(existing)}"
        )

    recent = scrape_stooq(
        instrument.ticker,
        full_history=False,
    )

    (
        merged,
        added,
        revised,
        checked,
    ) = merge_recent(
        existing,
        recent,
        today,
    )

    print(
        f"{instrument.name}: "
        f"checked {checked}; "
        f"added {added}; "
        f"revised {revised}; "
        f"final {len(merged)}"
    )

    write_if_changed(
        instrument.output,
        merged,
    )


def process_dx(
    instrument: Instrument,
    today: date,
) -> None:
    existing = load_existing(
        instrument.output,
        instrument.name,
    )

    if existing:
        recent = scrape_stooq(
            instrument.ticker,
            full_history=False,
        )

        (
            merged,
            added,
            revised,
            checked,
        ) = merge_recent(
            existing,
            recent,
            today,
        )

        print(
            f"{instrument.name}: "
            f"checked {checked}; "
            f"added {added}; "
            f"revised {revised}; "
            f"final {len(merged)}"
        )

    else:
        scraped = {
            observation_date: values
            for observation_date, values
            in scrape_stooq(
                instrument.ticker,
                full_history=True,
            ).items()
            if observation_date < today
        }

        reference = (
            load_dx_reference()
        )

        comparisons = 0
        mismatches = 0

        for (
            observation_date,
            reference_close,
        ) in reference.items():
            if (
                observation_date
                in scraped
            ):
                comparisons += 1

                scraped_close = Decimal(
                    scraped[
                        observation_date
                    ][3]
                )

                if (
                    abs(
                        scraped_close
                        - reference_close
                    )
                    > Decimal("0.02")
                ):
                    mismatches += 1

        print(
            "DX.F reference "
            f"comparison: "
            f"{comparisons} "
            "overlapping dates; "
            f"{mismatches} "
            "close differences > 0.02"
        )

        if comparisons < 100:
            raise RuntimeError(
                "DX.F: too few "
                "overlapping dates "
                "with DXF.csv for "
                "validation"
            )

        mismatch_ratio = (
            Decimal(mismatches)
            / Decimal(comparisons)
        )

        if (
            mismatch_ratio
            > Decimal("0.10")
        ):
            raise RuntimeError(
                "DX.F: more than "
                "10% of overlapping "
                "closes differ from "
                "DXF.csv"
            )

        merged = scraped

        print(
            f"DX.F bootstrap: "
            f"{len(merged)} rows, "
            f"{min(merged)} "
            f"to {max(merged)}"
        )

    write_if_changed(
        instrument.output,
        merged,
    )


def main() -> None:
    today = datetime.now(
        SGT
    ).date()

    print(
        f"Singapore date: {today}; "
        "rows dated today "
        "will be excluded"
    )

    process_gold_or_silver(
        INSTRUMENTS[0],
        today,
    )

    process_gold_or_silver(
        INSTRUMENTS[1],
        today,
    )

    process_dx(
        INSTRUMENTS[2],
        today,
    )

    print(
        "Stooq metals and "
        "dollar-index processing "
        "completed"
    )


if __name__ == "__main__":
    main()
