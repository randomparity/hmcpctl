# Scope the ST42 direct SSH config check to applicable blocks

Issues #2095 and #2120. Decisions: [ADR 0400](../../adr/0400-scope-direct-ssh-config-admission-to-applicable-blocks.md),
[ADR 0408](../../adr/0408-admit-keepalive-directives-in-direct-ssh-config.md).

## Problem

The private ST42 selector in `src/hmcpctl/ssh/_direct.py` reads the account's
`~/.ssh/config` and refuses any directive other than `Host`, `HostName`, `Port`
and `HostKeyAlias`, any multi-pattern or wildcard `Host` line, and any
two-plus-field line, even inside blocks that cannot apply to the configured
HMC host. An ordinary operator config therefore refuses ST42 preflight, run and
recovery.

## Behavior

The selector reads the file once, line by line, and keeps OpenSSH's
first-obtained-value rule. Line numbers count physical lines from 1.

1. **Line form.** A line is split on LF. One CR at the end of a line is part of
   the line ending; any other CR refuses, because OpenSSH keeps it inside the
   line while the effective Python parser starts a new line there. Leading and
   trailing spaces and tabs are stripped. Blank lines and lines starting with
   `#` are skipped. Every other line must begin with a keyword
   (`[A-Za-z][A-Za-z0-9]*`) followed by end of line, whitespace, or one `=`
   with optional surrounding whitespace. Any other form refuses.
2. **Anywhere.** `Match` and `Include` refuse in every block.
3. **`Host` lines.** The arguments are split on spaces and tabs. Every argument
   must consist only of `A-Z a-z 0-9 _ . : - * ? ! ,`; anything else (quotes,
   `#`, `%`, brackets, `=`) refuses as undecidable. Applicability is computed
   under two semantics:
   - OpenSSH: each whitespace-separated argument is one pattern. A leading
     `!` negates it. `*` matches any run, `?` one character, every other
     character itself. A matched negated pattern makes the block inapplicable
     regardless of other patterns; otherwise the block applies when any
     positive pattern matches.
   - AsyncSSH: the arguments are joined with commas and split on commas into
     one pattern list with the same negation rule.

   Each semantics is evaluated case-sensitively and with both host and patterns
   lowercased. The block applies when all four results are true and does not
   apply when all four are false. Any disagreement refuses as undecidable.
4. **Before the first `Host`.** Lines apply.
5. **Inapplicable blocks.** All other directives are skipped without reading
   their values.
6. **Applicable blocks.** `HostName`, `Port` and `HostKeyAlias` take exactly
   one literal value (`[A-Za-z0-9_.:-]+`); a line with no value refuses
   without naming its first word. Every applicable `Port` must be
   decimal. The first applicable `HostName` must equal the configured host and
   the first applicable `Port` must equal 22 after removing leading zeros.
   Later applicable values are ignored, as in OpenSSH. The first applicable
   `HostKeyAlias` is returned; a value of `none` in any case refuses there
   ([ADR 0409](../../adr/0409-refuse-hostkeyalias-none-in-direct-ssh-config.md)), and so does a
   value with uppercase letters ([ADR 0410](../../adr/0410-refuse-mixed-case-hostkeyalias-in-direct-ssh-config.md)). `ServerAliveInterval` and `ConnectTimeout`
   take 1 to 9 ASCII digits, `ServerAliveCountMax` takes 1 to 9 ASCII digits
   without a leading zero, because AsyncSSH refuses a zero count, and `TCPKeepAlive` takes
   `yes`, `no`, `true` or `false` in any case; any other value refuses. These
   four are validated and then ignored. Every other directive refuses, which
   covers `ProxyJump`, `ProxyCommand`, `User`, `IdentityFile`,
   `StrictHostKeyChecking` and other settings in `Host *` and matching blocks.
7. **Refusal text** is `Direct SSH config line <n>: <Keyword> <reason>`. It
   names the line number and the first word of a keyword-and-value line as
   written, never the value or the `Host` patterns.

Preflight, run and recovery keep calling the same `resolve` and `_selection`
path. The bound connection still passes `config=None` to AsyncSSH.

## Failure model

Every parse ambiguity, unsupported form, or applicability disagreement raises
`ValueError` before any connection, subprocess or name resolution. An
unreadable or non-UTF-8 file keeps the existing integrity refusal. A missing
file admits with no settings.

- Actors and deployments: the local operator running ST42 preflight, run and
  recovery with their own `~/.ssh/config`.
- Invariants: the bound destination, account, credential and host-key trust
  equal what OpenSSH and AsyncSSH select from the same file; refusals never
  echo a value.
- Accepted: admitted keepalive and timeout values do not apply to the bound
  connection (excluded by the operator for #2120); OpenSSH-only value forms
  such as `1m` refuse, and the operator writes seconds instead.
- Covered elsewhere: `/etc/ssh/ssh_config` stays unread (ADR 0400); the
  `HostKeyAlias none` refusal is ADR 0409's; the mixed-case refusal is ADR 0410's; the
  configured-host and `known_hosts` case refusals are
  [ADR 0411](../../adr/0411-refuse-letter-case-disagreements-in-direct-ssh-host-key-lookup.md)'s.

## Threat model

The operator-written `~/.ssh/config` crosses into the admission decision;
#2120 widens that boundary by four directive names and adds none. The controls
are §6's closed name list and value grammar, discarded values, and
`config=None` on the bound connection (ADR 0408).

## Tests

Offline, in `tests/test_direct_ssh_config.py`, with the end-to-end admission
cases in `tests/test_live_st42_connection.py`:

- a `Host` line with thousands of `*` decides within a bounded child process;
- a valueless applicable line refuses without echoing its first word;
- inapplicable blocks with `IdentityFile`, `User`, `ProxyJump`,
  `ServerAliveInterval`, quoted and `=` values admit and match AsyncSSH;
- `Host *`, matching literal, wildcard and comma-list blocks with an
  unsupported directive refuse and name the line;
- negation (`Host * !host`, `Host !other`), comma lists that disagree between
  the two semantics, and case-only matches;
- `Match` and `Include` inside inapplicable blocks refuse;
- CRLF input admits and a lone CR refuses;
- first-value-wins for `HostName`, `Port` and `HostKeyAlias` across blocks;
- global and `Host *` keepalive and timeout settings admit, leave the selected
  connection unchanged and match AsyncSSH and `ssh -G`; their out-of-grammar
  values and other directives in applicable blocks refuse by line;
- an installed OpenSSH client, when present, agrees with the admitted
  `Port` and `HostKeyAlias` through `ssh -G -F`.
