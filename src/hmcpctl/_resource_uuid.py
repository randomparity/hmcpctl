"""Raw HMC resource UUID syntax and comparison, independent of resolution."""

import re
from typing import Annotated

from pydantic import Field, StrictStr

_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
ResourceUUID = Annotated[
    StrictStr, Field(pattern=f"^{_UUID_RE.pattern}$", max_length=36)
]


def is_uuid(value: str) -> bool:
    """True if the entire selector is an HMC resource UUID."""
    return _UUID_RE.fullmatch(value) is not None


def resource_uuid_key(value: object) -> str:
    """Return a validated comparison key. Keep the original value for requests."""
    if not isinstance(value, str) or not is_uuid(value):
        raise ValueError("Expected an HMC resource UUID")
    return value.lower()
