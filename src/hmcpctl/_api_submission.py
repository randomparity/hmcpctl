"""Check a complete mutation acknowledgement before exposing a resumable job."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Any
from xml.etree.ElementTree import Element  # nosec B405 -- annotations only

import httpx
from defusedxml import ElementTree as DET

from hmcpctl._api_jobs import _check_handle, _check_results, _job_paths
from hmcpctl._api_xml import created_document, flatten, scalar
from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client.core import HMCClient, _requested_job_key
from hmcpctl.client.discovery import _children, _href, _one
from hmcpctl.client.volume_group_inventory import _reference
from hmcpctl.documents.common import UOM_NS
from hmcpctl.errors import HMCError, HMCOperationError
from hmcpctl.jobs import TERMINAL_JOB_STATUSES, JobOutcome, job_outcome
from hmcpctl.operations.jobs import _require_job_id
from hmcpctl.xmlutil import ATOM_NS, WEB_NS, localname

_JOB_TAGS = {
    f"{{{ns}}}{kind}" for ns in (WEB_NS, UOM_NS) for kind in ("Job", "JobResponse")
}


def checked_job_href(hmc: HMCClient, href: str) -> str:
    """Require the caller's HMC origin as well as a replayable job route."""
    return job_id_at(hmc._rest_base_url, href)


def job_id_at(origin: str, href: str) -> str:
    """Resolve a job link against its recorded origin, including before logon."""
    # Refusing a damaged link here would lose the ID of a started job.
    _reference(href, origin, "", plain=False)
    return _requested_job_key(href).rsplit(b"/", 1)[-1].decode("utf-8")


def _identity(
    hmc: HMCClient, element: Element | None, identifier: str | None
) -> tuple[str, str | None]:
    link = None
    if element is not None:
        for item in element.findall(f"{{{ATOM_NS}}}link"):
            if item.get("rel", "SELF").casefold() != "self":
                continue
            href = item.get("href", "")
            if not href.startswith("nulljobs/"):
                observed = checked_job_href(hmc, href)
                if identifier is not None and identifier != observed:
                    raise ValueError("JobID and SELF refer to different jobs")
                identifier, link = observed, href
        _job_paths(element, b"", identifier)
    if not identifier or identifier != identifier.strip():
        raise ValueError("Missing or invalid JobID")
    _check_handle(hmc, _require_job_id(identifier), link)
    return identifier, link


@dataclass(frozen=True)
class _Acknowledgement:
    raw: dict[str, Any] | None
    job: JobOutcome | None = None
    unverified_status: bool = False


def _job_element(resource: Element, namespace: str, name: str) -> Element | None:
    node = _one(resource, namespace, name)
    if any(
        item is not node and localname(item.tag) == name.rsplit("/", 1)[-1]
        for item in resource.iter()
    ):
        raise ValueError(f"Misplaced job {name}")
    return node


def _submission_field(resource: Element, namespace: str, name: str) -> str | None:
    if _job_element(resource, namespace, name) is None:
        return None
    value = scalar(resource, name, namespace)
    if not value or value != value.strip():
        raise ValueError(f"Empty or padded job {name}")
    return value


def _job_receipt(
    hmc: HMCClient, element: Element | None, resource: Element, raw: dict[str, Any]
) -> _Acknowledgement:
    namespace = resource.tag[1:].split("}", 1)[0]
    identifier, link = _identity(
        hmc, element, _submission_field(resource, namespace, "JobID")
    )
    payload = raw["Resource"]
    if payload == "" and not len(resource):
        payload = {}
    if not isinstance(payload, dict):
        raise HMCOperationError("Unreadable job response. Reconcile the submission.")
    try:
        _check_results(resource, namespace)
        status = _submission_field(resource, namespace, "Status")
        unverified = (
            status not in (None, "NOT_STARTED", "RUNNING")
            and status not in TERMINAL_JOB_STATUSES
        )
    except ValueError:
        # The checked handle still requires reconciliation, including on removals.
        status = None
        unverified = True
    fields = {**payload, "JobID": identifier, "Status": status}
    job = job_outcome(identifier, {**raw, "link": link, "Resource": fields})
    return _Acknowledgement(raw, replace(job, job=raw), unverified)


def acknowledgement(
    hmc: HMCClient,
    response: httpx.Response,
    kind: str | None = None,
    *,
    check: Callable[[Element | None, Element], None] | None = None,
) -> _Acknowledgement:
    """Do not promote a transient Atom entry UUID into a persisted JobID."""
    tags = _JOB_TAGS | ({f"{{{UOM_NS}}}{kind}"} if kind else set())
    try:
        observed = created_document(response, tags)
        if observed is not None:
            element, resource = observed
            raw = flatten(element, resource)
            if resource.tag in _JOB_TAGS:
                if check:
                    check(element, resource)
                return _job_receipt(hmc, element, resource, raw)
            if response.status_code != 202:
                return _Acknowledgement(raw)
        elif response.status_code != 202 and kind:
            return _Acknowledgement(None)
    except (HMCError, ValueError) as error:
        raise HMCOperationError(
            "Unverified acknowledgement. Reconcile the submitted change."
        ) from error
    raise HMCOperationError("No usable job identity. Reconcile the submitted change.")


