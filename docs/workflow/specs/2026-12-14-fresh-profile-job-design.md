# Recognizing a fresh saved-profile job

[Scope and operator decisions](https://github.com/randomparity/hmcpctl/issues/1867#issuecomment-7706109503)
clarify [ADR 0242](../../adr/0242-partition-profile-lifecycle-contract.md). A captured V10R3
fresh save returned a single zero CLI code. Requiring two absent diagnostic parameters discarded
the observed terminal state. An isolated zero code alone cannot establish what changed.

## Global constraints

Python >=3.11, existing locked dependencies, macOS development and amd64 CI on Python 3.11–3.15.
Keep the public API, writer checks, polling schedule, request count and lifecycle gates intact.

## Decision and success

- Profile core owns one positive XML test for this case. Extract the client's private polling loop
  so the fresh LPAR path can inspect the same response before flattening removes namespaces,
  repeated entries and whitespace. Reuse the existing checked XML envelope and link readers.
- The private job and XML readers expose the original root to profile verification. Require a
  standalone Atom entry with one Web JobResponse, original JobID, COMPLETED_OK, matching TargetUuid and
  relative RequestURL, echoed LogicalPartition SaveCurrentConfig and a single exact
  PartitionProfileName. Results must carry only returnCode with literal value 0 besides metadata.
  Reject unrecognized fields, competing values and errors across the entry. Preserve the three-field reader
  including for overwrite, VIOS and ChangeDefaultProfileName, where the capture proves nothing.
- Keep the latest identity-checked terminal ID and status if parsing fails. Omit raw job data and
  vendor error details on that path. Give actionable statuses the generic ADR 0081 error.
  An invalid identity cannot replace submitted evidence.
- Only the unique contained name and UUID readback can complete the new case. Check prior
  UUIDs case-insensitively where the writer and recovery journal have a baseline. The facade
  still compares configuration independently. Missing or ambiguous evidence requires
  reconciliation. Do not retry a write.
- ST46 independently reads the create, overwrite and two default jobs by distinct IDs. Only the
  LPAR create step may use this evidence, bound to the journal target, scratch name and original
  checked fresh identity. Preserve stage order, baseline restoration and recovery-copy equality.
- Replay tokenized XML against the three readers. Confirm the private replay separately.
  Fixed-revision live proof stays open on #1867 pending the authorized #2279 window.

## Failure model

- Actors and deployments — authenticated operators using the domain, CLI, MCP, Python facade or
  named ST46 procedure against an HMC under coordinated exclusive writers.
- Invariants and assets — attribute completion to the original save, preserve uncertainty and
  ensure recovery still checks the entire lifecycle before the operator relies on it.
- Accepted failures — unobserved result variants may require manual reconciliation because
  this change recognizes one observed variant only. The writer window cannot fence other actors.
- Covered elsewhere — profile maintainers own other job shapes. Facade maintainers own MAC and
  configuration comparison. Workflow maintainers own persistence and provisioning.
  The #2279/#2280 operator owns hardware, qualification and release.

## Threat model

- Added boundaries — none. Widened boundaries include HMC job responses and ST46 create evidence.
- Actors — trust the authenticated connection and operator-controlled intent. Treat returned
  XML and checkpoint data as fallible. A fabricated coherent HMC and journal are outside this
  model because these reads cannot attest their issuer independently.
- Controls — bounded, single-resource XML, checked SELF links and exact structural bindings
  precede success. Recheck job stages, original target and fresh identity on recovery.
  Keep raw job documents and private capture details out of outcomes and public evidence.
- Out of scope — other writers and workflow persistence remain with the owners above.
