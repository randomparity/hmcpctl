# Keep each network creation UUID with its PUT

## Scope

[#2450](https://github.com/randomparity/hmcpctl/issues/2450) covers the
VirtualNetwork and ClientNetworkAdapter creation paths. A valid reply can
identify a created member even when it supplies no row. Follow
[ADR 0540](../../adr/0540-network-creation-result.md) for both families.

## Global Constraints

Use Python >=3.11 and the locked dependencies. CI targets Ubuntu amd64
with Python 3.11–3.15. Keep exact names, wire spelling and public results.
Use mocked HTTP only. No link fetch, retry, hardware or release work.

## Success

1. In `_network_response`, separate the existing whole-reply check from
   projection. GET still flattens the validated pairs in order. PUT returns
   the zero or one projected row and an independent optional UUID from
   the same checked pairs and typed observations. Parse the reply once.
2. Keep one original spelling after agreement. The implementation takes
   the first member-bearing location header in response order, then an
   entry subject link (SELF, edit or alternate), then entry ID, metadata
   AtomID or AdapterUUID. Use the checked target member or field text,
   removing only the supported entry ID wrapper. Feed IDs, related links,
   switch and parent references, empty and collection references supply
   no creation ID. Leave link roles and identity comparisons unchanged.
3. Move both PUT bodies into private helpers beside their public callers.
   Return the pair directly to each caller. Remove separate first-row
   selection from both methods. Preserve their signatures and project
   just the row or `None`. Keep the request, UUID checks and error handling.
   No shared or saved result, synthetic row or additional request.
4. With mocked HTTP check the private pair and public results by source,
   including sparse replies, compatible mixed case and missing identity.
   Overlap calls on one client in both completion orders, including a
   failure or conflicting response beside success. Check request counts
   and an ID-free call after a header-only reply. Retain both GET paths,
   relative links, owner and switch controls, raw headers, bytes, captured
   fixtures, provisioning and API workflows.

## Failure model

- Actors and deployments
  - Library, CLI and MCP users making network calls on a shared HMC client.
- Invariants and assets at stake
  - One PUT can provide evidence only to its own caller.
  - A conflict or HTTP error yields no result. A write may have taken effect.
- Accepted failure classes
  - Supported empty or sparse replies can lack an ID. This proves no outcome.
- Covered elsewhere
  - #2403 structure, #2418 link classification, #2448 members and headers,
    #2449 owners and switches, #2389 selection, #2390 verification and reversal.

## Threat model

- Boundary inventory — Existing caller arguments and HMC responses. No new
  or widened external entry point. The private result stays in memory.
- Actors — Treat HMC XML and headers as untrusted. Callers supply UUIDs.
- Controls — Keep request UUID checks, typed transport and whole-response
  validation. Preserve the existing HMCError method, path and status on
  refusal without adding response data to diagnostics.
- Out of scope — Client maintainers own transport and authentication.
  #2390 covers an internally consistent but incorrect acknowledgement.
