"""Run the dedicated arm of the live integration suite against a real HMC.

Covers subtask 24: dedicated PCIe slot assignment and teardown (issue #217).

Usage:
    uv run --no-sync python scripts/live_dedicated.py

Equivalent to `live_test_runner.py --group dedicated`, and named so that an
operator picking an arm from the runbook cannot mistype the group or land on
a different one. Results go to `test-results-dedicated.json`.

**This mutates a managed system.** Run `scripts/live_test_preflight.py
--group dedicated` first to see what it will touch.

The release window uses --core after preflight --group dedicated-core. It runs
only the ST29 adapter inventory reads and changes nothing. Recover
test-results-dedicated-core.json.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from live_test import runner
from live_test.arms import dedicated_pcie

GROUP = "dedicated"


def main(argv: list[str] | None = None) -> int:
    """Dispatch this arm through the runner's own argument entry point.

    `_run_from_arguments`, not `main`: the credential bootstrap, the
    git-ignored-destination guard and the per-group results path all live in
    the former. Calling `main` directly would run uncredentialled and write
    every arm's results over `test-results-round2.json`.
    """
    # `allow_abbrev=False`: a mistyped flag must not select the other route.
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument(
        "--core",
        action="store_true",
        help="run the read-only adapter inventory of the release window",
    )
    args = parser.parse_args(argv)
    return runner._run_from_arguments(
        ["--group", dedicated_pcie.CORE_GROUP if args.core else GROUP]
    )


if __name__ == "__main__":
    raise SystemExit(main())
