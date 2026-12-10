# TSV Unicode format-character escaping — design

**Issue:** #2137 · **ADR:** [0414](../../adr/0414-escape-unicode-format-characters-in-tsv-inventory-output.md)

## Problem

`_tsv_cell` (`src/hmcpctl/cli_commands/output.py`) leaves Unicode category Cf
characters, such as the bidi override U+202E, raw (ADR 0404). Under `--format tsv`
they reach terminals and can reorder how a row displays.

## Design

- `_TSV_ESCAPES` becomes a `dict` subclass whose `__missing__` returns `\uHHHH` or
  `\UHHHHHHHH` for any code point at or above U+00A0 with category Cf, and raises
  `KeyError` otherwise. `str.translate` consults it per character; the C0/DEL/C1
  and backslash/tab/LF/CR entries are unchanged. No import-time scan of the code space.
- Table output, JSON, and `escape_controls` are unchanged (charter exclusions).
- `docs/cli.md` TSV grammar and terminal-text paragraphs state the new escapes and
  decoding; ADR 0404's status points at ADR 0414.
- Tests: the reference `_decode` in `tests/app/test_cli_inventory_output.py` learns
  `\u` and `\U`; a round-trip test over soft hyphen, ZWNJ, ZWJ, bidi, BOM and tag
  characters; a retention test for U+00A0, U+2028, U+3000, CJK, emoji and a private-use
  character; the PTY/pipe test in `tests/app/test_cli_terminal_controls.py` replaces
  the bidi-retention pin with escape assertions on both destinations.

## Failure model

1. Actors and deployments: a local operator running inventory commands at a terminal or
   redirecting to a file; HMC values are untrusted input.
2. Invariants and assets: terminal display integrity; the lossless, documented TSV contract.
3. Accepted failure classes:
   - Cf characters assigned only in a newer Unicode release pass raw on an older
     Python leg: bounded by the interpreter database; decoding is unaffected.
   - Redirected JSON keeps bidi bytes raw: excluded (ADR 0229).
   - Non-Cf look-alikes (U+00A0, U+3000): excluded by the charter.
4. Covered elsewhere: table field encoding (ADR 0229, `VerbatimTable`).

## Success

1. No Cf character from the test payload reaches stdout from TSV on a terminal or a pipe.
2. Decoding by the documented grammar returns the original value for Cf characters
   and the literal text `\u202e`.
3. Mutating the Cf test (`== "Cf"` to another category) or the supplementary-plane
   threshold fails the new tests.

## Validation

- 1: `tests/app/test_cli_terminal_controls.py`. 2: `tests/app/test_cli_inventory_output.py`.
- 3: mutation run during build, restored.
- docs: `just doc-links`, `just adr-numbering`.
