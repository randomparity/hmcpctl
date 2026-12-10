# ADR 0404: Escape control characters in TSV inventory output

## Status

Accepted for #2119. Amends ADR 0228's TSV escape grammar and ADR 0229's TSV
carve-out; both records otherwise stand. [ADR 0417](0417-escape-unicode-format-characters-in-tsv-inventory-output.md)
amends the retention of format characters below.

## Context

ADR 0228 defined TSV cells as reversible escapes of backslash, tab, LF and CR only.
ADR 0229 then left explicit TSV outside terminal-field encoding as a machine format.
Every other C0 character, DEL and the C1 range therefore reached stdout unchanged.
On base `c2d04daaf`, `print_inventory(..., InventoryFormat.tsv, ...)` with a value
holding `\x1b]0;t\x07` wrote bytes `033 ] 0 ; t \a`: an HMC-supplied name can send
terminal commands whenever TSV reaches a terminal, now or when a saved file is shown.

## Decision

TSV encodes, on every destination, each character a terminal treats as a control
function: U+0000–U+001F, U+007F and U+0080–U+009F. Backslash becomes `\\`; tab,
LF and CR keep `\t`, `\n` and `\r`; every other character in that set becomes
`\x` followed by two lowercase hex digits naming its code point (ESC is `\x1b`,
U+0085 is `\x85`). Other characters, including bidi and other format characters,
are retained. `\N` remains the null token. Decoding stays one left-to-right scan
after the null check, now also replacing `\xHH` with code point U+00HH.

## Consequences

Redirected TSV with these characters changes bytes; values without them are
unchanged. A lenient consumer decoding only the ADR 0228 escapes sees literal `\xHH`
text, never a misread value, because literal backslashes stay doubled; a strict one that
rejects unknown escapes fails on such cells until it adds `\xHH`.
Bidi and format characters still reach terminals from TSV; displaying them is the
consumer's concern, as ADR 0229 already states for machine formats. Table output and
JSON are unchanged; redirected JSON still carries DEL and C1 raw, outside this decision.

## Considered & rejected

- **Escape only when stdout is a terminal.** judgment: makes a machine format's bytes
  depend on the destination, so PTY-captured runs differ from pipes, and a redirected
  file shown later with `cat` still injects commands.
- **Reuse the table encoder (`str.isprintable`).** verified: `python -c "print({c:
  c.isprintable() for c in ['\xa0','\u202e','\xad']})"` printed all `False` (Python
  3.11.15), so TSV would stop retaining ordinary Unicode such as no-break space.
- **Strip or replace the characters.** judgment: lossy, breaking ADR 0228's lossless,
  reversible cell contract.
- **Do nothing; documentation warns consumers.** verified: the base reproduction in
  Context emits raw ESC and BEL to stdout.
