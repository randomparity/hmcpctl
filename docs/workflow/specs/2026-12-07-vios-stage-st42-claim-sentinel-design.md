# VIOS stage ST42 claim sentinel (#2091)

## Problem

The VIOS boot-source and AME-source stages write their packet journals
(`results.json`, `session.json`) with `packets._save`, which uses `os.replace`
without ST42 output custody. An ST42 claim made inside an active stage output
directory would have its claimed file replaced by the next journal write. The
stage refuses an existing output directory, but nothing blocks a later claim
inside it.

## Scope

`vios_source_support._receipt` creates the stage output directory. Right after
`output.mkdir(mode=0o700)` it creates an empty regular file named
`.hmcpctl-st42-owners` inside it, with `O_CREAT | O_EXCL | O_WRONLY` and mode
0600, fsyncs the file, and fsyncs the output directory. That name is the ST42
owner-marker directory (`st42_output._MARKERS`). `st42_output.claim` runs
`mkdir(exist_ok=True)` on that path before it writes any output, and that
call raises `FileExistsError` when a regular file holds the name. `publish`
also refuses a non-directory marker. So every later ST42 claim in a stage
directory fails closed and writes nothing.

`packets.py`, `st42_output.py`, `SOURCE_PATHS` and the attested closure do not
change; no VIOS closure module imports `st42_output`. No ownership transition;
no ADR (the choice is local to one function).

### Failure model

- Actors and deployments: a local operator who runs the VIOS stages and the
  ST42 named runner on one host, as the same user.
- Invariants and assets: claimed ST42 bytes, which are evidence that cannot be
  recovered once replaced; the stage journal writes.
- Accepted: a claim created in the instant between `mkdir` and the sentinel
  write. The sentinel's `O_EXCL` create then fails, and the stage raises before
  it writes any journal. That outcome fails closed.
- Accepted: an operator who deletes the sentinel on purpose. That is
  out-of-band tampering with a private 0700 directory.
- Covered elsewhere: ST42 refusal reporting (#2092); preflight messages
  (#2094); claim semantics (`st42_output`, ADR 0398).

## Success

1. After `_receipt`, the stage output directory holds a private (0600), empty,
   regular file named exactly `st42_output._MARKERS`.
2. A real `st42_output.claim` into that directory raises, and neither claimed
   leaf nor an owner receipt exists afterwards.
3. `packets._save` still writes `results.json` and `session.json` there.
4. A sibling private directory without the sentinel still admits a claim.

## Validation

All entries: Mode: focused-test, in `tests/test_live_vios_boot_source_arm.py`;
green: `uv run --no-sync pytest tests/test_live_vios_boot_source_arm.py -k st42`.

- (1) sentinel shape and literal pin. Red before the change: no file exists.
- (2) claim refusal (red before: the claim succeeds) and (3) unclaimed saves.
  A mutation check removes the sentinel write and must turn (2) red.
- (4) control. Green before and after; it shows the refusal comes from the
  sentinel, not from the test setup.
