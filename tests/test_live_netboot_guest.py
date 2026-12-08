"""Classify synthetic passive guest observations independently of HMC state."""

import sys
import time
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
# Post-switch-root shapes observed on a live ST77 console; values are synthetic.
WELCOME = b"Welcome to \x1b[0;31mCentOS Stream 9\x1b[0m!\r"
ANACONDA = b"\x1b[?7727hanaconda 34.99.1-1.el9 for CentOS Stream 9 started."
# A control sequence the color filter keeps, ahead of a welcome line for another release.
FOREIGN_WELCOME_AFTER_CONTROL = b"\x1b[?7727hWelcome to Fedora Linux 42!"
INSTALLER = (
    b" Open in progress  \r\n"
    b" [\x1b[0;32m  OK  \x1b[0m] Finished \x1b[0;1;39mdracut initqueue hook\x1b[0m.\r\r\n"
    b"[   25.000001] systemd[1]: Detected architecture ppc64-le.\r\n"
    b"\r\r\n" + WELCOME + b"\r\n\r\r\n"
    b"         Starting \x1b[0;1;39mGenerate network units from Kernel command line"
    b"\x1b[0m...\r\r\n"
    b"[   26.000001] systemd[1]: Starting Generate network units from Kernel command "
    b"line...\r\n" + ANACONDA + b"\r\n"
    b" * installation log files are stored in /tmp during the installation\r\n"
    b"Please make a selection from the above ['c' to continue, 'q' to quit, 'r' to\r\n"
    b"refresh]: "
)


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


def test_installer_only_from_observed_post_switch_root_shapes():
    assert guest_result(INSTALLER, EXPECTED) == "installer-only"


def test_initramfs_banner_with_doubled_carriage_return():
    assert guest_result(capture(BANNER + b"\r"), EXPECTED) == "initramfs-only"


@pytest.mark.parametrize(
    ("lines", "result"),
    [
        ((KERNEL, COMMAND, BANNER, WELCOME, ANACONDA), "verified"),
        ((KERNEL, COMMAND, BANNER, WELCOME), "verified"),
        ((BANNER, WELCOME, ANACONDA), "initramfs-only"),
        ((BANNER, ANACONDA), "initramfs-only"),
        ((BANNER, WELCOME), "initramfs-only"),
        ((KERNEL, COMMAND, BANNER, ANACONDA), "verified"),
        (
            (WELCOME, b"Welcome to dracut-099 emergency shell!", ANACONDA),
            "installer-only",
        ),
        ((WELCOME, b"login: ", ANACONDA, b"refresh]: "), "installer-only"),
        ((KERNEL, COMMAND, BANNER, b"Welcome to emergency mode!"), "verified"),
    ],
)
def test_installer_lines_after_earlier_grades(lines, result):
    assert guest_result(capture(*lines), EXPECTED) == result


@pytest.mark.parametrize(
    "lines",
    [
        (WELCOME,),
        (WELCOME, b"localhost login: "),
        (ANACONDA,),
        (b"Welcome to Open Firmware", WELCOME, ANACONDA),
        (b"Preparing to boot Linux version 5.14.0", WELCOME, ANACONDA),
        (KERNEL, WELCOME, ANACONDA),
        (COMMAND, WELCOME, ANACONDA),
        (WELCOME.replace(b"!", b""), ANACONDA),
        (WELCOME, ANACONDA.replace(b"started.", b"starting")),
        (WELCOME, b"loader echo: " + ANACONDA),
        (b"loader echo: " + WELCOME, ANACONDA),
        (b"Welcome to CentOS Stream 9! (extra)", ANACONDA),
        (FOREIGN_WELCOME_AFTER_CONTROL,),
    ],
)
def test_installer_only_needs_both_lines_and_no_earlier_markers(lines):
    assert guest_result(capture(*lines), EXPECTED) == "missing"


