"""Publish a private operator confirmation for a pending ST77 invitation."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from live_test.netboot_handoff import LIMIT, publish_confirmation


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="private attempt directory (0700)")
    args = parser.parse_args(argv)
    try:
        publish_confirmation(args.directory, sys.stdin.buffer.read(LIMIT + 1))
    except (OSError, ValueError, TypeError):
        print(
            "Confirmation refused; check the invitation, private files and response.",
            file=sys.stderr,
        )
        return 1
    print("Confirmation published; the waiting runner must validate and accept it.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
