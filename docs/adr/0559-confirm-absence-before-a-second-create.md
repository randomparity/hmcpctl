# 0559 — An operator confirms absence before resume creates a partition again

## Status

Accepted (2026-12-27) for [#2578](https://github.com/randomparity/hmcpctl/issues/2578), by operator
decision. Supersedes, for a `create` whose outcome is unknown:

- in [ADR 0313](0313-provision-is-a-journaled-operation.md), "none → not applied" in Decision 3, and
  "ending `failed` on a refusal" in Decision 9;
- in [ADR 0557](0557-provision-create-completion.md), the consequence about `resume`, and Decision 1
  when the refused create is a confirmed repeat.

The rest of both records stands.

## Context

ADR 0557 keeps a create `uncertain` when an empty lookup is the only evidence against it, because
the HMC can still finish it. `resume` took the same empty lookup as proof and created the partition
again. The late partition is then one nobody expects, or it collides with the second create.
No read available to hmcpctl proves that a create will not finish.

## Decision

1. When the `create` effect is open (`uncertain`, or `intended` after a crash) and the lookup lists
   no partition of that name, `resume` stops. The effect stays open and the operation needs
   attention. The message says what to check on the HMC and how to confirm.
2. `confirm_partition_absent` on `hmc_provision_lpar` and `--confirm-partition-absent` on
   `hmcpctl lpars provision`, default false, carry the operator's statement that the partition does
   not exist. With it, `resume` still looks first and creates only when it finds none. A partition
   that is found follows ADR 0313 as before.
3. The confirmation counts for one call. It is not in the recorded arguments or the request digest.
   The effect stays open unless the new create succeeds, so a confirmed call that stops leaves
   nothing that a later `resume` could use. A refusal of the new create does not close it: it proves
   nothing about the earlier one.
4. The input is refused without `continuation=resume`.
5. A `not_applied` create resumes without the confirmation.

## Consequences

- An unattended caller cannot finish an operation whose create is uncertain and not listed. It
  stops at `needs_attention`. Its other way out is `abandon`.
- After a confirmed create is itself interrupted or refused, the operation needs attention and the
  next `resume` asks again. A refused repeat therefore never ends `failed`; `abandon` ends it.
- The same holds when a precondition refuses during a confirmed `resume`: the operation needs
  attention instead of ending `failed`, because the earlier create is still unknown.
- A live check can now allow a write for one run (`Classification.this_run_only`). Other checks do
  not use it.
- The Python facade does not change: its `resume` never creates a partition again.

## Considered & rejected

- **Wait and look again.** judgment: no wait is long enough to be proof (ADR 0557).
- **Refuse every second create and offer only `abandon`.** judgment: the operator who has looked
  would have to start a new operation for a partition that does not exist.
- **Save the confirmation with the operation.** judgment: a later resume would then act on an old
  look.
- **Settle the create `not_applied` as soon as it is confirmed.** verified: with a prototype on main
  `7542bc39f` and a fake HMC, a failed precondition read then ended the operation `failed`, although
  the first create may still finish, and a failed system lookup in the body let the next `resume`
  create without a confirmation.
