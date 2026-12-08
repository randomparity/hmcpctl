# TSV control-character escaping — design

**Issue:** #2119 · **ADR:** [0404](../../adr/0404-escape-control-characters-in-tsv-inventory-output.md)

## Problem

`_tsv_cell` in `src/hmcpctl/cli_commands/output.py` escapes only backslash, tab,
LF and CR, and `print_inventory` writes rows with `typer.echo(..., color=True)`.
ESC, BEL, other C0, DEL and C1 characters in HMC-supplied values reach stdout raw
under `--format tsv` (or the redirected default) for every inventory command.

## Design

- `_tsv_cell` encodes through one `str.translate` table: `\\`, `\t`, `\n`, `\r`,
  and `\xHH` (lowercase hex code point) for the rest of U+0000–U+001F, U+007F,
  U+0080–U+009F. Always, independent of the destination (ADR 0404). Header cells
  use the same function. `color=True` stays: the encoder alone owns protection.
- Table output (`VerbatimTable`) and JSON are unchanged (charter exclusions).
- `docs/cli.md`: the TSV grammar paragraph gains the `\xHH` escape and its decoding;
  the "Terminal text and machine streams" paragraph says TSV encodes C0, DEL and C1
  on every destination (ADR 0404) while bidi/format characters stay the consumer's concern.
- Tests: the existing reference `_decode` in `tests/app/test_cli_inventory_output.py`
  learns `\xHH` and drives a round-trip test and one CliRunner case carrying ESC;
  a per-format PTY/pipe test feeding
  the existing `PAYLOAD` through `print_inventory`. The existing pin
  `test_machine_tsv_retains_existing_escape_grammar_on_terminal` holds unchanged
  and keeps bidi retention pinned.

## Failure model

1. Actors and deployments: a local operator running `hmcpctl` inventory commands at
   a terminal or redirecting to a file/pipe; HMC values are untrusted input.
2. Invariants and assets: the operator's terminal state; the documented, lossless
   TSV contract that scripts decode.
3. Accepted failure classes:
   - Bidi/format characters (Unicode Cf, e.g. U+202E) reach terminals from TSV:
     they cannot issue terminal commands; retention keeps Unicode lossless (ADR 0404).
   - Redirected JSON keeps DEL and C1 raw: JSON path excluded by the charter; JSON
     on a terminal escapes them (`ensure_ascii`).
   - Rich's own styling sequences in table output: trusted layout (ADR 0229).
4. Covered elsewhere: table field encoding — ADR 0229 and `VerbatimTable` tests.

## Success

1. For the payload's control characters (the ADR 0404 set), no raw occurrence
   reaches stdout from TSV or table on a terminal or a pipe, or
   from JSON on a terminal.
2. Decoding TSV by the documented grammar returns the original value for a value
   holding U+0000–U+00A0, U+202E and the literal texts `\N`, `\n` and `\x1b`.
3. Removing the `\xHH` encoding (mutation) fails the new tests.

## Validation

- Success 1: `tests/app/test_cli_terminal_controls.py` per-format test, PTY and pipe.
- Success 2: round-trip test using `_decode` in `tests/app/test_cli_inventory_output.py`.
- Success 3: mutate `_tsv_cell` to drop the `\xHH` entries; tests fail; restore.
- docs/cli.md grammar: task-test-not-applicable — prose; `just doc-links` only.
