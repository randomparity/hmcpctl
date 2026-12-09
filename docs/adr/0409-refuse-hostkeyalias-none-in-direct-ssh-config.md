# 0409 — Refuse `HostKeyAlias none` in the direct SSH config

## Status

Proposed for #2129. Extends
[ADR 0400](0400-scope-direct-ssh-config-admission-to-applicable-blocks.md) and
[ADR 0408](0408-admit-keepalive-directives-in-direct-ssh-config.md) for the value of an
applicable `HostKeyAlias`; their decisions are unchanged.

## Context

The ST42 selector returns the first applicable `HostKeyAlias` and the bound connection passes
it to AsyncSSH. It dropped a value of `none`, in any case, so the connection looked up the host
key under the configured host name. The two parsers that read `~/.ssh/config` disagree on that
value: AsyncSSH stores `none` as no alias, while OpenSSH keeps `none` as a literal alias and
looks up the host key under that name. ADR 0400 refuses whenever the parsers can disagree about
what applies, so that the bound transport cannot diverge from either client.

## Decision

Refuse the first applicable `HostKeyAlias` when its value equals `none` in any case, with the
line number and keyword, before any connection: `Direct SSH config line <n>: HostKeyAlias ...`.
The refusal names the reserved word, never the operator's value as written. A later applicable
`HostKeyAlias none` stays ignored, because both parsers keep the first value. An alias equal to
the configured host is still returned as no alias.

## Consequences

A configuration whose first applicable alias is `none` now refuses ST42 preflight, run and
recovery where it was admitted before; the operator removes the line or names a real alias.
To recover a run recorded before this change, set the value to the configured HMC host, which
the selector reads as no alias and so reproduces the recorded source. Removing the line does the
same only when no later applicable `HostKeyAlias` exists; naming another alias changes the source
and recovery refuses.
The selector keeps one rule for parser disagreements instead of choosing one parser's reading.
Mixed-case aliases, which OpenSSH lowercases and AsyncSSH does not, are outside this record and
owned by #2134.

## Considered & rejected

- **Match OpenSSH and bind the literal alias `none`.** verified: with OpenSSH 10.5p1 on macOS
  arm64, `ssh -G -F <file> h.test` prints `hostkeyalias none` for both `HostKeyAlias none` and
  `HostKeyAlias NoNe`, and nothing for an empty file; AsyncSSH 2.24.1 `config.py`
  `SSHConfig._set_string` stores any-case `none` as `None`. Binding the literal makes ST42
  disagree with the AsyncSSH transport that reads the same file for other connections.
- **Keep dropping the alias (do nothing).** verified: the same `ssh -G` run shows OpenSSH looks
  up the key under `none`, so the bound connection silently follows AsyncSSH against ADR 0400's
  refuse-on-disagreement rule.
- **Refuse every applicable `HostKeyAlias none`, not only the first.** judgment: later values are
  ignored alike by both parsers, so refusing them blocks configurations without a disagreement.
