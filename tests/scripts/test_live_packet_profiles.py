"""Exercise trusted TOML resolution through the two packet-procedure front doors."""

import socket
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from packet_profile_support import ROUTES, arguments, private_json, target_profile
from test_live_lpar_boot_start_arm import packet as boot_packet
from test_live_lpar_serial_adapter_arm import packet as serial_packet
from test_live_system_profile_activation_source import packet as activation_packet  # noqa: F401 - pytest fixture
from test_live_system_profile_source import packet as system_packet
from test_live_vios_ame_source_arm import packet as ame_packet
from test_live_vios_boot_source_arm import packet as vios_boot_packet
from test_live_vnic_creation_policy_arm import packet as vnic_packet  # noqa: F401 - pytest fixture

sys.path.insert(0, str(Path(__file__).parents[2] / "scripts"))

from live_test import packet_profile
from live_test.arms import system_profile_activation_source as activation
from live_test.arms import vios_ame_source, vios_boot_source


@pytest.mark.parametrize(
    "group", [name for name in ROUTES if name != "client-ethernet-update"]
)
@pytest.mark.parametrize("mode", ["preflight", "recover"])
@pytest.mark.parametrize("trusted", [False, True])
def test_delegated_packet_toml(
    group, mode, trusted, request, tmp_path, monkeypatch, capsys
):
    tmp_path = tmp_path.resolve()
    values = {
        "lpar-serial-adapter": serial_packet,
        "lpar-boot-start": boot_packet,
        "system-profile-source": system_packet,
        "system-profile-activation-source": lambda: request.getfixturevalue(
            "activation_packet"
        ),
        "vnic-creation-policy": lambda: request.getfixturevalue("vnic_packet"),
        "vios-ame-source": lambda: ame_packet(tmp_path),
        "vios-boot-source": lambda: vios_boot_packet(tmp_path),
    }[group]()
    packet = tmp_path / "packet.json"
    original, output = tmp_path / "original.json", tmp_path / "output"
    if group == "system-profile-activation-source":
        monkeypatch.setattr(
            activation.source, "_revision", lambda: (values["tested_commit"], True)
        )
        monkeypatch.setattr(
            activation.subprocess,
            "check_output",
            lambda *a, **kw: values["tested_tree"],
        )
    if group in {"vios-ame-source", "vios-boot-source"}:
        arm = vios_ame_source if group == "vios-ame-source" else vios_boot_source
        # The offline case has no deployed hardware-attestation chain or earlier stage receipts.
        monkeypatch.setattr(arm, "_attest", lambda *_: None)
        monkeypatch.setattr(arm, "_predecessor", lambda *_: None)
        window = Path(values["window"]["directory"])
        if mode == "recover":
            values["baseline_sha256"] = "a" * 64
            original = window / "capture" / "results.json"
            original.parent.mkdir(mode=0o700)
        output = window / ("preflight-initial" if mode == "preflight" else "recover")
    digest = private_json(packet, values)
    private_json(original, {"packet_path": str(packet), "packet_sha256": digest})
    path = target_profile(tmp_path, monkeypatch, trusted=trusted)
    resolved = []
    loader = packet_profile._load_profile_from_document

    def observe(document, source, selector):
        config = loader(document, source, selector)
        resolved.append((source, selector, config.user, config.password))
        return config

    monkeypatch.setattr(packet_profile, "_load_profile_from_document", observe)
    offline = Mock(side_effect=AssertionError("no network connection permitted"))
    monkeypatch.setattr(socket, "getaddrinfo", offline)
    monkeypatch.setattr(socket.socket, "connect", offline)
    entry, argv = arguments(group, mode, packet, digest, original, output)
    assert entry(argv) == 2
    captured = capsys.readouterr()
    text = captured.out + captured.err
    offline.assert_not_called()
    if trusted:
        selector = values.get("configured_profile")
        if group == "system-profile-activation-source":
            selector = "selected"
        assert resolved == [
            (path, selector, selector or "operator-default", "from-the-process")
        ]
    else:
        assert not resolved
        assert "TOML profile" in text and "chmod 600" in text
    assert "from-the-process" not in text and "disposable.example" not in text


def test_packet_selector_and_export_precedence(tmp_path, monkeypatch):
    target_profile(tmp_path.resolve(), monkeypatch, trusted=True)
    monkeypatch.setenv("HMC_PROFILE", "fixture")
    assert packet_profile.load_profile().user == "fixture"
    assert packet_profile.load_profile("selected").user == "selected"
    monkeypatch.setenv("HMC_USER", "exported")
    assert packet_profile.load_profile("selected").user == "exported"


def test_packet_ignores_dotenv_and_redacts_resolution_error(tmp_path, monkeypatch):
    path = target_profile(tmp_path.resolve(), monkeypatch, trusted=True)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "PACKET_ONLY_PASSWORD=private-canary\n"  # pragma: allowlist secret - synthetic dotenv
    )
    monkeypatch.delenv("PACKET_ONLY_PASSWORD")
    with pytest.raises(packet_profile.LiveInputError, match="named password") as caught:
        packet_profile.load_profile("selected")
    assert caught.value.__context__ is None
    assert "PACKET_ONLY_PASSWORD" not in str(caught.value)
    path.unlink()  # disposable test fixture
    monkeypatch.setenv("HMC_HOST", "disposable.example")
    monkeypatch.setenv("HMC_USER", "operator")
    monkeypatch.setenv("HMC_PASSWORD", "private-canary")
    with pytest.raises(packet_profile.LiveInputError, match="Create.*TOML profile"):
        packet_profile.load_profile()
