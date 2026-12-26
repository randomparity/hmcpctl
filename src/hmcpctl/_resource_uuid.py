"""Raw HMC resource UUID syntax and comparison, independent of resolution."""

import re
from typing import Annotated

from pydantic import Field, StrictStr

_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
# A uom path of resource types, each with one or more UUIDs, then perhaps a last type.
_UOM_LINK_RE = re.compile(
    r"([^?#]*/rest/api/uom)"
    rf"((?:/[A-Z][A-Za-z0-9]*(?:/{_UUID_RE.pattern})+)+(?:/[A-Z][A-Za-z0-9]*)?)"
    r"((?:[?#].*)?)"
)
# Elements of HMC records whose whole text is the UUID of a resource.
RESOURCE_UUID_FIELDS = frozenset({"AtomID", "PartitionUUID"})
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


def resource_link_key(href: str) -> str:
    """Return a link for comparison only: its resource UUIDs ignore letter case.

    Any link that is not made of resource types and UUIDs is returned unchanged.
    """
    link = _UOM_LINK_RE.fullmatch(href)
    if link is None:
        return href
    return link[1] + _UUID_RE.sub(lambda uuid: uuid[0].lower(), link[2]) + link[3]
