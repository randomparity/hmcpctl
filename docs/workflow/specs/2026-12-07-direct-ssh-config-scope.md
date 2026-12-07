# Scope the ST42 direct SSH config check to applicable blocks

Issue #2095. Decision: [ADR 0400](../../adr/0400-scope-direct-ssh-config-admission-to-applicable-blocks.md).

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
   `HostKeyAlias` is returned. Every other directive refuses, which covers
   `ProxyJump`, `ProxyCommand` and other settings in `Host *` and matching
   blocks.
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
- an installed OpenSSH client, when present, agrees with the admitted
  `Port` and `HostKeyAlias` through `ssh -G -F`.
