# Admit one known_hosts grammar for direct SSH (#2175, #2172)

## Problem

ADR 0412 left four splits where AsyncSSH 2.24.1 trusts a `known_hosts` key OpenSSH 10.5p1
does not: lenient base64 in hashed fields and key blobs, a spaced or tab-led marker, key
algorithms or RSA sizes only AsyncSSH loads, and address patterns AsyncSSH reads as IP
networks for an IP-literal lookup name. Decision: [ADR 0413](../../adr/0413-admit-one-known-hosts-grammar-in-direct-ssh-host-key-lookup.md).

## Scope

`_line_refusal` in `src/hmcpctl/ssh/_direct.py` admits a non-comment line only when it fullmatches
`[@<marker> ]<field> <algorithm> <blob>[ <comment>]` (space/tab runs; marker
`cert-authority` or `revoked` followed by a space), and:

- a field starting `|` is `|1|<salt>|<hash>`, each the canonical base64 of 20 bytes;
- `<blob>` is canonical padded base64 that AsyncSSH imports as a public key of
  `<algorithm>`, one of `ssh-ed25519`, `ssh-rsa` (1024 to 16384 bits),
  `ecdsa-sha2-nistp256/384/521`, `sk-ssh-ed25519@openssh.com`,
  `sk-ecdsa-sha2-nistp256@openssh.com`;
- a plain field AsyncSSH routes to its pattern matcher matches the lookup name the same
  under AsyncSSH's `HostPatternList` (CIDR first) and OpenSSH's wildcard list.

Other lines refuse as `Direct SSH known_hosts line <n>: <reason>`. ADR 0412 and 0411 checks keep
their messages; the grammar replaces `_host_fields`, `_asyncssh_field` and the generic load
message. No ownership transition: `_direct.py` keeps the policy.

### Failure model

1. Actors and deployments: the local operator whose `~/.ssh/known_hosts` ST42 preflight, run
   and recovery read; the HMC peer whose host key is checked. Boundary: file text entering
   AsyncSSH's trust store; control: this grammar, refusing before load.
2. Invariants and assets: AsyncSSH never trusts a key, CA or non-revocation OpenSSH would not
   for the lookup name; refusals never echo host, pattern or key.
3. Accepted failure classes: lines outside the grammar that the clients read alike (an
   all-tab marker line, an unpadded blob, a key type neither loads) refuse; `ssh` and
   `ssh-keygen` never write them and the remedy is to rewrite or remove the line.
4. Covered elsewhere: case (ADR 0411); line breaks, peer address and empty names (ADR 0412);
   X.509 trust files (ADR 0223). Deferrals: none.

## Success

1. Each split form named in Problem refuses by line number.
2. `ssh-keygen` written forms (plain, hashed, `@cert-authority`, `@revoked`) for the listed
   algorithms still admit, and existing ADR 0411/0412 tests pass.
3. For the split forms, `ssh-keygen -l -F` and AsyncSSH disagree; for admitted forms they agree.

## Validation

- Grammar refusals — Mode: focused-test; `tests/test_direct_ssh_config.py`
  `test_split_known_hosts_line_refuses_by_line_without_its_value` new cases (comma hash,
  stray-bit and short salt, junk key, unknown/DSA/small-RSA key, spaced/tab marker, CIDR,
  negated CIDR, IPv6 network); red before the change, green with
  `just test-group` covering the file.
- Agreement — Mode: focused-test; new parametrized test running `ssh-keygen -l -F` against
  AsyncSSH for split and admitted forms (skipped without `ssh-keygen`); red if a form agrees.
- Admitted forms — Mode: focused-test; existing admit tests plus hashed, CA, revoked and
  ECDSA/RSA cases.
- ADR 0413 — Mode: task-test-not-applicable; prose decision record with no executable consumer
  beyond `just adr-numbering` and `just doc-links`.
