# Network reply URI syntax

## Goal and boundaries

For [#2424](https://github.com/randomparity/hmcpctl/issues/2424),
apply [ADR 0517](../../adr/0517-network-uri-syntax.md) at the shared
VirtualNetwork and ClientNetworkAdapter GET and PUT validation point.
Checking only the final path loses malformed components. The
[structural checks](../../adr/0493-network-response-structure.md) still run first.

## Global Constraints

Use Python >=3.11, existing dependencies and the standard library.
Keep public calls, wire spelling and results unchanged for supported replies.
Use offline tests on the local host and CI on Ubuntu amd64 with Python 3.11–3.15.

## Success

- Before flattening, collect each supplied Location and Content-Location
  separately, even on empty PUT. Inspect each Atom feed and entry link,
  AssociatedSwitch and nested AssociatedVirtualSwitch link in the admitted XML.
  Retain their source header name or original element alongside the intact
  response and tree. No client or generic XML parser changes.
- Validate original URI components against
  [RFC 3986](https://www.rfc-editor.org/rfc/rfc3986#section-4.2).
  Reject whitespace, controls, illegal characters and malformed percent escapes
  even in segments later removed. A colon in the first relative segment
  requires a valid scheme or an explicit prefix such as `./`.
  A second raw hash is invalid. Only
  [Content-Location](https://www.rfc-editor.org/rfc/rfc9110#section-8.7)
  forbids even the first raw hash.
- Check authority as a whole, including bracketed IPv6 or IPvFuture and numeric
  ports. For [HTTP(S)](https://www.rfc-editor.org/rfc/rfc9110#section-4.2)
  and inherited web authorities, require a host and reject user information.
  Require nonempty web ports to be in 1–65535. Keep generic scheme ports
  decimal and preserve non-web references including UUID URNs.
- Resolve against the request using
  [section 5.2](https://www.rfc-editor.org/rfc/rfc3986#section-5.2).
  Preserve the original text and components alongside the resolved components
  and count of inherited path segments in memory for this response. Retain
  empty positions. Only literal dot segments affect resolution. Keep escaped
  octets opaque, including encoded separators and dots.
- Preserve valid help, console and shorthand links and ordinary HTTP failures.
  For malformed references use the existing HMCError with request method,
  path and status. No peer link text in the error or exception chain.
  Do not follow links or retry a write.

## Failure model

- Actors and deployments
  - Operators and applications using the two clients against an HMC.
- Invariants and assets at stake
  - Trustworthy inventory, original evidence, private peer data and write safety.
- Accepted failure classes
  - Invalid reply syntax can prevent observation after a successful PUT.
    The caller must reconcile the result separately.
- Covered elsewhere
  - Structural completeness belongs to #2403. Roles, UUIDs and agreement belong
    to #2425. Header multiplicity, request and row comparisons and creation
    evidence belong to #2419. Selection and writes belong to #2389 and #2390.

## Threat model

- Boundary inventory — Existing peer reply to local XML and header validation,
  then conversion or error reporting. No new or widened external boundary.
- Actor model — An unreliable or hostile HMC controls the reply. The request
  context and existing local transport and XML readers are trusted.
- Controls — Check undecoded addresses before normalization, limit IP parsing
  to bracket contents, use fixed failures without retaining a parser exception,
  and keep evidence local to the call. No fetch or replay.
- Out of scope — Transport limits and generic parsing remain with the client
  maintainers. Syntactically valid but contradictory claims need #2425 and #2419.

## Validation

Exercise the actual clients with mocked HTTP before implementation and after.
Compare invalid first segments, removed segments, malformed authorities and
query or fragment failures with legal controls. Check empty positions,
inherited prefixes, original spelling, projection counts, errors and requests.
Keep captured feed, pagination, empty response and ordinary error tests.
