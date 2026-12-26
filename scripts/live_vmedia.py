"""Run one part of the vmedia arm (subtasks 16-22) against a real HMC.

Usage, with one of:
    uv run --no-sync python scripts/live_vmedia.py --core
    uv run --no-sync python scripts/live_vmedia.py --repository
    uv run --no-sync python scripts/live_vmedia.py --boot

--core is the release window's route: it uploads the ISO and round-trips one blank medium
on a VIOS that already has a media repository. It writes no repository and powers no
partition.
--repository creates, replaces and deletes a media repository. The VIOS must have none.
--boot uploads the ISO, boots the test partition from it and lists the mappings. The VIOS
must have one media repository. The partition ends powered off.

Equivalent to `live_test_runner.py --group vmedia-core`, `vmedia-repository` or
`vmedia-boot`, and named so that an operator picking an arm from the runbook cannot
mistype the group. Results go to `test-results-<group>.json`.

**This mutates a managed system.** Run `scripts/live_test_preflight.py --group <group>`
first to see what it will touch, and `scripts/live_test_recovery.py` on the file after.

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

ROUTES = {
    "--core": (vmedia.CORE_GROUP, "the release window's upload and blank medium only"),
    "--repository": (vmedia.REPOSITORY_GROUP, "the repository lifecycle"),
    "--boot": (vmedia.BOOT_GROUP, "the boot from the ISO"),
}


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
    route = parser.add_mutually_exclusive_group(required=True)
    for option, (group, text) in ROUTES.items():
        route.add_argument(
            option, dest="group", action="store_const", const=group, help=text
        )
    args = parser.parse_args(argv)
    return runner._run_from_arguments(["--group", args.group])


if __name__ == "__main__":
    raise SystemExit(main())
