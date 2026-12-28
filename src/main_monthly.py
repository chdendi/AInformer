from __future__ import annotations

import argparse
import asyncio
import logging
import os
from datetime import date, datetime

from .build_api import build_api
from .config import LLMConfig, ensure_dirs, tz
from .render.index_page import write_index
from .summarize.monthly import run_monthly

log = logging.getLogger("ainformer.monthly")


def _previous_month(today: date) -> tuple[int, int]:
    if today.month == 1:
        return today.year - 1, 12
    return today.year, today.month - 1


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    p = argparse.ArgumentParser()
    p.add_argument("--year", type=int)
    p.add_argument("--month", type=int)
    args = p.parse_args()
    if args.year is not None and not 1 <= args.year <= 9999:
        p.error("--year must be between 1 and 9999")
    if (args.year is None) != (args.month is None):
        p.error("--year and --month must be supplied together")
    if args.month is not None and not 1 <= args.month <= 12:
        p.error("--month must be between 1 and 12")

    today = datetime.now(tz()).date()
    if args.year and args.month:
        year, month = args.year, args.month
    else:
        year, month = _previous_month(today)

    ensure_dirs()
    cfg = LLMConfig.from_env()
    asyncio.run(run_monthly(year, month, cfg))
    write_index()
    build_api()
    print(f"✅ Monthly report generated for {year}-{month:02d}")


if __name__ == "__main__":
    main()
