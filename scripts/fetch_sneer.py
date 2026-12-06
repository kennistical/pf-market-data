import csv
import re
import time
from datetime import datetime
from pathlib import Path

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright


SOURCE_URL = "https://www.mas.gov.sg/statistics/exchange-rates/s$neer"
OUT_PATH = Path("data/history/sneer.csv")

DEBUG_DIR = Path("/tmp/sneer-debug")
DEBUG_HTML = DEBUG_DIR / "mas_sneer_page.html"
DEBUG_SCREENSHOT = DEBUG_DIR / "mas_sneer_page.png"
DEBUG_CONTROLS = DEBUG_DIR / "mas_sneer_controls.txt"

HEADERS = ["Week_Ending", "SNEER_Index"]

MIN_VALID_INDEX = 50.0
MAX_VALID_INDEX = 250.0

EARLIEST_EXPECTED_DATE = datetime(1999, 1, 8)

PAGE_TIMEOUT_MS = 60_000
CONTROL_TIMEOUT_MS = 5_000
MAX_PAGINATION_ATTEMPTS = 200


def parse_date(raw_date: str) -> datetime:
    """Parse a MAS or stored S$NEER date."""
    cleaned = re.sub(r"\s+", " ", raw_date.strip())

    formats = (
        "%d %b %Y",
        "%d %B %Y",
        "%Y-%m-%d",
        "%d-%b-%y",
    )

    for date_format in formats:
        try:
            return datetime.strptime(cleaned, date_format)
        except ValueError:
            continue

    raise ValueError(f"Unrecognized S$NEER date: {raw_date!r}")


def parse_value(raw_value: str) -> str:
    """Validate and format an S$NEER index value."""
    cleaned = raw_value.replace(",", "").strip()
    value = float(cleaned)

    if not MIN_VALID_INDEX <= value <= MAX_VALID_INDEX:
        raise ValueError(
            f"S$NEER value {value} is outside the validation range "
            f"{MIN_VALID_INDEX} to {MAX_VALID_INDEX}."
        )

    return f"{value:.2f}"


def save_debug_files(page) -> None:
    """Save diagnostic information from the rendered MAS page."""
    DEBUG_DIR.mkdir(parents=True, exist_ok=True)

    try:
        DEBUG_HTML.write_text(
            page.content(),
            encoding="utf-8",
        )
        print(f"Saved diagnostic HTML to {DEBUG_HTML}")
    except Exception as exc:
        print(f"Could not save diagnostic HTML: {exc}")

    try:
        page.screenshot(
            path=str(DEBUG_SCREENSHOT),
            full_page=True,
        )
        print(f"Saved diagnostic screenshot to {DEBUG_SCREENSHOT}")
    except Exception as exc:
        print(f"Could not save diagnostic screenshot: {exc}")

    try:
        lines: list[str] = []

        lines.append("SELECT ELEMENTS")
        lines.append("=" * 80)

        select_elements = page.locator("select")

        for index in range(select_elements.count()):
            select_element = select_elements.nth(index)

            try:
                options = select_element.locator("option")
                option_texts = []

                for option_index in range(options.count()):
                    option = options.nth(option_index)
                    option_text = re.sub(
                        r"\s+",
                        " ",
                        option.inner_text().strip(),
                    )
                    option_value = option.get_attribute("value")
                    option_texts.append(
                        f"{option_text!r} value={option_value!r}"
                    )

                lines.append(
                    f"Select {index}: "
                    f"{'; '.join(option_texts)}"
                )
            except Exception as exc:
                lines.append(
                    f"Select {index}: unable to inspect: {exc}"
                )

        lines.append("")
        lines.append("BUTTONS AND LINKS")
        lines.append("=" * 80)

        controls = page.locator(
            "button, a, [role='button'], input[type='button'], "
            "input[type='submit']"
        )

        for index in range(controls.count()):
            control = controls.nth(index)

            try:
                text = re.sub(
                    r"\s+",
                    " ",
                    control.inner_text().strip(),
                )

                aria_label = control.get_attribute("aria-label")
                title = control.get_attribute("title")
                href = control.get_attribute("href")

                if text or aria_label or title:
                    lines.append(
                        f"Control {index}: "
                        f"text={text!r}; "
                        f"aria-label={aria_label!r}; "
                        f"title={title!r}; "
                        f"href={href!r}"
                    )
            except Exception:
                continue

        DEBUG_CONTROLS.write_text(
            "\n".join(lines),
            encoding="utf-8",
        )
        print(f"Saved control inventory to {DEBUG_CONTROLS}")

    except Exception as exc:
        print(f"Could not save control inventory: {exc}")


