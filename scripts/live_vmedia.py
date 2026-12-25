"""Run the vmedia arm of the live integration suite against a real HMC.

Covers subtasks 16-22: the VIOS's media repository (created only when it has
none), a blank medium's create/mount/unmount/delete round trip, and, when the
configured ISO exists, its upload and a boot from it.

Usage:
    uv run --no-sync python scripts/live_vmedia.py

Equivalent to `live_test_runner.py --group vmedia`, and named so that an
operator picking an arm from the runbook cannot mistype the group or land on
a different one. Results go to `test-results-vmedia.json`.

**This mutates a managed system.** Run `scripts/live_test_preflight.py
--group vmedia` first to see what it will touch.

The release window uses --core after preflight --group vmedia-core. It uploads the ISO
and round-trips one blank medium on a VIOS that already has a media repository. It writes
no repository and powers no partition. Recover test-results-vmedia-core.json.

Everything else about a run is configuration, and the runner itself is there for an
invocation this does not cover.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from live_test import runner
from live_test.arms import vmedia

GROUP = vmedia.GROUP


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
        help="run the release window's upload and blank medium only",
    )
    args = parser.parse_args(argv)
    return runner._run_from_arguments(
        ["--group", vmedia.CORE_GROUP if args.core else GROUP]
    )


if __name__ == "__main__":
    raise SystemExit(main())
