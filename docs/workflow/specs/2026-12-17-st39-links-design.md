# ST39 partition document links

## Problem

In [#2327](https://github.com/randomparity/hmcpctl/issues/2327), an Advanced
partition read stopped before submission. One Atom SELF link identified the
guest directly. A second repeated the same guest UUID. Checking each as a
standalone link rejects this pair. Flattening first can hide a conflicting link.
[A detail read](https://github.com/randomparity/hmcpctl/issues/2327#issuecomment-7829600596)
also returned this pair with a management console companion.

## Scope and success

Extend the private ST39 reader in `scripts/live_test/arms/running_guest.py`.
The existing observer sees both the requested path and the original Atom entry.
No change to the shared client, XML parser, request sequence or public API is needed.
Use Python 3.11 or newer and existing dependencies.

- In a detail GET or Advanced GET or POST for the selected guest, recognize
  exactly two partition links, both explicitly SELF. Require one direct LogicalPartition path
  with one UUID and one with two. Each UUID must match the selected guest
  ignoring case, including in the request path. Keep route names literal.
  Both links must have the configured origin and match the request projection
  exactly, with no query for detail and `?group=Advanced` for Advanced.
- A single partition link or a pair may also have one empty Atom link with
  only `rel="MANAGEMENT_CONSOLE"` and an absolute same-origin HTTPS href to
  `/rest/api/uom/ManagementConsole/{C}`. Require a UUID for C and no query
  or fragment. Order is immaterial. The companion cannot establish guest identity.
- Validate the original pair before reduction. Require the flattened link to
  be one of those exact hrefs. Carry just that verified POST href in the existing
  observation for this write and require it again in the in-process MCP result.
  ST39 clears observations before each write. No new persisted fields.
- Preserve ordinary single links, including managed-system paths. Reject a
  repeated path alone, with unexpected companions, or with any
  conflicting UUID, extra segment, origin or query. Preserve original identity,
  containment, configuration, CPU, ownership, journal and recovery checks.
- Exercise raw responses via FastMCP in `tests/test_live_running_guest.py`.
  Verify four submissions and recovery for valid pairs in both orders, zero
  submissions for invalid reads, and no next submission after invalid replies.
  Describe the exception in `docs/live-testing.md`.

## Failure model

- **Actors and deployments** — An operator runs ST39 through the local MCP server.
- **Invariants and assets at stake** — Guest identity and authorized running configuration.
- **Accepted failure classes** — Unrecognized repeated forms stop the attempt for inspection.
- **Covered elsewhere** — ST39 owns recovery. Fresh live evidence belongs to #2279.

## Threat model

- **Boundaries** — No new boundary. The HMC response accepted by the observer expands.
  The MCP result crosses the existing local boundary.
- **Actors** — Trust the selected fixture and configured origin. Treat response fields
  and returned MCP data as unverified.
- **Controls** — Validate raw paths as well as resolved references, so normalization
  cannot erase extra segments. Bind the reduced reply to the observation as above.
  Use fixed error messages without echoing link data.
- **Out of scope** — A compromised operator or fabricated mutually consistent system
  state cannot be established by link checks. Independent release proof remains required.
