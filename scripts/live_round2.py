"""Run the round2 arm of the live integration suite against a real HMC.

Covers subtasks 0-15: connectivity, inventory, LPAR lifecycle, networking, storage, users, metrics and the CLI escape hatch.

Usage:
    uv run --no-sync python scripts/live_round2.py

Equivalent to `live_test_runner.py --group round2`, and named so that an
operator picking an arm from the runbook cannot mistype the group or land on
a different one. Results go to `test-results-round2.json`.

**This mutates a managed system.** Run `scripts/live_test_preflight.py
--group round2` first to see what it will touch.

The release window uses --core after preflight --group round2-core.
Only ST0, ST1, ST4, ST8, ST10 and ST12 run. Recover test-results-round2-core.json.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from live_test import runner

GROUP = "round2"


def main(argv: list[str] | None = None) -> int:
    """Dispatch this arm through the runner's own argument entry point.

    `_run_from_arguments`, not `main`: the credential bootstrap, the
    git-ignored-destination guard and the per-group results path all live in
    the former. Calling `main` directly would run uncredentialled and write
    every arm's results over `test-results-round2.json`.
    """
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument(
        "--core",
        action="store_true",
        help="run inventory, scratch power, description and jobs",
    )
    args = parser.parse_args(argv)
    return runner._run_from_arguments(
        ["--group", runner.ROUND2_CORE if args.core else GROUP]
    )


if __name__ == "__main__":
    raise SystemExit(main())
