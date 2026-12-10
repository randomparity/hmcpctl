# Selecting a logical operation store

Issue #2190 gives library callers a choice of local store for five operations. Existing
engine and hold enforcement calls continue to use their configured local store.

## Contract

`state_dir`, `session`, `read_session`, `find_hold` and `holds_present` accept the
keyword-only argument `state_dir: Path | None = None`. A supplied absolute directory
wins even when the ambient override is invalid or the platform lacks a default.
A relative explicit path raises `state_dir_unresolved`. Omission and explicit
`None` use the existing environment and platform rules. The host's existing ability
to open a private store still governs access.

The store module owns selection. It resolves the directory once on entry, and passes
it to the existing open, validate and exception-translation paths. A persisted-row
decoder that detects corruption identifies the database belonging to its connection,
including when two sessions overlap. The hold readers bypass their unsupported-host
shortcut when supplied a path, then delegate to the store. The no-argument hold
enforcement, lock and engine interfaces continue to use their existing defaults.

## Global Constraints

Python >=3.11. Use the standard library and the existing private SQLite store.

## Failure model

- Embedded callers may interleave sessions for two directories in a single process.
  Each query and its store diagnostic must identify the selected database. The library
  does not set or restore process environment variables.
- An insecure directory, damaged sentinel, missing database behind a sentinel, or
  corrupt store must preserve the existing refusal. Opening a missing directory for
  reading leaves it absent. The caller may still receive ordinary existing platform
  and filesystem failures.
- Callers using the same physical directory share its records. The argument selects
  storage for these five functions. Engine, hold mutation and enforcement selection
  remain owned by #2180.
- ADRs 0190, 0193 and 0327 govern the lock, permissions, sentinel and schema.
  Their existing regression tests cover omitted arguments and schema upgrades.

## Validation

Interleave two explicit roots with distinct records while a third ambient root is set.
Check explicit and omitted hold lookups under a simulated platform with no default.
Exercise relative arguments, missing read roots and path-bearing permission and
corruption diagnostics with temporary directories. A locked explicit database must produce
a store_unreadable diagnostic naming the selected path. Verify installed behavior through
the repository's test, smoke, build and CLI gates.

The per-call location rule is recorded in
[ADR 0446](../../adr/0446-explicit-logical-state-directory.md).