def extract_rows_from_table(page) -> dict[datetime, str]:
    """Extract S$NEER records from all rendered table rows."""
    observations: dict[datetime, str] = {}

    table_rows = page.locator("table tr")

    for row_number in range(table_rows.count()):
        row = table_rows.nth(row_number)
        cells = row.locator("th, td")

        if cells.count() < 2:
            continue

        try:
            date_text = cells.nth(0).inner_text().strip()
            value_text = cells.nth(1).inner_text().strip()

            observation_date = parse_date(date_text)
            observation_value = parse_value(value_text)

            observations[observation_date] = observation_value

        except (ValueError, PlaywrightTimeoutError):
            continue

    return observations


def extract_rows_from_page_text(page) -> dict[datetime, str]:
    """
    Fallback parser for values rendered visibly outside conventional
    HTML table rows.
    """
    observations: dict[datetime, str] = {}

    try:
        body_text = page.locator("body").inner_text()
    except PlaywrightTimeoutError:
        return observations

    pattern = re.compile(
        r"\b(\d{1,2}\s+"
        r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
        r"\s+\d{4})\b"
        r"\s+"
        r"(\d{2,3}(?:\.\d+)?)\b",
        flags=re.IGNORECASE,
    )

    for match in pattern.finditer(body_text):
        try:
            observation_date = parse_date(match.group(1))
            observation_value = parse_value(match.group(2))

            observations[observation_date] = observation_value

        except ValueError:
            continue

    return observations


def collect_visible_observations(page) -> dict[datetime, str]:
    """Collect all observations currently rendered on the page."""
    observations = extract_rows_from_table(page)

    fallback_observations = extract_rows_from_page_text(page)

    for observation_date, observation_value in fallback_observations.items():
        observations[observation_date] = observation_value

    return observations


def wait_after_interaction(page) -> None:
    """Allow the MAS page to update after a user-interface action."""
    page.wait_for_timeout(1_500)

    try:
        page.wait_for_load_state(
            "networkidle",
            timeout=5_000,
        )
    except PlaywrightTimeoutError:
        pass


def collect_by_scrolling(
    page,
    collected: dict[datetime, str],
) -> None:
    """Scroll repeatedly to trigger any lazy-loaded historical rows."""
    unchanged_rounds = 0
    previous_count = len(collected)

    for attempt in range(1, 31):
        page.evaluate(
            "window.scrollTo(0, document.body.scrollHeight)"
        )
        page.wait_for_timeout(1_000)

        visible = collect_visible_observations(page)
        collected.update(visible)

        current_count = len(collected)

        if current_count > previous_count:
            print(
                f"Auto-scroll {attempt}: "
                f"collected rows increased from "
                f"{previous_count} to {current_count}."
            )
            previous_count = current_count
            unchanged_rounds = 0
        else:
            unchanged_rounds += 1

        if unchanged_rounds >= 3:
            break


def get_year_options(page) -> list[tuple[int, int, str]]:
    """
    Find select elements containing four-digit year options.

    Returns:
        List of tuples:
        (select index, year, option value)
    """
    year_options: list[tuple[int, int, str]] = []
    select_elements = page.locator("select")

    for select_index in range(select_elements.count()):
        select_element = select_elements.nth(select_index)
        options = select_element.locator("option")

        found_years: list[tuple[int, str]] = []

        for option_index in range(options.count()):
            option = options.nth(option_index)

            text = re.sub(
                r"\s+",
                " ",
                option.inner_text().strip(),
            )

            match = re.fullmatch(r"(19|20)\d{2}", text)

            if not match:
                continue

            year = int(text)

            if not 1999 <= year <= datetime.now().year + 1:
                continue

            value = option.get_attribute("value")

            if value is None:
                value = text

            found_years.append((year, value))

        if len(found_years) >= 2:
            for year, value in found_years:
                year_options.append(
                    (select_index, year, value)
                )

    return year_options


