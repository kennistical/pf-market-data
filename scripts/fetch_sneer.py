import csv
import re
from datetime import datetime
from pathlib import Path

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright


SOURCE_URL = "https://www.mas.gov.sg/statistics/exchange-rates/s$neer"
OUT_PATH = Path("data/history/sneer.csv")

DEBUG_DIR = Path("/tmp/sneer-debug")
DEBUG_HTML = DEBUG_DIR / "mas_sneer_page.html"
DEBUG_SCREENSHOT = DEBUG_DIR / "mas_sneer_page.png"

HEADERS = ["Week_Ending", "SNEER_Index"]

EARLIEST_EXPECTED_DATE = datetime(1999, 1, 8)

MIN_VALID_INDEX = 50.0
MAX_VALID_INDEX = 250.0

PAGE_TIMEOUT_MS = 60_000
PAGE_CHANGE_TIMEOUT_MS = 15_000

# Safety limit. MAS currently exposes 49 pages.
MAX_PAGES = 100


def parse_date(raw_date: str) -> datetime:
    """Parse a MAS or stored S$NEER observation date."""
    cleaned = re.sub(r"\s+", " ", raw_date.strip())

    date_formats = (
        "%d %b %Y",
        "%d %B %Y",
        "%Y-%m-%d",
        "%d-%b-%y",
    )

    for date_format in date_formats:
        try:
            return datetime.strptime(cleaned, date_format)
        except ValueError:
            continue

    raise ValueError(
        f"Unrecognized S$NEER date: {raw_date!r}"
    )


def parse_value(raw_value: str) -> str:
    """Validate and format an S$NEER value to two decimal places."""
    cleaned = raw_value.replace(",", "").strip()
    value = float(cleaned)

    if not MIN_VALID_INDEX <= value <= MAX_VALID_INDEX:
        raise ValueError(
            f"S$NEER value {value} is outside the broad "
            f"validation range of {MIN_VALID_INDEX} to "
            f"{MAX_VALID_INDEX}."
        )

    return f"{value:.2f}"


def save_debug_files(page) -> None:
    """Save the current rendered page for troubleshooting."""
    DEBUG_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    try:
        DEBUG_HTML.write_text(
            page.content(),
            encoding="utf-8",
        )
        print(
            f"Saved diagnostic HTML to {DEBUG_HTML}"
        )
    except Exception as exc:
        print(
            f"Could not save diagnostic HTML: {exc}"
        )

    try:
        page.screenshot(
            path=str(DEBUG_SCREENSHOT),
            full_page=True,
        )
        print(
            f"Saved diagnostic screenshot to "
            f"{DEBUG_SCREENSHOT}"
        )
    except Exception as exc:
        print(
            f"Could not save diagnostic screenshot: {exc}"
        )


def extract_current_page_rows(
    page,
) -> dict[datetime, str]:
    """Extract all S$NEER records from the current table page."""
    observations: dict[datetime, str] = {}

    table_rows = page.locator("table tbody tr")
    row_count = table_rows.count()

    for row_number in range(row_count):
        row = table_rows.nth(row_number)
        cells = row.locator("td")

        if cells.count() < 2:
            continue

        try:
            date_text = cells.nth(0).inner_text().strip()
            value_text = cells.nth(1).inner_text().strip()

            observation_date = parse_date(date_text)
            observation_value = parse_value(value_text)

        except (
            ValueError,
            PlaywrightTimeoutError,
        ):
            continue

        if observation_date in observations:
            raise RuntimeError(
                "Duplicate S$NEER date found on the same "
                f"MAS page: "
                f"{observation_date.strftime('%Y-%m-%d')}"
            )

        observations[observation_date] = (
            observation_value
        )

    return observations


def get_active_page_number(page) -> int | None:
    """Read the active MAS pagination page number."""
    active_button = page.locator(
        "button[aria-current='page']"
    )

    if active_button.count() == 0:
        return None

    text = active_button.first.inner_text().strip()

    if not text.isdigit():
        return None

    return int(text)


def wait_for_table_change(
    page,
    previous_first_date: str,
) -> None:
    """Wait until MAS replaces the table with the next page."""
    page.wait_for_function(
        """
        previousDate => {
            const firstCell =
                document.querySelector(
                    "table tbody tr td"
                );

            if (!firstCell) {
                return false;
            }

            return firstCell.textContent.trim()
                !== previousDate;
        }
        """,
        arg=previous_first_date,
        timeout=PAGE_CHANGE_TIMEOUT_MS,
    )


