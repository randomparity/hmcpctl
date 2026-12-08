# Harden the ST42 direct SSH selector and share its source checks

Issue #2129, part of #2112. Decision: [ADR 0407](../../adr/0407-refuse-hostkeyalias-none-in-direct-ssh-config.md).
Config grammar: [direct SSH config scope](2026-12-07-direct-ssh-config-scope.md).

## Problem

`_selection` in `src/hmcpctl/ssh/_direct.py` lets a `RuntimeError` from home-directory
resolution escape as a traceback, drops `HostKeyAlias none` although OpenSSH keeps it as a
literal alias, and has cyclomatic complexity 9. The vg-lifecycle preflight
(`_establish_st42_sources` in `scripts/live_test_preflight.py`) re-lists the REST/native and
direct SSH checks that `st42_connection.source` composes.

## Behavior

1. **Home resolution.** One helper `_home_path(path, remedy)` expands `~` in `path` and turns a
   `RuntimeError` into `ValueError(remedy)`. For `~/.ssh` the remedy is `Direct SSH cannot
   resolve the operator home directory; set HOME to the account's home directory`; for the
   configured `ssh_key_file` it is `Direct SSH cannot expand the configured SSH key path;
   configure an absolute SSH key path`. Neither message carries a path.
2. **`HostKeyAlias none`.** Per ADR 0407, the first applicable `HostKeyAlias` whose value is
   `none` in any case refuses as `Direct SSH config line <n>: HostKeyAlias is none, which OpenSSH
   reads as an alias and AsyncSSH as no alias; remove it or name a real alias`. Later
   applicable values stay ignored. An alias equal to the configured host still returns `None`.
3. **Complexity.** `_selection` delegates alias resolution and trust-source resolution to two
   helpers, and `_admit` delegates the literal-directive checks to one helper. Each of the
   three functions and the new helpers measures at most 8 with
   `ruff check --select C901 --config 'lint.mccabe.max-complexity=8'`. `DirectSSH` values and
   every other refusal are unchanged.
4. **Shared composition.** `st42_connection` defines `ssh_source(config)` and
   `SOURCES = (("REST/native", native_source), ("direct SSH", ssh_source))`. `source(config)`
   merges the `SOURCES` results in order and returns the same dict as before.
   `_establish_st42_sources` iterates `SOURCES`, keeps its `OSError` and `ValueError` handling,
   and still prints `ST42 preflight could not establish the <label> source: <reason>`.

## Failure model

- Actors and deployments: the local operator running ST42 preflight, run and recovery with
  their own `HOME` and `~/.ssh/config`.
- Invariants: for a first applicable alias of `none` in any case, the selector refuses before
  any connection instead of choosing one parser's reading; refusals never echo a value or path.
- Accepted: a configuration whose first applicable alias is `none` stops admitting (ADR 0407);
  a relative `HOME` is used as given, as before; a mixed-case alias, which OpenSSH lowercases,
  stays admitted as written because the divergence fails closed at AsyncSSH's known-hosts lookup.
- Covered elsewhere: config grammar and applicability (ADR 0400, ADR 0408).

## Threat model

The operator-written `~/.ssh/config` and environment cross into admission. This change narrows
the admitted alias values and adds no boundary. Controls: the refusal in behavior 2, the
fixed home-resolution message, and `config=None` on the bound connection (ADR 0400).

## Tests

- `tests/test_direct_ssh_config.py`: `HostKeyAlias none`, `NONE` and `NoNe` as the first
  applicable alias refuse by line; a later applicable `none` after a real alias admits and
  returns the first alias.
- `tests/test_live_st42_connection.py`: the `HostKeyAlias NoNe` case leaves the admitted list
  for the refusal list; `HOME` unset with an unresolvable account refuses with the home message,
  and an `ssh_key_file` of `~nosuchuser-R1/key` with the key-path message.
- `tests/scripts/test_live_test_preflight.py`: an unresolvable home names the direct SSH source;
  a test that replaces `st42_connection.SOURCES` shows the preflight iterates the shared tuple.
