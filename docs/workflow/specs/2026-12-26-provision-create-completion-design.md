# A create whose completion is unknown stays uncertain

Issue: [#2565](https://github.com/randomparity/hmcpctl/issues/2565). Decision:
[ADR 0557](../../adr/0557-provision-create-completion.md).

## Problem

`_write_create` turns every error of the create into `EffectNotApplied` when one name lookup
finds no partition. After a timeout or a lost connection the create can still be running, so the
partition can appear after the journal says that it was not created.

## Which errors can leave the create

`_create_and_stamp_lpar` validates and admits, sends, then reads back, stamps and applies.

| Stage | Errors that leave the call | Create sent? |
| --- | --- | --- |
| Validate and admit | `ValueError`, `TypeError`, `HMCError` or `HMCTransportError` from reads | no |
| REST create | HTTP 4xx, or 500 whose message starts with `REST0126` | refused |
| REST create | the connection was never opened (`httpx.ConnectError`, `ConnectTimeout`) | no |
| REST create | any other `HMCTransportError`; any other HTTP status; a success reply without a partition | unknown |
| REST create | `ValueError`: a reply of any status that cannot be decoded | unknown |
| After a refused REST create, before `mksyscfg` | `ValueError` from local checks | refused, then nothing |
| `mksyscfg` | `ValueError` from local checks; `HMCCLIError` without a cause from the record builder | no |
| `mksyscfg` | exit status 1 to 127 without a signal | refused |
| `mksyscfg` | SSH login, host key or connection refused; key file or host name not found; unusable key | no |
| `mksyscfg` | timeout, lost connection, no exit status, signal, exit status 128 or more | unknown |
| Read back, stamp, apply | parser or programming errors; other failures become steps | yes |

The error alone cannot decide: a timed-out admission read and a timed-out create are both
`HMCTransportError`, and a `ValueError` can come before the create or from its read-back. The
physical-I/O path also replaces the CLI error with a plain `HMCError`.

## Design

`creation/core.py` sends the create, so it keeps the evidence. `CreateAttempt.may_exist` starts
true, because an attempt that says nothing proves nothing. `_create_and_stamp_lpar` clears it on
entry. `CreateAttempt.sending()` wraps the REST and the `mksyscfg` send: it sets the field, and
clears it again only for an error that the table marks "refused" or "no".

A `ValueError` from the `mksyscfg` call can only come before the send: the transport turns later
ones into `HMCCLIError`. The REST call is different (#2577). The client decodes the reply after
the send, and an unusable charset raises `UnicodeError` or a plain `ValueError`. The system UUID
and the document are checked before that call, so no refusal to send is known to raise a
`ValueError` from it. The REST caller therefore sets `may_exist` for each `ValueError`; if one did
come before the send, the create would end unknown, which is the safe result.

The record builder refuses a value, such as a name with a comma,
with an `HMCCLIError` that has no cause. The native errors that hide their cause after a send are
all `CreateSubmissionError`, so they stay unknown. `create_lpar_via_cli` passes on `remote_nonzero_completed`, which
it drops today. A shell reports a command killed by a signal as 128 or more, so that is unknown.

`_write_create` passes an attempt on the journaled route and, on an error, does the name lookup:

- the partition is listed: re-raise, as today (`uncertain`);
- not listed, and `may_exist` is false: `EffectNotApplied`, as today;
- not listed, or the lookup fails with an `HMCError`, and `may_exist` is true: `OperationFailed`,
  which the engine settles `uncertain` and whose text it shows. An `HMCError` would show only its
  type. The text is: `the outcome of the create is unknown (<type>); the partition may still
  appear. Look for it on the HMC before provisioning again or resuming`.

A failed lookup when `may_exist` is false re-raises, as today. A TLS fingerprint error, from the
create or the lookup, re-raises unchanged. A create that returns no partition UUID, `uncertain`
today, gives the same advice after `the create returned no partition UUID`. The facade route and
other callers do not change.

## Failure model

1. **Actors and deployments:** an operator or MCP client provisioning through the journaled tool or
   CLI, against an HMC that creates by REST or by `mksyscfg`.
2. **Invariants:** a create that may have taken effect is not recorded `not_applied`; a refusal in
   the table does not need attention when no partition is listed.
3. **Accepted:**
   - A refusal or an unsent create that the table does not list, such as a 500 with another code,
     a failed SSH key exchange or a host name whose several addresses all refuse, ends
     `uncertain`. Its cost is one check by the operator. An HTTP 4xx whose body cannot be decoded
     ends the same way, because the decoding error hides the status.
   - `resume` was left unchanged here. Since #2578
     ([ADR 0559](../../adr/0559-confirm-absence-before-a-second-create.md)) it creates again only
     when the caller confirms that the partition does not exist.
   - `REST0126` wraps the error of a console command that ended, and one storage write had changed
     something before it (ADR 0321). For a create, the name lookup covers that case.
4. **Covered elsewhere:** hardware runs (#2279); a missing exit status (#2557).

## Success

- C1: for each "no" or "refused" row, an empty lookup gives `not_applied` and outcome `failed`.
- C2: for each "unknown" row, an empty or failed lookup gives `uncertain`, `needs_attention` and
  the text above.
- C3: a refused input and a failed admission read end `failed`.
- C4: existing success tests pass unchanged; each kind of failure with the partition listed gives
  `uncertain`.
- C5: ADR 0557 records the change and ADR 0313 points to it.
