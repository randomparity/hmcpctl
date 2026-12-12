# Offline hardware history

[ADR 0456](../adr/0456-hardware-history-provenance-and-backfill.md) defines this
historical record. It makes no claim about fitness at a later commit and does not
qualify a release tag. [ADR 0457](../adr/0457-cut-over-hardware-history-and-release-verification.md)
connects authorized generated matrices and the installed historical projection.

From a development checkout prepared with `just setup`:

```sh
uv run --no-sync python scripts/hardware_history.py
uv run --no-sync python scripts/hardware_history.py --views
uv run --no-sync python scripts/hardware_history.py --backfill
```

The commands do not contact GitHub, an HMC or a VIOS. Backfill needs the local Git
commit `99fe229a34aee7bfea6bcdb9ff151e4664582c0d` and its catalog blob. Prepare
both while online before working offline, including in a partial clone: the
importer denies Git transports instead of fetching missing objects. `--root`
selects a development checkout.

## Records and views

`hardware-history.json` format 1 retains an ordered `observations` array. Each
record contains operation, observed date/time, full tested commit, scenario and
source provenance. Its SHA-256 identity hashes the compact JSON array
`[reference, event]` as UTF-8. A different operation or outcome for those same
coordinates is a conflict. Exact reimports preserve the file's bytes; new
observations append without replacing earlier values.

`generated-matrix`, `legacy-catalog` and `legacy-manual` remain distinct. Source
references, digests and event/scenario identifiers for legacy imports are bounded to
the reviewed sources. New generated matrices use public GitHub matrix references,
canonical JSON digests and row events, validated by `scripts/hardware_matrix.py`.
See [recording an observation](README.md#recording-an-observation). The
catalog digest hashes exact Git blob bytes; a comment digest hashes its REST
`body` string encoded as UTF-8, without newline/whitespace normalization or the
API envelope. Source truth still requires review against those public records.

First/last views compare exact UTC timestamps where recorded. Date-only records
span their UTC day and remain possible ties alongside that day's earliest/latest
known instant. The output arrays preserve those uncertainties; their display order
is not a fabricated timestamp. No view deletes intermediate observations.

## Imported sources and limitations

| Source | Positive observations | Gaps retained |
|---|---|---|
| [Pinned catalog](https://github.com/randomparity/hmcpctl/blob/99fe229a34aee7bfea6bcdb9ff151e4664582c0d/docs/capabilities/maturity.json) | 117 passed live observations with assertions and passed/not-required cleanup | Four failed attempts; no generated matrix URL is recorded |
| [ST74 matrix](https://github.com/randomparity/hmcpctl/issues/2007#issuecomment-7015477110) | Asserted aggregate `lpar.create` | Descriptive creation label, observed delete and baseline comparison are not asserted positive observations |
| [ST4 matrix](https://github.com/randomparity/hmcpctl/issues/2007#issuecomment-7015638943) | Fifteen asserted read observations | The vNIC row is merely observed; recovery was not automated CLEAN |
| [Manual vPMEM](https://github.com/randomparity/hmcpctl/issues/2007#issuecomment-7015489662) | Create, rename, delete, get and list | Manual evidence; no generated matrix; observation time was not recorded |
| [Manual client adapters](https://github.com/randomparity/hmcpctl/issues/2007#issuecomment-7015593356) | vSCSI/vFC adds, instance gets and deletes | Manual evidence; no generated matrix; observation time was not recorded |

The #2007 observations name tested commit
`d360978386a91940ae223f467d98219bf8ee9525`. Manual records retain the run date
2026-11-19 rather than inventing times from their publication timestamps. ST4
observations carry the [release owner's acceptance](https://github.com/randomparity/hmcpctl/issues/2007#issuecomment-7016327030)
of its matching manual recovery baselines, qualified to that run. This is neither
a new recovery exception nor evidence that automated recovery returned CLEAN.

`hardware-history-sources.json` contains the reviewed public metadata projection
of #2007, including non-positive source rows. It stores no comment prose or raw
run results. `hardware-history-gaps.json` is a derived report with safe source/event
coordinates, nullable registered operation and a closed reason. A source-wide
`matrix-unavailable` gap uses event `source` once per source rather than repeating
the same missing document for each positive observation. Other gap events identify
the failed, unasserted or insufficient row; they grant no positive history.

Backfill validates both existing artifacts, source candidates and conflicts before
writing. Each output replacement is atomic. A filesystem error between history
and gap replacements can leave the derived gaps stale; correct the filesystem
problem and replay. Retained positives remain immutable. One maintainer owns the
local import invocation; concurrent writers are unsupported.

Paired tests validate standalone CLI behavior, source expectations, malformed
records, conflicting outcomes, privacy boundaries and repeatability. They run as
part of the normal offline test suite. No live operation or release publication
is authorized by this history.
