# 0400 — Scope direct SSH config admission to applicable blocks

## Status

Proposed for #2095. The campaign reserved this number for review.

> **Amended by [ADR 0408](0408-admit-keepalive-directives-in-direct-ssh-config.md)** (2026-12-08)

## Context

The private ST42 selector binds the volume-group arm to the configured HMC host on
port 22 and to the host-key alias the account's OpenSSH configuration would apply.
It refused every directive except `Host`, `HostName`, `Port` and `HostKeyAlias`
anywhere in `~/.ssh/config`, and every wildcard or multi-pattern `Host` line. An
ordinary configuration with unrelated host blocks therefore refused preflight and
recovery, and the only workaround moved the file aside for the whole live window.

OpenSSH's ssh_config(5) applies a `Host` section only when the target matches one
of its whitespace-separated patterns and no negated pattern matches, and takes the
first value obtained for each directive. AsyncSSH, which reads the same file for
non-ST42 connections, joins and splits `Host` arguments on commas. The two parsers
also split lines differently at a lone CR, and OpenSSH treats `#` after
whitespace as a comment while AsyncSSH does not. Under OpenSSH 10.5p1, `ssh -G -F`
showed that a comma joined to a hostname does not match, that `Host` matching is
case-sensitive, and that `Host * !target` does not apply to the target.

## Decision

Ignore directives in `Host` blocks that cannot apply to the configured host. Decide
applicability under both OpenSSH and AsyncSSH pattern semantics, each with and
without lowercasing. Admit the block's directives as inapplicable only when all four
evaluations agree that it does not match. If they disagree, or the `Host` line
holds characters outside a literal-and-wildcard set, refuse.

Keep refusing `Match` and `Include` in every block, and every directive other
than `HostName`, `Port` and `HostKeyAlias` in an applicable block, including
`Host *`. The first applicable `HostName` must equal the configured host. The
first applicable `Port` must be 22. A CR other than one ending a line refuses.
Refusals name the line number and directive keyword, not the value. The specification
[2026-12-07-direct-ssh-config-scope](../workflow/specs/2026-12-07-direct-ssh-config-scope.md)
defines the grammar.

## Consequences

Operators keep their SSH configuration in place during live windows when unrelated
blocks use other directives. A block that could apply to the HMC, or whose
applicability depends on parser or case differences, still refuses, so the bound
transport cannot diverge from what the account's `~/.ssh/config` selects in either
client. The system-wide `/etc/ssh/ssh_config` remains outside the check, as before. The
selector now carries its own pattern matcher, which must follow any OpenSSH change
to `Host` semantics; the optional `ssh -G` comparison test detects drift on hosts
with an OpenSSH client. A lone CR that was accepted before now refuses.

## Considered & rejected

- Delegate matching to AsyncSSH's config parser — verified: `asyncssh/config.py`
  `_match_host` splits `Host` arguments on commas, which OpenSSH 10.5p1 does not.
  Adopting one parser would admit a block the other applies.
- Run `ssh -G` at admission — verified: `ssh -G` evaluates `Match exec` and fails
  on unknown keywords in any block; it adds a subprocess to an admission path that
  must not execute anything, and the bound connection does not use the CLI.
- Ignore unsupported directives everywhere — rejected by issue #2095, which keeps
  refusal for anything that can apply to the target.
