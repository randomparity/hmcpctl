# 0412 — Decide the non-case known_hosts splits in the direct SSH host-key lookup

## Status

Proposed for #2167. Extends
[ADR 0411](0411-refuse-letter-case-disagreements-in-direct-ssh-host-key-lookup.md) from letter
case to the peer address, line breaks, whitespace and non-ASCII `?` splits between OpenSSH and
AsyncSSH reading the bound `~/.ssh/known_hosts`; ADR 0400's rule (refuse whenever the two clients can disagree) and ADR 0411 are unchanged.

## Context

OpenSSH 10.5p1 looks up known hosts by name only (`CheckHostIP no` is the default), ends a
line at LF and, reading it as a C string, at NUL, and splits its fields on spaces and tabs.
AsyncSSH 2.24.1 also matches the peer IP address, reads the file in universal-newline mode,
and splits lines with `str.splitlines()` and fields with `str.split()`, and its `?` matches
one character where OpenSSH's matches one byte. Each lets AsyncSSH trust a key OpenSSH would
not.

## Decision

1. **Peer address: neutralize.** The selector reads the file once, checks it, and binds AsyncSSH
   to a known-hosts object loaded from that checked text whose lookup drops the peer address,
   so AsyncSSH matches the lookup name only, as OpenSSH does. AsyncSSH then also looks up the
   empty address, so an entry with an empty comma-separated pattern, or a hashed entry of the
   empty string, refuses.
2. **Line breaks and whitespace: refuse.** A line, split on LF, refuses when it holds a
   NUL or a character that `str.isspace()` accepts other than space and tab, except one
   trailing CR. This covers CR, `\v`, `\f`, NEL and the Unicode line and paragraph
   separators inside a line, and Unicode spaces such as NBSP, in any line, comment lines
   included.
3. **Non-ASCII `?`: accept.** The lookup name is ASCII by construction (the configured host and
   `HostKeyAlias` admit only ASCII literals) and the peer address is no longer consulted, so `?`
   always meets one ASCII character, which is one byte, and the two readings cannot differ.

A file that is not UTF-8, or a line AsyncSSH cannot load, refuses. Every refusal reads
`Direct SSH known_hosts line <n>: <reason>` and never echoes a host, pattern or key.

## Consequences

The key AsyncSSH is handed is exactly the content the selector checked, so an edit between the
check and the connection no longer reaches the trust decision. An `ssh-keygen` or `ssh` written
file contains none of the refused forms; a hand-edited file with CR-only line breaks, NBSP or a
non-UTF-8 comment now refuses ST42 preflight, run and recovery where it was admitted before (a
non-UTF-8 file already failed at connection). A CRLF file still admits: OpenSSH parses the key
before the trailing CR. A `@revoked` entry listed only under the peer address no longer
revokes, as in OpenSSH. An IP-literal lookup name still lets AsyncSSH match CIDR patterns
OpenSSH reads as wildcards; #2172 owns that split. AsyncSSH's lenient base64 in hashed
fields and keys, and its reading of a spaced `@ cert-authority` marker, are further splits
this record does not decide; #2175 owns them.

## Considered & rejected

- **Refuse entries that could match the peer address.** judgment: the address is resolved at
  connection time and is not known to the selector, so no static rule can decide applicability
  without refusing every wildcard entry.
- **Pass the file path and let AsyncSSH re-read it.** verified: `read_known_hosts` opens the path
  in text mode with the locale encoding (`asyncssh/misc.py` `read_file`, AsyncSSH 2.24.1), so the
  bytes and decoding it trusts are not the ones the selector checked.
- **Refuse the whitespace forms only in applicable entries.** verified: with lookup `h.test`,
  `ssh-keygen -F` finds no entry in `# c\rh.test <key>`, `# c\vh.test <key>` or
  `h.test<NBSP><key>` while AsyncSSH 2.24.1 `read_known_hosts(...).match` finds one (OpenSSH
  10.5p1, macOS arm64): an OpenSSH comment or foreign line becomes an applicable AsyncSSH entry,
  so applicability cannot be read from either client alone.
- **Refuse a CRLF line ending.** verified: `ssh-keygen -F h.test` and `ssh-keygen -l` read
  `h.test <key>\r\n` exactly as the LF form (OpenSSH 10.5p1, macOS arm64).
- **Do nothing.** verified: AsyncSSH 2.24.1 `connection.py` passes `self._peer_addr` to
  `match_known_hosts`, and `ssh -G -F /dev/null h.test` prints `checkhostip no` (OpenSSH 10.5p1).
