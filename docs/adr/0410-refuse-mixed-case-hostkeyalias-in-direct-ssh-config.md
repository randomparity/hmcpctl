# 0410 — Refuse a mixed-case `HostKeyAlias` in the direct SSH config

## Status

Proposed for #2134. Extends
[ADR 0400](0400-scope-direct-ssh-config-admission-to-applicable-blocks.md) and
[ADR 0409](0409-refuse-hostkeyalias-none-in-direct-ssh-config.md) for the value of an
applicable `HostKeyAlias`; their decisions are unchanged.

## Context

The ST42 selector returns the first applicable `HostKeyAlias` as written and the bound
connection passes it to AsyncSSH. OpenSSH lowercases the alias before its known-hosts lookup.
AsyncSSH keeps the case and matches known-hosts patterns case-sensitively, so a negated or
exact pattern can trust a key under one client that the other would not, or find no key at
all. ADR 0400 refuses whenever the parsers can disagree.

## Decision

Refuse the first applicable `HostKeyAlias` whose value differs from its lowercase form, with
the line number and keyword, before any connection: `Direct SSH config line <n>: HostKeyAlias
has uppercase letters ...`. The refusal never echoes the value. A value of `none` in any case
keeps ADR 0409's refusal. Later applicable aliases stay ignored, because both parsers keep
the first value.

## Consequences

A configuration whose first applicable alias has uppercase letters now refuses ST42 preflight,
run and recovery where it was admitted before. Lowercasing the alias restores admission and
leaves OpenSSH's lookup unchanged. A run recorded before this change with such an alias
recorded the value as written, which the selector now refuses, and removing or lowercasing the
line changes the recorded source, so recovery of that run refuses; recover it with a build
that predates this change. When the configured HMC host has uppercase letters, ADR 0409's
advice to set the alias to that host now refuses too. Uppercase letters in the configured
host or in known-hosts patterns are outside this record.

## Considered & rejected

- **Bind the lowercased alias.** judgment: the selector would pass AsyncSSH a value other
  than the one AsyncSSH reads from the same file for other connections, choosing OpenSSH's
  reading over AsyncSSH's instead of refusing the disagreement as ADR 0400 does; the operator
  chose refuse for #2134.
- **Keep the alias as written (do nothing).** verified: OpenSSH 10.5p1 on macOS arm64,
  `ssh -G -F <file> h.test` with `HostKeyAlias MiXeD-alias.example` prints
  `hostkeyalias mixed-alias.example`; AsyncSSH 2.24.1 `SSHClientConnectionOptions` reads the
  same file as `MiXeD-alias.example`, and `import_known_hosts("*,!mixed-alias.example <key>")`
  matches the key for `MiXeD-alias.example` but not for `mixed-alias.example`. AsyncSSH would
  trust a key OpenSSH excludes.
- **Refuse every applicable mixed-case alias, not only the first.** judgment: later values
  are ignored alike by both parsers, so refusing them blocks configurations without a
  disagreement.
