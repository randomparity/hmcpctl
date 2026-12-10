"""Presentation-neutral HMC user and remote-access operations."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Annotated, Any

from pydantic import BeforeValidator, Field

from hmcpctl.client.core import HMCClient

from ...documents.access import (
    AUTHENTICATION_TYPES,
    DEFAULT_USER_DESCRIPTION,
    UserProfileFields,
    build_hmc_user_document,
    require_timeout_minutes,
)
from ...errors import HMCError
from ...xmlutil import leaf_text

__all__ = ["CreateUserRequest", "ModifyUserPatch", "create_user", "modify_user"]

#: The tool parameter type. FastMCP validates arguments in lax mode, overriding even a
#: field-level ``strict``, so JSON ``true`` would become 1 without the validator.
TimeoutMinutes = Annotated[int, Field(ge=0), BeforeValidator(require_timeout_minutes)]


@dataclass(frozen=True, slots=True)
class CreateUserRequest:
    """A user ID with the profile fields to create it with.

    The HMC requires a password and an authentication type on create.
    """

    user_id: str
    fields: UserProfileFields

    def __post_init__(self) -> None:
        if self.fields.password is None or self.fields.authentication_type is None:
            raise ValueError(
                "A create needs both a password and an authentication_type"
            )


@dataclass(frozen=True, slots=True)
class ModifyUserPatch(UserProfileFields):
    """User-profile fields to replace; omitted values remain unchanged."""


async def create_user(
    hmc: HMCClient,
    console_uuid: str,
    request: CreateUserRequest,
) -> dict[str, Any] | None:
    """Create an HMC user profile, describing it as the HMC does when unset."""
    fields = request.fields
    if fields.description is None:
        fields = replace(fields, description=DEFAULT_USER_DESCRIPTION)
    document = build_hmc_user_document(fields, user_id=request.user_id)
    return await hmc.create_hmc_user(console_uuid, document)


# The HMC lists the authentication type in lower case; the builder takes the tool's.
_AUTHENTICATION_SPELLING = {kind.lower(): kind for kind in AUTHENTICATION_TYPES}


def _profile_text(
    resource: dict[str, Any], name: str, user_profile_uuid: str, remedy: str
) -> str:
    """Return a profile element a modify must resend, or refuse before any POST."""
    value = leaf_text(resource.get(name))
    if not isinstance(value, str) or not value:
        raise HMCError(
            f"User profile {user_profile_uuid!r} returned no {name}, which the HMC "
            f"requires to modify it; {remedy}"
        )
    return value


async def modify_user(
    hmc: HMCClient,
    console_uuid: str,
    user_profile_uuid: str,
    patch: ModifyUserPatch,
) -> dict[str, Any] | None:
    """Apply the supplied fields to an HMC user profile.

    V10R3 refuses a modify that omits the read-only ``UserID`` or the
    ``AuthenticationType`` with REST0344 (#1381), so both are read from the profile
    and sent unchanged unless the patch replaces the authentication type. It also
    refuses one without ``UserProfilePassword`` (#1409); with no replacement
    password the builder sends that element empty, as the profile GET serves it.
    """
    profile = await hmc.get_hmc_user(console_uuid, user_profile_uuid)
    resource = (profile or {}).get("Resource") or {}
    user_id = _profile_text(
        resource, "UserID", user_profile_uuid, "confirm the UUID with hmc_list_users"
    )
    if patch.authentication_type is None:
        current = _profile_text(
            resource,
            "AuthenticationType",
            user_profile_uuid,
            "passing authentication_type sets how the user authenticates",
        )
        authentication_type = _AUTHENTICATION_SPELLING.get(current.lower())
        if authentication_type is None:
            raise HMCError(
                f"User profile {user_profile_uuid!r} returned AuthenticationType "
                f"{current!r}, which this tool cannot resend (it knows "
                f"{', '.join(sorted(AUTHENTICATION_TYPES))}); passing "
                "authentication_type would change how the user authenticates"
            )
        patch = replace(patch, authentication_type=authentication_type)
    document = build_hmc_user_document(patch, user_id=user_id)
    return await hmc.modify_hmc_user(console_uuid, user_profile_uuid, document)