def _check_request_url(hmc: HMCClient, node: Element, request: httpx.URL) -> None:
    # Some grouped requests echo the selected projection along with the resource.
    if request.query:
        node = deepcopy(node)
        node.set(
            "href",
            node.get("href", "").removesuffix("?" + request.query.decode("ascii")),
        )
    echoed = _href(node)
    href = node.attrib["href"]
    if href.startswith(("/", "https://")):
        echoed = _reference(href, hmc._rest_base_url, "")
    else:
        echoed = "/rest/api/uom/" + echoed
    prefix = "/rest/api/uom/"
    if echoed[: len(prefix)].casefold() != prefix or _job_path_key(
        echoed[len(prefix) :]
    ) != _job_path_key(request.path.removeprefix(prefix)):
        raise ValueError("Job request URL differs from the submitted URL")


def _job_path_key(relative: str) -> list[str]:
    """Compare UOM kind/ID pairs and the optional trailing do/action pair."""
    parts: list[str] = []
    for part in relative.split("/"):
        if len(parts) % 2 and parts[-1] != "do":
            parts.append(resource_uuid_key(part))
        else:
            parts.append(part.casefold())
    return parts


def _power_parameters(container: Element, ns: str) -> dict[str, str]:
    parameters = {}
    for item in _children(container, ns, "JobParameter"):
        key = scalar(item, "ParameterName", ns)
        value = scalar(item, "ParameterValue", ns)
        if not key or key in parameters or not value:
            raise ValueError("Missing or repeated power job parameter")
        if key in {"LogicalPartitionProfile", "LogicalPartitionProfileUUID"}:
            value = resource_uuid_key(value)
        parameters[key] = value
    return parameters


def submitted_parameters(document: str) -> dict[str, str]:
    """Read only the locally generated power or profile job parameters."""
    sent = _one(DET.fromstring(document), WEB_NS, "JobParameters")
    return _power_parameters(sent, WEB_NS) if sent is not None else {}


def job_binding(
    hmc: HMCClient,
    submitted: httpx.URL,
    *,
    parameters: dict[str, str] | None = None,
    system: str | None = None,
) -> Callable[[Element | None, Element], None]:
    """Check optional echoes against the original submission on every read."""
    path = submitted.path.removeprefix("/rest/api/uom/")
    target, _, action = path.partition("/do/")
    group, uuid = target.split("/")[-2:]

    def check(_entry: Element | None, resource: Element) -> None:
        ns = resource.tag[1:].split("}", 1)[0]
        for field in (
            "TargetUuid",
            "TargetUUID",
            "PartitionUUID" if action else group + "UUID",
        ):
            observed = _submission_field(resource, ns, field)
            if observed and resource_uuid_key(observed) != resource_uuid_key(uuid):
                raise ValueError("Job target differs from the submitted resource")
        if system is not None:
            for key in ("ManagedSystemUUID", "SystemUUID"):
                value = _submission_field(resource, ns, key)
                if value and resource_uuid_key(value) != resource_uuid_key(system):
                    raise ValueError("Job system differs from the submitted system")
        url = _job_element(resource, ns, "RequestURL")
        if url is not None:
            _check_request_url(hmc, url, submitted)
        request = _job_element(resource, ns, "JobRequestInstance")
        prefix = "JobRequestInstance/" if request is not None else ""
        if parameters is not None:
            echoed = _job_element(resource, ns, prefix + "JobParameters")
            if (
                echoed is not None
                and not _power_parameters(echoed, ns).items() <= parameters.items()
            ):
                raise ValueError("Power job parameters differ from the submission")
        operation = prefix + "RequestedOperation"
        _job_element(resource, ns, operation)
        for key, expected in (("OperationName", action), ("GroupName", group)):
            value = _submission_field(resource, ns, f"{operation}/{key}")
            if value is not None and value != expected:
                raise ValueError("Different installation job operation")

    return check


def installation_receipt(
    hmc: HMCClient,
    response: httpx.Response,
    kind: str | None = None,
    *,
    power_document: str | None = None,
) -> _Acknowledgement:
    """Bind optional target and request echoes to this installation submission."""
    parameters = (
        submitted_parameters(power_document) if power_document is not None else None
    )
    check = job_binding(hmc, response.request.url, parameters=parameters)
    return acknowledgement(hmc, response, kind, check=check)
