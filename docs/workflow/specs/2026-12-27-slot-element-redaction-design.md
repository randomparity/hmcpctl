# Redaction keeps the slot element of a saved recovery command

Issue #2606. ADR 0120 and ADR 0345 own the failure redaction; no new ADR.

## Problem

A failed step is saved through `redact_failure_data` in `scripts/live_test/redaction.py`. Its rule
for absolute paths reads the `/0` of `io_slots-=21010020//0` as a path, so the saved slot removal
command of the PCIe slot test cannot be run. The probe row of #2598 spells the lost part out.

## Scope

The path rule still finds the same text. Its replacement keeps a match that starts with the
`/0` or `/1` of a slot element, and only that part. An element is:

- `io_slots+=` or `io_slots-=`, as `_change_io_slots_command` writes it;
- a slot index: eight uppercase hexadecimal digits (`DRC_INDEX_PATTERN`, the ADR 0165 readback,
  and the examples of the HMC command reference);
- an empty pool, `//`, and `0` or `1`;
- then a comma, a quote, white space or the end.

One match can run past the element, up to the next slash without white space between. That rest
stays redacted; only the delimiter after the element is kept, so a second pass keeps the element.

The words that #2598 added are removed; no other row text changes. The callers (runner, preflight,
network label recovery) do not change; only a text with a slot element gives them other output.

### Failure model

1. **Actors and deployments:** one operator reads the terminal and the results file of a live run,
   and may share a FAIL row.
2. **At stake:** a private path, or other text hidden today, becomes visible in a FAIL row.
3. **Accepted:**
   - A slot index in another form, such as lowercase, and an element outside `io_slots+=` or
     `io_slots-=` stay redacted. The arm writes no element outside them, and the product refuses
     to assign a slot by an index in another form.
   - A command whose system, profile or partition name holds a slash or a dotted name is still cut
     there. Those rules do not change.
4. **Covered elsewhere:** hardware runs (#2279). Other redaction rules: no owner.

## Success

1. The element survives with `0` and with `1`, bare and inside shell quotes.
2. An absolute path is replaced as today after an element, with two leading slashes, and where text
   only resembles an element: `//0/etc/x`, `//10`, `//0abc`, or no slot index before `//0`.
3. For the inputs compared, old and new output differ only by the kept element and its delimiter.
4. The saved row of a failed slot removal holds the command that the test sent.
5. The probe row holds its whole command, without the added words.

## Validation

- `focused-test`, `tests/test_live_runner.py`: exact output for kept elements (1) and for similar
  text (2, 3). Red: the element is cut.
- `focused-test`, `tests/scripts/test_pcie.py`: rows saved through `RunState.record` (4, 5). Red:
  the saved command is cut.
- Green: `uv run --no-sync pytest --no-cov tests/scripts/test_pcie.py tests/test_live_runner.py`.
- One-time comparison of old and new output over generated inputs (3), reported in the PR.
