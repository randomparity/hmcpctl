"""Contract tests for the core reusable Python facade (ADR 0118)."""

from __future__ import annotations

import ast
import inspect
import json
import subprocess
import sys
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path
from typing import get_args

import pytest
from facade_contract import (
    FIELDS,
    LITERALS,
    OPERATIONS,
    check_connection,
    check_errors,
    check_model,
    check_operation,
)

from hmcpctl import api
from hmcpctl.client.core import (
    HMCClient,
    HMCVerifySSLDefaultWarning,
)

_SUPPORTED_CLIENT_LIFECYCLE = frozenset(
    {"__init__", "__aenter__", "__aexit__", "is_logged_on", "logon", "logoff"}
)


def test_public_api_has_only_the_core_contract() -> None:
    check_connection()


def test_public_api_does_not_reexport_domain_operations() -> None:
    for name in api.__all__:
        exported = getattr(api, name)
        if inspect.isfunction(exported):
            assert not exported.__module__.startswith("hmcpctl.operations."), name
    assert not hasattr(api, "migrate_lpar")
    assert api.provision_lpar.__module__ == "hmcpctl._api_workflows"
    assert not hasattr(api, "ProfileOverwrite")
    assert not hasattr(api, "create_volume_group")
    assert not hasattr(api, "list_sriov_physical_ports")


@pytest.mark.parametrize("name", OPERATIONS)
def test_public_operation_signature(name: str) -> None:
    check_operation(name)


@pytest.mark.parametrize(
    ("name", "parameter", "wrong"),
    [
        ("delete_lpar", "ownership_override", "False"),
        ("list_lpar_refcodes", "count", "1"),
        ("list_systems", "state", "None"),
    ],
)
def test_public_operation_rejects_string_defaults(monkeypatch, name, parameter, wrong):
    operation = getattr(api, name)
    signature = inspect.signature(operation)
    parameters = dict(signature.parameters)
    parameters[parameter] = parameters[parameter].replace(default=wrong)
    monkeypatch.setattr(
        operation,
        "__signature__",
        signature.replace(parameters=parameters.values()),
        raising=False,
    )
    with pytest.raises(AssertionError):
        check_operation(name)


@pytest.mark.parametrize("name", FIELDS)
def test_frozen_result_contract(name: str) -> None:
    check_model(name)


@pytest.mark.parametrize("name", LITERALS)
def test_public_vocabulary(name: str) -> None:
    assert get_args(getattr(api, name)) == LITERALS[name]


def test_default_tls_warning_has_its_documented_owner() -> None:
    assert HMCVerifySSLDefaultWarning.__module__ == "hmcpctl.client.core"


def test_old_package_name_is_absent() -> None:
    assert find_spec("hmc_mcp") is None


def test_hmc_client_supported_lifecycle_members_are_present() -> None:
    assert {
        name for name in _SUPPORTED_CLIENT_LIFECYCLE if hasattr(api.HMCClient, name)
    } == _SUPPORTED_CLIENT_LIFECYCLE


def test_hmc_config_isolated_construction_member_is_supported() -> None:
    assert str(inspect.signature(api.HMCConfig.from_mapping)) == (
        "(values: 'Mapping[str, Any]') -> 'Self'"
    )
    isolated = api.HMCConfig.from_mapping({"host": "hmc.example.test"})
    assert type(isolated) is api.HMCConfig
    assert set(isolated.model_dump()) == set(api.HMCConfig.model_fields)


def test_public_error_hierarchy_is_frozen() -> None:
    check_errors()


def test_package_initializers_do_not_define_compatibility_manifests() -> None:
    package_root = Path(__file__).resolve().parents[2] / "src/hmcpctl"
    offenders = []
    for path in package_root.rglob("__init__.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if any(
            isinstance(node, (ast.Assign, ast.AnnAssign))
            and any(
                isinstance(target, ast.Name) and target.id == "__all__"
                for target in (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
            )
            for node in tree.body
        ):
            offenders.append(path.relative_to(package_root).as_posix())
    assert offenders == []


def test_importing_public_api_does_not_import_presentation_modules() -> None:
    script = """
import sys
import hmcpctl.api

loaded = sorted(
    name for name in sys.modules
    if name == 'hmcpctl._app'
    or name == 'hmcpctl.cli'
    or name.startswith('hmcpctl.cli_commands')
    or name == 'hmcpctl.server'
    or name.startswith('hmcpctl.server_tools')
)
assert loaded == [], loaded
"""
    subprocess.run([sys.executable, "-c", script], check=True)


_DOMAIN_LEAF_EXPORTS: dict[str, list[str]] = json.loads(
    (
        Path(__file__).resolve().parents[1] / "fixtures" / "domain_leaf_exports.json"
    ).read_text(encoding="utf-8")
)


@pytest.mark.parametrize("module_name", sorted(_DOMAIN_LEAF_EXPORTS))
def test_consumer_leaf_exports_exact_domain_bindings(module_name: str) -> None:
    module = import_module(module_name)
    expected = _DOMAIN_LEAF_EXPORTS[module_name]
    assert isinstance(module.__all__, list)
    assert sorted(module.__all__) == sorted(expected)

    imported: dict[str, object] = {}
    # The fixture names installed modules. Execute Python's actual star-import statement.
    exec(f"from {module.__name__} import *", {}, imported)  # noqa: S102
    assert imported.keys() == set(expected)
    for name in expected:
        assert imported[name] is getattr(module, name)


def test_explicit_capacity_import_keeps_its_original_binding() -> None:
    from hmcpctl.operations.inventory import capacity
    from hmcpctl.operations.inventory.capacity import HMCClient as capacity_client

    assert capacity_client is HMCClient
    assert "HMCClient" not in capacity.__all__


def test_lifecycle_input_factories_and_frozen_results():
    assignments = api.LparPcieAssignments()
    assert assignments.dedicated == assignments.sriov == assignments.vnics == ()
    create = api.LparCreation("guest", "AIX/Linux", api.LparResources())
    assert create.physical_io == api.LparPhysicalIO()
    assert create.creation_memory == api.LparCreationMemory()
    assert create.settings == api.LparSettings()
    assert create.stamp_policy == "best-effort"
    with pytest.raises(AttributeError):
        api.JobHandle("original", None).job_id = "changed"


def test_installation_contract():
    assert len(OPERATIONS) == 45
    assert api.PowerOnActivation().netboot is None
    assert api.ConsoleCapture("s", "p", b"", "idle", True).error is None
    result = api.StorageUploadResult({}, status="uploaded")
    assert result.job is None and result.source_sha256 is None
