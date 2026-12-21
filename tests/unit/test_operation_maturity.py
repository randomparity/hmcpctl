"""Contract tests for the packaged operation-maturity projection."""

from __future__ import annotations

import json
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

import hmcpctl.operation_maturity as maturity


def _projection(
    *,
    operation: str = "system.list",
    implementation: str = "implemented",
    verification: str = "never-on-hardware",
    reason: str | None = None,
    observed_at: str | None = "2026-09-01T12:00:00Z",
) -> dict[str, object]:
    return {
        "format_version": 2,
        "runtime_eligibility": "existing-runtime-guards",
        "operations": [
            {
                "operation": operation,
                "implementation": implementation,
                "verification": verification,
                "first": [],
                "last": [],
                "release": None,
            }
        ],
    }


def _install_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, document: object
) -> None:
    (tmp_path / "_operation_maturity.json").write_text(
        json.dumps(document), encoding="utf-8"
    )
    monkeypatch.setattr(maturity.resources, "files", lambda _package: tmp_path)


def test_catalog_is_sparse_and_values_are_immutable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_projection(tmp_path, monkeypatch, _projection())

    catalog = maturity.operation_maturity_catalog()

    assert set(catalog) == {"system.list"}
    assert catalog["system.list"] == maturity.OperationMaturity(
        implementation="implemented",
        verification="never-on-hardware",
        runtime_eligibility="existing-runtime-guards",
    )
    with pytest.raises(TypeError):
        catalog["other.read"] = catalog["system.list"]  # type: ignore[index]
    with pytest.raises(FrozenInstanceError):
        catalog["system.list"].verification = "failed"  # type: ignore[misc]


def test_absent_valid_operation_resolves_to_explicit_unrecorded_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_projection(tmp_path, monkeypatch, _projection())

    result = maturity.operation_maturity("vnic.add")

    assert result == maturity.OperationMaturity(
        implementation="unrecorded",
        verification="never-on-hardware",
        runtime_eligibility="existing-runtime-guards",
    )
    assert maturity.operation_maturity_meta("vnic.add") == {
        "implementation": "unrecorded",
        "verification": "never-on-hardware",
        "runtime_eligibility": "existing-runtime-guards",
        "first": [],
        "last": [],
        "release": None,
    }


@pytest.mark.parametrize(
    "operation", ["", "system", "System.list", "system/list", "system.list.extra"]
)
def test_invalid_operation_id_is_rejected_before_resource_read(
    monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    monkeypatch.setattr(maturity, "_read_projection_document", pytest.fail)

    with pytest.raises(maturity.OperationMaturityError, match="operation ID"):
        maturity.operation_maturity(operation)


def test_unsupported_predecessor_state_is_rejected(tmp_path, monkeypatch):
    _install_projection(tmp_path, monkeypatch, _projection(verification="current"))
    with pytest.raises(maturity.OperationMaturityError):
        maturity.operation_maturity("system.list")


@pytest.mark.parametrize(
    "mutate",
    [
        lambda value: value.update({"unexpected": True}),
        lambda value: value["operations"][0].update({"unexpected": True}),
        lambda value: value["operations"][0].pop("last"),
        lambda value: value.update({"format_version": True}),
        lambda value: value.update({"runtime_eligibility": "promoted"}),
        lambda value: value["operations"][0].update({"operation": "System.list"}),
        lambda value: value["operations"][0].update({"implementation": []}),
        lambda value: value["operations"][0].update({"verification": {}}),
        lambda value: value["operations"][0].update({"reason": []}),
        lambda value: value["operations"][0].update({"observed_at": "not-a-time"}),
        lambda value: value["operations"][0].update(
            {"verification": "hardware-verified"}
        ),
        lambda value: value["operations"][0].update({"reason": "age-exceeded"}),
        lambda value: value["operations"].append(value["operations"][0].copy()),
    ],
)
def test_projection_schema_is_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutate
) -> None:
    document = _projection()
    mutate(document)
    _install_projection(tmp_path, monkeypatch, document)

    with pytest.raises(maturity.OperationMaturityError):
        maturity.operation_maturity_catalog()


