"""Metrics and job-monitoring scenarios for the live HMC test harness."""

from __future__ import annotations

import re
from dataclasses import fields
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from fastmcp import Client

from hmcpctl.jobs import (
    SUCCESSFUL_JOB_STATUSES,
    JobOutcome,
)
from hmcpctl.operations.jobs import _require_job_id

from ..inventory import ROUND2_CORE
from ..observation import Assertion, ExpectedOutcome
from ..results import same_resource

if TYPE_CHECKING:
    from live_test.runner import RunState


def _pcm_authority(operation: str) -> ExpectedOutcome:
    """A PCM read the connecting user has no authority for: a prerequisite, not a pass.

    Only the 403 is declared. A 406 is the media-type defect #1202 and #634 fixed,
    and must fail if it recurs; a bare `PCM` token would match any message that
    names PCM, including a real failure.
    """
    return ExpectedOutcome(
        operation=operation,
        variant="pcm-authority",
        reason="the connecting user lacks PCM authority (HTTP 403)",
        error_codes=frozenset({"403"}),
    )


# Module-level names: the runner's startup validator reads `expected=[...]` as a
# literal list of module declarations.
_PREFERENCES_AUTHORITY = _pcm_authority("pcm.get_preferences")
_PROCESSED_LINKS_AUTHORITY = _pcm_authority("metrics.processed_links")
_AGGREGATED_LINKS_AUTHORITY = _pcm_authority("metrics.aggregated_links")
_PROCESSED_DATA_AUTHORITY = _pcm_authority("metrics.processed")
_AGGREGATED_DATA_AUTHORITY = _pcm_authority("metrics.aggregated")

#: The five managed-system collection flags, as read and as the set tool names them.
PCM_FLAGS = (
    ("LongTermMonitorEnabled", "long_term_monitor"),
    ("AggregationEnabled", "aggregation"),
    ("ShortTermMonitorEnabled", "short_term_monitor"),
    ("ComputeLTMEnabled", "compute_ltm"),
    ("EnergyMonitorEnabled", "energy_monitor"),
)

_SYSTEM_IN_PATH = re.compile(r"/ManagedSystem[/_]([^/_]+)")
_ST5_SCENARIO = "st5-pcm-template-reads"
_ST38_SCENARIO = "st38-pcm-preference-round-trip"
#: ST5's metric window: processed metrics are retained for about two hours.
_METRIC_WINDOW = timedelta(hours=2)
_NO_SAMPLE = (
    "no {kind} sample in the last two hours; needs LongTermMonitorEnabled, "
    "AggregationEnabled and collection time"
)

#: ST12's job scenario: both tools are asserted against the same postconditions.
_JOB_SCENARIO = "st12-job-inspection"


def _as_outcome(data: Any) -> JobOutcome | None:
    """Validate the named fields of a normalized job tool result."""
    if not isinstance(data, dict):
        return None
    names = [field.name for field in fields(JobOutcome)]
    try:
        return JobOutcome(**{name: data[name] for name in names})
    except (KeyError, TypeError):
        return None


def core_job_id(job: object) -> str | None:
    """Require the stable JobID, independent of entry UUID or SELF link."""
    resource = job.get("Resource") if isinstance(job, dict) else None
    if not isinstance(resource, dict):
        return None
    try:
        return _require_job_id(resource.get("JobID"))
    except ValueError:
        return None


def job_assertions(data: object, job_uuid: str, *, core: bool) -> list[Assertion]:
    """The postconditions a job inspection must hold to count as evidence."""
    outcome = _as_outcome(data)
    successful = bool(
        outcome
        and isinstance(outcome.status, str)
        and outcome.status in SUCCESSFUL_JOB_STATUSES
    )
    if core and outcome:
        resource = (
            outcome.job.get("Resource") if isinstance(outcome.job, dict) else None
        )
        status = resource.get("Status") if isinstance(resource, dict) else None
        successful = (
            successful
            and isinstance(status, str)
            and status.strip() == outcome.status
            and outcome.timed_out is False
            and outcome.error is None
        )
    return [
        Assertion(
            "job-found",
            bool(outcome and (outcome.found is True if core else outcome.found)),
        ),
        Assertion(
            "job-identity-matches",
            bool(
                outcome
                and outcome.job_id == job_uuid
                and (not core or core_job_id(outcome.job) == job_uuid)
            ),
        ),
        Assertion("job-status-successful", successful),
    ]


