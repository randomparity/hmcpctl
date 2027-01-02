# Empty detail reply for an operating system

## Problem

`list_systems` and `get_system` read a summary, then the detail of each system the summary
reports as operating. When that detail reply is empty, `_system_snapshot` returns the
summary alone. The caller cannot tell it from complete inventory, although the
[facade contract](2026-12-11-core-facade-contract-design.md#systemlist) says
operating-system entries retain full observed data.

## Scope

`_system_snapshot` in `src/hmcpctl/_api_inventory.py` already decides which systems get a
detail read: `fleet.unreadable_system(summary)` returns `None` only for a valid UUID whose
`State` is `operating`. Inside that branch, an empty reply (no body, or a feed without an
entry) now raises `HMCError`. The message gives the system's UUID, says the reply was
empty and tells the caller to refresh inventory, then check the system's HMC connection if
it repeats.

The summary's `State` decides. A powered-off, recovering or disconnected system, or one
without a valid UUID, gets no detail read and stays sparse.

If a system stops operating between the two reads, an empty reply still raises. A refresh
reads the new `State` and returns the sparse entry, so no extra read is added.

One empty reply fails the whole `list_systems` call, as a failed or ambiguous detail read
already does. A `state` filter that excludes the system avoids its detail read.

`fetch_capacity_report` uses the same function. It raises this error instead of the
`ValueError` for missing capacity figures. The contract lists both kinds.

### Failure model

- Actors and deployments: a Python caller of `hmcpctl.api` with an authenticated session.
- Invariants at stake: for an operating system with a valid UUID, an empty detail reply
  never yields a summary-only entry.
- Accepted: one faulty system blocks a fleet listing, because the existing detail errors
  do the same and `get_system` still reads the others.
- Accepted: a nonempty but incomplete detail document is returned as observed, as today.
- Covered elsewhere: the null-property fallback (ADR 0138) already rejects an empty reply.

## Success

- For a system with a valid UUID and an `operating` summary, an empty detail reply makes
  `list_systems`, `get_system` and `fetch_capacity_report` raise the error above.
- A system whose summary gives another state returns its sparse entry without a detail read.
- The facade contract states the error for `system.list` and `system.get`, and `system.get`
  no longer allows an empty-success result. The changelog records the change.

## Validation

- `focused-test`: in `tests/unit/test_api_inventory.py`, an empty detail reply raises for
  the three operations, as a 204, an empty 200 and a feed without an entry. It fails before
  the change: the first two return a sparse entry and the third raises another error.
- `focused-test`: with an empty detail route registered, a powered-off system and a
  disconnected one return sparse entries from both functions and the route is not called.
  The behavior exists today, so a deliberate break that reads every system proves the test.
- `task-test-not-applicable`: the contract text. No program reads that wording.
