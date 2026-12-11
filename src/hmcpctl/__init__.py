"""hmcpctl: MCP server and CLI for the IBM HMC REST API."""

import sys


def __getattr__(name: str) -> str:
    """Resolve package metadata only when a caller requests the version."""
    if name == "__version__":
        from importlib.metadata import version

        return version("hmcpctl")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def main() -> None:
    """Run the CLI through the console script or the module entry point."""
    from hmcpctl._dependency_warnings import silence_dependency_import_warnings

    silence_dependency_import_warnings()
    try:
        from hmcpctl.cli import app
    except ModuleNotFoundError as error:
        if error.name not in {
            "typer",
            "rich",
            "fastmcp",
            "mcp",
            "mcp_types",
            "uvicorn",
        }:
            raise
        print(
            'The CLI requires the app extra. Run pip install "hmcpctl[app]"',
            file=sys.stderr,
        )
        raise SystemExit(2) from None

    app()
