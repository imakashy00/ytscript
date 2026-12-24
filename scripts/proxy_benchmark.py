"""Measure success rate, speed and proxy cost per 1,000 transcripts.

    PROXY_URL=http://user:pass@host:port \
        python -m scripts.proxy_benchmark urls.txt --price-per-gb 4

`urls.txt` has one YouTube URL per line; use about 200 of the kind your
customers will send. Nothing is stored. The plans in app/core/plans.py keep a
75% margin as long as the cost stays below $0.40 per 1,000.
"""

import argparse
import math
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from loguru import logger

from app.core.settings import settings
from app.services import youtube

BUDGET = 0.40


def run(url: str, language: str) -> tuple[str, int, float]:
    video_id = youtube.parse_video_id(url)
    if video_id is None:
        return "INVALID_URL", 0, 0.0
    started = time.monotonic()
    try:
        result = youtube._fetch_blocking(video_id, language)
        code = "OK" if result.track else "LANGUAGE_NOT_AVAILABLE"
        return code, result.bytes_used, time.monotonic() - started
    except youtube.FetchError as exc:
        return exc.code, exc.bytes_used, time.monotonic() - started


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("file", type=Path)
    parser.add_argument("--price-per-gb", type=float, default=4.0)
    parser.add_argument("--language", default="en")
    parser.add_argument("--parallel", type=int, default=settings.TRANSCRIPT_CONCURRENCY)
    args = parser.parse_args()

    logger.remove()
    urls = [line.strip() for line in args.file.read_text().splitlines() if line.strip()]
    if not settings.PROXY_URL.get_secret_value():
        print("Warning: PROXY_URL is empty, so this measures your own connection.\n")
    # The first fetch also reads the shared key (~360 KB, once a day in
    # production). Do that up front so it does not distort a small sample.
    run(urls[0], args.language)
    with ThreadPoolExecutor(args.parallel) as pool:
        results = list(pool.map(lambda url: run(url, args.language), urls))

    codes = [code for code, _, _ in results]
    for code in sorted(set(codes), key=codes.count, reverse=True):
        print(f"{code:<24}{codes.count(code):>6}  {codes.count(code) / len(codes):.0%}")
    times = sorted(seconds for code, _, seconds in results if code == "OK")
    if not times:
        print("\nNo transcript was fetched, so there is no cost to report.")
        return
    # Failed lookups use data too, so they are part of the cost of the good ones.
    total = sum(used for _, used, _ in results)
    cost = total / 1e9 * args.price_per_gb / len(times) * 1000
    print(f"\nTime         median {statistics.median(times):.2f}s, "
          f"95% within {times[math.ceil(len(times) * 0.95) - 1]:.2f}s")  # fmt: skip
    print(f"Data         {total / len(times) / 1000:.0f} KB per transcript")
    print(f"Cost         ${cost:.2f} per 1,000 transcripts (budget ${BUDGET:.2f})")
    if cost > BUDGET:
        print("Over budget: lower the credits in app/core/plans.py before launch.")
    print("\nCompare the data with your proxy dashboard: it also bills connection "
          "setup, which is not counted here.")  # fmt: skip


if __name__ == "__main__":
    main()
