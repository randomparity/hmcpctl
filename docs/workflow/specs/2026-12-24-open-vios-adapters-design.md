# Accept several VIOS server adapters open to any client

Issue: [#2478](https://github.com/randomparity/hmcpctl/issues/2478).

## Problem

`_check_slots` claims the remote partition and slot of an adapter without a client. Two unused
adapters that accept any client carry the same two "any" values, so the second claim conflicts
and the whole VIOS is refused.

## Scope

In `_check_slots`, an adapter without a client whose remote partition and slot are both 65535
claims that pair for one shared owner, `None`, instead of its own name. Open adapters then agree
with each other. A mapped adapter that reports the same pair still conflicts, as it does now.
Dropping the claim would lose that refusal. Server-slot claims do not change.

`_check_slots` remains the only owner of the rule. Its callers need no edit: optical listing, the
guarded storage view, decommission's grouped read and the live-test mapping reader. ST40 uses that
reader's `read_all`. ST9 uses its `read`, which still refuses any adapter without a mapping.

65535 comes from constructed data. No capture shows REST sending it for "any"; #2466 tracks one.

### Failure model

- Actors and deployments: a local operator or an agent running hmcpctl or the live tests against
  one HMC.
- At stake: decommission, storage mapping and optical media writes follow this check, so a real
  conflict must not be hidden.
- Accepted: if REST uses another marker, two open adapters are still refused. That is today's
  behavior and deletes nothing.
- Covered elsewhere: the capture (#2466), native listings (#2471), hardware runs (#2279).

## Success

- Adapters without a client and with both values at 65535 do not conflict with each other.
- These are still refused: a repeated real pair, a repeated pair with one value at 65535, a
  repeated server slot, and an open adapter beside a mapped one with the same pair.
- Mapped adapters take the same claims as before.

## Validation

- Contract: which remote pairs conflict. Mode: focused-test.
  `tests/storage/test_open_server_adapters.py` sends constructed replies through the four callers,
  in both row orders. Before the change, the open pair fails with
  `Contradictory mapping ownership`. Earlier checks raise the same text, so each refusal has an
  accepted twin that differs only in the conflicting value. Green:
  `uv run --no-sync pytest --no-cov tests/storage/test_open_server_adapters.py`.
