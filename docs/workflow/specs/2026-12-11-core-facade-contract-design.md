# Core Python facade operations contract

Issue [#2260](https://github.com/randomparity/hmcpctl/issues/2260), epic
[#2258](https://github.com/randomparity/hmcpctl/issues/2258),
[ADR 0458](../../adr/0458-core-facade-operations-contract.md).

## Problem and delivery boundary

Bunson needs an in-process interface for the epic's simple-LPAR lifecycle. The
installed `hmcpctl.api` currently has six connection/configuration/error exports.
This document specifies its next operation contract; it does not claim those
operations are installed today. Runtime exports, adapters, and executable contract
tests belong to [#2261](https://github.com/randomparity/hmcpctl/issues/2261).

The set below has **45 unique operation IDs**; `lpar.power_on` appears once even
though the epic uses it for both installation and ordinary power. Non-core domain
operations remain available on their existing pre-release module paths. The operator
expanded the original 35-ID selection after Bunson's consumer review with
`adapter.add_network`, `storage.create_disk`, `storage.delete_disk`, `media.delete`,
`lpar.list_refcodes`, `vios.list`, `storage.list_volume_groups`, `media.list` and
`network.list_switches`, then added `lpar_profile.save_current` for fresh profiles
after the next consumer review identified missing profile persistence.
[ADR 0454](../../adr/0454-consumer-driven-release-verification.md)
applies its exact-tag hardware evidence requirement to all 45; this document
changes neither the release mechanics nor hardware authorization. Release
verification/history, MCP/CLI policy and release execution belong to #2259,
#2262, #2263 and #2264. This change neither accesses hardware nor changes Bunson.

The operator selected module-level async functions, existing opt-in power
ownership checks, explicit job waiting, frozen typed dataclasses, existing error
classes, proven replay, minor-release compatibility, and caller-driven workflows.
The choices were recorded in the issue's campaign scope annotation. Independent
internal reviews and the actual Bunson consumer feedback address separate concerns;
one does not substitute for the other. The operator ended further Bunson review
after the recorded corrections and directed delivery. No new consumer acceptance
is claimed by that direction.

Bunson's supported integration is primitive-first: Bunson keeps workflow intent,
resource ownership, job handles and reconciliation state in its own Postgres store.
The five logical capabilities remain supported for other consumers; the three
journalled workflows require hmcpctl's separate durable SQLite store. Using them
is optional, not a prerequisite for Bunson's primitive operations.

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
    "verify_ssl": True,
    "ca_bundle": hmc_ca_bundle,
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
Facade calls on one client are sequential in this contract. Concurrent calls on
that client, including concurrent reads, are not a supported scheduling guarantee.
The caller's per-backend flow semaphore must account separately for SSH/console
activity: a domain step can open several SSH connections, one per command, rather
than one SSH login per facade call. Guarded mutations can perform SSH ownership
reads; PCIe inventory/mutation, description reads/writes, CLI create fallback,
console and reference-code collection also use SSH. The owning operation retains
its configured SSH timeout. Known-host verification currently uses the process
user's `~/.ssh/known_hosts`; HMCConfig has no per-config known-hosts path. A shared
container can provision that file for its HMC hosts without disabling verification.

An expired REST session surfaces the existing HMCError with status_code=401;
facade calls neither re-logon nor replay the mutation. That response does not
erase prior effects in a multi-step call. Reopen a client and reconcile known
identities. HMCError.status_code distinguishes the HTTP response; a transport
failure need not carry an HTTP status and does not prove rejection.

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
LparPcieWorkflowResult.lpar, StorageMutationResult.raw/resource, AdapterResult.resource
and JobOutcome.job.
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
    system_uuid: str | None = None
    default_profile: PartitionProfileIdentity | None = None
    profile_source: Literal["ok", "unavailable", "not_applicable"] = "not_applicable"

@dataclass(frozen=True)
class PartitionProfileIdentity:
    uuid: str
    name: str
    lpar_uuid: str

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
    caller_token: str | None = None
    system_uuid: str | None = None

@dataclass(frozen=True)
class OwnershipListing:
    entries: tuple[OwnershipEntry, ...]
    unreadable_systems: tuple[UnreadableSystem, ...]

@dataclass(frozen=True)
class VirtualDiskIdentity:
    name: str
    unique_device_id: str | None
    capacity_mib: float | None

@dataclass(frozen=True)
class VolumeGroup:
    uuid: str
    name: str
    capacity_gib: float | None
    free_space_gib: float | None
    free_space_diagnostic: str | None
    disks: tuple[VirtualDiskIdentity, ...] | None = None

@dataclass(frozen=True)
class OpticalMedia:
    name: str
    size_mib: float | None

@dataclass(frozen=True)
class VirtualSwitch:
    uuid: str
    switch_id: int
    name: str | None
    mode: str | None

@dataclass(frozen=True)
class NetworkAdapterIdentity:
    uuid: str | None
    mac: str | None
    port_vlan_id: int | None
    slot_number: int | None
    virtual_switch_id: int | None

@dataclass(frozen=True)
class NetworkCreationVerification:
    status: Literal["verified", "mismatched", "unavailable"]
    checked_fields: tuple[str, ...]
    mismatched_fields: tuple[str, ...]
    unavailable_fields: tuple[str, ...]

@dataclass(frozen=True)
class AdapterResult:
    lpar_uuid: str
    resource: Mapping[str, object] | None
    change_location: ChangeLocation
    creation_verification: NetworkCreationVerification | None = None
    adapter: NetworkAdapterIdentity | None = None

@dataclass(frozen=True)
class RefcodeSource:
    notation: str
    applicability: str
    url: str
    pdf_pages: tuple[int, ...]

@dataclass(frozen=True)
class RefcodeObservation:
    lpar_name: str
    time_stamp: str
    refcode: str
    definition: str | None
    definition_source: RefcodeSource | None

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
    default_profile: PartitionProfileIdentity | None = None
    profile_source: Literal["ok", "unavailable", "not_applicable"] = "not_applicable"

@dataclass(frozen=True)
class ProfileSaveResult:
    system_uuid: str
    lpar_uuid: str
    profile_name: str
    profile: PartitionProfileIdentity | None
    job: JobHandle | None
    execution: Literal["submitted", "completed", "rejected", "unknown"]
    verification: Literal["verified", "mismatched", "unavailable", "not_checked"]
    checked_fields: tuple[str, ...]
    mismatched_fields: tuple[str, ...]
    unavailable_fields: tuple[str, ...]
    return_code: str | None = None
    diagnostics: tuple[str, ...] = ()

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
    next_action: Literal["complete", "poll_jobs", "observe_boot", "boot", "operator"]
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

Preview results use next_action="complete": the preview is complete, not the
hardware workflow. Non-preview next_action is the decision channel specified
below; no warning text or diagnostic map is a machine-readable continuation rule.

Existing input/result types are promoted with their current declared fields,
constructor defaults and literal alternatives, including their transitive
package-owned field types, except the explicitly declared facade normalizations
for scalar/mapping results and curated nested rows in this section. The authoritative source
inventory is the base commit
`99fe229a34aee7bfea6bcdb9ff151e4664582c0d` (runtime source unchanged from the
previous reviewed base):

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
- `ClientNetworkAdapterSpec`, creation validation: `documents/adapters.py`;
  `AdapterResult`, creation-verification projection: `operations/virtualization/adapters.py`.
- `VolumeGroup`, disk identity extraction: `operations/storage/resources.py`,
  `documents/storage.py`; `OpticalMedia`: `operations/storage/optical.py`.
- `VirtualSwitch` projection: `operations/virtualization/network.py` and the
  VirtualSwitch resource's UUID, SwitchID, SwitchName and SwitchMode.
- `RefcodeObservation`, `RefcodeSource`: `ssh/refcodes.py`, `progress_codes.py`.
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
Its added caller_token uses the existing unique-token parser, not a second stamp
grammar. A missing/ambiguous caller segment yields None. system_uuid is retained
from each scoped feed before flattening fleet results; do not guess it from a
partition name. ResourceSnapshot similarly preserves known parent system identity.
For lpar.get, default_profile is an independently verified contained profile
UUID/name/LPAR relationship, using the existing profile-resolution domain reads.
profile_source="ok" requires that relationship, "unavailable" means it could not
be established, and "not_applicable" is for system/VIOS listing snapshots that
did not collect a profile. No caller extracts profile identity from raw.
The create result also adds default_profile: PartitionProfileIdentity | None = None
and profile_source: Literal["ok", "unavailable", "not_applicable"] = "not_applicable". Collect it only after the
original created UUID is known; failure leaves it unavailable, never a fabricated
default_profile UUID. Classic CLI creation uses the name default_profile; the
journalled provision creates hmcpctl_<first 12 operation-id characters>. A name
alone is not a netboot profile UUID, and controller-mode creation need not expose
a classic named profile. Re-read lpar.get before profile-sensitive mutation.

AdapterResult.resource remains opaque; adapter exposes only independently
observed identity fields. Missing/ambiguous observations stay None, and
creation_verification describes only its checked fields, not arbitrary selected
profile persistence. A returned MAC identifies an adapter, not a guest address.
VolumeGroup.disks is a complete typed disk collection only when its source
VirtualDisks collection and identities can be validated; () is verified empty,
None is unavailable/uncollected and cannot prove absence. Duplicate names or
malformed identities raise HMCError rather than dropping rows. Capacity uses the
existing GiB-to-MiB conversion; missing capacity/device identity stays None.
No separate disk-list operation or generic vendor-key API is added.
VirtualSwitch requires unambiguous UUID/numeric SwitchID; missing name/mode stays
None. RefcodeSource preserves the existing offline definition provenance. Raw
reference codes and those informational definitions never prove guest readiness.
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
with the known target and reconciliation guidance; it does not invent a handle.
The named exception is fresh-profile save: its controlled uncertain submission
returns ProfileSaveResult(execution="unknown", job=None), preserving the existing
profile outcome channel; no handle is invented and only read-only reconciliation
is permitted. This includes an acknowledged 202 with malformed/missing job identity.
For other operations, an HTTP 202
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
The owned classification table is the current jobs/core.py vocabulary:
`COMPLETED` and `COMPLETED_OK` are terminal success; `CANCELED_BEFORE_START`,
`CANCELED_WHILE_RUNNING`, `COMPLETED_WITH_ERROR`, `COMPLETED_WITH_WARNINGS`,
`FAILED_BEFORE_COMPLETION`, `FAILED_BEFORE_COMPLETION_RETRY` and `FAILED_TO_START`
are terminal non-success. NOT_STARTED and RUNNING are nonterminal. Any other
string or None is unknown, not success or a newly inferred terminal state. The
raw status remains str | None to retain unknown firmware vocabulary; consumers
use this table after checking found/timed_out rather than treating an unfamiliar
string as success. A job's success is separate from operation readback completion.
Zero timeout performs one read. A disappearance after an observed live job owes the
existing confirming read, so the schedule deadline is a soft bound; network-request
time is separately bounded by the client's HTTP configuration. Cancelling a wait
performs no job cancellation and does not close the supplied client.

The five logical capabilities below include two reads/handoff operations and three
journalled workflows. The journalled workflows (`provision_lpar`, `power_lpar`,
`decommission_lpar`) run on the supplied client in the calling coroutine. They
retain existing request-ID validation, owner/request binding, canonical-argument
conflict checks, effect intent-before-write and journal partition guards. Retain a
live effect classifier only where its predicate satisfies this specification.
For possibly submitted create/add/map/upload effects, absence alone cannot exclude
delayed application: facade reconciliation must keep the effect uncertain and
forbid another submission. #2261 adapts those predicates without changing the
existing MCP behavior or journal schema. They return a `LogicalResult` when terminal,
paused for attention,
ready for explicit boot, or awaiting an HMC job. Returning stops local execution;
no facade background worker remains. A nonterminal record does not imply an active
worker. The adapter records the pending phase; a yielded job uses `state="paused"`,
`outcome="needs_attention"`, existing
resume/abandon next actions and a curated waiting-for-job reason. It does not add
a public state or claim a process is still running. Pending handles are persisted
in the existing effect identity payload and reconstructed after caller restart.

LogicalResult.next_action is normative, typed contract data independent of warning
text. It distinguishes these cases without adding another operation ID:

| next_action | Meaning and caller action |
|---|---|
| complete | Terminal attempt or completed preview. Inspect state/outcome and typed result: failed/abandoned is not successful hardware completion. |
| poll_jobs | Only identified pending jobs prevent progress; wait explicitly, then resume. An unrelated uncertain effect cannot be hidden by this value. |
| observe_boot | PowerOn has been reconciled, no HMC job remains to wait, and a later bounded refcode observation may establish boot_started. Explicit resume observes against the original baseline. |
| boot | ready_to_boot; only an explicit boot continuation authorizes boot. |
| operator | Real ambiguity, failed/missing evidence, conflicting effects or another attention case prevents automatic progression. Stop automatic writes and reconcile. |

pending_jobs lists outstanding or uncertain known handles; it is not by itself
retry authority. poll_jobs requires nonempty pending_jobs, but operator may also
carry known handles for investigation. complete/observe_boot/boot have no pending
jobs. If one known pending job is still nonterminal on resume, return poll_jobs
with the same identity and no dependent HMC write. Local wait timeout does the
same. found=False/disappearance is not terminal success: resume classifies the
original effect using its exact target/postcondition. If that proves application,
continue without resubmission; if not, return operator, retaining the known handle
as diagnostic identity. A terminal non-success or uncertain partial effect also
requires its domain reconciliation before a later write. The adapter may not
clear a pending handle merely to manufacture progress. These classifications are
persisted/reconstructed by #2261; they do not require parsing a curated reason.

A lookup snapshot can be running with no pending handle, terminal outcome or boot
phase. It returns next_action="operator", the unchanged running record and empty
pending_jobs; this does not assert that the executor has failed. Lookup cannot
distinguish a healthy coroutine from a stale running row without forbidden
execution/orphan recovery. A caller may repeat lookup within its finite budget;
it may not convert that snapshot into a writing resume or a new start. Execution-
authorized admission owns liveness/orphan reconciliation under the existing rules.

Each journalled function additionally accepts continuation="lookup" with only
request_id and the supplied client's owner/origin configuration. This is an
explicit read-only mode: no request admission, resume, orphan recovery, HMC
request/write, journal initialization, schema migration, execution-lock acquisition
or writer-window acknowledgement. It reconstructs the current LogicalResult in
one read snapshot. Lookup rejects nondefault mutation selectors/options rather than treating
them as authority to start work. A caller may construct the supplied client to
identify its configured origin without logging it on solely for this local read.
Read-only code must not reuse an existing helper path that upgrades the store.

Validate request_id first. An absent state directory/database, or surviving
sentinel without database, raises existing OperationRefused(reason="store_lost")
for lookup; it does not initialize an empty history. An unreadable or migration-
requiring store refuses with the existing store_unreadable/store_corrupt reason
as applicable. A valid store with no matching retained owner/request row raises
not_found, including a pruned row. A matching owner/request on another connection
or HMC raises connection_mismatch; a different workflow raises request_conflict.
Never expose another owner's record. A wholly replaced valid store cannot in
general be detected from its path: persist and compare the returned operation_id
as well as the request/origin, and treat missing/mismatched evidence as a stop.
Neither lookup refusal nor lookup success authorizes a fresh start or resume.
Restored stale records still owe existing live effect reconciliation on a later
explicit continuation. Lookup is not an indefinite retained-history guarantee.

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
`exclusive_writer_window=True` on each non-preview, non-abandon, non-lookup call, including
resume/boot and repeat reads using continuation="none", preserving its existing
admission guard. Decommission with `storage_cleanup="delete_owned"` requires it
again on each non-preview, non-abandon, non-lookup call, including resume. Omission or false refuses before
writing.
Lookup, preview and abandon need no writer-window acknowledgement. A recorded prior True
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
The lock is exclusive per resolved state directory and held by the process until
shutdown/release, not merely for one call. A CLI process or second replica cannot
execute against that same directory while the holder remains. The database and
matching sentinel need coordinated backup/restore; losing both cannot be detected
by their old pathname alone. Terminal-operation retention does not delete the
separate cleanup ledger: ledger rows deliberately have no cascading operation
foreign key and remain until their explicit cleanup/reclamation. A pruned request
record can therefore lose status/install declaration while retaining disk ownership.
The store location's environment/default selection is separate from HMCConfig's
environment-isolated construction; this contract adds no per-client state-directory
parameter or alternative persistence backend. Bunson primitives need neither.

The provision writer window covers this partition's profiles and default-profile
setting until the logical attempt ends, including its paused continuation interval;
re-establish that coordination before a writing continuation. It does not assert
exclusive use of the HMC. Delete-owned's window covers competing writes to the
affected VIOSes during the cleanup operation, because whole-volume-group If-Match
enforcement has not been established. A false acknowledgement can lose another
writer's storage/profile changes; the Boolean and local journal are not distributed
locks and cannot make an uncoordinated shared VIOS safe.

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
- `HOLD`: existing `HoldRefused` only when the application-installed stock hold
  hook refuses partition resolution or a marked system write. Existing read/exempt
  contexts remain exempt; the standalone facade installs no hook.
- `SELECT`: `ValueError`, `ResourceNotFoundError` (`HMCValidationError`), plus
  conditional `HOLD` for a resolver path that invokes that hook.
- `OWN`: `PermissionError`, `HMCCLIError`, plus `SELECT`.
- `SSH`: `HMCCLIError`, plus `REST` when resolving through REST.
- `CHANGE`: `LparUpdateError` (single-submission edit failure), plus `REST`.
- `SRIOV`: `SriovLogicalPortCapabilityError`, `SriovLogicalPortPartialError`,
  plus `OWN`, `REST`.
- `PCIE`: `PcieAssignmentUnavailableError`, `PcieAssignmentPartialError`, plus `SRIOV`.
- `LOGICAL`: `OperationRefused`, `OperationFailed`, `HMCValidationError`,
  `HMCOperationError`, plus `OWN`, `REST`.

`HMCCLIError`, `LparUpdateError`, `HMCOperationError` and
`HMCTLSFingerprintError` are `HMCError` subclasses. `OperationFailed` subclasses
`HMCOperationError`; SR-IOV/PCIe partial errors subclass `HMCOperationError`, and
capability/unavailable errors subclass `HMCValidationError`. `HoldRefused` retains
its existing separate class and reason field, rather than being silently wrapped.
`ValueError` covers local selector/input refusal; `PermissionError` is ownership
refusal. Journal filesystem/SQLite access failures use the existing store translation,
including OperationRefused(reason="store_unreadable") for OSError (therefore also
filesystem PermissionError); corrupt-store reasons remain distinct. Unexpected
failures outside that boundary propagate. ISO temporary-file OSError remains a
local-file error. Do not classify local versus remote failure by the OSError base
class alone. Existing exception fields, sanitized remote details and exception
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

Exception class alone is not an effect classifier. The following decision table
preserves the existing hierarchy instead of adding a facade error wrapper:

| Observation | Effect conclusion |
|---|---|
| Proven validation/ownership/hold refusal before this operation's first submission | No remote write by this invocation. Prior invocations still require reconciliation. |
| SriovLogicalPortPartialError.result | Typed selector and effective/profile before/after observations; use their actual completeness, not the exception name, to assess applied fields. |
| PcieAssignmentPartialError, generic HMCError/HMCCLIError, post-write ValueError, transport error, cancellation | Effect state unknown unless separately proven; no class-wide no-write guarantee. |
| Known create UUID returned in a partial result | Allocation identity is known; workflow_completed/stamp/step observations determine remaining work. |
| Exception after create, including required stamp failure | Existing errors need not expose a typed UUID. Text/notes are diagnostics, not identity APIs; use supported correlation or stop. |
| OperationRefused for a local store fault after earlier effects | This local admission/update failed; it does not undo or negate prior HMC writes. |

Known SR-IOV partial fields retain the current selector, changed, effective_before,
effective_after, profile_before and profile_after fields. Dedicated PCIe partial
errors do not acquire an invented result attribute. The facade does not promise
that every error after allocation carries an identity the HMC never supplied.
Required-stamp failure keeps its existing raised-error behavior; best-effort result
paths retain the known original UUID. Callers needing automatic recovery must
persist/observe sufficient identity before proceeding; otherwise operator is the
supported outcome. The #2261 tests must exercise these distinctions, including a
follow-up failure after allocation, without parsing error messages for retry authority.

## Bounded mutation reconciliation

Before submitting, the caller durably records origin, exact known target and desired
postcondition. For new objects it records a job-unique scoped name/caller token
and its namespace/ownership assumptions. After return it atomically records real
resource and job identities in its own store. This reduces but does not close the
remote-acceptance/local-persistence gap. The primitives provide no idempotency key
and no job-list-by-target search. A local timeout never bounds an HMC queue.

The caller configures finite positive HTTP/SSH timeouts and a finite observation
budget. After a lost response, perform at most that budget using
the original identity and the reads below. Each read retains its configured request
timeout. Classify as postcondition observed, proven not applied, or stop for operator
reconciliation. A read timeout, incomplete collection, missing identity, unknown
job status or exhausted budget goes to operator. Proven not applied requires
positive pre-submission refusal evidence or an operation-specific definitive
negative; an absent row alone cannot rule out a delayed create/add submission.
No observer automatically replays the mutation, and observation does not prove
which actor caused the current state. Preserve a disappeared handle for evidence.

| Mutation | Supported observation after lost return; otherwise stop |
|---|---|
| lpar.create | Scoped complete ownership listing with exactly one job-unique name and parsed matching owner/caller token can identify an adoptable UUID only under the caller's trusted namespace and no-name-reuse assumptions. Missing/failed stamp, several matches or no match is unknown, never permission to recreate. |
| lpar.set_description | Read the exact contained UUID's description and compare the complete intended stamp/text. Cached REST inventory is not an atomic substitute for the fresh SSH read. |
| lpar.dlpar_proc / lpar.dlpar_mem | inspect_lpar's typed current/desired processor/memory observations cover only their named fields. Missing sharing/pool or other requested evidence remains unknown; do not inspect opaque vendor keys to manufacture proof. |
| lpar.power_on | Ordinary nonforced activation's activated state satisfies its desired-state predicate; inactive cannot exclude queued PowerOn. Forced activation/netboot need original job and their own postconditions; activation is not install readiness. |
| lpar.power_off | Ordinary shutdown's observed not-activated state satisfies its desired-state predicate. Active/unknown does not prove rejection. Restart/dump require original job/event evidence; steady power state cannot prove a cycle/dump. |
| sriov.assign_logical_port / sriov.unassign_logical_port | Compare exact adapter/physical/logical-port identities and effective/profile observations. One plane alone cannot prove both. |
| adapter.add_network | Exact observed adapter UUID or uniquely correlated requested MAC/slot/VLAN/switch, using complete supported observations. Insufficient typed fields or absent adapter after unknown submission means operator, not another add. |
| storage.map / media.mount | Exact client/backing resource and original mapping identity from complete inspect/mapping reads. A missing mapping cannot exclude queued creation. Even with job=None, readback is required. |
| media.unmount / storage.detach_mapping | Strict complete absence of the original exact mapping; errors or omitted collection are not absence. Do not reuse that identity/name while earlier asynchronous effects remain unresolved. |
| media.upload_iso | Complete media.list proves scoped visibility only. Local digest plus a visible name does not prove remote digest equality, ownership or completion. Without independent sufficient proof, stop for operator reconciliation; the operation row specifies why process exit and delete/absence do not authorize reupload. |
| boot_order.set | read_lpar_boot_order matches the normalized requested pending order. This does not prove a subsequent boot used it. |
| storage.create_disk | Complete VolumeGroup.disks contains one original scoped name/device identity of the requested size under coordinated writers. Missing/unavailable row after unknown submission does not license another create. |
| storage.delete_disk / media.delete | Complete exact scoped absence, after reference checks and proof of caller ownership; possible replacement name or pending conflicting work means operator. |
| lpar.delete | Exact original UUID absence as described below. A replacement name is irrelevant; incomplete/failed reads do not prove deletion. |
| lpar_profile.save_current | Call phase="verify" on the original HMC/system/LPAR and fresh intended name, with the original job handle when known, under the maintained exclusive writer window. This performs only reads. Require the contained profile UUID and complete relevant configuration/resource comparison. Missing profile, unavailable job or incomplete evidence is unknown, never permission to submit the save again. |
| lpar.capture_console | This is observation with an exclusive console resource: inspect the typed release result when returned. Lost return does not prove release; ConsoleHeldError never authorizes takeover. |
| provision.lpar / lpar.power / lpar.decommission | lookup in the original store, then explicit permitted continuation with live effect reconciliation. Missing store/record or mismatched operation identity stops; never substitute complete none-call admission. |
| lpar.prepare_host_handoff | After uncertain placement/release, observe with prepare(hold=False, no consumer_label) on the original store, HMC, system, UUID and agent. Use the top-level hold identity and generation evidence below; never retry release as a status probe. |

The deletion predicate is only HMCError(status_code=404) from get_lpar on the
original HMC with the original exact UUID and no system scope. A successful None
is inconclusive: the current parser maps bodyless 200/204 and no parsed entries
to None without preserving feed completeness/paging metadata. Scoped non-membership
ValueError, get_lpar_state(None) and other HTTP/transport/TLS failures also do not
prove absence. Preserve those existing return/error behaviors; no new absence
type or runtime behavior is specified here. Never substitute a same-name lookup.
This proves current absence, not cancellation of an earlier queued job or an
atomic cross-source snapshot; unresolved pending work still requires reconciliation.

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
non-operating systems may be sparse. An empty detail reply for an operating system
raises `HMCError`. This is a snapshot, not a capacity reservation.
Replay: read only; another call can observe later state.

### system.get

```python
async def get_system(hmc: HMCClient, system_name_or_uuid: str) -> ResourceSnapshot | None
```

Guards: exact selector resolution. Errors: `SELECT`, `REST`.
Postcondition: one observed system, or `None` when no system matches; remote errors and
an empty detail reply for an operating system do not become `None` or a sparse entry.
Replay: read only.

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
`SELECT`, `REST`. Postcondition: current entry or None under existing empty/no-entry
behavior; an HTTP404 still raises HMCError(status_code=404). Use only the canonical
deletion predicate above; successful None is inconclusive. Replay: read only.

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
Postcondition: synchronous acknowledgement (not completion) or asynchronous job identity,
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

With activation=None, or an activation without partition_profile_uuid, the request
omits LogicalPartitionProfile; hmcpctl does not look up/select the default profile.
The ordinary PowerOn path uses the current configuration, as captured in ADR0314
and ADR0331. This supports the existing current-configuration ISO path; it does
not promise that a supplied saved profile contains later Ethernet, vSCSI or
optical changes, nor that those changes persist through future profile activation.
The create paths do not guarantee CurrentProfileSync=On. For profile-dependent
netboot, save and verify the assembled configuration as specified below.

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

After caller death or a lost PUT response, automatic list/delete/absence/reupload
is unsupported. HMC can continue importing bytes already accepted into its web
File; the File can remain unreleased when process death bypasses finally. Releasing
File is not proven to cancel an import. The client visibility poll is bounded,
but neither it nor an absent repository row establishes import quiescence. No
supported HMC/VIOS import-lifetime bound says how long to wait; expiry of a caller
budget therefore ends at operator reconciliation. A late image can reappear
after a deletion/absence check. A new name avoids that collision but does not
prove cleanup of the old secret-bearing image. Local digest plus visible name
still does not establish remote digest equality or completion/ownership.

### media.mount

```python
async def mount_optical_media(hmc: HMCClient, vios_name_or_uuid: str,
    lpar_name_or_uuid: str, *, system_name_or_uuid: str | None = None,
    media_name: str, target_device: str | None = None,
    ownership_override: bool = False) -> StorageMutationResult
```

Guards: `OWN`; exact contained VIOS/client/media selection. Errors: `OWN`, `REST`,
`HMCOperationError` if an accepted asynchronous response lacks a handle.
Postcondition: synchronous acknowledgement (not completion) or asynchronous job identity
with StorageMutationResult fields above. No result.warnings accessor or completed
readback is promised. After explicitly waiting if needed, consumer confirms
client/media/device through strict list_optical_mappings, including when job=None. Replay: first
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
    continuation: Literal["none", "lookup", "resume", "boot", "abandon"] = "none"
) -> LogicalResult[ProvisionResult]
```

Guards: lookup uses only request_id/origin under the read-only rules above.
A new request requires system and ProvisionRequest; writing continuation may omit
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
and does not become a separate facade capability.

### lpar.power

```python
async def power_lpar(hmc: HMCClient, lpar_name_or_uuid: str | None = None, *,
    system_name_or_uuid: str | None = None, action: PowerAction | None = None,
    mode: PowerMode | None = None, request_id: str,
    continuation: Literal["none", "lookup", "resume", "abandon"] = "none"
) -> LogicalResult[PowerSubmission]
```

Guards: lookup uses only request_id/origin under the read-only rules above.
New request requires target/system/action; recorded argument agreement;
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
After lost placement, a current hold can be adopted only with the expected agent,
unique per-handoff consumer_label and original target/store provenance; persist
result.hold.hold_id after confirming result.hold exists, belongs to the caller and
has a usable ID. Reused labels or untrusted/missing store evidence
require operator reconciliation. After lost release, a trustworthy observation
of no current hold proves the local desired absence; a different hold is a new
generation and is not the old release target. A current matching original hold
does not license a blind retry: coordinate this agent's handoff generations before
any further release and compare the observed ID/label/owner. If that coordination
or original identity cannot be established, stop. Existing ADR0193 permits release
by the placing agent independently of the presented token: release H1, lose its
response, then place H2 under that agent; retrying release with H1 can remove H2.
The facade adds no token-bound compare-and-delete guarantee to that policy.

### lpar.decommission

```python
async def decommission_lpar(hmc: HMCClient, lpar_name_or_uuid: str | None = None, *,
    system_name_or_uuid: str | None = None, request_id: str,
    dry_run: bool = False, ownership_override: bool | None = None,
    immediate: bool | None = None, storage_cleanup: StorageCleanup | None = None,
    exclusive_writer_window: bool | None = None,
    continuation: Literal["none", "lookup", "resume", "abandon"] = "none"
) -> LogicalResult[DecommissionResult]
```

Guards: lookup uses only request_id/origin under the read-only rules above.
New request has contained target/system; recorded-argument consistency,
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

### vios.list

```python
async def list_vios(hmc: HMCClient, system_name_or_uuid: str | None = None,
                    state: PartitionState | None = None) -> ResourceListing
```

Guards: exact system scope and admitted state filter. Errors: `SELECT`, `REST`.
Postcondition: typed VIOS snapshots preserve UUID/name/state/system identity;
fleet omissions remain in unreadable_systems. A partial fleet is not an empty
fleet. Replay: read only; use a scoped complete listing for target selection.

### storage.list_volume_groups

```python
async def list_volume_groups(hmc: HMCClient, vios_name_or_uuid: str, *,
    system_name_or_uuid: str | None = None) -> tuple[VolumeGroup, ...]
```

Guards: contained VIOS and complete group identities; existing capacity conversion.
Errors: `SELECT`, `REST`, ValueError for invalid selectors/numeric data.
Postcondition: scoped UUID/name/capacity/free-space rows. The typed disks
projection distinguishes complete empty inventory from unavailable collection;
None cannot prove a disk absent. Replay: read only, not an allocation reservation.

### network.list_switches

```python
async def list_virtual_switches(hmc: HMCClient,
    system_name_or_uuid: str) -> tuple[VirtualSwitch, ...]
```

Guards: contained system; validated unique UUID/SwitchID identities. Errors:
`SELECT`, `REST`, HMCError for incomplete/ambiguous switch identity.
Postcondition: typed numeric switch_id suitable for ClientNetworkAdapterSpec;
mode/name are observations, not VLAN reachability proof. Replay: read only.

### adapter.add_network

```python
async def add_network_adapter(hmc: HMCClient, lpar_name_or_uuid: str,
    spec: ClientNetworkAdapterSpec, *, system_name_or_uuid: str | None = None,
    ownership_override: bool = False) -> AdapterResult
```

Guards: `OWN`; contained LPAR, existing PVID (1..4094), slot/MAC/vSwitch and
extended creation-field validation. Errors: `OWN`, `REST`; existing capability
and RMC/configuration refusals retain HMCError details. Postcondition: one
acknowledged add, observed adapter identity and current/profile change location;
creation_verification covers exactly its checked extended fields. Unavailable or
mismatched readback is not verified installation or saved-profile persistence.
Replay: correlate the original UUID or unique requested MAC/slot/VLAN/switch with
complete independent inventory. Without sufficient typed proof, stop for operator
reconciliation. Do not submit another add to discover whether the first succeeded.

### storage.create_disk

```python
async def create_virtual_disk(hmc: HMCClient, vios_name_or_uuid: str, vg_uuid: str,
    name: str, capacity_mib: int, *, system_name_or_uuid: str | None = None
) -> StorageMutationResult
```

Guards: contained VIOS/group, existing disk-name validation and capacity_mib a
positive multiple of 1024 MiB,
unique disk name and required ETag for the whole-group edit. The caller serializes
all writers to that volume group for the edit/readback window: observed firmware
can ignore If-Match. No LPAR ownership stamp protects an unattached disk. Errors:
`SELECT`, `REST`, HMCOperationError for known asynchronous work without identity.
Postcondition: accepted group mutation/job handle; completion requires a fresh
complete typed disk collection with one matching scoped disk and requested size.
Replay: persist the chosen VIOS/group/name and observed device identity in caller
state; a duplicate name, unavailable identity or absent row after a lost response
is a stop, not evidence that another allocation is safe.

### storage.delete_disk

```python
async def delete_virtual_disk(hmc: HMCClient, vios_name_or_uuid: str, vg_uuid: str,
    disk_name: str, *, system_name_or_uuid: str | None = None) -> StorageMutationResult
```

Guards: exact contained VIOS/group/disk; before submission require a complete,
correctly scoped grouped VIOS mapping inventory and classify every potentially
relevant backing reference. Missing group/collection, indeterminate backing or a
reference to this disk refuses before any group edit. The current permissive
reference reader alone is insufficient; #2261 must strengthen its facade path.
Require unique matching disk and ETag. Caller must prove its ownership from its
durable creation record and serialize all writers to the same volume group;
If-Match alone is not fencing. Errors: `SELECT`, `REST`, HMCOperationError for
unidentified asynchronous work or unproven completion. Postcondition: accepted
removal/job, or exact scoped absence from complete fresh disk inventory. A no-job
result must carry that strict proof before reporting completion; otherwise refuse
for reconciliation. Replay: never delete a replacement name or infer ownership
from an LPAR stamp. Missing/unreadable inventory is not absence.

### media.list

```python
async def list_optical_media(hmc: HMCClient, vios_name_or_uuid: str, vg_uuid: str, *,
    system_name_or_uuid: str | None = None) -> tuple[OpticalMedia, ...]
```

Guards: exact contained VIOS/repository group and valid media identities/size.
Errors: `SELECT`, `REST`, ValueError for invalid group/size. Postcondition: complete
scoped media names and nullable MiB sizes; missing/malformed/paged collection
raises instead of becoming empty. Replay: read only. A same-named image is not
proof of digest equality, creation ownership or absence of references.

### media.delete

```python
async def delete_optical_media(hmc: HMCClient, vios_name_or_uuid: str, vg_uuid: str,
    media_name: str, *, system_name_or_uuid: str | None = None) -> StorageMutationResult
```

Guards: contained repository; complete current optical mapping inventory must
prove no client references the exact medium. Caller proves ownership from its
durable upload record and coordinates competing repository writers; the LPAR
stamp is not a media ownership guard. Errors: `SELECT`, `REST`, HMCOperationError
for unproven completion. Postcondition: accepted deletion/job or exact absence
from complete media.list; no-job completion requires that strict proof. Unmounting
alone does not delete the secret-bearing ISO. Replay: compare the original scoped
identity and ownership record; stop on possible name reuse or incomplete evidence.

### lpar.list_refcodes

```python
async def list_lpar_refcodes(hmc: HMCClient, lpar_name_or_uuid: str, count: int = 1, *,
    system_name_or_uuid: str) -> tuple[RefcodeObservation, ...]
```

Guards: contained LPAR/system, existing SSH selector validation, integer count
1..100 (bool is rejected). Errors: `SELECT`, `SSH`, TypeError for non-integer count.
Postcondition: newest-first raw code/timestamp/name observations and nullable
offline definitions/provenance. Existing partition with no codes returns ();
missing partition/failed SSH is not empty. Replay: read only, no console session
or readiness guarantee. Boot evidence must be compared with a retained baseline.

### lpar_profile.save_current

```python
async def save_current_partition_profile(hmc: HMCClient, lpar_name_or_uuid: str,
    name: str, *, system_name_or_uuid: str,
    exclusive_writer_window: bool = False,
    phase: Literal["submit", "verify"] = "submit",
    job: JobHandle | None = None) -> ProfileSaveResult
```

Guards: LogicalPartition only, proven HMC >=10.3.1060, contained system/LPAR,
existing `OWN` authorization, validated nonblank profile name and explicit
exclusive_writer_window=True. The caller establishes ownership of this fresh
profile in its own intent record before submission and coordinates all partition,
profile and system-profile writers from assembly through verification/activation.
The acknowledgement is not a lock or distributed fence. Submit refuses an existing
name, rechecks absence and target/authorization immediately before SaveCurrentConfig,
and never sends force. No overwrite argument, default-profile change, automatic
CurrentProfileSync setting or VIOS-profile mode is exposed. Passing job to submit
is refused. Errors: `OWN`, `REST`, TypeError for malformed arguments; PermissionError
also covers a missing writer acknowledgement. Controlled post-submission failures
return execution="unknown" with any known handle and diagnostics (the named shared
job-rule exception). A TLS identity failure stops further requests and reports
unknown with the existing sanitized TLS diagnostic; it never licenses continued
verification. Cancellation propagates; defects and failures outside the controlled
boundary propagate and never imply non-application.

Postcondition: submit returns execution="submitted", verification="not_checked"
and the actual SaveCurrentConfig job handle, without polling it. An acknowledgement
without a usable handle is unknown, never completed. The current helper internally
waits; #2261 must split its safe fresh-name/version/containment/submission mechanisms
from that wait instead of re-exporting the helper unchanged. The caller persists
origin HMC, exact system/LPAR UUID, name and job, then explicitly calls job.wait
only when a usable handle is known. Without one, use read-only reconciliation only.

phase="verify" performs only bounded reads: it never saves, initializes state,
overwrites a profile, changes defaults/sync or waits for job completion. It validates
the original target and supplied job origin/resource. The supplied handle must be
the one persisted from this exact SaveCurrentConfig submission for this same
HMC/system/LPAR/fresh name, not an arbitrary successful job on the same host.
Any provider-exposed operation, request parameter, target or identity mismatch
fails closed. JobHandle stays unchanged; caller-persisted submission provenance
is required where the provider does not expose those bindings. Verification reads
strict job CLI output
(COMPLETED_OK, returnCode="0", no detailedStatus/ErrorData failure), and independently
resolves exactly one contained profile of the intended name to its UUID. A still
running job returns submitted/not_checked; a missing/disappeared job or unavailable
strict output returns unknown/unavailable. A failed terminal job is rejected only
when strict evidence proves rejection; otherwise unknown. No such result permits
a new save. Without a known handle, reads may expose a candidate profile but keep
execution="unknown"; name visibility alone cannot prove this attempt completed.

Completed/verified is necessary but not sufficient for selecting result.profile.uuid:
the caller must also prove its intended assembly as specified below.
Verification compares the saved configuration with complete independent current
configuration/resource reads under the maintained writer window. checked_fields
identifies every compared field; mismatched_fields/unavailable_fields explain a
typed stop, never success through a partial/empty read. Require relevant processor
mode/sharing/units/count/ranges, memory/ranges, and all required client adapters.
For Ethernet require the requested slot, MAC, port VLAN and switch relationship;
for vSCSI/optical require the client/server adapter/VIOS relationships and complete
live backing disk/media mapping proof for the observed resources. A saved profile
captures client adapter configuration, not disk/ISO contents or guest readiness;
those live backing relationships are checked separately. Unsupported/missing
profile predicates stop with unavailable, not an inferred persistence promise.
Re-read relevant current configuration to detect drift during verification. Existing
slot-only persistence checks and profile-name existence are insufficient to mark
this result verified. profile stays None until its UUID/name/LPAR relationship is
independently established; even a populated identity does not bypass verification.

The save operation compares saved and independently observed current configuration;
it cannot read Bunson's Postgres intent. Before submission and again before activation
(including after resume), the caller compares its recorded intended identities with
complete typed primitive observations inside that same continuous writer window:
AdapterResult.adapter/creation_verification for Ethernet, VolumeGroup.disks and
LparInspection.resources.mappings for the exact disk/VIOS/client/server relationships,
and list_optical_mappings for exact media/device bindings. Retained acknowledged
creation observations require the unchanged window; incomplete or mismatched live
identity evidence stops. Both caller intent-to-live agreement and save live-to-profile
agreement are required. A profile/current pair both referencing diskA cannot satisfy
intent for diskB, even when the save comparison is verified. No new input/model or
profile-read operation is implied by this caller obligation.

Replay: persist fresh-name intent before submit and never reuse the name while an
earlier save is uncertain. After interruption use only phase="verify" with the
original identity/handle. A missing profile, lost handle, mismatched/unavailable
configuration, expired writer window or uncertain pending job ends at operator
reconciliation after the caller's bounded observation budget. There is no HMC
queue bound or implicit resubmission. Saving again, overwriting or synchronizing
an existing profile is outside this operation. No separate public profile-read or
sync ID is added. #2261 must test this submission/verification split. Exact-tag
qualification remains with the authorized release window under unchanged ADR0454.

## Compatibility and test contract

Bunson uses the 40 primitives for inventory, LPAR/Ethernet/disk creation,
installation and teardown. It records ownership/undo identities in Postgres,
unmounts its media, deletes its own seed ISO with media.delete, detaches storage,
deletes its own disk and finally deletes the original LPAR. Shared installer
images are retained unless their separate ownership/reference policy permits
deletion. Persistent pool return also removes owned secret-bearing seed media;
an ejected image still exists in the repository. Bunson's serial power queue can
use power_on_lpar/power_off_lpar without power_lpar or SQLite, while retaining the
lost-response rules above. Local and HMC ownership are cooperative: a name prefix
or a partition stamp does not authorize deleting a shared disk/ISO.

For NIM, follow the save_current row's two-proof sequence; ISO's no-profile PowerOn
uses current configuration. Selecting any profile still requires relevant-resource
proof. Subsequent profile activation can discard current-only changes.

Disk create/delete and media.delete read/modify/POST the entire volume group.
If another writer violates the exclusive window and firmware ignores If-Match,
a stale document can omit another writer's disk/media definition, restore a removed
definition or revert other metadata. This risks lost configuration and data
availability; source does not establish that every omitted definition necessarily
erases physical bytes. Web File ISO upload
does not itself POST a stale volume-group document, but a concurrent stale group
writer can omit newly imported media. The required writer window covers all actors
and unresolved effects through read/write/readback; serializing only Bunson's workers
is insufficient on an uncoordinated shared group. If that coordination cannot be
established, stop. Bunson's consumer reviewer chose groups/repositories not written
by other automation as its deployment option; dedicated topology is not a facade
requirement.

The proposed hybrid (provision install=None/power_on=False, primitive installation,
then delete_owned decommission) is optional and not equivalent. Its VLAN/MAC
request has no vSwitch selection; it ledgers only the disk/media it created.
Primitive upload does not add cleanup ledger ownership. Decommission can detach
complete exact vSCSI/optical mappings regardless of which entry point made them,
but cannot infer ownership of primitive-uploaded seed media. Keep the same journal
for hybrid lifecycle/cleanup; this is why it is not Bunson's required integration.

Caller-composed complete restamps use the existing grammar; there is no promoted
formatter. Unowned LPARs permit a guarded stamp without override; foreign or
malformed stamps refuse. Plain description text preserves the current stamp and
caller segment. For deliberate restamp/handover the caller supplies the complete
desired date/owner/token; the operation does not choose a new date. Automatic
creation uses the caller host's local calendar date. request_id is
`[A-Za-z0-9._-]{1,64}`. caller_token is 1..64 printable ASCII characters with no
whitespace or comma, equals sign, double quote, bracket or backslash; UUIDv7 text
with hyphens is admitted by both. The parser's broader matching expression is not
the input validator. Description validation admits printable ASCII excluding CLI
record delimiters comma/equals/double quote and caps the complete field at 128
characters, including retained ownership/caller prefixes and spaces. Creation and
provision preflight validate the actual stamp composition before submission;
provision dry runs reject an impossible stamp too. Length errors report size,
limit and shortening advice without the field. The bound follows the HSCLC474
observation at `f333390c71894808c54da02a1cad25a39a13449a` during #2633; it is not
universal firmware qualification. Other firmware rejection remains an HMC/CLI
error. Bulk REST descriptions and fresh SSH
authorization reads need not be atomic or contemporaneous; refresh/reconcile a
mismatch and never override based on the cached bulk observation alone.

Naming constraints are operation-specific owned validation rules, not a claim to
enumerate the firmware's full accepted namespace:

| Name | Admitted local constraints and maximum | Evidence/limit |
|---|---|---|
| LPAR | Existing REST name encoding. Native CLI record/filter encoders exclude comma, equals, double quote, ASCII controls and DEL. Standalone SSH selectors retain their own local validation/quoting, not that record grammar. No general numeric maximum or complete firmware character grammar is established. | documents/native_records.py; ssh/refcodes.py uses its filter encoder. Producer-only `[a-z][a-z0-9-]*` length1..32 is not the general LPAR rule; firmware owns remaining acceptance. |
| Virtual disk | At most 15 characters; the disk constructor establishes no additional complete character grammar. | documents/storage.py; VIOS/firmware owns remaining acceptance. A 15-character alphanumeric generated name is a conservative consumer choice, not a proven full product grammar. |
| Optical media | Exactly `[A-Za-z0-9_.]{1,79}` under the existing conservative client validator. | ssh/vios_optical.py and operations/storage/iso_upload.py; this admitted facade subset is an assumed portable client restriction, not a hardware-qualified PowerVM maximum. |
| Fresh saved profile | Nonblank text, no ASCII controls/DEL, bounded to 5 MiB encoded text by the current defensive parser. | documents/partition_profile.py; that parser bound is not a firmware profile-name maximum. |

Standalone validate_hmc_name requires nonempty printable text without a leading
hyphen (ssh/install.py); console's shell-quoted `-p` argument (ssh/console.py) does
not inherit the record/filter delimiter restriction. This is local encoding evidence,
not a firmware acceptance claim.

No unsupported product maximum is fabricated for LPAR/profile names. Consumers
choose short names and handle firmware validation errors; exact-tag qualification
must exercise their selected name form. Shortening a UUID does not preserve its
uniqueness guarantee: Bunson must allocate/check a unique name in its owned scoped
namespace and retain the full intent/token in Postgres. A collision is a stop,
not permission to adopt or overwrite another resource. Spaces/semicolons observed
on an LPAR do not establish a universal alphanumeric-only product grammar.

For NIM installation, use PowerOn netboot rather than InstallLPAR. Configure
HMCConfig.netboot_server_allowlist from the caller's selected backend/zone;
an empty list refuses. Netboot supplies IPv4 coordinates/MAC, no VLAN parameter:
the selected adapter's configured port VLAN is separate, and no InstallLPAR VLAN
or guest-network equivalence is claimed. Use typed adapter-add identity or
prepare_host_handoff(action="prepare", hold=False)'s observed adapters, checking
source status, for MAC observations; inspect_lpar does not expose adapter MACs.
The save_current row defines profile selection; create/get's default_profile
identity alone does not prove later resources persisted. Never guess its UUID.
Discovery has the documented fixed default schedule in this facade; no shorter
polling parameter is exposed. A caller may cancel under its own deadline, but
must follow lost-response reconciliation if the submission phase is unknown.
The netboot discovery read itself never cancels or rolls back PowerOn.

ISO bytes pass through the caller host's platform temporary directory (including
its configured TMPDIR), with the existing 100-GiB download cap, 30-second connect
and 300-second read timeouts. Download chunk writes and hashing are currently
synchronous in the coroutine; upload chunk reads use asyncio.to_thread. SQLite
transactions are also synchronous, with the current five-second busy timeout.
Neither fact establishes a total operation/cancellation deadline or a nonblocking
event-loop guarantee. The caller selects its flow executor accordingly; any
separate event loop owns its client for that flow. The facade does not silently
move an existing client between threads/loops. #2261 must preserve truthful
cancellation/finalization behavior, not claim a shielded bounded write absent
evidence. A failed attempt to persist final state propagates; durable prior intent
and live reconciliation remain necessary before another write.

The supported verification evidence currently targets amd64 on the declared CI
Python versions. ppc64le library installation/runtime is not verified here; its
disabled CI template is not evidence. Python source does not establish portability
of all transitive binary dependencies. This contract adds no architecture floor
or ppc64le CI promise; Bunson's own deployment audit remains necessary. Additional
architecture verification requires an explicitly owned implementation/window.

During 0.x, changing the explicit facade export set requires a minor release.
Incompatible supported calls, owned dataclass fields/constructors, enum/literal
alternatives, documented exceptions, ownership guards or postconditions also
require a minor release. Patches contain compatible fixes. Incidental vendor
mapping fields and non-facade domain imports remain outside that promise.
No compatibility alias for a removed/renamed export is added by this design.

#2261 must extend `tests/unit/test_public_api.py` from the current six names to one
explicit exact manifest of the 45 functions and their reachable supported types and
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
  An uncertain create/add/map/upload effect followed by empty inventory on resume
  stays uncertain and produces no second submission; the old absence-based
  classifier result must not authorize replay through the facade.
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
- Explicit lookup by request ID: no HMC calls, admission, execution lock, store
  creation/migration or writer acknowledgement; missing/corrupt/replaced/pruned
  stores and wrong owner/tool/connection/host. Compare persisted operation identity.
- Typed next_action branches for live/timed-out/disappeared/failed pending jobs,
  unrelated uncertain effects, ready-to-boot, boot observation and operator stops;
  no dependent write while a prerequisite job remains unresolved.
- All nine added primitives' typed identity/completeness and deletion reference
  checks, caller-owned seed/disk cleanup, incomplete disk/media/switch collections,
  scoped ownership token/system projection and contained default-profile identity.
- Fresh-profile save refuses existing names and overwrite/default/sync/VIOS modes;
  no implicit job wait or second session. Verify is read-only after explicit wait;
  running/failed/disappeared/lost jobs, incomplete CLI output and mismatched or
  missing profile/resource evidence cannot permit netboot or another save.
  Independently verify processor/memory, Ethernet MAC/VLAN/switch and client/server
  storage relationships, including empty/malformed collections and writer drift.
  Equal current/profile bindings to disk A must fail caller intent for disk B.
  An acknowledged 202 with malformed/missing job identity returns the named typed
  unknown outcome; no implicit job.wait or repeat save is possible without a handle.
  Exercise REST and CLI-created LPARs without assuming CurrentProfileSync=On;
  ordinary no-profile PowerOn omits profile selection, explicit netboot selects
  the fresh verified UUID. Test supported name bounds and typed validation errors.
- LPAR deletion proof accepts only original-HMC unscoped exact-UUID HTTP404;
  bodyless200/204, no-entry/continued/malformed feeds mapped to None, scoped
  non-membership and unavailable observations cannot complete cleanup.
- No disk-delete submission on missing grouped reference inventory, indeterminate
  backing or a relevant mapping; positive-multiple-of-1024-MiB allocation bounds.
  Lost hold placement/release, reused labels and same-agent H1/H2 replacement:
  observation cannot become a blind release retry. Running lookup with no handles
  returns a conservative snapshot without declaring an orphan or writing resume.
- Successful 200/202 detach acknowledgement with a real handle, absent handle and
  strict verified absence; unproven/malformed readback must not report completion.
- Sharing-mode/pool applied/partial/rejected/unverified outcomes and failed
  independent readback; supported original create UUID through success/partial
  follow-up and unresolved identity. Typed observed/declared handoff field reads.
- Final-state SQLite failure after a remote write, task unregistration in finally,
  subsequent orphan/effect reconciliation; fresh plan-digest mismatch and
  unsupported physical_io refusal before journalling on the supplied client.
- Representative return/guard/error paths for the 45 IDs with all supported Python
  versions' signature rendering checked by CI. Breaking each new behavior test
  must demonstrate a failing observation before the implementation is accepted.

For #2260 itself, compare the inventory one-to-one with the operator-amended core
table in ADR0454 and require registry membership;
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
