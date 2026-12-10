# Canonical cross-domain helper imports

Issue [#2185](https://github.com/randomparity/hmcpctl/issues/2185).
Scope `q2185-762f1290`. Baseline `4adc6419d9e8`. Full spec, M/250, iterating review.

## Problem and scope

Before PyPI publication, replace the private spellings of the issue's nine symbols
at their owners and migrate their callers together. Other private imports, the domain
exception hierarchy, TLS policy, the stable API, and package layering changes have
separate scope. This change preserves the existing owners and security controls.

## Design

| Existing symbol | Canonical definition | Consumers |
| --- | --- | --- |
| `ssh.lpar._CreationMemorySubmissionError` and `_LayoutCreateSubmissionError` | `CreationMemorySubmissionError` and `LayoutCreateSubmissionError` in `ssh.lpar` | SSH submission, LPAR creation and memory reconciliation, VIOS creation |
| `client.client_parse._parse_feed` | `parse_hmc_feed` in `client.client_parse` | REST client feed readers, LPAR decommission, fixtures and media inventory patch target |
| `client.client_contracts._reject_over_long_path_value` | `reject_over_long_path_value` in `client.client_contracts` | Client core, discovery, users, update services and path safety tests |
| `resource_identity._hosts_partition` | `hosts_partition` in `resource_identity` | Resource identity and LPAR/VIOS ownership |
| `ssh.ethernet._set_ethernet_adapter` | `set_ethernet_adapter` in `ssh.ethernet` | Network update operation and SSH boundary tests |
| `operations.virtualization.adapters._validate_network_update_target` | `validate_network_update_target` in `operations.virtualization.adapters` | Network update operation, CLI and MCP entry points |
| `_operator_file._link_target` and `_parents` | `read_checked_link_target` and `open_checked_parent` in `_operator_file` | Checked file reads, direct SSH key loading, ST42 reservation journal |

Keep one definition per symbol. Update imports, local uses, type annotations and patch targets
in production, procedure scripts and tests. Keep `parse_hmc_feed` as the contextual wrapper
around `xmlutil.parse_feed`, which remains callable through its current raw parser contract.
The checked parent helper accepts an absolute file path and returns a descriptor owned by
the supplied exit stack. The checked link helper accepts a name relative to that descriptor
and runs the existing link trust and identity checks.

Document the current `hmcpctl.client.core.HMCVerifySSLDefaultWarning` class and a Python
warning filter applied before client construction. ADR 0224 governs when it is emitted.
ADR 0118 governs the facade, which keeps its existing six exports. Duplicating a validator
at an entry point would let its policy diverge. Moving the helpers to a new common module
would change dependencies without resolving a distinct ownership problem. Promoting the
symbols at their current owners preserves the behavior and dependencies.

## Global constraints

- Python >=3.11. Preserve the declared hosted Python 3.11–3.15 amd64 matrix.
- Keep dependency pins, declared platforms, and the stable Python facade.
- Use explicit owning-module imports for migrated symbols and the existing lock and guardrails.
- Verify with mocks, local filesystem fixtures, and local MCP smoke.

## Success

- The old names disappear from executable source, procedure callers, and test patch targets.
- Targeted tests preserve contextual parse errors, request bounds, scope checks, SSH writer
  validation and refusal handling, and operator-file traversal across the affected callers.
- The documented warning category is the category emitted when the TLS field default applies,
  and the facade export and identity tests pass.

## Failure model

- **Actors and deployments** — Core library consumers, local CLI and procedure operators,
  MCP clients and the HMC responses those deployments handle.
- **Invariants and assets at stake** — Import graph, canonical error and warning identities,
  redacted refusal data, connection and request validation and operator-file boundaries.
- **Accepted failure classes** — A consumer importing one of the pre-release private names will
  need the replacement spelling. Established validation refusals remain the expected outcomes.
- **Covered elsewhere** — Exception taxonomy (#2182), client and TLS split (#2189), catalog
  layering (#2188), stable facade and TLS defaults (#2180, ADRs 0118 and 0224).

## Threat model

- **Boundaries** — HMC feeds and error bodies, caller-controlled selectors and path values,
  native Ethernet requests, and local operator-file path traversal. These are existing
  boundaries with the same reachable callers.
- **Actors** — HMC response authors, CLI or MCP argument providers, and local accounts that
  can change untrusted file entries. Existing dispatch, authorization, and ACL trust apply.
- **Controls** — Preserve XML parsing and cause/context tagging, path limits before use,
  adapter identity and command validation, refusal-code salvage with body/chain redaction,
  and descriptor-scoped permissions, bounds and mount/identity checks.
- **Excluded threats** — Changes to HMC authentication, TLS defaults, authorization policy
  or local filesystem trust policy belong to their existing owners.
