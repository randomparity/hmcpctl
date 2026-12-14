"""Check persisted selectors before timing and retain response identity."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from functools import partial
from typing import Any
from urllib.parse import unquote_to_bytes, urlsplit
from xml.etree.ElementTree import Element  # nosec B405 -- type annotation only

from hmcpctl._api_xml import flatten, observed_document, scalar
from hmcpctl.client.core import (
    MEDIA_WEB,
    HMCClient,
    _job_link_key,
    _job_request_path,
    _replayable_job_path,
    _requested_job_key,
)
from hmcpctl.client.discovery import _children, _one, _scalar
from hmcpctl.documents.common import UOM_NS
from hmcpctl.errors import HMCError
from hmcpctl.jobs import JobOutcome, PollSchedule, job_identifier, job_outcome
from hmcpctl.operations import jobs
from hmcpctl.xmlutil import ATOM_NS, WEB_NS, leaf_text


def _job_paths(entry: Element, requested: bytes, job_id: str | None) -> None:
    paths = set()
    relative = set()
    for link in entry.findall(f"{{{ATOM_NS}}}link"):
        if link.get("rel", "SELF").casefold() != "self":
            continue
        href = jobs._clean_job_href(link.get("href"))
        if not href or href != link.get("href"):
            raise ValueError("Missing or padded job SELF target")
        if href.startswith("nulljobs/"):
            relative.add(unquote_to_bytes(href.removeprefix("nulljobs/")))
        elif href.startswith("/") or urlsplit(href).netloc:
            paths.add(_job_link_key(href, requested))
        else:
            raise ValueError("Unsupported relative job SELF target")
    if len(paths) > 1:
        raise ValueError("Conflicting job SELF targets")
    # V10R3 emits a malformed nulljobs companion. It cannot select an endpoint.
    target = paths.pop().rsplit(b"/", 1)[-1] if paths else (job_id or "").encode()
    if relative and (not target or relative != {target}):
        raise ValueError("Unverified relative job SELF target")


def _check_results(resource: Element, namespace: str) -> None:
    results = _one(resource, namespace, "Results")
    if results is not None:
        for parameter in _children(results, namespace, "JobParameter"):
            scalar(parameter, "ParameterName", namespace)
            scalar(parameter, "ParameterValue", namespace)


async def _job_entry(
    hmc: HMCClient,
    job_id: str,
    *,
    job_href: str | None,
    check: Callable[[Element | None, Element], None] | None = None,
    inspect_root: Callable[[Element], None] | None = None,
) -> dict[str, Any] | None:
    path = _job_request_path(job_id, job_href)
    headers = (
        {"Accept": hmc.TEMPLATES_ACCEPT}
        if "/templates/jobs/" in path
        else hmc._web_headers({"Accept": MEDIA_WEB})
    )
    response = await hmc._request("GET", path, headers=headers)
    tags = {
        f"{{{namespace}}}{kind}"
        for namespace in (UOM_NS, WEB_NS)
        for kind in ("Job", "JobResponse")
    }
    document = observed_document(response, path, tags, inspect_root=inspect_root)
    if document is None:
        return None
    entry, resource = document
    namespace = resource.tag[1:].split("}", 1)[0]
    try:
        if entry is not None:
            _job_paths(
                entry, unquote_to_bytes(path), _scalar(resource, namespace, "JobID")
            )
        _check_results(resource, namespace)
        for field in ("JobID", "Status"):
            text = scalar(resource, field, namespace)
            if text is not None and (not text.strip() or text != text.strip()):
                raise ValueError("Invalid job field")
            _scalar(resource, namespace, field)
    except ValueError as error:
        raise HMCError(
            "Invalid job fields or links. Reconcile the stored handle."
        ) from error
    if check:
        check(entry, resource)
    return flatten(entry, resource)


def _check_handle(hmc: HMCClient, identifier: str, link: str | None) -> None:
    # A stale link can still require a global lookup using the stored ID.
    hmc._build_request("GET", _job_request_path(identifier, None))
    if link:
        hmc._build_request("GET", _replayable_job_path(link))


def _response_id(observed: dict[str, Any], key: bytes | None) -> str:
    identity = job_identifier({**observed, "link": None})
    if identity:
        return jobs._require_job_id(identity)
    if not key:
        raise HMCError("Job has no usable identity or replayable link.")
    identity = key.rsplit(b"/", 1)[-1].decode("utf-8")
    if identity != identity.strip():
        raise ValueError("Whitespace in job link identity")
    return jobs._require_job_id(identity)


def _job_observation(
    hmc: HMCClient, requested: str, job: dict[str, Any] | None, supplied: str | None
) -> JobOutcome:
    """Classify the checked scalar fields while retaining the original vendor payload."""
    if job is None:
        return job_outcome(requested, None)
    raw = job["Resource"]
    if not isinstance(raw, dict):
        raise HMCError("Unreadable job resource. Reconcile the stored handle.")
    fields = raw.copy()
    for field in ("JobID", "Status"):
        if field in raw:
            fields[field] = leaf_text(raw[field])
    observed = {**job, "Resource": fields}
    try:
        # An unrelated resource URL can have a syntactically valid last segment.
        outcome = job_outcome(requested, observed)
        href = jobs._clean_job_href(outcome.job_href)
        key = None
        if href:
            path = _job_request_path(requested, supplied)
            key = _job_link_key(href, unquote_to_bytes(path))
            if key != _requested_job_key(href):
                href = None
        identifier = _response_id(observed, key)
        _check_handle(hmc, identifier, href)
    except ValueError as error:
        raise HMCError(
            "Job response lacks a usable identifier. Reconcile the original handle."
        ) from error
    return replace(outcome, job_id=identifier, job_href=href, job=job)


async def get_job(
    hmc: HMCClient, job_id: str, *, job_href: str | None = None
) -> JobOutcome:
    """Read a persisted job on this client. Compare the returned ID with the original."""
    identifier = jobs._require_job_id(job_id)
    link = jobs._clean_job_href(job_href)
    _check_handle(hmc, identifier, link)
    return await jobs._observe_job(
        partial(_job_entry, hmc), identifier, link, partial(_job_observation, hmc)
    )


async def wait_for_job(
    hmc: HMCClient,
    job_id: str,
    *,
    job_href: str | None = None,
    polling_factory: Callable[[], PollSchedule] | None = None,
) -> JobOutcome:
    """Poll a persisted job without taking ownership of the session or the HMC job."""
    identifier = jobs._require_job_id(job_id)
    link = jobs._clean_job_href(job_href)
    _check_handle(hmc, identifier, link)
    polling = polling_factory() if polling_factory is not None else jobs.DEFAULT_POLLING
    return await jobs._poll_job(
        partial(_job_entry, hmc),
        identifier,
        link,
        polling,
        project=partial(_job_observation, hmc),
    )
