# Separate REST optical media from volume-group storage

## Problem

[#2219](https://github.com/randomparity/hmcpctl/issues/2219) separates the
File Broker and optical-media flow from volume-group and vSCSI operations
without changing the composed client. The ownership decision is recorded in
[ADR 0452](../../adr/0452-rest-client-storage-ownership.md).

## Scope

- C1. Move `_web_file_*`, `create_optical_media`, `delete_optical_media`,
  `list_optical_media`, `list_optical_mappings`, `create_optical_mapping` and
  their optical-only helpers and constants from `client_storage.py` to
  `client_optical_media.py`. Remove the original definitions. Compose the new
  mixin in `core.py` with the existing `StorageMixin`. Keep the
  method arguments, defaults, annotations and return behavior.
- C2. Keep media repository creation, lookup, resize and deletion in the
  volume-group owner, with shared group RMW and mapping RMW. The new mixin
  calls those existing helpers through the shared client contract or imports
  the shared module-level helpers directly. `list_optical_media` extracts valid
  media across the current response's parsed entries. `list_optical_mappings`
  and `get_media_repository` use the first parsed entry. General mapping
  predicates and result types stay in their existing modules.
- C3. Update the optical mixin harness, direct optical helper imports, optical
  parser patch target and UUID request-path inventory. Application, operation
  and live-test callers use their existing HMCClient methods or storage helpers.

## Failure model

- **Actors and deployments**. CLI and MCP operators and library callers use
  the REST client against a configured HMC managing VIOS-backed storage.
- **Invariants and assets**. Each method has one owner in the composed client
  and keeps its baseline signature and call behavior. Identity, ETag, write
  reconciliation, inventory checks and refusal behavior protect sibling disks,
  media and mappings. The relocated broker still streams and validates FileUUID.
- **Accepted failure classes**. V10R3 M1060 can accept a stale ETag on a
  VolumeGroup write. Callers serialize writers to the same VolumeGroup.
  [ADR 0328](../../adr/0328-native-boot-started-evidence-fills-the-code-set.md#findings)
  records the observed firmware behavior.
- **Covered elsewhere**. The core REST client owns session and transport.
  ISO operation orchestration owns staging, transfer reconciliation and
  File release scheduling. General group and mapping RMW stays with StorageMixin.

### Threat model

- **Boundary inventory**. Callers supply UUID selectors, names and ISO content.
  The configured remote HMC supplies XML, FileUUID, resource links and ETags.
  Added boundaries and widened boundaries are both empty.
- **Actor model**. Treat caller selectors and remote HMC response fields as
  input. Use the established client session, including the configured TLS policy.
- **Controls**. Preserve the request-layer UUID checks, construction of mapping
  links from validated managed-system identity and the active client base, and
  defused parsing of the existing XML paths. Keep FileUUID checks, current
  ETag and resource-identity preconditions and failed-write reconciliation.
  Mocked path, XML, write and broker tests protect these controls.
- **Out of scope**. Caller serialization, firmware behavior, transport trust
  selection and operation-level ISO staging retain the owners above.

## Global Constraints

- Use the repository's supported Python floor of 3.11 and the existing lock.
- Preserve the six-name `hmcpctl.api` facade and `HMCClient` signatures.
- Verify locally on the prepared worktree and through the existing amd64 CI matrix.
- Keep storage contracts, new HMC operations, persisted state and import-cost work outside this issue.
- Contact no HMC.
