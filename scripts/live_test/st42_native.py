"""Native storage client restricted to the released one-disk ST42 scenario."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any

import httpx
from defusedxml import ElementTree as DET
from defusedxml.common import DefusedXmlException

from hmcpctl.client.core import HMCClient, _tls_verification
from hmcpctl.client.volume_group_inventory import parsed_inventory
from hmcpctl.client.volume_group_lifecycle import vios_identity
from hmcpctl.documents.storage import (
    build_volume_group_document,
    device_identity,
    entry_identity,
    named_storage_children,
    volume_group_state,
)
from hmcpctl.errors import HMCError
from hmcpctl.resource_identity import is_uuid
from hmcpctl.xmlutil import leaf_text

from . import st42_connection
from .st42_identity import Group, Release, Target, partition_id


class _ObservedTransport(httpx.AsyncBaseTransport):
    """Borrow the transport chosen by HTTPX; its client still owns its lifetime."""

    def __init__(self, transport, observe):
        self.transport = transport
        self.observe = observe

    async def handle_async_request(self, request):
        self.observe(request)
        return await self.transport.handle_async_request(request)


def _canonical_route(path):
    return "/".join(part.lower() if is_uuid(part) else part for part in path.split("/"))


def _logon_user(body: str | bytes) -> str:
    try:
        users = DET.fromstring(body).findall("{*}UserID")
    except (ValueError, DET.ParseError, DefusedXmlException):
        raise HMCError("ST42 requires a valid native Logon account") from None
    if len(users) != 1 or len(users[0]) or not users[0].text:
        raise HMCError("ST42 requires a single native Logon account")
    return users[0].text


class ReleasedClient(HMCClient):
    def __init__(self, config, release: Release):
        self.authenticated_user: str | None = None
        self._logon_request: tuple[str, httpx.URL] | None = None
        self.authenticated_origin: httpx.URL | None = None
        self.recovery = None
        if isinstance(config, st42_connection.RecoveryConnection):
            self.recovery = config
            config = config.config
        self.release = release
        self.target: Target | None = None
        self.group: Group | None = None
        self.peers: dict[str, tuple[str, int]] = {}
        self.disk_ids: tuple[str, str] | None = None
        self.pending_method: str | None = None
        self.counts = dict.fromkeys(("PUT", "POST", "DELETE"), 0)
        self._permit: tuple[str, str, Callable[[], Awaitable[None]]] | None = None
        self._dispatch: tuple[str, str] | None = None
        self._consumed: set[str] = set()
        self.receipt: dict | None = None
        super().__init__(config)

    def _forget_session(self):
        self.authenticated_user = None
        self.authenticated_origin = None
        self._logon_request = None
        self._session_token = None
        self._http.headers.pop("X-API-Session", None)
        self._http.cookies.clear()

    async def logon(self):
        # Retire an existing session at its own origin before replacing its token.
        await self.logoff()
        return await super().logon()

    async def _logon_once(self, body):
        self._logon_request = None
        try:
            token = await super()._logon_once(body)
            if self._logon_request is None:
                raise HMCError("ST42 lacks evidence of the successful native Logon")
            self.authenticated_user, self.authenticated_origin = self._logon_request
            return token
        finally:
            if self.authenticated_user is None:
                self._forget_session()

    async def logoff(self):
        self.authenticated_user = None
        try:
            await super().logoff()
        finally:
            self._forget_session()

    def _new_http_client(self, port):
        self._logon_origin = httpx.URL(self.config.base_url).copy_with(
            port=port, path="/"
        )
        self.tls = st42_connection.resolved_tls(self.config)
        self.connection_source = st42_connection.native_source(
            self.config, tls=self.tls
        )
        client = super()._new_http_client(port)
        # Observe entry after HTTPX selects a direct or proxy transport. The
        # original client retains its TLS settings, pool and close semantics.
        client._transport_for_url = partial(
            self._select_transport, client._transport_for_url
        )
        return client

    def _http_verification(self):
        if isinstance(self.tls, st42_connection.LinuxSystemTrust):
            return self.tls.context()
        return _tls_verification(self.config.host, self.tls, bind_environment=True)

    def _select_transport(self, select, url):
        return _ObservedTransport(select(url), self._at_transport)

    def _at_transport(self, request):
        method, path = request.method, request.url.path
        if ("X-API-Session" in request.headers or "Cookie" in request.headers) and (
            self.authenticated_origin is None
            or request.url.copy_with(path="/", query=None) != self.authenticated_origin
        ):
            raise HMCError(
                "ST42 session request disagrees with the authenticated origin"
            )
        if method == "PUT" and path == "/rest/api/web/Logon":
            if request.url != self._logon_origin.copy_with(path=path):
                raise HMCError("ST42 native Logon origin changed before authentication")
            user = _logon_user(request.content)
            if self.recovery is not None and (
                user != self.recovery.approved_native_source["user"]
                or not self.recovery.agrees(self.connection_source)
                or st42_connection.native_source(self.config) != self.connection_source
            ):
                raise HMCError("ST42 recovery connection changed before authentication")
            self._logon_request = user, self._logon_origin
        if method == "GET" or (
            path == "/rest/api/web/Logon" and method in {"PUT", "DELETE"}
        ):
            return
        if (
            self._dispatch != (method, _canonical_route(path))
            or request.url.query
            or self.counts.get(method) != 0
        ):
            raise HMCError("ST42 refused a storage request outside the released route")
        if (
            method == "PUT"
            and request.content
            != build_volume_group_document(
                self.release.group, [self.release.disk]
            ).encode()
        ):
            raise HMCError(
                "ST42 final create body differs from the released group and disk"
            )
        self.counts[method] += 1

    def arm_create(self, target, check):
        self.target = target
        self._permit = (
            "PUT",
            f"/rest/api/uom/VirtualIOServer/{target.vios_uuid}/VolumeGroup",
            check,
        )

    def arm_delete(self, check):
        if self.group is None or self.target is None or self.counts["PUT"] != 1:
            raise ValueError(
                "ST42 requires a pinned create receipt before consented deletion"
            )
        self._permit = (
            "DELETE",
            f"/rest/api/uom/VirtualIOServer/{self.target.vios_uuid}/VolumeGroup/{self.group.uuid}",
            check,
        )

    def check_vios(self, row):
        uid, name, _ = vios_identity(row)
        resource = row["Resource"]
        if self.peers:
            expected = self.peers.get(uid)
            if (
                expected is None
                or name != expected[0]
                or (
                    "SystemName" in resource
                    and leaf_text(resource["SystemName"]) != self.release.system
                )
                or (
                    "PartitionID" in resource
                    and partition_id(resource["PartitionID"]) != expected[1]
                )
            ):
                raise HMCError("ST42 native VIOS identity contradicts CLI inventory")
        if self.disk_ids and "PhysicalVolumes" in resource:
            primary, secondary = self.disk_ids
            paths = named_storage_children(
                resource["PhysicalVolumes"], "PhysicalVolume", "VolumeName"
            )
            matching = {
                alias: path
                for alias, path in paths.items()
                if device_identity(path) == primary
            }
            if name == self.release.vios and matching.keys() != {self.release.disk}:
                raise HMCError(
                    "ST42 released local disk alias and primary identity disagree"
                )
            for path in matching.values():
                if (
                    "VolumeUniqueID" in path
                    and leaf_text(path["VolumeUniqueID"]) != secondary
                ):
                    raise HMCError(
                        "ST42 same native device advertises conflicting volume identifiers"
                    )
        return uid

    async def list_vios(self, system_uuid):
        """Use the reconciled scoped collection for the product create selector."""
        return await self._guarded_peers(system_uuid)

    async def _guarded_peers(self, system_uuid):
        rows = await super()._guarded_peers(system_uuid)
        observed = {self.check_vios(row) for row in rows}
        if (
            len(observed) != len(rows)
            or any(vios_identity(row)[2] != system_uuid.casefold() for row in rows)
            or (self.peers and observed != self.peers.keys())
        ):
            raise HMCError("ST42 native scoped VIOS set differs from CLI inventory")
        return rows

    async def _guarded_vios(self, vios_uuid, *, mappings=False):
        row = await super()._guarded_vios(vios_uuid, mappings=mappings)
        self.check_vios(row)
        return row

    async def _guarded_group(self, vios_uuid, vg_uuid):
        row = await super()._guarded_group(vios_uuid, vg_uuid)
        if self.group:
            if (
                self.target is None
                or vios_uuid.lower() != self.target.vios_uuid
                or vg_uuid.lower() != self.group.uuid
            ):
                raise HMCError("ST42 group detail is outside the released scope")
            self.group.verify(row)
        return row

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        if method == "DELETE" and path == "/rest/api/web/Logon":
            if self.authenticated_origin is None:
                raise HMCError(
                    "ST42 cannot retire a session without its authenticated origin"
                )
            destination = self.authenticated_origin.copy_with(path=path)
            return await super()._request(method, str(destination), **kwargs)
        if method == "GET" or (method == "PUT" and path == "/rest/api/web/Logon"):
            return await super()._request(method, path, **kwargs)
        permit, self._permit = self._permit, None
        route = _canonical_route(path)
        if permit is None or permit[:2] != (method, route) or method in self._consumed:
            raise HMCError("ST42 native write was stopped at the released boundary")
        self._consumed.add(method)
        if method == "PUT" and kwargs.get("content") != build_volume_group_document(
            self.release.group, [self.release.disk]
        ):
            raise HMCError("ST42 create body differs from the released group and disk")
        await permit[2]()
        self._dispatch = (method, route)
        try:
            response = await super()._request(method, path, **kwargs)
        finally:
            self._dispatch = None
        self.pending_method = None
        if method == "PUT" and response.is_success:
            self.receipt = _receipt(response)
        return response


def _receipt(response):
    if (
        not response.content
        or "link" in response.headers
        or "content-range" in response.headers
    ):
        raise HMCError("ST42 create reply lacks a single complete group")
    try:
        root = DET.fromstring(response.content)
    except (DET.ParseError, DefusedXmlException, LookupError) as exc:
        raise HMCError("ST42 create reply is unreadable") from exc
    atom = "{http://www.w3.org/2005/Atom}"
    collection = root.tag == atom + "feed"
    url = str(response.request.url)
    if not collection:
        uid = (root.findtext(atom + "id") or "").strip().removeprefix("urn:uuid:")
        if root.tag != atom + "entry" or not is_uuid(uid):
            raise HMCError("ST42 create reply lacks an identified Atom entry")
        url += "/" + uid
    rows = parsed_inventory(response.content, url, "VolumeGroup", collection=collection)
    if len(rows) != 1:
        raise HMCError("ST42 create reply must contain exactly one group")
    return rows[0][1]


def pin_receipt(native, baseline, projected):
    entry = native.receipt
    if entry is None:
        raise HMCError("ST42 has no confirmed native create receipt")
    uid = entry_identity(entry, "VolumeGroup")
    if uid in baseline.groups.values():
        raise HMCError("ST42 create receipt identifies a pre-existing volume group")
    state = volume_group_state(entry, uid, "ST42 create receipt")
    release = native.release
    group = Group(
        release.group, uid, release.disk, baseline.native_ids, state.group_identifiers
    )
    group.verify(entry)
    if not isinstance(projected, dict):
        raise HMCError("ST42 create projection lacks an identified volume group")
    group.verify(projected)
    native.group = group
    return group
