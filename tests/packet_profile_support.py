"""Private file fixtures and delegated packet CLI arguments for offline tests."""

import hashlib
import json
import os
import sys
from pathlib import Path

from hmcpctl.config import config_dir

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))

import live_test_preflight as preflight
import live_test_recovery as recovery

ROUTES = {
    "lpar-serial-adapter": "--serial-procedure",
    "lpar-boot-start": "--boot-start-procedure",
    "system-profile-source": "--source-packet",
    "system-profile-activation-source": "--activation-source-packet",
    "vios-ame-source": "--vios-ame-source-packet",
    "vios-boot-source": "--vios-boot-source-packet",
    "vnic-creation-policy": "--vnic-creation-policy-packet",
    "client-ethernet-update": "--ethernet-update-procedure",
}


def private_json(path, data):
    path.write_text(json.dumps(data))
    path.chmod(0o600)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def target_profile(home, monkeypatch, *, trusted):
    for key in list(os.environ):
        if key.upper().startswith("HMC_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "xdg"))
    monkeypatch.setenv("PACKET_ONLY_PASSWORD", "from-the-process")
    directory = config_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "config.toml"
    names = ("operator-default", "test", "selected", "fixture")
    path.write_text(
        'default_profile="operator-default"\n'
        + "".join(
            f'[profiles.{name}]\nhost="disposable.example"\nuser="{name}"\nverify_ssl=true\n'
            'password_env="PACKET_ONLY_PASSWORD"\n'  # pragma: allowlist secret - synthetic environment variable name
            for name in names
        )
    )
    path.chmod(0o600 if trusted else 0o666)
    return path


def arguments(group, mode, packet, digest, original, output):
    bound = ["--packet", str(packet), "--packet-sha256", digest]
    destination = [] if group == "system-profile-source" else ["--output", str(output)]
    if mode == "preflight":
        return preflight.main, ["--group", group, *bound, *destination]
    switch = ROUTES[group]
    if switch.endswith("-procedure"):
        extra = destination if group == "client-ethernet-update" else []
        return recovery.main, ["--results", str(original), switch, *extra]
    return recovery.main, [
        "--results",
        str(original),
        switch,
        str(packet),
        "--packet-sha256",
        digest,
        *destination,
    ]
