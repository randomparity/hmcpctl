"""Strict version-1 portable LPAR snapshot values and local I/O."""

from __future__ import annotations

import csv
import io
import json
import math
import re
import stat
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal, NoReturn, Self, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from hmcpctl.errors import HMCValidationError

__all__ = [
    "FORMAT",
    "MINIMUM_AFFINITY_POLICY_MEDIA_TYPE",
    "PLACEMENT_MEDIA_TYPE",
    "PROFILE_MEDIA_TYPE",
    "SCORES_MEDIA_TYPE",
    "VERSION",
    "HMCIdentity",
    "LparIdentity",
    "LparSnapshot",
    "MemoryProjection",
    "NativeProfile",
    "NormalizedConfiguration",
    "ObservationEnvelope",
    "ProcessorProjection",
    "SnapshotCapability",
    "SnapshotConfiguration",
    "SnapshotInspection",
    "SnapshotObservations",
    "SnapshotSource",
    "SnapshotValidationError",
    "SystemIdentity",
    "inspect_snapshot",
    "parse_snapshot",
    "read_snapshot",
    "read_snapshot_text",
    "serialize_snapshot",
]

FORMAT = "hmcpctl.lpar-snapshot"
VERSION = 1
MAX_SNAPSHOT_BYTES = 1024 * 1024
MAX_JSON_NESTING = 100
PROFILE_MEDIA_TYPE = "text/vnd.ibm.hmc.lssyscfg-profile;version=1;charset=utf-8"
PLACEMENT_MEDIA_TYPE = "application/vnd.hmcpctl.runtime-placement+json;version=1"
SCORES_MEDIA_TYPE = "application/vnd.hmcpctl.affinity-scores+json;version=1"
MINIMUM_AFFINITY_POLICY_MEDIA_TYPE = (
    "application/vnd.hmcpctl.minimum-affinity-policy+json;version=1"
)
_RFC3339 = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)


class SnapshotValidationError(HMCValidationError):
    """A safe, actionable snapshot validation diagnostic."""

    def __init__(
        self, operation: str, pointer: str, rule: str, correction: str
    ) -> None:
        super().__init__(
            f"{operation} failed at {pointer}: {rule}. Suggested correction: {correction}"
        )
        self.operation = operation
        self.pointer = pointer
        self.rule = rule
        self.correction = correction


class _StrictSnapshotModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class HMCIdentity(_StrictSnapshotModel):
    uuid: str = Field(min_length=1)
    name: str | None
    version: str | None

    @field_validator("uuid")
    @classmethod
    def nonblank_uuid(cls, value: str) -> str:
        return _nonblank(value)

    @field_validator("name", "version")
    @classmethod
    def nonblank_optional(cls, value: str | None) -> str | None:
        return _nonblank(value) if value is not None else None


class SystemIdentity(_StrictSnapshotModel):
    uuid: str = Field(min_length=1)
    name: str | None
    machine_type_model: str = Field(min_length=1)
    serial: str = Field(min_length=1)

    @field_validator("uuid", "machine_type_model", "serial")
    @classmethod
    def nonblank_required(cls, value: str) -> str:
        return _nonblank(value)

    @field_validator("name")
    @classmethod
    def nonblank_name(cls, value: str | None) -> str | None:
        return _nonblank(value) if value is not None else None


class LparIdentity(_StrictSnapshotModel):
    uuid: str = Field(min_length=1)
    name: str = Field(min_length=1)
    partition_id: int = Field(gt=0)

    @field_validator("uuid", "name")
    @classmethod
    def nonblank(cls, value: str) -> str:
        return _nonblank(value)


class SnapshotSource(_StrictSnapshotModel):
    hmc: HMCIdentity
    system: SystemIdentity
    lpar: LparIdentity


class SnapshotCapability(_StrictSnapshotModel):
    name: Literal[
        "affinity-scores",
        "lpar-profile-record",
        "minimum-affinity-policy",
        "runtime-placement",
    ]
    version: Literal[1]
    supported: bool
    collection: Literal["hmc-rest", "hmc-cli", "derived"]
    unavailable_reason: str | None = None

    @field_validator("unavailable_reason")
    @classmethod
    def nonblank_reason(cls, value: str | None) -> str | None:
        return _nonblank(value) if value is not None else None


