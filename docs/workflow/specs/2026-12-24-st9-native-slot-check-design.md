# ST9 stops on a bad native adapter listing

[Issue #2471](https://github.com/randomparity/hmcpctl/issues/2471) covers the
native vSCSI and vFC listings ST9 selects a server slot from. Recovery is
[#2472](https://github.com/randomparity/hmcpctl/issues/2472) and comparing
owners across sources is [#2407](https://github.com/randomparity/hmcpctl/issues/2407).

## Problem

The shared native reader accepts a slot or partition number of any length. ST9
sorts those numbers, sends one in a create request and converts it on the way.
A bad row can therefore reach a create, raise during conversion, or be reported
as a missing slot.

## The check

`scripts/live_test/network_native.py` holds the check, `checked(rows)`. It
returns the rows unchanged or raises `BadListing`. It takes no arm state, so
recovery can call it. Both public readers stay as they are. The whole listing
is checked, clients included, because ST9 also takes the used client slot from it.

- A row is a mapping with a partition name and a `client` or `server` type.
- `slot_num` is 0–65534 and `lpar_id` is 1–65534, in decimal without leading
  zeros. The remote fields have the same bounds, or are open.
- An open remote field is `any` or 65535. The shared reader already accepts
  `any`. No capture holds either form, so 65535 as the open number is an
  assumption: it is the highest number the product accepts for a slot. If it is
  wrong, ST9 stops on a real slot 65535. ST9 never picks a slot open to any
  partition. It can pick one assigned to its own partition whose remote slot is open.
- A local slot occurs once, and a partition has one name and one ID. This is
  the shared reader's existing consistency rule.
- Two rows compete when they name the same remote endpoint, both fields closed,
  and that endpoint has no row of its own. If it has one, that row must have
  the other adapter type and name the first row back. Open fields in it match
  anything, so several clients may name one open server slot. Two servers never
  share a client slot, even one whose own row is open.

The outcome does not depend on row order. The message gives the row number,
the field and at most 20 characters of the value.

## Where ST9 applies it

Each listing is checked at the read ST9 already makes, before anything is taken
from it. ST9 reads vSCSI rows to find its serving VIOS, before its first create.
It reads vFC rows at the start of the vFC exercise, after the vSCSI exercise has
been cleaned up. Reading them sooner would change the result rows of a clean run,
which recovery and the matrix check in sequence. So a bad vFC row stops ST9
at that point, and ST9 creates or deletes nothing after it reads one.

- At those two reads and at the vSCSI baseline, `BadListing` becomes the existing
  `MANUAL RECOVERY REQUIRED` failure row and stops the arm. The raw listing is
  already saved by the read, except for a refused vFC listing (below). A clean
  run gains no row.
- The recorder cuts text at 2,000 characters. When a vSCSI listing is bad, its
  row holds the list of all lines instead, as the label reads already do. A
  sound listing is saved as before.
- vSCSI output that is blank or lacks the requested columns is a bad listing.
- `hmc_list_fc_ports` refuses a malformed or contradictory listing itself, so ST9
  sees a failed call. Its four refusal messages count as a bad listing. The
  tests produce each through the registered tool, so changed wording fails there.
  The saved evidence is then the refusal text, without rows or a row number.
- Any other failed read keeps today's behavior, an unattributed skip.
- A bad listing at a later read counts as an unreadable one. The existing
  comparison then fails, which stops ST9 before the next write or fails the
  final comparison. At the label baseline the label exercises are skipped and no
  label is written.

## Failure model

- **Actors and deployments:** the operator running the network arm against an HMC
  with a shared VIOS. Recovery will call the same check.
- **At stake:** adapters of other partitions on the shared VIOS, and the hardware
  evidence that qualifies a release.
- **Accepted:**
  - An unrelated leftover pair that competes for an endpoint stops ST9 until the
    operator cleans it up. The issue asks for this.
  - A well-formed but false listing passes.
  - ST2 reads the vFC listing earlier in the same run. ST9 does not consult that
    saved read, so its VLAN and vSCSI exercises can follow a bad vFC row in it.
- **Covered elsewhere:** recovery reading these rows (#2472), agreement with REST
  and mapping owners (#2407), bounds on the REST fields (ADR 0495).

## Threat model

- **Boundary:** HMC command output entering ST9. None is added or widened.
- **Actor:** the HMC, trusted to authenticate but not to print sound rows.
- **Control:** the check above, before conversion or selection. Values reach the
  private results, and the operator's terminal cut to 20 characters.
- **Out of scope:** a hostile HMC printing consistent false rows.

## Success

- C1: each rule above stops the arm, for both kinds and in both row orders.
- C2: open rows pass and are not picked. The captured vFC listing passes, and the
  vSCSI pairs captured without all six columns pass once completed. vFC rows keep
  their quoted port pair.
- C3: no ST9 create or delete follows the ST9 read that returned a bad row, and
  the failure row says why.
- C4: the five malformed-CSV matrix cases expect one failure row, one call, no
  mapping read and denied qualification. The other ten are unchanged.
- C5: 65534, 65535, six digits, 4,301 digits and an ordinary slot run through
  the registered tools over scripted SSH for both kinds.
