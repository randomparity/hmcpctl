# ST9 recovery compares adapter owners and ports across both listings

[Issue #2544](https://github.com/randomparity/hmcpctl/issues/2544). It is the second caller of
[the rule of #2543](2026-12-25-st9-paired-owners-design.md), and finishes
[#2407](https://github.com/randomparity/hmcpctl/issues/2407).

## Problem

Recovery checks the REST and the native listings of an ST9 run separately. If they disagree about
who owns a storage adapter, or show other ports, it can still exit 0.

## Design

`scripts/live_test/recovery/network.py` keeps the rows that its two readers have already checked
and passes them to `network_pairing.compare` and `network_pairing.added`. It adds no parser and no
second rule. Saved listings are compared with the saved owner inventory. Older files without one
use the fresh inventory, as the REST check does today, but take the VIOS names from the native
listing itself. A VIOS renamed since the run is then no disagreement.

### Pairs

A pair is the REST and the native row of one adapter kind and one moment. The title gives the
moment:

| Moment | REST title | Native title |
|---|---|---|
| baseline | `baseline` | `baseline` |
| after the add | `after add` | `after add` |
| after the delete | `after verified fixture delete` | `after delete` |
| end of the run | `final` | `final` |
| now | fresh read | fresh read |

ST9 changes no storage adapter between the two reads of a pair. The reads are still two commands,
so another user can change an adapter between them. Recovery cannot tell that from a wrong
listing, so a difference that the rule sees is a disagreement. For the fresh pair, the operator
can run recovery again. A title of a pair, or the paired creation reply, that is saved more than
once has no known moment, and gives exit 2.
The other listings (`after slot collision`, `serving VIOS`, `label owners`) have no counterpart
and are not compared.

### What each result means

The baseline pair shows what the partition had. The fresh pair shows what it has. Together they
are the required evidence for a clean result. The pairs between them only show whose a leftover
adapter is.

| Case | Result |
|---|---|
| Any pair, saved or fresh, disagrees | exit 2. The message names the partition, kind, moment and difference. |
| An adapter does not show its baseline REST port pair at a later moment | exit 2 |
| The native listing after the add is present and does not prove the adapter in the creation reply, by `added` | exit 2. |
| The file shows a storage add of the kind, and a baseline row failed or is absent | missing evidence, exit 2 |
| The native listing after the add passed, but its REST listing or creation reply is missing | missing evidence, exit 2 |
| The file shows no add of the kind, and a baseline row failed or is absent | exit code as before. There is no change to clear. |
| Older file without the native `after add` row (before #2543). It cannot be told from a new file that lost the row. | exit code as before |
| One row of a later pair failed or is absent | exit code as before. The fresh pair shows the end state. |
| The file has no native rows and no storage add | exit code as before |
| A bad saved row | exit 2 as before, also after a repair by hand. The same holds for a pair that disagrees. |
| A saved vSCSI text cut at 2,000 characters | a whole saved copy completes it, as now, and it is compared. If only the fresh text completes it, only its own whole rows are compared, since the rest would show later changes. A client slot that they do not show proves nothing. The reply is then judged against the REST baseline, which is whole. With neither, exit 2 as before. |
| The fresh native listing cannot be read, and any saved listing of the kind passed, `after add` included | exit 2 |
| It cannot be read, and ST9 could never read it either, and the file shows no add | exit code as before |

The file shows an add if it holds the row of either add, whatever its result, or a REST listing
that ST9 reads only after one: `after slot collision`, `after add` or `after verified fixture
delete`.

The line about `after add` in the last but one row is new. It changes the expected result of
`test_native_fresh_unavailable` on purpose.

Disagreements and missing evidence are always named, also beside another problem.

The serving VIOS comes from the saved mapping baseline. `compare` needs one, but only the server
slots that `added` uses depend on it. Files without the mapping row have no native `after add`
row, so for them any VIOS of the inventory will do.

Changes to the server slots after the run are not compared. ST9 does not change them, and an
operator may.

### What recovery tells the operator

A disagreement names the slots or partitions that differ, and asks for both listings to be
inspected before any repair. Recovery prints no delete command for a storage adapter. The hint of
`placement_drift` points to the `MANUAL RECOVERY REQUIRED` rows. One that reports an unconfirmed
deletion proves that the adapter is the run's. One that says `ownership not proven` may name an
adapter left in place, but only by the UUID that the creation reply claimed. The
operator must leave that adapter alone unless the REST listing shows this UUID now and not at the
baseline, and both listings show the slot and server end of that reply.

## Failure model

- **Actors and deployments:** the operator who runs recovery on a private results file, against
  one HMC with an inactive test partition. Offline tests.
- **At stake:** a false clean result that leaves an adapter behind, and a hint that leads to the
  deletion of another owner's adapter.
- **Accepted:**
  - A file that lost every trace of an add looks like a run without one, and a file that lost only
    the native `after add` row looks like an older file. The fresh pair is compared if the REST
    baseline row is left, since recovery reads only the kinds that have one.
  - A disagreement hidden in the cut part of a saved text is not seen.
  - If the HMC omits a client without a server adapter from its native listing, or prints ports
    otherwise than expected, recovery gives exit 2 as ST9 stops, also for an older file that gave
    exit 0.
    [#2466](https://github.com/randomparity/hmcpctl/issues/2466) owns both questions.
- **Covered elsewhere:** interrupted runs (#2394), mappings (#2392), Ethernet (#2388, #2389,
  #2390).

## Threat model

- **Boundary:** a results file and HMC replies that recovery already reads. There is no new read,
  permission or format.
- **Control:** a row reaches the comparison only after its reader accepted it. Messages hold slot
  and partition numbers from checked rows and the escaped partition name, not port values.
- **Out of scope:** a file edited to be consistent and false.

## Success

- S1 (C1): both callers use `network_pairing`. Recovery has no field comparison of its own but the
  port pair across moments.
- S2 (C2, C7): for both kinds, each disagreement that #2543 tests gives exit 2 from
  `scripts/live_test_recovery.py`, saved at each moment and fresh.
- S3 (C4, C7): a clean round trip, reordered records, a real missing slot and an older file give
  exit 0.
- S4 (C3, C7): after an interrupted add the exit code is not 0, the adapter is named, and no
  delete command is printed.
- S5 (C5, C6): the hint and the #2543 design are corrected, and the pull request reports each
  criterion of #2391.
