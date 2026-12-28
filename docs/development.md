# Development

[Documentation index](index.md) · [Contributing](../CONTRIBUTING.md)

## Stack

- **Python ≥3.11**, managed with [uv](https://docs.astral.sh/uv/). The project supports every
  stable, non-EOL CPython release at or above that floor.
- **MCP server**: [FastMCP](https://gofastmcp.com/) (stdio or streamable HTTP)
- **CLI**: [Typer](https://typer.tiangolo.com/) + Rich tables
- **REST transport**: httpx (async), XML parsed with defusedxml
- **CLI passthrough**: [asyncssh](https://asyncssh.readthedocs.io) — tools that
  shell out to HMC CLI commands (`lssyscfg`, `lshwres`, `chsyscfg`, ...) over
  SSH

## Setup

From a source checkout, run `just setup` to install the locked development environment
and repository hooks. Use `uv run --no-sync` before CLI commands in this environment.
See [Contributing](../CONTRIBUTING.md) for the full change and verification workflow.

## Internal tool handlers

LPAR tool handlers take the partition selector first. Pass system, connection and HMC
profile selectors by keyword, for example
`hmc_get_lpar("partition", system_name_or_uuid="system", profile="configured-profile")`.
A required system selector remains required. When the leading partition filter is optional,
required companion arguments are keyword-only, including logical-operation request IDs.
Saved-profile operations take the HMC client first, then the partition selector;
the required system selector is keyword-only.
These Python handlers are pre-release module APIs; `hmcpctl.api` is the stable library facade.

## Testing

### 1. Unit tests (no HMC needed)

The client and XML parser are tested against an HMC mocked with
[respx](https://lundberg.github.io/respx/) — no real hardware required. The
default command reports only the configured test and coverage result:

```bash
just test
# test: passed; configured coverage gate passed
```

Use `just test-verbose` for native pytest diagnostics and missing-lines coverage.

Verification requires waitable child exit statuses. If a launcher ignores
`SIGCHLD`, restore its default handling before launching `just` or `uv`.
Serial execution cannot recover exit statuses discarded by that signal policy;
the test runner refuses to start verification in this environment.

CI distributes each supported Python version across
[five groups](workflow/agent-operations.md#what-a-green-just-verify-does-not-cover)
called `domain`, `application`, `unit`, `cli-integration`, and `tooling`.
Shared fixtures still require the application dependencies. To run the application
group locally, use the following command.

```bash
just test-group application
```

A group retains branch data in `.coverage`, JUnit results in
`dist/test-results.xml`, and phase timings. Its success reports **combined
coverage pending**. The per-version CI verification check requires successful
producers and all five matching artifacts before enforcing the unchanged 90.5%
coverage floor, running smoke/build checks and retaining a wheel. Failed,
skipped, cancelled or malformed inputs cannot produce a green verification.
`just test` and `just verify` remain complete standalone local commands.

### 2. MCP protocol smoke test (no HMC needed)

Verifies the MCP handshake in process with a real FastMCP client and reports
the exposed tool count:

```bash
just smoke
# Connected. <N> tools exposed.
```

The count is what a client's `tools/list` carries: the primary catalog the policy admits
(ADR 0330). Use `just smoke-verbose` to list those tools; the generated
[tool reference](tools/index.md) covers the whole registry.

### 3. Live check against a real HMC

Follow [live hardware access](live-testing.md) and obtain operator approval first.
With credentials configured, `console info` makes one Logon request and one
ManagementConsole GET.

```bash
hmcpctl console info
hmcpctl systems list      # should print a table of your Power servers
```

If `console info` prints the HMC version, auth, TLS and the session
lifecycle all work; everything else uses the same path.

## Layout

```
src/hmcpctl/
  *.py              # package-level modules and composition roots
  api.py             # connection, inventory, job, lifecycle and installation facade
  config.py          # TOML profiles, environment values, and CLI configuration
  errors.py          # shared HMC error hierarchy
  resource_identity.py # managed-system, LPAR, and VIOS selector resolution
  audit/             # audit records and non-blocking diagnostic transport
  authorization/     # access policy plus dispatch-time scope enforcement
  client/            # HMCClient transport, response parsing, and domain mixins
  documents/         # domain XML request builders and common envelopes
  jobs/*.py          # job outcome normalization, polling, and request builders
  operations/        # presentation-neutral workflows and authorization policy
    affinity/, inventory/, lpar/, metrics/, storage/
    systems/, templates/, updates/, users/, vios/, virtualization/
                    # domain workflows; see each package for its resource scope
  server_tools/      # MCP adapters: inventory, lpar, metrics, storage, systems,
                     # templates, users, vios, and virtualization
  cli_commands/      # Typer adapters: config, jobs, lpar, metrics, storage, systems,
                     # vios, and virtualization
  snapshots/         # portable LPAR snapshots and affinity assessment
  ssh/*.py           # asyncssh transport and resource-specific HMC CLI commands
  tool_registry.py   # local MCP tool collection and registration
  tool_security.py   # shared tool security records and vocabulary
  _app.py            # FastMCP factory and shared execution helpers
  server.py          # MCP composition, startup validation, and serving bootstrap
  cli.py             # CLI registration aggregator
tests/           # pytest + respx, no real HMC needed
scripts/         # repository guardrails, generators, test runners, smoke checks,
                 # and read-only capture tools
```

## Notes on the HMC API

- Auth: `PUT /rest/api/web/Logon` with a LogonRequest XML body returns an
  `X-API-Session` token, sent as a header on every subsequent call;
  `DELETE /rest/api/web/Logon` logs off.
- Resources are Atom feeds of vendor media type
  `application/vnd.ibm.powervm.uom+xml; type=<ResourceType>`.
- `.../quick/<Property>` returns a single property cheaply;
  `.../search/(<Property>==<Value>)` filters server-side.
- State changes are asynchronous **jobs**: POST a JobRequest to
  `/rest/api/uom/<Type>/<uuid>/do/<Operation>`, then poll
  `/rest/api/uom/Job/<job-uuid>`.

## Releasing

A release is an annotated Git tag; the build derives the package version from it
([ADR 0250](adr/0250-git-derived-versions-with-hatch-vcs.md)). Nothing is published
to a package index, so the tag is what a consumer pins; the [README](../README.md#install)
shows the form.

Versions are semver. The tag is `vX.Y.Z`, and the GitHub release is titled
`hmcpctl X.Y.Z (<short-sha>)`, where `<short-sha>` is the tag commit's
`git rev-parse --short` ID. A build of the tag reports `X.Y.Z`; a build N commits later
reports `X.Y.(Z+1).devN+g<sha>`, with a `.dYYYYMMDD` marker when tracked files are
modified. Use `## [X.Y.Z] - YYYY-MM-DD` for the candidate changelog and label the
date as preparation immediately below it. The published release records the release date.

Release policy is [ADR 0454](adr/0454-consumer-driven-release-verification.md):
verify the fixed consumer core on hardware at the exact annotated tag commit and
publish its filtered matrix. History describes past observations without closure
currency or age decay. Ordinary development does not require live reruns.

### Core release sequence

**Hardware qualification is on hold.** The previous release runner has been
retired. Do not tag or publish until an approved procedure demonstrates the
required behavior on the exact candidate. The offline checks below still apply.

#### Scope

The accepted core table in [ADR 0454](adr/0454-consumer-driven-release-verification.md)
at the selected candidate is canonical. There is no second committed claims catalog.
The release epic names the consumer contract and immutable candidate. The operator
owns hardware execution, changelog, tag and release.
Before candidate selection, finish the documentation, packaged data and required dependency
maintenance, including the [coupled dependency bump](../CONTRIBUTING.md#coupled-dependency-bumps).

#### Freeze

Freeze core code and shared behavior from candidate selection until the tag is pushed.
Unrelated main-branch work does not move that candidate. A repository edit that must ship
requires a new candidate and new authorization/evidence, including a documentation edit.
History appended after the run names the original SHA and does not qualify its own commit.

#### Evidence gate

Follow [live hardware access](live-testing.md). Require explicit authorization
for the hardware and effects, independent checks of the initial and final state,
and successful recovery. Keep raw results private. Each core operation needs
evidence of its required outcomes at the candidate SHA. Missing, failed, skipped
or partial checks leave qualification open. Offline tests, historical observations
and read-only captures cannot satisfy this gate.

#### Docs and changelog

Finish these before selecting the final candidate. The release changelog states the
intended consumer core and lists concrete known issues and non-core
hardware-history states. Keep the itemized Keep a Changelog categories. Existing releases'
historical notes remain historical. Implementation scope alone grants no hardware claim.
After successful exact-SHA qualification, the release notes add the **Verified** core
results and final matrix link. Keep those future results out of the frozen candidate's
changelog. Publishing release notes does not require changing that candidate.
No per-PR hardware-evidence or verification update is required.

#### Tag and release

The operator alone creates the annotated tag at the exact successfully tested candidate
and separately authorizes publication. Green CI and ordinary `just verify` are offline
prerequisites. Neither contacts an HMC nor replaces the external exact-SHA matrix.
Before pushing the local tag, require `git rev-parse 'vX.Y.Z^{commit}'` to equal the
tested full SHA from the qualified coverage. Use a detached checkout of that tag and
require `git status --porcelain --untracked-files=all` to print nothing. Run the following
offline checks.

```sh
uv run --no-sync pytest tests/unit/test_changelog.py --no-cov
just build
test -f dist/hmcpctl-X.Y.Z-py3-none-any.whl
test -f dist/hmcpctl-X.Y.Z.tar.gz
uv run --no-sync python tests/validate_release_artifacts.py dist .
```

Substitute the exact release version for `X.Y.Z`. The named artifacts must exist and
the validator requires exactly one wheel and sdist with matching filename/metadata
versions. A `.dev` or local `+` version fails these expected-name checks. The changelog
test can validate the new release heading only after the local tag exists (ADR 0250).
Do not push the tag until all offline checks pass.
Publish the filtered matrices with the release, keeping authorization, raw results,
baselines and child logs private. Do not move the tag to a later evidence commit.

## Measuring test effectiveness with the local mutation pilot

Use the repository's Python 3.11 development environment. Commit the source and
tests you want to measure before running these commands.

```sh
just setup
just mutation-pilot
```

The recipe measures string wrapping and case changes in the target-scope and
client response-parsing modules using their focused tests and caller tests.
It runs pytest serially from a temporary snapshot of HEAD. Each module must
pass with its original source, fail a separately seeded test, and produce a
test-determined outcome for at least one generated mutation.

The JSON report at `build/mutation-pilot.json` records the source revision in `tested_commit`,
versions, test nodes, control results, per-module elapsed time and each
mutant outcome. A survivor includes its source diff. A mutant that fails
during module import is recorded as an error, and the runner rechecks the
restored original. A pytest infrastructure error makes the module incomplete. The runner updates the
report atomically after controls and mutants. Inspect each module's
`complete` field before interpreting an interrupted run. A timeout applies
to an individual pytest invocation after 120 seconds. Run the same recipe
at the recorded commit to regenerate the measurement.

The [first measured baseline](workflow/mutation-pilot-baseline.json) records
57 target-scope mutants in 125.3 seconds and 9 client-parser mutants in
14.4 seconds on Python 3.11.15 with mutmut 3.10.0.