class NativeProfile(_StrictSnapshotModel):
    media_type: Literal["text/vnd.ibm.hmc.lssyscfg-profile;version=1;charset=utf-8"]
    data: str = Field(min_length=1)


class MemoryProjection(_StrictSnapshotModel):
    minimum: int = Field(gt=0)
    desired: int = Field(gt=0)
    maximum: int = Field(gt=0)

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if not self.minimum <= self.desired <= self.maximum:
            raise ValueError("memory values must satisfy minimum <= desired <= maximum")
        return self


class ProcessorProjection(_StrictSnapshotModel):
    dedicated: bool
    minimum: float = Field(gt=0)
    desired: float = Field(gt=0)
    maximum: float = Field(gt=0)
    virtual_minimum: int = Field(gt=0)
    virtual_desired: int = Field(gt=0)
    virtual_maximum: int = Field(gt=0)
    sharing_mode: Literal[
        "keep_idle_procs",
        "share_idle_procs",
        "share_idle_procs_active",
        "share_idle_procs_always",
        "capped",
        "uncapped",
    ]
    uncapped: bool

    @model_validator(mode="after")
    def consistent(self) -> Self:
        values = (self.minimum, self.desired, self.maximum)
        if not all(math.isfinite(value) for value in values):
            raise ValueError("processor values must be finite")
        if not self.minimum <= self.desired <= self.maximum:
            raise ValueError(
                "processor values must satisfy minimum <= desired <= maximum"
            )
        if not self.virtual_minimum <= self.virtual_desired <= self.virtual_maximum:
            raise ValueError("virtual processor values must be ordered")
        dedicated_modes = {
            "keep_idle_procs",
            "share_idle_procs",
            "share_idle_procs_active",
            "share_idle_procs_always",
        }
        if self.dedicated != (self.sharing_mode in dedicated_modes):
            raise ValueError("dedicated must agree with sharing_mode")
        if self.uncapped != (self.sharing_mode == "uncapped"):
            raise ValueError("uncapped must agree with sharing_mode")
        if self.dedicated and any(not float(value).is_integer() for value in values):
            raise ValueError("dedicated processor values must be integers")
        return self


class NormalizedConfiguration(_StrictSnapshotModel):
    memory_mib: MemoryProjection
    processors: ProcessorProjection


class SnapshotConfiguration(_StrictSnapshotModel):
    profile_name: str = Field(min_length=1)
    native: NativeProfile
    normalized: NormalizedConfiguration

    @field_validator("profile_name")
    @classmethod
    def nonblank_profile(cls, value: str) -> str:
        return _nonblank(value)


class ObservationEnvelope(_StrictSnapshotModel):
    media_type: str = Field(min_length=1)
    data: dict[str, Any]


class SnapshotObservations(_StrictSnapshotModel):
    observed_at: datetime
    runtime_placement: ObservationEnvelope | None = None
    scores: ObservationEnvelope | None = None
    minimum_affinity_policy: ObservationEnvelope | None = None