def collect_all_mas_pages() -> dict[datetime, str]:
    """
    Open the MAS S$NEER webpage and traverse every pagination page.

    MAS currently displays up to 30 records per page and provides a
    button with aria-label="Go to next page".
    """
    collected: dict[datetime, str] = {}
    seen_page_signatures: set[
        tuple[str, str, int]
    ] = set()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True,
            args=[
                "--disable-dev-shm-usage",
                "--no-sandbox",
            ],
        )

        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 "
                "(Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 "
                "(KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            locale="en-SG",
            timezone_id="Asia/Singapore",
            viewport={
                "width": 1440,
                "height": 1200,
            },
        )

        page = context.new_page()
        page.set_default_timeout(PAGE_TIMEOUT_MS)

        try:
            response = page.goto(
                SOURCE_URL,
                wait_until="domcontentloaded",
                timeout=PAGE_TIMEOUT_MS,
            )

            if response is None:
                raise RuntimeError(
                    "Chromium did not receive a response "
                    "from the MAS S$NEER page."
                )

            print(
                f"MAS page HTTP status: "
                f"{response.status}"
            )

            if response.status >= 400:
                raise RuntimeError(
                    f"MAS page returned HTTP status "
                    f"{response.status}."
                )

            page.locator(
                "table tbody tr"
            ).first.wait_for(
                state="attached",
                timeout=PAGE_TIMEOUT_MS,
            )

            for traversal_number in range(
                1,
                MAX_PAGES + 1,
            ):
                page_rows = extract_current_page_rows(
                    page
                )

                if not page_rows:
                    raise RuntimeError(
                        "No valid S$NEER rows were found "
                        f"during traversal {traversal_number}."
                    )

                page_oldest = min(page_rows)
                page_newest = max(page_rows)

                signature = (
                    page_oldest.strftime("%Y-%m-%d"),
                    page_newest.strftime("%Y-%m-%d"),
                    len(page_rows),
                )

                if signature in seen_page_signatures:
                    raise RuntimeError(
                        "MAS pagination returned a table page "
                        "that had already been processed. "
                        "Stopping to prevent an infinite loop."
                    )

                seen_page_signatures.add(signature)

                active_page_number = (
                    get_active_page_number(page)
                )

                display_page_number = (
                    active_page_number
                    if active_page_number is not None
                    else traversal_number
                )

                new_on_page = 0

                for (
                    observation_date,
                    observation_value,
                ) in page_rows.items():
                    if observation_date not in collected:
                        new_on_page += 1
                    elif (
                        collected[observation_date]
                        != observation_value
                    ):
                        raise RuntimeError(
                            "Conflicting S$NEER values were "
                            "retrieved for "
                            f"{observation_date.strftime('%Y-%m-%d')}: "
                            f"{collected[observation_date]} and "
                            f"{observation_value}."
                        )

                    collected[observation_date] = (
                        observation_value
                    )

                print(
                    f"MAS page {display_page_number}: "
                    f"{len(page_rows)} rows, "
                    f"{new_on_page} new unique dates, "
                    f"range "
                    f"{page_oldest.strftime('%Y-%m-%d')} "
                    f"to "
                    f"{page_newest.strftime('%Y-%m-%d')}; "
                    f"total collected: {len(collected)}"
                )

                next_button = page.get_by_role(
                    "button",
                    name="Go to next page",
                    exact=True,
                )

                if next_button.count() == 0:
                    raise RuntimeError(
                        "MAS next-page button was not found."
                    )

                aria_disabled = (
                    next_button.first.get_attribute(
                        "aria-disabled"
                    )
                )

                button_disabled = (
                    next_button.first.is_disabled()
                )

                if (
                    button_disabled
                    or aria_disabled == "true"
                ):
                    print(
                        "Reached the final MAS pagination "
                        f"page after {traversal_number} "
                        "pages."
                    )
                    break

                previous_first_date = (
                    max(page_rows).strftime("%d %b %Y")
                )

                next_button.first.scroll_into_view_if_needed()
                next_button.first.click()

                wait_for_table_change(
                    page,
                    previous_first_date,
                )

                page.wait_for_timeout(300)

            else:
                raise RuntimeError(
                    f"MAS pagination exceeded the safety "
                    f"limit of {MAX_PAGES} pages."
                )

            save_debug_files(page)

        except Exception:
            save_debug_files(page)
            raise

        finally:
            context.close()
            browser.close()

    return collected


def load_existing_history() -> dict[datetime, str]:
    """Load existing S$NEER history if the CSV already exists."""
    existing: dict[datetime, str] = {}

    if not OUT_PATH.exists():
        return existing

    with OUT_PATH.open(
        "r",
        newline="",
        encoding="utf-8-sig",
    ) as csv_file:
        reader = csv.DictReader(csv_file)

        if reader.fieldnames != HEADERS:
            raise RuntimeError(
                f"Unexpected header in {OUT_PATH}. "
                f"Expected {HEADERS}, "
                f"found {reader.fieldnames}."
            )

        for row in reader:
            observation_date = parse_date(
                row["Week_Ending"]
            )
            observation_value = parse_value(
                row["SNEER_Index"]
            )

            if observation_date in existing:
                raise RuntimeError(
                    "Duplicate date found in the existing "
                    "S$NEER CSV: "
                    f"{observation_date.strftime('%Y-%m-%d')}"
                )

            existing[observation_date] = (
                observation_value
            )

    return existing


