"""One isolated, scoped HMC inventory for Python mutation contract tests."""

from unittest.mock import AsyncMock

import httpx
from conftest import LPAR_RESOURCE_CONFIG, captured_system_entry, mock_system_summaries

from hmcpctl.api import HMCClient, HMCConfig
from hmcpctl.operations.lpar import ownership

SYSTEM = "11111111-1111-4111-8111-111111111111"
LPAR = "22222222-2222-4222-8222-222222222222"
PROFILE = "33333333-3333-4333-8333-333333333333"
OTHER = "44444444-4444-4444-8444-444444444444"
FRAME = f"/rest/api/uom/ManagedSystem/{SYSTEM}"
PARTITIONS = FRAME + "/LogicalPartition"
PART = f"/rest/api/uom/LogicalPartition/{LPAR}"
PROFILES = PART + "/LogicalPartitionProfile"
ATOM = "http://www.w3.org/2005/Atom"
UOM = "http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/"
STAMP = "[hmcpctl owner:agent created:2026-01-01] [caller tenant]"


def client():
    return HMCClient(
        HMCConfig.from_mapping(
            {
                "host": "hmc.test",
                "user": "test",
                "agent_id": "agent",
                "password": "test",  # pragma: allowlist secret -- mocked HMC
                "verify_ssl": True,
            }
        )
    )


def feed(*entries):
    return f'<feed xmlns="{ATOM}">{"".join(entries)}</feed>'


def entry(kind, uuid, body):
    return f"""<entry xmlns="{ATOM}"><id>urn:uuid:{uuid}</id><content>
    <{kind} xmlns="{UOM}" schemaVersion="V1_0">
    <Metadata><Atom><AtomID>{uuid}</AtomID><AtomCreated>created</AtomCreated></Atom></Metadata>
    {body}</{kind}></content></entry>"""


PARTITION = entry(
    "LogicalPartition",
    LPAR,
    f"""
<PartitionName>lpar</PartitionName><PartitionID>2</PartitionID>
<PartitionState>not activated</PartitionState>
<AssociatedManagedSystem rel="related" href="https://hmc.test:443{FRAME}"/>
<DefaultProfileName>saved</DefaultProfileName>
<CurrentProfileSync>Disabled</CurrentProfileSync>{LPAR_RESOURCE_CONFIG}""",
)

SAVED = entry(
    "LogicalPartitionProfile",
    PROFILE,
    f"""
<AssociatedPartition href="https://hmc.test:443{PART}"/>
<ProfileName>saved</ProfileName><ProfileType>REG_LPAR_PROFILE_TYPE</ProfileType>
<SettingID>17</SettingID>""",
)


def frame_summaries(router, conflict):
    """Two systems have identically named partitions. Change only the SSH name binding."""
    router.get(PARTITIONS.replace(SYSTEM, OTHER)).respond(
        200, text=feed(PARTITION.replace(LPAR, OTHER).replace(SYSTEM, OTHER))
    )

    def summary(swapped):
        rows = [
            {
                "UUID": SYSTEM,
                "SystemName": "other" if swapped else "frame",
                "State": "operating",
            },
            {
                "UUID": OTHER,
                "SystemName": "frame" if swapped else "other",
                "State": "operating",
            },
        ]
        return httpx.Response(200, json=rows)

    return router.get("/rest/api/uom/ManagedSystem/quick/All").mock(
        side_effect=[summary(False), summary(conflict)]
    )


def fleet(router, monkeypatch, description=STAMP):
    mock_system_summaries(router, (SYSTEM, "frame", "operating"))
    router.get(FRAME).respond(200, text=feed(captured_system_entry(SYSTEM, "frame")))
    router.get(PARTITIONS).respond(200, text=feed(PARTITION))
    router.get(PART).respond(200, text=PARTITION, headers={"ETag": "one"})
    router.get(PROFILES).respond(200, text=feed(SAVED))
    router.get(PROFILES + "/" + PROFILE).respond(200, text=SAVED)
    reader = AsyncMock(return_value=description)
    monkeypatch.setattr(ownership, "get_lpar_description", reader)
    return reader


VIOS = "55555555-5555-4555-8555-555555555555"
GROUP = "66666666-6666-4666-8666-666666666666"
VIOS_PATH = f"/rest/api/uom/VirtualIOServer/{VIOS}"
MAPS = VIOS_PATH + "?group=ViosSCSIMapping"
GROUPS = VIOS_PATH + "/VolumeGroup"
VG = GROUPS + "/" + GROUP
PARENT = f'<AssociatedManagedSystem rel="related" href="{FRAME}"/>'
MAPPING = f"""<VirtualSCSIMapping>
<AssociatedLogicalPartition rel="related" href="{PARTITIONS}/{LPAR}"/>
<ServerAdapter><AdapterName>vhost0</AdapterName>
<LocalPartitionID>1</LocalPartitionID><RemoteLogicalPartitionID>2</RemoteLogicalPartitionID>
<VirtualSlotNumber>11</VirtualSlotNumber><RemoteSlotNumber>7</RemoteSlotNumber>
<BackingDeviceName>work</BackingDeviceName></ServerAdapter>
<Storage><VirtualDisk><DiskName>work</DiskName><UniqueDeviceID>disk-one</UniqueDeviceID>
<VolumeGroup rel="related" href="{VG}"/></VirtualDisk></Storage>
<TargetDevice><LogicalVolumeVirtualTargetDevice><TargetName>vtscsi0</TargetName>
</LogicalVolumeVirtualTargetDevice></TargetDevice></VirtualSCSIMapping>"""
JOB_URL = "/rest/api/uom/jobs/J1"
JOB = entry("JobResponse", OTHER, "<JobID>J1</JobID><Status>RUNNING</Status>").replace(
    "<content>", f'<link rel="SELF" href="{JOB_URL}"/><content>'
)


def vios(mappings=""):
    return entry(
        "VirtualIOServer",
        VIOS,
        f"""
    <PartitionUUID>{VIOS}</PartitionUUID><PartitionName>vios</PartitionName>
    <PartitionID>1</PartitionID><PartitionType>Virtual IO Server</PartitionType>
    {PARENT}<VirtualSCSIMappings>{mappings}</VirtualSCSIMappings>""",
    )


def group(*disks):
    body = "".join(
        f"<VirtualDisk><DiskName>{name}</DiskName><UniqueDeviceID>{device}</UniqueDeviceID><DiskCapacity>2</DiskCapacity></VirtualDisk>"
        for name, device in disks
    )
    return entry(
        "VolumeGroup",
        GROUP,
        f"""<GroupName>group</GroupName>{PARENT}
    <AssociatedVirtualIOServer rel="related" href="{VIOS_PATH}"/>
    <VirtualDisks>{body}</VirtualDisks>""",
    )


LINK_ONLY_JOB = (
    JOB.partition("<JobResponse")[0]
    + f'<JobResponse xmlns="{UOM}" schemaVersion="V1_0"/></content></entry>'
)
