# Core library startup and volume-group dependencies

## Outcome

Issue #2187 covers the installed library's first import and the dependency from the storage
client to its volume-group lifecycle. Measure the cost of importing the six-name API from a
fresh interpreter. Keep version discovery correct for each installed distribution.

## Design

Resolve distribution metadata inside the package's existing version attribute branch.
A missing distribution still raises the metadata lookup error. An unknown attribute still
raises AttributeError without loading metadata. Keep the ADR 0128 module launcher intact.

The client LPAR and boot-order modules expose the same exact partition-path callable from
documents.lpar under ADR 0367. Keep that binding. The other LPAR helper has the same owner.
Network creation alone calls its document builder. Callers of the builder import its document
owner directly, so put the client import inside network creation. A separate network client
import can then avoid storage documents. The storage client itself needs the concrete
VolumeGroupState and StorageKind annotations and storage constants. Defer no storage
builders solely to shift work between already-loaded names. Existing launcher test documentation should describe the package's
new import behavior and keep its safe-path guidance.

Move the parsed mapping ID function and its private leaf reader beside the parsed storage
identity helpers in documents.storage. The storage client and volume-group lifecycle both
consume that implementation directly. The storage client uses the imported function in its
own deletion path, which preserves the import path existing callers use. The lifecycle has
no reason to import the storage client. Its client parameter needs only its guarded reads
and three mutation methods. Express these methods in a structural protocol in client_contracts. Parameterize its input
state so the contracts module can describe the operations without loading storage documents.
The lifecycle binds that input to its concrete VolumeGroupState.
Callers continue passing the same client instance.

## Global constraints

Python >=3.11. Preserve the core-only wheel, ADR 0118 facade, ADR 0128 launcher and ADR 0168
mapping identity. No HMC access.

## Failure model

- Actors and deployments are core-only wheel consumers and operators using the app installation.
- Invariants include installed version lookup, importable annotations, adapter/target identity
  and refusal of unidentifiable mappings before mutation.
- Timing variation from the host scheduler is accepted. Report inconclusive comparisons.
- The app-extra hint belongs to #2183. Broader storage and catalog changes belong to #2189
  and #2188. Existing storage tests exercise refused and successful operations with test doubles.

## Verification

Use isolated subprocesses to check the package's import state before and after version access
and the facade's existing document bindings. Cover the actual lifecycle dependency, including imports
inside functions. Reuse mapping, lifecycle, package, launcher and facade tests. Compare
installed baseline and candidate wheels on the same interpreter with identical locked core
dependencies and process layout. Record observed timing and uncertainty on the PR.
