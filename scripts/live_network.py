"""Run the network arm of the live integration suite against a real HMC.

Covers subtasks 2 and 9: the virtual-network, client-adapter and VIOS-label reads,
and the round trips on the test partition and the VIOS serving it (issue #629). It
is the only arm that runs ST9: a test VLAN, client adapters added and removed, and
VIOS FC-port and vFC group labels changed and restored.

Usage:
    uv run --no-sync python scripts/live_network.py

Equivalent to `live_test_runner.py --group network`, and named so that an
operator picking an arm from the runbook cannot mistype the group or land on
a different one. Results go to `test-results-network.json`.

**This mutates a managed system.** Run `scripts/live_test_preflight.py
--group network` first to see what it will touch.

With --core it runs the Ethernet-only group after preflight --group network-core:
the subtask 2 reads, then one network and one client network adapter on the VLAN and
switch of LIVE_TEST_NETWORK_TARGET_JSON, which it requires. No storage adapter, label
or refusal test runs. A release window runs this route. Recover
test-results-network-core.json.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from live_test import runner
from live_test.arms import network

GROUP = network.GROUP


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
        "--core", action="store_true", help="run the Ethernet-only group"
    )
    args = parser.parse_args(argv)
    return runner._run_from_arguments(
        ["--group", network.CORE_GROUP if args.core else GROUP]
    )


if __name__ == "__main__":
    raise SystemExit(main())
