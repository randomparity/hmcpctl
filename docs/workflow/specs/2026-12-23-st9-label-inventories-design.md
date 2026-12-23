# ST9 label inventories during recovery

[Issue #2451](https://github.com/randomparity/hmcpctl/issues/2451) addresses a lost
inspection target when sibling listings fail and false agreement between a mapping
and a different reciprocal connection. Apply [ADR 0537](../../adr/0537-st9-label-inventories.md).

## Global Constraints

Python >=3.11, local 3.11, CI Ubuntu amd64 3.11–3.15. No dependency or public
format changes. Use exact names, resource_uuid_key for UUID comparisons and
original spelling for requests. Offline only. Preserve shared inventory policy
and producer behavior. Keep label guidance local and limited to inspection.

## Evidence and ownership

Keep the original result sequence in the private network inputs before selecting
rows by title, outcome or subtask. This preserves the actions, warnings, summaries,
comparisons and readbacks needed by #2452 and #2437. Replace the first port
baseline and group flag. Keep the existing file reader and check entry point.

For each observed label inventory, bind its four scoped owner reads to the original
system and client probes, both original partition lists and the selected mapping.
Use existing REST validators and #2427's inventory checks. Require unambiguous
ST9 observations. A failed sibling cannot excuse an inconsistent UUID, number,
name or role. Use the existing fresh system and two partition feeds for current
ownership. For each complete saved label serving read and the fresh serving read,
verify both ends belong to the selected client and VIOS. Require each concrete
client/server slot pair from the corresponding mapping among those reciprocal rows.
Permit further valid pairs and mappings that omit either optional slot value.

## Success

Compare baseline, final and current evidence pairwise, separately for ports, detailed
memberships and group names. Check vFC names across the detailed and unfiltered
listings even if one source is unavailable at a different stage. Preserve explicit
empties. A malformed, null, missing, failed or duplicate required observation makes
recovery disputed. A disputed owner prevents attribution for its stage. Keep other
verified comparisons, the independent current `hmcl-*` scan and unrelated findings.
A current change against the original baseline or a surviving prefix is a finding.
Saved changes alone are inspection clues. Identify affected VIOS, ports and groups.
Exit 2 takes precedence for disputed evidence, then 1 for residue and 0 for clean.

## Failure model

- **Actors and deployments.** A local operator checks private run files against
  an HMC. CI uses scripted offline responses.
- **Invariants and assets.** Keep recovery read-only, retain independent evidence
  across failures and avoid attributing a change to the wrong owner.
- **Accepted failure classes.** A temporary change entirely between reads is
  invisible because the HMC observations are separate snapshots.
- **Covered elsewhere.** #2452 owns skip reasons and ST2, #2437 attempted-stage
  completeness and restoration, #2407 general adapter pairing and #2394 absent history.

## Threat model

- **Boundaries.** Existing local result and HMC reply readers take uncertain data.
  The only widened command boundary admits the generated group listing.
- **Actors.** Trust the local recovery code and configured connection. Treat data
  supplied by the operator and HMC as claims requiring corroboration.
- **Controls.** Compare typed rows and scoped identities, generate commands locally
  from a quoted system selector and enforce the exact new shape at the read-only
  guard. No saved commands. Report inspection targets locally without raw replies.
- **Outside scope.** File custody belongs to #2347. This checker cannot attest a
  compromised HMC returning consistent fabricated inventories.

## Validation

Exercise real ST9 files alone and after ST2 with the scripted HMC. Reverse failures
across listings, vary the four owners and explicit slots, and check empty, malformed
and 400-group inputs. Verify identifiers, exit codes, read-only calls and refusal
of variations on the permitted listing. Retain the adapter and mapping suites.
