# Reversible DLPAR checks for an owned guest

## Scope

Under #2636 and #2630 one operator runs `scripts/check_lpar_dlpar.py` after
[approval and preparation](../../live-testing.md). #2633 allows expansion only.
No hardware access, shared runner, product change or release credit follows.
The check owns this comparison. The existing facade owns the writes, including
authorization and ETags. No caller or contract migrates.

## Global Constraints

Use Python 3.11 or later and existing dependencies. Keep CI and just recipes offline.
Use exact names, validated UUIDs and one existing named profile with verified TLS and SSH.
Never print equipment identifiers, credentials or raw errors.

## Success

1. Bind the clean deployed SHA, HMC host, operating frame and owned disposable
   AIX/Linux guest by approved names and UUIDs. Require a stable partition ID,
   running and idle with active RMC, dedicated resources and both DLPAR capabilities.
   Require the named current profile with sync Disabled. Check guest limits and
   available frame capacity for one more processor and one more memory region.
2. Compare direct HMC processor and memory current, pending and runtime values
   with REST evidence. Start with aligned allocations. Record the current
   profile's saved desired pair separately. For example, two CPUs may be running
   while the profile specifies one. Profile sync On could overwrite that baseline.
3. Call `api.set_lpar_processors` for one extra CPU. Require unchanged saved
   settings and memory, and the exact live increase. Restore with the same
   setter and verify the full baseline before doing likewise for one memory region
   via `api.set_lpar_memory`. Neither acknowledgment proves effect.
   Check the setter's fresh document too. A new desired count there would
   otherwise be overwritten even with a matching ETag.
4. After dispatch, use the product's submission evidence. Only interruption
   before a reply or transport loss with unknown submission permits a bounded
   observation for recovery. Refusals, including translated errors, stop writes
   even if the guest matches the proposed change. Contradictory successful replies
   also stop writes. Reverse a proven temporary state once. No replay.
   Drift, unreadable evidence or uncertain completion stops later writes. A failed
   operation stays failed after cleanup. Emit two short operation results with
   scenario, full commit when available, outcome and cleanup. Exit zero only
   for two verified round trips. Rehearse in two synthetic labs using real
   facade calls with simulated HTTP and SSH.

## Failure model

- Actors and deployments — approved operator in a clean prepared checkout,
  exclusive access through recovery, and offline testers.
- Invariants and assets at stake — guest identity, availability, ownership,
  independent allocations and saved values, private records and honest outcomes.
- Accepted failure classes — unsupported or slow observations can stop a valid
  run. A private recovery procedure bounds the cost of conservatively refusing.
- Covered elsewhere — operator owns exclusivity, approval, private baselines,
  interrupted processes and unresolved recovery. #2279 owns qualification.

## Threat model

- Added boundaries — invocation, profile and Git inputs, REST and native
  results, two scoped resource changes and their reversals, terminal output.
  No product boundary widens.
- Actors — trust the operator, checkout and approved HMC. Treat ambient
  overrides, stale selections and incomplete observations as unreliable.
- Controls — reject overrides, require explicit arguments and trust checks,
  quote native selectors, bound reads, compare identities and effects, retain
  product ownership checks without override and suppress private diagnostics.
- Out of scope — a compromised station or HMC and unobserved concurrent writers
  violate operator preconditions. General protocol validation stays in the product.
