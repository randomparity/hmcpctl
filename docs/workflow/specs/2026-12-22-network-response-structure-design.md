# Network and client Ethernet response structure

[Scope](https://github.com/randomparity/hmcpctl/issues/2403#issuecomment-7951979326)
and [ADR 0493](../../adr/0493-network-response-structure.md) govern this change.

## Global Constraints

Use Python >=3.11 and existing dependencies. Keep original wire spellings, result shapes and
request guards. No public API, generic XML, hardware or release changes. Use offline tests
under ADR 0463. Keep CI support for amd64 Python 3.11–3.15.

## Contract

The two mixins pass the complete guarded GET or PUT response to one private check.
This replaces adapter-only validation, early text conversion and first-row selection.
The caller has the response with request, headers and original bytes alongside the
parsed root through validation, including empty acknowledgements. Keep this state
local to the call. Only then use the existing row conversion. Provisioning, adapter
updates, reconfiguration and virtualization callers keep their existing results.

- Process ordinary HTTP errors first. Reject Link and Content-Range headers (ADR 0307),
  Atom pagination relations, conflicting counts and unsupported or conflicting types.
  Allow absent or generic XML media, untyped HTTP text/plain as in fixtures,
  matching PowerVM UOM and Atom envelope media. Require agreement of supplied
  HTTP and inline types, entry titles and resource names. Keep link types for #2404.
- GET requires a complete Atom feed, including an explicitly empty one. A bodyless
  HTTP 204 serves as empty for VirtualNetwork (v10r3-p8 and v11r2-p10 vocabulary)
  or explicit adapter absence (ADR 0325). Blank 200 inventory is unavailable.
  Refuse ambiguous lengths and transfer coding on 204.
- PUT permits no bytes, a bare expected UOM resource, a single Atom entry or
  a feed with zero or one entry. Reject bodies on 204. Check supplied declarations
  also on empty responses. Preserve PUT and status in decoding errors. Acknowledgement
  alone cannot prove success or ownership.

## Supported locations

The captured `rest-virtual-network-feed.json` and offline client examples establish
Atom metadata, direct links and one inline UOM member per entry. GET requires an
entry ID. PUT permits absent IDs, including a single ID-less entry. Reject empty
and duplicate supplied IDs. Accept UOM etag, author details and native envelope
metadata as in the decommission adapter inventories. Check OpenSearch totalResults
against direct entries,
startIndex against 1 and itemsPerPage against the minimum page size. No resource
can be a sibling of content, a scalar child, an author detail or bookkeeping.

- UOM Metadata contains Atom with optional AtomID and AtomCreated. Keep ordinary
  field attributes such as kb, kxe and ksv. The parent review supplies DeviceName
  and AtomCreated controls. Keep explicit UUID, parent and switch evidence intact.
- VirtualNetwork supports NetworkName, NetworkVLANID, VswitchID, VirtualSwitchName,
  TaggedNetwork and an AssociatedSwitch reference in the feed capture. The P10 and
  P11 Virtual Network references also name VSwitch.
- ClientNetworkAdapter supports the direct fields in the adapter document builder
  (slot, MAC and policy, VLAN membership, QoS, VSI and switch ID), AdapterID from
  test_lpar_summary.py, direct AdapterUUID from _api_network.py and shared fields
  including the UOM link inside AssociatedVirtualSwitch in rest-vios-entry.json
  and rest-ms-vios-feed-media.json (partition, placement, status, switch and device).
  These related TrunkAdapter examples supply inherited field evidence only.
  The P10 and P11 Client Network Adapter references describe media and endpoints.
  No successful adapter body was found in the tracked live captures.

Refuse unfamiliar elements explicitly, including text-bearing peers with field
attributes. Preserve accepted fields opaque to the operation for the parsed
comparisons in the [running update design](2026-10-30-running-client-ethernet-design.md).

## Failure model

- Actors and deployments
  - Library, CLI and MCP callers reading or creating on an authenticated HMC.
- Invariants and assets at stake
  - Complete observations, private evidence and unchanged error and result contracts.
- Accepted failure classes
  - Unknown firmware fields may refuse a valid observation under the approved policy.
- Covered elsewhere
  - Identity values, cross-row duplicates and link targets belong to #2404.
  - Switch selection and write recovery belong to #2389 and #2390.

## Threat model

- Boundaries. Existing request arguments and untrusted HMC headers and XML enter
  the client. No new or widened access.
- Actors. Trust local request construction and transport guards. Treat the remote
  service as able to supply partial or misleading successes.
- Controls. Keep UUID path checks and ADR 0178 headers. Use bounded observation
  decoding, defused XML and fixed structure errors without echoing bodies. Do
  not follow links or perform another write. Preserve ordinary sanitized errors.
- Outside this decision. A well-formed response may misstate identity (#2404).
  Recovery and live qualification require separate operator authority.

## Validation

Use actual client GET and PUT with mocked HTTP across both families. Compare valid
projection, captured and empty controls, unrelated links and intact evidence with
invalid envelopes, counts, declarations, unfamiliar fields and misplaced VolumeGroup
or VirtualIOServer. Stop on a supported example failure.
