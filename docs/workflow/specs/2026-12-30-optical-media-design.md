# Verify one optical media lifecycle

## Problem

An operator checking #2639 under #2630 needs to know which image changed
and whether the lab is ready to release. The [project goal](../../../PROJECT_GOAL.md)
requires a verifiable target and effect. A vanished VIOS mapping can leave
the client attached, as recorded in ADR 0321.

## Global Constraints

Use Python 3.11 or later and locked dependencies. Hosted CI uses amd64 Linux
and Python 3.11–3.15. Preserve exact names and UUID spelling on the wire.
Use resource_uuid_key for comparisons. Keep hardware out of CI and just.
No production changes, shared runner, recovery engine or release credit.

## Evidence for the six operations

One standalone script uses hmcpctl.api and existing HMC readers. Before
approval the operator must reserve exclusive access through recovery, record
the deployed commit, targets, baseline and recovery steps privately and verify
trust. Require an operating system, running VIOS, one repository, full
visibility and an owned, inactive disposable client with no vSCSI connections.

1. Compare media.list against direct HMC group detail. Confirm the repository
   belongs to the selected group. Preserve prior media, mappings and adapter
   slots. Reject a used image name, stale backing or occupied target.
2. Pass the private approved HTTPS URL, SHA-256 and exact byte count to
   media.upload_iso. Only the download has a digest. The web File targets a
   VIOS, so recheck the repository before import. Compare the returned
   File UUID, metadata, SELF and any Location, VIOS, filename and byte count
   before streaming. Check contents and release acknowledgements against
   that same File. A conflicting reference stops further writes. Require
   synchronous acceptance and a fresh device ID with exact size in the
   approved repository. Compare the returned media with independent detail.
3. Request media.mount once. Require one new mapping to the approved guest.
   Compare media.list_mappings with the unfiltered grouped VIOS document,
   including the target, server adapter, backing name, device ID and size.
   Match both ends by partition number and slot against native HMC vSCSI
   inventory and the REST client inventory. Preserve unrelated attachments.
4. Before media.unmount require the same unique mapping. After removal require
   baseline mappings and both sets of adapters with the same image still
   present. Only then call media.delete. Verify restoration from fresh reads.

### Where public results lose information

A same-name replacement can have the same listed size but a different
MediaUDID. The public list omits that field. Compare the direct HMC documents
used during name-based selection with the observation that authorized the
change. For group and VIOS edits bind If-Match to the checked resource
version. Require one usable ETag per edit resource, including at baseline.
Refuse ambiguous, wildcard or weak versions. From each approved inspection
through submission, every intervening read of either edit resource must
agree with its approved version, including the typed mapping list. Only
successful contents or storage submission ends that comparison. Require
an idle VIOS whenever it reports progress. Require exclusivity because
the versions do not cover other resources.
Use the product installation receipt reader on both removals, including empty
responses. The facade can otherwise hide a rejected reply with a next link.
Stop on jobs, contradictory receipts or incomplete observations.
An empty 201 can name another resource despite a successful status.
Apply one rule to every File and storage write, including empty replies.
If supplied, Location and Content-Location must each be unambiguous and
match the confirmed File or submitted VIOS or group, including origin
and requested projection. Stop before another write or a restoration
claim on any discrepancy. Use the existing product reference reader.

The selected VIOS in the managed-system feed can supply mappings too.
For each inspection compare every supplied collection, by mapping identity
and row, with the grouped VIOS inventory. Between inspections require agreement
with the approved inventory. A missing optional collection adds no evidence.
A supplied empty collection says there are no mappings. Do not infer an
unmount from one source while another reports the attachment. Check this
before deletion and during final and read-only recovery inspections. Preserve
the receipt, typed listing, REST client and native slot checks above.

When a selected VIOS supplies a repository inventory, check it against
the selected group with the product ownership reader. Keep observations
until group evidence is available and refresh that evidence after contents
transfer and deletion. Refuse a name reported in use only by the VIOS and
a restoration claim when the VIOS still reports the deleted image.

The deletion posts the complete group. Even when listing and detail agree,
both could now name another disk. Compare each selected group observation,
including a returned document, with one original baseline. Use the existing
volume group state reader for group identifiers and capacity, virtual disks,
physical volume identities and the repository. Require complete evidence,
including repository size. Preserve prior images by name, device, size and
mount mode. Only the approved image may come and go. Free space is variable.
A stable-field discrepancy prevents further edits or a restoration claim.

ADR 0177 normally releases the temporary File in a finally block. In this
script only, refuse that request unless the contents response and repository
visibility both succeeded for the confirmed handle. An uncertain import can
still finish. Record the possible retained File for private operator inspection.
Leave product behavior intact.

## Failure model

- Actors and deployments
  - Approved operator in a prepared checkout on a compatible lab.
  - Two simulated labs in offline tests.
- Invariants and assets
  - Preserve existing media, other mappings and adapters, ownership and trust.
  - No replay, deletion by name alone or further mutation on uncertainty.
- Accepted failure classes
  - Rounded sizes, changing versions and sparse evidence can require manual
    inspection because the check cannot prove a match.
  - Process death can prevent reporting or readback. Keep the private record
    and exclusive access for operator recovery.
- Covered elsewhere
  - Existing readers own protocol validation. The operator owns authorization,
    exclusivity, private records and unresolved cleanup. #2279 owns qualification.

## Threat model

- Added boundaries are local inputs, lab and source responses and safe output.
  No existing grants or product interfaces widen.
- Trust the operator, checkout, profile and endpoint administration. Treat
  conflicting overrides, unexpected content and incomplete replies as unsafe.
- Check named profile and exact endpoint before connection. Require TLS,
  SSH verification, quoted native reads and ordinary ownership. Read the URL
  privately, use the existing allowlist and transfer bounds and suppress raw
  diagnostics. Compare REST identities to native HMC observations.
- Compromised hosts and other writers fall outside the reserved lab.
  Stop on observed drift.

## Success and validation

Emit six short operation lines with scenario, full tested commit, outcome and
cleanup. Exit zero requires six verified operations and full restoration.
After interruption or error following submission attempt a bounded read-only
comparison. Keep lost replies unresolved even if the baseline appears intact.

Run the real facade in both synthetic labs with simulated HTTP and SSH.
Check exact targets, allowed writes and restoration. Include uncertain upload,
stale identities, missing acknowledgement evidence and residual adapters.
Use evidence at decision points and allow harmless additional reads.
