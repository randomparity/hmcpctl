# Python library

[Documentation index](index.md)

Until the first project release on PyPI, pin a [release tag](../README.md#install) in
your project's dependencies. To install from a local checkout into your application's
virtual environment:

```bash
uv pip install /path/to/hmcpctl
```

From the first project release on PyPI, install the library into a virtual environment with
`pip install hmcpctl`. For the CLI and MCP server in that environment, use
`pip install 'hmcpctl[app]'`. For a standalone command, use `uv tool install 'hmcpctl[app]'`.

The bare package includes the connection boundary. The `app` extra is needed
only for the CLI and MCP server. Configure the
[HMC environment variables](environment-variables.md) before connecting.

## Stable connection API

`hmcpctl.api` has exactly six stable names: `HMCClient`, `HMCConfig`,
`ConfigError`, `HMCError`, `HMCTransportError`, and
`TLSVerificationDisabledWarning`. Entering the client’s async context authenticates
automatically, and exiting it logs off and closes the transport.

```python
import asyncio

from hmcpctl.api import HMCClient, HMCConfig


async def main() -> None:
    async with HMCClient(HMCConfig()) as hmc:
        assert hmc.is_logged_on


asyncio.run(main())
```

Only `HMCClient.__init__`, `__aenter__`, `__aexit__`, `is_logged_on`, `logon`,
and `logoff` are stable client lifecycle members. Inherited REST methods are
callable but unsupported. The distribution ships a PEP 561 `py.typed` marker,
so type checkers read this contract's annotations.

## TLS default warning

When `HMCClient(HMCConfig())` takes `HMC_VERIFY_SSL=false` from the field default,
client construction emits `HMCVerifySSLDefaultWarning` to flag the change to
`true` planned for 1.0. See
[ADR 0224](adr/0224-cert-fingerprint-and-verify-ssl-default-migration.md).

To suppress this category, install the filter before constructing the client.

```python
import warnings

from hmcpctl.client.core import HMCVerifySSLDefaultWarning

warnings.filterwarnings("ignore", category=HMCVerifySSLDefaultWarning)
```

## Domain operations

Operations and operation-specific models live in their owning domain modules.
They remain available for pre-release consumers that explicitly choose those
imports, but they are not compatibility promises. For example:

```python
from hmcpctl.operations.inventory.capacity import fetch_capacity_report

report = await fetch_capacity_report(hmc)
```

The consumer-facing domain leaves declare their exports in `__all__`. A star import
selects those names. Existing explicit imports continue to resolve.

This distinction keeps the stable facade small while allowing the operation
modules to evolve independently. See [ADR 0118](adr/0118-core-library-facade.md).
