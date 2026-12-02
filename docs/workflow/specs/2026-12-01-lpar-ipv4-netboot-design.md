# Static IPv4 network boot through LPAR PowerOn

[Issue 868](https://github.com/randomparity/hmcpctl/issues/868) extends the existing
PowerOn CLI, async operation and MCP tool. [The December 1 protocol experiment](https://github.com/randomparity/hmcpctl/issues/868#issuecomment-7315724486)
booted the intended Linux installer initramfs. The client requires the combination that
succeeded. Firmware omission rules, installation and product-path live evidence remain open.

The [November 19 discovery record](../poweron-netboot-discovery-2032.md) identifies HMC
V10R3 SP1060 build 2408210051. The empty job templates and inspected resource schemas
supplied no PowerOn parameter grammar. Update that record with the separate observed
December request and result, preserving the limits of both observations.

## Request and verification

Only the explicit operation_type="netboot" (CLI --operation-type netboot) selects this
branch. The operator supplies a contained partition profile UUID and a netboot
object with the intended adapter MAC, client IPv4 address, server IPv4 address, gateway
and dotted contiguous subnet mask. The CLI accepts a flag for each field. Reject absent or
malformed companions before target resolution. Reject netboot fields on ordinary activation
and nondefault activation-only options on netboot. Preserve the exact ordinary request,
including the default boot mode and omission of the activate selector.

The selected connection's netboot server allowlist contains exact IPv4 literals. An absent or empty list
denies every server. For example, HMC_NETBOOT_SERVER_ALLOWLIST=192.0.2.10 enables that
address. Ordinary power-on continues to work with a pre-feature configuration. Check the list for every high-level netboot call, before ownership reads,
adapter discovery or PowerOn. It limits the server address the firmware receives. The operator
provides a trusted boot network and boot service.

Keep ownership, profile containment and profile adapter warnings on their existing paths.
Require a not-activated AIX/Linux partition, including when force is set. Use its canonical
profile UUID in GetNetworkBootDevices with root version V1_1_0. Wait for successful discovery
independently of the PowerOn wait setting. Parse the result parameter's nested XML using the
existing safe XML parser. Require exactly one matching NetworkBootDevice MACAddressValue and
one nonblank LocationCode. Submit the checked location and canonical UUID. Refuse ambiguous
or unusable responses before PowerOn.

Send only OperationType=netboot, LogicalPartitionProfileUUID, SlotPhysicalLocationCode,
ConnectionSpeed=auto, DuplexMode=auto, IPAddress, ServerIPAddress, Gateway and SubnetMask.
The job root and HTTP X-HMC-Schema-Version are V1_2_0. Nested job element versions remain V1_0.
Ordinary job submission keeps its existing headers and body. Existing polling/readback reports
HMC activation; reaching a boot image or installing an OS needs separate evidence.

## MCP access policy

Existing grants continue to authorize ordinary activation. Netboot requires an explicit
allow_netboot=true on a grant that names hmc_power_on_lpar, matches the connection and covers
the target. A separate grant cannot lend this bit to another connection or partition. A
broad effect grant and a generated legacy policy leave the bit false. The composed MCP
dispatch path enforces it before invoking the handler. The high-level server allowlist is
connection configuration and applies even with the permission bit enabled. Permission
inspection describes the grant's bit. Keep this change local to the existing authorization
loop and apply the existing structured denial audit.

## Verification

Test the normal MCP dispatch and CLI, complete wire request, missing and malformed inputs,
server and grant denials, mixed grants, profile and device mismatch, discovery failure,
XML metacharacters and refusal of an active partition. Preserve existing ordinary power
tests. Regenerate derived documents and run the repository guardrails. Issue 2033 owns
product-path verification on the reserved guest.