@pytest.mark.parametrize(
    "lines",
    [
        (ANACONDA, WELCOME),
        (WELCOME, WELCOME, ANACONDA),
        (WELCOME, ANACONDA, ANACONDA),
        (BANNER, ANACONDA, WELCOME),
        (KERNEL, COMMAND, BANNER, WELCOME, WELCOME),
        (WELCOME, ANACONDA, b"Welcome to Open Firmware"),
        (b"Welcome to Fedora Linux 42 (Server Edition)!",),
        (WELCOME.replace(b"CentOS Stream 9", b"Fedora Linux 42"), ANACONDA),
        (WELCOME, ANACONDA.replace(b"CentOS Stream 9", b"Fedora Linux 42")),
        (WELCOME, ANACONDA.replace(b"Stream 9", b"Stream 10")),
        (KERNEL, COMMAND, BANNER, b"anaconda 41.1 for Fedora Linux 42 started."),
        (b"Welcome to CentOS Stream 10!",),
        (b"Welcome to CentOS Stream 10!", ANACONDA),
        (WELCOME.replace(b"Stream 9", b"Stream 10"), ANACONDA),
        (WELCOME, b"anaconda v34 for CentOS Stream 9 started."),
        (WELCOME, b"anaconda 34!x for CentOS Stream 9 started."),
        (b"anaconda v34 for CentOS Stream 9 started.",),
        (BANNER, b"anaconda v34 for CentOS Stream 9 started."),
    ],
)
def test_installer_lines_still_reject_contradiction(lines):
    assert guest_result(capture(*lines), EXPECTED) == "mismatch"


def test_long_unterminated_welcome_line_is_classified_in_linear_time():
    line = b"Welcome to " + b" 1" * 131_000
    started = time.monotonic()
    assert guest_result(capture(line), EXPECTED) == "missing"
    assert time.monotonic() - started < 2


# A synthetic MAC with hex letters, so its spelling case can differ.
LETTERED = replace(EXPECTED, mac="0a:bc:de:f0:01:02")
LETTERED_ARGS = ARGS.replace(b"020000000102/", b"0ABCDEF00102/").replace(
    b"eth3:02:00:00:00:01:02", b"eth3:0A:BC:DE:F0:01:02"
)


@pytest.mark.parametrize("expected_mac", ["0a:bc:de:f0:01:02", "0A:BC:DE:F0:01:02"])
@pytest.mark.parametrize(
    "args",
    [
        LETTERED_ARGS,
        LETTERED_ARGS.replace(b"0ABCDEF00102/", b"0abcdef00102/").replace(
            b":0A:BC:DE:F0:", b":0a:bc:de:f0:"
        ),
        LETTERED_ARGS.replace(b"0ABCDEF00102/", b"0aBcDeF00102/"),
    ],
)
def test_mac_hex_letters_match_in_either_case(expected_mac, args):
    command = b"[    0.000000] Kernel command line: " + args
    expected = replace(LETTERED, mac=expected_mac)
    assert guest_result(capture(KERNEL, command, BANNER), expected) == "verified"


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (b"0ABCDEF00102/", b"0ABCDEF00103/"),
        (b"0ABCDEF00102/", b"0ABCDEF0010200/"),
        (b"eth3:0A:BC:DE:F0:01:02", b"eth3:0A:BC:DE:F0:01:03"),
        (b"eth3:0A:", b"ETH3:0A:"),
        (b"/ppc/ppc64/", b"/PPC/ppc64/"),
        (b"eth3:0A:BC:DE:F0:01:02", b"eth3:0A:BC:DE:F0:01:02:00"),
        (b" ifname=", b" ifname=eth3:0A:BC:DE:F0:01:02 ifname="),
        (b" ifname=", b" ifname=eth3:0A:BC:DE:F0:01:03 ifname="),
        (b" ifname=", b" BOOT_IMAGE=0ABCDEF00102/ppc/ppc64/vmlinuz ifname="),
        (b" ifname=", b" BOOT_IMAGE=0ABCDEF00103/ppc/ppc64/vmlinuz ifname="),
    ],
)
def test_other_mac_interface_or_path_still_mismatches(before, after):
    command = b"[    0.000000] Kernel command line: " + LETTERED_ARGS.replace(
        before, after
    )
    assert guest_result(capture(KERNEL, command, BANNER), LETTERED) == "mismatch"
