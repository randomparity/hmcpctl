# Check the managed system twice before reporting LPAR readiness

## Purpose

#2659 extends the [control check](2026-12-29-lpar-control-design.md) and
[unused-name check](2026-12-28-lpar-readiness-design.md) in the same script.
Both need two observations of the approved managed system in operating state.

## Global Constraints

Use Python >=3.11 and the locked app environment on macOS arm64 and Linux amd64.
Keep names exact and UUID spelling on requests. No live testing or release credit.

## Success

- Call `api.get_system` twice by name. Each call needs its own successful bounded
  UUID detail with one Atom entry, either alone or in a complete feed. Refuse
  sparse results and fallback searches. Match the approved name and UUID against
  both snapshots, both original details and independent SSH system inventory.
- Check the entry ID, supplied SystemUUID and direct Metadata/Atom/AtomID,
  operating State, SELF links and system scope of related links. Reject competing
  or misplaced evidence, reported pending work and unreadable values. Permit
  unrelated partition data and descriptions within system configuration.
- Each detail needs one positive decimal ConfigurableSystemMemory in MiB directly
  under its AssociatedSystemMemoryConfiguration. Compare the two limits numerically.
- Keep the guest, profile and network checks, safe result and exit codes. Exercise
  either failure position and valid XML in both offline labs and both modes.

## Why inspect the reply

The facade already checks direct UUIDs in `_api_inventory._check_identity`.
Its snapshot can be sparse, and projection loses placement and scalar shape.
The memory path in `operations/lpar/memory/bounds.py` uses a client read that
bypasses the snapshot and permits a missing bound. Extend the script's original
response check once so it stands on its own. Leave production behavior unchanged.

## Failure model

- **Actors and deployments** — Approved operator on a clean checkout with full visibility.
- **Invariants and assets** — Correct attribution, complete private samples, no resource writes.
- **Accepted failures** — Hidden changes between samples cannot be detected. Unsupported
  replies may fail closed because the script cannot establish agreement.
- **Covered elsewhere** — Operator approval and recovery, #2635 fresh checks, limit
  enforcement and writes, #2652 attachment and profile save.

### Threat model

- **Boundaries** — No new input or output. Repeat the existing authenticated REST read.
- **Actors** — Trust the prepared host and approved routes. Validate operator arguments
  and HMC data, including values other administrators control.
- **Controls** — Keep explicit approval, override rejection, TLS, SSH host checks,
  bounded reads, origin and XML checks, quoted selectors and private failures.
- **Outside scope** — Host compromise or consistent concealment violates those assumptions.
