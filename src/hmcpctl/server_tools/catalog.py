"""Immutable security catalog for every MCP tool shipped by this package."""

from __future__ import annotations

from collections.abc import Mapping

from hmcpctl.server_tools import (
    console,
    jobs,
    operations,
    snapshot,
    updates,
)
from hmcpctl.server_tools.command import HMC_RUN_COMMAND_SECURITY
from hmcpctl.server_tools.gateway import (
    INVOKE_SECURITY,
    INVOKE_TOOL_NAME,
    SEARCH_SECURITY,
    SEARCH_TOOL_NAME,
)
from hmcpctl.server_tools.inventory import capacity, composite
from hmcpctl.server_tools.inventory.logical import (
    INVENTORY_SECURITY,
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
    DECOMMISSION_SECURITY,
    DECOMMISSION_TOOL_NAME,
)
from hmcpctl.server_tools.lpar.handoff import HANDOFF_SECURITY, HANDOFF_TOOL_NAME
from hmcpctl.server_tools.lpar.inspect import INSPECT_SECURITY, INSPECT_TOOL_NAME
from hmcpctl.server_tools.lpar.plan import PLAN_SECURITY, PLAN_TOOL_NAME
from hmcpctl.server_tools.lpar.power import POWER_SECURITY, POWER_TOOL_NAME
from hmcpctl.server_tools.lpar.provision import (
    PROVISION_SECURITY,
    PROVISION_TOOL_NAME,
)
from hmcpctl.server_tools.lpar.reconfigure import (
    RECONFIGURE_SECURITY,
    RECONFIGURE_TOOL_NAME,
)
from hmcpctl.server_tools.metrics import pcm as metrics
from hmcpctl.server_tools.permissions import EFFECTIVE_PERMISSIONS_SECURITY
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
from hmcpctl.tool_registry import build_tool_security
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

TOOL_SECURITY: Mapping[str, ToolSecurity] = build_tool_security(
    [module.tool_security() for module in TOOL_MODULES],
    {
        "hmc_run_command": HMC_RUN_COMMAND_SECURITY,
        "hmc_effective_permissions": EFFECTIVE_PERMISSIONS_SECURITY,
        SEARCH_TOOL_NAME: SEARCH_SECURITY,
        INVOKE_TOOL_NAME: INVOKE_SECURITY,
        INVENTORY_TOOL_NAME: INVENTORY_SECURITY,
        PLAN_TOOL_NAME: PLAN_SECURITY,
        POWER_TOOL_NAME: POWER_SECURITY,
        DECOMMISSION_TOOL_NAME: DECOMMISSION_SECURITY,
        PROVISION_TOOL_NAME: PROVISION_SECURITY,
        RECONFIGURE_TOOL_NAME: RECONFIGURE_SECURITY,
        INSPECT_TOOL_NAME: INSPECT_SECURITY,
        HANDOFF_TOOL_NAME: HANDOFF_SECURITY,
    },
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
