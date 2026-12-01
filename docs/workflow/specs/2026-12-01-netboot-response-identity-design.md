# Verified partition and discovery job reads

Directed network boot needs to know which partition and job produced an adapter location.
The ordinary HMC reader accepts bare resources and returns the first feed entry. Flattening also
discards namespace and sibling information. The checks below run before that conversion.

## Client contract

Call `HMCClient.get_verified_logical_partition(lpar_uuid)` to retrieve a single partition entry.
Supply a `DiscoveryJobIdentity(lpar_uuid, profile_uuid)` to the optional `discovery` keyword
of `submit_job` and `wait_for_job_entry` to bind discovery to the intended request. The
caller builds the discovery request from those same UUIDs and selects the validated submission's
`Resource.JobID` as the poll identifier. The ordinary call signatures keep their existing defaults.

Accept a single Atom entry or a feed containing exactly one entry, one immediate Atom content
element and exactly one immediate element child in total. Check that child's qualified name
and flatten the same element. Reject competing or nested
entries, content elements and resources of the expected kind. Use the existing defused XML parser,
then flatten the verified entry into the usual dictionary. Malformed responses raise an HMCError
naming the request and failed field. Never use an echoed address as a request destination.

For partitions, require an Atom ID or PartitionUUID. Check both when present, any resource
metadata AtomID, and every global or managed-system-scoped partition SELF link against the
requested UUID. Check canonical UUID syntax before comparing hexadecimal digits without regard
to case. Scoped links must agree on a valid managed-system UUID. Returned type and state must
be correctly namespaced scalars when present. Issue #868 decides which values allow activation.
Job entries use a per-entry Atom UUID distinct from the stable JobID. Require a single scalar,
path-safe JobID within the existing 256-character UOM path segment bound on submission and
every read, and equality with the submitted JobID on every poll.
Check every SELF link's job identity, including the firmware's relative nulljobs companion, and
any echoed request URL, TargetUuid, GetNetworkBootDevices operation, LogicalPartition group
or LogicalPartitionProfileUUID parameter. Reject contradictory,
malformed, duplicated or incorrectly namespaced identity fields and attributes masquerading as
identity elements. Require the declared request wrappers and reject mixed text in element-only
identity containers. A genuinely absent optional echo is valid. Limit each identity href to
2048 characters before parsing its authority and path. Unsupported XML encodings carry the
same request-specific HMCError as malformed XML.
Validate before the wait loop observes status or time remaining, including its first read at zero
timeout. Poll only the canonical global jobs endpoint for the bound JobID.

## Failure model

- Actors and deployments include operations using an authenticated HMC client against supported
  HMC firmware, and tests using its HTTP boundary.
- The protected values are the partition identity, submitted job and request identity. A
  contradictory intermediate entry ends the operation before another poll can mask it.
- An absent optional echo carries no evidence. A valid envelope from a console that consistently
  misrepresents both identifiers and contents cannot be distinguished by response parsing.
- Issue #868 owns boot eligibility, status/result interpretation, activation refusal, MCP, CLI and
  allowlist documentation. Issue #2033 owns product-path hardware evidence.

## Verification

Use checked-in firmware partition and ordinary job envelopes at the HTTP boundary. Explicitly
identify discovery echoes derived from these ordinary jobs as synthetic. Check shape, namespace,
cardinality and identity failures on submission, running, terminal and timeout reads. Include
ordinary callers as controls. The original discovery job expired before it could be reread.