def validate_complete_mas_history(
    observations: dict[datetime, str],
) -> None:
    """Validate completeness of the MAS historical retrieval."""
    if not observations:
        raise RuntimeError(
            "No S$NEER observations were retrieved."
        )

    oldest_date = min(observations)
    newest_date = max(observations)

    print(
        "Retrieved complete MAS S$NEER range: "
        f"{oldest_date.strftime('%Y-%m-%d')} to "
        f"{newest_date.strftime('%Y-%m-%d')}"
    )

    print(
        f"Unique MAS observations retrieved: "
        f"{len(observations)}"
    )

    if oldest_date != EARLIEST_EXPECTED_DATE:
        raise RuntimeError(
            "Historical bootstrap validation failed. "
            "The earliest MAS observation retrieved was "
            f"{oldest_date.strftime('%Y-%m-%d')}, "
            "but the expected starting observation is "
            "1999-01-08. The existing CSV was not changed."
        )

    # Broad safeguard. A complete weekly series from 1999 should
    # materially exceed 1,000 observations.
    if len(observations) < 1_000:
        raise RuntimeError(
            "Historical bootstrap validation failed because "
            f"only {len(observations)} observations were "
            "retrieved. A complete weekly history from 1999 "
            "should contain materially more than 1,000 rows. "
            "The existing CSV was not changed."
        )

    print(
        "Historical bootstrap validation passed: "
        "the MAS series reaches 1999-01-08."
    )


def build_csv_text(
    observations: dict[datetime, str],
) -> str:
    """Build deterministic newest-first CSV content."""
    import io

    output = io.StringIO(newline="")
    writer = csv.writer(
        output,
        lineterminator="\n",
    )

    writer.writerow(HEADERS)

    for observation_date in sorted(
        observations,
        reverse=True,
    ):
        writer.writerow(
            [
                observation_date.strftime("%Y-%m-%d"),
                observations[observation_date],
            ]
        )

    return output.getvalue()


def read_existing_csv_text() -> str | None:
    """Read normalized existing CSV text for comparison."""
    if not OUT_PATH.exists():
        return None

    return OUT_PATH.read_text(
        encoding="utf-8-sig",
    ).replace("\r\n", "\n")


def write_history_if_changed(
    observations: dict[datetime, str],
) -> bool:
    """Write the CSV only when the merged content changes."""
    new_text = build_csv_text(observations)
    old_text = read_existing_csv_text()

    if old_text == new_text:
        print("No change to S$NEER history.")
        return False

    OUT_PATH.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    temporary_path = OUT_PATH.with_suffix(".tmp")

    try:
        temporary_path.write_text(
            new_text,
            encoding="utf-8",
            newline="",
        )
        temporary_path.replace(OUT_PATH)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()

    print(f"Updated {OUT_PATH}")
    return True


def main() -> None:
    fetched = collect_all_mas_pages()

    # Validate complete retrieval before changing the historical file.
    validate_complete_mas_history(fetched)

    existing = load_existing_history()

    existing_dates = set(existing)
    fetched_dates = set(fetched)

    new_dates = fetched_dates - existing_dates

    revised_dates = {
        observation_date
        for observation_date in (
            fetched_dates & existing_dates
        )
        if (
            fetched[observation_date]
            != existing[observation_date]
        )
    }

    merged = existing.copy()

    # MAS is authoritative for every date retrieved from its pages.
    merged.update(fetched)

    if len(merged) < len(existing):
        raise RuntimeError(
            "The merged S$NEER history is unexpectedly "
            "smaller than the existing history. "
            "No file was written."
        )

    oldest_merged_date = min(merged)
    newest_merged_date = max(merged)

    print(
        f"Rows retrieved from MAS: {len(fetched)}"
    )
    print(
        f"Existing historical rows: {len(existing)}"
    )
    print(
        f"New dates added: {len(new_dates)}"
    )
    print(
        "Existing dates revised by MAS: "
        f"{len(revised_dates)}"
    )
    print(
        f"Final historical rows: {len(merged)}"
    )
    print(
        "Final historical range: "
        f"{oldest_merged_date.strftime('%Y-%m-%d')} "
        f"to "
        f"{newest_merged_date.strftime('%Y-%m-%d')}"
    )

    write_history_if_changed(merged)


if __name__ == "__main__":
    main()
