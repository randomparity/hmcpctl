"""Volume-group and vSCSI operations for the composed HMC client."""

from __future__ import annotations

import codecs

# ElementTree is retained for element construction, traversal, typing, and
# serialization only. Every inbound HMC response is parsed with defusedxml.
import xml.etree.ElementTree as ET  # nosec B405
from collections.abc import Awaitable, Callable, Generator, Mapping
from contextlib import contextmanager
from copy import copy, deepcopy
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, TypeVar, cast
from urllib.parse import urlparse

import httpx
from defusedxml import ElementTree as DET
from defusedxml.common import DefusedXmlException

from hmcpctl.client.client_parse import parse_hmc_feed
from hmcpctl.client.discovery import _one as _optional_field
from hmcpctl.client.discovery import _scalar as _optional_scalar
from hmcpctl.documents.storage import (
    _TARGET_DEVICE_ELEMENTS,
    MAPPING_NAME_FIELDS,
    STORAGE_KINDS,
    StorageKind,
    VolumeGroupState,
    build_virtual_disk_element,
    build_volume_group_document,
    build_vscsi_mapping_document,
    refuse_system_group,
    require_empty_group,
    storage_items,
    storage_mapping_id,
    storage_quantity,
    volume_group_state,
)
from hmcpctl.xmlutil import element_to_dict, localname, require_element_content

from .._resource_uuid import is_uuid, resource_uuid_key
from ..errors import HMCError, HMCTLSFingerprintError
from . import volume_group_lifecycle
from .client_contracts import StorageClient, _reject_non_uuid_path_argument
from .volume_group_inventory import (
    _ATOM,
    _UOM,
    _check_links,
    _entry_key,
    _one,
    _parent_link,
    _path,
    _scalar,
    parsed_inventory,
    read_inventory,
)
from .volume_group_lifecycle import VolumeGroupPreparationError

if TYPE_CHECKING:
    from .core import HMCClient

_DispatchResult = TypeVar("_DispatchResult")

# HMC UOM namespace — used in read-modify-write VolumeGroup operations.
_UOM_NS = "http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/"
_ATOM_NS = "http://www.w3.org/2005/Atom"
_MEDIA_UOM = "application/vnd.ibm.powervm.uom+xml"


def _acknowledgement_encoding(response: httpx.Response) -> str | None:
    """Use the XML BOM before the HTTP charset, per RFC 7303 section 3.2."""
    body = response.content
    if body.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return "utf-32"
    if body.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return "utf-16"
    if body.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    return response.charset_encoding


def _vios_entry_key(
    root: ET.Element, vios_elem: ET.Element, response: httpx.Response
) -> str | None:
    """Read the optional ID only from the Atom entry containing this VIOS."""
    entries = list(root.iter(_ATOM + "entry"))
    if root is vios_elem and not entries:
        return None
    entry = _one(root, _ATOM + "entry") if root.tag == _ATOM + "feed" else root
    if entries != [entry] or list(_one(entry, _ATOM + "content")) != [vios_elem]:
        raise ValueError("unverified VirtualIOServer envelope")
    request = str(response.request.url)
    path = _path(response.request.url.path)
    if root is not entry:
        _check_links(root, {path}, request)
    # VIOS entries can repeat the UUID in the last segment of their SELF link.
    identity = path.rsplit("/", 1)[-1]
    _check_links(entry, {path, f"{path}/{identity}"}, request)
    ids = _children_named(entry, "id")
    if len(ids) > 1:
        raise ValueError("ambiguous VirtualIOServer entry identity")
    return _entry_key(entry) if ids else None


def _find_vios_element(
    response: httpx.Response, vios_uuid: str, path: str
) -> ET.Element:
    """Return the one VIOS resource and reject ambiguous or mismatched documents."""
    try:
        root = DET.fromstring(response.text)
    except (DET.ParseError, DefusedXmlException) as exc:
        raise HMCError(
            f"GET {path} response is not valid XML", 200, response.text
        ) from exc
    tag = f"{{{_UOM_NS}}}VirtualIOServer"
    resources = ([root] if root.tag == tag else []) + root.findall(f".//{tag}")
    if len(resources) != 1:
        raise HMCError(
            f"VirtualIOServer GET response contained {len(resources)} VIOS resources; "
            "expected exactly one",
            200,
            ET.tostring(root, encoding="unicode")[:500],
        )
    vios_elem = resources[0]
    # A live VIOS document carries no <UUID> child; its identity is
    # Metadata/Atom/AtomID, with PartitionUUID alongside carrying the same value (#979).
    # Fixtures that invent a <UUID> element describe no observed HMC response.
    try:
        atom = _one(_one(vios_elem, _UOM + "Metadata"), _UOM + "Atom")
        keys = {resource_uuid_key(_scalar(atom, _UOM + "AtomID"))}
        partitions = _children_named(vios_elem, "PartitionUUID")
        if len(partitions) > 1:
            raise ValueError("ambiguous VirtualIOServer identity")
        if partitions:
            keys.add(resource_uuid_key(_scalar(vios_elem, _UOM + "PartitionUUID")))
        entry_key = _vios_entry_key(root, vios_elem, response)
        if entry_key is not None:
            keys.add(entry_key)
        if keys != {resource_uuid_key(vios_uuid)}:
            raise ValueError("conflicting VirtualIOServer identities")
    except ValueError as exc:
        raise HMCError(
            f"VirtualIOServer response identity does not match {vios_uuid!r}",
            200,
            ET.tostring(vios_elem, encoding="unicode")[:500],
        ) from exc
    return vios_elem


def _whole_gib(size_mib: int) -> int:
    """Convert a MiB size to the whole GiB that RepositorySize and media Size take.

    The HMC reads both fields as GiB. A size that is not a whole number of GiB
    is refused rather than sent as a fraction whose precision the HMC has not
    been observed to accept.
    """
    if size_mib <= 0 or size_mib % 1024:
        raise ValueError(
            f"size_mib must be a positive multiple of 1024 (whole GiB); got {size_mib}"
        )
    return size_mib // 1024


def _same_gib(stored: str | None, size_gib: int) -> bool:
    """Whether an HMC GiB text such as "7" or "7.0" equals ``size_gib``."""
    try:
        return stored is not None and Decimal(stored) == size_gib
    except InvalidOperation:
        return False


def lpar_uuid_from_href(href: object) -> str | None:
    """Return the LPAR UUID ending an HMC ``.../LogicalPartition/<uuid>`` link, or None.

    The HMC links a mapping's client LPAR absolutely and system-scoped
    (``https://<hmc>/rest/api/uom/ManagedSystem/<sys>/LogicalPartition/<uuid>``), so
    only the final path segment after the marker identifies the partition (ADR 0168).
    """
    if not isinstance(href, str):
        return None
    _, marker, tail = urlparse(href).path.rpartition("/LogicalPartition/")
    return tail if marker and tail and "/" not in tail else None


def _system_uuid_from_vios(vios_elem: ET.Element) -> str | None:
    """The managed-system UUID from a fetched VIOS's own ``AssociatedManagedSystem`` link.

    Mirrors :func:`lpar_uuid_from_href`'s parsing rule (ADR 0168) for the sibling
    segment a mapping create's ``AssociatedLogicalPartition`` href must also carry
    (ADR 0179): only the final path segment identifies the system.
    """
    links = _children_named(vios_elem, "AssociatedManagedSystem")
    if len(links) != 1 or links[0].tag != _UOM + "AssociatedManagedSystem":
        return None
    href = links[0].get("href")
    if not isinstance(href, str):
        return None
    _, marker, tail = urlparse(href).path.rpartition("/ManagedSystem/")
    return tail if marker and tail and "/" not in tail else None


def mapping_lpar_uuid(mapping: Mapping[str, Any]) -> str | None:
    """Return the client-LPAR UUID a parsed VirtualSCSIMapping links to, or None."""
    partition = mapping.get("AssociatedLogicalPartition")
    return lpar_uuid_from_href(
        partition.get("href") if isinstance(partition, Mapping) else None
    )


def _mapping_targets_lpar(mapping: Mapping[str, Any], lpar_uuid: str) -> bool:
    # The HMC links LPARs by upper-case UUID; a selector may use either case.
    linked = mapping_lpar_uuid(mapping)
    return (
        linked is not None
        and is_uuid(linked)
        and is_uuid(lpar_uuid)
        and resource_uuid_key(linked) == resource_uuid_key(lpar_uuid)
    )


def _children_named(parent: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in parent if localname(child.tag) == name]


def _required_etag(etag: str | None) -> str:
    """Require the GET's ETag; its presence does not guarantee HMC enforcement."""
    if not etag:
        raise HMCError(
            "VolumeGroup GET returned no ETag; refusing a whole-group write "
            "without the expected ETag header. Retry, and report the HMC version "
            "if it persists."
        )
    return etag


