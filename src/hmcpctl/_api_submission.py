"""Check a complete mutation acknowledgement before exposing a resumable job."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Any
from xml.etree.ElementTree import Element  # nosec B405 -- annotations only

import httpx

from hmcpctl._api_jobs import _check_handle, _check_results, _job_paths
from hmcpctl._api_xml import created_document, flatten, scalar
from hmcpctl.client.core import HMCClient, _requested_job_key
from hmcpctl.client.volume_group_inventory import _reference
from hmcpctl.documents.common import UOM_NS
from hmcpctl.errors import HMCError, HMCOperationError
from hmcpctl.jobs import JobOutcome, job_outcome
from hmcpctl.operations.jobs import _require_job_id
from hmcpctl.xmlutil import ATOM_NS, WEB_NS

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


def acknowledgement(
    hmc: HMCClient,
    response: httpx.Response,
    kind: str | None = None,
    *,
    check: Callable[[Element | None, Element], None] | None = None,
) -> tuple[dict[str, Any] | None, JobOutcome | None]:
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
                namespace = resource.tag[1:].split("}", 1)[0]
                _check_results(resource, namespace)
                identifier, link = _identity(
                    hmc, element, scalar(resource, "JobID", namespace)
                )
                status = scalar(resource, "Status", namespace)
                payload = raw["Resource"]
                if payload == "" and not len(resource):
                    payload = {}
                if not isinstance(payload, dict):
                    raise ValueError("Unreadable job response")
                fields = {**payload, "JobID": identifier, "Status": status}
                job = job_outcome(identifier, {**raw, "link": link, "Resource": fields})
                return raw, replace(job, job=raw)
            if response.status_code != 202:
                return raw, None
        elif response.status_code != 202 and kind:
            return None, None
    except (HMCError, ValueError) as error:
        raise HMCOperationError(
            "Unverified acknowledgement. Reconcile the submitted change."
        ) from error
    raise HMCOperationError("No usable job identity. Reconcile the submitted change.")
