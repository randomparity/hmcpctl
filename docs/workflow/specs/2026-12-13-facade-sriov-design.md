# SR-IOV adapter and logical port reads

[Issue #2283](https://github.com/randomparity/hmcpctl/issues/2283) completes the 19
reads and jobs in the [core contract](2026-12-11-core-facade-contract-design.md).
A blank listing or a filtered-out identity conflict can conceal an assignment.
[ADR 0460](../../adr/0460-sriov-facade-inventory.md) records the approved boundary.

## Global constraints

- Keep Python >=3.11, locked dependencies and the amd64 CI matrix on Python 3.11–3.15.
- Preserve the six connection names, existing domain callers, mutation policy and application output.
- Use absolute imports, existing frozen models and errors, and the supplied client serially.
- Keep CLI and MCP imports out of the library. No compatibility aliases, live access or new writes.

## Scope and success

Export `list_sriov_adapters` and `list_sriov_logical_ports` with #2260 signatures
and their reachable InventoryResult, InventorySelector, SriovAdapter, SriovLogicalPort,
CapabilityState and ResourceKind. Keep physical inventory internal. Reuse the complete
summary resolver from #2273 to require a unique SSH name on the supplied client.
Apply its 1 MiB combined stdout and stderr limit per command, including version and model.
Keep the configured timeout. Use the [captured envelope](../../adr/0183-sriov-read-envelope-from-captures.md).
An unadmitted read returns capability-unavailable with its reason and selectors before
requiring the logical read's adapter. An admitted adapter listing accepts an optional adapter ID.
Only the explicit empty sentinel or an intact header with no rows establishes empty data.

The private adapter checks the complete projected rows and the default key/value listing.
Leave domain filtering, authorization and mutations unchanged. No callers migrate.

- Require positive decimal adapter IDs. Preserve dedicated adapters with literal null IDs
  as unidentified. Reject duplicate IDs, inconsistent modes and malformed identities.
- Check configured Ethernet rows on the requested adapter. Read default unconfigured rows
  across the system and verify adapter, class and logical identity before selecting.
  Reject duplicate keys or port identities, unknown classes and misleading ownership or
  capacity evidence on unconfigured rows. Keep missing owner and percentages as None.
  Preserve decimal percentages and reject malformed or contradictory values.
- Index physical ports across the three admitted levels by ID and location. Check returned
  adapter, projected type against the current level, unique IDs and explicit parent references. Match an unconfigured
  location by its complete physical prefix and numeric slot suffix. Refuse contradictory
  parents before filtering, including a different adapter claiming a known prefix.
  No location-derived assignment.
- Preserve missing parent evidence on either side of the join as None. After validation a distinct logical ID
  can rule out a match. If a physical filter could still hide an unresolved row, raise
  HMCCLIError so the caller can repeat without the filter.
- Use #2260 SELECT and SSH errors. Reject invalid selectors with ValueError, malformed or
  blank listings and overflow with HMCCLIError. Preserve REST errors and cancellation.

## Validation

Test captured V10 and V11 responses and deliberate corruptions over mocked REST and SSH.
Exercise capability refusal, selectors, missing and conflicting parents, duplicate keys,
field classes, empty evidence, output limits and existing consumers. Pin the 19 reads and
jobs with the same manifest in checkout and installed wheel. Update the guide and run
`just verify` and all-files prek.

## Failure model

1. **Actors and deployments.** A trusted Python backend reads a configured HMC. CI uses
   mocked transports and installed distributions.
2. **Invariants and assets.** Preserve client credentials, target identity, completeness
   before filtering, unresolved observations and the published error and result contract.
3. **Accepted failure classes.** Independent HMC changes can race sequential reads.
   A snapshot cannot reserve resources. Visible contradictions fail the read.
4. **Covered elsewhere.** The transport owns host trust and timeouts. #2274 owns
   mutations. #2264 and the operator own hardware verification and release.

## Threat model

1. **Boundaries.** Two new Python entry points take caller selectors. Existing REST
   identity and SSH command and response paths now supply these reads.
2. **Actors.** Trust the application to supply the client. Treat operator input and
   HMC-controlled names and records as untrusted data.
3. **Controls.** Resolve and validate the system name before shell quoting. Admit only
   decimal adapter filters. Keep narrower selectors local. Retain host verification,
   byte limits and transport diagnostics. Check identities and content before projecting
   records. New parse errors identify the failed check without echoing raw responses.
4. **Out of scope.** A malicious client implementation already controls the caller's
   process. A compromised HMC can fabricate internally consistent observations.
