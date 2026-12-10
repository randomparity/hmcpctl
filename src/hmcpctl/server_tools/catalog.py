"""MCP adapter registration and primary tool exposure."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping

from hmcpctl.server_tools import (
    console,
    jobs,
    operations,
    snapshot,
    updates,
)
from hmcpctl.server_tools.command import hmc_run_command
from hmcpctl.server_tools.gateway import (
    INVOKE_TOOL_NAME,
    SEARCH_TOOL_NAME,
)
from hmcpctl.server_tools.inventory import capacity, composite
from hmcpctl.server_tools.inventory.logical import (
    INVENTORY_TOOL_NAME,
)
from hmcpctl.server_tools.lpar import (
    configuration,
    lifecycle,
    lifecycle_boot,
    lifecycle_create,
    migration,
    pmem,
    profiles,
)
from hmcpctl.server_tools.lpar.decommission import (
    DECOMMISSION_TOOL_NAME,
)
from hmcpctl.server_tools.lpar.handoff import HANDOFF_TOOL_NAME
from hmcpctl.server_tools.lpar.inspect import INSPECT_TOOL_NAME
from hmcpctl.server_tools.lpar.plan import PLAN_TOOL_NAME
from hmcpctl.server_tools.lpar.power import POWER_TOOL_NAME
from hmcpctl.server_tools.lpar.provision import (
    PROVISION_TOOL_NAME,
)
from hmcpctl.server_tools.lpar.reconfigure import (
    RECONFIGURE_TOOL_NAME,
)
from hmcpctl.server_tools.metrics import pcm as metrics
from hmcpctl.server_tools.permissions import (
    TOOL_NAME as EFFECTIVE_PERMISSIONS_TOOL_NAME,
)
from hmcpctl.server_tools.storage import resources as storage
from hmcpctl.server_tools.systems import core as systems
from hmcpctl.server_tools.systems import health
from hmcpctl.server_tools.systems import processor_pools as system_processor_pools
from hmcpctl.server_tools.systems import profiles as system_profiles
from hmcpctl.server_tools.systems import resources as system_resources
from hmcpctl.server_tools.templates import core as templates
from hmcpctl.server_tools.users import core as users
from hmcpctl.server_tools.vios import core as vios
from hmcpctl.server_tools.vios import labels as vios_labels
from hmcpctl.server_tools.virtualization import adapters, network, pcie, vnic
from hmcpctl.tool_catalog import TOOL_SECURITY as _TOOL_SECURITY
from hmcpctl.tool_security import ToolSecurity

TOOL_MODULES = (
    systems,
    system_profiles,
    system_processor_pools,
    capacity,
    jobs,
    health,
    lifecycle,
    lifecycle_boot,
    lifecycle_create,
    vios,
    vios_labels,
    adapters,
    storage,
    network,
    pcie,
    vnic,
    migration,
    templates,
    metrics,
    users,
    updates,
    profiles,
    snapshot,
    configuration,
    pmem,
    system_resources,
    composite,
    console,
    operations,
)


def validate_registration_names(
    names: Iterable[str], tool_security: Mapping[str, ToolSecurity]
) -> None:
    """Check all registration claims before the policy filters them."""
    counts = Counter(names)
    if duplicates := sorted(name for name, count in counts.items() if count > 1):
        raise ValueError(f"duplicate tool registration names: {duplicates}")
    unclassified = sorted(counts.keys() - tool_security.keys())
    unregistered = sorted(tool_security.keys() - counts.keys())
    if unclassified or unregistered:
        raise ValueError(
            f"MCP registration differs from the tool catalog; "
            f"unclassified: {unclassified}, unregistered: {unregistered}"
        )


validate_registration_names(
    (
        *(name for module in TOOL_MODULES for name in module.tool_security()),
        hmc_run_command.__name__,
        EFFECTIVE_PERMISSIONS_TOOL_NAME,
        SEARCH_TOOL_NAME,
        INVOKE_TOOL_NAME,
        INVENTORY_TOOL_NAME,
        PLAN_TOOL_NAME,
        POWER_TOOL_NAME,
        DECOMMISSION_TOOL_NAME,
        PROVISION_TOOL_NAME,
        RECONFIGURE_TOOL_NAME,
        INSPECT_TOOL_NAME,
        HANDOFF_TOOL_NAME,
    ),
    _TOOL_SECURITY,
)


# ADR 0189 Decision 1: the logical catalog's primary set. A served application's
# tools/list is this set less what the policy withholds (ADR 0330); every other
# registered tool stays callable by name and through hmc_invoke_tool.
PRIMARY_TOOLS: frozenset[str] = frozenset(
    {
        INVENTORY_TOOL_NAME,
        PLAN_TOOL_NAME,
        PROVISION_TOOL_NAME,
        RECONFIGURE_TOOL_NAME,
        DECOMMISSION_TOOL_NAME,
        POWER_TOOL_NAME,
        INSPECT_TOOL_NAME,
        HANDOFF_TOOL_NAME,
        "hmc_operation_status",
        SEARCH_TOOL_NAME,
        INVOKE_TOOL_NAME,
    }
)
