# 0557 — A provision create is not applied only when its refusal is proven

## Status

> **Partially superseded by [0559](0559-confirm-absence-before-a-second-create.md)** (2026-12-27): `resume` no longer takes an empty lookup as proof that a create was not applied, and a refused confirmed repeat stays `uncertain` (Decision 1).

Accepted (2026-12-26) for [#2565](https://github.com/randomparity/hmcpctl/issues/2565). Supersedes
the last sentence of Decision 4 in
[ADR 0313](0313-provision-is-a-journaled-operation.md). The rest of that record stands.

## Context

ADR 0313 took one name lookup that finds no partition as proof that the HMC refused the create.
After a timeout or a lost connection the create can still be running, and the partition can
appear after the lookup. An operator who trusts `not_applied` provisions again and can get two
partitions.

## Decision

1. The create ends `not_applied`, and the run `failed`, only when both hold: the name lookup finds
   no partition, and no create was sent or the HMC refused it.
2. These count as a refusal: an HTTP 4xx; an HTTP 500 whose message starts with `REST0126`,
   seen for refused create values (ADR 0178, P38); a CLI exit status from 1 to 127 without a
   signal. A connection or login failure that comes before the create
   can be sent proves that none was.
3. Any other error after the create was sent ends `uncertain`, and the run needs attention. The
   message says that the partition may still appear and to look for it first.
4. The creation module records whether the partition may exist, around the two calls that send a
   create. An attempt that reports nothing counts as "may exist".

## Consequences

- A lost create needs a human: look for the partition, then `resume` or `abandon`.
- An HTTP 500 without that code, which ended `failed` before, now needs attention.
- `REST0126` reports that a console command ended with an error, not that it changed nothing:
  ADR 0321 saw it after a partial storage change. The name lookup is what covers that case.
- `resume` still takes an empty lookup as "not applied" (ADR 0313, Decision 3) and creates again.
  It is safe only after the operator has looked.
- A new way to send the create must go through the same record.

## Considered & rejected

- **Sort by the error alone.** verified: `client/core.py` `_request` raises `HMCTransportError` for
  a timed-out read and a timed-out create alike, and `_submit_native_creation` replaces the CLI
  error of a physical-I/O create with a plain `HMCError` (main `e784f6e64`).
- **Take every HTTP 500 as a refusal.** verified: ADR 0136 records that the HMC can answer 5xx after
  it started a storage change, and that storage metadata was lost after a 500.
- **Wait and look again.** judgment: no wait is long enough to be proof, and the issue excludes it.
- **Do nothing.** judgment: the wrong record invites a second partition.
