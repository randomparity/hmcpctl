# Check an approved HMC fleet

## Goal

For #2650 under #2634, check `system.list` and `capacity.report` on one
HMC independently of the named-system check. Follow #2630 and the
[operator procedure](../../live-testing.md). The [decision][scope] limits
inventory to membership and operating state, and capacity to membership,
configurable and available memory and processing units.

## Global Constraints

Python >=3.11 with the repository lock, macOS arm64 locally and Linux amd64
Python 3.11–3.15 in CI. Use exact names and resource_uuid_key for comparisons.
No new dependencies, product changes, shared runner, CI hardware access or release credit.

## Decision

One standalone Python script owns the comparison. Keep the profile,
transport, UUID handling and protocol readers with their current owners.
No caller migration or replacement is needed.

1. Require a clean deployed checkout and local facade. Check the prior
   fleet approval flag, existing profile, explicit endpoint and enabled TLS
   and SSH verification flags before contacting either service.
2. Take one independent native inventory with `lssyscfg -r sys`. Require a
   nonempty operating fleet, distinct UUIDs and unique usable names.
3. Compare `api.list_systems` to that inventory. Require matching UUID/name
   pairs, operating state and detail evidence. Empty detail can otherwise
   appear as a summary-only snapshot in `_api_inventory.py:234–260`.
4. Compare `api.fetch_capacity_report` membership separately. For each
   system compare configurable and currently available memory and processor
   units with fresh native `lshwres` system reads. Comparing by identity
   catches errors that cancel out in an aggregate. Leave partition counts
   and assigned figures outside the decision.
5. Check the product's decoded system summaries during both operations.
   For example, if only the capacity summary adds a disconnected system,
   the facade drops it at `_api_inventory.py:335–341`. Both final lists
   and even separate surrounding samples could agree. Compare that same
   summary with the native fleet, without reparsing REST responses.

## Native evidence

Use unique user-defined selectors and field order per IBM's [HMC command][hw].
Compare integer memory directly in the facade's MiB convention and decimal
processor units. Use current availability, which can differ from pending
values in [IBM's example][cpu]. IBM lists the [system memory fields][mem]
and [HMC units][units]. Require a compatible lab and verify the field meanings
privately before use. Offline fixtures cannot establish firmware compatibility.

## Success

Both operations pass only with their respective agreements. A failed or
interrupted check stops the run. Emit a short result per operation, including
commit and cleanup, with no raw output. Test through the real facade in two
synthetic labs, including an omitted member, inconsistent figures, local
refusal and interrupted reads. Confirm exact targets and absence of mutations.

## Failure model

- **Actors and deployments** — Local approved operator with full visibility
  on a stable HMC. CI and development use mocked I/O only.
- **Invariants and assets** — Fleet authorization, no resource writes,
  independent identities and totals, private equipment data and credentials.
- **Accepted failure classes** — Conservative refusal on unsupported selectors
  or incomplete readings costs a missed check. Sequential samples cannot
  detect unobserved changes or a shared omission by both trusted interfaces.
  A lost logoff can leave a session until timeout under ADR 0028.
- **Covered elsewhere** — Protocol semantics and session handling belong to
  the product. Operators own prior approval and recovery. #2643 and #2279
  own checklist and qualification.

## Threat model

- **Boundaries** — Add local arguments and profile selection, SSH inventory
  and capacity observations, facade results and terminal output. Widen none.
- **Actors** — Trust the operator, stable checkout, local Git and Python,
  reviewed profile, route and authenticated HMC. Inputs and replies can be wrong.
- **Controls** — Reject overrides, mismatched hosts and disabled verification.
  Limit native output and selectors, quote names, require unique matching
  evidence and convert errors and logs to fixed public results.
- **Out of scope** — A compromised operator machine or HMC could fabricate
  evidence. Neither is an independent witness against its own compromise.

[scope]: https://github.com/randomparity/hmcpctl/issues/2650#issuecomment-8226121424
[hw]: https://www.ibm.com/docs/en/power11/9824-22A?topic=commands-lshwres
[cpu]: https://www.ibm.com/support/pages/hscl03f5-hsce2210-and-hscl0637-errors-due-pending-and-current-values-out-sync
[mem]: https://www.ibm.com/docs/en/power8/8408-44E?topic=commands-ivm-lshwres-command
[units]: https://www.ibm.com/docs/en/power11/9856-42H?topic=commands-lslparutil
