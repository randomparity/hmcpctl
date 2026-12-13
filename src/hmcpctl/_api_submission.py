"""Check a complete mutation acknowledgement before exposing a resumable job."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any
from xml.etree.ElementTree import Element  # nosec B405 -- annotations only

import httpx

from hmcpctl._api_jobs import _check_handle, _check_results, _job_paths
from hmcpctl._api_xml import created_document, flatten, scalar
from hmcpctl.client.core import HMCClient, _requested_job_key
from hmcpctl.client.discovery import _one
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
    _reference(href, hmc._rest_base_url, "")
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
    malformed_status: bool = False


def _submission_field(resource: Element, namespace: str, name: str) -> str | None:
    node = _one(resource, namespace, name)
    if any(
        item is not node and localname(item.tag) == name for item in resource.iter()
    ):
        raise ValueError(f"Misplaced job {name}")
    if node is None:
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
        if (
            status not in (None, "NOT_STARTED", "RUNNING")
            and status not in TERMINAL_JOB_STATUSES
        ):
            raise ValueError("Unknown submission status")
        malformed = False
    except ValueError:
        # The checked handle still requires reconciliation, including on removals.
        status = None
        malformed = True
    fields = {**payload, "JobID": identifier, "Status": status}
    job = job_outcome(identifier, {**raw, "link": link, "Resource": fields})
    return _Acknowledgement(raw, replace(job, job=raw), malformed)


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
