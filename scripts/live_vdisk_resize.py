"""Run the vdisk-resize arm of the live integration suite against a real HMC.

Covers subtasks 0 (read-only baseline) and 78 (issue #1979, ADR 0399). ST78 creates one
1 GiB scratch logical volume `hpctl<8 hex>` in `LIVE_TEST_VDISK_VOLUME_GROUP_NAME`,
grows it to 2 GiB with `hmc_extend_virtual_disk`, confirms the size with the VIOS's
`lslv`, and deletes it. The disk is never mapped.

Only when `LIVE_TEST_REPOSITORY_RESIZE_GIB` is set, and only when it is exactly one
GiB above the media repository's observed size, ST78 also grows that repository to
it with `hmc_resize_media_repository`. **That growth is permanent**: a repository
cannot shrink, so the arm records no cleanup and a rerun skips it.

Usage:
    uv run --no-sync python scripts/live_vdisk_resize.py

Equivalent to `live_test_runner.py --group vdisk-resize`. Results go to
`test-results-vdisk-resize.json`.

**This mutates a managed system.** Run `scripts/live_test_preflight.py
--group vdisk-resize` first to see what it will touch.

Takes no options: everything else about a run is configuration, and the
runner itself is there for an invocation this does not cover.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from live_test import runner

#: The one argument vector this wrapper dispatches.
GROUP = "vdisk-resize"


def main(argv: list[str] | None = None) -> int:
    """Dispatch this arm through the runner's own argument entry point.

    `_run_from_arguments`, not `main`: the credential bootstrap, the
    git-ignored-destination guard and the per-group results path all live in
    the former.
    """
    # Parsed so `--help` explains the arm instead of starting it.
    argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    ).parse_args(argv)
    return runner._run_from_arguments(["--group", GROUP])


if __name__ == "__main__":
    raise SystemExit(main())
