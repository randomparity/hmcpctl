# Resume asks before it creates a partition again

Issue: [#2578](https://github.com/randomparity/hmcpctl/issues/2578). Decision:
[ADR 0559](../../adr/0559-confirm-absence-before-a-second-create.md).

## Problem

A provision whose create may have taken effect stays uncertain (ADR 0557). `resume` then looks the
partition up by name once and, when none is listed, creates it again. If the HMC finishes the first
create later, there are two partitions or a collision.

## Design

`provision_classifiers(request, client_factory, *, partition_absent=False)` gives the `create` live
check the caller's confirmation. The check looks the partition up as today. Only the "none listed"
answer changes:

| Create in the journal | Lookup | Confirmed | `resume` |
| --- | --- | --- | --- |
| `uncertain` or `intended` | none | no | stops, effect unchanged, `needs_attention` with the message |
| `uncertain` or `intended` | none | yes | creates |
| `uncertain` or `intended` | one or more | either | ADR 0313 rules, unchanged |
| `not_applied`, or no create recorded | not used | either | creates, unchanged |

`intended` counts because a crash between the journal entry and the end of the create leaves no
proof about what was sent.

The message is: `the outcome of the create is unknown and no partition of this name is listed; it
may still appear. On the HMC, check that the managed system has no partition of this name and that
no create is still running. Then resume with confirm_partition_absent=true (CLI:
--confirm-partition-absent), or abandon`. With the engine's prefix it fits the 512-character
warning limit. The message that the failed create itself leaves (ADR 0557) stays as it is: it tells
the operator to look, and the first `resume` gives the full instruction.

### One call only

The engine settles a `not_applied` answer at once, before the body runs. The body then repeats the
preconditions and looks the system up again. If a precondition fails there, the operation would end
`failed` although the first create may still finish. If the system lookup fails or the process dies,
the next `resume` would create without a confirmation. `Classification` therefore gets `this_run_only: bool =
False`. For such a `not_applied` answer the engine leaves the effect as it is and lets this run's
`ctx.effect` write it once. Until then the effect counts as uncertain, so a failed precondition
pauses the operation instead of ending it `failed`. When that write raises `EffectNotApplied`, the
engine settles the effect `uncertain`, not `not_applied`: the answer is about the second create and
proves nothing about the first. The run then pauses with a message that says so, and the next
`resume` asks again.

The confirmation reaches only the classifier factory. It never enters `OperationRequest.arguments`,
so the recorded request, its digest and the comparison with recorded values do not change, and no
stored record needs a new field.

### Inputs

- MCP: `confirm_partition_absent: StrictBool = False`, like `acknowledge_data_loss`. True without
  `continuation=resume` is a `ValueError` before any configuration or store is read. `dry_run` with
  a continuation is already refused.
- CLI: `--confirm-partition-absent`. Without `--continuation resume` it is a usage error (exit 2).
- The input is accepted and has no effect when the resume finds no open create or finds the
  partition. Authorization is unchanged: the resume is authorized as a fresh call.

### Other callers

- The Python facade (`_api_workflows.provision_lpar`) replaces the `create` check with one that
  never answers `not_applied`, so its `resume` already stops. It gets no new input.
- Decommission, reconfigure and power have their own checks and do not use this one.
- The live-test arms call provision with `continuation=abandon` only. No script resumes a provision.
- The ADR 0193 hold hook runs per call and does not change.
- An MCP client that resumes on its own does not send the input, so it stops with the message.

## Failure model

1. **Actors and deployments:** an operator or MCP client that resumes a journaled provision through
   the tool or the CLI, against one HMC.
2. **Invariants:** `resume` sends no second create for an open create effect that the caller did not
   confirm in that call. A resume that was safe before still has a way forward.
3. **Accepted:**
   - A wrong confirmation creates a second partition: the operator's statement is the only evidence.
     The lookup and the repeated preconditions still refuse a partition listed by then.
   - A first create that finishes after the last lookup collides with the confirmed one. No read
     closes that window.
   - An operation that an earlier version settled `not_applied` from an empty lookup, and that then
     paused or was interrupted, resumes without a confirmation. The record does not hold the
     difference.
4. **Covered elsewhere:** hardware runs (#2279). Automatic waiting and the other provisioning steps
   are excluded and have no owner.

## Threat model

- **Boundary widened:** one boolean on an existing tool and command. No boundary is added.
- **Actors:** a client whose policy already admits `hmc_provision_lpar`, and a local operator.
  Neither can reach a new target: the partition and system come from the record.
- **Control:** strict boolean validation, the `resume`-only check, and the existing authorization of
  each continuation. The message holds no HMC data.
- **Out of scope:** a permitted client that sends a false confirmation. It could already create
  partitions with a new `request_id`.

## Success

- C1: an open create with an empty lookup and no confirmation: no create is sent, the effect keeps
  its status, the operation is `paused`/`needs_attention`, and the message is in `warnings`.
- C2: with the confirmation the partition is created and the operation completes. When a partition
  is listed the confirmation changes nothing.
- C3: after a confirmed call that stops before the create, or whose create is refused or again
  uncertain, a later resume needs a new confirmation. The recorded arguments and digest are unchanged.
- C4: a `not_applied` create and a found partition resume without the confirmation.
- C5: the tool and the CLI both pass the input, refuse it outside `resume`, and are documented.
- C6: ADRs 0313 and 0557 point to ADR 0559 and the earlier spec's accepted limit is corrected.
