# Verify network owners and switches before conversion

## Scope

[#2449](https://github.com/randomparity/hmcpctl/issues/2449)
covers one VirtualNetwork or ClientNetworkAdapter GET or PUT. Consistent
links can still describe the wrong parent. A switch may share its UUID
with the adapter. Apply [ADR 0535](../../adr/0535-network-owner-agreement.md)
inside the existing response check while the original observations remain.

## Global Constraints

Use Python >=3.11 and the locked dependencies. CI targets Ubuntu amd64
with Python 3.11–3.15. Keep exact names, wire spelling and public results.
Use mocked HTTP only. No link fetch, retry, hardware or release work.

## Success

1. The four callers pass the parent used in the request and the switch
   number or UUID sent on PUT to the private row check. Use
   [ADR 0469](../../adr/0469-resource-uuid-ownership.md) comparison keys.
   Retain the [member checks](../../adr/0534-network-member-identity.md)
   and use their returned and header member keys as evidence.
2. Only [link agreement](../../adr/0532-network-link-agreement.md) assigns
   roles. Keep exact qualified assignments and uniquely inferred roles.
   If link declarations give no role for a UUID, offer the matching member
   and sent switch roles to the same qualification and ambiguity checks.
   A role unsupported by either source stays unresolved. Keep source context
   and spelling. A field cannot override an existing link decision.
3. Match parent relations, subject collections, location owners and owners
   of returned members throughout the reply to the requested system or
   partition. Other members and related collections retain their own owners.
   Compare supplied LocalPartitionID numbers across adapter rows.
4. A switch member link within a row describes its switch, including either
   UOM association. Repeated claims must agree. Feed links can supply
   owners for those switches or the sent UUID without selecting a switch
   for a row. Compare supplied system owners across associated switches.
   A network's switch belongs to the requested system. The adapter's
   partition UUID cannot identify that system.
5. Compare the row's supplied switch UUID and number with the sent PUT
   values. Join descriptions across rows sharing a switch UUID, number or
   exact VirtualSwitchName, including chains through partial rows. Refuse
   competing values for a joined field. Compare VSwitch as opaque text
   within a group, without interpreting it as a name, URI or ID.
   Keep disjoint descriptions independent. Compare ASCII decimal fields
   numerically, including zero and leading zeros. Refuse empty or padded
   names that projection would change. A number cannot supply a UUID.

Contradictions or ambiguity stop the response before the first conversion.
Check both orders with mocked clients, including shared UUIDs, field-only
IDs, unrelated links, partial rows and sparse or empty acknowledgements.
Retain link-only controls, captured fixtures, bytes, header order, request
counts, ordinary errors, provisioning and API workflows. Change only proven
invalid synthetic IDs and their matching assertions.

## Failure model

- Actors and deployments
  - Library, CLI and MCP users reading or creating either resource on HMC.
- Invariants and assets at stake
  - Accurate association, inventory and request scope across the reply.
  - A refused acknowledgement may follow a completed write.
- Accepted failure classes
  - Absent evidence stays absent. A sparse reply cannot prove success.
- Covered elsewhere
  - #2403 structure, #2418 link policy and #2448 member and header policy.
  - #2450 creation evidence, #2389 selection and #2390 verification and reversal.

## Threat model

- Boundary inventory — Existing HTTP replies enter the client from HMC.
  Local arguments supply request scope. No added or widened boundary.
- Actor model — Treat peer-supplied XML and headers as untrusted.
- Controls — Reuse the structural and URI checks before comparing claims.
  Preserve the fixed HMCError with request method, path and status.
- Out of scope — Transport belongs to client maintainers. Independent
  confirmation of a consistent but incorrect reply belongs to #2390.
