# Supported system, partition and job reads

[Issue #2273](https://github.com/randomparity/hmcpctl/issues/2273) implements the first
stage of [#2261](https://github.com/randomparity/hmcpctl/issues/2261). The
[core contract](2026-12-11-core-facade-contract-design.md) supplies the signatures,
postconditions, model definitions and error sets. This stage follows the approved
private-adapter design. [ADR 0458](../../adr/0458-core-facade-operations-contract.md)
remains proposed. This work records no new consumer acceptance.

## Global constraints

- Retain Python >=3.11 and the existing dependency lock. CI targets amd64 on Python 3.11–3.15.
- Preserve the six connection exports, client lifecycle and domain callers. No compatibility aliases.
- Use absolute imports, frozen owned models and existing errors. Keep MCP and CLI imports out.
- Use the supplied client serially. No logon, logoff, nested loop or background work by a read.
- No hardware, release, persistence, Bunson or application changes.

## Scope and success

The staged manifest in `hmcpctl.api` supports the following 13 coroutines, their
reachable package-owned types, literals and existing errors alongside the connection API.
Consumers import from the facade. Direct imports of domain leaves remain pre-release.
[Storage, media and switches](https://github.com/randomparity/hmcpctl/issues/2282)
and [SR-IOV inventory](https://github.com/randomparity/hmcpctl/issues/2283) follow separately.
Later stages own mutations (#2274), installation and power (#2275), and workflows and
the full 45-operation verification (#2276). The staged export rule follows this split.

- `list_systems`, `get_system` and `fetch_capacity_report` retain current filtering,
  sparse disconnected systems, exact selection and operating-only capacity checks.
  Treat only direct strings as JSON identity, name or state. Missing facts remain
  unknown. Annotated XML text must never supply facts from nested JSON.
  Before filtering or expanding system and capacity listings, reject more than
  100 summary rows per HMC with `HMCError`. Preserve exact single-system lookups.
  See the [per-console rationale](../../python-api.md#inventory-and-job-reads).
  Invalid capacity data, including non-finite processor counts, raises `ValueError`.
- `list_lpars`, `get_lpar`, `get_lpar_state`, `list_vios` and `list_lpar_ownership`
  preserve containment, known system UUIDs, state filters and explicit fleet omissions.
  Preserve the scoped feed before reducing ownership to the domain's six fields.
  Report a unique caller token only when it belongs to the selected owner's stamp.
  Reuse the existing parsers. Free text stays unparsed. An empty partition or VIOS feed
  requires confirmation from a complete summary that the system is operating.
  Respect an installed resolver hold check. The facade installs none itself.
  For LPAR detail, verify the default profile's UUID, exact name and parent via contained
  profile inventory using the authenticated REST origin, including a fallback port.
  Missing proof, including a secondary profile HTTP 404, yields
  unavailable. Secondary validation failures preserve the primary observation
  without swallowing TLS, authentication, timeout or other remote failures.
  Only a primary partition HTTP 404 can signal deletion for the unscoped exact UUID.
  Propagate session expiry even in fleet reads. Distinguish
  an empty successful detail from HTTP 404. Neither a missing state nor an incomplete
  feed proves deletion. Refuse partial quick property responses before decoding
  quoted or plain state values. Complete empty responses return a state value of None.
  Preserve annotated ownership and boot fields, including an empty description.
- `get_lpar_description` and `list_lpar_refcodes` bind contained identities before
  invoking existing SSH readers on the supplied configuration. Preserve command errors,
  count validation, newest-first order and optional offline source details.
  `read_lpar_boot_order` promotes the domain's checked five fields.
  Apply the existing bounded SSH transport to both SSH reads. Limit each
  command to 1 MiB of combined stdout and stderr, following the observation limit
  in ssh/lpar_serial.py. Preserve the configured timeout. Overflow raises
  HMCCLIError without returning partial data.
- `get_job` and `wait_for_job` use the domain polling engine. Validate the persisted
  ID and request path, including encoded dot segments, before invoking a factory.
  Only None uses the default schedule. A found job without usable response identity
  raises `HMCError`. Retain a genuine mismatch for caller reconciliation.
  Preserve the supplied endpoint,
  response-derived identity, stale-link recovery, confirmed disappearance, terminal
  classification, single poll at zero, soft deadline and cancellation under
  [ADR 0093](../../adr/0093-cross-process-job-polling-contract.md).

## Ownership and evidence

Private adapters convert bare scalars, rows and lists at the library boundary. Changing
domain returns would require migrating application callers. Direct promotion works
for already matching job and capacity result types. Keep selector, numerical
conversion, ownership parsing and polling policy with their existing owners.
Pin the staged signature, model and exception graph in the public API tests.
Check the same export names, coroutine signatures, result fields, defaults, literals
and exception types again in the isolated library-only wheel probe.
Exercise remote-shaped inputs and errors through the facade, including a resumed job
and multiple calls on one live event loop with a mocked transport.

## Validation before projection

Use the client's REST byte bound and the SSH observation bound above.
Private readers validate the original structure before selecting one row or projecting any evidence. The same rules
apply to primary, fallback and confirming reads.

- Check completeness on HTTP headers, Atom pagination and counts, and quick
  summary keys. Check the feed envelope and its SELF paths before conversion.
  Require unambiguous entries and typed content. Validate profile counts,
  structure bounds, IDs, SELF paths and parent evidence on retained elements
  before converting the feed once for its serialized size limit. Read profile
  details directly from the checked XML. Check job links and fields before
  conversion. Equivalent job aliases and the known relative companion are
  compatible with one canonical job path. For systems and partitions, validate
  XML fields before conversion and reconcile the resulting identities, parent
  references and entry links before returning any rows.
- Check direct scalar fields and relationship attributes in their original
  namespaces. Preserve annotated leaf values, including job and capacity data. Never interpret a nested field
  or a namespaced attribute as an ordinary scalar or link. Keep a missing or
  unverifiable default profile unavailable. Verify a single exact name against
  a complete contained profile feed and its bounded detail reads.
- Preserve sparse systems and the ADR 0138 null-property fallback. Use a
  complete summary for the fallback name and check the returned identity.
  Propagate session expiry, TLS and transport errors from every read.
- Test response order, field aliases, incomplete child and parent feeds, and
  errors at each fallback through mocked transports. Domain callers retain
  their existing entry points, lifecycle and selection policy.

## Failure model

1. **Actors and deployments.** A trusted backend reads one configured HMC at a time
   through an authenticated client. Consumers may restart between calls.
2. **Invariants and assets.** Preserve the client's lifecycle, resource scope and
   job identity. Incomplete evidence cannot prove absence or job success.
3. **Accepted failure classes.** Observations can race independent writers because
   the reads do not reserve resources. Firmware-specific raw keys can vary. Waits can
   exceed a schedule while confirming disappearance or awaiting a bounded HTTP read.
4. **Covered elsewhere.** The caller associates persisted handles with their backend
   and reconciles effects. The client owns TLS and authentication. Hardware verification
   and publication belong to #2264 and the operator.

## Threat model

1. **Boundaries.** Add supported in-process reads. Extend the supported interpretation
   of existing REST responses, SSH output and caller-persisted job selectors.
2. **Actors.** The caller and its configured credentials are trusted. Remote responses
   can be malformed and stored handles can be stale or mispaired.
3. **Controls.** Reuse scoped selectors, SSH quoting and field validation, bounded
   client XML parsing, job-path checks and existing exception types. Report uncertain
   identity through the specified absence fields or errors. No request follows a
   supplied href to another host. Raw observations remain caller data.
4. **Out of scope.** Credential holders can bypass the facade. Account isolation,
   guest readiness and distributed locking are outside the observation contract.
