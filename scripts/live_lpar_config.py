"""Run the lpar-config arm of the live integration suite against a real HMC.

Covers subtask 39: it creates one scratch partition named
`hmcpctl-live-lpar-<8 hex>`, changes its memory, processors and pending boot
order, then deletes it. Only the standalone diagnostic exercises optional
dedicated assignment, renames scratch and activates it to SMS.
The bound release route leaves scratch inactive and tests a distinct running
guest after cleanup (issue #2311).

Usage:
    uv run --no-sync python scripts/live_lpar_config.py

Equivalent to `live_test_runner.py --group lpar-config`, and named so that an
operator picking an arm from the runbook cannot mistype the group or land on a
different one. Results go to `test-results-lpar-config.json`.

**This mutates a managed system.** Run `scripts/live_test_preflight.py
--group lpar-config` first to see what it will touch.

The release window supplies --dlpar-sha256 and --results-file together.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from live_test import runner

#: The one argument vector this wrapper dispatches.
GROUP = "lpar-config"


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
    parser.add_argument("--dlpar-sha256")
    parser.add_argument("--results-file")
    args = parser.parse_args(argv)
    if args.dlpar_sha256 is not None or args.results_file is not None:
        if not args.dlpar_sha256 or not args.results_file:
            parser.error("supply --dlpar-sha256 and --results-file together")
        return runner._run_from_arguments(
            ["--group", GROUP, "--results-file", args.results_file],
            dlpar_sha256=args.dlpar_sha256,
        )
    return runner._run_from_arguments(["--group", GROUP])


if __name__ == "__main__":
    raise SystemExit(main())
