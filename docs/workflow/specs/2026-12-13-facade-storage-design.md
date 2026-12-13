# Shared storage and virtual switch inventory

[Issue #2282](https://github.com/randomparity/hmcpctl/issues/2282) implements four
more reads from the [core contract](2026-12-11-core-facade-contract-design.md).
A misplaced optical mapping can make mounted media disappear from an inventory.
The [approved design](https://github.com/randomparity/hmcpctl/issues/2282#issuecomment-7672015569)
puts validation in the shared readers so Python, CLI and MCP use the same evidence.
[ADR 0459](../../adr/0459-shared-inventory-validation.md) records the failure policy.

## Global constraints

- Keep Python >=3.11, the locked dependencies and CI on amd64 with Python 3.11–3.15.
- Preserve the six connection names, existing signatures, application output shapes and policies.
- Use absolute imports, existing errors and frozen models. Keep CLI and MCP imports out of the library.
- Use the supplied authenticated client serially. No new session, aliases, live tests or writes to an HMC.

## Scope and success

The client owns response validation. Domain operations own selector resolution and conversion.
The facade delegates and returns the exact typed tuples defined in #2260. Existing application
views retain their own serializers. Keep the five-field application volume group distinct from
the richer public result. Reuse the existing optical media record.

- Resolve supplied systems and partitions exactly using the checks from #2273. Retain installed
  hold checks. Verify scoped UUID membership and name uniqueness before selecting inventory.
  Reconcile returned resource, Atom, SELF and parent evidence with the request. Check references
  against the active client origin and expected resource paths. Do not follow returned links.
- Check the complete XML envelope before reducing it to dictionaries. Reject partial HTTP
  responses, competing resources, pagination, conflicting counts or projections, misplaced
  collections or members (including outside Atom content), duplicate identities, unknown
  collection members and malformed links. Accept valid annotated XML scalar text. Reject
  nested and ambiguous values before extracting text. Keep raw payloads opaque.
- `list_volume_groups` validates UUIDs and names within the VIOS. Retain capacity, free
  space and the existing diagnostic. A missing VirtualDisks collection yields `None`.
  Only an explicit, complete, empty collection yields `()`. Reject duplicate disk names
  or conflicting device identities. Preserve nullable disk IDs and capacities.
- `list_optical_media` verifies the selected VIOS and group, including agreement between
  listing and detail. Require one repository with a complete OpticalMedia collection.
  A missing group or repository cannot prove emptiness. Reject duplicate media identities.
  Use the existing GiB to MiB conversion for disk and media sizes. Missing sizes stay absent.
- `list_optical_mappings` validates the requested grouped VIOS and direct mapping collection.
  Reconcile adapter, target, backing kind and name and contained client evidence before
  omitting other clients or non-optical rows. Use the existing adapter/target identity.
  Omit a validated [unmapped server adapter](../../adr/0168-vscsi-mapping-adapter-target-identity.md)
  with its slot and remote partition and slot evidence and no client, target or backing.
  Omit an identified [unloaded drive](../../adr/0317-optical-media-load-through-viosvrcmd.md)
  with no backing. Reject partial or contradictory versions of either row. Leave general
  storage mapping listings unchanged.
- `list_virtual_switches` requires unique UUIDs and unique numeric switch IDs on the selected
  system. Preserve missing name and mode as `None`.
- Use #2260 SELECT and REST errors. At the facade, invalid selectors or numerical storage
  values use the contract's validation errors. Incomplete observations and invalid switch
  identities raise `HMCError`. Preserve transport, authentication and TLS failures.
- Replace silent empty fallbacks in these four shared readers. Propagate failures before
  output limits and existing downstream decisions. Read validated annotated values correctly
  in direct consumers including media reference and upload checks. Retain write, recovery
  and authorization policy. SR-IOV, new mutations and workflows remain with #2283,
  #2274, #2275 and #2276 in their respective stages.

## Validation

Exercise captured shapes and altered responses over mocked REST, including misplaced rows,
empty versus missing data, grouped VIOS exceptions, identity conflicts before filtering,
annotated values, selector containment, partial results, errors and client reuse. Exercise
CLI, MCP, downstream storage and network checks. Pin the 17 operations, six original names,
reachable models and errors in checkout and the library-only wheel. Normalize annotation
quoting separately from defaults. Demonstrate rejection of string replacements for integer
`1` and `None`. Update the Python guide. Run `just verify` and all-files prek.

## Failure model

1. **Actors and deployments.** Authenticated Python consumers and CLI and MCP operators
   read a configured HMC. CI exercises mocked transports and installed distributions.
2. **Invariants and assets.** Correct device, client and system identity, truthful absence,
   stable output formats and session isolation protect downstream storage decisions.
3. **Accepted failure classes.** Independent writers can race these observations because
   a read provides no reservation. Firmware-specific opaque fields can vary.
4. **Covered elsewhere.** Client connection policy owns TLS and authentication. #2264
   and the operator own hardware qualification. Callers own serialization of writes.

## Threat model

1. **Boundaries.** Add supported Python selector and result surfaces. Widen interpretation
   of existing REST responses shared by CLI, MCP and in-process consumers.
2. **Actors.** Trust the client's credential owner. Treat supplied names, identifiers,
   response XML, headers and links as potentially malformed.
3. **Controls.** Keep existing request encoding, UUID and hold guards, response bounds and
   safe XML parser. Check original structure, origins, relationships and completeness
   before filtering. Report failures without logging response bodies or credentials.
4. **Out of scope.** Credential theft outside the client, coherent false statements from
   the endpoint and post-read changes cannot be ruled out by an inventory read.