def _virtual_disks(vg_elem: ET.Element) -> ET.Element:
    """The group's VirtualDisks collection, appended (last in the XSD) when absent."""
    found = _children_named(vg_elem, "VirtualDisks")
    if found:
        return found[0]
    disks = ET.SubElement(
        vg_elem,
        f"{{{_UOM_NS}}}VirtualDisks",
        attrib={"kb": "CUD", "kxe": "false", "schemaVersion": "V1_0"},
    )
    ET.SubElement(ET.SubElement(disks, f"{{{_UOM_NS}}}Metadata"), f"{{{_UOM_NS}}}Atom")
    return disks


@contextmanager
def _before_volume_group_post() -> Generator[None, None, None]:
    try:
        yield
    except HMCTLSFingerprintError:
        raise
    except HMCError as exc:
        raise VolumeGroupPreparationError(exc) from exc


def _checked_membership_document(
    element: ET.Element, vg_uuid: str, expected: VolumeGroupState | None
) -> VolumeGroupState:
    entry = {"Resource": element_to_dict(element)}
    state = volume_group_state(entry, vg_uuid, "VolumeGroup membership update")
    if expected is None:
        return state
    volume_group_lifecycle.group_system([entry], expected.verified_system)
    if state != expected:
        raise ValueError(
            "VolumeGroup changed since its safety checks; refusing the membership update."
        )
    return state


def _physical_volume_collection(vg_elem: ET.Element) -> ET.Element:
    found = _children_named(vg_elem, "PhysicalVolumes")
    if len(found) != 1:
        raise HMCError(
            f"VolumeGroup has {len(found)} PhysicalVolumes collections; expected one. "
            "Nothing was written.",
            409,
        )
    return found[0]


def _members_named(collection: ET.Element, name: str) -> list[ET.Element]:
    return [
        volume
        for volume in _children_named(collection, "PhysicalVolume")
        if any(
            (child.text or "").strip() == name
            for child in _children_named(volume, "VolumeName")
        )
    ]


def _disks_named(disks: ET.Element, disk_name: str) -> list[ET.Element]:
    return [
        disk
        for disk in _children_named(disks, "VirtualDisk")
        if any(name.text == disk_name for name in _children_named(disk, "DiskName"))
    ]


#: Reads the physical-partition size, in MiB, of the named volume group.
PartitionSize = Callable[[str], Awaitable[int]]
#: Finds the size node one growth changes and the logical-volume name it belongs to.
_SizeLocator = Callable[[ET.Element], tuple[ET.Element, str]]
_MAX_GROWTH_GIB = 1_048_576
#: Group fields a growth changes besides its target (observed on V10R3, ADR 0399).
_GROWTH_FREE_FIELDS = frozenset({"FreeSpace", "AvailableSize"})


@dataclass(frozen=True)
class SizeGrowth:
    """One grown volume: its name, the size read before the write, and the target."""

    name: str
    previous_gib: Decimal
    size_gib: int


def _require_growth_target(size_gib: object) -> int:
    if type(size_gib) is not int or not 1 <= size_gib <= _MAX_GROWTH_GIB:
        raise ValueError(
            f"size_gib must be a whole number of GiB from 1 to {_MAX_GROWTH_GIB}; "
            f"got {size_gib!r}"
        )
    return size_gib


def _single_child(parent: ET.Element, name: str, owner: str) -> ET.Element:
    found = _children_named(parent, name)
    if len(found) != 1:
        raise HMCError(
            f"{owner} has {len(found)} {name} values; expected one. Nothing was written.",
            409,
        )
    return found[0]


def _require_collections(vg_elem: ET.Element) -> None:
    """Refuse a document without its volume or disk collection.

    A whole-group write drops what it omits. Other lost contents, such as rows or
    ``MediaRepositories``, are not detected (#2489).
    """
    for name in ("PhysicalVolumes", "VirtualDisks"):
        _single_child(vg_elem, name, "VolumeGroup")


def _disk_size_node(disk_name: str) -> _SizeLocator:
    def locate(vg_elem: ET.Element) -> tuple[ET.Element, str]:
        matches = [
            disk
            for disks in _children_named(vg_elem, "VirtualDisks")
            for disk in _disks_named(disks, disk_name)
        ]
        if len(matches) != 1:
            raise HMCError(
                f"Refusing to extend virtual disk {disk_name!r}: the volume group holds "
                f"{len(matches)} virtual disks with that name; expected exactly one. "
                "Nothing was written.",
                409 if matches else 404,
            )
        owner = f"Virtual disk {disk_name!r}"
        return _single_child(matches[0], "DiskCapacity", owner), disk_name

    return locate


def _repository_size_node(vg_elem: ET.Element) -> tuple[ET.Element, str]:
    repositories = [
        repository
        for collection in _children_named(vg_elem, "MediaRepositories")
        for repository in _children_named(collection, "VirtualMediaRepository")
    ]
    if len(repositories) != 1:
        raise HMCError(
            f"Refusing to resize the media repository: the volume group holds "
            f"{len(repositories)} repositories; expected exactly one. Nothing was written.",
            409 if repositories else 404,
        )
    owner = "The media repository"
    name = (_single_child(repositories[0], "RepositoryName", owner).text or "").strip()
    return _single_child(repositories[0], "RepositorySize", owner), name


def _growth_size(node: ET.Element, operation: str) -> Decimal:
    text = (node.text or "").strip()
    try:
        size = storage_quantity({"size": text}, "size", operation)
    except HMCError:
        size = None
    if size is None:
        raise HMCError(
            f"{operation}: the current size {text!r} is not a plain decimal number of "
            "GiB; refusing to guess. Nothing was written.",
            409,
        )
    return size


def _refuse_growth(name: str, current: Decimal, size_gib: int, free: Decimal) -> None:
    if size_gib <= current:
        raise HMCError(
            f"Refusing to resize {name!r} to {size_gib} GiB: it is {current} GiB and this "
            "operation is growth only. Nothing was written.",
            409,
        )
    if size_gib - current > free:
        raise HMCError(
            f"Refusing to grow {name!r} by {size_gib - current} GiB: the volume group has "
            f"{free} GiB free. Nothing was written.",
            409,
        )


def _refuse_unaligned(name: str, size_gib: int, partition_mib: int) -> None:
    if type(partition_mib) is not int or partition_mib <= 0:
        raise HMCError(
            f"Refusing to grow {name!r}: the partition size read is {partition_mib!r}, "
            "not a positive number of MiB. Nothing was written.",
            409,
        )
    if size_gib * 1024 % partition_mib:
        raise HMCError(
            f"Refusing to grow {name!r} to {size_gib} GiB: the target is not a whole "
            f"number of the volume group's {partition_mib} MiB physical partitions, so the "
            "VIOS would round it. Nothing was written.",
            409,
        )


def _growth_comparable(
    vg_elem: ET.Element, locate: _SizeLocator
) -> set[tuple[str, str]]:
    """Each group child, canonicalized, with the target size and free space masked."""
    document = deepcopy(vg_elem)
    locate(document)[0].text = None
    return {
        (localname(child.tag), ET.canonicalize(ET.tostring(child), strip_text=True))
        for child in document
        if localname(child.tag) not in _GROWTH_FREE_FIELDS
    }


def _maybe_applied(
    operation: str, detail: str, cause: HMCError | None = None
) -> HMCError:
    return HMCError(
        f"{operation} may have been applied: {detail}. Nothing was retried. The write "
        "may still be in progress: do not re-run until a size read taken after the "
        "VIOS finishes shows the result; a re-run with the same target refuses once "
        "it has taken effect.",
        cause.status_code if cause else None,
        cause.body if cause else None,
    )


async def _verify_growth(
    client: StorageClient,
    vios_uuid: str,
    vg_uuid: str,
    size_gib: int,
    *,
    operation: str,
    locate: _SizeLocator,
    before: set[tuple[str, str]],
) -> None:
    """Read the group back: the target took, and nothing else but free space moved."""
    try:
        _, after, _ = await client._get_vg_raw_xml(
            vios_uuid, vg_uuid, require_complete=True
        )
        size = _growth_size(locate(after)[0], operation)
    except HMCError as exc:
        raise _maybe_applied(
            operation, f"the POST was accepted but the readback failed: {exc}", exc
        ) from exc
    if size != size_gib:
        raise _maybe_applied(
            operation,
            f"the POST was accepted but the readback reads {size} GiB, not {size_gib}",
        )
    changed = sorted({name for name, _ in before ^ _growth_comparable(after, locate)})
    if changed:
        raise _maybe_applied(
            operation,
            "the POST was accepted but the readback also changed " + ", ".join(changed),
        )


