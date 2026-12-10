# ADR 0446 — Select the local logical operation store per call

## Status

Accepted. Extends the location rule in [ADR 0190](0190-durable-logical-operation-store.md).

## Context

Library callers can open a logical operation session or inspect partition holds.
The original location rule gets its inputs from the process environment. Two callers
in one process may need to inspect different stores.

## Decision

Accept a keyword-only `state_dir: Path | None = None` on the store's `state_dir`,
`session` and `read_session`, and on `find_hold` and `holds_present`.
An absolute argument selects that directory for the call. A relative argument
raises `state_dir_unresolved`. With `None`, use the existing ADR 0190 defaults.
Sessions yield standard SQLite connections. Store-owned failures can identify their
database. A native error escaping caller code can come from a different connection,
so the translator adds no enclosing session path. SQLite may include a filename in
its own message. A native `sqlite3.IntegrityError` continues to propagate.

## Consequences

Callers can inspect or open two stores in the same process. Each store retains its
existing privacy, integrity and missing-file checks. An explicit directory lets the
two hold readers locate a store on a host without a platform default. High-level
logical operations and hold enforcement continue to select their configured store.

## Considered & rejected

- **Keep environment-only selection.** verified: ADR 0190 Decision 1 gives both
  callers the same location inputs when they share a process environment.
- **Introduce a store-bound client object.** judgment: construction and a second
  calling convention would add unnecessary work for callers selecting a directory
  for one of the five functions.
