# Compare network member IDs before conversion

## Scope

[Issue #2448](https://github.com/randomparity/hmcpctl/issues/2448)
covers VirtualNetwork and ClientNetworkAdapter inventories and PUT replies.
A row drops headers and can retain only one of several links. Validate while
the original response, entry pairs and typed observations are together.
[ADR 0534](../../adr/0534-network-member-identity.md) records the refusal policy.

## Global Constraints

Python >=3.11, existing locked dependencies, no new platforms or tool pins.
Preserve request and response spelling, exact names and public results.
Keep the four client callers, generic XML parsing and link policy unchanged.
Use mocked HTTP only. Do not retry or follow references.

## Success

After structure and [link agreement](../../adr/0532-network-link-agreement.md),
extend the private response check before the first call to `flatten`.
The comparison takes this call's pairs and observations. No caller migration
or second parser is needed.

1. For each pair, compare the direct Atom entry id, UOM Metadata/Atom/AtomID
   and direct AdapterUUID where supplied. Remove one literal `urn:uuid:`
   only from an entry id. Validate the resulting strings without trimming
   using [ADR 0469](../../adr/0469-resource-uuid-ownership.md).
   Include the entry's typed SELF, edit and alternate member targets using
   their existing relation and context. Leave the feed id, feed links, other
   relations, unrelated destinations and switch associations independent.
   Reject disagreement within a pair and repeated GET keys across pairs,
   including duplicates differing only by case. Order has no effect.
2. Count each Location and Content-Location occurrence separately, including
   empty values and collections. Reject a second of either name. Compare
   supplied member targets by the same key. They must agree with one another
   and match exactly one returned GET member, even in a multi-member feed.
   On PUT they must agree with the body if both supply an ID. Accept an
   otherwise supported pair, collection or empty reference and allow a
   header-only or ID-free PUT. Do not fabricate a row or infer success.
3. On refusal use the existing HMCError path with method, request path
   and status. Preserve ordinary HTTP errors, captured fixtures and valid
   projections. Check both families and methods with mocked HTTP, the UUID
   corpus, conflicting rows in both orders and sparse acknowledgements.
   Keep separate link-only expectations, original bytes, header order and
   request counts. Run provisioning and API workflows. Replace only synthetic
   IDs shown invalid by testing, retaining exact assertions, the malformed
   VLAN and selection of the later valid entry.

## Failure model

- Actors and deployments
  - Library, CLI and MCP clients observing authenticated HMC replies.
  - Offline tests exercise both client families through mocked HTTP.
- Invariants and assets at stake
  - A contradictory response must yield no partial inventory or creation row.
  - A refused PUT may follow an applied write. Preserve evidence and avoid retries.
- Accepted failure classes
  - A sparse acknowledgement can lack identity. The caller cannot claim success.
  - Malformed IDs make a reply unavailable, avoiding selection by a guessed ID.
- Covered elsewhere
  - Structure and URI interpretation belong to #2403 and #2418.
  - Owner, switch and untyped role checks belong to #2449.
  - Creation evidence, selection and write verification belong to #2450, #2389 and #2390.

## Threat model

- Boundary inventory. Existing HMC XML and location fields enter the client
  and validated rows reach callers. No new or widened boundary.
- Actor model. The configured peer supplies the reply. Authentication alone
  gives no guarantee that its identifiers agree.
- Controls. Reuse the existing observation decoder, structure and URI checks.
  Validate IDs in memory before conversion. Use fixed errors without returning
  peer text in the validation error or cause.
- Out of scope. Transport and authentication remain with the client. Proving
  the request owner and the outcome of a write needs the separate checks above.
