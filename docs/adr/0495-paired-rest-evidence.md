# ADR 0495 — Check paired REST evidence before reducing ST9 results

## Status

Proposed for #2405 under [ADR 0463](0463-release-evidence-reuse.md).

## Context

ST9 uses REST results to decide whether it can try an add, remove a
fixture or report restoration. [ADR 0374](0374-vfc-vscsi-client-adapter-reads-and-update-disposition.md)
keeps the resource alongside a projection that can lose detail.

## Decision

Give the paired arm and recovery one private validator for the ownership
fields retained by the registered tools. Validate the complete scoped
inventory and each adapter entry before selecting fields for comparison.
Treat a contradiction as unreadable even when one value matches. Preserve
unsupported or absent optional evidence as absent only when the field was
omitted or the projection explicitly represents that omission.

## Consequences

Paired admission and independent recovery also need scoped LPAR and VIOS
reads. A conflict after an add can leave work for manual recovery. Existing
tool replies and saved result formats remain unchanged. The validator cannot
recover XML removed upstream or establish agreement with native slots.

## Considered & rejected

- **Keep the current reduction.** verified: the [parent review](https://github.com/randomparity/hmcpctl/issues/2391#issuecomment-7935738314)
  reproduced two competing values surviving conversion and passing selection.
- **Change shared leaf parsing.** judgment: the required ownership rules
  depend on the reader, the selected system and the role of the resource.
- **Check each call site separately.** judgment: duplicated interpretations
  could let recovery clear a result the arm rejected.
