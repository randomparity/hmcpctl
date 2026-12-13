# ADR 0460: Verify SR-IOV inventory at the Python facade boundary

## Status

Accepted on 2026-12-13 for [#2283](https://github.com/randomparity/hmcpctl/issues/2283#issuecomment-7674633235).

## Context

The [core contract](../workflow/specs/2026-12-11-core-facade-contract-design.md)
requires typed adapter and logical port observations. Existing PCIe readers select rows
before the caller can check competing identities. Assignment and creation prechecks
already depend on these readers. A logical port can have a known adapter and logical
ID while its physical parent remains unknown.

## Decision

Use a private Python adapter to validate complete SSH observations before filtering.
Share the SSH commands, bounded transport, [read admission](0183-sriov-read-envelope-from-captures.md)
and PCIe result models. Preserve current domain behavior. Keep a logical port with
`physical_port_id=None` when the parent evidence is absent. If the port could match
the requested physical filter, raise `HMCCLIError`. Reject contradictory evidence
even when a narrower selector would hide it.

## Consequences

Python callers can inspect unresolved rows and retry without a physical filter.
They can receive an error where an application reader returns a subset.
Changes to the captured inventory grammar must consider both paths. Reading a
port does not reserve it or authorize a subsequent change.

## Considered & rejected

- **Return existing domain results directly.** verified: at `a481c8dcf`,
  `src/hmcpctl/ssh/sriov.py:133–141` discards other port classes and
  `src/hmcpctl/operations/virtualization/pcie.py:1313–1328` requires a unique
  physical parent for each selected unconfigured port.
- **Tighten validation for all callers.** judgment: changing creation prechecks
  alongside a library read makes the behavior change harder to isolate.
- **Reject unresolved rows outright.** judgment: this loses a usable logical ID
  even when the caller requests the whole adapter.
