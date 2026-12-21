# Validate raw resource UUIDs before use

## Problem

Netboot activation accepts compact, braced and URN profile identifiers
that discovery rejects. Sharing accepts the same shortcuts in UOM AtomID.
Independent patterns in job links, disk requests and schemas can drift.
Web File creation currently strips whitespace from FileUUID.

## Global Constraints

Use Python >=3.11 and existing dependencies. Hosted CI targets amd64.
Keep wire spelling, exact names, caller errors and missing evidence policy.
Preserve selector, comparison, persistence and protocol envelope rules.

## Design and success criteria

Apply [ADR 0469](../../adr/0469-resource-uuid-ownership.md) to the ten
#2363 occurrences and remove their inventory rows under
[ADR 0470](../../adr/0470-resource-uuid-enforcement.md). The shared predicate
and strict schema enforce ASCII hexadecimal 8-4-4-4-12 in either case,
including nil and unrestricted version and variant bits. Exporting a
pattern fragment would leave each consumer responsible for anchoring it.

- Refuse invalid netboot profiles during activation construction, before
  discovery or submission. Ordinary activation keeps its optional profile.
- Discovery and virtual disk creation share the named client path check.
  Reject non-strings there before matching. Use ResourceUUID on both VIOS
  schema fields and the volume group field. Preserve disk names verbatim.
- Read one raw UOM AtomID for sharing and one scalar web FileUUID for upload.
  Distinguish missing sharing identity from malformed data. Keep Atom entry
  URNs separate from raw fields.
- Match the UOM or templates job SELF path envelope. Drop only a valid
  per-read UUID suffix. Preserve opaque JobID, URL handling and the existing
  downstream path refusal for other suffixes.

## Failure model

- Actors and deployments include local Python, CLI and MCP callers and HMC responses.
- Invariants protect the activation profile, storage targets and poll handle.
- Accepted failures include refusal of padded raw identifiers because #2360
  requires exact syntax.
- Comparison and durable identity decisions remain with #2364, #2365 and #2366.

## Threat model

- No added or widened boundaries. Callers supply profiles, request identities
  and disk fields. The HMC supplies XML and links. Treat both as untrusted.
- Constructor, path and schema checks reject invalid input before the target
  request. Preserve caller messages and schema ValidationError field
  locations. Pydantic can report the length bound for overlong values.
- Check XML cardinality and scalar syntax before using returned identities.
  Keep sharing ValueError and web HMCError with existing response context.
  Validate the SELF suffix separately before shortening a path.
- A well-formed UUID cannot establish ownership. Existing containment and
  authorization checks remain responsible.

## Verification

Exercise the shared corpus offline through constructors, XML, schema
constraints, mocked transport and job paths. Check envelope compatibility
and run the inventory guard, full local verification and all-files prek.
