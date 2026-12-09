# Refuse a mixed-case `HostKeyAlias` in the direct SSH selector

Issue #2134. Decision: [ADR 0410](../../adr/0410-refuse-mixed-case-hostkeyalias-in-direct-ssh-config.md).
Config grammar: [direct SSH config scope](2026-12-07-direct-ssh-config-scope.md).

## Problem

`_literal` in `src/hmcpctl/ssh/_direct.py` returns the first applicable `HostKeyAlias` as
written. OpenSSH lowercases it before the known-hosts lookup; AsyncSSH matches known-hosts
patterns case-sensitively, so the two clients can select different host keys.

## Scope

In `_literal`, after the ADR 0409 `none` check, the first applicable `HostKeyAlias` whose
value differs from `value.lower()` refuses as `Direct SSH config line <n>: HostKeyAlias has
uppercase letters, which OpenSSH lowercases and AsyncSSH matches as written; write the alias
in lowercase`. `none` in any case keeps ADR 0409's message. Later applicable aliases stay
ignored, as in both parsers. No other directive or function changes. The config-scope spec's
`HostKeyAlias` sentence gains one cross-reference to ADR 0410. No ownership transition.

### Failure model

- Actors and deployments: a local operator running ST42 preflight, run or recovery with their
  own `~/.ssh/config`; the config is operator-written input the selector does not produce.
- Boundary: config text to the bound AsyncSSH host-key lookup (existing, narrowed, not widened).
  Control: the literal check above; the refusal names line and keyword, never the value.
- Invariant: the bound connection verifies the host key OpenSSH would verify for the same file.
- Accepted: a config whose first applicable alias has uppercase letters now refuses where it
  was admitted; the operator lowercases it, which OpenSSH reads identically.
- Accepted: an alias equal to a configured host that has uppercase letters now refuses
  instead of reading as no alias.
- Covered elsewhere: `none` (ADR 0409); `Host` pattern case (ADR 0400's four-way check);
  a configured HMC host with uppercase letters, which OpenSSH also lowercases, is outside
  this charter and reported as a follow-up candidate.

## Success

1. A first applicable `HostKeyAlias` with any of `A`-`Z` refuses with the text above.
2. The refusal text never contains the alias value.
3. A later applicable mixed-case alias is ignored; a lowercase alias is returned unchanged.
4. `HostKeyAlias NoNe` still refuses with ADR 0409's message.

## Validation

- Contract 1, 2: `focused-test` — `tests/test_direct_ssh_config.py`, mixed-case rows in the
  line-refusal table plus an exact-message test asserting the value is absent; red before the
  change (the alias is returned); green with
  `uv run --no-sync pytest tests/test_direct_ssh_config.py -q`.
- Contract 3: `focused-test` — admitted-table rows: lowercase alias returned, and a first
  lowercase alias followed by a later mixed-case one returns the first; same command.
- Contract 4: `focused-test` — the existing `NoNe` exact-message test stays green.
- Config-scope spec cross-reference: `task-test-not-applicable` — prose link, checked by
  `just doc-links`, not by behavior.