class LparSnapshot(_StrictSnapshotModel):
    format: Literal["hmcpctl.lpar-snapshot"]
    version: Literal[1]
    captured_at: datetime
    source: SnapshotSource
    capabilities: tuple[SnapshotCapability, ...]
    configuration: SnapshotConfiguration
    observations: SnapshotObservations

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.captured_at.tzinfo is None:
            raise ValueError("captured_at must include an explicit offset")
        if self.observations.observed_at.tzinfo is None:
            raise ValueError("observed_at must include an explicit offset")
        if self.observations.observed_at > self.captured_at:
            raise ValueError("observed_at must not be later than captured_at")
        names = [item.name for item in self.capabilities]
        if names != sorted(names) or len(names) != len(set(names)):
            raise ValueError("capabilities must be unique and sorted by name")
        profile = next(
            (item for item in self.capabilities if item.name == "lpar-profile-record"),
            None,
        )
        if profile is None or not profile.supported or profile.collection != "hmc-cli":
            raise ValueError(
                "lpar-profile-record capability must be supported via hmc-cli"
            )
        self._check_observation(
            "runtime-placement",
            self.observations.runtime_placement,
            PLACEMENT_MEDIA_TYPE,
        )
        self._check_observation(
            "affinity-scores", self.observations.scores, SCORES_MEDIA_TYPE
        )
        self._check_minimum_affinity_policy()
        native = _parse_profile(self.configuration.native.data)
        if native.get("name") != self.configuration.profile_name:
            raise ValueError(
                "native profile name must equal configuration profile_name"
            )
        if native.get("lpar_name") != self.source.lpar.name:
            raise ValueError("native lpar_name must equal source LPAR name")
        expected = _normalized_from_profile(native)
        if expected != self.configuration.normalized:
            raise ValueError("native profile and normalized projection must agree")
        return self

    def _check_minimum_affinity_policy(self) -> None:
        name = "minimum-affinity-policy"
        capability = next(
            (item for item in self.capabilities if item.name == name), None
        )
        observation = self.observations.minimum_affinity_policy
        if capability is None:
            if observation is not None:
                raise ValueError(f"{name} observation requires a capability")
            return
        if capability.collection != "hmc-cli":
            raise ValueError(f"{name} capability must use hmc-cli collection")
        if capability.supported:
            self._check_supported_minimum_affinity_policy(capability, observation)
            return
        if capability.unavailable_reason is None or observation is not None:
            raise ValueError(f"unsupported {name} requires a reason and no observation")

    def _check_supported_minimum_affinity_policy(
        self,
        capability: SnapshotCapability,
        observation: ObservationEnvelope | None,
    ) -> None:
        name = "minimum-affinity-policy"
        if capability.unavailable_reason is not None or observation is None:
            raise ValueError(
                f"supported {name} requires an observation and no unavailable reason"
            )
        if observation.media_type != MINIMUM_AFFINITY_POLICY_MEDIA_TYPE:
            raise ValueError(f"{name} observation media_type is unsupported")
        expected = {"min_affinity_score", "min_affinity_score_action"}
        if set(observation.data) != expected:
            raise ValueError(f"{name} observation fields are invalid")
        score = observation.data["min_affinity_score"]
        action = observation.data["min_affinity_score_action"]
        if (
            isinstance(score, bool)
            or not isinstance(score, int)
            or not 0 <= score <= 100
        ):
            raise ValueError(f"{name} score must be an integer from 0 through 100")
        if action not in {"none", "warn", "fail"}:
            raise ValueError(f"{name} action must be none, warn, or fail")

    def _check_observation(
        self, name: str, value: ObservationEnvelope | None, media_type: str
    ) -> None:
        capability = next(
            (item for item in self.capabilities if item.name == name), None
        )
        if value is not None and (capability is None or not capability.supported):
            raise ValueError(f"{name} observation requires a supported capability")
        if value is not None and value.media_type != media_type:
            raise ValueError(f"{name} observation media_type is unsupported")


class SnapshotInspection(_StrictSnapshotModel):
    format: str | None
    version: int | None
    supported: bool


def _pointer(location: tuple[Any, ...]) -> str:
    if not location:
        return "/"
    return "/" + "/".join(
        str(part).replace("~", "~0").replace("/", "~1") for part in location
    )


def _nonblank(value: str) -> str:
    if not value.strip():
        raise ValueError("identity must not be blank")
    return value


def _error(
    pointer: str, rule: str, correction: str = "correct the snapshot document"
) -> NoReturn:
    raise SnapshotValidationError("snapshot validation", pointer, rule, correction)


def _relabel(error: SnapshotValidationError, operation: str) -> SnapshotValidationError:
    return SnapshotValidationError(
        operation, error.pointer, error.rule, error.correction
    )


def _validate_snapshot_size(text: str) -> None:
    if len(text.encode("utf-8")) > MAX_SNAPSHOT_BYTES:
        _error("/", "document exceeds 1 MiB", "provide a snapshot no larger than 1 MiB")


def _json_float(token: str) -> float:
    result = float(token)
    try:
        exact = Decimal(token)
    except InvalidOperation:
        _error("/", "invalid JSON number")
    if not math.isfinite(result) or (result == 0 and exact != 0):
        _error(
            "/",
            "JSON number is not finitely representable",
            "use a finite representable snapshot number",
        )
    return result


