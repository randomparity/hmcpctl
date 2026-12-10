"""Presentation-neutral PCM workflows shared by MCP and CLI adapters."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, TypedDict, cast

from pydantic import JsonValue

from hmcpctl.client.core import HMCClient
from hmcpctl.errors import HMCError, HMCValidationError

from ...client.pcm_payloads import newest_metric_link
from ...resource_identity import (
    optional_system_selector,
    resolve_lpar_uuid,
    resolve_system_uuid,
)
from ..error_translation import translate_pcm_error

__all__ = [
    "MetricKind",
    "PcmCategory",
    "PcmMetricDocument",
    "PcmPreferences",
    "fetch_metric_data",
    "fetch_metric_links",
    "get_pcm_preferences",
    "set_pcm_preferences",
]

MetricKind = Literal["processed", "aggregated"]
PcmCategory = Literal["ManagedSystem", "LogicalPartition"]
PCM_CATEGORIES: frozenset[PcmCategory] = frozenset(
    {"ManagedSystem", "LogicalPartition"}
)


PcmMetricDocument = dict[str, JsonValue]


class PcmPreferences(TypedDict, total=False):
    LongTermMonitorEnabled: bool | Literal[""]
    ShortTermMonitorEnabled: bool | Literal[""]
    AggregationEnabled: bool | Literal[""]
    ComputeLTMEnabled: bool | Literal[""]
    EnergyMonitorEnabled: bool | Literal[""]
    EnergyMonitoringCapable: bool | Literal[""]


@dataclass(frozen=True)
class PcmResource:
    resource_uuid: str
    system_uuid: str | None = None


async def resolve_pcm_resource(
    hmc: HMCClient,
    category: PcmCategory,
    resource_name_or_uuid: str,
    system_name_or_uuid: str | None = None,
) -> PcmResource:
    """Resolve a PCM category selector to its REST resource identity.

    Raises:
        ValueError: If system scope is missing or invalid for the category.
    """
    _validate_category(category)
    system_name_or_uuid = optional_system_selector(system_name_or_uuid)
    if category == "ManagedSystem":
        if system_name_or_uuid is not None:
            raise ValueError(
                "system_name_or_uuid is valid only for LogicalPartition metrics."
            )
        return PcmResource(await resolve_system_uuid(hmc, resource_name_or_uuid))
    if system_name_or_uuid is None:
        raise ValueError(
            "LogicalPartition metrics require the owning system_name_or_uuid."
        )
    system_uuid = await resolve_system_uuid(hmc, system_name_or_uuid)
    resource_uuid = await resolve_lpar_uuid(
        hmc, resource_name_or_uuid, system_name_or_uuid=system_uuid
    )
    return PcmResource(resource_uuid, system_uuid)


def _validate_category(category: str) -> None:
    if category not in PCM_CATEGORIES:
        allowed = ", ".join(sorted(PCM_CATEGORIES))
        raise HMCValidationError(f"category must be one of: {allowed}")


def _validate_kind(kind: str) -> None:
    if kind not in {"processed", "aggregated"}:
        raise ValueError("kind must be either 'processed' or 'aggregated'")


def validate_pcm_preferences_category(category: PcmCategory) -> None:
    if category != "ManagedSystem":
        raise ValueError(
            "PCM preferences are documented only for ManagedSystem; "
            "LogicalPartition is not supported."
        )


def validate_pcm_metric_target(
    category: PcmCategory, system_name_or_uuid: str | None
) -> None:
    _validate_category(category)
    system_name_or_uuid = optional_system_selector(system_name_or_uuid)
    if category == "LogicalPartition" and system_name_or_uuid is None:
        raise ValueError(
            "LogicalPartition metrics require the owning system_name_or_uuid."
        )
    if category == "ManagedSystem" and system_name_or_uuid is not None:
        raise ValueError(
            "system_name_or_uuid is valid only for LogicalPartition metrics."
        )


def preference_flags(
    long_term_monitor: bool | None = None,
    aggregation: bool | None = None,
    short_term_monitor: bool | None = None,
    compute_ltm: bool | None = None,
    energy_monitor: bool | None = None,
) -> dict[str, bool]:
    values = {
        "LongTermMonitorEnabled": long_term_monitor,
        "AggregationEnabled": aggregation,
        "ShortTermMonitorEnabled": short_term_monitor,
        "ComputeLTMEnabled": compute_ltm,
        "EnergyMonitorEnabled": energy_monitor,
    }
    return {name: value for name, value in values.items() if value is not None}


async def get_pcm_preferences(
    hmc: HMCClient, category: PcmCategory, resource_name_or_uuid: str
) -> PcmPreferences:
    """Return PCM preferences for a managed system.

    Raises:
        ValueError: If ``category`` is not ``ManagedSystem``.
    """
    validate_pcm_preferences_category(category)
    target = await resolve_pcm_resource(hmc, category, resource_name_or_uuid)
    try:
        return cast(
            PcmPreferences,
            await hmc.get_pcm_preferences(category, target.resource_uuid),
        )
    except HMCError as exc:
        translated = translate_pcm_error(exc)
        if translated is exc:
            raise
        raise translated from exc


async def set_pcm_preferences(
    hmc: HMCClient,
    category: PcmCategory,
    resource_name_or_uuid: str,
    flags: dict[str, bool],
) -> PcmPreferences:
    """Update PCM preferences on a managed system.

    Raises:
        ValueError: If no flags are supplied or the category is unsupported.
    """
    if not flags:
        raise ValueError("No preference flags supplied; nothing to change.")
    validate_pcm_preferences_category(category)
    target = await resolve_pcm_resource(hmc, category, resource_name_or_uuid)
    try:
        return cast(
            PcmPreferences,
            await hmc.set_pcm_preferences(category, target.resource_uuid, **flags),
        )
    except HMCError as exc:
        translated = translate_pcm_error(exc)
        if translated is exc:
            raise
        raise translated from exc


async def fetch_metric_links(
    hmc: HMCClient,
    category: PcmCategory,
    resource_name_or_uuid: str,
    *,
    kind: MetricKind,
    start_ts: str,
    end_ts: str | None,
    no_of_samples: int | None,
    system_name_or_uuid: str | None = None,
) -> list[dict[str, str]]:
    """Return PCM metric links for a resource and time window.

    Raises:
        ValueError: If system scope is missing or invalid for the category.
    """
    _validate_kind(kind)
    validate_pcm_metric_target(category, system_name_or_uuid)
    target = await resolve_pcm_resource(
        hmc, category, resource_name_or_uuid, system_name_or_uuid=system_name_or_uuid
    )
    fetch = (
        hmc.get_processed_metric_links
        if kind == "processed"
        else hmc.get_aggregated_metric_links
    )
    try:
        return await fetch(
            category,
            target.resource_uuid,
            start_ts,
            end_ts,
            no_of_samples,
            system_uuid=target.system_uuid,
        )
    except HMCError as exc:
        if exc.status_code == 404:
            raise _missing_metrics_feed(exc, kind, category) from exc
        translated = translate_pcm_error(exc)
        if translated is exc:
            raise
        raise translated from exc


def _missing_metrics_feed(
    exc: HMCError, kind: MetricKind, category: PcmCategory
) -> HMCError:
    """Explain a 404 on a metric feed path the reference documents.

    The captured V11R2 HMC answered both metric feeds with 404 ("The supplied URI
    does not identify a known resource") while every PCM collection preference
    on the system was disabled (#1202).
    """
    feed = "ProcessedMetrics" if kind == "processed" else "AggregatedMetrics"
    return HMCError(
        f"The HMC has no {feed} feed for this {category} (HTTP 404). Check the "
        "managed system's collection preferences with hmc_get_pcm_preferences: "
        "a captured HMC returned this 404 while every collection preference was "
        "disabled.",
        exc.status_code,
        body=exc.body,
    )


async def fetch_metric_data(
    hmc: HMCClient,
    category: PcmCategory,
    resource_name_or_uuid: str,
    *,
    kind: MetricKind,
    start_ts: str,
    end_ts: str | None,
    no_of_samples: int | None,
    system_name_or_uuid: str | None = None,
) -> PcmMetricDocument:
    """Fetch the newest PCM metric payload, or an empty mapping if absent.

    Raises:
        ValueError: If system scope is missing or invalid for the category.
    """
    links = await fetch_metric_links(
        hmc,
        category,
        resource_name_or_uuid,
        kind=kind,
        start_ts=start_ts,
        end_ts=end_ts,
        no_of_samples=no_of_samples,
        system_name_or_uuid=system_name_or_uuid,
    )
    metric_link = newest_metric_link(links)
    if metric_link is None and links:
        # A partition sub-feed entry is not a document (#634); an empty result
        # here would read as an aged-out sample.
        raise HMCError(
            f"The {kind} metrics feed lists {len(links)} entries, but none links a "
            ".json metrics document; report it as an hmcpctl defect, with the HMC "
            "version."
        )
    if metric_link is None:
        return {}
    try:
        return await hmc.fetch_json(metric_link["link"])
    except HMCError as exc:
        if exc.status_code == 404:
            return {}
        translated = translate_pcm_error(exc)
        if translated is exc:
            raise
        raise translated from exc