def confirms_core_job(data: object, job_id: str) -> bool:
    """Both reported and original identities and statuses must agree."""
    return all(check.holds for check in job_assertions(data, job_id, core=True))


# ---------------------------------------------------------------------------
# ST12 — Job Monitoring
# ---------------------------------------------------------------------------


async def inspect_metrics_jobs(client: Client, state: RunState) -> None:
    """Inspect a captured job. PCM preferences are left alone: the pcm arm owns them."""
    artifacts = state.artifacts
    print("\n=== ST12: Job Monitoring ===")

    job_uuid = artifacts.job_uuid_sample
    core = state.group == ROUND2_CORE
    if job_uuid:
        status, data = await state.call(client, "hmc_get_job", job_id=job_uuid)
        state.record_verified(
            12,
            "hmc_get_job",
            operation="job.get",
            scenario=_JOB_SCENARIO,
            assertions=job_assertions(
                data if status == "PASS" else None,
                job_uuid,
                core=core,
            ),
            cleanup="not-required",
            data=data,
        )

        status, data = await state.call(
            client,
            "hmc_wait_for_job",
            job_id=job_uuid,
            timeout_seconds=10,
            poll_interval=2,
        )
        state.record_verified(
            12,
            "hmc_wait_for_job",
            operation="job.wait",
            scenario=_JOB_SCENARIO,
            assertions=job_assertions(
                data if status == "PASS" else None, job_uuid, core=core
            ),
            cleanup="not-required",
            data=data,
        )
    elif core:
        state.record(
            12,
            "ST8 job",
            "FAIL",
            "No power job identity. Check ST8 before using this run.",
        )
    else:
        state.skip(12, "hmc_get_job", "no job UUID captured (ST8 may have failed)")
        state.skip(12, "hmc_wait_for_job", "no job UUID")


def _preference_assertions(data: Any) -> list[Assertion]:
    flags = data if isinstance(data, dict) else {}
    return [
        Assertion(
            "five-flags-boolean",
            all(isinstance(flags.get(name), bool) for name, _ in PCM_FLAGS),
        )
    ]


def _linked_system(link: Any) -> str | None:
    """The identifier a metric link gives its managed system, still unvalidated.

    A system feed names it `ManagedSystem_<uuid>_..._<interval>.json` for a document
    and `/ManagedSystem/<uuid>/` for a partition's own feed.
    """
    href = link.get("link") if isinstance(link, dict) else None
    if not isinstance(href, str):
        return None
    found = _SYSTEM_IN_PATH.search(href.partition("?")[0])
    return found.group(1) if found else None


def _link_assertions(links: Any, system_uuid: str) -> list[Assertion]:
    return [
        Assertion(
            "links-name-system",
            isinstance(links, list)
            and all(same_resource(_linked_system(link), system_uuid) for link in links),
        )
    ]


def _document_assertions(document: Any, system_uuid: str) -> list[Assertion]:
    found = document.get("systemUtil") if isinstance(document, dict) else None
    util: dict[str, Any] = found if isinstance(found, dict) else {}
    info: dict[str, Any] = (
        util["utilInfo"] if isinstance(util.get("utilInfo"), dict) else {}
    )
    return [
        Assertion(
            "document-names-system",
            same_resource(info.get("uuid"), system_uuid),
        ),
        Assertion("samples-present", bool(util.get("utilSamples"))),
    ]


