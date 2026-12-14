# hmcpctl

Manage IBM Power systems from your terminal or an AI assistant. hmcpctl connects
to the IBM Hardware Management Console (HMC) to inventory systems, inspect LPARs
and VIOS partitions, manage resources, and run lifecycle operations.

Use it as a CLI, an MCP server, or a [Python library](https://github.com/randomparity/hmcpctl/blob/main/docs/python-api.md).
MCP access policies control which tools, connections, and targets an assistant can use.

## Install

Requires **Python ≥3.11**.
The project supports every stable, non-EOL CPython release at or above that floor.

If you are upgrading from the former `hmc-mcp` package, first follow the
[clean-cutover procedure](https://github.com/randomparity/hmcpctl/blob/main/docs/configuration.md#clean-cutover-from-the-former-name).

### Until the first project release on PyPI

Check the [published releases](https://github.com/randomparity/hmcpctl/releases) first.
**Use the v0.3.0 examples below only after publication.** Until then, replace
`v0.3.0` with `v0.2.0` in each command or dependency and follow the README from
that tag. The older release has a smaller Python API and a different MCP tool list.

For the CLI and MCP server, use [uv](https://docs.astral.sh/uv/) with the app extra:

```bash
git clone --branch v0.3.0 https://github.com/randomparity/hmcpctl.git
cd hmcpctl
uv tool install --python 3.11 '.[app]'
hmcpctl --help
```

If your shell cannot find `hmcpctl`, run `uv tool update-shell` and open a new
terminal. For development, use [the contributor setup](https://github.com/randomparity/hmcpctl/blob/main/CONTRIBUTING.md).

For the Python library, pin a published tag in your project's dependencies.
Use the following v0.3.0 pins after publication.
The [Python library guide](https://github.com/randomparity/hmcpctl/blob/main/docs/python-api.md) describes the API compatibility contract.

```toml
dependencies = ["hmcpctl @ git+https://github.com/randomparity/hmcpctl@v0.3.0"]
```

With uv, `uv add --raw "hmcpctl @ git+https://github.com/randomparity/hmcpctl@v0.3.0"`
records the Git dependency in your published metadata. Without `--raw`, uv records the source
in `[tool.uv.sources]`, which other installers cannot use.

### From the first project release on PyPI

Install the Python library in your virtual environment:

```bash
pip install hmcpctl
```

For the CLI and MCP server, choose one of these app-extra installs:

```bash
pip install 'hmcpctl[app]'       # in your virtual environment
uv tool install 'hmcpctl[app]'   # as an isolated command-line tool
```

## Configure

You need network access to an HMC and an HMC account with permissions for your
intended operations. The project targets HMC V8–V11; individual operations have
[version and firmware limits](https://github.com/randomparity/hmcpctl/blob/main/docs/compatibility.md).
The [0.3.0 core contract][030] covers 45 operations for managing an LPAR
from inventory through deletion.
Check the published release matrix for hardware results at the exact tag commit.

[030]: https://github.com/randomparity/hmcpctl/blob/main/docs/compatibility.md#the-030-core-contract

For one HMC, set the connection environment in your shell:

```bash
export HMC_HOST=hmc.example.com
export HMC_USER=admin
export HMC_VERIFY_SSL=true
```

Set `HMC_PASSWORD` through your shell or secret manager before running commands.
Replace the example host and user with your own. TLS verification requires the
HMC's certificate to be trusted: through the operating-system store, `HMC_CA_BUNDLE`,
`SSL_CERT_FILE`, or a pinned `HMC_CERT_FINGERPRINT`; see
[TLS trust](https://github.com/randomparity/hmcpctl/blob/main/docs/configuration.md#tls-trust). Verification is off by default if
`HMC_VERIFY_SSL` is omitted, which exposes credentials to interception.

Check the connection:

```bash
hmcpctl console info
```

This prints HMC information after a successful logon. Some operations also use
SSH; see [configuration](https://github.com/randomparity/hmcpctl/blob/main/docs/configuration.md)
for SSH credentials, TOML profiles, friendly nicknames, and connection precedence.
For multiple consoles, start with `hmcpctl config init` and edit the file it prints.

## CLI quick start

Explore your systems and partitions:

```bash
hmcpctl systems list
hmcpctl systems health --json
hmcpctl lpars list --system <system-uuid>
hmcpctl lpars show <lpar-uuid>
hmcpctl vios list
```

Commands for operations outside the consumer core, such as `systems health`,
write one warning to stderr with the operation's hardware history. JSON stays
on stdout. Core commands and commands without an operation mapping are silent
about hardware history. Run `hmcpctl capabilities` to inspect the recorded states.

Use UUIDs from the inventory output to identify resources. To change an LPAR,
for example:

```bash
hmcpctl lpars modify <lpar-uuid> --mem 16384 --procs 2.0
hmcpctl lpars power-on <lpar-uuid>
```

Memory is in MiB; power-on asks for confirmation. HMC permissions and operation
guards still apply. MCP access policies apply only to the MCP server; shell
commands run under your HMC credentials.

Use `hmcpctl --help` or `hmcpctl lpars --help` to explore.
The [CLI guide](https://github.com/randomparity/hmcpctl/blob/main/docs/cli.md)
covers storage, adapters, snapshots, provisioning, and job output.

## MCP quick start

Create `access-policy.toml` in the platform's hmcpctl configuration directory:

- Linux: `~/.config/hmcpctl/` (or `$XDG_CONFIG_HOME/hmcpctl/`)
- macOS: `~/Library/Application Support/hmcpctl/`
- Windows: `%APPDATA%/hmcpctl/`

Create the directory if needed. For an initial read-only server, add this policy
to the file, preserving any policies already there:

```toml
[[policies.readonly.grants]]
effects = ["read"]
connections = ["<default>"]
targets = "all-targets"
```

This permits read tools across the default HMC. Read tools can also disclose
local profile and policy metadata; see the
[policy scope guide](https://github.com/randomparity/hmcpctl/blob/main/docs/mcp-server.md#what-the-policy-does-not-bound).

With the connection environment above available, start the server over stdio:

```bash
hmcpctl serve --access-policy readonly
```

An MCP client normally launches this process for you. For clients that use an
`mcpServers` configuration, add:

```json
{
  "mcpServers": {
    "hmc": {
      "command": "hmcpctl",
      "args": ["serve", "--access-policy", "readonly"],
      "env": {
        "HMC_HOST": "hmc.example.com",
        "HMC_USER": "admin",
        "HMC_PASSWORD": "<HMC-password>",
        "HMC_VERIFY_SSL": "true"
      }
    }
  }
}
```

Replace the placeholders and use your client's secret handling if available.
If it cannot find the executable, use its absolute path from `uv tool dir --bin`.
The client process must have access to the policy file, and its environment must carry the
TLS trust settings you chose above ([TLS trust](https://github.com/randomparity/hmcpctl/blob/main/docs/configuration.md#tls-trust)).

The server lists the [core tools](https://github.com/randomparity/hmcpctl/blob/main/docs/tools/index.md#listed-by-default)
the policy permits. This read-only policy lists tools such as `hmc_list_systems`,
`hmc_list_lpars` and `hmc_inspect_lpar`. Call the unlisted `hmc_search_tools` by
name to find other permitted tools, such as `hmc_fleet_health`. Call them by name
as well, since this policy withholds `hmc_invoke_tool`. The
[logical LPAR workflow](https://github.com/randomparity/hmcpctl/blob/main/docs/mcp-server.md#logical-lpar-workflow)
uses both listed and unlisted tools.

Try asking: “List my managed Power systems and their partitions.”
Call `hmc_effective_permissions` by name to inspect the active policy.

An access policy is required. For broader permissions, migration from older
deployments, audit logging, and HTTP setup, see the
[MCP server guide](https://github.com/randomparity/hmcpctl/blob/main/docs/mcp-server.md).
HTTP is unauthenticated: keep it on loopback or put an authenticated proxy in front.

## Documentation

- [Documentation index](https://github.com/randomparity/hmcpctl/blob/main/docs/index.md) — guides and reference.
- [MCP tool reference](https://github.com/randomparity/hmcpctl/blob/main/docs/tools/index.md) — available tools, their effects, and one-line summaries.
- [Environment variables](https://github.com/randomparity/hmcpctl/blob/main/docs/environment-variables.md) — all connection and operation settings.
- [Operation details](https://github.com/randomparity/hmcpctl/blob/main/docs/operations.md) — selectors, units, limits, and firmware-specific behavior.
- [Development guide](https://github.com/randomparity/hmcpctl/blob/main/docs/development.md) — stack, testing, source layout, and HMC API internals.

## Contributing, security, and license

See [Contributing](https://github.com/randomparity/hmcpctl/blob/main/CONTRIBUTING.md) for the development and pull-request path.
Report suspected vulnerabilities through the private channel in the
[Security policy](https://github.com/randomparity/hmcpctl/blob/main/SECURITY.md). This project is available under the [License](https://github.com/randomparity/hmcpctl/blob/main/LICENSE).