class _DuplicateScanner:
    def __init__(self, text: str):
        self.text = text
        self.decoder = json.JSONDecoder(parse_float=_json_float)

    def scan(self) -> None:
        end = self._value(0, ())
        if self.text[end:].strip():
            return

    def _space(self, index: int) -> int:
        while index < len(self.text) and self.text[index].isspace():
            index += 1
        return index

    def _value(self, index: int, path: tuple[Any, ...], depth: int = 0) -> int:
        index = self._space(index)
        if index >= len(self.text):
            return index
        if self.text[index] == "{":
            if depth >= MAX_JSON_NESTING:
                _error(
                    _pointer(path),
                    f"JSON nesting exceeds {MAX_JSON_NESTING} levels",
                )
            return self._object(index, path)
        if self.text[index] == "[":
            if depth >= MAX_JSON_NESTING:
                _error(
                    _pointer(path),
                    f"JSON nesting exceeds {MAX_JSON_NESTING} levels",
                )
            return self._array(index, path)
        try:
            _, end = self.decoder.raw_decode(self.text, index)
        except json.JSONDecodeError:
            return len(self.text)
        return end

    def _object(self, index: int, path: tuple[Any, ...]) -> int:
        index = self._space(index + 1)
        keys: set[str] = set()
        if index < len(self.text) and self.text[index] == "}":
            return index + 1
        while index < len(self.text):
            _, index = self._object_member(index, path, keys)
            if index < len(self.text) and self.text[index] == "}":
                return index + 1
            if index >= len(self.text) or self.text[index] != ",":
                return len(self.text)
            index = self._space(index + 1)
        return index

    def _object_member(
        self, index: int, path: tuple[Any, ...], keys: set[str]
    ) -> tuple[str, int]:
        try:
            key, end = self.decoder.raw_decode(self.text, index)
        except json.JSONDecodeError:
            return "", len(self.text)
        if not isinstance(key, str):
            return "", len(self.text)
        if key in keys:
            _error(_pointer((*path, key)), "duplicate JSON member")
        keys.add(key)
        index = self._space(end)
        if index >= len(self.text) or self.text[index] != ":":
            return "", len(self.text)
        value = self._value(index + 1, (*path, key), len(path) + 1)
        return key, self._space(value)

    def _array(self, index: int, path: tuple[Any, ...]) -> int:
        index = self._space(index + 1)
        offset = 0
        if index < len(self.text) and self.text[index] == "]":
            return index + 1
        while index < len(self.text):
            index = self._space(self._value(index, (*path, offset), len(path) + 1))
            if index < len(self.text) and self.text[index] == "]":
                return index + 1
            if index >= len(self.text) or self.text[index] != ",":
                return len(self.text)
            index = self._space(index + 1)
            offset += 1
        return index


def _load(text: str) -> Any:
    _validate_snapshot_size(text)
    try:
        _DuplicateScanner(text).scan()
        return json.loads(
            text,
            parse_float=_json_float,
            parse_constant=lambda value: _error(
                "/", f"non-standard JSON constant {value} is not permitted"
            ),
        )
    except SnapshotValidationError:
        raise
    except RecursionError:
        _error(
            "/",
            f"JSON nesting exceeds {MAX_JSON_NESTING} levels",
            "reduce the snapshot document nesting",
        )
    except json.JSONDecodeError as exc:
        _error("/", f"invalid JSON at line {exc.lineno} column {exc.colno}")
    except ValueError as exc:
        if "integer string conversion" in str(exc):
            _error(
                "/",
                "JSON number exceeds the supported size",
                "use a bounded snapshot integer",
            )
        _error("/", "invalid JSON value")