def _template_list_assertions(status: str, items: Any) -> list[Assertion]:
    if status != "PASS":
        return [Assertion("read-succeeded", False)]
    # The library feed lists summaries (tests/fixtures/live/rest-templates-feed.json).
    return [
        Assertion(
            "entries-are-template-summaries",
            isinstance(items, list)
            and bool(items)
            and all(
                isinstance(item, dict)
                and item.get("ResourceType") == "PartitionTemplateSummary"
                and bool(item.get("UUID"))
                for item in items
            ),
        )
    ]


def _template_get_assertions(
    status: str, item: Any, template_uuid: str
) -> list[Assertion]:
    if status != "PASS":
        return [Assertion("read-succeeded", False)]
    uuid = item.get("UUID") if isinstance(item, dict) else None
    return [
        Assertion(
            "template-identity-matches",
            same_resource(uuid, template_uuid),
        )
    ]


def _first_template_uuid(items: Any) -> str | None:
    if not isinstance(items, list):
        return None
    for item in items:
        if isinstance(item, dict) and isinstance(item.get("UUID"), str):
            return item["UUID"]
    return None


async def _system_uuid(client: Client, state: RunState) -> str | None:
    """ST1's system UUID, or one read of it when ST5 runs on its own."""
    if state.artifacts.system_uuid:
        return state.artifacts.system_uuid
    st, data = await state.call(
        client, "hmc_get_system", system_name_or_uuid=state.config.system_name
    )
    state.record(5, "hmc_get_system (ST5 system UUID)", st, data)
    if st != "PASS" or not isinstance(data, dict):
        return None
    found = data.get("UUID") or data.get("uuid")
    if isinstance(found, str) and found:
        state.artifacts.system_uuid = found
        return found
    return None


# ---------------------------------------------------------------------------
# ST5 — Metrics & Templates
# ---------------------------------------------------------------------------


async def inspect_metrics_templates(client: Client, state: RunState) -> None:
    """Read PCM preferences, metric feeds and documents, and the template library."""
    config = state.config
    print("\n=== ST5: Metrics & Templates ===")

    st, data = await state.call(
        client,
        "hmc_get_pcm_preferences",
        expected=[_PREFERENCES_AUTHORITY],
        category="ManagedSystem",
        resource_name_or_uuid=config.system_name,
    )
    if st == "PASS":
        state.artifacts.lp3_baseline["pcm_prefs"] = data
        state.record_verified(
            5,
            "hmc_get_pcm_preferences",
            operation="pcm.get_preferences",
            scenario=_ST5_SCENARIO,
            assertions=_preference_assertions(data),
            cleanup="not-required",
            data=data,
        )
    else:
        state.record_with_expected(
            5, "hmc_get_pcm_preferences", st, data, [_PREFERENCES_AUTHORITY]
        )

    system_uuid = await _system_uuid(client, state)
    if system_uuid is None:
        for tool in (
            "hmc_processed_metric_links",
            "hmc_processed_metrics",
            "hmc_aggregated_metric_links",
            "hmc_aggregated_metrics",
        ):
            state.skip(5, tool, "no managed-system UUID to check the metrics against")
    else:
        start_ts = (datetime.now(UTC) - _METRIC_WINDOW).strftime("%Y-%m-%dT%H:%M:%SZ")
        await _inspect_processed_metrics(client, state, system_uuid, start_ts)
        await _inspect_aggregated_metrics(client, state, system_uuid, start_ts)

    await _inspect_templates(client, state)


