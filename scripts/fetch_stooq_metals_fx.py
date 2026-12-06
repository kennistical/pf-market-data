import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


TESTS = [
    (
        "XAU daily chart",
        "https://xaus.com/api/v1/chart?symbol=xau&range=1mo&interval=1d",
    ),
    (
        "XAG daily chart",
        "https://xaus.com/api/v1/chart?symbol=xag&range=1mo&interval=1d",
    ),
    (
        "Spot snapshot",
        "https://xaus.com/api/v1/spot?currency=USD&unit=oz&compact=1",
    ),
]


def fetch_json(name, url):
    print("")
    print("=" * 72)
    print(name)
    print("=" * 72)
    print(f"URL: {url}")

    request = Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 "
                "(compatible; pf-market-data/1.0)"
            ),
            "Accept": "application/json",
        },
    )

    try:
        with urlopen(
            request,
            timeout=30,
        ) as response:
            status = response.status
            content_type = response.headers.get(
                "Content-Type",
                "",
            )
            raw = response.read().decode(
                "utf-8",
                errors="replace",
            )

    except (
        HTTPError,
        URLError,
        TimeoutError,
    ) as exc:
        print(f"REQUEST FAILED: {exc}")
        return False

    print(f"HTTP status: {status}")
    print(f"Content-Type: {content_type}")
    print(f"Response length: {len(raw):,}")

    try:
        payload = json.loads(raw)

    except json.JSONDecodeError:
        print("INVALID JSON RESPONSE")
        print(
            "First 500 characters:"
        )
        print(raw[:500])
        return False

    print(
        "Top-level JSON keys:",
        sorted(payload.keys())
        if isinstance(payload, dict)
        else f"type={type(payload).__name__}",
    )

    print("")
    print("JSON sample:")
    print(
        json.dumps(
            payload,
            indent=2,
        )[:5000]
    )

    return True


def main():
    print(
        "XAUS API connectivity and "
        "daily-OHLC structure probe"
    )

    results = []

    for name, url in TESTS:
        results.append(
            (
                name,
                fetch_json(
                    name,
                    url,
                ),
            )
        )

    print("")
    print("=" * 72)
    print("PROBE SUMMARY")
    print("=" * 72)

    failed = []

    for name, success in results:
        status = (
            "PASS"
            if success
            else "FAIL"
        )

        print(
            f"{name}: {status}"
        )

        if not success:
            failed.append(name)

    if failed:
        raise RuntimeError(
            "One or more XAUS probes failed: "
            + ", ".join(failed)
        )

    print(
        "All XAUS connectivity probes passed."
    )


if __name__ == "__main__":
    main()