def test_projection_rejects_duplicate_json_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "_operation_maturity.json").write_text(
        '{"format_version":1,"format_version":1,'
        '"runtime_eligibility":"existing-runtime-guards","operations":[]}',
        encoding="utf-8",
    )
    monkeypatch.setattr(maturity.resources, "files", lambda _package: tmp_path)

    with pytest.raises(maturity.OperationMaturityError, match="duplicate key"):
        maturity.operation_maturity_catalog()


@pytest.mark.parametrize("kind", ["lpar", "vios"])
@pytest.mark.parametrize(
    "operation", ["get_security_policy", "configure_security_policy"]
)
def test_security_policy_implementation_does_not_claim_hardware_evidence(
    kind, operation
):
    result = maturity.operation_maturity(f"{kind}.{operation}")
    assert result.implementation == "implemented"
    assert result.verification == "never-on-hardware"


def test_historical_attribution_and_exact_tag_remain_separate(tmp_path, monkeypatch):
    row = {
        "id": "a" * 64,
        "operation": "system.list",
        "observed_at": "2000-01-01",
        "tested_commit": "b" * 40,
        "scenario": "manual-inventory",
        "provenance": {
            "kind": "legacy-manual",
            "reference": "https://github.com/randomparity/hmcpctl/issues/2007#issuecomment-123",
            "source_sha256": "c" * 64,
            "event": "inventory",
            "limitations": ["date-only", "matrix-unavailable", "manual-observation"],
            "recovery_reference": None,
        },
    }
    value = _projection(verification="hardware-verified")
    value["operations"][0].update(first=[row], last=[row])
    _install_projection(tmp_path, monkeypatch, value)
    projected = maturity.operation_maturity("system.list")
    projected.metadata()["last"][0]["provenance"]["limitations"].clear()
    assert projected.metadata()["last"] == [row]
    assert projected.verification == "hardware-verified"
    assert maturity.operation_maturity_meta("system.list")["last"] == [row]
    assert projected.label == "hardware-verified (last 2000-01-01)"
    with pytest.raises(TypeError):
        projected.last[0]["tested_commit"] = "x"
    value["operations"][0]["verification"] = "verified-at-v0.1.0"
    _install_projection(tmp_path, monkeypatch, value)
    with pytest.raises(maturity.OperationMaturityError):
        maturity.operation_maturity("system.list")
    value["operations"][0]["release"] = {
        "tag": "v0.1.0",
        "tested_commit": "d" * 40,
        "reference": "https://github.com/randomparity/hmcpctl/releases/tag/v0.1.0",
        "matrix_sha256": ["e" * 64],
    }
    _install_projection(tmp_path, monkeypatch, value)
    assert (
        maturity.operation_maturity("system.list").verification == "verified-at-v0.1.0"
    )
    assert (
        maturity.operation_maturity_meta("system.list")["last"][0]["provenance"]["kind"]
        == "legacy-manual"
    )


@pytest.mark.parametrize("field,value", [("kind", []), ("limitations", [[]])])
def test_malformed_provenance_has_a_structured_error(
    tmp_path, monkeypatch, field, value
):
    row = next(
        row
        for row in json.loads(
            (
                Path(__file__).parents[2] / "docs/capabilities/hardware-history.json"
            ).read_text()
        )["observations"]
        if row["operation"] == "system.list"
    )
    row["provenance"][field] = value
    projected = _projection(verification="hardware-verified")
    projected["operations"][0].update(first=[row], last=[row])
    _install_projection(tmp_path, monkeypatch, projected)
    with pytest.raises(maturity.OperationMaturityError):
        maturity.operation_maturity("system.list")
