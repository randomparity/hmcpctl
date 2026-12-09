# Refuse letter-case disagreements in the direct SSH host-key lookup

Issue #2162. Decision: [ADR 0411](../../adr/0411-refuse-letter-case-disagreements-in-direct-ssh-host-key-lookup.md).

## Problem

OpenSSH lowercases the host and matches `known_hosts` patterns without case; AsyncSSH
does neither. An uppercase configured host or applicable pattern lets them trust different keys.

## Scope

In `src/hmcpctl/ssh/_direct.py`, a clean extension of the existing owner:

1. `_selection` refuses a host that differs from its lowercase form, after the literal check.
2. `_trust_sources` receives the lookup name (`alias or config.host`). When verification
   is on, it reads the resolved `known_hosts` target and refuses per ADR 0411 by line.
3. Lines split on LF and numbered from 1; each line is also split as AsyncSSH does
   (`str.splitlines`); each piece's fields split both as OpenSSH (spaces and tabs) and as
   AsyncSSH (`str.split`), and every candidate pattern is judged. Bytes decode with
   `surrogateescape`; uppercase means ASCII `A`-`Z`, lowercased in ASCII only.
4. `_pattern_matches` escapes `[` and `]` as AsyncSSH does; `Host` arguments never hold them.

### Failure model

- Actors and deployments: the local operator running ST42 preflight, run and recovery
  with their own `~/.ssh`.
- Invariants: OpenSSH and AsyncSSH select the same host keys for the HMC from that file; a
  refusal names the line, never a host or pattern.
- Accepted: the file is read whole and unbounded, as AsyncSSH reads it at connect;
  peer-IP matching and non-ASCII `?` matching are outside ADR 0411; an unreadable file
  keeps `_trust_target`'s refusal.
- Covered elsewhere: alias case is ADR 0410's; `HostKeyAlias none` is ADR 0409's.

Threat model: the boundary is the operator-written `known_hosts`, already bound; the
change adds a read and refusal only and widens no input. Control: the closed grammar above.

## Success

- An uppercase host refuses with a fixed message, and its lowercase form admits.
- An applicable uppercase entry refuses by line, including marker and negated forms.
- Inapplicable, hashed and port-22-bracketed uppercase entries admit.
- The same files that refuse are shown to split OpenSSH and AsyncSSH.

## Validation

In `tests/test_direct_ssh_config.py`:

- Host case: focused-test — `_direct.resolve` with `HmC-R1.test` raises the fixed message
  without the host; `hmc-r1.test` admits. Red before change 1.
- Applicable patterns: focused-test — `HmC-R1.test`, `h?C-r1.test`, `*,!HMC-R1.test`,
  `@cert-authority HMC-R1.test`, `@revoked x,HMC-R1.test`, a `\r`-separated piece and an
  alias lookup refuse naming line `n` without the pattern. Red before change 2.
- Ignored entries: focused-test — `Other.test`, `|1|<base64 with uppercase>|...`,
  `[HMC-R1.test]:22` and lowercase entries admit, and verification off skips the read.
- Agreement: focused-test — for each refusing single-entry file, AsyncSSH's match differs
  from `ssh-keygen -F` when installed, proving each refusal guards a real split.
- Bracket escaping: focused-test — `[hmc-r1.test]:22` never matches `hmc-r1.test`.
- ADR and spec cross-reference: task-test-not-applicable — prose with no executable
  consumer beyond `just adr-numbering` and `just doc-links`.
