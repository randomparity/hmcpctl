# Read every disk mapping on one VIOS (#2469)

## Problem

Before ST40 creates a disk, it must know whether any mapping on the selected VIOS uses the name.
The public list cannot say. It gives a pool logical unit no backing kind or name, so the row looks
like an empty optical drive, and it does not report two server adapters that claim one slot. The
checked reader in `scripts/live_test/network_mappings.py` sees both, but it records targets only
for the one client ST9 selects.

## Decision

Add `read_all(system, uuid, server_id)` to that module. The operator accepted that it is private
and costs one GET per use. A run already saves the system UUID, VIOS UUID and VIOS partition number
in its artifacts, so no lookup read is needed. The reply must match all three. ST9 also checks the
VIOS name, which the artifacts do not hold.

ST9's `read` and `read_all` share one function that checks the rows. Only the selection differs.
`src/hmcpctl/client/mapping_inventory.py` and the public list do not change.

The result holds the verified scope plus:

- `mappings`, keyed by mapping ID (`<server adapter>/<target device>`, ADR 0168). Each value has
  `client`, `kind`, `name`, `device`, `address`, `client_slot`, `server_slot` and any backing,
  adapter and target device IDs the HMC sent. An empty optical drive has kind `empty optical` and
  name `""`. A slot or address the HMC did not send is `None`.
- `unmapped`, the names of server adapters that have no mapping. They hold no disk name, but their
  slots take part in the conflict checks.

Any of these raises `HMCError`, and no partial result is returned:

| Evidence | Examples |
|---|---|
| Identity | wrong system, VIOS UUID or partition number |
| Reply | error status, empty body, bad XML, pagination, missing or repeated container, misplaced row |
| Mapping ID | missing adapter or target name, a `/` in either, an ID or target device seen twice |
| Client | no client link, the VIOS as its own client, one number for two clients, no number in any row |
| Slots | the two ends disagree, or two adapters claim one server slot or the same slot of one client |
| Backing | unknown kind, linked backing, names that disagree or carry extra spaces, a disk target without storage |

Client numbers are collected from all rows before slots are compared. A row without a client slot
therefore still links its client to a partition number, which another row's slot claim may need.
An adapter without a mapping names its client only by number. For that reason `read_all` also
requires each mapped client's number to appear in at least one of its rows.

### Mappings open to any client

A mapping with a target or storage but no client link is an error. No captured HMC reply contains
one, so its fields and slot values are unknown here. Returning a guess could hide a slot conflict,
and leaving it out could hide a disk name. A capture of a real one is the evidence needed to
accept it. An adapter with no mapping is different: a captured reply shows its shape, so it is
accepted and listed in `unmapped`.

### Alternatives

- Widen the public list. Its kind and name values are read by cleanup code in other arms, which
  would then match another client's pool unit (#2421, issuecomment-8017855494).
- Call `read` once for each client. That costs a GET per client and still omits clients the caller
  does not know.

## Failure model

1. **Actors and deployments.** An operator runs the live test arm against a lab HMC and a VIOS that
   other partitions share. CI replays files offline.
2. **Invariants and assets at stake.** Another client's disk. A used name must not be missed because
   a row was dropped or misread. ST9's checks and saved rows must not change.
3. **Accepted failure classes.**
   - A mapping changes after the read. ST40 owns writer serialization (ADR 0171).
   - A valid reply is refused because its shape has not been captured, such as a mapping open to
     any client or two unmapped adapters that both report the same open slot. The arm stops before
     any write, and an operator can inspect the VIOS.
   - A trusted HMC reports a consistent but false inventory.
4. **Covered elsewhere.** Comparing names and stopping the arm: #2470. UUID migration: #2382.
   Hardware runs: #2279.

### Threat model

- **Boundary.** The existing HMC reply to test-runner parse. No boundary is added or widened to a
  new actor.
- **Actors.** The operator's configured HMC is authenticated and trusted for content. Its reply can
  still be incomplete or malformed.
- **Controls.** The existing defused XML parser, response size limit, link origin checks and UUID
  path checks apply. `HMCError` text can quote the reply, so a caller records a fixed message, as
  ST9 does.
- **Out of scope.** A hostile HMC.

## Success

1. Each mapping in a mixed reply (pool unit, loaded optical, empty optical, adapter only) is
   returned with the fields above.
2. Each example in the table is refused with `HMCError` for the expected reason.
3. A reply is refused when only a row without a client slot links the two conflicting claims. The
   same reply with distinct slots is accepted.
4. An empty container, an empty optical drive, several targets on one adapter, a reply with only
   other clients, and different clients that use the same client slot number are accepted.
5. The existing ST9 tests pass unmodified. A new ST9 case shows that `read` still refuses an
   adapter with no mapping.
6. The mapping collections in the captured replies are accepted. Those captures hold virtual
   disks, physical volumes, loaded and empty optical drives, multi-target adapters and an unmapped
   adapter. One capture (`rest-vios-scsi-mapping-replace-storage`) first needs distinct adapter
   device IDs, because redaction made them identical. The captures hold no pool unit and no mapping
   open to any client, so those rest on edited XML.
7. Each `read_all` call sends one GET and no write.