def collect_from_year_selectors(
    page,
    collected: dict[datetime, str],
) -> bool:
    """Iterate through year-select controls, when available."""
    year_options = get_year_options(page)

    if not year_options:
        print("No multi-year select control was detected.")
        return False

    grouped_options: dict[int, list[tuple[int, str]]] = {}

    for select_index, year, value in year_options:
        grouped_options.setdefault(
            select_index,
            [],
        ).append((year, value))

    used_selector = False

    for select_index, options in grouped_options.items():
        print(
            f"Detected year selector {select_index} "
            f"with {len(options)} year options."
        )

        for year, value in sorted(options):
            try:
                select_elements = page.locator("select")

                if select_index >= select_elements.count():
                    break

                select_element = select_elements.nth(select_index)

                print(f"Selecting S$NEER year {year}.")

                select_element.select_option(value=value)
                wait_after_interaction(page)

                visible = collect_visible_observations(page)
                previous_count = len(collected)
                collected.update(visible)

                print(
                    f"Year {year}: found {len(visible)} visible rows; "
                    f"total unique rows now {len(collected)}."
                )

                if len(collected) > previous_count:
                    used_selector = True

                collect_by_scrolling(
                    page,
                    collected,
                )

            except Exception as exc:
                print(
                    f"Could not process year {year} "
                    f"from selector {select_index}: {exc}"
                )

    return used_selector


def is_control_disabled(control) -> bool:
    """Check whether a button or link is disabled."""
    disabled = control.get_attribute("disabled")
    aria_disabled = control.get_attribute("aria-disabled")
    class_name = control.get_attribute("class") or ""

    if disabled is not None:
        return True

    if aria_disabled and aria_disabled.lower() == "true":
        return True

    if "disabled" in class_name.lower():
        return True

    return False


def find_forward_control(page):
    """
    Find a visible enabled control that can expose more historical rows.
    """
    patterns = (
        re.compile(
            r"^(load more|show more|view more|more)$",
            re.IGNORECASE,
        ),
        re.compile(
            r"^(next|next page|older|older records)$",
            re.IGNORECASE,
        ),
    )

    controls = page.locator(
        "button, a, [role='button']"
    )

    for control_index in range(controls.count()):
        control = controls.nth(control_index)

        try:
            if not control.is_visible():
                continue

            if is_control_disabled(control):
                continue

            text_candidates = [
                control.inner_text().strip(),
                control.get_attribute("aria-label") or "",
                control.get_attribute("title") or "",
            ]

            normalized_candidates = [
                re.sub(r"\s+", " ", value).strip()
                for value in text_candidates
                if value
            ]

            for candidate in normalized_candidates:
                if any(
                    pattern.fullmatch(candidate)
                    for pattern in patterns
                ):
                    return control

        except Exception:
            continue

    return None


def collect_by_pagination(
    page,
    collected: dict[datetime, str],
) -> None:
    """Follow Load more, Next, or Older controls until exhausted."""
    seen_page_signatures: set[tuple[str, str, int]] = set()

    for attempt in range(1, MAX_PAGINATION_ATTEMPTS + 1):
        visible = collect_visible_observations(page)
        collected.update(visible)

        if visible:
            signature = (
                min(visible).strftime("%Y-%m-%d"),
                max(visible).strftime("%Y-%m-%d"),
                len(visible),
            )

            if signature in seen_page_signatures:
                print(
                    "Pagination reached a page already processed; "
                    "stopping."
                )
                break

            seen_page_signatures.add(signature)

        control = find_forward_control(page)

        if control is None:
            print("No enabled pagination or load-more control found.")
            break

        try:
            before_count = len(collected)

            label = (
                control.inner_text().strip()
                or control.get_attribute("aria-label")
                or control.get_attribute("title")
                or "unnamed control"
            )

            print(
                f"Pagination attempt {attempt}: "
                f"clicking {label!r}."
            )

            control.scroll_into_view_if_needed()
            control.click()
            wait_after_interaction(page)

            newly_visible = collect_visible_observations(page)
            collected.update(newly_visible)

            print(
                f"Rows before click: {before_count}; "
                f"rows after click: {len(collected)}."
            )

        except Exception as exc:
            print(f"Pagination stopped after click failure: {exc}")
            break


