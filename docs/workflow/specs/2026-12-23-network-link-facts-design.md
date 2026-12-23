# What one network link identifies

[Issue #2438](https://github.com/randomparity/hmcpctl/issues/2438#issuecomment-7992975275)
requires the same checks on VirtualNetwork and ClientNetworkAdapter GET and PUT
replies. A malformed identifier can escape validation if parsing it decides
whether its position exists. [ADR 0531](../../adr/0531-network-link-facts.md)
sets the order of decisions.

## Global Constraints

Use Python >=3.11, existing dependencies and the standard library.
Keep public calls, exact resource names and wire spelling unchanged.
Test offline locally and in CI on Ubuntu amd64 with Python 3.11–3.15.

## Design and success

1. Keep the [structural check](../../adr/0493-network-response-structure.md)
   and [URI reader](../../adr/0517-network-uri-syntax.md) in the response path.
   Before projecting the first row, check Location and Content-Location in
   occurrence order, even on empty PUT, then the links in document order.
   Retain the header name or XML element, enclosing feed, entry or bare resource,
   placement, relation, media and its declaration alongside the original and
   resolved reference and its inherited count for this call (C1).
2. Split the resolved path **before** decoding individual segments once.
   Preserve empty positions. Examine supplied segments for ManagedSystem,
   LogicalPartition, VirtualNetwork, ClientNetworkAdapter and VirtualSwitch.
   A named owner needs an ID before a child, even in shorthand. With only the
   owner name inherited, the next supplied segment still occupies its ID slot.
   For example, `../VirtualNetwork/M` on network inventory omits that ID.
   A fully inherited owner and ID supply context only. Thus `VirtualNetwork/M`,
   `./help/guide` and `console` make no owner claim (C2).
3. An owner with just its ID denotes a parent. A child kind alone denotes a
   collection. An additional slot denotes a member. A supplied owner and ID
   followed by one unnamed slot qualify a shorthand member. Bare, dot-relative,
   slash-prefixed and UUID URN shorthand keep the role implied by their source
   or declaration. Validate required positions with
   [ADR 0469](../../adr/0469-resource-uuid-ownership.md), including explicit
   owners. A qualified child cannot be the parent. An explicit help link with
   generic XML and no resource path, placement or declaration can name a page
   such as `./guide`. Otherwise a single opaque slot on an XML link requires
   a member UUID, including related PowerVM links without a declared kind.
   Keep unresolved aliases for #2439.
   Preserve unrelated help, HTML and console pages and literal empty HTTP
   references. Query or fragment alone retains the resolved collection
   shape without supplying its owner (C2).
4. Check link relations including registered spellings. The switch association
   in either shape names a VirtualSwitch member. SELF describes the enclosing
   feed collection or entry member. Parent names the family's owning resource.
   Edit, resource alternatives and location headers name the family. Feed links
   can identify members. A PUT Location claims a member. Related links can
   independently name a different resource. Even an unrelated relation or HTML
   format cannot hide an explicit resource path. Require matching explicit
   resource types including PowerVM and generic XML parameters. Atom entry and
   feed describe individual and collection representations independently of
   resource kind. Reject contradictory claims within the link (C3).
5. Test the real clients with mocked HTTP across those placements, methods and
   spellings. Compare missing, empty and invalid IDs with valid controls and
   the captured feed. Check public results, ordinary HTTP errors and the three
   expected requests including session setup and teardown. Keep separate
   repeated headers and raw URI assertions even when validation refuses the
   reply. Correct only invalid synthetic IDs demonstrated by these rules (C4–C5).

## Failure model

- Actors and deployments
  - Operators and applications using the two network clients against an HMC.
- Invariants and assets at stake
  - Inventory accuracy, original link evidence, diagnostics and write safety.
- Accepted failure classes
  - A refused acknowledgement can follow a completed PUT. The caller needs
    separate reconciliation because a link cannot establish write outcome.
- Covered elsewhere
  - #2403 structure, #2424 URI grammar, #2439 agreement across links.
  - #2419 request, field and cross-row checks, header counts and creation evidence.
  - #2389 selection and #2390 write verification and rollback.

## Threat model

- Boundary inventory — Existing peer headers and XML enter local validation,
  then projection or error handling. No added or widened external boundary.
- Actor model — A faulty or hostile HMC controls links and declarations.
  Trust local request context, structural validation and the URI reader.
- Controls — Check positions, role and format before conversion. On refusal
  use fixed causes and the existing method, path and status error without
  echoing peer text. Do not fetch links or retry requests.
- Out of scope — Generic parsing and transport remain with client maintainers.
  Internal consistency cannot prove the truth of a claim or ownership.