def _parse_profile(record: str) -> dict[str, str]:
    """Parse one ``lssyscfg -r prof`` attribute record into ordered pairs.

    A V10R3 HMC wraps a list-valued pair in double quotes (``"name=v1,v2"``, the
    ADR 0061 rendering) and splits each pair at its first ``=``, so a value may
    itself hold ``=`` (``sriov_eth_logical_ports=config_id=0:...``). V11R2 also
    quotes a list element that holds commas inside the quoted pair, doubling its
    quotes (a ``virtual_fc_adapters`` element carrying two WWPNs). That is CSV
    quoting, so a record is accepted only when it re-renders byte for byte under
    it: a quote anywhere else is refused.
    """
    if len(record.encode("utf-8")) > MAX_SNAPSHOT_BYTES:
        raise ValueError("native profile exceeds the 1 MiB snapshot limit")
    try:
        items = next(csv.reader([record], strict=True), [])
    except csv.Error as exc:
        raise ValueError(
            "native profile contains unsupported quoting or delimiters"
        ) from exc
    if not items:
        raise ValueError("native profile contains an unsupported attribute record")
    values: dict[str, str] = {}
    for item in items:
        key, separator, value = item.partition("=")
        if not separator:
            raise ValueError("native profile contains an unsupported attribute record")
        if not key or not key.replace("_", "a").isalnum() or not key.isascii():
            raise ValueError("native profile contains an invalid attribute name")
        if key in values:
            raise ValueError("native profile contains a duplicate attribute")
        if any(ord(character) < 32 or ord(character) == 127 for character in value):
            raise ValueError("native profile contains a control character")
        values[key] = value
    rendered = io.StringIO()
    csv.writer(rendered, lineterminator="").writerow(items)
    if rendered.getvalue() != record:
        raise ValueError("native profile contains unsupported quoting or delimiters")
    return values


def _processor_values(values: dict[str, str]) -> tuple[str, str, str]:
    """Return the processor figures the profile's ``proc_mode`` selects.

    A dedicated profile has no processing units: the HMC omits
    ``*_proc_units`` from the record, or prints ``null`` under ``-F``, and the
    processor figures are the ``*_procs`` counts.
    """
    names = ("min_proc_units", "desired_proc_units", "max_proc_units")
    if values["proc_mode"] == "ded" and all(
        values.get(name, "null") == "null" for name in names
    ):
        names = ("min_procs", "desired_procs", "max_procs")
    if any(name not in values for name in names):
        raise ValueError("native profile is missing required normalized attributes")
    minimum, desired, maximum = (values[name] for name in names)
    return minimum, desired, maximum


def _normalized_from_profile(values: dict[str, str]) -> NormalizedConfiguration:
    required = (
        "min_mem",
        "desired_mem",
        "max_mem",
        "proc_mode",
        "min_procs",
        "desired_procs",
        "max_procs",
        "sharing_mode",
    )
    missing = [key for key in required if key not in values]
    if missing:
        raise ValueError("native profile is missing required normalized attributes")
    modes = {
        "keep_idle_procs": "keep_idle_procs",
        "share_idle_procs": "share_idle_procs",
        "share_idle_procs_active": "share_idle_procs_active",
        "share_idle_procs_always": "share_idle_procs_always",
        "cap": "capped",
        "uncap": "uncapped",
    }
    mode = modes.get(values["sharing_mode"])
    if values["proc_mode"] not in {"ded", "shared"} or mode is None:
        raise ValueError("native profile contains unsupported processor values")
    minimum, desired, maximum = _processor_values(values)
    try:
        return NormalizedConfiguration(
            memory_mib=MemoryProjection(
                minimum=int(values["min_mem"]),
                desired=int(values["desired_mem"]),
                maximum=int(values["max_mem"]),
            ),
            processors=ProcessorProjection(
                dedicated=values["proc_mode"] == "ded",
                minimum=float(minimum),
                desired=float(desired),
                maximum=float(maximum),
                virtual_minimum=int(values["min_procs"]),
                virtual_desired=int(values["desired_procs"]),
                virtual_maximum=int(values["max_procs"]),
                sharing_mode=cast(
                    Literal[
                        "keep_idle_procs",
                        "share_idle_procs",
                        "share_idle_procs_active",
                        "share_idle_procs_always",
                        "capped",
                        "uncapped",
                    ],
                    mode,
                ),
                uncapped=mode == "uncapped",
            ),
        )
    except (ValueError, ValidationError) as exc:
        raise ValueError("native profile contains invalid normalized values") from exc


