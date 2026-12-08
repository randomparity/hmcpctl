"""Release and source witness from the bounded, post-acquisition ST77 console bytes."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

_CLOCK = rb"\[ *[0-9]+\.[0-9]+\] "
_KERNEL = re.compile(_CLOCK + rb"Linux version (\S+) .+")
_COMMAND = re.compile(_CLOCK + rb"Kernel command line: (.*)")
_BANNER = re.compile(
    rb"Welcome to CentOS Stream 9 dracut-[0-9][0-9A-Za-z._+~-]* \(Initramfs\)!"
)
_WELCOME = re.compile(rb"Welcome to CentOS Stream 9!")
_OTHER_WELCOME = re.compile(rb"Welcome to [^!]*!")
_RELEASE_NUMBER = re.compile(rb" [0-9]")
_CONTROL = rb"(?:\x1b\[[0-9;?]{0,32}[A-Za-z])*"
_ANACONDA = re.compile(
    _CONTROL + rb"anaconda [0-9][0-9A-Za-z._+~-]* for CentOS Stream 9 started\."
)
_OTHER_ANACONDA = re.compile(_CONTROL + rb"anaconda \S+ for .+ started\.")
_HOST_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_COLOR = re.compile(rb"\x1b\[[0-9;]{0,32}m")


@dataclass(frozen=True)
class Expected:
    """Values frozen by the fixture and accepted private handoff."""

    mac: str
    interface: str
    client: str
    gateway: str
    netmask: str
    stage2: str
    repo: str | None = None


def _static_ip_matches(values: list[str], expected: Expected) -> bool:
    if len(values) != 1:
        return False
    fields = values[0].split(":")
    if (
        len(fields) != 7
        or fields[:4] != [expected.client, "", expected.gateway, expected.netmask]
        or fields[5:] != [expected.interface, "none"]
    ):
        return False
    hostname = fields[4].removesuffix(".")
    return not fields[4] or (
        len(hostname) <= 253
        and all(_HOST_LABEL.fullmatch(label) for label in hostname.split("."))
    )


def _mac_arguments_match(args: dict[str, list[str]], expected: Expected) -> bool:
    """Compare the MAC-bearing arguments; a MAC's hex letters may be in either case."""
    images, ifnames = args.get("BOOT_IMAGE", []), args.get("ifname", [])
    if len(images) != 1 or len(ifnames) != 1:
        return False
    image_mac, _, image_path = images[0].partition("/")
    interface, _, ifname_mac = ifnames[0].partition(":")
    mac = expected.mac.casefold()
    return (
        image_mac.casefold() == mac.replace(":", "")
        and image_path == "ppc/ppc64/vmlinuz"
        and interface == expected.interface
        and ifname_mac.casefold() == mac
    )


def _command_matches(raw: bytes, expected: Expected) -> bool:
    if not raw.isascii():
        return False
    command = raw.decode("ascii")
    if not command.isprintable() or any(char in command for char in "\"'\\"):
        return False
    args: dict[str, list[str]] = {}
    for arg in command.split():
        key, _, value = arg.partition("=")
        args.setdefault(key, []).append(value)
    if args.keys() & {"--", "ks", "inst.ks", "inst.noninteractive", "inst.cmdline"}:
        return False
    if not _mac_arguments_match(args, expected):
        return False
    required = {"inst.stage2": expected.stage2}
    if expected.repo is not None:
        required["inst.repo"] = expected.repo
    repos = args.get("inst.repo", [])
    if not _static_ip_matches(args.get("ip", []), expected):
        return False
    if len(repos) > 1 or repos == [""]:
        return False
    return all(args.get(key) == [value] for key, value in required.items())


def _boot_event(line: bytes, expected: Expected) -> str | None:
    if kernel := _KERNEL.fullmatch(line):
        return "kernel" if kernel[1].endswith(b".ppc64le") else "mismatch"
    if command := _COMMAND.fullmatch(line):
        return "command" if _command_matches(command[1], expected) else "mismatch"
    if _BANNER.fullmatch(line):
        return "banner"
    if _WELCOME.fullmatch(line):
        return "welcome"
    if _ANACONDA.fullmatch(line):
        return "anaconda"
    if _OTHER_WELCOME.fullmatch(line) and _RELEASE_NUMBER.search(line):
        return "mismatch"
    if _OTHER_ANACONDA.fullmatch(line):
        return "mismatch"
    if line.startswith(b"Welcome to ") and b"(Initramfs)" in line:
        return "mismatch"
    if b"Booting initrd of " in line:
        return "mismatch"
    if line.strip() == b"Welcome to Open Firmware" or line.startswith(
        b"Preparing to boot Linux version "
    ):
        return "firmware"
    return None


GuestResult = Literal[
    "verified", "initramfs-only", "installer-only", "missing", "mismatch"
]


def guest_result(stream: bytes, expected: Expected) -> GuestResult:
    """Classify complete LF-terminated guest lines from one passive observation.

    ``initramfs-only`` means the console attached after the kernel printed its
    version and command line: the banner is the first marker, and no firmware output
    shows that the console was attached early enough to see those kernel lines.
    ``installer-only`` means it attached after the banner too: the only markers are
    the post-switch-root welcome banner followed by the installer's start line.
    """
    if len(stream) > 262_144:
        return "mismatch"
    order = ("kernel", "command", "banner", "welcome", "anaconda")
    seen: list[str] = []
    firmware = False
    for raw in stream.split(b"\n")[:-1]:
        line = _COLOR.sub(b"", raw.rstrip(b"\r"))
        event = _boot_event(line, expected)
        if event in order:
            seen.append(event)
        elif event == "mismatch" or (event == "firmware" and seen):
            return "mismatch"
        firmware = firmware or event == "firmware"
    if seen != [stage for stage in order if stage in seen]:
        return "mismatch"
    early = [stage for stage in seen if stage in order[:3]]
    if early == list(order[:3]):
        return "verified"
    if firmware:
        return "missing"
    if early == ["banner"]:
        return "initramfs-only"
    if seen == ["welcome", "anaconda"]:
        return "installer-only"
    return "missing"
