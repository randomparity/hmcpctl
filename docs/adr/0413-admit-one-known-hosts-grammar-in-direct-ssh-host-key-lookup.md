# 0413 — Admit one known_hosts grammar in the direct SSH host-key lookup

## Status

Proposed for #2175 and #2172. Extends
[ADR 0412](0412-decide-non-case-known-hosts-splits-in-direct-ssh-host-key-lookup.md), whose
refusals and name-only lookup are unchanged; ADR 0400's rule (refuse whenever OpenSSH and
AsyncSSH can read the same `~/.ssh` files differently) governs.

## Context

After ADR 0412, AsyncSSH 2.24.1 still trusted `known_hosts` keys OpenSSH 10.5p1 would not.
AsyncSSH decodes hashed fields and key blobs with non-strict `binascii.a2b_base64`, accepts
any salt length and (where CPython's decoder ignores data after padding) a hashed field
followed by `,name`; reads `@ cert-authority` and
`@cert-authority<TAB>` as markers where OpenSSH's marker ends at the line's first space; loads
`ssh-dss`, `ssh-ed448` and RSA moduli under 1024 or over 16384 bits, which OpenSSH skips;
reads compressed ECDSA points, a curve other than the algorithm's, and zero-padded integers
past OpenSSH's 2049-byte bound as the same key by value; skips a line whose key comment is not
ASCII, so such a `@revoked` line does not revoke; matches a host list holding a subpattern of
1023 or more bytes, for which OpenSSH matches nothing; and matches a pattern that parses
as an IP network (`HostPatternList.build_pattern`) against an IP-literal lookup name, which
OpenSSH reads as a wildcard. Fixing one split per issue left the
class open four times (#2134, #2162, #2167, #2172).

## Decision

Before `SSHKnownHosts.load`, a non-comment line is admitted only in the form `ssh-keygen`
writes and both clients read alike, and every other line refuses by line number without
echoing a host, pattern or key:

1. **Marker:** none, or `@cert-authority` or `@revoked` followed by a space.
2. **Host field:** plain, with every comma subpattern (less one leading `!`) under 1023
   UTF-8 bytes, or hashed as `|1|<salt>|<hash>`, each the canonical padded base64 of 20
   bytes, with no comma list.
3. **Key:** one of `ssh-ed25519`, `ssh-rsa` (1024 to 16384 bits), `ecdsa-sha2-nistp256`,
   `-nistp384` or `-nistp521`, with a canonical base64 blob holding the minimal encoding
   (minimal integers, an uncompressed point on the named curve), whose key data, comment
   included, AsyncSSH imports as a public key of that algorithm.
4. **Address patterns (#2172): refuse on disagreement.** A plain field AsyncSSH matches
   through `HostPatternList` refuses when that reading and OpenSSH's wildcard reading
   disagree for the lookup name. They can disagree only for an IP-literal name.

## Consequences

Files OpenSSH 10 `ssh` and `ssh-keygen` write admit unchanged. A hand-edited line in a form
both clients read alike but outside the grammar (a marker followed by a tab on an all-tab line,
an unpadded blob, a zero-padded integer, a key type neither loads, a security-key `sk-` key,
which no server offers as a host key), or a legacy `ssh-dss` line an older client wrote,
now refuses ST42 preflight, run and recovery whichever host it names; the refusal names the
line and asks to rewrite or remove it. A CIDR pattern in a file whose lookup name
is a hostname still admits. The algorithm list follows OpenSSH 10.5p1 and AsyncSSH 2.24.1; a
dependency or OpenSSH change revisits it.

## Considered & rejected

- **Admit a tab after the marker, as #2175 proposed.** verified: `ssh-keygen -l -F hmc-r1.test`
  finds no entry in `@cert-authority<TAB>hmc-r1.test <key>` while AsyncSSH 2.24.1 returns a CA
  key (OpenSSH 10.5p1, macOS arm64).
- **Refuse every address pattern outright (#2172).** judgment: fit; for a hostname lookup
  neither reading can match such a pattern, so the refusal would only reject valid files.
- **Admit any key AsyncSSH loads.** verified: `ssh-keygen -l -F` finds no entry for an
  `ssh-dss`, `ssh-ed448`, 768-bit or 16385-bit `ssh-rsa` line that AsyncSSH 2.24.1 matches
  (OpenSSH 10.5p1, macOS arm64).
- **Keep fixing one split per issue.** judgment: cost; four records in a row each left a
  sibling split open.
- **Do nothing.** verified: with `|1|<salt>|<digest>,other.test <key>`, `ssh-keygen -F
  hmc-r1.test` exits 1 and AsyncSSH 2.24.1 `import_known_hosts(...).match` returns the key.
