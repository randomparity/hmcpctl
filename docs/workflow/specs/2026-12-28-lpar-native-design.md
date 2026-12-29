# Native LPAR profile and Ethernet evidence

## Problem and scope

#2654 extends [LPAR readiness](2026-12-28-lpar-readiness-design.md) before #2635.
Partition agreement alone does not establish which partition owns a profile or
adapter. Keep the command and CSV reader in `scripts/check_lpar_lifecycle.py`.
A second script would have to repeat admission and inventory checks. No caller
migration or change to the production API is needed.

## Global Constraints

Use Python >=3.11 and the locked app environment on macOS arm64 and Linux amd64.
Keep names exact, use the existing approved read path and simulate both labs offline.
No new dependencies, hardware access, stored baseline or release credit.

## Success

- After #2653 confirms both populations, check native profiles before reading
  virtual Ethernet adapters on the same system. Require at least one row per
  inventory system-wide. Neither inventory implies a row for each partition.
- For both reads use the existing fixed-width CSV grammar. Require printable,
  nonempty, unpadded fields. Accept quoted commas and doubled quotes. Reject
  stray quotes, including inside unquoted profile and switch names.
- Match each returned parent name and decimal ID together against the verified
  partition list, including VIOS. Per parent, require unique decoded profile
  names and unique adapter slots. Use the ranges from `e337670b4` for canonical
  ASCII decimal slots (1–65535) and port VLAN IDs (1–4094). Require a nonzero
  unicast MAC of 12 hex digits and a switch name. MACs are not inventory keys.
- Exercise the documented read sequence, failures and interruptions in both
  synthetic labs. Preserve the single private-safe result and exit codes.

## Failure model

- **Actors and deployments** — An approved operator in a clean checkout with
  complete visibility of a stable system.
- **Invariants and assets at stake** — Private evidence, exact ownership and
  read-only operation. Malformed, missing or interrupted reads cannot pass.
- **Accepted failure classes** — Empty inventories stop the check on incompatible
  systems. Sequential samples cannot prove visibility of unreported resources
  or detect later drift. The operator confirms visibility and stability.
- **Covered elsewhere** — #2653 verifies admission and partition identities.
  #2635 must repeat the checks before creation. The operator owns recovery.

### Threat model

- **Boundaries** — Widen the existing SSH inventory to two more reads. No new
  entry point or output channel.
- **Actors** — Trust the prepared host and approved routes. Validate HMC replies.
- **Controls** — Reuse the existing approval, shell-quoted system, fixed commands,
  host-key verification, 1 MiB limit per read and suppressed diagnostics. Check
  fields and ownership before success. Expose only the baseline result.
- **Outside scope** — Compromised hosts or dishonest inventory sources defeat
  the approved environment and visibility assumptions.