async def _inspect_processed_metrics(
    client: Client, state: RunState, system_uuid: str, start_ts: str
) -> None:
    """The processed feed, then its newest document when the feed lists one."""
    system = state.config.system_name
    st, links = await state.call(
        client,
        "hmc_processed_metric_links",
        expected=[_PROCESSED_LINKS_AUTHORITY],
        category="ManagedSystem",
        resource_name_or_uuid=system,
        start_ts=start_ts,
    )
    if st == "PASS" and links:
        state.record_verified(
            5,
            "hmc_processed_metric_links",
            operation="metrics.processed_links",
            scenario=_ST5_SCENARIO,
            assertions=_link_assertions(links, system_uuid),
            cleanup="not-required",
            data=links,
        )
    elif st == "PASS":
        state.skip(5, "hmc_processed_metric_links", _NO_SAMPLE.format(kind="processed"))
    else:
        state.record_with_expected(
            5, "hmc_processed_metric_links", st, links, [_PROCESSED_LINKS_AUTHORITY]
        )
    if not (st == "PASS" and links):
        state.skip(5, "hmc_processed_metrics", "no processed metric links to fetch")
        return

    st, document = await state.call(
        client,
        "hmc_processed_metrics",
        expected=[_PROCESSED_DATA_AUTHORITY],
        category="ManagedSystem",
        resource_name_or_uuid=system,
        start_ts=start_ts,
    )
    if st == "PASS" and document:
        state.record_verified(
            5,
            "hmc_processed_metrics",
            operation="metrics.processed",
            scenario=_ST5_SCENARIO,
            assertions=_document_assertions(document, system_uuid),
            cleanup="not-required",
            data=document,
        )
    elif st == "PASS":
        state.skip(5, "hmc_processed_metrics", _NO_SAMPLE.format(kind="processed"))
    else:
        state.record_with_expected(
            5, "hmc_processed_metrics", st, document, [_PROCESSED_DATA_AUTHORITY]
        )


async def _inspect_aggregated_metrics(
    client: Client, state: RunState, system_uuid: str, start_ts: str
) -> None:
    """The aggregated feed, then its newest document when the feed lists one."""
    system = state.config.system_name
    st, links = await state.call(
        client,
        "hmc_aggregated_metric_links",
        expected=[_AGGREGATED_LINKS_AUTHORITY],
        category="ManagedSystem",
        resource_name_or_uuid=system,
        start_ts=start_ts,
    )
    if st == "PASS" and links:
        state.record_verified(
            5,
            "hmc_aggregated_metric_links",
            operation="metrics.aggregated_links",
            scenario=_ST5_SCENARIO,
            assertions=_link_assertions(links, system_uuid),
            cleanup="not-required",
            data=links,
        )
    elif st == "PASS":
        state.skip(
            5, "hmc_aggregated_metric_links", _NO_SAMPLE.format(kind="aggregated")
        )
    else:
        state.record_with_expected(
            5, "hmc_aggregated_metric_links", st, links, [_AGGREGATED_LINKS_AUTHORITY]
        )
    if not (st == "PASS" and links):
        state.skip(5, "hmc_aggregated_metrics", "no aggregated metric links to fetch")
        return

    st, document = await state.call(
        client,
        "hmc_aggregated_metrics",
        expected=[_AGGREGATED_DATA_AUTHORITY],
        category="ManagedSystem",
        resource_name_or_uuid=system,
        start_ts=start_ts,
    )
    if st == "PASS" and document:
        state.record_verified(
            5,
            "hmc_aggregated_metrics",
            operation="metrics.aggregated",
            scenario=_ST5_SCENARIO,
            assertions=_document_assertions(document, system_uuid),
            cleanup="not-required",
            data=document,
        )
    elif st == "PASS":
        state.skip(5, "hmc_aggregated_metrics", _NO_SAMPLE.format(kind="aggregated"))
    else:
        state.record_with_expected(
            5, "hmc_aggregated_metrics", st, document, [_AGGREGATED_DATA_AUTHORITY]
        )


