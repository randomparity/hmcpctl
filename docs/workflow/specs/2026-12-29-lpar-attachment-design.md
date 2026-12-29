# Verify Ethernet attachment and a fresh save on the disposable guest

## Problem

The create/delete cycle (#2635) proves an empty guest. #2652 requires evidence
for one attached adapter and a new profile before irreversible cleanup. A later
read alone misses contradictions discarded by projection of the first response.

## Global Constraints

Use Python >=3.11 and existing locked dependencies. Preserve exact names and
wire UUID spelling, compare UUIDs with resource_uuid_key. Keep one standalone
script and two offline labs. No live execution, automatic replay or release credit.

## Scope and ownership

Extend the existing scenario, procedure and paired tests. Replace the short
cycle in place. Keep the #2630 operator contract, parent checks, baseline,
receipt, stamp and recovery policy. No production change or new shared owner.
The procedure and tests are the callers. There is no compatibility mode.
Hold live use and #2643 pending both lifecycle parts and separate authorization.

## Success

- Require positive slot (1–65535), untagged VLAN (1–4094), exact switch name
  and ID (0–65535), and a fresh profile name (script maximum 31 characters).
  Resolve one switch matching both selectors on the approved system before
  creation. Keep its UUID stable through restoration. Stop on ambiguity.
- Prove the guest initially has one default profile and no adapter. Preserve
  the receipt UUID, inactive state, native number, role, exact owner and caller
  on each scoped mutation. Keep unrelated controls equal to the baseline.
- Add one adapter by original UUID. Compare the acknowledgement, empty
  pre-write feed, correlated new identity and later adapter observations with
  one another. Require the same unicast MAC, slot, VLAN and switch in the
  scoped inventory and native Ethernet row. Reject a MAC shared with a control.
- Submit SaveCurrentConfig once with an exclusive writer. Require both freshness
  reads, bounded public waiting and verify with the original handle. Bind job ID,
  target, operation and profile. Require completion with return code zero.
  Check for error elements, attributes and conflicting result fields across
  the entire acknowledgement, poll and verification documents, including Atom
  feeds. Preserve the first conflict through facade error handling.
- Require a verified facade comparison including both current reads. Check the
  original default and one distinct new profile against native names and original
  guest. Check saved feed and detail and their repetitions for matching identity,
  dedicated mode, processor and memory ranges, and exactly the approved adapter.
  Reject mixed processor configurations. Require an empty SCSI feed. Repeat
  scoped and native observations before the existing delete and power checks.
- Require a complete 404 at the original guest UUID and exact restoration of
  native and REST controls, including absence of the guest's profiles and MAC.
  Report four safe outcomes. Only four passes and verified cleanup give exit 0.

## Evidence boundaries

The facade owns mutation targeting, job protocol and profile comparison.
ControlClient checks original bounded replies before projection, retaining
#2635 framing and target-header checks. A separate after-the-fact REST sample
cannot replace this. Public waiting projects a job entry. Verification has
its own root inspection but can use a generic result. Profile enumeration
can retain only the detail. Guard the original sources on both paths and
compare with the approved inputs and independent SSH observations.

## Supported link roles

Check the original XML resource and job documents in this sequence before
projection. Count every link element and every href or rel carrier. Require
a supported position, relation, origin and target for each. Reject extra
links, registry relations, shorthand and unbound aliases. Keep the framing
and header checks on the transport. Logon, quick JSON, the empty delete
acknowledgement and absent-resource status have no resource link contract.

Run one spelling check on the decoded XML values before resolving links or
folding relation names. Use the existing network URI component parser. Require
ASCII roles and explicit paths rooted at `/rest/api/uom/`, either root-relative
with exactly one opening slash or absolute HTTPS with authority. Refuse even
empty query or fragment delimiters, encoded aliases and dot segments. Only
a job entry's matching `nulljobs` SELF and the job's direct relative save
request echo can omit the root. Retain the existing placement, exact relation,
origin, parent, identity and request-path comparisons after this check.

- Inventory reads and the creation receipt enter through the checked XML root.
  This includes console, system, switches, guest, controls, profiles and both
  adapter kinds. Check a nonempty attachment receipt at this same boundary
  before the network reader projects it. Empty replies supply no links.
- Job submission, public waiting and verification enter through the original
  document inspection hook before selecting an entry. Refuse unsupported
  spellings at the first affected reply, before a subsequent write.
- Read the console version before the baseline. Pin the console entry UUID
  and version at admission and on both save paths. Require management console
  references to identify this console or the console collection.
- Atom SELF identifies the requested feed or the entry's resource and UUID.
  Check explicit parent chains against the system and guest. The system
  inventory can include typed references to other resources. Require the
  captured association path, type, parent and well-formed member UUID.
  Compare listed partition references with the native inventory before write
  or restoration. Unrelated resources have no mutation or detail proof.
- In guest and profile documents require the approved parent and exact member
  references for the default, fresh profile and adapter when present. Preserve
  default selection and identity. Do not promise equality of unmeasured fields.
  Supplied guest and fresh profile maximum virtual slots must exceed the slot.
- Check the network parser's original links at attachment and subsequent reads.
  Require explicit adapter and switch paths with the matching UUID and owner.
- Save acknowledgement, waiting and verification use the same entry policy.
  Keep the existing job parser and restrict SELF to the named job path,
  including its supported rotating suffix. Accept a matching nulljobs
  companion as non-routing evidence. Only the original save request can
  supply the echoed request URL. Reject ambiguous or misplaced links.

## Failure model

Actors and deployments

- An authorized operator in a prepared clean checkout on a compatible lab.
- Two synthetic HTTP and SSH labs in tests.

Invariants and assets at stake

- One inactive, disposable, exclusively held guest. No write on uncertainty.
- No adoption, replay, deletion of other resources or disclosure of private data.
- On a lost attach or save response sample affected native controls once,
  stop with cleanup required and retain the private recovery record. Interruption
  or loss of trust can prevent those reads. Lost deletion still fails.

Accepted failure classes

- Unsupported or incomplete replies can stop a valid cycle. Retain exclusive
  access until the operator verifies recovery.
- Sequential observations cannot detect concealed changes between reads.
  The operator reserves the system and ensures stable, complete visibility.

Covered elsewhere

- Operator owns live authorization, private evidence and recovery.
- #2279 owns qualification, #2643 the release checklist.

## Threat model

- Boundaries added within this procedure are new resource inputs and job replies.
  Existing REST, SSH, mutation and reporting boundaries widen to two more writes.
- Trust the approved operator, checkout, profile and verified endpoints. Treat
  arguments and service observations as potentially malformed or contradictory.
- Validate selectors before login, keep TLS and SSH checks, use bounded reads,
  quote native names and require original identity before writes. Print only
  fixed outcomes, scenario, operation, tested commit when known and cleanup.
- A compromised endpoint inventing a coherent history or a writer violating
  exclusivity falls outside the operator-controlled lab.

## Validation

Drive the real facade in both synthetic labs. Change one response per position,
including repeated reads and write acknowledgements. Assert exact write limits,
privacy, restoration and interruption behavior beside matching controls.
Exercise matching, conflicting and unsupported link shapes across repeated
positions and both labs. Check the slot bound and its adjacent valid value.
