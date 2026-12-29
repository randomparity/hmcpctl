# Verify one disposable LPAR from admission through deletion

## Purpose

Implement #2635 under [the approved redesign](https://github.com/randomparity/hmcpctl/issues/2635#issuecomment-8195615815).
Replace the interim read command. Keep the checks from #2653, #2654, #2657 and #2659
in one script, with one client and a private in-memory baseline. No saved proof or
existing guest can authorize a write. Hold execution and #2643 for #2652.

## Global Constraints

Use Python >=3.11 and the locked app environment on macOS arm64 and Linux amd64.
Keep exact names and original UUID spelling on requests. No live testing or release credit.

## Success

1. Require the approved clean commit, named profile, trusted routes, explicit REST
   port, finite positive timeouts and exact endpoint and system selectors. Replace
   read approval with write approval for the unused guest name, fresh caller,
   dedicated CPUs, memory in MiB, ownership stamp and cleanup by original UUID.
   Validate the complete native name and stamp record before login.
   Obtain exclusive access and record baseline and recovery privately beforehand.
2. Repeat the system and unused-name checks. Retain native partition identities,
   including VIOS, profiles and Ethernet controls. Compare by identity across
   observations, allowing row reordering. Require matching scoped inventories.
   Check each selected system summary, bound detail and direct memory admission
   read for the evidence it carries. Require operating state and one agreed positive
   configurable limit from the details, including the last one before PUT.
   Reject a changed direct AtomID or missing limit there. Accept memory at the limit.
3. Invoke `api.create_lpar` once. At the original REST reply require a synchronous
   receipt for one new UUID on this system before allowing native stamping.
   Check supplied identity fields, links, inactive state and default profile
   against the requested guest and independent native observations. Reject a
   reused UUID or refused create. No native creation fallback or name adoption.
4. Require a completed stamped creation with that UUID and one default profile.
   Compare the first scoped guest and child reads inside creation and later reads
   to the same guest facts. Repeat the approved inactive guest checks, including
   the independent SSH detail, complete matching profile and empty network.
   Require the exact owner, local date and caller through final SSH authorization.
   Changed caller or changed child identity stops deletion despite a valid owner.
   Check unrelated controls against baseline before deletion.
5. Invoke `api.delete_lpar` once with the original UUID, system scope, no override
   and the facade's power guard. Require matching acknowledgement, a completed
   bounded 404 at the direct original UUID and the original baseline, including
   child controls. A refused 404, empty success or leftover child fails.
6. On uncertain submission stop writes. Allow one bounded read-only reconciliation
   where safe. A lost delete reply with confirmed absence and restoration still
   fails the operation. A lost create receipt leaves recovery to the operator.
   Document date rollover, interruption and private recovery. Print only scenario,
   full commit when available, operation outcomes and cleanup. Exit zero only
   on both verified operations and restoration. Exercise both simulated labs.

## Coverage of original replies

Use one bounded exchange before the client or facade consumes a REST reply.
Check framing and refuse Location and Content-Location even for equivalent targets.
This costs false refusals but avoids ambiguous targets. Include logon and logoff,
system summaries and details, LPAR and VIOS feeds, creation, guest and profile
reads, adapter feed, final power, deletion and direct absence. Test one changed
header at each position in both labs, including restoration after lost deletion.
For each partition entry, compare supplied PartitionType with the native role
by UUID. Include unrelated AIX/Linux, OS400 and Virtual IO Server controls.
Permit sparse unrelated types. Require the guest type through deletion.
Test each sample with one changed role and a matching control.

## Why the original replies matter

The fleet memory path permits a sparse bound. REST refusal can select native
creation and lookup by name. A failed profile read can become an unavailable
result. Even response-size errors carry HTTP status. Keep the facade for writes
and extend existing checks before projection using the effective REST origin
for links. Separate sessions would still need these checks and add authentication.
Routing absence through normal inventory would need special state for the 404.
Keep a distinct absence check using the same bounded exchange.

## Failure model

- **Actors and deployments** — Approved operator in a prepared lab with full
  visibility and exclusive access through recovery.
- **Invariants and assets** — Preserve unrelated guests, ownership, capacity,
  inactive state, private evidence and truthful cleanup status.
- **Accepted failures** — Sequential observations cannot detect concealed changes
  between samples. Unsupported replies can stop a run. Termination or date
  rollover can leave a guest because guessing would risk an unrelated write.
- **Covered elsewhere** — Operator owns approvals and unresolved recovery.
  #2652 owns attachment and profile save. #2279 owns qualification.

### Threat model

- **Boundaries** — Add write inputs, REST create and delete, SSH stamping and
  authorization. Extend existing inventory checks to their original replies.
- **Actors** — Trust the prepared host, approved routes and operator's exclusion
  of competing writers. Validate arguments and equipment data including names.
- **Controls** — Reject overrides, require TLS and SSH trust, quote selectors,
  check the composed stamp, bound reads, verify identities and hide raw errors.
- **Outside scope** — Compromised routes or hosts and consistent concealment
  defeat these observations and require separate operator assurance.