async def _grow_group_size(
    client: StorageClient,
    vios_uuid: str,
    vg_uuid: str,
    size_gib: int,
    *,
    operation: str,
    locate: _SizeLocator,
    partition_size: PartitionSize,
) -> SizeGrowth:
    """Grow one size node by a whole-group read-modify-write (ADR 0399).

    Refuses, before any write, a target that is not larger, does not fit the free
    space, or is not a whole number of physical partitions. A refused POST (4xx)
    applied nothing; any other failure after sending it may have grown the volume,
    so it is reported as such and never retried (#779).
    """
    _require_growth_target(size_gib)
    with _before_volume_group_post():
        etag, vg_elem, _ = await client._get_vg_raw_xml(
            vios_uuid, vg_uuid, require_complete=True
        )
        etag = _required_etag(etag)
        state = volume_group_state(
            {"Resource": element_to_dict(vg_elem)}, vg_uuid, operation
        )
        refuse_system_group(state)
        node, name = locate(vg_elem)
        current = _growth_size(node, operation)
        _refuse_growth(name, current, size_gib, state.free)
        _refuse_unaligned(name, size_gib, await partition_size(state.name))
    before = _growth_comparable(vg_elem, locate)
    node.text = str(size_gib)
    try:
        await client._post_vg_xml(
            vios_uuid, vg_uuid, vg_elem, operation=operation, etag=etag, reconcile=False
        )
    except HMCTLSFingerprintError:
        raise
    except HMCError as exc:
        if exc.status_code is not None and 400 <= exc.status_code <= 499:
            raise
        raise _maybe_applied(operation, f"the POST failed: {exc}", exc) from exc
    await _verify_growth(
        client,
        vios_uuid,
        vg_uuid,
        size_gib,
        operation=operation,
        locate=locate,
        before=before,
    )
    return SizeGrowth(name, current, size_gib)


def _append_mapping(
    operation: str, document_factory: Callable[[str], str]
) -> Callable[[ET.Element, str | None], None]:
    """A mutate callback that appends one parsed ``VirtualSCSIMapping`` (create).

    ``document_factory`` builds the mapping document from the managed-system UUID
    observed on the fetched VIOS (ADR 0179); it runs only once that UUID is known,
    which is why the document is built here rather than before the RMW GET. A VIOS
    response carrying no ``AssociatedManagedSystem`` link fails the create closed,
    before any POST.
    """

    def _mutate(mappings: ET.Element, system_uuid: str | None) -> None:
        if system_uuid is None or not is_uuid(system_uuid):
            raise HMCError(
                f"{operation}: VIOS has no usable AssociatedManagedSystem link; refusing "
                "to build a mapping's client-LPAR href without a managed-system UUID"
            )
        mappings.append(
            DET.fromstring(document_factory(system_uuid)).find(
                f".//{{{_UOM_NS}}}VirtualSCSIMapping"
            )
        )

    return _mutate


# A mapping create names no adapter, so the HMC pairs or creates one itself. In the
# #1085 window a create refused with 500 REST0269 still left a VIOS server adapter
# with no target device. A partition-scoped list-mappings does not show it and an
# unscoped one shows it with no identity (#1250), and the optical listing, which keeps
# only optical-backed mappings, never shows it; this read-only listing does (#1237).
_ADAPTER_SIDE_EFFECT = (
    "A failed mapping create can leave a VIOS virtual SCSI server adapter with no "
    "target device. A partition-scoped list-mappings does not show it, an unscoped one "
    "shows it with no identity, and hmc_list_optical_mappings never shows it. List the "
    "VIOS server adapters with "
    "`lshwres -r virtualio --rsubtype scsi -m <managed-system> --level lpar "
    "--filter lpar_names=<vios-name> -F slot_num,remote_lpar_name,remote_slot_num` "
    "and compare them with the mappings."
)


async def _rmw_vios_mapping(
    client: StorageClient,
    operation: str,
    path: str,
    uuid_path_arguments: Mapping[str, str],
    mutate: Callable[[ET.Element, str | None], None],
    note: str | Callable[[HMCError], str] = "",
) -> str:
    """Read-modify-write the VIOS ``ViosSCSIMapping`` group under If-Match (ADR 0169).

    Fetches the grouped document, refuses before any POST when the GET has no
    ``ETag`` or no ``VirtualSCSIMappings`` collection, hands ``mutate`` the fetched
    collection (and the VIOS's own managed-system UUID, ADR 0179) to change in place
    (append a new mapping for a create, remove one for a detach), then posts the
    whole VIOS element back under the GET's ``ETag`` so the write never replaces
    mappings ``mutate`` did not touch. A 412 means the VIOS changed since the GET;
    nothing is written, and it is reported as a concurrent change rather than
    retried.
    """
    vios_uuid = uuid_path_arguments["vios_uuid"]
    got = await client._request_with_uuid_path_arguments(
        "GET",
        path,
        uuid_path_arguments=uuid_path_arguments,
        headers={"Accept": f"{_MEDIA_UOM}; type=VirtualIOServer"},
    )
    if got.status_code != 200:
        raise HMCError(f"GET {path} failed", got.status_code, got.text)
    etag = got.headers.get("ETag")
    if not etag:
        raise HMCError(
            f"GET {path} returned no ETag; refusing {operation} without If-Match",
            200,
            got.text[:500],
        )
    ET.register_namespace("", _UOM_NS)
    ET.register_namespace("atom", _ATOM_NS)
    vios_elem = _find_vios_element(got, vios_uuid, path)
    mappings = vios_elem.find(f"{{{_UOM_NS}}}VirtualSCSIMappings")
    if mappings is None:
        raise HMCError(
            f"GET {path} returned no VirtualSCSIMappings; refusing {operation} "
            "because the post could replace the VIOS mapping set. If the VIOS has "
            "no mappings yet, create the first one on the VIOS (mkvdev) or in the "
            "HMC GUI, then retry",
            200,
            got.text[:500],
        )
    mutate(mappings, _system_uuid_from_vios(vios_elem))

    result = await _post_mappings(
        client, operation, path, vios_uuid, vios_elem, etag, note
    )
    return result.text


async def _post_mappings(
    client: StorageClient,
    operation: str,
    path: str,
    vios_uuid: str,
    vios_elem: ET.Element,
    etag: str,
    note: str | Callable[[HMCError], str] = "",
) -> httpx.Response:
    uuid_path_arguments = {"vios_uuid": vios_uuid}

    async def dispatch() -> httpx.Response:
        response = await client._request_with_uuid_path_arguments(
            "POST",
            path,
            uuid_path_arguments=uuid_path_arguments,
            content=ET.tostring(vios_elem, encoding="unicode"),
            headers={
                "Accept": "*/*",
                "Content-Type": f"{_MEDIA_UOM}; type=VirtualIOServer",
                "If-Match": etag,
            },
        )
        if response.status_code == 412:
            raise HMCError(
                f"{operation}: VIOS {vios_uuid} mappings changed since they were "
                "read; nothing was written, re-run to retry",
                412,
                response.text,
            )
        if response.status_code not in (200, 201, 202):
            raise HMCError(f"POST {path} failed", response.status_code, response.text)
        return response

    async def readback() -> None:
        response = await client._request_with_uuid_path_arguments(
            "GET",
            path,
            uuid_path_arguments=uuid_path_arguments,
            headers=client._uom_headers("VirtualIOServer"),
        )
        if response.status_code != 200:
            raise HMCError(f"GET {path} failed", response.status_code, response.text)
        _find_vios_element(response, vios_uuid, path)

    return await client._reconcile_storage_mutation(operation, readback, dispatch, note)


def _detach_mapping(
    vios_uuid: str, mapping_id: str, lpar_uuid: str
) -> Callable[[ET.Element, str | None], None]:
    not_found = f"Storage mapping {mapping_id!r} not found on VIOS {vios_uuid!r}"

    def _detach_one(mappings: ET.Element, _system_uuid: str | None) -> None:
        # A detach never builds a client-LPAR href, so it has no use for the
        # managed-system UUID _rmw_vios_mapping passes every mutate callback
        # (ADR 0179); a VIOS with no AssociatedManagedSystem link still detaches.
        matches = [
            (mapping, parsed)
            for mapping in mappings.findall(f"{{{_UOM_NS}}}VirtualSCSIMapping")
            if isinstance(parsed := element_to_dict(mapping), dict)
            and storage_mapping_id(parsed) == mapping_id
        ]
        if not matches:
            raise HMCError(not_found)
        if len(matches) > 1:
            raise HMCError(
                f"VirtualSCSIMapping {mapping_id!r} is duplicated; "
                "refusing an ambiguous detach"
            )
        target, parsed = matches[0]
        if not _mapping_targets_lpar(parsed, lpar_uuid):
            raise HMCError(
                f"Storage mapping {mapping_id!r} does not belong to LPAR {lpar_uuid!r}; "
                "refusing to detach a mapping that was not authorized"
            )
        mappings.remove(target)

    return _detach_one


