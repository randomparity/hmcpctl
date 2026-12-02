# Netboot evidence destinations

The shared live-test runner protects the results and observations of each named
directed netboot attempt from conflicting runs. The caller supplies an absolute
canonical path ending in `.hmcpctl-netboot-evidence/<attempt>/results.json`.
The operator creates the fresh private attempt directory outside all checkouts
under an operator-controlled parent. The existing named-arm mode and ownership
checks apply. Observations use the existing derivation, `results-observations.json`.
The fixture must be in the attempt directory. The runner uses that directory
for its handoff records.

Ordinary runs cannot select destinations within the reserved directory tree.
This rule applies even if no protected file exists yet. Admission checks the
chosen result and its derived observations destination, including path and symlink
aliases. Compare reserved directory names case-insensitively so casing changes
cannot bypass the rule on case-insensitive filesystems. Check the identity of
ancestor directories against the reserved sibling name to recognize filesystem
short names. On Darwin, a file-ID
path under `/.vol` can point directly at the attempt directory with no reserved
component, even after symlink resolution. Inspect the kernel-reported path of
its existing containing directory before accepting such a destination; keep
this check valid when its leaf does not yet exist. Named attempts require the physical directory
spelling. Ordinary file-ID paths to unreserved directories remain usable. An indeterminate destination fails
admission. Directory custody assumes stable mount topology and no alternate
bind mounts into the private namespace. Both command-line
startup and programmatic dispatch pass through the shared selection gate before
running an arm. Other result names keep their existing resume behavior.

Only the named netboot selection can enter the reserved tree, at the fixed name
directly inside an attempt directory. Its existing exclusive create of the
results file determines the owner among overlapping starts. All named starts
for the same attempt contend for one result; different attempt directories
have different observation destinations. A crash retains the reservation.
Recovery reads the receipt without dispatching another arm.

## Failure model

These rules coordinate supported runner invocations under continuous operator
custody. The operator controls directory locations and symlink targets throughout
the run, retains the attempt directory, and keeps previously archived evidence
under its existing custody. The runner does not move or reclassify archives.
A rejected invocation stops before its first test and neither writes results nor
emits observations. Offline tests check both destinations during and after an
owner run, competing owners, alias paths and ordinary resumption.
