# ADR 0414: Escape Unicode format characters in TSV inventory output

## Status

Accepted for #2137. Amends ADR 0404's decision to retain bidi and other format
characters; ADR 0404, 0228 and 0229 otherwise stand.

## Context

ADR 0404 escapes C0, DEL and C1 in TSV cells and retains every other character, so an
HMC-supplied name holding a bidi control such as U+202E reaches a terminal raw under
`--format tsv` and can reorder how the row displays. Table output encodes every
non-printable character (ADR 0229), and JSON on a terminal uses `ensure_ascii`.
Unicode category Cf (format) is where bidi controls, zero-width joiners, the soft
hyphen, the byte-order mark and the supplementary-plane language tags live.

## Decision

TSV encodes, on every destination, each character whose `unicodedata.category` is
`Cf`: `\u` and four lowercase hex digits for code points up to U+FFFF, `\U` and eight
for higher ones (U+202E is `\u202e`, U+E0001 is `\U000e0001`). The forms cannot collide
with existing escapes, since a literal backslash is always doubled. Decoding keeps its
single left-to-right scan and also replaces `\uHHHH` and `\UHHHHHHHH` with the named
code point. The set is the running interpreter's Unicode database, looked up lazily per
character; the grammar does not enumerate it, and a decoder needs no table. All other
characters stay unescaped, including U+00A0 and the Unicode line and paragraph
separators U+2028/U+2029 (category Zl/Zp).

## Consequences

Redirected TSV changes bytes only for values holding a Cf character. ZWJ and ZWNJ
become `\u200d` and `\u200c`, so a name with an emoji ZWJ sequence or Persian text with
ZWNJ is escaped, not mangled, and decodes exactly. A strict consumer that rejects
unknown escapes fails on such cells until it adds the three hex forms.
The Unicode database differs across supported Python versions: a character assigned
to Cf only in a newer release passes raw on an older interpreter. This narrows the
protection on older legs without affecting decoding, and the tests pin characters
that are Cf in the oldest supported interpreter (Python 3.11,
Unicode 14.0: checked with `unicodedata.category`). Redirected JSON still carries bidi characters raw
under ADR 0229.

## Considered & rejected

- **A pinned explicit code-point set.** judgment: removes version drift but adds a
  table to maintain and stops covering newly assigned Cf characters on current
  interpreters, for a protection whose threat is display reordering.
- **Escape only bidi controls.** judgment: leaves tag characters and invisible
  formatting such as U+2060 able to hide or spoof text in a name.
- **Keep ZWJ, ZWNJ and the soft hyphen literal.** judgment: they are Cf and invisible;
  an allow-list adds a rule to document and still lets invisible text through.
- **Reuse `escape_controls` for TSV.** verified: `str.isprintable` returns False for
  U+00A0 (Python 3.11.15, the check ADR 0404 records), so TSV would stop retaining it.