async def _inspect_templates(client: Client, state: RunState) -> None:
    """List the template library, then read the first listed template back."""
    st, items = await state.call(client, "hmc_list_partition_templates")
    state.record_verified(
        5,
        "hmc_list_partition_templates",
        operation="template.list",
        scenario=_ST5_SCENARIO,
        assertions=_template_list_assertions(st, items),
        cleanup="not-required",
        data=items,
    )
    template_uuid = _first_template_uuid(items) if st == "PASS" else None
    if template_uuid is None:
        state.skip(5, "hmc_get_partition_template", "no partition template listed")
        return
    st, item = await state.call(
        client, "hmc_get_partition_template", template_uuid=template_uuid
    )
    state.record_verified(
        5,
        "hmc_get_partition_template",
        operation="template.get",
        scenario=_ST5_SCENARIO,
        assertions=_template_get_assertions(st, item, template_uuid),
        cleanup="not-required",
        data=item,
    )


# ---------------------------------------------------------------------------
# ST38 — PCM preference round trip (the pcm arm)
# ---------------------------------------------------------------------------


async def _read_preferences(
    client: Client, state: RunState, label: str
) -> dict[str, Any]:
    """Read the five flags, recorded as a non-promoting row named for its step."""
    st, data = await state.call(
        client,
        "hmc_get_pcm_preferences",
        category="ManagedSystem",
        resource_name_or_uuid=state.config.system_name,
    )
    state.record(38, f"hmc_get_pcm_preferences ({label})", st, data)
    source = data if st == "PASS" and isinstance(data, dict) else {}
    flags = {name: source.get(name) for name, _ in PCM_FLAGS}
    return {**flags, "EnergyMonitoringCapable": source.get("EnergyMonitoringCapable")}


def _held_by_aggregation(snapshot: dict[str, Any], capable: bool) -> set[str]:
    """The flags the HMC keeps on while aggregation is, so a toggle off is held.

    Aggregation requires long-term monitoring, and enabling it enables energy
    monitoring when the system is capable
    (docs/refs/hmc-rest-api-p10/performance-and-capacity-monitoring/167-managed-system-pcm-preferences.md:23).
    A V10R3 run on 2026-10-06 held both on through an accepted toggle (#634).
    """
    if snapshot["AggregationEnabled"] is not True:
        return set()
    held = {"LongTermMonitorEnabled"}
    if capable and snapshot["EnergyMonitorEnabled"] is True:
        held.add("EnergyMonitorEnabled")
    return held


def _round_trip_assertions(
    as_expected: dict[str, bool], held: set[str], restored: bool
) -> list[Assertion]:
    """One assertion per flag — flipped, or held by aggregation — and the restore."""
    return [
        Assertion(
            "long-term-monitor-held-by-aggregation",
            as_expected["LongTermMonitorEnabled"],
        )
        if "LongTermMonitorEnabled" in held
        else Assertion(
            "long-term-monitor-toggled", as_expected["LongTermMonitorEnabled"]
        ),
        Assertion("aggregation-toggled", as_expected["AggregationEnabled"]),
        Assertion("short-term-monitor-toggled", as_expected["ShortTermMonitorEnabled"]),
        Assertion("compute-ltm-toggled", as_expected["ComputeLTMEnabled"]),
        Assertion(
            "energy-monitor-held-by-aggregation", as_expected["EnergyMonitorEnabled"]
        )
        if "EnergyMonitorEnabled" in held
        else Assertion("energy-monitor-toggled", as_expected["EnergyMonitorEnabled"]),
        Assertion("snapshot-restored", restored),
    ]


async def _set_preferences(
    client: Client, state: RunState, label: str, values: dict[str, bool]
) -> bool:
    """Write the named flags (keyword -> value), recorded as a non-promoting row.

    Returns whether the HMC accepted the write.
    """
    st, data = await state.call(
        client,
        "hmc_set_pcm_preferences",
        category="ManagedSystem",
        resource_name_or_uuid=state.config.system_name,
        long_term_monitor=values.get("long_term_monitor"),
        aggregation=values.get("aggregation"),
        short_term_monitor=values.get("short_term_monitor"),
        compute_ltm=values.get("compute_ltm"),
        energy_monitor=values.get("energy_monitor"),
    )
    state.record(38, f"hmc_set_pcm_preferences ({label})", st, data)
    return st == "PASS"