def fetch_all_available_observations() -> dict[datetime, str]:
    """Render MAS S$NEER page and retrieve all available history."""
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
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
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

        collected: dict[datetime, str] = {}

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

            print(f"MAS page HTTP status: {response.status}")

            if response.status >= 400:
                raise RuntimeError(
                    f"MAS page returned HTTP status "
                    f"{response.status}."
                )

            try:
                page.wait_for_load_state(
                    "networkidle",
                    timeout=30_000,
                )
            except PlaywrightTimeoutError:
                print(
                    "MAS page did not reach network-idle state "
                    "within 30 seconds; continuing."
                )

            initial = collect_visible_observations(page)
            collected.update(initial)

            print(
                f"Initial rendered observations: "
                f"{len(collected)}"
            )

            collect_by_scrolling(
                page,
                collected,
            )

            collect_from_year_selectors(
                page,
                collected,
            )

            collect_by_pagination(
                page,
                collected,
            )

            if not collected:
                raise RuntimeError(
                    "No S$NEER observations could be extracted "
                    "from the rendered MAS page."
                )

            save_debug_files(page)

            return collected

        except Exception:
            save_debug_files(page)
            raise

        finally:
            context.close()
            browser.close()


def load_existing_history() -> dict[datetime, str]:
    """Load existing S$NEER history, if present."""
    observations: dict[datetime, str] = {}

    if not OUT_PATH.exists():
        return observations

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

            if observation_date in observations:
                raise RuntimeError(
                    "Duplicate date found in existing "
                    "S$NEER history: "
                    f"{observation_date.strftime('%Y-%m-%d')}"
                )

            observations[observation_date] = (
                observation_value
            )

    return observations


def validate_fetched_observations(
    observations: dict[datetime, str],
) -> None:
    """Validate the MAS observations before updating history."""
    if not observations:
        raise RuntimeError(
            "No S$NEER observations were retrieved."
        )

    oldest_date = min(observations)
    newest_date = max(observations)

    print(
        "Retrieved S$NEER range: "
        f"{oldest_date.strftime('%Y-%m-%d')} to "
        f"{newest_date.strftime('%Y-%m-%d')}"
    )

    if len(observations) < 4:
        raise RuntimeError(
            "Fewer than four S$NEER observations were "
            "retrieved. The historical file was not changed."
        )


def build_csv_text(
    observations: dict[datetime, str],
) -> str:
    """Create deterministic newest-first CSV content."""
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
    """Read normalized existing CSV text."""
    if not OUT_PATH.exists():
        return None

    return OUT_PATH.read_text(
        encoding="utf-8-sig",
    ).replace("\r\n", "\n")


def write_history_if_changed(
    observations: dict[datetime, str],
) -> bool:
    """Write merged history only when content changed."""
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
    fetched = fetch_all_available_observations()
    validate_fetched_observations(fetched)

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

    # MAS is authoritative for dates retrieved from its page.
    merged.update(fetched)

    if len(merged) < len(existing):
        raise RuntimeError(
            "Merged S$NEER history is unexpectedly smaller "
            "than the existing dataset. No file was written."
        )

    oldest_merged_date = min(merged)
    newest_merged_date = max(merged)

    print(f"Rows retrieved from MAS: {len(fetched)}")
    print(f"Existing historical rows: {len(existing)}")
    print(f"New dates added: {len(new_dates)}")
    print(
        "Existing dates revised by MAS: "
        f"{len(revised_dates)}"
    )
    print(f"Final historical rows: {len(merged)}")
    print(
        "Final historical range: "
        f"{oldest_merged_date.strftime('%Y-%m-%d')} to "
        f"{newest_merged_date.strftime('%Y-%m-%d')}"
    )

    if oldest_merged_date <= EARLIEST_EXPECTED_DATE:
        print(
            "Historical bootstrap target reached: "
            "1999-01-08."
        )
    else:
        print(
            "Historical bootstrap target not yet reached. "
            f"Oldest retrieved date is "
            f"{oldest_merged_date.strftime('%Y-%m-%d')}."
        )

    write_history_if_changed(merged)


if __name__ == "__main__":
    main()
