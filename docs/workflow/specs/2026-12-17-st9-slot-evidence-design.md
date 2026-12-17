# ST9 evidence for an unavailable server slot

## Problem

The matrix reads registered tool names from result labels. A descriptive skip
loses the identity of the add ST9 could not attempt. Attributing every such
skip would also let unreadable inventory pass qualification.

## Scope

The FC reader checks its raw records before any duplicate key can overwrite
an earlier value. Only the documented empty-result message establishes an
empty FC listing. The other SSH commands retain their existing parser behavior.
ST9 checks the serving partition identities, slot records, client identities,
supplied pairing fields and storage mapping identities before attributing a
no-slot skip. No ownership or caller changes are needed.

### Failure model

- Actors and deployments include the operator running the network arm and
  callers of the registered FC read.
- Preserve valid inventory, hardware requests, cleanup and the release gate.
- A mapping may have a null identity under ADR 0168. Optional pairing fields
  may be absent under ADR 0374. Validate values when supplied.
- The matrix owns required and unattributed skip refusal under ADR 0454.

### Threat model

- Treat command responses and tool records as untrusted. Neither boundary
  receives additional authority or a new command.
- Reject malformed FC fields before projecting a record. Keep an ambiguous
  ST9 baseline unattributed. Errors must not echo the raw response.
- Hardware access and operator authorization remain with the live runner.
  A well-formed but fabricated response is outside the checks a reader can do.

## Success

A readable absence produces a skip naming the matching vSCSI or vFC add
with its reason, without a write or passing observation. Failed, missing,
malformed or contradictory input cannot establish absence.

## Validation

Use focused tests with the following command in the branch worktree.

```sh
uv run --no-sync pytest -q --no-cov tests/network/test_fc_sea.py \
  tests/unit/test_i_record_grammar.py tests/test_live_network_arm.py \
  tests/scripts/test_hardware_matrix.py
```

- FC input tests first expose silent acceptance of invalid replies. Retain
  the captured inventory, empty result and filtered command cases.
- Network arm tests first expose misattribution on inconsistent identifiers
  and malformed pairings. Check valid skips and restoration after actual adds.
- Matrix tests first expose lost operation names and ambiguity. Exercise the
  registered tools and preserve refusal of required and unattributed skips.