def _boolean_preferences(values: dict[str, Any]) -> bool:
    return all(isinstance(values[name], bool) for name, _ in PCM_FLAGS)


def _needs_ordered_restore(snapshot: dict[str, Any], current: dict[str, Any]) -> bool:
    if not _boolean_preferences(current):
        return False
    return snapshot["AggregationEnabled"] is False and any(
        snapshot[name] is False and current[name] is True
        for name in ("LongTermMonitorEnabled", "EnergyMonitorEnabled")
    )


async def _restore_preferences(
    client: Client, state: RunState, keyword: str, snapshot: dict[str, Any]
) -> bool:
    """Try the five-flag restore once, then release aggregation's held flags once."""
    restore = {kw: bool(snapshot[name]) for name, kw in PCM_FLAGS}
    accepted = await _set_preferences(client, state, f"{keyword} restore", restore)
    current = await _read_preferences(client, state, f"{keyword} restored")
    if not accepted:
        return False
    if current == snapshot:
        return True
    if not _needs_ordered_restore(snapshot, current):
        return False
    if not await _set_preferences(
        client, state, f"{keyword} restore aggregation off", {"aggregation": False}
    ):
        return False
    released = await _read_preferences(client, state, f"{keyword} aggregation off")
    if not _boolean_preferences(released):
        return False
    if released["AggregationEnabled"] is not False:
        return False
    accepted = await _set_preferences(
        client, state, f"{keyword} restore retry", restore
    )
    current = await _read_preferences(client, state, f"{keyword} restored retry")
    return accepted and current == snapshot


async def exercise_pcm_preferences(client: Client, state: RunState) -> None:
    """Toggle each managed-system PCM flag and restore all five to the first read.

    The snapshot read is a results row before the first write, so a finished or
    interrupted results document carries the values to restore by hand
    (docs/live-testing.md). Each restore writes all five values: the HMC couples
    the flags (enabling aggregation also enables long-term monitoring and, where
    the system supports it, energy monitoring), so while aggregation is on a toggle
    of either is expected to be held. A restore that does not read back as the
    snapshot stops the loop before the next toggle.
    """
    print("\n=== ST38: PCM Preference Round Trip ===")
    if state.group != "pcm":
        state.skip(38, "hmc_set_pcm_preferences", "runs only in the pcm arm")
        return
    snapshot = await _read_preferences(client, state, "snapshot")
    if not _boolean_preferences(snapshot):
        state.skip(
            38,
            "hmc_set_pcm_preferences",
            "the snapshot read did not return five boolean flags; nothing changed",
        )
        return
    held = _held_by_aggregation(snapshot, snapshot["EnergyMonitoringCapable"] is True)
    as_expected = {name: False for name, _ in PCM_FLAGS}
    restores_passed = True
    for name, keyword in PCM_FLAGS:
        flipped = not snapshot[name]
        accepted = await _set_preferences(
            client, state, f"{keyword} toggle", {keyword: flipped}
        )
        after = await _read_preferences(client, state, f"{keyword} toggled")
        # Held means accepted and read back unchanged: a refused write proves nothing.
        expected = snapshot[name] if name in held else flipped
        as_expected[name] = accepted and after[name] is expected
        restores_passed = await _restore_preferences(client, state, keyword, snapshot)
        if not restores_passed:
            break
    final = await _read_preferences(client, state, "final")
    restored = restores_passed and final == snapshot
    state.record_verified(
        38,
        "hmc_set_pcm_preferences",
        operation="pcm.set_preferences",
        scenario=_ST38_SCENARIO,
        assertions=_round_trip_assertions(as_expected, held, restored),
        cleanup="passed" if restored else "failed",
        data=final,
    )
    if not restored:
        state.record(
            38,
            "hmc_set_pcm_preferences (MANUAL RECOVERY REQUIRED)",
            "FAIL",
            snapshot,
            "restore the snapshot: "
            + ", ".join(f"{name}={snapshot[name]}" for name, _ in PCM_FLAGS),
        )
