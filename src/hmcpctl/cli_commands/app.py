"""Root Typer application and command-group composition for the CLI.

The per-domain command modules expose ``register_commands(group)`` functions.
``cli.py`` is the single composition entry point: it imports those modules and
registers every command on the groups defined here before exposing the root app.
"""

from __future__ import annotations

from typing import Any, NoReturn

import typer
from typer import _click
from typer._click.core import ParameterSource
from typer.core import TyperArgument, TyperCommand, TyperGroup, TyperOption
from typer.main import _get_param
from typer.models import ParamMeta

import hmcpctl
from hmcpctl.operation_maturity import OperationMaturityError, operation_maturity
from hmcpctl.tool_catalog import CORE_OPERATIONS, TOOL_SECURITY, hold_guarded

from ..call_context import CallContext, calling
from ..operations.logical.holds import HOLD_GUARD
from ..resource_identity import guarding_partitions
from .capabilities import capabilities
from .output import err_console, print_raw, terminal_field, usage_error
from .runtime import GlobalOpts
from .serve import serve
from .tool_mirrors import CLI_TOOL_MIRRORS

_HOLD_ID_OPTION = "hold_id"


def _command_path(ctx: _click.Context) -> str:
    """The command's path below the root, as ``CLI_TOOL_MIRRORS`` keys it."""
    names: list[str] = []
    while ctx.parent is not None:
        names.append(ctx.info_name or "")
        ctx = ctx.parent
    return " ".join(reversed(names))


def _mirrored_tool(ctx: _click.Context) -> str | None:
    return CLI_TOOL_MIRRORS.get(_command_path(ctx))


def _takes_hold_id(tool: str | None) -> bool:
    return tool is not None and hold_guarded(tool, TOOL_SECURITY[tool])


def _warn_non_core(operation: str) -> None:
    try:
        history = operation_maturity(operation).label
    except OperationMaturityError:
        history = "hardware history unavailable (reinstall hmcpctl)"
    message = f"Warning: {operation} is outside the core set - {history}"
    err_console.print(
        terminal_field(message, err=True), markup=False, highlight=False, soft_wrap=True
    )


class CLICommand(TyperCommand):
    """Enrich only known missing-input errors, and run as the registry tool it mirrors.

    A command mirroring a hold-guarded tool takes ``--hold-id``. Every command runs inside
    the call context its mirrored tool would get over MCP (ADR 0193, ADR 0327 Decision 3).
    """

    def get_params(self, ctx: _click.Context) -> list[_click.Parameter]:
        params = super().get_params(ctx)
        if not _takes_hold_id(_mirrored_tool(ctx)):
            return params
        hold_id = _get_param(
            ParamMeta(
                name=_HOLD_ID_OPTION,
                annotation=str | None,
                default=typer.Option(
                    None,
                    "--hold-id",
                    help=(
                        "The hold_id of the external-management hold on the partition, "
                        "when one is placed; a held partition refuses this command without it"
                    ),
                ),
            )
        )
        return [*params, hold_id]

    def invoke(self, ctx: _click.Context) -> Any:
        tool = _mirrored_tool(ctx)
        security = TOOL_SECURITY[tool] if tool is not None else None
        if security is not None and security.operation not in CORE_OPERATIONS:
            _warn_non_core(security.operation)
        hold_id = ctx.params.pop(_HOLD_ID_OPTION, None)
        read = security is not None and security.effect == "read"
        with calling(
            CallContext(
                tool=tool,
                read=read,
                hold_id=hold_id,
                system_partition_write=security is not None
                and security.system_partition_write,
            )
        ):
            return super().invoke(ctx)

    def parse_args(self, ctx: _click.Context, args: list[str]) -> list[str]:
        original = list(args)
        try:
            return super().parse_args(ctx, args)
        except _click.exceptions.MissingParameter as exc:
            opts, _, _ = self.make_parser(ctx).parse_args(original)
            missing = []
            for param in self.get_params(ctx):
                if not (
                    param.required and isinstance(param, TyperArgument | TyperOption)
                ):
                    continue
                value = opts.get(param.name)
                if value is None:
                    value = param.value_from_envvar(ctx)
                if value is None:
                    value = param.get_default(ctx, call=False)
                if not callable(value) and param.value_is_missing(value):
                    missing.append(param.get_error_hint())
            if not missing:
                raise
            raise _click.exceptions.UsageError(
                "Missing required inputs: " + ", ".join(missing), ctx=ctx
            ) from exc


