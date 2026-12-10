"""Documented UOM user and remote-access client operations."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from hmcpctl.client.client_contracts import (
    VALID_AUTHENTICATION_FILTERS,
    AuthenticationFilter,
    UsersClient,
    _reject_unknown_uom_type,
    reject_over_long_path_value,
)
from hmcpctl.client.client_parse import parse_hmc_feed

from ..documents.remote_access import merge_remote_access_document
from ..errors import HMCError
from ..xmlutil import leaf_text


def _text(value: object) -> str:
    text = leaf_text(value)
    return text if isinstance(text, str) else ""


class UsersMixin:
    """Operations below a documented UOM ``ManagementConsole`` resource."""

    @staticmethod
    def _entries(xml_text: str, path: str) -> list[dict[str, Any]]:
        return parse_hmc_feed(xml_text, path) if (xml_text or "").strip() else []

    @classmethod
    def _first_entry(cls, xml_text: str, path: str) -> dict[str, Any] | None:
        entries = cls._entries(xml_text, path)
        return entries[0] if entries else None

    @staticmethod
    def _child_path(console_uuid: str, child_type: str) -> str:
        """Build a documented ``ManagementConsole`` child path.

        The type segment is validated here rather than relied on from the
        callers. Every caller passes a literal today, and most are checked only
        because that same literal also reaches ``_uom_headers``; neither
        coupling survives a caller that stops passing one. ADR 0147 carries the
        call-site census, with the date and evidence that make it checkable.
        """
        _reject_unknown_uom_type("child_type", child_type)
        reject_over_long_path_value("console_uuid", console_uuid)
        console_path_id = quote(console_uuid, safe="")
        return f"/rest/api/uom/ManagementConsole/{console_path_id}/{child_type}"

    async def list_hmc_users(
        self: UsersClient,
        console_uuid: str,
        authentication_type: AuthenticationFilter = "all",
    ) -> list[dict[str, Any]]:
        """List documented ``UserProfile`` children of a management console."""
        if authentication_type not in VALID_AUTHENTICATION_FILTERS:
            raise ValueError(
                f"Invalid authentication_type {authentication_type!r}. Must be one of: "
                f"{', '.join(sorted(VALID_AUTHENTICATION_FILTERS))}"
            )
        path = self._child_path(console_uuid, "UserProfile")
        entries = self._entries(await self._get(path, "UserProfile"), path)
        if authentication_type == "all":
            return entries
        # V10R3 prints the type in lower case and with a `ksv` attribute
        # (`<AuthenticationType ksv="V1_17_0">local</AuthenticationType>`).
        return [
            entry
            for entry in entries
            if _text((entry.get("Resource") or {}).get("AuthenticationType")).lower()
            == authentication_type
        ]

    async def get_hmc_user(
        self: UsersClient, console_uuid: str, user_profile_uuid: str
    ) -> dict[str, Any] | None:
        reject_over_long_path_value("user_profile_uuid", user_profile_uuid)
        profile_path_id = quote(user_profile_uuid, safe="")
        path = f"{self._child_path(console_uuid, 'UserProfile')}/{profile_path_id}"
        return self._first_entry(await self._get(path, "UserProfile"), path)

    async def create_hmc_user(
        self: UsersClient, console_uuid: str, user_xml: str
    ) -> dict[str, Any] | None:
        path = self._child_path(console_uuid, "UserProfile")
        return self._first_entry(await self._put(path, user_xml, "UserProfile"), path)

    async def modify_hmc_user(
        self: UsersClient, console_uuid: str, user_profile_uuid: str, user_xml: str
    ) -> dict[str, Any] | None:
        reject_over_long_path_value("user_profile_uuid", user_profile_uuid)
        profile_path_id = quote(user_profile_uuid, safe="")
        path = f"{self._child_path(console_uuid, 'UserProfile')}/{profile_path_id}"
        return self._first_entry(await self._post(path, user_xml, "UserProfile"), path)

    async def delete_hmc_user(
        self: UsersClient, console_uuid: str, user_profile_uuid: str
    ) -> None:
        reject_over_long_path_value("user_profile_uuid", user_profile_uuid)
        profile_path_id = quote(user_profile_uuid, safe="")
        path = f"{self._child_path(console_uuid, 'UserProfile')}/{profile_path_id}"
        await self._delete(path)

    async def list_task_roles(
        self: UsersClient, console_uuid: str
    ) -> list[dict[str, Any]]:
        path = self._child_path(console_uuid, "TaskRole")
        return self._entries(await self._get(path, "TaskRole"), path)

    async def list_resource_roles(
        self: UsersClient, console_uuid: str
    ) -> list[dict[str, Any]]:
        path = self._child_path(console_uuid, "ResourceRole")
        return self._entries(await self._get(path, "ResourceRole"), path)

    async def get_remote_access(
        self: UsersClient, console_uuid: str
    ) -> dict[str, Any] | None:
        reject_over_long_path_value("console_uuid", console_uuid)
        console_path_id = quote(console_uuid, safe="")
        path = f"/rest/api/uom/ManagementConsole/{console_path_id}?group=RemoteAccess"
        return self._first_entry(await self._get(path, "ManagementConsole"), path)

    async def configure_remote_access(
        self: UsersClient,
        console_uuid: str,
        values: dict[str, str | int | bool] | None,
        clear_fields: list[str] | None,
    ) -> dict[str, Any] | None:
        reject_over_long_path_value("console_uuid", console_uuid)
        console_path_id = quote(console_uuid, safe="")
        path = f"/rest/api/uom/ManagementConsole/{console_path_id}?group=RemoteAccess"
        current_xml = await self._get(path, "ManagementConsole")
        if not current_xml.strip():
            raise HMCError(f"GET {path} returned no ManagementConsole document", 200)
        remote_access_xml = merge_remote_access_document(
            current_xml, values, clear_fields
        )
        xml = await self._post(path, remote_access_xml, "ManagementConsole")
        return self._first_entry(xml, path)
