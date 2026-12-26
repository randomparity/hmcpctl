# An SSH command without an exit status is not a success

Issue: [#2557](https://github.com/randomparity/hmcpctl/issues/2557).

## Problem

`_run_hmc_command` calls asyncssh's `connection.run(cmd, check=True)`. In asyncssh 2.24.2,
`check=True` raises only when `exit_status` is truthy. When the channel or connection closes
before the HMC reports a status, `exit_status` is `None`, so the call returns whatever text
arrived and the caller sees a success. A loopback server that closes the channel, closes the
connection or drops the transport reproduces this. The output-limited path already refuses it.

## Design

`_run_hmc_command` owns the rule for when an SSH command has ended, so the check goes there
once and no caller changes. After the ordinary `connection.run`, an `exit_status` of `None`
raises:

```text
SSH command '<shown>' supplied no exit status; completion is unknown. Read back before retrying.
```

- `remote_refusal_code` stays `None` and `remote_nonzero_completed` stays `False`. The error has
  no `asyncssh.ProcessError` cause. These are the three facts callers use to recognize a refusal,
  so each of those callers reports this outcome as unknown.
- The fixed text does not contain `failed with exit status`, the text the `vios-backup` arm reads as
  proof that the HMC ended the command. The arm needs no change.
- The text the command did return is dropped, not quoted. It can be cut short, and it can hold
  secrets, HMC identifiers, or an `HSCL` code that text matching would take for a refusal.
- `<shown>` is the command after redaction, as in the timeout error. A declared secret passes
  through the existing redaction in `run_hmc_command`.

`scripts/probe_labelvios.py` returns `-1` for a missing status, the value it already uses for a
command that did not finish, and names the cause in `stderr`. It keeps the text it received: the
probe reports raw observations and acts only on a status of 0.

In `docs/live-testing.md`, step 3 of the letter-case section tells the operator when the
`vios-backup` backup may go. It names one listing; the arm compares four. The step names all four,
with the baseline row the arm records for each, and says that a row at the 2000-character limit
was cut off and cannot confirm a match. The rest of the step stays.

No ADR: the issue fixes the behavior, and it extends the rule the output-limited path follows.

## Failure model

1. **Actors and deployments:** an operator, an MCP client or a live-test arm running hmcpctl
   against an HMC over SSH.
2. **Invariants at stake:** a write whose completion is unknown is not reported as done or as
   refused; a declared secret does not reach an error.
3. **Accepted:**
   - A read that loses its status now fails even if its text was complete. Completeness cannot
     be shown without a status, and a read can be repeated.
   - Caller text in a command, such as a description or selector, can put an `HSCL` code in the
     error, as in the timeout error today. Write outcomes are sorted by the fields, the cause or a
     readback (the provisioning create, ADR 0313); the two callers in `src/` that match message
     text only read.
4. **Covered elsewhere:** the output-limited path (existing check), the console (its own
   sentinel), hardware runs (#2279).

## Security

The only boundary is the text an HMC returns. The change removes one way for it to reach a
caller and adds none. The command text crosses into the error through the existing redaction.

## Success

- C1: the ordinary path raises the error above, with both remote fields at their defaults.
- C2: a declared secret in the command or in the returned text is absent from the error, its
  traceback and its cause.
- C3: existing tests for status 0, non-zero, signal, timeout and the output limit pass with their
  assertions unchanged. Fakes that model no status gain a status of 0.
- C4: when the restore call ends this way, the arm's mutations stop at `hmc_restore_vios` and its
  backup remains.
- C5: the probe reports `-1`, not `0`.
- C6: the step names the four listings in `_LISTINGS`, their first `hmc_run_command (<listing>)`
  rows as the baseline, and the cut-off rule.
