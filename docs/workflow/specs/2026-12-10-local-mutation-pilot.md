# Local mutation pilot for target scope and XML response parsing

## Scope

Issue #2243 gives maintainers one local measurement against the existing tests
for target scope and client response parsing. The pilot uses the repository's
Python 3.11 minor pin and a locked mutmut development dependency. It exercises
string literal mutations across both named modules. This operator selection
covers audit and denial text and parser literals. A separately seeded control
checks XML error context. The report identifies the generated operator selection.

## Execution and evidence

Run `just mutation-pilot` after locked setup. The runner reads a committed Git
snapshot into a temporary directory, uses that snapshot's package and tests,
and executes isolated pytest processes with coverage disabled. Each module
uses its focused unit tests plus selected dispatch or client caller tests.
One original control must pass. A separately seeded change to a known tested
string must produce a test-call failure for each module.

Use mutmut's string wrapping and case mutations. Record each generated change
against the original and use a repeatable identifier. Execute mutants serially,
each starting with the original module. Start from a snapshot without bytecode
caches and disable bytecode writes in all pytest processes. A successful pytest invocation with an
executed test is a survivor. A test-call failure is a kill. A setup or collection
error, internal failure, skip-only result or timeout has its own disposition.
Infrastructure errors take precedence over assertion failures. The report retains
both counts if a run observes both.
Each module needs a generated kill or survivor independently of its controls.

The runner atomically replaces `build/mutation-pilot.json` as controls and
mutants finish. Each module starts incomplete so interrupted work remains
identifiable in the last complete JSON document. The report records the input commit, tool and interpreter versions, test
nodes, controls, per-module elapsed seconds and the outcome of each generated
mutant. For a survivor it includes the source diff. Keep the first measured
report with the developer instructions. The report and command are inputs to
the test follow-up #2244 and weekly workflow #2245.

## Failure model

- Maintainers run committed local source and mocked tests on a development host.
- Controls, import provenance and complete accounting protect the baseline.
  The runner exits unsuccessfully when either control fails, generation is
  empty, execution is incomplete or a module has no test-determined result.
- A hard interruption may leave a private temporary directory for OS cleanup.
  All mutant writes occur there.
- Survivor disposition belongs to #2244 and hosted execution to #2245.

## Threat model and verification

All commands operate on the fixed local paths and selected tests. Test output
can contain environment details. The structured report carries outcome fields
and source diffs, excluding raw stdout, stderr and machine paths. Validate
through the local recipe and exercise its classification against skip, error,
timeout and passing cases. Verify that controlled faults load from the scratch
source and that Git reports a clean source tree after the run.