async def _post_group(
    client: StorageClient,
    vios_uuid: str,
    vg_uuid: str,
    vg_elem: ET.Element,
    operation: str,
    etag: str | None,
    reconcile: bool = True,
) -> tuple[str, httpx.Response]:
    MEDIA_UOM = "application/vnd.ibm.powervm.uom+xml"
    path = f"/rest/api/uom/VirtualIOServer/{vios_uuid}/VolumeGroup/{vg_uuid}"
    headers = {
        "Accept": "*/*",
        "Content-Type": f"{MEDIA_UOM}; type=VolumeGroup",
    }
    if etag:
        headers["If-Match"] = etag
    # An Atom wrapper owns the group's outer tail. The standalone body ends at its root.
    document = copy(vg_elem)
    document.tail = None
    # XML parsers normalize literal CR and CRLF. Preserve the admitted text on the wire.
    body = ET.tostring(document, encoding="unicode", xml_declaration=False).replace(
        "\r", "&#13;"
    )

    async def dispatch() -> httpx.Response:
        resp = await client._request_with_uuid_path_arguments(
            "POST",
            path,
            uuid_path_arguments={"vios_uuid": vios_uuid, "vg_uuid": vg_uuid},
            content=body,
            headers=headers,
        )
        if resp.status_code == 412:
            raise HMCError(
                f"POST {path} refused: the volume group changed since it was read "
                "(If-Match mismatch). Nothing was written; re-run the operation.",
                412,
                resp.text,
            )
        if resp.status_code not in (200, 201, 202):
            raise HMCError(f"POST {path} failed", resp.status_code, resp.text)
        return resp

    if reconcile:
        resp = await client._reconcile_storage_mutation(
            operation,
            lambda: client._get(
                path,
                "VolumeGroup",
                include_schema_version=False,
                uuid_path_arguments={"vios_uuid": vios_uuid, "vg_uuid": vg_uuid},
            ),
            dispatch,
        )
    else:
        resp = await dispatch()
    return path, resp


def _insert_disk(vg_elem: ET.Element, disk_name: str, element: ET.Element) -> None:
    disks = _virtual_disks(vg_elem)
    if _disks_named(disks, disk_name):
        raise HMCError(
            f"Virtual disk {disk_name!r} already exists in the volume group; "
            "create does not replace it.",
            409,
        )
    metadata = _children_named(disks, "Metadata")
    disks.insert(list(disks).index(metadata[0]) + 1 if metadata else 0, element)


def _mapping_document(response: httpx.Response, vios: str) -> ET.Element:
    from hmcpctl.client.inventory import _entries, _payload, _placement, _root

    path = _path(response.request.url.path)
    payload = _payload(response, path)
    if not payload:
        raise ValueError("Missing VIOS response")
    root = _root(payload)
    if any(
        link.get("rel", "").casefold() in {"next", "prev", "previous"}
        for link in root.iter(_ATOM + "link")
    ):
        raise ValueError("Incomplete VIOS inventory")
    node = root
    if root.tag != _UOM + "VirtualIOServer":
        [(_, node)] = _entries(
            root, "VirtualIOServer", str(response.request.url), path, False
        )
    _placement(root, "VirtualIOServer", [node])
    keys = {_vios_entry_key(root, node, response)}
    for field in ("Metadata/Atom/AtomID", "PartitionUUID"):
        identity = _optional_scalar(node, _UOM_NS, field)
        if identity is not None:
            keys.add(resource_uuid_key(identity))
    if keys - {None, resource_uuid_key(vios)}:
        raise ValueError("Conflicting VIOS identities")
    return node


def _mapping_name(node: ET.Element, field: str) -> str:
    if (
        any(localname(key) == field for key in node.attrib)
        or node.find(_UOM + "href") is not None
    ):
        raise ValueError("Ambiguous backing fields")
    name = _scalar(node, _UOM + field)
    if not name.isprintable() or name != node.findtext(_UOM + field):
        raise ValueError("Unreadable backing name")
    return name


def _backing_target(row: ET.Element, claimed: str | None) -> str:
    """Return the compatible target kind. Only optical drives may be unloaded."""
    storage = _optional_field(row, _UOM_NS, "Storage")
    if storage is None:
        if claimed is not None:
            raise ValueError("Missing claimed backing")
        return _TARGET_DEVICE_ELEMENTS["VirtualOpticalMedia"]
    [backing] = storage
    kind = localname(backing.tag)
    if kind == "LogicalUnit":
        field, target = "UnitName", "SharedStoragePoolLogicalUnitVirtualTargetDevice"
    elif kind in MAPPING_NAME_FIELDS:
        field, target = MAPPING_NAME_FIELDS[kind], _TARGET_DEVICE_ELEMENTS[kind]
    else:
        raise ValueError("Unsupported backing")
    name = _mapping_name(backing, field)
    if claimed is not None and claimed != name:
        raise ValueError("Conflicting backing names")
    if kind == "VirtualDisk":
        path = urlparse(backing.get("href", "")).path.rstrip("/")
        _, marker, linked = path.rpartition("/VirtualDisk/")
        if marker and linked != name:
            raise ValueError("Conflicting mapped disk link")
    return target


def _device_field(node: ET.Element, field: str) -> None:
    name = _optional_field(node, _UOM_NS, field)
    if name is not None and (
        len(name) or any(localname(k) == "text" for k in name.attrib)
    ):
        raise ValueError("Invalid device name")


def _server_backing_name(row: ET.Element) -> str | None:
    """Check fields that flatten into identity and return any server backing claim."""
    client = _optional_field(row, _UOM_NS, "ClientAdapter")
    if client is not None:
        require_element_content(client)
    adapter = _optional_field(row, _UOM_NS, "ServerAdapter")
    targets = _optional_field(row, _UOM_NS, "TargetDevice")
    link = _optional_field(row, _UOM_NS, "AssociatedLogicalPartition")
    if link is not None:
        require_element_content(link)
        if len(link) or not link.get("href", "").strip():
            raise ValueError("Unreadable client link")
        lpar_uuid_from_href(link.get("href"))
    if targets is not None:
        require_element_content(targets)
        for target in targets:
            _device_field(target, "TargetName")
    if adapter is not None:
        _device_field(adapter, "AdapterName")
        if _optional_field(adapter, _UOM_NS, "BackingDeviceName") is not None:
            return _mapping_name(adapter, "BackingDeviceName")
    return None


def _mapping_row(row: ET.Element) -> dict[str, Any]:
    fields = (
        "ServerAdapter",
        "ClientAdapter",
        "TargetDevice",
        "Storage",
        "AssociatedLogicalPartition",
    )
    if not any(row.find(_UOM + field) is not None for field in fields):
        raise ValueError("Empty mapping")
    target = _backing_target(row, _server_backing_name(row))
    mapping = cast("dict[str, Any]", element_to_dict(row))
    if (
        storage_mapping_id(mapping)
        and row.find(f"{_UOM}TargetDevice/{_UOM}{target}") is None
    ):
        raise ValueError("Conflicting or missing backing for target")
    return mapping


def _mapping_rows(response: httpx.Response, vios: str) -> list[dict[str, Any]]:
    """Check raw evidence before filtering while allowing ADR 0168 null identities."""
    from hmcpctl.client.inventory import _INVALID, _children, _placed
    from hmcpctl.client.mapping_inventory import _collection_rows
    from hmcpctl.xmlutil import _IGNORED_ATTRS

    try:
        node = _mapping_document(response, vios)
        collection = _one(node, _UOM + "VirtualSCSIMappings")
        require_element_content(collection)
        for child in collection.iter():
            if not child.tag.startswith(_UOM):
                raise ValueError("Unexpected mapping namespace")
            if len(child):
                require_element_content(child)
            # General inventory accepts HMC bookkeeping beyond optical ownership proof.
            for key in child.attrib.keys() & _IGNORED_ATTRS:
                del child.attrib[key]
        _placed(collection, "Resource", [])
        rows = _collection_rows(node)
        storage = _children(rows, "Storage")
        for kind in (*MAPPING_NAME_FIELDS, "LogicalUnit"):
            _placed(collection, kind, _children(storage, kind))
        return [_mapping_row(row) for row in rows]
    except _INVALID as error:
        raise HMCError(
            "Invalid storage mappings. Refresh the VIOS inventory."
        ) from error


