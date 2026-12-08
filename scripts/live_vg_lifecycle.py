"""Run ST0 and the released ST42 lifecycle (one disk, or two with extend/reduce) on hardware.

This mutates a managed system. Run live_test_preflight.py --group vg-lifecycle
first. Supply --results-file with a fresh absolute path in a private directory.
"""

from __future__ import annotations

from live_test import runner


def main(argv: list[str] | None = None) -> int:
    return runner._run_private_group("vg-lifecycle", __doc__, argv)


if __name__ == "__main__":
    raise SystemExit(main())