class CLIGroup(TyperGroup):
    """Keep Typer parsing and suggestions, with the CLI's stderr renderer."""

    def parse_args(self, ctx: _click.Context, args: list[str]) -> list[str]:
        try:
            return super().parse_args(ctx, args)
        except _click.exceptions.UsageError as exc:
            self.report_usage(exc)

    def invoke(self, ctx: _click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except _click.exceptions.UsageError as exc:
            self.report_usage(exc)

    @staticmethod
    def report_usage(exc: _click.exceptions.UsageError) -> NoReturn:
        if isinstance(exc, _click.exceptions.NoArgsIsHelpError):
            raise exc
        guidance = ""
        if (
            isinstance(exc, _click.exceptions.NoSuchOption)
            and exc.option_name == "--profile"
        ):
            guidance = "\nPlace root options before the group: hmcpctl --profile NAME GROUP COMMAND"
        usage_error(exc.format_message(), guidance=guidance, ctx=exc.ctx)


class _LparHelpGroup(TyperGroup):
    """Keep LPAR discovery compact when Rich's name column crowds its descriptions."""

    def format_help(self, ctx: _click.Context, formatter: _click.HelpFormatter) -> None:
        if formatter.width < 60:
            return _click.core.Command.format_help(self, ctx, formatter)
        return super().format_help(ctx, formatter)


app = typer.Typer(
    name="hmcpctl",
    cls=CLIGroup,
    help="IBM HMC (Hardware Management Console) MCP server and CLI.",
    no_args_is_help=True,
)

systems_app = typer.Typer(help="Managed systems (Power servers).", no_args_is_help=True)
lpars_app = typer.Typer(
    help="Logical partitions (LPARs).", no_args_is_help=True, cls=_LparHelpGroup
)
adapters_app = typer.Typer(
    help="Virtual adapters (network/storage) on LPARs.", no_args_is_help=True
)
storage_app = typer.Typer(
    help="VIOS storage: volume groups, virtual disks, mappings.", no_args_is_help=True
)
cluster_app = typer.Typer(
    help="Clusters / Shared Storage Pools (logical units).", no_args_is_help=True
)
metrics_app = typer.Typer(
    help="PCM performance/capacity metrics.", no_args_is_help=True
)
network_app = typer.Typer(
    help="Virtual networks / switches / bridges.", no_args_is_help=True
)
templates_app = typer.Typer(
    help="Template library (partition templates).", no_args_is_help=True
)
vios_app = typer.Typer(help="Virtual I/O Servers.", no_args_is_help=True)
console_app = typer.Typer(help="The HMC itself.", no_args_is_help=True)
holds_app = typer.Typer(
    help="Local external-management holds across all agents; no HMC calls.",
    no_args_is_help=True,
)
operations_app = typer.Typer(
    help="Local logical-operation records across all agents and connections; no HMC calls.",
    no_args_is_help=True,
)
jobs_app = typer.Typer(help="HMC jobs.", no_args_is_help=True)
raw_app = typer.Typer(help="Raw REST escape hatch.", no_args_is_help=True)
snapshot_app = typer.Typer(help="Portable LPAR snapshots.", no_args_is_help=True)

app.add_typer(systems_app, name="systems")
app.add_typer(lpars_app, name="lpars")
app.add_typer(adapters_app, name="adapters")
app.add_typer(storage_app, name="storage")
app.add_typer(cluster_app, name="cluster")
app.add_typer(metrics_app, name="metrics")
app.add_typer(network_app, name="network")
app.add_typer(templates_app, name="templates")
app.add_typer(vios_app, name="vios")
app.add_typer(console_app, name="console")
app.add_typer(jobs_app, name="jobs")
app.add_typer(operations_app, name="operations")
app.add_typer(holds_app, name="holds")
app.add_typer(raw_app, name="raw")
app.add_typer(snapshot_app, name="snapshot")

memory_pools_app = typer.Typer(help="Shared memory pools.", no_args_is_help=True)
app.add_typer(memory_pools_app, name="memory-pools")

processor_pools_app = typer.Typer(help="Shared processor pools.", no_args_is_help=True)
app.add_typer(processor_pools_app, name="processor-pools")

report_app = typer.Typer(
    help="Reports surveyed across every configured connection profile.",
    no_args_is_help=True,
)
app.add_typer(report_app, name="report")

config_app = typer.Typer(
    # Not "profile configuration": this group writes two different files. Naming
    # only profiles here would assert the conflation the docs work to refuse, in
    # the surface an operator reaches straight from `serve`'s refusal.
    help="Connection profiles (config.toml) and server access policies "
    "(access-policy.toml).",
    no_args_is_help=True,
)
app.add_typer(config_app, name="config")


def _print_version(value: bool) -> None:
    if value:
        print_raw(hmcpctl.__version__)
        raise typer.Exit()


@app.callback()
def main(
    ctx: typer.Context,
    host: str | None = typer.Option(
        None, "--host", envvar="HMC_HOST", help="HMC hostname or IP"
    ),
    user: str | None = typer.Option(
        None, "--user", "-u", envvar="HMC_USER", help="HMC user"
    ),
    password: str | None = typer.Option(
        None,
        "--password",
        "-p",
        envvar="HMC_PASSWORD",
        help="HMC password",
        hide_input=True,
    ),
    verify_ssl: bool | None = typer.Option(
        None,
        "--verify-ssl/--no-verify-ssl",
        envvar="HMC_VERIFY_SSL",
        help="Verify the HMC TLS certificate",
    ),
    trust_system_store: bool | None = typer.Option(
        None,
        "--trust-system-store/--no-trust-system-store",
        envvar="HMC_TRUST_SYSTEM_STORE",
        help=(
            "When --verify-ssl is on, trust the OS certificate store via truststore. "
            "An explicit SSL_CERT_FILE takes precedence. On by default."
        ),
    ),
    ca_bundle: str | None = typer.Option(
        None,
        "--ca-bundle",
        envvar="HMC_CA_BUNDLE",
        help=(
            "Path to a PEM file with the CA certificate(s) to trust for the HMC TLS "
            "connection. When set and --verify-ssl is on, takes precedence over "
            "SSL_CERT_FILE and --trust-system-store."
        ),
    ),
    cert_fingerprint: str | None = typer.Option(
        None,
        "--cert-fingerprint",
        envvar="HMC_CERT_FINGERPRINT",
        help=(
            "SHA-256 fingerprint (AA:BB:...) of the HMC's TLS certificate to trust. "
            "When --verify-ssl is on, the connection proceeds only if the certificate "
            "matches. --ca-bundle takes precedence."
        ),
    ),
    profile: str | None = typer.Option(
        None,
        "--profile",
        envvar="HMC_PROFILE",
        help="Named profile from ~/.config/hmcpctl/config.toml (or platform equivalent)",
    ),
    version: bool = typer.Option(
        False,
        "--version",
        callback=_print_version,
        is_eager=True,
        help="Show the installed hmcpctl version and exit.",
    ),
) -> None:
    option_names = (
        "host",
        "user",
        "password",
        "verify_ssl",
        "trust_system_store",
        "ca_bundle",
        "cert_fingerprint",
        "profile",
    )
    command_line_options = frozenset(
        name
        for name in option_names
        if ctx.get_parameter_source(name) == ParameterSource.COMMANDLINE
    )
    ctx.with_resource(guarding_partitions(HOLD_GUARD))
    ctx.obj = GlobalOpts(
        host=host,
        user=user,
        password=password,
        verify_ssl=verify_ssl,
        trust_system_store=trust_system_store,
        ca_bundle=ca_bundle,
        cert_fingerprint=cert_fingerprint,
        profile=profile,
        command_line_options=command_line_options,
    )


app.command()(capabilities)
app.command()(serve)
