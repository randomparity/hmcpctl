# 0408 — Admit keepalive and connect-timeout directives in the direct SSH config

## Status

Proposed for #2120. Amends the clause of
[ADR 0400](0400-scope-direct-ssh-config-admission-to-applicable-blocks.md) that refuses
every directive other than `HostName`, `Port` and `HostKeyAlias` in an applicable block.

## Context

ADR 0400 refuses every other directive before the first `Host`, in `Host *` and in blocks
matching the HMC. Global keepalive settings such as `ServerAliveInterval` are common there,
so ST42 preflight refused ordinary configurations and an operator had to wrap their global
settings in `Host * !<hmc>` to run a live test. The bound connection passes `config=None`
to AsyncSSH, so it never applies these settings.

## Decision

In an applicable block, admit and ignore exactly four directives:

| Directive | Value | Why it cannot change the bound session's security |
|---|---|---|
| `ServerAliveInterval` | 1–9 ASCII digits | client keepalive timing only |
| `ServerAliveCountMax` | 1–9 ASCII digits, no leading zero | keepalive failure count only |
| `ConnectTimeout` | 1–9 ASCII digits | TCP connect deadline only |
| `TCPKeepAlive` | `yes`, `no`, `true`, `false`, any case | socket option only |

None selects a destination, account, credential, authentication method or host-key
source. The value grammar is a subset both parsers accept: AsyncSSH refuses a zero
`ServerAliveCountMax`, which OpenSSH accepts. Any other value, including OpenSSH time
forms such as `1m`, refuses by line and keyword.
Values are discarded: the selector returns only the `HostKeyAlias`, and the bound
connection still reads no configuration. Every other directive still refuses, as do
`Match` and `Include` everywhere.

## Consequences

Global keepalive and connect-timeout settings no longer block ST42 preflight, run or
recovery. The operator's values do not apply to the bound connection. Adding a directive
needs a new record showing that it cannot affect destination, identity, authentication or
host-key handling and that both parsers read its admitted values alike.

## Considered & rejected

- **Validate values as any literal token.** verified: with OpenSSH 10.5p1 `ssh -G` and
  AsyncSSH 2.24.1 (macOS arm64), `ServerAliveInterval 1m` reads as 60 in OpenSSH and
  fails AsyncSSH's integer parse; `ServerAliveCountMax 3_0` reads as 30 in AsyncSSH and
  fails OpenSSH; `ConnectTimeout 9999999999` fails OpenSSH and parses in AsyncSSH. Such a
  file makes one parser refuse the whole configuration, which breaks the agreement both
  selectors keep.
- **Ignore every non-routing directive by a denylist.** judgment: a denylist admits
  each new OpenSSH directive before anyone has judged it, at a security boundary.
- **Apply the admitted values to the bound connection.** judgment: excluded by the
  operator for #2120; it would add a configuration input to a transport ADR 0400 keeps
  config-free.
- **Keep refusing (do nothing).** judgment: the refusal forces operators to edit a global
  configuration for a setting that cannot change what ST42 connects to.
