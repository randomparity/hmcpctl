# Domain exception hierarchy

## Library contract

Issue [#2182](https://github.com/randomparity/hmcpctl/issues/2182) places two
catch points in `hmcpctl.errors`. Domain modules retain ownership of the leaves.

| Base | Concrete types |
| --- | --- |
| `HMCValidationError(ValueError)` | ResourceNotFoundError, OperationRefused, InsufficientPoolCapacityError, MediaMismatch, SnapshotValidationError, SriovLogicalPortCapabilityError, VnicCapabilityError, PcieAssignmentUnavailableError |
| `HMCOperationError(HMCError)` | OperationFailed, PcieAssignmentPartialError, SriovLogicalPortPartialError, VnicPartialError, BuildFailed |

The explicit leaf constructors preserve selectors, reasons and results. BuildFailed
and PcieAssignmentPartialError accept the HMCError message constructor and inherit
its status/body attributes.

## Reachable error paths

- Eight console raises guard the ownership, lifecycle, or availability required
  by a public read, write, pause, resume, open or close. Use the validation
  base and preserve cleanup on a close concurrent with resume.
- OperationContext.effect refuses to replay an unresolved effect. Store.set_state
  refuses ledger reclamation without a write transaction. Both preconditions
  are reachable by callers through those named methods and use the validation base.
- The decommission body currently wraps HMC and local input/permission exceptions
  with a bare RuntimeError. Preserve original HMC exceptions, including the
  concrete OperationFailed and its result. A submitted body can encounter a
  local refusal after a write. Report it as HMCOperationError with safe cause
  type and recovery advice for its direct caller. The worker persists the
  generic type/status warning and pauses before any further write. Keep OperationFailed
  ahead of the HMC fallbacks around journal effects in decommission power-off,
  mapping detach, adapter detach and delete, and in the provisioning leg. A full
  journal with settled effects remains terminal/failed without another HMC write.
  Disk and boot reconfiguration planners propagate the original OperationFailed
  advice from their nested planning helpers. Provisioning continuation preflight
  preserves the paused outcome of a PCIe or SR-IOV capability refusal.
- Both supported PCM categories are checked before lookup. Use the validated
  two-way dispatch, remove the redundant assertion, and classify an unsupported
  category as a validation refusal before HMC access.

- A resource change passed directly to the reconfiguration planner requires its
  profile. Boot and media writes and classifiers require their corresponding
  planned leg. Reject missing prerequisites with HMCValidationError before any
  write or classifier read. Rename-only planning still accepts an absent profile.
- A directly assessed virtual disk requires its volume-group UUID when locating it.
  Use HMCValidationError before reading the group and preserve the earlier inventory
  reads and handling of unreadable inventory. Optical media may omit their group.
- The disk, map and unmap classifiers require a disk leg in the recorded plan.
  Reject a missing leg with HMCValidationError before any HMC read. A disk-free
  plan remains valid when no disk classifier is invoked.
- Failed power jobs retain their known terminal status and a recognized
  partition state or a fixed unknown-state marker. Free-form job diagnostics
  and unrecognized state text stay out of the persisted warning.

## Failure model

- Actors and deployments: third-party library callers, local CLI, MCP service
  and its logical worker on the supported Python versions.
- Invariants and assets: concrete recovery data, operation outcome, ledger and
  guard ownership, bounded warnings, and confidentiality of remote diagnostics.
- Accepted failure classes: consumers of the old RuntimeError ancestry must
  migrate under the pre-publication contract change in #2182.
- Covered elsewhere: transport/configuration ancestry and unrelated families
  (#2180), warning imports (#2185), public export lists (#2189).

Remote HMC bodies cross a disclosure boundary when a logical worker persists
warnings. In both reconciliation and execution, ordinary HMC errors expose
only type and HTTP status. Preserve the operation-specific advice from OperationFailed. Catch the
concrete operation result before generic HMC processing.

## Success

A consumer can catch the 13 leaves using the table above, recover existing
fields and handle console and local operation preconditions through ValueError.
Focused lifecycle, logical and transport warning tests exercise those routes.
The repository integration and hook suites check the facade, CLI and MCP behavior.
