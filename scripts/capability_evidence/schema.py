"""Schemas for the capability inventory and implementation scope."""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any, TypeGuard

MATURITY_STATES = {"absent", "partial", "implemented"}
MATURITY_FORMAT_VERSION = 5


class InventoryError(ValueError):
    """An inventory artifact cannot be parsed safely."""


def unique_pairs(pairs: Sequence[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise InventoryError(f"duplicate key {key!r}")
        result[key] = value
    return result


def load_json(path: Path) -> dict[str, object]:
    try:
        value = json.loads(
            path.read_text(encoding="utf-8"), object_pairs_hook=unique_pairs
        )
    except (OSError, UnicodeError, json.JSONDecodeError, InventoryError) as error:
        raise InventoryError(f"{path}: {error}") from error
    if not isinstance(value, dict):
        raise InventoryError(f"{path}: root must be an object")
    return value


def array(document: Mapping[str, object], key: str, errors: list[str]) -> list[object]:
    value = document.get(key)
    if not isinstance(value, list):
        errors.append(f"{key}: expected array")
        return []
    return value


def objects(
    values: Sequence[object], key: str, errors: list[str]
) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    for index, value in enumerate(values):
        if not isinstance(value, dict):
            errors.append(f"{key}[{index}]: expected object")
        else:
            result.append(value)
    return result


def exact_keys(
    value: object, keys: set[str], label: str, errors: list[str]
) -> TypeGuard[dict[str, object]]:
    if not isinstance(value, dict) or set(value) != keys:
        errors.append(f"{label}: expected exactly {sorted(keys)}")
        return False
    return True


def nonempty(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value.strip())


def one_of(value: object, choices: set[str]) -> bool:
    return isinstance(value, str) and value in choices


def scope_identity(
    value: object, label: str, errors: list[str]
) -> tuple[object, ...] | None:
    keys = {"variant", "parameters"}
    if not exact_keys(value, keys, label, errors):
        return None
    variant = value["variant"]
    parameters = value["parameters"]
    if not nonempty(variant) or not isinstance(parameters, list):
        errors.append(f"{label}: invalid variant or parameters")
        return None
    pairs: list[tuple[str, str]] = []
    for index, parameter in enumerate(parameters):
        parameter_label = f"{label} parameter {index}"
        if not exact_keys(parameter, {"name", "constraint"}, parameter_label, errors):
            continue
        name, constraint = parameter["name"], parameter["constraint"]
        if not nonempty(name) or not nonempty(constraint):
            errors.append(f"{parameter_label}: name and constraint are required")
        else:
            pairs.append((name, constraint))
    if len({name for name, _ in pairs}) != len(pairs) or pairs != sorted(pairs):
        errors.append(f"{label}: parameters must be unique and sorted")
    return (variant, tuple(pairs))


def _validate_implementation(
    record: dict[str, object], label: str, errors: list[str]
) -> set[tuple[object, ...]]:
    implementation = record.get("implementation")
    if not exact_keys(
        implementation, {"state", "implemented_scope", "missing_scope"}, label, errors
    ):
        return set()
    state = implementation["state"]
    implemented = implementation["implemented_scope"]
    missing = implementation["missing_scope"]
    if (
        not one_of(state, MATURITY_STATES)
        or not isinstance(implemented, list)
        or not isinstance(missing, list)
    ):
        errors.append(f"{label}: invalid implementation state or scope lists")
        return set()
    implemented_ids = {scope_identity(scope, label, errors) for scope in implemented}
    missing_ids = {scope_identity(scope, label, errors) for scope in missing}
    implemented_ids = {identity for identity in implemented_ids if identity is not None}
    missing_ids = {identity for identity in missing_ids if identity is not None}
    if len(implemented_ids) != len(implemented) or len(missing_ids) != len(missing):
        errors.append(f"{label}: scope entries must be unique and valid")
    valid_lists = {
        "absent": (not implemented and bool(missing)),
        "partial": (bool(implemented) and bool(missing)),
        "implemented": (bool(implemented) and not missing),
    }
    if not valid_lists.get(state, False) or implemented_ids & missing_ids:
        errors.append(f"{label}: contradictory implementation scope")
    return implemented_ids


def validate_maturity(
    records: Sequence[dict[str, object]],
    operation_ids: Collection[str],
    errors: list[str],
) -> None:
    seen: set[str] = set()
    for record in records:
        operation = record.get("operation")
        label = f"maturity operation {operation}"
        if not exact_keys(record, {"operation", "implementation"}, label, errors):
            continue
        if not nonempty(operation):
            errors.append(f"{label}: operation must be a non-empty string")
            continue
        if operation in seen:
            errors.append(f"{label}: duplicate operation")
        elif operation not in operation_ids:
            errors.append(f"{label}: unknown operation")
        seen.add(operation)
        _validate_implementation(record, label, errors)
