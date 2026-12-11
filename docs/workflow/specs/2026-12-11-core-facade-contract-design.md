# Core Python facade operations contract

Issue [#2260](https://github.com/randomparity/hmcpctl/issues/2260), epic
[#2258](https://github.com/randomparity/hmcpctl/issues/2258),
[ADR 0455](../../adr/0455-core-facade-operations-contract.md).

## Problem and delivery boundary

Bunson needs an in-process interface for the epic's simple-LPAR lifecycle. The
installed `hmcpctl.api` currently has six connection/configuration/error exports.
This document specifies its next operation contract; it does not claim those
operations are installed today. Runtime exports, adapters, and executable contract
tests belong to [#2261](https://github.com/randomparity/hmcpctl/issues/2261).

The set below has **35 unique operation IDs**; `lpar.power_on` appears once even
though the epic uses it for both installation and ordinary power. Non-core domain
operations remain available on their existing pre-release module paths. Release
verification/history, MCP/CLI policy and release execution belong to #2259,
#2262, #2263 and #2264. This change neither accesses hardware nor changes Bunson.

The operator selected module-level async functions, existing opt-in power
ownership checks, explicit job waiting, frozen typed dataclasses, existing error
classes, proven replay, minor-release compatibility, and caller-driven workflows.
The choices were recorded in the issue's campaign scope annotation. Independent
internal review and independent Bunson consumer review are separate acceptance
requirements; one cannot substitute for the other.

## Global constraints

- Retain the project's Python >=3.11 runtime floor and existing dependency lock.
- Preserve CI's declared amd64 targets on Python 3.11, 3.12, 3.13, 3.14 and 3.15.
- Add no dependency, alternate-client protocol, compatibility shim or new operation ID.
- Runtime exports, adapters and executable contract tests are owned by #2261.
- No live HMC/VIOS access, tag, release or merge is authorized by this specification.

## Session, identity and trust

The caller opens the supported client and passes that same instance to successive
facade calls in its own event loop:

```python
from hmcpctl.api import HMCClient, HMCConfig

# The backend supplies these values from its selected connection/credential store.
config = HMCConfig.from_mapping({
    "host": hmc_host,
    "user": hmc_user,
    "password": hmc_password,
    "agent_id": "bunson",
    "authorize_power_operations": True,
})
async with HMCClient(config) as hmc:
    # After #2261, core facade calls accept this hmc instance.
    ...
```

Credential/profile selection is the caller's existing configuration responsibility.
`from_mapping` provides the existing isolated construction path; the facade does
not rebuild configuration from environment variables or select another profile.
Calls do not log the supplied client on/off, create another REST client/session,
call `asyncio.run`, or retain background work using that client after return.
Operation-required SSH transports, ISO download connections and console channels
remain separate existing transports; the single-session promise concerns the HMC
REST session owned by `HMCClient`, not a ban on those operation-required transports.
After a process restart the caller opens one fresh client for the resumed flow.

The owner identity is `hmc.config.agent_id`, falling back to `"hmcpctl"` under the
existing policy. Bunson supplies a stable identity through `HMCConfig.agent_id`,
not through a new per-call owner parameter. `caller_token` identifies a consumer's
creation request in the optional `[caller <token>]` stamp segment; it does not
replace the owner identity or confer permission.

The current stamp is `[hmcpctl owner:<id> created:<YYYY-MM-DD>]`, optionally followed
by `[caller <token>]`. The owning domain validators define admitted identity and
stamp characters. Creation reports whether stamping succeeded; an allocated LPAR
with a failed stamp is an existing resource requiring reconciliation, not a failed
allocation safe to repeat. `LparCreation.stamp_policy` retains `best-effort` and
`required`: required stamp failure still cannot roll back a completed allocation.

Existing ADR 0092 rules apply. Destructive/reconfiguring LPAR mutations check
ownership; unowned partitions remain allowed; foreign or malformed stamps refuse.
Primitive and logical power checks remain **opt-in**, controlled by
`HMCConfig.authorize_power_operations` (default false). Bunson enables it for shared
ownership as in the example. Exposed `ownership_override=False` parameters retain
the existing audited operator override; a consumer uses true only after explicit
operator approval. Logical power offers no ownership override. Ownership is
advisory cooperative protection, not an HMC-account security boundary or atomic
compare-and-set. The facade adds no MCP access-policy grant requirement to the
trusted in-process caller.

[ADR 0193](../../adr/0193-host-handoff-external-management-hold.md) deliberately
leaves the external-management hold hook unset for standalone library callers.
The facade does not install the MCP/CLI resolver hook or add a hold-token parameter
to primitive/workflow mutations. Handoff holds therefore fence cooperating
MCP/CLI paths using that same store, while standalone library calls remain
unfenced as the handoff document reports. An existing application-installed
caller context can still enforce its existing hook; the facade does not disable
it. This differs from the ADR 0190 journal partition guard, which prevents two
nonterminal logical operations claiming the same partition in the same journal.

## Public names and types

Operation IDs identify capabilities; the Python function names in the inventory
are the import names from `hmcpctl.api`. They are ordinary coroutines. The six
existing connection exports and supported `HMCClient` lifecycle remain unchanged.

Package-owned result models are frozen dataclasses with typed fields. Supported
model behavior comprises their declared fields/constructors; incidental domain
helpers such as dictionary-style access are not added to this facade promise. The
curated rows defined below are owned contract data even when current source
represents them as dictionaries; they are not exempted as vendor payloads. Frozen means
field assignment is prohibited, not deep immutability of nested vendor mappings.
Collections specified as tuples retain order. Opaque vendor payloads are ResourceSnapshot.raw,
ResourceChange.resource,
LparPcieWorkflowResult.lpar, StorageMutationResult.raw/resource and JobOutcome.job.
Their firmware-dependent keys are not part of the owned model contract. Fields
containing JobHandle or JobOutcome are typed package-owned models even when
named job; they are not made opaque by that field name. Consumers
use the typed identity/status fields for workflow decisions.

The following new facade-owned models make current bare dictionaries/scalars
explicit. These are specification declarations for #2261, not installed imports.
`T` denotes the declared type parameter, not an untyped payload.

```python
@dataclass(frozen=True)
class ResourceSnapshot:
    uuid: str | None
    name: str | None
    state: str | None
    raw: Mapping[str, object]

@dataclass(frozen=True)
class ResourceListing:
    entries: tuple[ResourceSnapshot, ...]
    unreadable_systems: tuple[UnreadableSystem, ...]

@dataclass(frozen=True)
class OwnershipEntry:
    lpar_name: str | None
    lpar_uuid: str | None
    description: str | None
    owned: bool
    owner: str | None
    unparsed: bool

@dataclass(frozen=True)
class OwnershipListing:
    entries: tuple[OwnershipEntry, ...]
    unreadable_systems: tuple[UnreadableSystem, ...]

@dataclass(frozen=True)
class StorageReference:
    vios_uuid: str
    type: str
    uuid: str | None
    backing_device: str | None
    mapping_id: str | None = None
    client_uuid: str | None = None
    server_adapter: str | None = None
    target_device: str | None = None

@dataclass(frozen=True)
class HandoffAdapter:
    mac: str | None
    port_vlan_id: str | None
    slot: str | None

@dataclass(frozen=True)
class DeclaredNetwork:
    address: str | None
    routes: tuple[InstallRoute, ...] | None
    dns: tuple[str, ...] | None

@dataclass(frozen=True)
class MappingEvidence:
    vios_uuid: str
    vios_name: str | None
    type: str | None
    uuid: str | None
    mapping_id: str | None
    client_uuid: str | None
    server_adapter: str | None
    target_device: str | None
    backing_device: str | None
    missing_identity: tuple[str, ...] | None
    relationship: Literal["target", "unknown"]
    disposition: Literal["detached", "failed", "planned detach", "retained", "unproven"]
    backing_storage: Literal["retained"]
    reason: str

@dataclass(frozen=True)
class OwnedStorageItem:
    kind: Literal["virtual_disk", "installer_media"]
    vios_uuid: str | None = None
    vg_uuid: str | None = None
    disk_name: str | None = None
    media_name: str | None = None
    reason: str | None = None
    target: str | None = None
    ledger_identity: Mapping[str, object] | None = None

@dataclass(frozen=True)
class DecommissionStorage:
    deleted: tuple[OwnedStorageItem, ...]
    retained: tuple[OwnedStorageItem, ...]
    pending: tuple[OwnedStorageItem, ...]

@dataclass(frozen=True)
class LparState:
    value: str | None

@dataclass(frozen=True)
class LparDescription:
    value: str

VerificationStatus = Literal["matched", "mismatched", "unavailable"]

@dataclass(frozen=True)
class ProcessorPoolObservation:
    target_pool_id: int
    configured: VerificationStatus
    current: VerificationStatus
    membership: VerificationStatus
    saved_profile: VerificationStatus
    running: VerificationStatus

@dataclass(frozen=True)
class ProcessorSharingObservation:
    completion_scope: Literal["current-configuration"]
    outcome: Literal["applied", "partial", "rejected", "unverified"]
    workflow_completed: bool
    submission_status: Literal["acknowledged", "rejected", "unknown", "not-needed"]
    configuration_verification: VerificationStatus
    runtime_verification: VerificationStatus
    before: Mapping[str, object]
    after: Mapping[str, object] | None
    expected: Mapping[str, object]
    submission_error: str | None
    read_error: str | None
    warnings: tuple[str, ...]
    pool_assignment: ProcessorPoolObservation | None = None

@dataclass(frozen=True)
class ResourceChange:
    resource: Mapping[str, object] | None
    change_location: ChangeLocation
    warnings: tuple[str, ...]
    sharing: ProcessorSharingObservation | None = None

@dataclass(frozen=True)
class LparPcieWorkflowResult:
    resource_created: bool
    workflow_completed: bool
    lpar: Mapping[str, object] | None
    ownership_stamped: bool | None
    steps: tuple[WorkflowStep, ...]
    warnings: tuple[str, ...]
    lpar_uuid: str | None = None

@dataclass(frozen=True)
class DeletedLpar:
    lpar_uuid: str

@dataclass(frozen=True)
class JobHandle:
    job_id: str
    job_href: str | None

@dataclass(frozen=True)
class PowerSubmission:
    lpar_uuid: str
    job: JobHandle | None
    already_in_state: bool
    warnings: tuple[str, ...]

@dataclass(frozen=True)
class BootOrder:
    lpar_uuid: str
    lpar_name: str | None
    pending_boot_string: str | None
    boot_device_list: str | None
    last_booted_device_string: str | None

@dataclass(frozen=True)
class OpticalMapping:
    mapping_id: str
    lpar_uuid: str | None
    media_name: str | None
    target_device: str | None
    raw: Mapping[str, object]

@dataclass(frozen=True)
class LogicalResult(Generic[T]):
    record: OperationRecord | None
    result: T | None
    pending_jobs: tuple[JobHandle, ...]
```

`T` is a `TypeVar`; `Generic`, `Mapping`, `Callable` and `Literal` have their
standard Python 3.11 typing meanings. `LogicalResult[T]`'s owned
`pending_jobs` contains HMC jobs; `record.operation_id` is a local durable operation
identity and is never passed to `get_job` or `wait_for_job`.
For provisioning/decommission previews only, `record=None`, `result` contains
the typed preview and `pending_jobs=()`. A dry run creates no operation, partition
guard or resumable identity; it does not continue an existing request.
A caller requests a preview with a complete new request and continuation="none";
a dry-run continuation is refused before journal access. Non-preview workflow
results carry a non-None durable record.

Existing input/result types are promoted with their current declared fields,
constructor defaults and literal alternatives, including their transitive
package-owned field types, except the explicitly declared facade normalizations
for scalar/mapping results and curated nested rows in this section. The authoritative source
inventory is the base commit
`49ca10cb3c45ce88fd7033a7154581950d49ba42`:

Type ownership inventory:

- `HMCConfig`, `ConfigError`: `config.py`.
- `PollSchedule`, `JobOutcome`, `PowerOnActivation`, `PowerOffOperation`: `jobs/`.
- `CapacitySummary`: `operations/inventory/capacity.py`.
- `UnreadableSystem`: `operations/systems/fleet.py`.
- `PartitionState`: `operations/partition_state.py`.
- `LparCreation`, `LparPcieWorkflowResult`, `LparPcieAssignments`:
  `operations/lpar/creation/core.py`, `operations/lpar/assignments.py`.
- `LparResources`, its processor/memory fields: `documents/lpar.py`.
- `InventorySelector`, `InventoryResult`, `SriovAdapter`, `SriovLogicalPort`,
  `SriovLogicalPortChangeResult`: `operations/virtualization/pcie.py`.
- `StorageKind`, `StorageMutationResult`, `StorageUploadResult`: `documents/storage.py`,
  `operations/storage/resources.py`, `operations/storage/iso_upload.py`.
- `ChangeLocation`: `operations/lpar/profiles/sync.py`.
- `InsufficientPoolCapacityError`; source sharing/pool evidence projected above:
  `operations/lpar/processor_pool.py`, `operations/lpar/sharing.py`.
- `ConsoleCapture`, `StopReason`, `ConsoleHeldError`, `ConsoleHoldLostError`: `ssh/console.py`.
- `ProvisionRequest`, `ProvisionResult`: `operations/lpar/provisioning/core.py`.
- `PowerAction`, `PowerMode`: `operations/lpar/power.py`.
- `OperationRecord`, effect/event/state/outcome types: `operations/logical/models.py`.
- `LparInspection`, `Section` and its nested section models: `operations/lpar/inspect.py`.
- `HandoffResult` and its nested document/hold models; InstallRoute for declared routes:
  `operations/lpar/handoff.py`, `operations/lpar/provisioning/media.py`.
- `DecommissionResult` and nested blast-radius/step models: `operations/lpar/decommission/core.py`.
- `StorageCleanup`: existing `Literal["retain", "delete_owned"]` from
  `server_tools/lpar/decommission.py`, moved to a presentation-neutral owner by #2261.

#2261 must turn this finite reachable type graph into an explicit facade export
manifest and constructor/field/literal assertions; no unrelated type becomes
supported merely because a module can import it. Package-owned nested TypedDict results
(including decommission blast-radius and
storage records) are promoted as frozen dataclasses with the same named fields,
nested types. A formerly optional owned mapping key is an explicitly optional
dataclass field defaulting to None; None means unobserved/not supplied rather than
proven empty. Opaque vendor mappings remain opaque.
Mapping-only results named above are adapted into their declared dataclasses.
The promoted `StorageMutationResult` has exactly `raw: object`,
`job: JobOutcome | None = None`, `lpar_uuid: str | None = None`,
`change_location: ChangeLocation | None = None`, and
`resource: Mapping[str, object] | None = None`, preserving its existing field
order/defaults. There is no warnings field. `ChangeLocation` has
`current_profile_sync: str | None`, `lives_in: ChangeLivesIn`,
`profile_name: str | None = None`; it does not carry warnings. The payload fields
are diagnostic/vendor data. When job is present, the adapter normalizes its real
JobID/href and the consumer persists `JobHandle(result.job.job_id,
result.job.job_href)`. A submission JobOutcome is not the polling-only found/status
guarantee in ADR 0093. A missing job alone is not completion: map/mount acknowledgement and strict
removal readback have their operation-specific meanings below. A returned job
means acceptance, not observed completion. Known outstanding asynchronous work
without a valid handle or a named strict completion proof raises HMCOperationError.
These result fields do not prove an exact mapping readback that was not performed.
`OwnershipEntry` corresponds to lpar_ownership_entry's six owned keys. None
means absent source text/identity; unparsed=True means a non-None description
without a parsed owner, including unrelated free text, not necessarily a malformed
stamp. Mutation authorization separately distinguishes malformed stamp fragments.
`LparInspection.resources.mappings` and handoff observed storage mappings become
tuples of `StorageReference`. DecommissionBlastRadius.storage_mappings uses that
same row. The facade projection adds exact mapping/client/adapter/device fields
using existing domain identity extraction from the grouped VIOS mapping; the
current collect_storage_records output alone does not populate these fields.
These typed identities let a consumer select storage.detach_mapping without
parsing a vendor payload. Unproven fields stay None and unresolved_mappings/source
status retains incompleteness; no synthetic ID is constructed from missing data.
DecommissionBlastRadius.mapping_evidence is `tuple[MappingEvidence, ...] | None`,
where None means no evidence collection and () means a completed empty collection.
Existing typed adapter rows retain type/uuid fields.
Handoff document.observed.adapters.items is `tuple[HandoffAdapter, ...]`. MAC,
VLAN and slot retain the current nullable text observations; a missing value
stays None and is not converted to 0 or an empty identity. The surrounding
SectionSource status distinguishes unavailable collection from a complete empty
collection. document.declared.network is `DeclaredNetwork | None`; no network
declaration is None. Within a declaration, missing address/routes/dns stays None,
while an explicitly empty routes/dns list becomes (). Observed adapter data is
not proof that the declared guest address/routes/DNS were applied.
Use existing InstallRoute(destination:str, gateway:str) for complete declared
route rows. Malformed persisted network fields or incomplete route identities
make Declared.source="unavailable" with a bounded detail and network=None; they
are not silently dropped or treated as an empty successful declaration. The
remaining HandoffResult fields retain their declared source/absence semantics.

`MappingEvidence` preserves the current curated evidence fields; source
"unknown"/missing identity strings normalize to None. missing_identity=() means
no identity field was missing, while None means that assessment was unavailable.
An unknown relationship or unproven disposition cannot authorize detach/delete.
Its fields describe the detach-phase observation; backing_storage="retained"
means detach did not delete the backing object. Later owned-storage cleanup can
delete it, reported by DecommissionStorage.deleted. The phase evidence is not
a final assurance that the backing object remains after the full workflow.
`DecommissionStorage` replaces the source's deleted/retained/pending mapping rows
with OwnedStorageItem. Exactly the observed identity fields are populated.
A pending effect may expose only kind/target; an unreadable ledger row exposes
kind/reason and diagnostic ledger_identity. Missing identity remains None, never
a reusable resource identifier. Retained reasons remain explicit strings;
reason="unreadable_record" is a stop for ownership-based deletion, not permission
to parse the diagnostic ledger payload. Deleted rows describe applied effects;
pending rows are uncertain/intended effects; retained rows are not deleted.

The following existing maps are explicitly diagnostic-only, despite sometimes
being assembled by the package: WorkflowStep.result, OperationRecord.result,
EffectRecord.identity, OperationEvent.detail and OwnedStorageItem.ledger_identity.
Their outer declared field/container types remain supported, but their internal
keys are not a consumer decision interface. Consumers use typed result fields,
record state/outcome, effect status/target and pending_jobs. They do not parse
diagnostic maps to obtain retry authority, job identity or cleanup ownership.
ProcessorSharingObservation.before/after/expected are bounded diagnostic copies;
its typed completion/submission/verification/pool fields carry consumer decisions.
Raw refcode entries remain diagnostic observations; boot_started is the typed
workflow outcome after the domain's baseline comparison, not a caller-parsed row.
Original domain modules remain the policy owners; the facade delegates and
normalizes rather than copying policy. #2261 must preserve existing MCP/CLI
wire behavior when introducing these library-specific typed projections; shared
domain policy is reused, while presentation serialization stays with its owner.

## Job and continuation semantics

A mutation submitting an HMC job returns persistable JobID/href fields by
default without waiting for terminal status: PowerSubmission.job is JobHandle,
StorageMutationResult.job is the existing JobOutcome carrying the pair, and
LogicalResult.pending_jobs contains JobHandles. The netboot discovery prerequisite
exception is stated below. Submission success proves acceptance only. A submitting adapter
extracts a real
HMC JobID/href rather than an action name or empty placeholder. If a possibly
accepted HMC job has no recoverable identity, it raises existing `HMCOperationError`
with the known target and reconciliation guidance; it does not invent a handle. An HTTP 202
without a job resource is accepted-only;
the removal rows permit a no-job result only with their named strict absence
proof, otherwise they raise for reconciliation. A successful job
also does not by itself establish guest readiness or a mutation's readback
postcondition. Calls that use synchronous REST/SSH requests or transfer a file
return after those requests and their documented verification; they do not invent
an HMC job when the firmware supplies none.
The operator-approved netboot exception is prerequisite adapter discovery:
`GetNetworkBootDevices` must finish successfully before a verified slot location
can be used to submit PowerOn. Primitive netboot retains that internal read-job
wait with existing `DEFAULT_POLLING` (300 seconds / 5 seconds, plus independently
bounded HTTP reads). It returns the subsequent PowerOn handle, never the
discovery handle mislabeled as activation. A discovery timeout, unsuccessful
terminal result or malformed/missing matching adapter result raises existing
`HMCError` before PowerOn is submitted. Cancellation during discovery similarly
submits no PowerOn, although the read-only discovery job may still exist.
A logical flow delegating netboot uses that same bounded discovery prerequisite;
it yields the subsequent PowerOn handle before waiting for activation completion.

Bunson persists both job fields together with its originating backend connection
association, then calls `wait_for_job` on an authenticated client for that same
HMC. A relative or absolute href does not select another HMC: the client
configuration controls the request destination, and a coincidentally equal JobID
on another HMC does not prove identity. JobHandle remains the existing two-field
ID/href pair; caller connection association is separate persistence context. The current ADR 0093
amendments govern: prefer response `Resource.JobID`; canonicalize supported job
paths; validate identifier/link before timing; only HTTP 404 or an empty successful
entry establishes absence. A supplied link's404 is confirmed by identifier through
the global jobs path. HTTP 400 REST000E,406,5xx, transport and TLS failures propagate.
A mispaired handle can identify another job: retain the originally stored ID,
compare response-derived identity, and reconcile before a destructive decision.
Re-persist a corrected href, not a differing response ID that would erase evidence.

`JobOutcome` retains `job_id`, `status`, `timed_out`, `error`, opaque `job`, `found`
and `job_href`. Read `found` first. Missing does not mean completed or never applied;
`timed_out=True` does not mean failed. Terminal statuses and errors retain ADR 0081
classification. `polling_factory` returns `PollSchedule`; omitted, 300 seconds / 5 seconds.
Zero timeout performs one read. A disappearance after an observed live job owes the
existing confirming read, so the schedule deadline is a soft bound; network-request
time is separately bounded by the client's HTTP configuration. Cancelling a wait
performs no job cancellation and does not close the supplied client.

The five logical capabilities below include two reads/handoff operations and three
journalled workflows. The journalled workflows (`provision_lpar`, `power_lpar`,
`decommission_lpar`) run on the supplied client in the calling coroutine. They
retain existing request-ID validation, owner/request binding, canonical-argument
conflict checks, effect intent-before-write, journal partition guards and live effect
classifiers. They return a `LogicalResult` when terminal, paused for attention,
ready for explicit boot, or awaiting an HMC job. Returning stops local execution;
no facade background worker remains. A nonterminal record does not imply an active
worker. The adapter records the pending phase; a yielded job uses `state="paused"`,
`outcome="needs_attention"`, existing
resume/abandon next actions and a curated waiting-for-job reason. It does not add
a public state or claim a process is still running. Pending handles are persisted
in the existing effect identity payload and reconstructed after caller restart.

After persisting and explicitly waiting on `pending_jobs`, the consumer calls the
same function with the same `request_id` and `continuation="resume"`. A repeat with
`continuation="none"` reads an existing retained record without replay, only in
the original store under its original owner/connection binding. The existing
[ADR 0190 journal](../../adr/0190-durable-logical-operation-store.md) is a restart
prerequisite: reopen the same private persistent HMCPCTL_STATE_DIR, or the same
platform-default directory, with its matching database/sentinel. An unmounted or
replaced state volume is not an empty history safe to resubmit. Restore or
reconcile missing journal evidence before submitting the same work again.
Terminal records are eligible for pruning after 30 days under the existing
retention policy. Once a row is gone, a complete continuation="none" call can
start new work with that request ID, including another restart; it is not a safe
status query. Explicit resume/boot/abandon on a missing record refuses with
OperationRefused(reason="not_found") and creates no work. Persisted IDs alone
provide no indefinite idempotency promise; nonterminal records retain their
existing retention rules. Resume rechecks
identity, ownership, journal partition guards, recorded arguments and uncertain effects on the
supplied client before another write. An operation continues only from a state
whose existing `next_actions` admits it. Boot remains an explicit `"boot"`
continuation for provisioning. Writer-window acknowledgements are per attempt,
not inherited capabilities: provisioning requires fresh
`exclusive_writer_window=True` on each non-preview, non-abandon call, including
resume/boot and repeat reads using continuation="none", preserving its existing
admission guard. Decommission with `storage_cleanup="delete_owned"` requires it
again on each non-preview, non-abandon call, including resume. Omission or false refuses before
writing.
Preview and abandon need no writer-window acknowledgement. A recorded prior True
does not authorize a later attempt. Abandon records the existing abandonment outcome;
it neither cancels an HMC job nor promises remote rollback. Conflicting concurrent
use of a request ID or journal-guarded partition is refused by the existing store
rules, not turned into another worker. #2261 must register caller tasks in the
same execution-ownership accounting as existing background workers: an active
caller coroutine cannot be mistaken for an orphan by another admission. Returning
or cancellation first attempts to persist the resumable/uncertain outcome. The
finished caller unregisters its own execution entry in finally even if the final
SQLite write fails; it never unregisters a successor. Propagate that store error
rather than leaving a completed coroutine registered as running. Durable intent
already precedes a remote write; a failed final update can leave that intent
unsettled. After storage recovers, existing orphan/effect reconciliation must
classify it before further writes. No completed local task is kept registered
while waiting for storage to recover. Existing external-process execution locking is
retained; no new journal database/schema or second effect store is introduced.

On a provisioning boot continuation after its PowerOn handle was explicitly
waited, the facade performs one zero-wait refcode observation window using the
original journalled baseline: existing wait_for_boot(..., wait_seconds=0). It
reads at most 20 rows and, only if baseline history is incomplete, the existing
maximum 100 rows. Each SSH request keeps its independent configured timeout; there
is no 15-second sleep/poll loop hidden in this facade continuation. A newer
qualifying boot-started code yields boot_started. No qualifying code, incomplete
history or an unavailable read yields needs_attention with the existing reason;
it neither resets the baseline nor reissues PowerOn. The caller may explicitly
resume to observe later, with fresh writer acknowledgement as required. MCP's
separate wait_seconds observation budget is not imported as an implicit facade
wait. This bounds local observation without adding a second timing parameter.

## Errors and replay

Each inventory entry names its complete applicable error sets. Sets below expand
to these existing classes; no new facade-only error hierarchy is created:

- `REST`: `HMCError`, `HMCTransportError`, `HMCTLSFingerprintError`.
- `SELECT`: `ValueError`, `ResourceNotFoundError` (`HMCValidationError`).
- `OWN`: `PermissionError`, `HMCCLIError`, plus `SELECT`.
- `SSH`: `HMCCLIError`, plus `REST` when resolving through REST.
- `CHANGE`: `LparUpdateError` (single-submission edit failure), plus `REST`.
- `SRIOV`: `SriovLogicalPortCapabilityError`, `SriovLogicalPortPartialError`,
  plus `OWN`, `REST`.
- `PCIE`: `PcieAssignmentUnavailableError`, `PcieAssignmentPartialError`, plus `SRIOV`.
- `LOGICAL`: `OperationRefused`, `OperationFailed`, `HMCValidationError`,
  `HMCOperationError`, plus `OWN`, `REST`. An inherited application hold hook
  can additionally raise existing `HoldRefused`; the standalone library installs none.

`HMCCLIError`, `LparUpdateError`, `HMCOperationError` and
`HMCTLSFingerprintError` are `HMCError` subclasses. `OperationFailed` subclasses
`HMCOperationError`; SR-IOV/PCIe partial errors subclass `HMCOperationError`, and
capability/unavailable errors subclass `HMCValidationError`. `HoldRefused` retains
its existing separate class and reason field, rather than being silently wrapped.
`ValueError` covers local selector/input refusal; `PermissionError` is ownership
refusal. Local journal/storage I/O failures (`sqlite3.Error`, `OSError`) propagate rather
than becoming remote failures. Existing exception fields, sanitized remote details and exception
notes
are preserved. Cancellation propagates as `asyncio.CancelledError`, except the
explicit console stop_on_cancel=True interrupted-result branch below; process-level
exceptions and defects are not normalized into a success result.

Where a logical workflow records an execution failure, its existing record/result
channel remains authoritative; the facade does not also raise a second generic
execution error for that same recorded outcome. Admission, validation and store
failures still raise their existing classes. No method promises that an exception
means the remote state did not change. In particular, connection loss after a
request, failed readback, cancellation or local timeout may leave an applied write.

Replay is allowed only when the contract proves what the repeated call will do.
The inventory's completion observations are checks, not automatic-retry licenses.
Read failures never establish absence. A safe caller either observes the exact
postcondition on the original UUID/mapping identity, resumes the same journalled
request, or stops for reconciliation. Names alone cannot establish absence of a
lost create or distinguish a replacement resource from the original. The facade
adds no blind mutation retry. Existing bounded read retries and explicit job
polling retain their owning domain policies.

## Operation inventory

In these signatures `hmc` is the supplied `HMCClient`. `system_name_or_uuid` scopes
selectors to one managed system; existing exact-name/UUID containment rules apply.
Optional-system parameters retain the existing blank-as-absent semantics. Lists
with incomplete fleet coverage retain explicit `unreadable_systems`; an empty
result with unreadable systems is not proof of absence. Guard descriptions name
ownership behavior separately from validation and operation-specific safety rules.

### system.list

```python
async def list_systems(hmc: HMCClient, state: str | None = None) -> tuple[ResourceSnapshot, ...]
```

Guards: authenticated read; existing state filtering. Errors: `REST`.
Postcondition: operating-system entries retain full observed data; disconnected or
non-operating systems may be sparse. This is a snapshot, not a capacity reservation.
Replay: read only; another call can observe later state.

### system.get

```python
async def get_system(hmc: HMCClient, system_name_or_uuid: str) -> ResourceSnapshot | None
```

Guards: exact selector resolution. Errors: `SELECT`, `REST`.
Postcondition: one observed system or the existing empty-success/no-match result;
remote errors do not become `None`. Replay: read only.

### capacity.report

```python
async def fetch_capacity_report(hmc: HMCClient) -> tuple[CapacitySummary, ...]
```

Guards: operating systems only; require reported capacity figures. Errors: `REST`,
`ValueError` for invalid/missing numeric capacity data.
Postcondition: system-reported total/free/assigned memory and processor units;
assigned includes VIOS/hypervisor accounting. Omitted non-operating systems are not
placement candidates; no readable system fails the report. Replay: read only.

### lpar.list

```python
async def list_lpars(hmc: HMCClient, system_name_or_uuid: str | None = None,
                     state: PartitionState | None = None) -> ResourceListing
```

Guards: system containment and admitted partition-state filter. Errors: `SELECT`,
`REST`. Postcondition: entries plus explicit fleet omissions; no consistent fleet
transaction or capacity guarantee. Replay: read only.

### lpar.get

```python
async def get_lpar(hmc: HMCClient, lpar_name_or_uuid: str, *,
                   system_name_or_uuid: str | None = None) -> ResourceSnapshot | None
```

Guards: exact-name/UUID resolution and supplied-system containment. Errors:
`SELECT`, `REST`. Postcondition: current entry or existing proven empty/no-match
result; a stale UUID404 still raises. Replay: read only.

### lpar.get_state

```python
async def get_lpar_state(hmc: HMCClient, lpar_name_or_uuid: str, *,
                         system_name_or_uuid: str | None = None) -> LparState
```

Guards: contained selector. Errors: `SELECT`, `REST`.
Postcondition: observed host partition state; `value=None` means an empty property
response, not a missing partition or guest readiness. Replay: read only.

### lpar.list_ownership

```python
async def list_lpar_ownership(hmc: HMCClient,
                              system_name_or_uuid: str | None = None) -> OwnershipListing
```

Guards: authenticated bulk read; no mutation authorization. Errors: `SELECT`,
`REST`. Postcondition: typed OwnershipEntry owned/owner/description/unparsed metadata and
explicit unreadable-system coverage. Free text without a parsed owner has unparsed=True; only
the mutation guard
classifies stamp-shaped malformed fragments as refusal. No inaccessible curated
dictionary keys are required for that consumer observation. Replay: read only.

### pcie.list_sriov_adapters

```python
async def list_sriov_adapters(hmc: HMCClient, system_name_or_uuid: str,
                              adapter_id: str | None = None) -> InventoryResult[SriovAdapter]
```

Guards: existing evidence-bounded firmware/environment read admission.
Errors: `SELECT`, `SSH`. Postcondition: available typed inventory or explicit
unavailable capability result; unavailable is not an empty hardware inventory.
Replay: read only.

### pcie.list_sriov_logical_ports

```python
async def list_sriov_logical_ports(hmc: HMCClient, system_name_or_uuid: str,
    adapter_id: str | None = None, physical_port_id: str | None = None,
    logical_port_id: str | None = None) -> InventoryResult[SriovLogicalPort]
```

Guards: existing read admission; adapter required on the available read path.
Errors: `SELECT`, `SSH`. Postcondition: typed configured/unconfigured observations
with existing unresolved-identity reporting; no inferred assignment from missing
capacity/location evidence. Replay: read only.

### lpar.create

```python
async def create_lpar(hmc: HMCClient, system_name_or_uuid: str,
    creation: LparCreation, assignments: LparPcieAssignments) -> LparPcieWorkflowResult
```

Guards: existing resource, role, memory-mode and assignment validation; no prior
owner check on a not-yet-existing LPAR; stamp after allocation. Errors: `SELECT`,
`REST`, `SSH`, `PCIE`, `HMCValidationError`, `HMCOperationError`.
Postcondition: the facade LparPcieWorkflowResult projection carries lpar_uuid
from the observed original create response, retained on successful and partial
follow-up returns. It is not obtained through a later same-name lookup. The lpar
payload stays opaque; the next call uses result.lpar_uuid directly. If the
original identity cannot be verified, lpar_uuid=None, workflow_completed=False
and warnings identify unresolved creation even if resource_created=True. No
consumer may infer absence or allocate again from that result. Stamp status and
ordered steps distinguish failed stamping/assignments from failed allocation.
A failed follow-up does not remove the LPAR. Replay: reconcile inventory by
original identity and caller stamp before
another create; the primitive has no idempotency-key guarantee.

### lpar.set_description

```python
async def set_lpar_ownership_description(hmc: HMCClient, lpar_name_or_uuid: str,
    description: str, *, system_name_or_uuid: str,
    ownership_override: bool = False) -> LparDescription
```

Guards: `OWN`; description grammar and stamp-fragment validation before writing.
Errors: `OWN`, `REST`. Postcondition: plain text keeps the current stamp/caller
prefix; an explicit complete stamp performs the existing restamp/handover. An
approved override writes the whole field as given. Replay: compare full description
first; a concurrent handover is not protected by compare-and-set.

### lpar.get_description

```python
async def get_lpar_description(hmc: HMCClient, lpar_name_or_uuid: str, *,
                               system_name_or_uuid: str) -> LparDescription
```

Guards: contained names resolved on the supplied client; existing SSH field read.
Errors: `SELECT`, `SSH`. Postcondition: exact observed description including stamp;
no ownership claim inferred from an unreadable value. Replay: read only.

### sriov.assign_logical_port

```python
async def assign_sriov_logical_port(hmc: HMCClient, lpar_name_or_uuid: str,
    selector: InventorySelector, capacity_percent: Decimal, *,
    system_name_or_uuid: str, profile_name: str,
    ownership_override: bool = False) -> SriovLogicalPortChangeResult
```

Guards: `OWN`; existing admitted environment, state, capacity, profile and exact
selector checks. Errors: `SRIOV`. Postcondition: assignment readback plus profile
persistence observations, or explicit partial failure; running and saved-profile
state are not conflated. Replay: verify the selected port's owner, capacity and
profile state; ambiguous/partial assignment requires reconciliation.

### storage.map

```python
async def map_storage(hmc: HMCClient, vios_name_or_uuid: str, lpar_name_or_uuid: str,
    *, system_name_or_uuid: str | None = None, kind: StorageKind,
    storage_name: str, target: str | None = None,
    ownership_override: bool = False) -> StorageMutationResult
```

Guards: `OWN`; contained VIOS/LPAR and backing-storage selection. Errors: `OWN`,
`REST`, `HMCOperationError` if an accepted asynchronous response lacks a handle.
Postcondition: synchronous mapping acknowledgement or asynchronous job identity,
with the existing result fields above; change_location describes profile-sync
context, not a verified mapping. Replay: after waiting on a returned handle, the consumer
checks exact VIOS/client/backing/target identity through supported inspection
observations before reuse. If the observation lacks that identity, reconcile
with the operator instead of replaying. A matching mapping is not permission
to create another adapter/mapping blindly.

### lpar.dlpar_proc

```python
async def set_lpar_processors(hmc: HMCClient, lpar_name_or_uuid: str,
    resources: LparResources, *, system_name_or_uuid: str | None = None,
    ownership_override: bool = False) -> ResourceChange
```

Guards: `OWN`; nonempty processor changes, mode-compatible values and existing
ETag concurrency check. Errors: `OWN`, `CHANGE`, `InsufficientPoolCapacityError` for pool capacity
refusal. Postcondition: a non-sharing edit has sharing=None and returns the existing
update acknowledgement and change-location context. Sharing mode, weight or pool
changes return ProcessorSharingObservation, preserving the independent outcome,
submission_status, configuration_verification, runtime_verification and optional
pool evidence. workflow_completed is true only for matched configuration;
partial/rejected/unverified are explicit incomplete outcomes, not success. An
unavailable independent read leaves after=None, unavailable verification and
read_error; do not advance dependent steps. An applied observation after an
unknown/rejected submission does not prove causality. Runtime/profile persistence
remain separately observed, not inferred from configuration matching.
Shared processor units and virtual processor counts retain distinct meanings.
Replay: compare requested configured/current fields; after an ETag conflict reread
and rebuild intent, never overwrite from an old document. No reboot is implied.

### lpar.dlpar_mem

```python
async def set_lpar_memory(hmc: HMCClient, lpar_name_or_uuid: str,
    resources: LparResources, *, system_name_or_uuid: str | None = None,
    ownership_override: bool = False) -> ResourceChange
```

Guards: `OWN`; nonempty memory fields in MiB and existing ETag check.
Errors: `OWN`, `CHANGE`. Postcondition: requested current-configuration memory
fields; runtime effect depends on RMC and profile activation context. Warnings do
not promise saved-profile persistence. Replay: reread requested fields and ETag;
no automatic reboot or activation is permitted.

### lpar.power_on

```python
async def power_on_lpar(hmc: HMCClient, lpar_name_or_uuid: str, *,
    system_name_or_uuid: str | None = None, force: bool = False,
    ownership_override: bool = False,
    activation: PowerOnActivation | None = None) -> PowerSubmission
```

Guards: configured opt-in ownership, existing activation/profile/netboot validation
and netboot server allowlist; force retains existing audited intent. Errors:
`SELECT`, `REST`, `PermissionError`, `HMCCLIError`, `HMCOperationError`.
Postcondition: ordinary activation with force=False returns an already-active
no-op when the target is activated, or one accepted PowerOn handle from an
inactive target. With force=True the operation submits PowerOn even if already
active. Netboot requires an inactive AIX/Linux target and refuses an active one
instead of treating it as a no-op.
No PowerOn terminal wait or optional post-activation affinity measurement is
performed by this facade submission. Netboot first completes the bounded
GetNetworkBootDevices prerequisite wait described above; discovery failure
submits no PowerOn. Replay: an already-active observation proves a no-op only for ordinary
activation with force=False. A forced repeat can submit another job; a netboot
repeat on an active target refuses. An inactive state cannot prove an earlier
PowerOn is not queued. Wait by handle then read host
state. A successful job plus `error`/`not activated` is not a successful activation;
network boot does not establish installation completion or guest readiness.

### media.upload_iso

```python
async def upload_iso(hmc: HMCClient, vios_name_or_uuid: str, vg_uuid: str,
    media_name: str, iso_source: str, *, system_name_or_uuid: str | None = None,
    expected_sha256: str | None = None,
    expected_size: int | None = None) -> StorageUploadResult
```

Guards: existing ISO URL allowlist, no redirects, size/time bounds, name/repository
checks and optional digest/size agreement. VIOS-scoped, no LPAR owner check.
Errors: `SELECT`, `REST`, `FileExistsError`, `OSError` for local temporary-file I/O.
Postcondition: repository lists the uploaded medium; source hash proves downloaded
bytes, not an independent VIOS content hash. This is a bounded file-transfer/readback
operation, not an HMC-job submission. Existing web File cleanup and TLS-failure
notes remain. Replay: inspect same media/repository and known web File identity;
name collision refuses replacement. A cleanup error may follow a completed upload.

### media.mount

```python
async def mount_optical_media(hmc: HMCClient, vios_name_or_uuid: str,
    lpar_name_or_uuid: str, *, system_name_or_uuid: str | None = None,
    media_name: str, target_device: str | None = None,
    ownership_override: bool = False) -> StorageMutationResult
```

Guards: `OWN`; exact contained VIOS/client/media selection. Errors: `OWN`, `REST`,
`HMCOperationError` if an accepted asynchronous response lacks a handle.
Postcondition: synchronous mapping acknowledgement or asynchronous job identity
with StorageMutationResult fields above. No result.warnings accessor or completed
readback is promised. After explicitly waiting if needed, consumer confirms
client/media/device through strict list_optical_mappings. Replay: first
compare that full tuple; a same media name on another VIOS is not completion.

### media.unmount

```python
async def unmount_optical_media(hmc: HMCClient, vios_name_or_uuid: str,
    lpar_name_or_uuid: str, *, system_name_or_uuid: str | None = None,
    media_name: str, ownership_override: bool = False) -> StorageMutationResult
```

Guards: `OWN`; exact selected mapping; existing ambiguity refusal. Errors: `OWN`,
`REST`, `HMCOperationError`. Postcondition: a returned real job handle means accepted removal
only; Bunson
waits explicitly and then checks exact VIOS/client/media/device absence through
strict list_optical_mappings. A no-job return requires the adapter to have observed
that exact absence through a complete read, whether the mutation response was
200/201 or 202. HTTP 202 alone is not removal. #2261 must stop discarding a supplied
job identity in the grouped mapping write. If asynchronous acceptance has no
recoverable handle and completion cannot be proven, raise existing
HMCOperationError, preserving uncertain state; do not invent a completed result
or resubmit. The backing ISO remains. Replay: verify exact absence before any
dependent destruction; absence of a different same-named mapping is insufficient.

### media.list_mappings

```python
async def list_optical_mappings(hmc: HMCClient, vios_name_or_uuid: str,
    lpar_name_or_uuid: str | None = None, *,
    system_name_or_uuid: str | None = None) -> tuple[OpticalMapping, ...]
```

Guards: contained VIOS and optional client. Errors: `SELECT`, `REST`.
Postcondition: a complete supported grouped VIOS observation with typed mapping
identities and opaque payload. #2261 must validate the requested VIOS identity,
collection shape and backing/client identity before filtering optical/client
rows; delegating the current lossy empty-list behavior unchanged is insufficient.
An empty tuple proves absence only from a valid matching VIOS entry whose
requested mapping collection is explicitly present and proven empty, or whose
fully identified rows prove none target this client/media. Empty HTTP204/no XML,
missing VIOS entry/group, malformed collection, duplicate identity or an
unclassifiable potentially relevant row raises existing HMCError. It is not
converted to empty or silently dropped. Clearly identified non-optical or other
client rows may be filtered. Replay: read only; unreadable/incomplete inventory
never establishes detached media.

### boot_order.read

```python
async def read_lpar_boot_order(hmc: HMCClient, lpar_name_or_uuid: str, *,
                               system_name_or_uuid: str) -> BootOrder
```

Guards: contained LPAR; existing supported partition/OS behavior. Errors: `SELECT`,
`REST`. Postcondition: observed pending boot string, device-list text and last-booted-device string;
not proof of a boot having used that order. Replay: read only.

### boot_order.set

```python
async def set_lpar_boot_order(hmc: HMCClient, lpar_name_or_uuid: str,
    devices: list[str] | None = None, *, system_name_or_uuid: str,
    ownership_override: bool = False, boot_string: str | None = None) -> ResourceChange
```

Guards: `OWN`; existing structured-device/raw-string exclusivity and OS support,
ETag write and readback. Errors: `OWN`, `CHANGE`.
Postcondition: pending boot order reflects the request; no boot or profile sync is
implied. Replay: compare normalized pending order, then rebuild against fresh ETag
if changing it; a conflict is not permission to overwrite unrelated attributes.

### job.get

```python
async def get_job(hmc: HMCClient, job_id: str, *,
                   job_href: str | None = None) -> JobOutcome
```

Guards: existing handle grammar/path validation. Errors: `ValueError`, `REST`.
Postcondition: current normalized job observation, including explicit found/status
and response-derived identity under ADR 0093. Replay: read only; missing is not
proof that the underlying mutation did not execute.

### job.wait

```python
async def wait_for_job(hmc: HMCClient, job_id: str, *,
    job_href: str | None = None,
    polling_factory: Callable[[], PollSchedule] | None = None) -> JobOutcome
```

Guards: handle validation before constructing/validating polling schedule.
Errors: `ValueError`, `REST`; caller factory exceptions propagate unchanged.
Postcondition: terminal, confirmed-disappeared, or deadline outcome under the
Job and continuation semantics section. Replay: repeat polling the same persisted
handle; this does not repeat the mutation or extend a previous wait's deadline.

### lpar.power_off

```python
async def power_off_lpar(hmc: HMCClient, lpar_name_or_uuid: str, *,
    system_name_or_uuid: str | None = None, immediate: bool = False,
    ownership_override: bool = False, restart: bool = False,
    operation: PowerOffOperation = "shutdown",
    allow_dump_restart: bool = False) -> PowerSubmission
```

Guards: configured opt-in ownership, shutdown/restart/dump combination validation;
no timeout-driven escalation to immediate shutdown. Errors: `SELECT`, `REST`,
`PermissionError`, `HMCCLIError`, `HMCOperationError`. Postcondition: one accepted PowerOff job
handle;
restart/dump is stated by the caller. Replay: wait and inspect original target;
repeat restart/dump can have another effect and must not be inferred safe merely
from an activated final state. No remote cancellation occurs when the caller stops.

### lpar.capture_console

```python
async def capture_lpar_console_by_selector(hmc: HMCClient,
    lpar_name_or_uuid: str, *, system_name_or_uuid: str,
    duration_seconds: float, max_bytes: int, idle_timeout_seconds: float,
    on_chunk: Callable[[bytes], None] | None = None,
    stop_on_cancel: bool = False) -> ConsoleCapture
```

Guards: contained target and existing finite duration/byte/idle bounds; existing
console acquisition/release rules. Errors: `SELECT`, `SSH`, `ConsoleHeldError` for acquisition
refusal; callback
exceptions propagate unchanged. A returned capture can report a mid-stream read
error through stop_reason/error rather than raise it. With stop_on_cancel=False,
cancellation propagates after mandatory release handling. With True, collection
cancellation becomes a normal ConsoleCapture(stop_reason="interrupted") carrying
bytes and release evidence. The flag does not suppress arbitrary pre-acquisition
or cleanup exceptions. Postcondition: bounded bytes, stop reason and independently
observed released flag. False release is a reconciliation obligation, not success.
ConsoleHoldLostError
can be named in the bounded error string when another client ended the hold;
this capture does not forcibly release that client's console. ConsoleHeldError
does not authorize takeover. The bounded capture never reconnects, so it does
not expose the ConsoleHeldAfterDropError reconnect contract.
Replay: a new capture opens another console interval and may contend for the slot;
it is not a continuation of previously captured bytes and sends no guest input.

### sriov.unassign_logical_port

```python
async def unassign_sriov_logical_port(hmc: HMCClient, lpar_name_or_uuid: str,
    selector: InventorySelector, *, system_name_or_uuid: str,
    profile_name: str, ownership_override: bool = False) -> SriovLogicalPortChangeResult
```

Guards: `OWN`; exact assigned-port identity, admitted environment/profile/state.
Errors: `SRIOV`. Postcondition: live/profile removal observations or explicit partial
failure. Replay: confirm port/LPAR/profile absence with complete observations;
ambiguous identity or partial persistence requires reconciliation.

### storage.detach_mapping

```python
async def detach_storage_mapping(hmc: HMCClient, vios_name_or_uuid: str,
    mapping_id: str, *, system_name_or_uuid: str | None = None,
    ownership_override: bool = False) -> StorageMutationResult
```

Guards: exact `<server adapter>/<target device>` mapping identity, uniquely bound
client LPAR, `OWN` on that client. Errors: `OWN`, `REST`, `HMCOperationError`.
Postcondition: a returned job handle proves accepted removal only; wait explicitly,
then require a complete exact mapping-ID/client absence observation on the original
VIOS. A no-job return requires that strict absence readback, including after a
200/201/202 response; acknowledgement alone is not removal. #2261 must preserve
any supplied handle currently discarded by delete_storage_mapping. Missing
asynchronous identity without proven completion raises existing HMCOperationError
for reconciliation, not a false no-job success. For consumer readback, the facade
inspection storage section must mark malformed/incomplete grouped inventory
unavailable, retain unresolved identities, and expose the typed exact mapping ID.
Require storage_source.status="ok", unresolved_mappings=0 and complete relevant
VIOS observations before using absence. The backing object is not deleted.
Replay: current missing-mapping input still raises ValueError; it is not a success
status query. Never start dependent destruction before exact absence is established.

### lpar.delete

```python
async def delete_lpar(hmc: HMCClient, lpar_name_or_uuid: str, *,
    system_name_or_uuid: str, ownership_override: bool = False) -> DeletedLpar
```

Guards: `OWN`; partition must read `not activated` before deletion. Errors: `OWN`,
`REST` (including existing409 state refusal). Postcondition: HMC acknowledged
removal of the resolved UUID; this primitive does not delete backing disks/media or
promise cleanup of external resources. Replay: prove original UUID absent; never
delete a replacement merely because it now has the same name.

### provision.lpar

```python
async def provision_lpar(hmc: HMCClient, request: ProvisionRequest | None = None, *,
    system_name_or_uuid: str | None = None, request_id: str,
    exclusive_writer_window: bool | None = None, expected_plan_digest: str | None = None,
    continuation: Literal["none", "resume", "boot", "abandon"] = "none"
) -> LogicalResult[ProvisionResult]
```

Guards: a new request requires system and ProvisionRequest; continuation may omit
them and reuses recorded arguments. Existing complete request validation,
resource/stamp/assignment/install
policy, durable request binding and journal partition/effect checks; creation stamps, and
existing-LPAR mutations retain their domain ownership guards. Errors: `LOGICAL`,
`PCIE`, `FileExistsError`, `OSError` where media transfer is requested.
Postcondition: durable effects and typed result distinguish configured,
ready_to_boot, boot_started, completed and needs_attention/failed. A pending job
yields its handle before later dependent effects. Install boot is not OS readiness.
Replay: same owner/request_id and same canonical request; reconcile uncertain
allocation/stamp/mapping/media effects before another write. A missing/failed stamp
cannot license duplicate allocation. Explicit boot continuation retains plan-digest
and exclusive-writer protections. The expected plan digest remains request-bound; the writer-window
acknowledgement must be fresh on each writing attempt and is never inherited.
Under [ADR 0313 Decision 7](../../adr/0313-provision-is-a-journaled-operation.md),
a new request carrying expected_plan_digest first recomputes the existing
presentation-neutral plan on the supplied client, before recording an operation
or writing to the HMC. A differing digest raises
OperationRefused(reason="plan_digest_mismatch"); physical_io requested with that
digest raises existing ValueError because the plan does not cover it. Existing
request records reuse their original binding and argument-conflict checks rather
than treating a later planning snapshot as fresh authority. A preview/new request
with a digest uses the fresh comparison. The facade's trusted in-process caller
has no new MCP permission gate; the internal plan helper reuses domain validation
and does not become a 36th facade capability.

### lpar.power

```python
async def power_lpar(hmc: HMCClient, lpar_name_or_uuid: str | None = None, *,
    system_name_or_uuid: str | None = None, action: PowerAction | None = None,
    mode: PowerMode | None = None, request_id: str,
    continuation: Literal["none", "resume", "abandon"] = "none"
) -> LogicalResult[PowerSubmission]
```

Guards: new request requires target/system/action; recorded argument agreement;
existing journal partition guard and opt-in ownership check, no ownership override. Errors:
`LOGICAL`.
Postcondition: no-op already-in-state or one journalled power submission; pending
job yields, and resume verifies existing job/state before terminal completion.
Host activation is not guest readiness; completed restart proves job success and
activated state, not an observed power cycle. Replay: queued/vanished/uncertain
restart needs attention; never submit another restart to discover the first result.

### lpar.inspect

```python
async def inspect_lpar(hmc: HMCClient, lpar_name_or_uuid: str, *,
    system_name_or_uuid: str, include: tuple[Section, ...] | None = None) -> LparInspection
```

Guards: contained target; existing bounded section names and collection limits.
The trusted facade caller has no MCP delegation gate; existing unavailable-source
reporting remains explicit. Errors: `SELECT`, `REST`, `HMCCLIError` where an
included section needs SSH. Postcondition: composite section observations retain
source status; unavailable sections are not empty facts and snapshots are not
atomic across sources. Replay: read only, except existing local observation logs.

### lpar.prepare_host_handoff

```python
async def prepare_host_handoff(hmc: HMCClient, lpar_name_or_uuid: str, *,
    system_name_or_uuid: str, action: Literal["prepare", "release"],
    hold: bool = False, consumer_label: str | None = None,
    hold_id: str | None = None) -> HandoffResult
```

Guards: contained identity; existing hold grammar, owner and release-token rules.
Use hmc.config.agent_id as owner and existing profile-less connection label plus
captured host binding; no environment/profile lookup, public admit
callback or second owner identity parameter. Errors: `SELECT`, `REST`,
`HMCCLIError`, `OperationRefused` for applicable local state; an inherited
application-installed hold hook can raise HoldRefused during target resolution.
Postcondition: prepare returns the existing observed/declared/unverified document;
requested hold fences the existing cooperating MCP/CLI hook paths within the
same store; it does not fence standalone library mutations under ADR 0193. Release changes local
hold state only, not HMC power or attachments.
No guest, external actor or separate-store fencing is claimed. Replay: same hold
owner/identity rules; do not treat an old hold ID as authority for a replacement LPAR.

### lpar.decommission

```python
async def decommission_lpar(hmc: HMCClient, lpar_name_or_uuid: str | None = None, *,
    system_name_or_uuid: str | None = None, request_id: str,
    dry_run: bool = False, ownership_override: bool | None = None,
    immediate: bool | None = None, storage_cleanup: StorageCleanup | None = None,
    exclusive_writer_window: bool | None = None,
    continuation: Literal["none", "resume", "abandon"] = "none"
) -> LogicalResult[DecommissionResult]
```

Guards: new request has contained target/system; recorded-argument consistency,
existing ownership/journal-partition checks, cleanup ownership ledger and a fresh
exclusive-writer acknowledgement on each delete_owned writing attempt. Dry-run reports the
existing blast radius and performs no HMC
mutation; unsafe/incomplete inventories stop deletion. Errors: `LOGICAL`, `SSH`,
`SRIOV` when such attachments are present.
Postcondition: typed result/journal distinguishes detached mappings, released ports,
owned storage deleted/retained, and LPAR deletion. Partial completion is explicit;
completed LPAR deletion alone does not prove storage cleanup. A power job yields
before subsequent destruction. Replay: same request_id, reconcile each original
UUID/mapping/owned-volume effect; a recreated name is not the original target and
unowned/shared storage is not removed as cleanup.

## Compatibility and test contract

During 0.x, changing the explicit facade export set requires a minor release.
Incompatible supported calls, owned dataclass fields/constructors, enum/literal
alternatives, documented exceptions, ownership guards or postconditions also
require a minor release. Patches contain compatible fixes. Incidental vendor
mapping fields and non-facade domain imports remain outside that promise.
No compatibility alias for a removed/renamed export is added by this design.

#2261 must extend `tests/unit/test_public_api.py` from the current six names to one
explicit exact manifest of the 35 functions and their reachable supported types and
errors. It must pin signatures/defaults, async-callability, frozen typed dataclass
fields/constructors, literal alternatives, exception inheritance and the existing
client lifecycle allowlist. It must prove import isolation from MCP/CLI modules.

Behavioral tests in #2261 must exercise the named contracts, using mocked remote
boundaries rather than mocking orchestration logic:

- One caller event loop/client/session across inventory, create, explicit job wait,
  continuation and cleanup; no nested logon or worker use after return.
- Correct owner, foreign/malformed/unowned stamp, audited override where exposed,
  and both default-off and explicitly enabled primitive/logical power guards.
- Default job-handle return; persisted-ID/link restart polling; validation before
  schedule construction; 404 confirmation versus400/406/5xx/transport/TLS errors;
  soft timeout, zero timeout and cancellation without remote replay.
- Each mutation's stated completion check, uncertain accepted write, partial result,
  stale ETag, replacement identity and repeat-call behavior. Logical duplicate,
  conflicting and resumed request IDs; no duplicate intended/applied effects.
- Non-operating/unreadable inventory, missing values, unsupported SR-IOV capability,
  profile/runtime mismatch, failed stamp, failed upload cleanup, unreleased console,
  and partial/shared-storage decommission refusal.
- Fresh writer-window acknowledgement after restart, omitted/False refusal,
  non-journalled provisioning/decommission previews and rejected preview continuation.
- Netboot discovery success/failure/timeout/cancellation before any PowerOn, followed
  by a real PowerOn handle; ordinary nonforced no-op, forced resubmission and active
  netboot refusal. Strict optical empty-versus-incomplete grouped reads, including
  unknown client/backing identity. Typed ownership/cleanup row absence semantics.
- ConsoleHeldError without takeover; stop_on_cancel=False propagation versus True
  interrupted result with release evidence. Zero-wait boot observation after explicit
  job wait, preserved baseline, widened bounded history and no repeated PowerOn.
- Retained versus pruned terminal request IDs, original versus missing state
  volume, explicit missing-record continuation refusal and complete none-call new
  admission; originating HMC association for persisted handles.
- Successful 200/202 detach acknowledgement with a real handle, absent handle and
  strict verified absence; unproven/malformed readback must not report completion.
- Sharing-mode/pool applied/partial/rejected/unverified outcomes and failed
  independent readback; supported original create UUID through success/partial
  follow-up and unresolved identity. Typed observed/declared handoff field reads.
- Final-state SQLite failure after a remote write, task unregistration in finally,
  subsequent orphan/effect reconciliation; fresh plan-digest mismatch and
  unsupported physical_io refusal before journalling on the supplied client.
- Representative return/guard/error paths for the 35 IDs with all supported Python
  versions' signature rendering checked by CI. Breaking each new behavior test
  must demonstrate a failing observation before the implementation is accepted.

For #2260 itself, the meaningful structural observation is a one-to-one comparison
of the 35 inventory headings with the epic's unique IDs and the capability registry;
missing/extra/duplicate IDs fail it. Offline doc links and ADR numbering validate
references and file identity. Prose policy choices require adversarial and consumer
review, not a test that snapshots their wording. Runtime tests remain unchanged
until #2261, and the current facade must still pass its six-name contract.

## Failure model

1. **Actors and deployments**
   - Bunson's trusted in-process backend using one supplied client and cooperative owner identity.
   - kdive's logical lifecycle direction; MCP/CLI runtime changes are owned elsewhere.
   - Repository maintainers and CI consuming this written contract; operator controls live access.
2. **Invariants and assets at stake**
   - Public compatibility, correct owner/UUID binding, LPAR/storage availability and retained data.
   - One HMC REST session per backend flow; durable job/effect identity across caller restart.
   - No false completion from timeout, missing job, unreadable inventory or partial destruction.
3. **Accepted failure classes**
   - Concurrent external HMC actors can race advisory ownership/ETags/holds; these do not
     provide account isolation or distributed fencing.
   - Hardware can return an uncertain outcome; explicit reconciliation is the promised result,
     not automatic rollback or completion.
   - Opaque firmware payload keys can vary; only declared typed owned fields are promised.
   - Guest installation/readiness is not established by host power/job completion; consumer owns
     guest checks.
4. **Covered elsewhere**
   - Runtime enforcement, adapters and executable behavior proof: #2261.
   - Hardware verification/history, MCP/CLI release presentation, release window:
     #2259/#2262/#2263/#2264.
   - Bunson integration/code and consumer review: Bunson maintainers, independently from
     internal review.
   - Credential secrecy/TLS/network policy and cooperative ownership controls: existing
     configuration/client/domain contracts.

## Threat model

1. **Boundary inventory**
   - Added supported library boundary: trusted Bunson arguments into existing domain operations.
   - Widened compatibility promise: owned result/error/job identities crossing back to consumer
     persistence.
   - Existing boundaries retained: HMC REST/SSH, ISO source URL/file transfer, console, local
     journal/hold store.
2. **Actor model**
   - HMC responses, downloaded media metadata and persisted handles may be malformed or stale.
   - Cooperating callers may supply another owner's identity, wrong UUID or a mispaired handle
     by mistake.
   - The backend caller and its configured HMC credentials are trusted; this is not an anonymous
     network endpoint.
3. **Control per boundary**
   - Existing input/containment/ownership/allowlist/ETag validators precede their protected
     writes; audited overrides remain explicit.
   - Handle grammar/path checks, response-derived identity,404-only absence, typed outcomes and
     journalled intent prevent false retry claims.
   - Existing URL/size/time bounds and sanitized errors apply; credentials and unsafe raw
     hardware evidence are not written into this specification.
4. **Explicitly out of scope**
   - Malicious code holding the same HMC credentials can bypass the cooperative facade; HMC
     account isolation is separate.
   - Cross-store/distributed fencing and guest trust/readiness require consumer/deployment controls.
   - No new server policy, database schema, remote service or Bunson implementation is
     introduced here.
