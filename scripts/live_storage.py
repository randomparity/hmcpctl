"""Run the storage arm of the live integration suite against a real HMC.

Covers subtasks 0, 3, 40 and 42: the baseline and VIOS identity, the storage and
cluster inventory reads, and a virtual disk's lifecycle on the test partition
(create, map, a delete refused while mapped, detach, delete, then the same
through attach-disk), plus an optional scratch volume group on one explicitly
released physical volume with guarded cleanup and snapshot restoration.

Usage:
    uv run --no-sync python scripts/live_storage.py

Equivalent to `live_test_runner.py --group storage`, and named so that an
operator picking an arm from the runbook cannot mistype the group or land on
a different one. Results go to `test-results-storage.json`.

**This mutates a managed system.** Run `scripts/live_test_preflight.py
--group storage` first to see what it will touch.

The release window uses --core after preflight --group storage-core.
Only ST0, ST3 and ST40 run, with results in test-results-storage-core.json.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from live_test import runner
from live_test.arms.storage_lifecycle import CORE_GROUP

GROUP = "storage"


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
        "--core", action="store_true", help="run only ST0, ST3 and ST40"
    )
    args = parser.parse_args(argv)
    return runner._run_from_arguments(["--group", CORE_GROUP if args.core else GROUP])


if __name__ == "__main__":
    raise SystemExit(main())
