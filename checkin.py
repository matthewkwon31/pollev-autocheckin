#!/usr/bin/env python3
"""Wait for the first open PollEv question, answer it with your own account, and exit.

Exit codes: 0 = answered and confirmed (or found, with --dry-run),
            1 = time ran out / could not sign in / error, 130 = interrupted.
"""

from __future__ import annotations

import logging
import sys

from pollev.config import load_config
from pollev.runner import SUCCESS, run_checkin


def main(argv: list[str] | None = None) -> int:
    cfg = load_config(argv)
    logging.basicConfig(
        level=logging.DEBUG if cfg.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("asyncio").setLevel(logging.WARNING)
    return 0 if run_checkin(cfg) in SUCCESS else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        sys.exit(130)