class StorageMixin:
    # Virtual storage (children of VirtualIOServer)
    def get_lpar_link(self: StorageClient, system_uuid: str, lpar_uuid: str) -> str:
        """System-scoped href for an LPAR (used when building mappings, ADR 0179)."""
        _reject_non_uuid_path_argument("system_uuid", system_uuid)
        _reject_non_uuid_path_argument("lpar_uuid", lpar_uuid)
        return (
            f"{self._rest_base_url}/rest/api/uom/ManagedSystem/{system_uuid}"
            f"/LogicalPartition/{lpar_uuid}"
        )

    async def _reconcile_storage_mutation(
        self: StorageClient,
        operation: str,
        snapshot: Callable[[], Awaitable[object]],
        dispatch: Callable[[], Awaitable[_DispatchResult]],
        note: str | Callable[[HMCError], str] = "",
    ) -> _DispatchResult:
        """Read state around a failed storage mutation without retrying it.

        *note* adds what the caller knows the failed write may have left that the
        snapshot cannot show; a callable note receives the failed write's error.
        """
        try:
            return await dispatch()
        except HMCError as exc:
            if exc.status_code is None or not 500 <= exc.status_code <= 599:
                raise
            try:
                await snapshot()
            except HMCTLSFingerprintError:
                raise
            except HMCError as readback_error:
                observation = f"readback failed: {readback_error}"
            else:
                observation = "readback completed"
            detail = note if isinstance(note, str) else note(exc)
            raise HMCError(
                f"{operation} may have a possible side effect. Do not retry until state "
                f"is verified; {observation}" + (f". {detail}" if detail else ""),
                exc.status_code,
                exc.body,
            ) from exc

    async def list_volume_groups(
        self: StorageClient, vios_uuid: str
    ) -> list[dict[str, Any]]:
        """List Volume Groups on a VIOS (free space, PVs, virtual disks).

        The VolumeGroup endpoint returns HTTP 204 when X-HMC-Schema-Version is
        present, so we deliberately omit the schema-version header here.
        """
        path = f"/rest/api/uom/VirtualIOServer/{vios_uuid}/VolumeGroup"
        from hmcpctl.client.inventory import groups

        response = await self._request_with_uuid_path_arguments(
            "GET",
            path,
            uuid_path_arguments={"vios_uuid": vios_uuid},
            headers=self._uom_headers("VolumeGroup", include_schema_version=False),
        )
        return groups(response)

    async def get_volume_group(
        self: StorageClient, vios_uuid: str, vg_uuid: str
    ) -> dict[str, Any] | None:
        path = f"/rest/api/uom/VirtualIOServer/{vios_uuid}/VolumeGroup/{vg_uuid}"
        xml = await self._get(
            path,
            "VolumeGroup",
            include_schema_version=False,
            uuid_path_arguments={"vios_uuid": vios_uuid, "vg_uuid": vg_uuid},
        )
        if not xml:
            return None
        entries = parse_hmc_feed(xml, path)
        return entries[0] if entries else None

    async def create_volume_group(
        self: HMCClient,
        vios_uuid: str,
        name: str,
        physical_volumes: list[str],
    ) -> dict[str, Any] | None:
        """Create a Volume Group on a VIOS from free physical volumes (e.g. ['hdisk10']).

        Before the PUT, refuses a disk the VIOS does not list or report available,
        that a volume group holds, or that backs a virtual SCSI mapping on this VIOS
        (ADR 0405). Peer VIOSes are not read.
        """

        system = await volume_group_lifecycle.check_create_disks(
            self, vios_uuid, physical_volumes
        )

        async def readback() -> None:
            groups = await self.list_volume_groups(vios_uuid)
            volume_group_lifecycle.group_system(groups, system)

        xml = build_volume_group_document(name, physical_volumes)
        path = f"/rest/api/uom/VirtualIOServer/{vios_uuid}/VolumeGroup"
        resp = await self._reconcile_storage_mutation(
            "create_volume_group",
            readback,
            lambda: self._put(
                path,
                xml,
                resource_type="VolumeGroup",
                include_schema_version=False,
                uuid_path_arguments={"vios_uuid": vios_uuid},
            ),
        )
        entries = parse_hmc_feed(resp, path) if resp else []
        groups = [row for row in entries if row["ResourceType"] == "VolumeGroup"]
        try:
            volume_group_lifecycle.group_system(groups, system)
            owner = _path(path.removesuffix("/VolumeGroup"))
            for group in groups:
                resource = group["Resource"]
                if not isinstance(resource, Mapping):
                    continue
                for tag in ("AssociatedManagedSystem", "AssociatedVirtualIOServer"):
                    if tag not in resource:
                        continue
                    linked = _parent_link(
                        resource[tag], tag, self._rest_base_url + path
                    )
                    if tag == "AssociatedVirtualIOServer" and linked != owner:
                        raise ValueError(f"Conflicting {tag} parent")
        except (HMCError, ValueError) as exc:
            raise HMCError(
                f"create_volume_group may have been applied: {exc} "
                "Do not retry until the volume group is verified."
            ) from exc
        return entries[0] if entries else None

    async def create_virtual_disk(
        self: StorageClient,
        vios_uuid: str,
        vg_uuid: str,
        disk_name: str,
        capacity_mib: int,
    ) -> dict[str, Any] | None:
        """Create a Virtual Disk (logical volume) in a Volume Group.

        Read-modify-write (#936): GET the whole VolumeGroup, insert the new
        VirtualDisk after the VirtualDisks Metadata, and POST the whole element
        back with If-Match set to the GET's ETag. Existing disks and physical
        volumes from that GET are carried through. Refuses, without writing, a GET
        with no ETag and a name the group already holds.

        The HMC may ignore If-Match (observed on V10R3 M1060, ADR 0328), so this
        whole-group write can silently lose a concurrent change. Callers must
        serialize writers to the same VolumeGroup.

        Returns:
            The first parsed updated VolumeGroup response entry, including its
            VirtualDisks collection, or None when the successful response has no
            body or entries. None leaves creation unconfirmed; inspect the volume
            group's disks before retrying.
        """

        _reject_non_uuid_path_argument("vios_uuid", vios_uuid)
        _reject_non_uuid_path_argument("vg_uuid", vg_uuid)
        element = DET.fromstring(build_virtual_disk_element(disk_name, capacity_mib))
        etag, vg_elem, _raw = await self._get_vg_raw_xml(vios_uuid, vg_uuid)
        etag = _required_etag(etag)
        _insert_disk(vg_elem, disk_name, element)
        return await self._post_vg_xml(
            vios_uuid, vg_uuid, vg_elem, operation="create_virtual_disk", etag=etag
        )

    async def delete_virtual_disk(
        self: StorageClient,
        vios_uuid: str,
        vg_uuid: str,
        disk_name: str,
        *,
        require_complete: bool = False,
    ) -> dict[str, Any] | None:
        """Delete a Virtual Disk (logical volume) from a Volume Group.

        Read-modify-write (#936): GET the whole VolumeGroup, remove the one
        VirtualDisk whose DiskName matches, and POST the whole element back with
        If-Match set to the GET's ETag. Refuses, without writing, a GET with no
        ETag and zero or several matching disks. ``require_complete`` also refuses a
        reply marked partial in its HTTP headers, one for another group and one without
        the volume collection. Other lost contents are not detected (#2489).

        The HMC may ignore If-Match (observed on V10R3 M1060, ADR 0328), so this
        whole-group write can silently lose a concurrent change. Callers must
        serialize writers to the same VolumeGroup.
        """

        etag, vg_elem, _raw = await self._get_vg_raw_xml(
            vios_uuid, vg_uuid, require_complete=require_complete
        )
        etag = _required_etag(etag)
        if require_complete:
            _require_collections(vg_elem)
        collections = _children_named(vg_elem, "VirtualDisks")
        matches = _disks_named(collections[0], disk_name) if collections else []
        if len(matches) != 1:
            raise HMCError(
                f"Refusing to delete virtual disk {disk_name!r}: the volume group holds "
                f"{len(matches)} virtual disks with that name; expected exactly one.",
                409 if matches else 404,
            )
        collections[0].remove(matches[0])
        return await self._post_vg_xml(
            vios_uuid, vg_uuid, vg_elem, operation="delete_virtual_disk", etag=etag
        )

    async def extend_virtual_disk(
        self: StorageClient,
        vios_uuid: str,
        vg_uuid: str,
        disk_name: str,
        size_gib: int,
        *,
        partition_size: PartitionSize,
    ) -> SizeGrowth:
        """Grow a virtual disk to ``size_gib`` whole GiB (ADR 0399).

        Changes only the disk's ``DiskCapacity`` in a whole-group read-modify-write
        and verifies it by reading the group back. ``partition_size`` reads the
        group's physical-partition size in MiB by the group's name. Growth is
        permanent; a client partition must rescan to see it.
        """
        return await _grow_group_size(
            self,
            vios_uuid,
            vg_uuid,
            size_gib,
            operation="extend_virtual_disk",
            locate=_disk_size_node(disk_name),
            partition_size=partition_size,
        )

    async def resize_media_repository(
        self: StorageClient,
        vios_uuid: str,
        vg_uuid: str,
        size_gib: int,
        *,
        partition_size: PartitionSize,
    ) -> SizeGrowth:
        """Grow the group's media repository to ``size_gib`` whole GiB (ADR 0399).

        Changes only ``RepositorySize`` in a whole-group read-modify-write and
        verifies it by reading the group back; the repository's media must read back
        unchanged. ``partition_size`` reads the group's physical-partition size in MiB
        by the group's name. Growth is permanent.
        """
        return await _grow_group_size(
            self,
            vios_uuid,
            vg_uuid,
            size_gib,
            operation="resize_media_repository",
            locate=_repository_size_node,
            partition_size=partition_size,
        )

    async def _guarded_groups(self: HMCClient, vios_uuid: str) -> list[dict[str, Any]]:
        _reject_non_uuid_path_argument("vios_uuid", vios_uuid)
        path = f"/rest/api/uom/VirtualIOServer/{vios_uuid}/VolumeGroup"
        return await read_inventory(
            self, path, "VolumeGroup", {"vios_uuid": vios_uuid}, collection=True
        )

    async def _guarded_group(
        self: HMCClient, vios_uuid: str, vg_uuid: str
    ) -> dict[str, Any]:
        _reject_non_uuid_path_argument("vios_uuid", vios_uuid)
        _reject_non_uuid_path_argument("vg_uuid", vg_uuid)
        path = f"/rest/api/uom/VirtualIOServer/{vios_uuid}/VolumeGroup/{vg_uuid}"
        rows = await read_inventory(
            self, path, "VolumeGroup", {"vios_uuid": vios_uuid, "vg_uuid": vg_uuid}
        )
        return rows[0]

    async def _guarded_vios(
        self: HMCClient, vios_uuid: str, *, mappings: bool = False
    ) -> dict[str, Any]:
        _reject_non_uuid_path_argument("vios_uuid", vios_uuid)
        path = f"/rest/api/uom/VirtualIOServer/{vios_uuid}"
        if mappings:
            path += "?group=ViosSCSIMapping"
        rows = await read_inventory(
            self, path, "VirtualIOServer", {"vios_uuid": vios_uuid}
        )
        if volume_group_lifecycle.vios_identity(rows[0])[0] != resource_uuid_key(
            vios_uuid
        ):
            raise HMCError("VIOS inventory identity differs from the selected VIOS")
        return rows[0]

    async def _guarded_peers(self: HMCClient, system_uuid: str) -> list[dict[str, Any]]:
        _reject_non_uuid_path_argument("system_uuid", system_uuid)
        path = f"/rest/api/uom/ManagedSystem/{system_uuid}/VirtualIOServer"
        return await read_inventory(
            self, path, "VirtualIOServer", {"system_uuid": system_uuid}, collection=True
        )

    async def _guarded_mapping_view(
        self: HMCClient, vios_uuid: str, expected: tuple[str, str, str] | None = None
    ) -> dict[str, Any]:
        entry = await self._guarded_vios(vios_uuid, mappings=True)
        if (
            expected is not None
            and volume_group_lifecycle.vios_identity(entry) != expected
        ):
            raise HMCError(
                "grouped VIOS name or managed system conflicts with the authorized target"
            )
        collection = entry["Resource"].get("VirtualSCSIMappings")
        if not isinstance(collection, dict) and collection != "":
            raise HMCError("VIOS mapping collection missing or malformed")
        rows = storage_items(collection, "VirtualSCSIMapping")
        if any(not isinstance(row, dict) for row in rows):
            raise HMCError("VIOS mapping collection has an unreadable entry")
        return entry

    async def extend_volume_group(
        self: HMCClient, vios_uuid: str, vg_uuid: str, physical_volumes: list[str]
    ) -> dict[str, Any] | None:
        """Perform the guarded extend and verify its outcome (ADR 0379)."""
        _reject_non_uuid_path_argument("vios_uuid", vios_uuid)
        _reject_non_uuid_path_argument("vg_uuid", vg_uuid)
        return await volume_group_lifecycle.extend_volume_group(
            self, vios_uuid, vg_uuid, physical_volumes
        )

    async def reduce_volume_group(
        self: HMCClient, vios_uuid: str, vg_uuid: str, physical_volume: str
    ) -> dict[str, Any] | None:
        """Perform the guarded reduce and verify its outcome (ADR 0379)."""
        _reject_non_uuid_path_argument("vios_uuid", vios_uuid)
        _reject_non_uuid_path_argument("vg_uuid", vg_uuid)
        return await volume_group_lifecycle.reduce_volume_group(
            self, vios_uuid, vg_uuid, physical_volume
        )

    async def delete_volume_group(
        self: HMCClient,
        vios_uuid: str,
        vg_uuid: str,
        *,
        acknowledge_data_loss: bool = False,
    ) -> dict[str, Any] | None:
        """Perform the guarded delete and verify its outcome (ADR 0379)."""
        _reject_non_uuid_path_argument("vios_uuid", vios_uuid)
        _reject_non_uuid_path_argument("vg_uuid", vg_uuid)
        return await volume_group_lifecycle.delete_volume_group(
            self, vios_uuid, vg_uuid, acknowledge_data_loss=acknowledge_data_loss
        )

    async def _extend_volume_group(
        self: StorageClient,
        vios_uuid: str,
        vg_uuid: str,
        physical_volumes: list[str],
        *,
        expected: VolumeGroupState | None = None,
    ) -> dict[str, Any] | None:
        """Add physical volumes to a Volume Group (ADR 0379).

        Read-modify-write: GET the whole group, append one ``PhysicalVolume`` per
        name, and POST it back with If-Match set to the GET's ETag. Refuses, without
        writing, an empty or duplicated name list, a name the group already holds,
        and a GET with no ETag. The HMC may ignore If-Match (ADR 0328), so callers
        must serialize writers to the same VolumeGroup.
        """
        if not physical_volumes or len(set(physical_volumes)) != len(physical_volumes):
            raise HMCError(
                "extend_volume_group needs one or more distinct physical volume names",
                409,
            )
        with _before_volume_group_post():
            etag, vg_elem, _ = await self._get_vg_raw_xml(
                vios_uuid, vg_uuid, require_complete=True
            )
            etag = _required_etag(etag)
            collection = _physical_volume_collection(vg_elem)
            state = _checked_membership_document(vg_elem, vg_uuid, expected)
            refuse_system_group(state)
            for name in physical_volumes:
                if _members_named(collection, name):
                    raise HMCError(
                        f"Physical volume {name!r} is already a member of the volume group; "
                        "nothing was written.",
                        409,
                    )
            for name in physical_volumes:
                volume = ET.SubElement(
                    collection,
                    f"{{{_UOM_NS}}}PhysicalVolume",
                    {"schemaVersion": "V1_0"},
                )
                metadata = ET.SubElement(volume, f"{{{_UOM_NS}}}Metadata")
                ET.SubElement(metadata, f"{{{_UOM_NS}}}Atom")
                ET.SubElement(
                    volume, f"{{{_UOM_NS}}}VolumeName", {"kb": "CUR", "kxe": "false"}
                ).text = name
        return await self._post_vg_xml(
            vios_uuid,
            vg_uuid,
            vg_elem,
            operation="extend_volume_group",
            etag=etag,
            reconcile=False,
        )

    async def _reduce_volume_group(
        self: StorageClient,
        vios_uuid: str,
        vg_uuid: str,
        physical_volume: str,
        *,
        expected: VolumeGroupState | None = None,
    ) -> dict[str, Any] | None:
        """Remove one physical volume from a Volume Group (ADR 0379).

        Read-modify-write like :meth:`extend_volume_group`. Refuses, without
        writing, a name the group does not hold exactly once, the group's last
        physical volume, and a GET with no ETag.
        """
        with _before_volume_group_post():
            etag, vg_elem, _ = await self._get_vg_raw_xml(
                vios_uuid, vg_uuid, require_complete=True
            )
            etag = _required_etag(etag)
            collection = _physical_volume_collection(vg_elem)
            state = _checked_membership_document(vg_elem, vg_uuid, expected)
            refuse_system_group(state)
            require_empty_group(state, "reduce")
            matches = _members_named(collection, physical_volume)
            if len(matches) != 1:
                raise HMCError(
                    f"Refusing to reduce: the volume group holds {len(matches)} physical "
                    f"volumes named {physical_volume!r}; expected exactly one.",
                    409 if matches else 404,
                )
            if len(_children_named(collection, "PhysicalVolume")) == 1:
                raise HMCError(
                    f"Refusing to reduce: {physical_volume!r} is the last physical volume "
                    "of the volume group; delete the group instead.",
                    409,
                )
            collection.remove(matches[0])
        return await self._post_vg_xml(
            vios_uuid,
            vg_uuid,
            vg_elem,
            operation="reduce_volume_group",
            etag=etag,
            reconcile=False,
        )

    async def _delete_volume_group(
        self: StorageClient, vios_uuid: str, vg_uuid: str
    ) -> None:
        """DELETE a Volume Group by UUID; the caller owns every safety guard."""
        path = f"/rest/api/uom/VirtualIOServer/{vios_uuid}/VolumeGroup/{vg_uuid}"
        await self._delete(
            path, uuid_path_arguments={"vios_uuid": vios_uuid, "vg_uuid": vg_uuid}
        )

    async def map_storage_to_lpar(
        self: StorageClient,
        vios_uuid: str,
        storage_kind: StorageKind,
        storage_name: str,
        lpar_uuid: str,
        target_device: str | None = None,
    ) -> dict[str, Any] | None:
        """Create a VirtualSCSIMapping connecting backing storage to an LPAR.

        storage_kind is "PhysicalVolume" (whole hdisk) or "VirtualDisk" (a
        logical volume created with create_virtual_disk). storage_name is the
        device or disk name. lpar_uuid is the client partition to attach to.
        The HMC creates the client/server adapter pair for the mapping, and the
        VIOS's existing mappings are preserved (ADR 0169). The mapping document is
        built system-scoped from the managed-system UUID observed on the grouped
        VIOS GET this read-modify-write performs (ADR 0179), so lpar_uuid and
        storage_kind are validated here, before that GET.
        """
        _reject_non_uuid_path_argument("lpar_uuid", lpar_uuid)
        if storage_kind not in STORAGE_KINDS:
            raise ValueError(
                f"storage_kind must be PhysicalVolume or VirtualDisk, got {storage_kind!r}"
            )

        def _document(system_uuid: str) -> str:
            lpar_link = self.get_lpar_link(system_uuid, lpar_uuid)
            return build_vscsi_mapping_document(
                storage_kind, storage_name, lpar_link, target_device=target_device
            )

        _reject_non_uuid_path_argument("vios_uuid", vios_uuid)
        path = f"/rest/api/uom/VirtualIOServer/{vios_uuid}?group=ViosSCSIMapping"
        resp = await _rmw_vios_mapping(
            self,
            "map_storage_to_lpar",
            path,
            {"vios_uuid": vios_uuid},
            _append_mapping("map_storage_to_lpar", _document),
            _ADAPTER_SIDE_EFFECT,
        )
        entries = parse_hmc_feed(resp, path) if resp else []
        return entries[0] if entries else None

    # Storage Mapping Inventory and Detach
    async def list_storage_mappings(
        self: StorageClient, vios_uuid: str, lpar_uuid: str | None = None
    ) -> list[dict[str, Any]]:
        """List VirtualSCSIMappings on a VIOS, optionally filtered by LPAR.

        Returns mappings with backing storage details (PhysicalVolume or VirtualDisk)
        and client LPAR information. Use lpar_uuid to scope mappings to a single LPAR.

        Requests the documented ``ViosSCSIMapping`` extended group.
        """
        path = f"/rest/api/uom/VirtualIOServer/{vios_uuid}?group=ViosSCSIMapping"
        response = await self._request_with_uuid_path_arguments(
            "GET",
            path,
            uuid_path_arguments={"vios_uuid": vios_uuid},
            headers=self._uom_headers("VirtualIOServer"),
        )
        mappings = _mapping_rows(response, vios_uuid)
        if lpar_uuid:
            return [row for row in mappings if _mapping_targets_lpar(row, lpar_uuid)]
        return mappings

    async def delete_storage_mapping(
        self: StorageClient, vios_uuid: str, mapping_id: str, lpar_uuid: str
    ) -> None:
        """Detach one mapping by read-modify-write of the VIOS ``ViosSCSIMapping`` group.

        ``mapping_id`` is the ``<server adapter>/<target device>`` identity from
        :func:`storage_mapping_id`. Exactly one mapping in the fetched grouped
        document must carry it, and its client-LPAR link must name ``lpar_uuid``,
        the partition the caller authorized; otherwise nothing is posted (ADR 0168).
        The read-modify-write itself follows the same grouped GET / If-Match POST
        sequence as a create (ADR 0169): a missing ``ETag`` refuses before any POST,
        and a 412 is reported as a concurrent change.
        """
        if not mapping_id:
            raise ValueError("Storage mapping ID must not be empty")
        ET.register_namespace("", _UOM_NS)
        ET.register_namespace("atom", _ATOM_NS)
        _detach_one = _detach_mapping(vios_uuid, mapping_id, lpar_uuid)
        _reject_non_uuid_path_argument("vios_uuid", vios_uuid)
        path = f"/rest/api/uom/VirtualIOServer/{vios_uuid}?group=ViosSCSIMapping"
        await _rmw_vios_mapping(
            self, "delete_storage_mapping", path, {"vios_uuid": vios_uuid}, _detach_one
        )

    # Virtual media repository (VolumeGroup read-modify-write operations)

    async def _get_vg_raw_xml(
        self: StorageClient,
        vios_uuid: str,
        vg_uuid: str,
        *,
        require_complete: bool = False,
    ) -> tuple[str | None, ET.Element, bytes]:
        """GET the VolumeGroup and return (ETag, VolumeGroup element, raw document).

        Parses the Atom feed to extract the single VolumeGroup element.
        The returned ET.Element is a copy with namespace prefixes re-registered
        so subsequent serialisation round-trips cleanly.
        """
        path = f"/rest/api/uom/VirtualIOServer/{vios_uuid}/VolumeGroup/{vg_uuid}"
        resp = await self._request_with_uuid_path_arguments(
            "GET",
            path,
            uuid_path_arguments={"vios_uuid": vios_uuid, "vg_uuid": vg_uuid},
            headers=self._uom_headers("VolumeGroup", include_schema_version=False),
        )
        if resp.status_code not in (200, 204):
            raise HMCError(f"GET {path} failed", resp.status_code, resp.text)
        raw = resp.content if resp.status_code == 200 else b""
        if not raw:
            raise HMCError(f"GET {path} returned empty body", 200, "")

        # The HMC rejects auto-generated ns0/ns1 prefixes despite equivalent URIs.
        ET.register_namespace("", _UOM_NS)
        ET.register_namespace("atom", _ATOM_NS)

        if require_complete:
            if "link" in resp.headers or "content-range" in resp.headers:
                raise HMCError(f"GET {path} returned incomplete VolumeGroup inventory")
            ((node, _),) = parsed_inventory(raw, str(resp.request.url), "VolumeGroup")
            return resp.headers.get("ETag"), node, raw

        try:
            root = DET.fromstring(raw)
        except (DET.ParseError, DefusedXmlException, ValueError, LookupError) as exc:
            raise HMCError(
                f"GET {path} response is not valid XML", 200, resp.text
            ) from exc
        # Firmware returns either an Atom-wrapped or bare VolumeGroup document. Only
        # the root or an Atom content child is the group: each VirtualDisk carries a
        # nested VolumeGroup link element that an unanchored search would select.
        ns = {"atom": _ATOM_NS, "uom": _UOM_NS}
        if localname(root.tag) == "VolumeGroup":
            vg_elem = root
        else:
            vg_elem = root.find(".//atom:content/uom:VolumeGroup", ns)
            if vg_elem is None:
                vg_elem = root.find(".//atom:content/VolumeGroup", ns)
        if vg_elem is None:
            raise HMCError(
                f"GET {path} response contains no VolumeGroup element",
                200,
                resp.text[:500],
            )
        return resp.headers.get("ETag"), vg_elem, raw

    async def _post_vg_xml(
        self: StorageClient,
        vios_uuid: str,
        vg_uuid: str,
        vg_elem: ET.Element,
        *,
        operation: str = "update_virtual_media_repository",
        etag: str | None = None,
        reconcile: bool = True,
    ) -> dict[str, Any] | None:
        """POST the serialised VolumeGroup element and return the parsed response.

        Uses Accept: */* to avoid HTTP 406 content-negotiation failures on V10R3
        firmware, while still declaring the correct Content-Type so the HMC can
        parse the body.

        The HMC accepts the VolumeGroup element directly as the POST body — not
        wrapped in an Atom feed — with Content-Type: type=VolumeGroup.
        """
        path, resp = await _post_group(
            self, vios_uuid, vg_uuid, vg_elem, operation, etag, reconcile
        )
        if not resp.content:
            return None
        entries = parse_hmc_feed(
            resp.content, path, encoding=_acknowledgement_encoding(resp)
        )
        return entries[0] if entries else None

    def _find_or_create_media_repos(self, vg_elem: ET.Element) -> ET.Element:
        """Return the MediaRepositories element from *vg_elem*, creating it if absent."""
        tag = f"{{{_UOM_NS}}}MediaRepositories"
        mr = vg_elem.find(f".//{tag}")
        if mr is None:
            mr = ET.SubElement(vg_elem, tag)
            meta = ET.SubElement(mr, f"{{{_UOM_NS}}}Metadata")
            ET.SubElement(meta, f"{{{_UOM_NS}}}Atom")
        return mr

    def _find_vmlib(self, vg_elem: ET.Element) -> ET.Element | None:
        """Return the VirtualMediaRepository (VMLibrary) element, or None."""
        return vg_elem.find(f".//{{{_UOM_NS}}}VirtualMediaRepository")

    def _build_mr_element(self, size_mib: int) -> ET.Element:
        """Build a MediaRepositories element with a VMLibrary inside.

        The HMC XSD requires schemaVersion on MediaRepositories and its children.
        """
        mr = ET.Element(
            f"{{{_UOM_NS}}}MediaRepositories", attrib={"schemaVersion": "V1_0"}
        )
        meta_mr = ET.SubElement(mr, f"{{{_UOM_NS}}}Metadata")
        ET.SubElement(meta_mr, f"{{{_UOM_NS}}}Atom")
        vmlib = ET.SubElement(
            mr,
            f"{{{_UOM_NS}}}VirtualMediaRepository",
            attrib={"schemaVersion": "V1_0"},
        )
        meta_vmlib = ET.SubElement(vmlib, f"{{{_UOM_NS}}}Metadata")
        ET.SubElement(meta_vmlib, f"{{{_UOM_NS}}}Atom")
        name_el = ET.SubElement(vmlib, f"{{{_UOM_NS}}}RepositoryName")
        name_el.text = "VMLibrary"
        size_el = ET.SubElement(vmlib, f"{{{_UOM_NS}}}RepositorySize")
        size_el.text = str(_whole_gib(size_mib))
        return mr

    def _insert_mr_at_correct_position(
        self, vg_elem: ET.Element, mr_elem: ET.Element
    ) -> None:
        """Insert *mr_elem* into *vg_elem* in the correct schema position.

        The HMC VolumeGroup XSD sequence (confirmed against the live REST GET):
          Metadata, AvailableSize, FreeSpace, GroupCapacity, GroupName,
          GroupSerialID, MaximumLogicalVolumes,
          **MediaRepositories** ← here,
          PhysicalVolumes, UniqueDeviceID, VirtualDisks.

        We insert MediaRepositories immediately before PhysicalVolumes (or,
        if absent, after MaximumLogicalVolumes). If neither anchor is present
        we fall back to appending at the end.
        """
        children = list(vg_elem)
        insert_at = next(
            (
                i
                for i, child in enumerate(children)
                if localname(child.tag) == "PhysicalVolumes"
            ),
            None,
        )
        if insert_at is None:
            insert_at = next(
                (
                    i + 1
                    for i, child in enumerate(children)
                    if localname(child.tag) == "MaximumLogicalVolumes"
                ),
                None,
            )
        if insert_at is not None:
            vg_elem.insert(insert_at, mr_elem)
        else:
            vg_elem.append(mr_elem)

    async def create_media_repository(
        self: StorageClient, vios_uuid: str, vg_uuid: str, size_mib: int
    ) -> dict[str, Any] | None:
        """Create the Virtual Media Repository (VMLibrary) on a Volume Group.

        Uses a read-modify-write pattern: GET the full VolumeGroup XML, inject a
        VirtualMediaRepository node before VirtualDisks (per the HMC XSD sequence),
        then POST the modified XML back with If-Match set to the GET's ETag (ADR 0171).
        This is the only approach that works on HMC V10R3 firmware (minimal-payload
        POSTs return HTTP 406 or 500).

        ``size_mib`` is MiB; the HMC's RepositorySize is GiB, so it is sent as
        ``size_mib / 1024`` and must be a whole number of GiB.

        The HMC may ignore If-Match (observed on V10R3 M1060, ADR 0328), so this
        whole-group write can silently lose a concurrent change. Callers must
        serialize writers to the same VolumeGroup.
        """
        size_gib = _whole_gib(size_mib)
        etag, vg_elem, _raw = await self._get_vg_raw_xml(vios_uuid, vg_uuid)

        existing = self._find_vmlib(vg_elem)
        if existing is not None:
            size = existing.findtext(
                f"{{{_UOM_NS}}}RepositorySize"
            ) or existing.findtext("RepositorySize")
            if _same_gib(size, size_gib):
                return parse_hmc_feed(
                    _raw, "create_media_repository VolumeGroup readback"
                )[0]
            observed = f"{size} GiB" if size else "an unknown size"
            raise HMCError(
                "Virtual media repository already exists with size "
                f"{observed}; requested {size_mib} MiB ({size_gib} GiB). "
                "Create does not replace or resize an existing repository; "
                "use an explicitly destructive repository operation.",
                409,
            )

        mr = self._build_mr_element(size_mib)
        self._insert_mr_at_correct_position(vg_elem, mr)

        return await self._post_vg_xml(
            vios_uuid, vg_uuid, vg_elem, etag=_required_etag(etag)
        )

    async def delete_media_repository(
        self: StorageClient, vios_uuid: str, vg_uuid: str
    ) -> dict[str, Any] | None:
        """Delete the Virtual Media Repository (VMLibrary) from a Volume Group.

        Uses a read-modify-write pattern: GET the full VolumeGroup XML, remove the
        MediaRepositories block, then POST the modified XML back with If-Match set to
        the GET's ETag (ADR 0171). Refuses, without writing, when the MediaRepositories
        block this GET observed still holds any VirtualOpticalMedia — the caller's own
        emptiness check is a separate, earlier GET, so a medium created between the two
        would otherwise be deleted with it (#1012).

        The HMC may ignore If-Match (observed on V10R3 M1060, ADR 0328), so this
        whole-group write can silently lose a concurrent change. Callers must
        serialize writers to the same VolumeGroup.
        """
        etag, vg_elem, _raw = await self._get_vg_raw_xml(vios_uuid, vg_uuid)

        mr_tag = f"{{{_UOM_NS}}}MediaRepositories"
        mr = vg_elem.find(f".//{mr_tag}")
        if mr is None:
            return None

        vom_tag = f"{{{_UOM_NS}}}VirtualOpticalMedia"
        name_tag = f"{{{_UOM_NS}}}MediaName"
        media = mr.findall(f".//{vom_tag}")
        if media:
            names = ", ".join(m.findtext(name_tag) or "unknown" for m in media)
            raise HMCError(
                f"Cannot delete media repository: it contains {len(media)} "
                f"image(s): {names!r}. Delete all images first.",
                409,
            )

        vg_elem.remove(mr)

        return await self._post_vg_xml(
            vios_uuid, vg_uuid, vg_elem, etag=_required_etag(etag)
        )

    async def get_media_repository(
        self: StorageClient, vios_uuid: str, vg_uuid: str
    ) -> dict[str, Any] | None:
        """Get the VolumeGroup Atom entry containing a Virtual Media Repository.

        The repository is nested at ``Resource.MediaRepositories.VirtualMediaRepository``.
        Its ``RepositorySize`` is in GiB; optional media entries are nested under
        ``OpticalMedia.VirtualOpticalMedia`` within the repository. Returns None when
        no repository-bearing VolumeGroup entry is available.
        """
        path = f"/rest/api/uom/VirtualIOServer/{vios_uuid}/VolumeGroup/{vg_uuid}"
        try:
            xml = await self._get(
                path,
                "VolumeGroup",
                include_schema_version=False,
                uuid_path_arguments={"vios_uuid": vios_uuid, "vg_uuid": vg_uuid},
            )
        except HMCError as exc:
            if exc.status_code == 404:
                return None
            raise
        if not xml:
            return None
        entries = parse_hmc_feed(xml, path)
        if not entries:
            return None
        entry = entries[0]
        resource = entry.get("Resource")
        if not isinstance(resource, dict):
            return None
        repositories = resource.get("MediaRepositories")
        if not isinstance(repositories, dict):
            return None
        if "VirtualMediaRepository" not in repositories:
            return None
        return entry
