"""Classify synthetic passive guest observations independently of HMC state."""

import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))

from live_test.arms.netboot_guest import Expected, guest_result

EXPECTED = Expected(
    "02:00:00:00:01:02",
    "eth3",
    "198.51.100.10",
    "198.51.100.1",
    "255.255.255.0",
    "http://source.example/stream9",
)
KERNEL = b"[    0.000000] Linux version 5.14.0-test.el9.ppc64le (offline builder)"
ARGS = (
    b"BOOT_IMAGE=020000000102/ppc/ppc64/vmlinuz ifname=eth3:02:00:00:00:01:02 "
    b"ip=198.51.100.10::198.51.100.1:255.255.255.0::eth3:none "
    b"inst.stage2=http://source.example/stream9"
)
COMMAND = b"[    0.000000] Kernel command line: " + ARGS
BANNER = b"Welcome to CentOS Stream 9 dracut-099-3.test (Initramfs)!"
REPO = b" inst.repo=http://packages.example/stream9"


def capture(*lines):
    return b"\r\n".join(lines) + b"\r\n"


def test_release_with_color_and_variable_build():
    banner = (
        b"Welcome to \x1b[0;31mCentOS Stream 9 dracut-107-2.el9_6 (Initramfs)\x1b[0m!"
    )
    assert guest_result(capture(KERNEL, COMMAND, banner), EXPECTED) == "verified"


@pytest.mark.parametrize(
    "hostname",
    [
        b"",
        b"n",
        b"Node-2.example",
        b"node.example.",
        b".".join([b"a" * 63] * 3 + [b"z" * 61]),
    ],
)
def test_static_ip_optional_hostname(hostname):
    command = COMMAND.replace(b"::eth3", b":" + hostname + b":eth3")
    assert guest_result(capture(KERNEL, command, BANNER), EXPECTED) == "verified"


@pytest.mark.parametrize(
    "hostname",
    [
        b".",
        b"node..",
        b"a..b",
        b"-a",
        b"a-",
        b"a_b",
        b"x:y",
        b"a" * 64,
        b".".join([b"a" * 63] * 3 + [b"z" * 62]),
    ],
)
def test_invalid_static_ip_hostname(hostname):
    command = COMMAND.replace(b"::eth3", b":" + hostname + b":eth3")
    assert guest_result(capture(KERNEL, command, BANNER), EXPECTED) == "mismatch"


def test_duplicate_populated_static_ip():
    command = COMMAND.replace(b"::eth3", b":node:eth3")
    ip = next(arg for arg in command.split() if arg.startswith(b"ip="))
    assert (
        guest_result(capture(KERNEL, command + b" " + ip, BANNER), EXPECTED)
        == "mismatch"
    )


def test_package_source_bound_only_when_independently_identified():
    plain = capture(KERNEL, COMMAND, BANNER)
    with_repo = capture(KERNEL, COMMAND + REPO, BANNER)
    bound = replace(EXPECTED, repo="http://packages.example/stream9")
    assert guest_result(plain, EXPECTED) == "verified"
    assert guest_result(with_repo, EXPECTED) == "verified"
    assert guest_result(with_repo, bound) == "verified"
    assert guest_result(plain, bound) == "mismatch"
    assert guest_result(with_repo, replace(bound, repo=bound.stage2)) == "mismatch"


