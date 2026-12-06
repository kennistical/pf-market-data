import shutil
import tempfile
import zipfile
from pathlib import Path

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright


STOOQ_PAGE = "https://stooq.com/db/h/"

DIAGNOSTIC_DIR = Path("/tmp/stooq-diagnostics")
REPORT_FILE = DIAGNOSTIC_DIR / "stooq_download_probe.txt"

TARGETS = (
    "xauusd",
    "xagusd",
    "dx.f",
    "dxf",
)


def find_targets_in_zip(zip_path: Path):
    matches = {
        "XAUUSD": [],
        "XAGUSD": [],
        "DX.F": [],
    }

    with zipfile.ZipFile(zip_path, "r") as archive:
        members = archive.namelist()

        for member in members:
            lower_name = member.lower()

            if "xauusd" in lower_name:
                matches["XAUUSD"].append(member)

            if "xagusd" in lower_name:
                matches["XAGUSD"].append(member)

            if (
                "dx.f" in lower_name
                or "dxf" in lower_name
            ):
                matches["DX.F"].append(member)

    return matches, members


def main():
    DIAGNOSTIC_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    work_directory = Path(
        tempfile.mkdtemp(
            prefix="stooq-download-",
        )
    )

    lines = [
        "STOOQ DOWNLOAD PROBE",
        "=" * 72,
        f"Source page: {STOOQ_PAGE}",
        "",
    ]

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True,
            )

            context = browser.new_context(
                accept_downloads=True,
                user_agent=(
                    "Mozilla/5.0 "
                    "(Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 "
                    "(KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
            )

            page = context.new_page()

            captured_downloads = []

            def handle_download(download):
                captured_downloads.append(download)

            page.on(
                "download",
                handle_download,
            )

            try:
                page.goto(
                    STOOQ_PAGE,
                    wait_until="domcontentloaded",
                    timeout=60000,
                )

            except PlaywrightError as exc:
                if (
                    "Download is starting"
                    not in str(exc)
                ):
                    raise

                print(
                    "Stooq initiated a download "
                    "during navigation."
                )

            page.wait_for_timeout(5000)

            if not captured_downloads:
                raise RuntimeError(
                    "Stooq reported a download start, "
                    "but Playwright did not capture "
                    "a download object."
                )

            print(
                f"Captured "
                f"{len(captured_downloads)} download(s)."
            )

            for index, download in enumerate(
                captured_downloads,
                start=1,
            ):
                suggested_name = (
                    download.suggested_filename
                )

                save_path = (
                    work_directory
                    / suggested_name
                )

                download.save_as(
                    str(save_path)
                )

                file_size = (
                    save_path.stat().st_size
                )

                size_mb = (
                    file_size / 1048576
                )

                is_zip = zipfile.is_zipfile(
                    save_path
                )

                print("")
                print(
                    f"Download {index}"
                )
                print(
                    f"Suggested filename: "
                    f"{suggested_name}"
                )
                print(
                    f"Size: {size_mb:.1f} MB"
                )
                print(
                    f"Valid ZIP: {is_zip}"
                )

                lines.extend(
                    [
                        f"DOWNLOAD {index}",
                        "-" * 72,
                        (
                            "Suggested filename: "
                            f"{suggested_name}"
                        ),
                        (
                            "Size bytes: "
                            f"{file_size}"
                        ),
                        (
                            "Size MB: "
                            f"{size_mb:.1f}"
                        ),
                        (
                            "Valid ZIP: "
                            f"{is_zip}"
                        ),
                        "",
                    ]
                )

                if is_zip:
                    (
                        matches,
                        members,
                    ) = find_targets_in_zip(
                        save_path
                    )

                    print(
                        f"ZIP members: "
                        f"{len(members):,}"
                    )

                    lines.append(
                        "ZIP member count: "
                        f"{len(members):,}"
                    )
                    lines.append("")

                    for ticker in (
                        "XAUUSD",
                        "XAGUSD",
                        "DX.F",
                    ):
                        ticker_matches = (
                            matches[ticker]
                        )

                        print(
                            f"{ticker}: "
                            f"{len(ticker_matches)} "
                            "match(es)"
                        )

                        lines.append(ticker)
                        lines.append(
                            "-" * len(ticker)
                        )

                        if ticker_matches:
                            for member in (
                                ticker_matches
                            ):
                                print(
                                    f"  {member}"
                                )
                                lines.append(
                                    member
                                )
                        else:
                            lines.append(
                                "NO MATCH"
                            )

                        lines.append("")

                    lines.append(
                        "FIRST 100 ZIP MEMBERS"
                    )
                    lines.append("-" * 72)

                    for member in members[:100]:
                        lines.append(member)

                    lines.append("")

                else:
                    preview = (
                        save_path.read_bytes()[
                            :500
                        ]
                    )

                    print(
                        "First 500 bytes:"
                    )
                    print(
                        repr(preview)
                    )

                    lines.append(
                        "FIRST 500 BYTES"
                    )
                    lines.append("-" * 72)
                    lines.append(
                        repr(preview)
                    )
                    lines.append("")

            context.close()
            browser.close()

        REPORT_FILE.write_text(
            "\n".join(lines),
            encoding="utf-8",
        )

        print("")
        print(
            f"Diagnostic report saved to "
            f"{REPORT_FILE}"
        )

    finally:
        shutil.rmtree(
            work_directory,
            ignore_errors=True,
        )


if __name__ == "__main__":
    main()
