# Agreement between network links

[Issue #2439](https://github.com/randomparity/hmcpctl/issues/2439#issuecomment-7997832766)
covers one VirtualNetwork or ClientNetworkAdapter GET or PUT response at a time.
Apply [ADR 0532](../../adr/0532-network-link-agreement.md) between the existing
link checks and the first conversion, including header-only replies.

## Global Constraints

Use Python >=3.11 and the existing locked dependencies. Keep exact names,
original UUID spelling and public results. Test offline, including CI on
Ubuntu amd64 with Python 3.11–3.15. Keep the hardware hold through #2344.

## Decision table

Keep the [per-link observations](../../adr/0531-network-link-facts.md) intact.
Use [validated comparison keys](../../adr/0469-resource-uuid-ownership.md)
only in temporary lookups. First collect declarations across feed, entry,
both switch placements, Location and Content-Location, in either order.

| Evidence | Rule |
| --- | --- |
| Parent | Supplied parents in the same feed or entry must agree. |
| SELF, edit, resource alternate | Pair these subjects with that context's explicit parent. |
| Feed subject collection | Compare owners with peers and parent locally. |
| Related collection, switch or other member | Keep only its own claims. |
| Kind and member | Compare supplied and paired owners throughout the response. |
| Shorthand with a declared role | Require one assignment per shorthand destination. |
| Generic duplicate of assigned qualified shorthand | Keep its assignment and require a compatible child role. |
| Other untyped shorthand for a known UUID | Require exactly one compatible role. |
| No relevant declarations | Preserve unrelated references without inventing a role. |

An entry's subject links must agree on one member. A feed can name several.
A collection supplies no member owner. Conflicting owner claims fail.
A shorthand destination consists of supplied owner kind, owner UUID and
member UUID. Keep missing parts absent. A path naming the child kind is a
separate destination. Another role that omits its owner cannot revoke an
exact assignment. For other aliases, check compatibility with supplied
qualification and declared owners. Refuse ambiguous bare and unbound
aliases. Compare inferred owners too, without using one inference to choose
another.

A qualified alias requires a child role. An inherited owner kind does not
constitute a supplied claim. Representation alone assigns no role.
Exercise the 660 [prior controls](https://github.com/randomparity/hmcpctl/issues/2425#issuecomment-7992188053)
and eight valid replies through both clients with mocked HTTP. Reverse the
links, swap the qualified role and compare matching, conflicting and omitted
declarations. Retain the earlier link tests, captures, ordinary HTTP errors,
unchanged projection on success and three requests per session.

## Failure model

- Actors and deployments
  - Library, CLI and tool users reading inventory or creating either resource.
- Invariants and assets at stake
  - Correct attribution, preserved spelling and consistent decisions in either order.
  - A conflict stops the whole reply before conversion, without extra requests.
- Accepted failure classes
  - A PUT may have completed despite refusal. A reply alone cannot resolve it.
- Covered elsewhere
  - #2403 structure, #2424 URI parsing, #2438 single-link checks.
  - #2419 request, field, cross-row checks, header counts and creation evidence.
  - #2389 selection, #2390 write verification and rollback, #2394 recovery.

## Threat model

- Boundary inventory — Existing peer-controlled headers and XML enter validation.
  Rows or errors return to callers. No added or widened boundary.
- Actor model — Treat the HMC reply as untrusted. Rely on the existing local
  structure, URI and UUID checks before comparing the link evidence.
- Controls — Check the table before projection. Use fixed causes and the
  existing method, request path and status error. Never echo peer link text,
  follow a link or retry the request.
- Out of scope — A consistent false reply requires independent evidence
  (#2419). Client maintainers own transport and generic parsing.