@pytest.mark.parametrize(
    "stream",
    [
        b"",
        b"login: ",
        capture(COMMAND, BANNER),
        capture(b"Welcome to Open Firmware", BANNER),
        capture(b"Preparing to boot Linux version 5.14.0", BANNER),
        capture(KERNEL, BANNER),
        capture(KERNEL, COMMAND),
        capture(KERNEL, COMMAND, BANNER).rstrip(),
        capture(KERNEL, b"command line: " + ARGS, BANNER),
        capture(
            KERNEL,
            b"[    0.000000] Unknown kernel command line parameters " + ARGS,
            BANNER,
        ),
        capture(KERNEL, COMMAND, b"loader echo: " + BANNER),
    ],
)
def test_missing_guest_lines(stream):
    assert guest_result(stream, EXPECTED) == "missing"


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (b"020000000102/", b"020000000103/"),
        (b"/ppc/ppc64/", b"/disk/"),
        (b"eth3:02:", b"eth4:02:"),
        (b":01:02 ", b":01:03 "),
        (b"198.51.100.10::", b"198.51.100.11::"),
        (b"::198.51.100.1:", b"::198.51.100.2:"),
        (b"255.255.255.0", b"255.255.0.0"),
        (b"eth3:none", b"eth4:none"),
        (b"eth3:none", b"eth3:dhcp"),
        (b"eth3:none", b"eth3:none:1500"),
        (b"eth3:none", b"eth3:none:"),
        (b" ip=", b" other="),
        (b"::eth3", b":eth3"),
        (b"::198.51.100.1:", b":peer:198.51.100.1:"),
        (b"inst.stage2=", b"inst.repo="),
        (b"/stream9", b"/other"),
    ],
)
def test_mismatched_boot_source(before, after):
    assert (
        guest_result(capture(KERNEL, COMMAND.replace(before, after), BANNER), EXPECTED)
        == "mismatch"
    )


@pytest.mark.parametrize(
    "extra",
    [
        b"--",
        b"ip=dhcp",
        b"inst.stage2=http://source.example/stream9",
        b"inst.repo",
        b"inst.repo=a inst.repo=b",
        b"inst.ks=http://x",
        b"ks",
        b"inst.noninteractive",
        b"inst.cmdline",
        b'"quoted"',
        b"escape\\",
        b"other=\xff",
        b"other=\x01",
    ],
)
def test_reject_ambiguous_or_noninteractive_arguments(extra):
    assert (
        guest_result(capture(KERNEL, COMMAND + b" " + extra, BANNER), EXPECTED)
        == "mismatch"
    )


@pytest.mark.parametrize(
    "lines",
    [
        (KERNEL, COMMAND, BANNER.replace(b"CentOS", b"Cent\rOS")),
        (KERNEL, COMMAND, BANNER.replace(b"CentOS", b"Cent\x1b[1DOS")),
        (COMMAND, KERNEL, BANNER),
        (KERNEL, BANNER, COMMAND),
        (KERNEL.replace(b"ppc64le", b"x86_64"), COMMAND, BANNER),
        (KERNEL, COMMAND, BANNER.replace(b"Stream 9", b"Stream 10")),
        (KERNEL, COMMAND, BANNER.replace(b"CentOS Stream 9", b"Fedora Linux 42")),
        (KERNEL, COMMAND, b"Booting initrd of Fedora Linux 42", BANNER),
        (KERNEL, COMMAND, b"Welcome to Open Firmware", BANNER),
        (KERNEL, COMMAND, b"Preparing to boot Linux version 6.1", BANNER),
        (KERNEL, KERNEL, COMMAND, BANNER),
        (KERNEL, COMMAND, COMMAND, BANNER),
        (KERNEL, COMMAND, BANNER, BANNER),
    ],
)
def test_conflicting_release_or_boot_sequence(lines):
    assert guest_result(capture(*lines), EXPECTED) == "mismatch"


@pytest.mark.parametrize(
    "lines",
    [
        (BANNER,),
        (b"partial kernel output fragment", BANNER),
        (b"\x1b[0m", BANNER, b"login: "),
    ],
)
def test_initramfs_only_when_kernel_lines_precede_attach(lines):
    assert guest_result(capture(*lines), EXPECTED) == "initramfs-only"


@pytest.mark.parametrize(
    "lines",
    [
        (BANNER, BANNER),
        (BANNER.replace(b"CentOS Stream 9", b"Fedora Linux 42"),),
        (BANNER, b"Welcome to Open Firmware"),
        (b"Booting initrd of Fedora Linux 42", BANNER),
    ],
)
def test_late_attach_still_rejects_contradiction(lines):
    assert guest_result(capture(*lines), EXPECTED) == "mismatch"


def test_capture_bound():
    witness = capture(KERNEL, COMMAND, BANNER)
    bounded = witness.ljust(262144, b"x")
    assert guest_result(bounded, EXPECTED) == "verified"
    assert guest_result(bounded + b"x", EXPECTED) == "mismatch"
