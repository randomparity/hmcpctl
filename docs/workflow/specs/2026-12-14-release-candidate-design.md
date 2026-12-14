# Preparing the 0.3.0 release notes

## Problem

[Issue #2278](https://github.com/randomparity/hmcpctl/issues/2278) needs a candidate that
readers can distinguish from a published release. The operator has to test the same commit
that will ship. Even a change to its changelog would invalidate that evidence.

## Global Constraints

Python >=3.11, locally 3.11 and hosted Linux amd64 3.11–3.15. Keep locked tooling.
Use the repository name hmcpctl and tag v0.3.0. Mark tag-dependent steps conditional.
Keep authorization and raw evidence private. No hardware, new dependencies or release writes.

## Design

Keep the existing owners. [ADR 0454](../../adr/0454-consumer-driven-release-verification.md)
defines the 45 operation IDs. The tool catalog supplies that set to MCP and the CLI.
[ADR 0458](../../adr/0458-core-facade-operations-contract.md) defines the Python boundary.
The compatibility guide connects these surfaces and explains how to check the evidence.
The README and related guides point readers there. No interface or data migration is needed.

Use the dated changelog entry for intended coverage. Label its date as preparation.
Under Known issues, group the non-core operation IDs by the history packaged at preparation.
Copying a small snapshot keeps the groups readable after history advances. A link to live
metadata alone would change meaning. Check the snapshot against the package before selection.
The release notes on GitHub can add the publication date, Verified results and matrix later.

## Success

- C1. Readers can locate the core IDs, see limits and itemized changes since 0.2.0, and
  find each of the 177 non-core IDs once under its recorded state. History confers no
  release promise. Keep the older release entries intact.
- C2. The README offers an available install path and identifies when the three new tag
  examples will work. The changelog identifies future links. Neither asserts a future pass.
- C3. Guides match the merged facade, policy-filtered discovery, mapped CLI warnings and
  fresh-profile and directed-boot qualification requirements. Check the links, history,
  focused tests, local guardrails and CI before handoff.

## Failure model

- **Actors.** CLI, library and MCP users reading GitHub or package docs, contributors and
  the release operator preparing the candidate.
- **Invariants.** Missing IDs, misplaced history, invalid install references and unearned
  verification claims require correction before selection. A mismatch stops preparation.
- **Accepted.** Release-only URLs may be unavailable before publication when clearly
  marked and a working alternative exists. Later history may differ from this dated snapshot.
- **Covered elsewhere.** #2279 and the operator own authorization, execution and recovery.
  #2280 and the operator own tagging, publication and later history. The existing runtime
  owners retain API, access policy and runner behavior.

## Validation

Test tag pins, guide anchors, changelog structure and reference destinations. Compare the
two operation lists with the packaged projection minus the core at preparation. Review
the text against the implementation and release history, including version-specific caveats.
