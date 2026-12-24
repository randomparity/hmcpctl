# ST9 confirms the approved target before its first write

[Issue #2498](https://github.com/randomparity/hmcpctl/issues/2498) is the first part of
[#2389](https://github.com/randomparity/hmcpctl/issues/2389). Preflight and ST2 follow in
[#2499](https://github.com/randomparity/hmcpctl/issues/2499), and binding later writes to the
verified switch in [#2390](https://github.com/randomparity/hmcpctl/issues/2390).

## Problem

ST9 takes the lowest-numbered switch that carries a VIOS trunk and the first unused VLAN of a
range. Nothing shows that they, the partition, the system or the HMC were approved for the run.

## The setting

`LIVE_TEST_NETWORK_TARGET_JSON` is optional and holds one JSON object with exactly these keys:
`hmc_uuid`, `system_name`, `system_uuid`, `partition_name`, `partition_uuid`, `switch_id` and
`vlan_id`. One value cannot be half set, which seven variables could be, and it needs no second
file to protect. Two other optional settings already hold JSON. The values are identifiers, not
secrets, and the results file already holds such names.

Loading the configuration refuses a missing, unknown or repeated key, a value of the wrong JSON
type, a malformed UUID, a negative switch or a VLAN outside 1–4094. The message names the setting and its keys, never the
value. An absent or empty setting means no approved target. Older results files decode as before.

The HMC is named by its console UUID because `hmc_get_console_info` reports it whatever address
or alias the run connects to. The switch is named by its ID because that is what ST9 sends.

## The check

`scripts/live_test/network_target.py` holds `check(target, readings)`. It does no I/O and takes
no arm state. `Readings` holds the data of the reads as their tools return it, so a caller only
passes on what it read. `check` returns nothing, or raises `Refused` with the first difference.
Each message starts with the reading it came from, including when a reused ownership check
raised the error, and the partition and VIOS listings are told apart:

1. The console UUID is the approved one.
2. The system reports the approved name and UUID.
3. The `lssyscfg` reading is one row with the approved name, state `Not Activated` and
   `resource_config` `1`. The partition and VIOS listings pass `network_rest.owners`, the check
   ST9's storage exercises already use: complete, one system, no repeated name, ID or UUID. The
   approved name has the approved UUID there and in `hmc_get_lpar`, and one ID in all three.
4. Each switch in the listing has its own UUID and ID, and the approved ID is among them.
5. Each VIOS in the listing has a `TrunkAdapters` element. Each trunk adapter in it reports that
   VIOS's partition ID, a slot no other trunk of that VIOS has, and a switch ID whose switch link
   is the UUID the switch listing gives that ID. At least one trunk is on the approved switch.
6. Each network in the listing has its own UUID and a readable VLAN, and none is on the approved
   VLAN, on whatever switch.

UUIDs compare with `resource_uuid_key`, names exactly. Row order can change which bad row a
message names, not whether the target is refused. The captured responses carry the element, link
and `LocalPartitionID` that rule 5 requires, including `TrunkAdapters` on a VIOS with no trunk.

## Where ST9 applies it

`vlan_baseline` runs before ST9's first write and already reads the networks, switches and
VIOSes. When the setting is present it also reads the console and the partition list, then calls
`check` on those readings and on the partition, system and client reads made just before. It does
so before today's early skips, so no exercise can write unchecked.

- **Accepted:** the approved VLAN and switch replace the range search and the lowest switch. The
  two extra reads are the only new rows. An unreadable client-adapter listing still skips the
  VLAN round trip, and the storage exercises then run on the approved partition.
- **Refused:** ST9 records one `network target` failure row with the difference and ends. It
  makes no write and does not try another switch or VLAN. No baseline has been registered, so
  none is compared. Recovery does not read the new rows. It does re-check the saved system,
  partition and VIOS rows, so it reports the file clean when those are sound and agree with each other.
  When one is failed, incomplete or contradictory, it reports ownership as unreadable (exit 2),
  as it does today for such rows. That asks for an inspection after a run that wrote nothing.
- **Earlier stops** stay as they are: a partition that is not one applied, inactive row, an
  unresolved system or partition, and a client-adapter listing that contradicts the partition
  end ST9 before `check` with their existing rows and no write.
- **Not set:** the calls and rows are today's.

The release window starts the same arm from the same `.env`, and its authorization text names the
VLAN range. So a window that selects the network arm refuses to start while the setting is
present, before it shows that text. The message the operator sees names the setting and says to remove it. #2395
removes this refusal when it wires the target in.

## Failure model

- **Actors and deployments:** the operator running the network arm against a shared HMC. #2499
  will call the same function from preflight and ST2.
- **At stake:** other partitions' networks and adapters on the shared system.
- **Accepted:**
  - A change between the reads and the write is not seen. The window is one run's baseline.
  - An HMC that cannot serve its console record (HTTP 500, #880) refuses each run with a target.
  - A complete, consistent but false reading passes.
  - A setting added to `.env` after a release window was authorized is not refused. The window
    does not re-read the network arm's other settings either.
  - Trunk copies nested in shared Ethernet adapters are not read; they carry no owner.
- **Covered elsewhere:** later writes and readback (#2390), preflight and ST2 (#2499), release
  dispatch (#2395), storage slots (#2407), interrupted runs (#2394).

## Threat model

- **Boundaries:** one added, the operator's setting, read by the runner and the release window; HMC responses already enter ST9.
- **Actors:** the operator is trusted but can mistype; the HMC authenticates but may send
  incomplete or contradictory listings.
- **Controls:** strict parsing at load without echoing the value; the rules above before a write.
  Differences reach the private results and the operator's terminal only.
- **Out of scope:** a hostile HMC returning consistent false listings.

## Success

- C1: a valid setting loads, and each malformed form above is refused at load without its value.
- C2, C3: each rule above refuses in `check`, for both row orders where rows repeat, and the
  valid target passes, including with the captured response shapes.
- C4: for a difference in each reading, a full ST9 run sends no write and records which reading
  differs and how. Unchanged recovery reports the file clean, or unreadable for the cases named
  above; the test states which for each. With a target that is neither the lowest switch nor in
  the VLAN range, writes use only the approved pair.
- C5: without the setting, ST9 never makes the two extra reads and today's tests pass unchanged.
  A release window refuses the setting with the network arm, and is as today without either.
- C6: `check` is a synchronous function of the target and the readings.
