"""Tool security records shared by authorization and application adapters."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, get_args

Effect = Literal["read", "mutate", "destructive", "arbitrary-command"]

TargetKind = Literal[
    "none",
    "console",
    "managed_system",
    "lpar",
    "vios",
    "cluster",
    "shared_storage_pool",
    "user",
    "password_policy",
    "job",
    "template",
    "metric_resource",
]

EFFECTS: frozenset[str] = frozenset(get_args(Effect))
TARGET_KINDS: frozenset[str] = frozenset(get_args(TargetKind))


@dataclass(frozen=True)
class TargetSelector:
    """A public handler argument carrying the identity of one target resource.

    *argument* is the handler parameter the identity arrives through, except
    when *container* names a structured (dataclass / pydantic-model) parameter:
    then it is a field of that object and the identity arrives one level below
    the signature (#260). ``path`` is the location as denial messages and audit
    records render it — unambiguous for the nested case, where a bare field
    name would not say which argument carries it.
    """

    kind: TargetKind
    argument: str
    required: bool
    container: str | None = None

    @property
    def path(self) -> str:
        """The selector's location, dotted when nested."""
        if self.container is None:
            return self.argument
        return f"{self.container}.{self.argument}"


@dataclass(frozen=True)
class ToolSecurity:
    """The authoritative security classification of one MCP tool.

    ``exhaustive_targets`` answers one question for the access policy: do the
    declared selectors name every resource this tool acts on, so a ``targets``
    table can bound the call? When false, only the ``all-targets`` sentinel can
    grant the tool — a table has either nothing to bind on (no selectors) or
    something it cannot see (a composite reaching an identity nested below the
    signature). See docs/adr/0039-dispatch-time-target-scope.md.

    Its default is the fail-closed value, so a record built by hand — as
    ``server_tools.command`` and ``server_tools.permissions`` build theirs — is safe without
    naming the field. Only ``tool_registry.tool_module``'s decorator, which has inspected a
    signature and found selectors, raises it.
    """

    effect: Effect
    operation: str
    target_kind: TargetKind
    targets: tuple[TargetSelector, ...] = ()
    connection_argument: str | None = "profile"
    exhaustive_targets: bool = False
    system_partition_write: bool = False


# Dispatch callbacks return None to permit a call and raise to deny it (ADR 0038).
Authorize = Callable[[str, ToolSecurity, Mapping[str, Any]], None]
