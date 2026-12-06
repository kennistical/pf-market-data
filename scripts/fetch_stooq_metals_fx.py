import re
from pathlib import Path

from playwright.sync_api import (
    Error as PlaywrightError,
    sync_playwright,
)


URL = (
    "https://stooq.com/q/d/"
    "?s=xauusd&i=d&c=0"
)

OUTPUT_DIR = Path(
    "/tmp/stooq-html-test"
)


def main():
    OUTPUT_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
            ],
        )

        context = browser.new_context(
            locale="en-US",
            timezone_id="Asia/Singapore",
        )

        page = context.new_page()

        try:
            response = page.goto(
                URL,
                wait_until="domcontentloaded",
                timeout=60000,
            )

            if response:
                print(
                    f"HTTP status: "
                    f"{response.status}"
                )
            else:
                print(
                    "HTTP status: none"
                )

            page.wait_for_timeout(3000)

            body_text = (
                page.locator("body")
                .inner_text()
            )

            print(
                f"Body length: "
                f"{len(body_text)}"
            )

            rows = page.locator(
                "table tr"
            )

            historical_rows = []

            for index in range(
                rows.count()
            ):
                text = re.sub(
                    r"\s+",
                    " ",
                    rows.nth(index)
                    .inner_text()
                    .strip(),
                )

                if re.search(
                    (
                        r"\b\d{1,2}\s+"
                        r"(?:Jan|Feb|Mar|Apr|May|"
                        r"Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
                        r"\s+\d{4}\b"
                    ),
                    text,
                ):
                    historical_rows.append(
                        text
                    )

            print(
                "Historical-looking rows: "
                f"{len(historical_rows)}"
            )

            print("")
            print(
                "First five candidate rows:"
            )

            for row in historical_rows[:5]:
                print(row)

            (
                OUTPUT_DIR / "page.html"
            ).write_text(
                page.content(),
                encoding="utf-8",
            )

            (
                OUTPUT_DIR / "body.txt"
            ).write_text(
                body_text,
                encoding="utf-8",
            )

            page.screenshot(
                path=str(
                    OUTPUT_DIR / "page.png"
                ),
                full_page=True,
            )

        except PlaywrightError as exc:
            print(
                f"PLAYWRIGHT ERROR: {exc}"
            )
            raise

        finally:
            context.close()
            browser.close()


if __name__ == "__main__":
    main()
