# Check inventory on one approved system

## Goal

Give the operator a standalone comparison for the seven named-system reads
in [#2651][scope] under #2634. Discovery crosses system boundaries. Child
inventory stays on the approved system. The fleet procedure is separate.

## Global Constraints

Python >=3.11 with the repository lock, macOS arm64 locally and Linux amd64
Python 3.11–3.15 in CI. Keep names exact and compare UUIDs with resource_uuid_key.
No new dependencies, product changes, shared runner, live execution or release credit.

## Decision

One script owns comparison and reporting. Existing profile resolution, SSH,
REST, identity and ownership readers retain their callers and contracts.

1. Require prior discovery approval, an existing profile, exact endpoint host
   with an explicit profile port, exact system name and UUID. Check clean Git
   identity and the local facade. Reject conflicting overrides and unsafe
   profile settings before connecting, following the fleet procedure.
2. Match the unique operating system in native discovery, REST summaries and
   system.get detail. Inspect decoded summaries before lookup because a
   renamed summary can otherwise select the approved UUID and disappear
   behind a matching detail. Require detail metadata to reject sparse fallback.
3. Read native partition UUID, name, ID, role, state and description using
   the approved system name. Require guests and VIOS. Match complete scoped
   lpar.list and vios.list membership by UUID with names, roles, IDs,
   parent and state. Check lpar.get and lpar.get_state per guest. Require
   exact native descriptions and consistent advisory ownership including
   owner and caller in lpar.list_ownership. Refuse ambiguous stamps.
4. Reuse the product's scoped feed reader for selected guest evidence hidden
   by the quick state result. For example, a renamed guest in the state lookup
   can otherwise yield the expected quick state. Check that selected guest,
   without counting unrelated siblings during lookup. Optional profile
   enrichment does not contribute to inventory approval.
5. Match the complete network.list_switches set by exact native name and
   known VEB or VEPA mode on the approved parent. The scoped product reader checks REST-only
   numeric ID and UUID uniqueness and supplied links. See the IBM
   [command][switch] and [switch fields][fields] and the captured
   `tests/fixtures/live/rest-virtual-switch-feed.json`. Require compatible
   firmware and a nonempty switch set. A synthetic lab cannot establish this.

## Success

Emit one private-safe result per operation with commit and cleanup. Exit
successfully only on seven passes. Stop on disagreement, uncertainty or
interruption. Exercise the real facade in two synthetic labs with external
I/O mocked, including omissions, a foreign guest and absence of resource writes.

## Failure model

- **Actors and deployments** — Approved local operator with full visibility
  on a stable compatible HMC. CI and development use offline tests.
- **Invariants and assets** — Discovery authority, selected system, complete
  inventories, ownership accuracy, equipment privacy and read-only behavior.
- **Accepted failure classes** — Incompatible or sparse data can cost a missed
  check. Sequential observations cannot reveal a change between samples or
  shared omissions. A lost logoff may leave a session until timeout (ADR 0028).
- **Covered elsewhere** — The product owns general protocol parsing, optional
  profile reads and session handling. The operator owns live authorization
  and recovery. #2643 and #2279 own checklist and qualification.

## Threat model

- **Boundary inventory** — Add local arguments and profile selection,
  native and REST observations and terminal results. Widen no product boundary.
- **Actor model** — Trust local Git, Python, the clean checkout, operator,
  reviewed credentials, SSH route and HMC. Arguments and replies may be wrong.
- **Control per boundary** — Exact approval inputs and trust checks, quoted
  system selector, bounded native output, scoped facade reads, independent
  comparisons and fixed results without raw diagnostics.
- **Out of scope** — Compromise of the operator host or management console
  invalidates the trusted observations themselves.

[scope]: https://github.com/randomparity/hmcpctl/issues/2651#issuecomment-8227792629
[switch]: https://www.ibm.com/docs/en/power11/9824-22A?topic=commands-lshwres
[fields]: https://www.redbooks.ibm.com/redbooks/pdfs/sg248242.pdf#page=76
