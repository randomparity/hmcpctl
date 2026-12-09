# 0411 — Refuse letter-case disagreements in the direct SSH host-key lookup

## Status

Proposed for #2162. Extends
[ADR 0400](0400-scope-direct-ssh-config-admission-to-applicable-blocks.md) and
[ADR 0410](0410-refuse-mixed-case-hostkeyalias-in-direct-ssh-config.md) from the alias to the
configured host and the `~/.ssh/known_hosts` host patterns; their decisions are unchanged.

## Context

The ST42 selector binds the configured HMC host and `~/.ssh/known_hosts` for AsyncSSH.
OpenSSH lowercases the host name before its known-hosts lookup and compares host patterns
without regard to case. AsyncSSH looks up the name as given and matches patterns
case-sensitively. So an uppercase configured host, or an uppercase pattern such as
`HMC-R1.test` or `*,!HMC-R1.test`, makes the two clients trust different keys from the same
file. ADR 0400 refuses whenever the parsers can disagree.

## Decision

Refuse, before any connection and without echoing a value:

1. a configured HMC host that differs from its lowercase form; and
2. an entry of the bound `known_hosts` file whose host-pattern field has an ASCII uppercase
   letter and applies to the lookup name, the bound alias or else the host. An entry applies
   when its comma-separated pattern list, with `*`, `?` and `!` negation, matches the name
   either as written or with the patterns lowercased. The pattern is the first field, or the
   second after an `@cert-authority` or `@revoked` marker. The refusal reads
   `Direct SSH known_hosts line <n>: host pattern has uppercase letters ...`.

Hashed (`|1|...`) entries never refuse: both clients hash the same lowercase name. Bracketed
`[host]:port` patterns never match the port-22 lookup in either client, so they apply only
through a wildcard, and are judged like any other pattern. Entries that apply to neither
reading, such as other hosts, are ignored.

## Consequences

A configuration with an uppercase host, or with an applicable uppercase known-hosts pattern,
now refuses ST42 preflight, run and recovery where it was admitted before; lowercasing the
host or the pattern restores admission and leaves OpenSSH's lookup unchanged. A run recorded
with an uppercase host refuses recovery; recover it with a build that predates this change.
The check reads the file the selector already resolves, so a file edited between selection and
connection is checked again when `connection_overrides` re-selects. Matching on the peer IP
address, which AsyncSSH performs and OpenSSH skips by default, is outside this record.

## Considered & rejected

- **Lowercase the host and patterns before binding.** judgment: the operator chose refuse for
  #2162, and lowercasing would pick OpenSSH's reading over AsyncSSH's rather than refusing the
  disagreement as ADR 0410 does.
- **Do nothing.** verified: OpenSSH 10.5p1 (macOS arm64) `ssh -G -F /dev/null HmC-R1.test`
  prints `hostname hmc-r1.test`; with one-line files and lookup name `hmc-r1.test`,
  `ssh-keygen -F` finds `HmC-R1.test`, `h?C-r1.test` and `@cert-authority HMC-R1.test` but not
  `*,!HMC-R1.test`, while AsyncSSH 2.24.1 `import_known_hosts(...).match("hmc-r1.test", "",
  None)` finds only `*,!HMC-R1.test`.
- **Refuse every uppercase pattern in the file.** judgment: entries for other hosts cannot
  change the HMC's trusted keys, so refusing them blocks ordinary files without a disagreement.
- **Refuse only when the two readings differ.** judgment: one rule is easier to state and to
  fix than a comparison of two readings the operator cannot see, and the operator's approach
  for #2162 names every applicable uppercase entry.