def _parse_timestamp(value: Any, pointer: str) -> Any:
    if not isinstance(value, str):
        return value
    if _RFC3339.fullmatch(value) is None:
        _error(pointer, "timestamp must use RFC 3339 syntax")
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        _error(pointer, "timestamp must be valid RFC 3339")


def _prepare_snapshot(value: dict[str, Any]) -> dict[str, Any]:
    prepared = dict(value)
    if "captured_at" in prepared:
        prepared["captured_at"] = _parse_timestamp(
            prepared["captured_at"], "/captured_at"
        )
    capabilities = prepared.get("capabilities")
    if isinstance(capabilities, list):
        prepared["capabilities"] = tuple(capabilities)
    observations = prepared.get("observations")
    if isinstance(observations, dict):
        prepared["observations"] = dict(observations)
        if "observed_at" in observations:
            prepared["observations"]["observed_at"] = _parse_timestamp(
                observations["observed_at"], "/observations/observed_at"
            )
    return prepared


def parse_snapshot(text: str) -> LparSnapshot:
    """Parse and strictly validate one version-1 snapshot JSON document."""
    value = _load(text)
    if not isinstance(value, dict):
        _error("/", "snapshot root must be an object")
    try:
        return LparSnapshot.model_validate(_prepare_snapshot(value))
    except SnapshotValidationError:
        raise
    except ValidationError as exc:
        item = exc.errors(include_input=False)[0]
        message = item["msg"]
        pointer = _pointer(item["loc"])
        if "native profile and normalized projection" in message:
            pointer = "/configuration/normalized"
        _error(pointer, message)
    except ValueError as exc:
        _error("/configuration/normalized", str(exc))


def serialize_snapshot(snapshot: LparSnapshot) -> str:
    """Serialize a validated snapshot as deterministic UTF-8 JSON text."""
    payload = snapshot.model_dump(mode="json", exclude_none=True)
    payload["captured_at"] = _writer_timestamp(snapshot.captured_at)
    payload["observations"]["observed_at"] = _writer_timestamp(
        snapshot.observations.observed_at
    )
    try:
        text = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=False,
            allow_nan=False,
        )
    except ValueError as exc:
        raise SnapshotValidationError(
            "snapshot serialization",
            "/",
            "snapshot contains a non-finite JSON number",
            "correct the snapshot document",
        ) from exc
    try:
        _validate_snapshot_size(text)
    except SnapshotValidationError as exc:
        raise _relabel(exc, "snapshot serialization") from exc
    return text


def _writer_timestamp(value: datetime) -> str:
    return (
        value.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )


def read_snapshot(path: Path) -> LparSnapshot:
    """Read a bounded regular UTF-8 snapshot file and validate it."""
    try:
        return parse_snapshot(read_snapshot_text(path))
    except SnapshotValidationError as exc:
        raise _relabel(exc, "snapshot read") from exc


def read_snapshot_text(path: Path) -> str:
    """Read bounded UTF-8 snapshot text from a non-symlink regular file."""
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            _error("/", "snapshot path must name a regular file")
        if info.st_size > MAX_SNAPSHOT_BYTES:
            _error("/", "document exceeds 1 MiB")
        return path.read_text(encoding="utf-8")
    except SnapshotValidationError as exc:
        raise _relabel(exc, "snapshot read") from exc
    except (OSError, UnicodeError) as exc:
        raise SnapshotValidationError(
            "snapshot read",
            "/",
            f"cannot read UTF-8 snapshot file: {exc}",
            "provide a readable UTF-8 snapshot file",
        ) from exc


def inspect_snapshot(text: str) -> SnapshotInspection:
    """Inspect only the discriminator and version without accepting the document."""
    try:
        value = _load(text)
        if not isinstance(value, dict):
            _error("/", "snapshot root must be an object")
        format_value = value.get("format")
        version_value = value.get("version")
        if format_value is not None and not isinstance(format_value, str):
            _error("/format", "format must be a string")
        if version_value is not None and (
            not isinstance(version_value, int) or isinstance(version_value, bool)
        ):
            _error("/version", "version must be an integer")
        return SnapshotInspection(
            format=format_value,
            version=version_value,
            supported=format_value == FORMAT and version_value == VERSION,
        )
    except SnapshotValidationError as exc:
        raise _relabel(exc, "snapshot inspection") from exc
