# Refuse letter-case disagreements in the direct SSH host-key lookup

Issue #2162. Decision: [ADR 0411](../../adr/0411-refuse-letter-case-disagreements-in-direct-ssh-host-key-lookup.md).

## Problem

OpenSSH lowercases the host and matches `known_hosts` patterns without case; AsyncSSH
does neither. An uppercase configured host or applicable pattern lets them trust different keys.

## Scope

In `src/hmcpctl/ssh/_direct.py`, a clean extension of the existing owner:

1. `_selection` refuses a host that differs from its lowercase form, after the literal check.
2. `_trust_sources` receives the lookup name (`alias or config.host`). When verification
   is on, it reads the resolved `known_hosts` target with a plain binary read, decodes it
   as UTF-8 with `surrogateescape`, and refuses per ADR 0411 by line. An `OSError` raises
   `_trust_target`'s message without the path.
3. Lines split on LF and numbered from 1; each line is also split as AsyncSSH does
   (`str.splitlines`); each piece's fields split both as OpenSSH (spaces and tabs) and as
   AsyncSSH (`str.split`, marker after `@`), and every candidate is judged. Uppercase means ASCII
   `A`-`Z`, lowercased in ASCII only; `[` and `]` match literally, as in both clients.

### Failure model

- Actors and deployments: the local operator running ST42 preflight, run and recovery
  with their own `~/.ssh`.
- Invariants: no applicable entry is matched differently by the two clients because of
  letter case; a refusal names the line, never a host or pattern.
- Accepted: the file is read whole, as AsyncSSH reads it; non-case splits (peer IP, a CR
  in a comment, Unicode whitespace, non-ASCII `?`) are deferred to #2167;
  the rule also refuses some uppercase entries both clients read alike.
- Covered elsewhere: alias case is ADR 0410's; `HostKeyAlias none` is ADR 0409's.

Threat model: the operator's `known_hosts` is already bound; the change only adds a refusal.

## Success

- An uppercase host refuses with a fixed message, and its lowercase form admits.
- An applicable uppercase entry refuses by line, including marker and negated forms.
- Inapplicable, hashed and port-22-bracketed uppercase entries admit.
- Each single-entry refusing fixture named below is shown to split the two clients.

## Validation

In `tests/test_direct_ssh_config.py`:

- Host case: focused-test — `_direct.resolve` with `HmC-R1.test` raises the fixed message
  without the host; `hmc-r1.test` admits. Red before change 1. The `_st42_refusal`
  fixture in `tests/scripts/test_live_test_preflight.py` moves to a lowercase host.
- Applicable patterns: focused-test — `HmC-R1.test`, `h?C-r1.test`, `*,!HMC-R1.test`,
  `@cert-authority HMC-R1.test`, `@revoked x,HMC-R1.test`, both markers before
  `#x,*,!HMC-R1.test`, `@ cert-authority` and `@\trevoked` before `*,!HMC-R1.test`, a
  `\r`-separated piece and an alias lookup refuse by line. Red before change 2.
- Read failure: focused-test — a read raising `OSError` refuses without the path.
- Ignored entries: focused-test — `Other.test`, `|1|<base64 with uppercase>|...`,
  `[HMC-R1.test]:22` and lowercase entries admit, and verification off skips the read.
- Agreement: focused-test — for the nine single-entry fixtures above, AsyncSSH's match
  differs from `ssh-keygen -F` when installed.
- ADR and spec links: task-test-not-applicable — prose checked by `just doc-links` only.
