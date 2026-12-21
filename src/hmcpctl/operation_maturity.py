"""Read the generated operation-maturity package resource."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from importlib import resources
from types import MappingProxyType
from typing import Any

_RESOURCE = "_operation_maturity.json"
_MAX_RESOURCE_BYTES = 1_048_576
_FORMAT_VERSION = 2
_RUNTIME_ELIGIBILITY = "existing-runtime-guards"
_OPERATION = re.compile(r"[a-z0-9_]+\.[a-z0-9_]+")
_IMPLEMENTATION_STATES = {"absent", "partial", "implemented"}
_ROOT_KEYS = {"format_version", "runtime_eligibility", "operations"}
_OPERATION_KEYS = {
    "operation",
    "implementation",
    "verification",
    "first",
    "last",
    "release",
}


class OperationMaturityError(ValueError):
    """The packaged operation-maturity projection is invalid."""


@dataclass(frozen=True)
class OperationMaturity:
    implementation: str
    verification: str
    runtime_eligibility: str
    first: tuple[Mapping[str, Any], ...] = ()
    last: tuple[Mapping[str, Any], ...] = ()
    release: Mapping[str, Any] | None = None

    def metadata(self) -> dict[str, Any]:
        return {
            "implementation": self.implementation,
            "verification": self.verification,
            "runtime_eligibility": self.runtime_eligibility,
            "first": _plain(self.first),
            "last": _plain(self.last),
            "release": _plain(self.release),
        }

    @property
    def label(self) -> str:
        if self.verification != "hardware-verified":
            return self.verification
        dates = sorted({str(row["observed_at"]) for row in self.last})
        return f"hardware-verified (last {', '.join(dates)})"


def _unique_pairs(pairs: Sequence[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise OperationMaturityError(f"duplicate key {key!r}")
        result[key] = value
    return result


def _require(condition: object, message: str) -> None:
    if not condition:
        raise OperationMaturityError(message)


def _freeze(value: Any) -> Any:
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_plain(item) for item in value]
    return value


def _history_rows(value: object, operation: str) -> tuple[Mapping[str, Any], ...]:
    _require(isinstance(value, list), "history views must be arrays")
    assert isinstance(value, list)
    for row in value:
        keys = {
            "id",
            "operation",
            "observed_at",
            "tested_commit",
            "scenario",
            "provenance",
        }
        _require(
            isinstance(row, dict) and set(row) == keys,
            "invalid historical observation fields",
        )
        _require(
            row["operation"] == operation, "history operation differs from projection"
        )
        for key, pattern in (
            ("id", r"[0-9a-f]{64}"),
            ("tested_commit", r"[0-9a-f]{40}"),
            ("scenario", r"[a-z0-9][a-z0-9-]*"),
            ("observed_at", r"\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z)?"),
        ):
            _require(
                isinstance(row[key], str) and re.fullmatch(pattern, row[key]),
                f"invalid history {key}",
            )
        try:
            datetime.fromisoformat(row["observed_at"])
        except ValueError as error:
            raise OperationMaturityError("invalid historical calendar date") from error
        provenance = row["provenance"]
        _require(
            isinstance(provenance, dict)
            and set(provenance)
            == {
                "kind",
                "reference",
                "source_sha256",
                "event",
                "limitations",
                "recovery_reference",
            },
            "invalid historical provenance",
        )
        _require(
            isinstance(provenance["kind"], str)
            and provenance["kind"]
            in {"generated-matrix", "legacy-catalog", "legacy-manual"},
            "invalid history evidence class",
        )
        _require(
            isinstance(provenance["source_sha256"], str)
            and re.fullmatch(r"[0-9a-f]{64}", provenance["source_sha256"]),
            "invalid history source digest",
        )
        _require(
            isinstance(provenance["event"], str)
            and re.fullmatch(r"[a-z0-9][a-z0-9-]*", provenance["event"]),
            "invalid source event",
        )
        _require(
            isinstance(provenance["reference"], str)
            and provenance["reference"].startswith(
                "https://github.com/randomparity/hmcpctl/"
            ),
            "invalid history source reference",
        )
        _require(
            isinstance(provenance["limitations"], list)
            and all(
                isinstance(item, str)
                and item
                in {
                    "matrix-unavailable",
                    "manual-observation",
                    "date-only",
                    "st4-manual-recovery-run-specific",
                }
                for item in provenance["limitations"]
            ),
            "invalid historical limitations",
        )
        _require(
            provenance["recovery_reference"] is None
            or isinstance(provenance["recovery_reference"], str)
            and provenance["recovery_reference"].startswith(
                "https://github.com/randomparity/hmcpctl/issues/"
            ),
            "invalid historical recovery reference",
        )
    return tuple(_freeze(row) for row in value)


def _release(value: object) -> Mapping[str, Any] | None:
    if value is None:
        return None
    _require(
        isinstance(value, dict)
        and set(value) == {"tag", "tested_commit", "reference", "matrix_sha256"},
        "invalid release evidence fields",
    )
    assert isinstance(value, dict)
    _require(
        isinstance(value["tag"], str)
        and re.fullmatch(r"v\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?", value["tag"]),
        "invalid release tag",
    )
    _require(
        isinstance(value["tested_commit"], str)
        and re.fullmatch(r"[0-9a-f]{40}", value["tested_commit"]),
        "invalid release tested commit",
    )
    _require(
        isinstance(value["reference"], str)
        and value["reference"].startswith("https://github.com/randomparity/hmcpctl/"),
        "invalid release reference",
    )
    _require(
        isinstance(value["matrix_sha256"], list)
        and value["matrix_sha256"]
        and all(
            isinstance(item, str) and re.fullmatch(r"[0-9a-f]{64}", item)
            for item in value["matrix_sha256"]
        ),
        "invalid release matrix digests",
    )
    return _freeze(value)


def _parse_operation(value: object, policy: str) -> tuple[str, OperationMaturity]:
    _require(
        isinstance(value, dict) and set(value) == _OPERATION_KEYS,
        "invalid projection operation fields",
    )
    assert isinstance(value, dict)
    operation = value["operation"]
    _require(
        isinstance(operation, str) and _OPERATION.fullmatch(operation),
        "invalid operation ID in projection",
    )
    _require(
        isinstance(value["implementation"], str)
        and value["implementation"] in _IMPLEMENTATION_STATES,
        "invalid implementation state",
    )
    first, last = (
        _history_rows(value["first"], operation),
        _history_rows(value["last"], operation),
    )
    release = _release(value["release"])
    if release:
        expected = f"verified-at-{release['tag']}"
    elif last:
        expected = "hardware-verified"
    else:
        expected = "never-on-hardware"
    _require(
        value["verification"] == expected and bool(first) == bool(last),
        "inconsistent hardware verification evidence",
    )
    return operation, OperationMaturity(
        value["implementation"], expected, policy, first, last, release
    )


def _read_projection_document() -> object:
    try:
        content = resources.files("hmcpctl").joinpath(_RESOURCE).read_bytes()
        if len(content) > _MAX_RESOURCE_BYTES:
            raise OperationMaturityError(
                "operation-maturity projection exceeds size limit"
            )
        return json.loads(content.decode("utf-8"), object_pairs_hook=_unique_pairs)
    except OperationMaturityError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise OperationMaturityError(
            f"cannot read packaged operation-maturity projection: {error}"
        ) from error


def _parse_projection(document: object) -> dict[str, OperationMaturity]:
    if not isinstance(document, dict) or set(document) != _ROOT_KEYS:
        raise OperationMaturityError(
            f"projection root must contain exactly {sorted(_ROOT_KEYS)}"
        )
    if (
        type(document["format_version"]) is not int
        or document["format_version"] != _FORMAT_VERSION
    ):
        raise OperationMaturityError(
            f"projection format_version must be integer {_FORMAT_VERSION}"
        )
    policy = document["runtime_eligibility"]
    if policy != _RUNTIME_ELIGIBILITY:
        raise OperationMaturityError(
            f"projection runtime_eligibility must be {_RUNTIME_ELIGIBILITY}"
        )
    records = document["operations"]
    if not isinstance(records, list):
        raise OperationMaturityError("projection operations must be an array")
    result: dict[str, OperationMaturity] = {}
    for record in records:
        operation, projected = _parse_operation(record, policy)
        if operation in result:
            raise OperationMaturityError(f"duplicate projected operation {operation!r}")
        result[operation] = projected
    if list(result) != sorted(result):
        raise OperationMaturityError("projected operations must be sorted")
    return result


def operation_maturity_catalog() -> Mapping[str, OperationMaturity]:
    """Return immutable historical verification, without wall-clock decay."""
    return MappingProxyType(_parse_projection(_read_projection_document()))


def operation_maturity(
    operation: str,
    *,
    load_catalog: Callable[
        [], Mapping[str, OperationMaturity]
    ] = operation_maturity_catalog,
) -> OperationMaturity:
    """Return one operation's maturity, including the sparse default."""
    if not isinstance(operation, str) or _OPERATION.fullmatch(operation) is None:
        raise OperationMaturityError(f"invalid operation ID {operation!r}")
    catalog = load_catalog()
    return catalog.get(
        operation,
        OperationMaturity("unrecorded", "never-on-hardware", _RUNTIME_ELIGIBILITY),
    )


def operation_maturity_meta(operation: str) -> dict[str, Any]:
    """Return independent implementation, history and exact-tag presentation."""
    return operation_maturity(operation).metadata()
