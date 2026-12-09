# Decide the non-case known_hosts splits in the direct SSH host-key lookup

Issue #2167. Decision: [ADR 0412](../../adr/0412-decide-non-case-known-hosts-splits-in-direct-ssh-host-key-lookup.md).

## Problem

AsyncSSH matches the peer address, ends lines and splits fields on more characters than
OpenSSH, so it can trust a `known_hosts` key OpenSSH would not.

## Scope

In `src/hmcpctl/ssh/_direct.py`, a clean extension of the #2162 scan (no ownership change):

1. `_known_hosts(target, name)` replaces `_known_hosts_case`. It reads the resolved file once,
   decodes strict UTF-8 (a decode error refuses at the line holding the bad byte), and for each
   LF line, after removing one trailing CR, refuses in this order: a `str.isspace()` character
   other than space or tab, or NUL; ADR 0411's uppercase check (now on the line alone); a line AsyncSSH's
   `load` raises `ValueError` on; an AsyncSSH host field with an empty comma-separated pattern
   or hashing the empty string (not via `match`, which calls `getaddrinfo`). It returns a `_NameOnlyKnownHosts` loaded from the checked lines.
2. `_NameOnlyKnownHosts(asyncssh.SSHKnownHosts)` overrides `match` to pass an empty address.
3. `_trust_sources` returns the three paths and that object; `_selection` returns it third;
   `connection_overrides` binds it as `known_hosts`. `DirectSSH` is unchanged.
4. `tests/test_live_st42_connection.py`: its `known_hosts` override assertion moves from the
   path to the name-only object (outside the #2167 file hint; named in the PR).

### Failure model

- Actors and deployments: the local operator running ST42 preflight, run and recovery with
  their own `~/.ssh`.
- Invariants: for a lookup name, AsyncSSH trusts only the keys OpenSSH's name lookup would
  trust, except the accepted class below; a refusal names the line, never a value.
- Accepted: CIDR patterns against an IP-literal lookup name (owned by #2172); over-refusal of
  NBSP or other Unicode spaces in comments; non-ASCII `?` (ASCII names, ADR 0412).
- Covered elsewhere: letter case (ADR 0411), alias forms (ADR 0409, 0410), X.509 trust
  sources (unchanged).

Threat model: the bound file is the operator's own; AsyncSSH now matches as OpenSSH's name lookup does.

## Success

- A known host listed only under the peer address is not trusted; the lookup name still is.
- Each split fixture (CR, `\v`, `\f`, NEL, NBSP, NUL inside a line; empty pattern; empty-name hash;
  non-UTF-8; unloadable line) refuses by line without echoing it.
- CRLF, a non-ASCII `?` pattern and ADR 0411's admitted fixtures admit; its CR and NBSP
  refusal fixtures now refuse under the whitespace rule.

## Validation

In `tests/test_direct_ssh_config.py` unless named:

- Peer address: focused-test — the bound object matches a name entry and ignores an entry for
  `192.0.2.10` given as the address; the live-connection test receives that object. Red before
  change 2.
- Refusals: focused-test — the fixtures above raise `Direct SSH known_hosts line <n>: ...`
  with no fixture value in the message. Red before change 1.
- Admissions: focused-test — CRLF and `h?.test,ü?x` admit; other ADR 0411 tests stay green.
- Agreement: focused-test — the whitespace fixtures split `ssh-keygen -F` and AsyncSSH, and
  the CRLF and `?` fixtures agree, when `ssh-keygen` is installed.
- ADR and spec prose: task-test-not-applicable — prose, checked by `just doc-links` only.
