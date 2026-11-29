"""Read-only developer inventory: python -m tools.native_staging_inventory."""
from __future__ import annotations

import argparse
import json
import math

from app.utils.native_staging_report import build_native_staging_report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-age-days", type=float, default=2.0,
                        help="Include jobs with a staging candidate at least this old")
    args = parser.parse_args(argv)
    if not math.isfinite(args.max_age_days) or args.max_age_days < 0:
        parser.error("--max-age-days must be finite and nonnegative")
    print(json.dumps(build_native_staging_report(max_age_days=args.max_age_days), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
