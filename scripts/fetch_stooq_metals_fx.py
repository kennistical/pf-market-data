from pathlib import Path
from urllib.parse import urljoin

from playwright.sync_api import sync_playwright


PAGE_URL = "https://stooq.com/db/h/"

OUTPUT_DIR = Path("/tmp/stooq-diagnostics")
OUTPUT_FILE = OUTPUT_DIR / "stooq_links.txt"


def main():
    OUTPUT_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True
        )

        page = browser.new_page()

        response = page.goto(
            PAGE_URL,
            wait_until="networkidle",
            timeout=60000,
        )

        if response is None:
            raise RuntimeError(
                "No response from Stooq."
            )

        print(
            f"Stooq page HTTP status: "
            f"{response.status}"
        )

        links = page.locator("a")

        results = []

        for index in range(links.count()):
            link = links.nth(index)

            text = link.inner_text().strip()
            href = link.get_attribute("href")

            if not href:
                continue

            full_url = urljoin(
                PAGE_URL,
                href,
            )

            results.append(
                (
                    text,
                    href,
                    full_url,
                )
            )

        lines = []

        for text, href, full_url in results:
            lines.append(
                f"TEXT: {text}"
            )
            lines.append(
                f"HREF: {href}"
            )
            lines.append(
                f"FULL: {full_url}"
            )
            lines.append("")

        OUTPUT_FILE.write_text(
            "\n".join(lines),
            encoding="utf-8",
        )

        print(
            f"Found {len(results)} links."
        )

        print("")
        print(
            "Possible World/archive links:"
        )

        for text, href, full_url in results:
            combined = (
                f"{text} {href}"
            ).lower()

            if (
                "world" in combined
                or ".zip" in combined
                or "185" in combined
            ):
                print(
                    f"TEXT={text!r} "
                    f"HREF={href!r}"
                )
                print(
                    f"FULL={full_url}"
                )

        browser.close()

    print(
        f"Full link inventory saved to "
        f"{OUTPUT_FILE}"
    )


if __name__ == "__main__":
    main()
