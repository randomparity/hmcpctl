"""Installed inventory and persisted-job contracts on a caller-owned session."""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import respx
from conftest import (
    LOGON_RESPONSE,
    assert_no_mutating_requests,
    captured_lpar_entry,
    captured_system_entry,
    live_fixture,
    live_response,
    mock_system_summaries,
)
from defusedxml import ElementTree as DET
from resource_uuid_cases import INVALID_UUIDS, MIXED, VALID_UUIDS
from ssh_streams import bounded_connection

from hmcpctl import api, xmlutil
from hmcpctl._api_submission import job_id_at
from hmcpctl.resource_identity import PartitionGuard, guarding_partitions

pytestmark = pytest.mark.asyncio

SYSTEM = "11111111-1111-4111-8111-111111111111"
LPAR = "22222222-2222-4222-8222-222222222222"
PROFILE = "33333333-3333-4333-8333-333333333333"
OFFLINE = "44444444-4444-4444-8444-444444444444"
FRAME = f"/rest/api/uom/ManagedSystem/{SYSTEM}"
PARTITION = f"/rest/api/uom/LogicalPartition/{LPAR}"
ATOM = "http://www.w3.org/2005/Atom"
UOM = "http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/"
STAMP = "[hmcpctl owner:dave created:2026-01-01] [caller a1]"


def client() -> api.HMCClient:
    config = api.HMCConfig.from_mapping(
        {
            "host": "hmc.test",
            "user": "test",
            "password": "test",  # pragma: allowlist secret -- offline mock login
            "verify_ssl": True,
        }
    )
    return api.HMCClient(config)


def feed(*entries: str) -> str:
    return f'<feed xmlns="{ATOM}">{"".join(entries)}</feed>'


def partition(extra: str = "") -> str:
    return captured_lpar_entry(LPAR, "web01", "running").replace(
        "</LogicalPartition>",
        f"""
    <Metadata><Atom><AtomID>{LPAR}</AtomID></Atom></Metadata>
    <AssociatedManagedSystem rel="related" href="https://hmc.test:443{FRAME}"/>
    {extra}</LogicalPartition>""",
    )


def fleet(router, extra: str = "") -> None:
    mock_system_summaries(
        router, (SYSTEM, "frame", "operating"), (OFFLINE, "off", "power off")
    )
    xml = feed(partition(extra))
    router.get(f"{FRAME}/LogicalPartition").respond(200, text=xml)
    router.get(PARTITION).respond(200, text=xml, headers={"ETag": "test"})


async def test_system_capacity_and_restored_job_share_one_session(mock_hmc):
    fleet(mock_hmc)
    mock_hmc.get(FRAME).respond(200, text=feed(captured_system_entry(SYSTEM, "frame")))
    path, response = live_response("rest-job-completed-ok")
    mock_hmc.get(path).mock(return_value=response)
    job_id = path.rsplit("/", 1)[-1]
    async with client() as hmc:
        online, offline = await api.list_systems(hmc)
        assert online.uuid == SYSTEM and online.name == "frame"
        assert online.raw["Resource"]
        assert (
            offline.state == "power off" and offline.profile_source == "not_applicable"
        )
        assert await api.list_systems(hmc, state="power off") == (offline,)
        assert await api.get_system(hmc, "frame") == online
        assert await api.get_system(hmc, "missing") is None
        assert await api.fetch_capacity_report(hmc) == (
            api.CapacitySummary(
                SYSTEM, "frame", 131072, 18624, 112448, 20, 2, 18, 1, 1
            ),
        )
        handle = {"job_id": job_id, "job_href": "https://other.test" + path}
        result = await api.wait_for_job(hmc, **handle)
        assert result == await api.get_job(hmc, **handle)
        assert (
            result.found and result.job_id == job_id and result.status == "COMPLETED_OK"
        )
        assert hmc.is_logged_on
    assert_no_mutating_requests(mock_hmc)
    assert [c.request.method for c in mock_hmc.calls if c.request.method != "GET"] == [
        "PUT",
        "DELETE",
    ]


@pytest.mark.parametrize("value", ["NaN", "inf", "-1", "bad"])
async def test_invalid_capacity(mock_hmc, value):
    fleet(mock_hmc)
    mock_hmc.get(FRAME).respond(
        200, text=feed(captured_system_entry(SYSTEM, "frame", available_proc=value))
    )
    async with client() as hmc:
        with pytest.raises(ValueError):
            await api.fetch_capacity_report(hmc)


async def test_fleet_scope_omissions_and_ownership(mock_hmc):
    fleet(mock_hmc, f"<Description>{STAMP}</Description>")
    mock_hmc.get(f"{FRAME}/VirtualIOServer").respond(
        200,
        text=feed(
            captured_lpar_entry(PROFILE, "vios01").replace(
                "LogicalPartition", "VirtualIOServer"
            )
        ),
    )
    omissions = (api.UnreadableSystem("off", OFFLINE, "power off", None),)
    async with client() as hmc:
        listing = await api.list_lpars(hmc, " ", state="running")
        assert listing.unreadable_systems == omissions
        (row,) = listing.entries
        assert (row.uuid, row.name, row.system_uuid, row.state) == (
            LPAR,
            "web01",
            SYSTEM,
            "running",
        )
        assert await api.list_lpars(
            hmc, "frame", "not activated"
        ) == api.ResourceListing((), ())
        vios = await api.list_vios(hmc)
        assert vios.unreadable_systems == omissions
        (row,) = vios.entries
        assert (row.uuid, row.name, row.system_uuid) == (PROFILE, "vios01", SYSTEM)
        assert await api.list_vios(hmc, SYSTEM, "running") == api.ResourceListing(
            (), ()
        )
        assert await api.list_lpar_ownership(hmc) == api.OwnershipListing(
            (
                api.OwnershipEntry(
                    "web01", LPAR, STAMP, True, "dave", False, "a1", SYSTEM
                ),
            ),
            omissions,
        )
        for operation in (api.list_vios, api.list_lpars):
            with pytest.raises(ValueError, match="state"):
                await operation(hmc, state="mysterious")


@pytest.mark.parametrize(
    ("description", "unparsed", "owner"),
    [
        ("free text", True, None),
        (STAMP + " [caller b2]", False, "dave"),
        ("[hmcpctl owner:first created:2026-01-01] " + STAMP, False, "first"),
        (
            "[hmcpctl owner:first created:2026-01-01] " + STAMP + " [caller c3]",
            False,
            "first",
        ),
        (STAMP + " " + STAMP, False, "dave"),
    ],
)
async def test_unverified_caller(mock_hmc, description, unparsed, owner):
    fleet(mock_hmc, f"<Description>{description}</Description>")
    async with client() as hmc:
        (entry,) = (await api.list_lpar_ownership(hmc, SYSTEM)).entries
        assert entry.description == description and entry.unparsed is unparsed
        assert entry.owner == owner and entry.caller_token is None


async def test_session_failure_is_not_an_omission(mock_hmc):
    fleet(mock_hmc)
    mock_hmc.get(f"{FRAME}/LogicalPartition").respond(401)
    async with client() as hmc:
        with pytest.raises(api.HMCError) as failure:
            await api.list_lpars(hmc)
        assert failure.value.status_code == 401


@pytest.mark.parametrize("status", [204, 404])
async def test_original_uuid_absence_observations(mock_hmc, status):
    mock_hmc.get(PARTITION).respond(status)
    mock_hmc.get(PARTITION + "/quick/PartitionState").respond(204)
    async with client() as hmc:
        assert await api.get_lpar_state(hmc, LPAR) == api.LparState(None)
        if status == 204:
            assert await api.get_lpar(hmc, LPAR) is None
        else:
            with pytest.raises(api.HMCError) as failure:
                await api.get_lpar(hmc, LPAR)
            assert failure.value.status_code == 404


def contained_profile(name, href=PARTITION, uuid=PROFILE):
    return f"""<entry xmlns="{ATOM}"><id>urn:uuid:{uuid}</id><content>
      <LogicalPartitionProfile xmlns="{UOM}" schemaVersion="V1_0">
      <Metadata><Atom><AtomID>{uuid}</AtomID><AtomCreated>created</AtomCreated></Atom></Metadata>
      <AssociatedPartition kb="ROR" href="https://hmc.test:443{href}"/>
      <ProfileName kb="CUR">{name}</ProfileName>
      <ProfileType kb="ROR">REG_LPAR_PROFILE_TYPE</ProfileType>
      <SettingID kb="ROO">17</SettingID>
      </LogicalPartitionProfile></content></entry>"""


def profile_detail(mock_hmc, case, path, xml):
    headers = {"ETag": "test"}
    if case == "dtd_detail":
        xml = "<!DOCTYPE entry>" + xml
    if case == "oversized_namespace":
        xml = xml.replace("<entry ", f'<entry xmlns:x="{"a" * 257}" ')
    if case == "bom_charset":
        headers["Content-Type"] = "application/atom+xml; charset=base64"
    if case == "detail_page":
        headers["Content-Range"] = "bytes 0-10/30"
    if case == "conflict":
        xml = xml.replace(f"<AtomID>{PROFILE}", f"<AtomID>{OFFLINE}")
    if case == "association":
        xml = xml.replace("/>", ">foreign</AssociatedPartition>")
    if case == "nested_content":
        xml = xml.replace("</entry>", "<info><content/></info></entry>")
    mock_hmc.get(f"{path}/{PROFILE}").respond(
        int(case) if case.isdigit() else 200,
        content=xml.encode("utf-16" if case in {"utf16", "bom_charset"} else "utf-8"),
        headers=headers,
    )


def secondary_parent(mock_hmc, case):
    if case.startswith("secondary"):
        extra = (
            partition()
            if case == "secondary_duplicate"
            else partition().replace(SYSTEM, OFFLINE)
        )
        mock_hmc.get(FRAME + "/LogicalPartition").respond(
            200, text=feed(partition(), extra)
        )
    if case == "no_parent":
        mock_hmc.get(FRAME + "/LogicalPartition").respond(
            200, text=feed(partition().replace(LPAR, PROFILE))
        )


@pytest.mark.parametrize(
    "case",
    [
        "contained",
        "unmatched",
        "foreign",
        "404",
        "401",
        "wrapped",
        "whitespace",
        "namespace",
        "partial",
        "count",
        "conflict",
        "detail_page",
        "204",
        "dtd_detail",
        "dtd_list",
        "oversized_namespace",
        "no_parent",
        "foreign_parent",
        "association",
        "nested_content",
        "utf16",
        "bom_charset",
        "deep",
        "depth_limit",
        "secondary_duplicate",
        "secondary_wrong",
    ],
)
@pytest.mark.parametrize("selector", [LPAR, "web01"])
async def test_default_profile_requires_independent_containment(
    mock_hmc, case, selector
):
    default = {"wrapped": "<text>saved</text>", "whitespace": " saved "}.get(
        case, "saved"
    )
    field = f"<DefaultProfileName>{default}</DefaultProfileName>"
    if case == "namespace":
        field = field.replace(
            "<DefaultProfileName>", '<DefaultProfileName xmlns="other">'
        )
    fleet(mock_hmc, field)
    mock_hmc.get(path__startswith="/rest/api/uom/LogicalPartition/search/").respond(
        200, text=feed(partition(field))
    )
    name = "other" if case == "unmatched" else "saved"
    href = PARTITION if case != "foreign" else PARTITION.replace(LPAR, OFFLINE)
    xml = contained_profile(name, href)
    path = PARTITION + "/LogicalPartitionProfile"
    markers = {
        "partial": '<link rel="next" href="?page=2"/>',
        "count": "<totalResults>2</totalResults>",
    }
    listed = xml
    if case in {"deep", "depth_limit"}:
        depth = 520 if case == "deep" else 129
        nested = "<n>" * depth + "<q/>" + "</n><n/>" * depth
        listed = xml.replace(
            "</LogicalPartitionProfile>", nested + "</LogicalPartitionProfile>"
        )
    if case == "foreign_parent":
        listed = xml.replace(
            "<AssociatedPartition ", '<AssociatedPartition xmlns="other" '
        ).replace(LPAR, OFFLINE)
    prefix = "<!DOCTYPE feed>" if case == "dtd_list" else ""
    mock_hmc.get(path).respond(200, text=prefix + feed(listed, markers.get(case, "")))
    secondary_parent(mock_hmc, case)
    profile_detail(mock_hmc, case, path, xml)
    async with client() as hmc:
        if case == "401":
            with pytest.raises(api.HMCError) as failure:
                await api.get_lpar(hmc, selector)
            assert failure.value.status_code == 401
            return
        row = await api.get_lpar(hmc, selector)
        assert row and row.system_uuid == SYSTEM and row.uuid == LPAR
        if case in {"contained", "utf16", "bom_charset"}:
            assert row.profile_source == "ok"
            assert row.default_profile == api.PartitionProfileIdentity(
                PROFILE, "saved", LPAR
            )
        else:
            assert row.profile_source == "unavailable" and row.default_profile is None


async def test_state_and_boot_order(mock_hmc):
    extra = """<BootListInformation><PendingBootString>pending</PendingBootString>
    <BootDeviceList>first</BootDeviceList><LastBootedDeviceString>last</LastBootedDeviceString>
    </BootListInformation>"""
    fleet(mock_hmc, extra)
    entry = partition(extra).replace("<entry>", f'<entry xmlns="{ATOM}">')
    mock_hmc.get(PARTITION).respond(200, text=entry)
    mock_hmc.get(PARTITION + "/quick/PartitionState").respond(200, text="running")
    async with client() as hmc:
        assert await api.get_lpar_state(
            hmc, LPAR, system_name_or_uuid=SYSTEM
        ) == api.LparState("running")
        assert await api.read_lpar_boot_order(
            hmc, LPAR, system_name_or_uuid=SYSTEM
        ) == api.BootOrder(LPAR, "web01", "pending", "first", "last")


async def test_ssh_reads_preserve_evidence_and_containment(mock_hmc, monkeypatch):
    fleet(mock_hmc)
    description = AsyncMock(return_value=STAMP)
    command = AsyncMock(
        return_value="lpar_name,time_stamp,refcode\nweb01,now,CA00E105\nweb01,then,ZZZZZZZZ\n"
    )
    monkeypatch.setattr("hmcpctl.ssh.profiles.run_hmc_command", description)
    monkeypatch.setattr("hmcpctl.ssh.refcodes.run_hmc_command", command)
    async with client() as hmc:
        with pytest.raises(ValueError):
            await api.get_lpar_description(hmc, PROFILE, system_name_or_uuid=SYSTEM)
        description.assert_not_called()
        assert await api.get_lpar_description(
            hmc, LPAR, system_name_or_uuid="frame"
        ) == api.LparDescription(STAMP)
        assert description.await_args.args[0] is hmc.config
        for count, error in ((True, TypeError), (0, ValueError), (101, ValueError)):
            with pytest.raises(error):
                await api.list_lpar_refcodes(
                    hmc, LPAR, count, system_name_or_uuid=SYSTEM
                )
        command.assert_not_called()
        known, unknown = await api.list_lpar_refcodes(
            hmc, LPAR, 2, system_name_or_uuid=SYSTEM
        )
        assert known.definition and isinstance(
            known.definition_source, api.RefcodeSource
        )
        assert isinstance(known.definition_source.pdf_pages, tuple)
        assert unknown == api.RefcodeObservation(
            "web01", "then", "ZZZZZZZZ", None, None
        )
        command.return_value = "lpar_name,time_stamp,refcode\n"
        assert await api.list_lpar_refcodes(hmc, LPAR, system_name_or_uuid=SYSTEM) == ()


async def test_handle_checks_precede_falsey_factory(mock_hmc):
    class Factory:
        def __bool__(self):
            return False

        def __call__(self):
            raise RuntimeError("custom schedule")

    async with client() as hmc:
        for segment in ("..", "%2e"):
            with pytest.raises((api.HMCError, ValueError)):
                await api.wait_for_job(
                    hmc,
                    "abc",
                    job_href="/rest/api/uom/jobs/" + segment,
                    polling_factory=Factory(),
                )
        with pytest.raises(RuntimeError, match="custom schedule"):
            await api.wait_for_job(hmc, "abc", polling_factory=Factory())


async def test_job_response_requires_identity(mock_hmc):
    xml = feed(
        f'<entry><content><Job xmlns="{UOM}"><Status>COMPLETED_OK</Status></Job></content></entry>'
    )
    mock_hmc.get("/rest/api/uom/jobs/abc").respond(200, text=xml)
    async with client() as hmc:
        for operation in (api.get_job, api.wait_for_job):
            with pytest.raises(api.HMCError):
                await operation(hmc, "abc")


async def test_empty_fleet_does_not_establish_capacity(mock_hmc):
    mock_system_summaries(mock_hmc)
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await api.fetch_capacity_report(hmc)


async def test_partition_and_parent_must_agree_with_scope(mock_hmc):
    fleet(mock_hmc)
    async with client() as hmc:
        row = await api.get_lpar(hmc, LPAR, system_name_or_uuid=SYSTEM)
        assert (
            row and row.default_profile is None and row.profile_source == "unavailable"
        )
        for body in (
            partition().replace(LPAR, PROFILE),
            partition().replace(SYSTEM, OFFLINE),
        ):
            mock_hmc.get(PARTITION).respond(200, text=feed(body))
            with pytest.raises(api.HMCError):
                await api.get_lpar(hmc, LPAR, system_name_or_uuid=SYSTEM)


async def test_unreadable_or_unscoped_ssh_identity(mock_hmc, monkeypatch):
    monkeypatch.setattr(
        "hmcpctl.ssh.profiles.run_hmc_command", AsyncMock(return_value="wrong")
    )
    fleet(mock_hmc)
    mock_hmc.get(PARTITION).respond(204)
    async with client() as hmc:
        for system in ("  ", SYSTEM):
            with pytest.raises(ValueError):
                await api.get_lpar_description(hmc, LPAR, system_name_or_uuid=system)


async def test_invalid_job_response_identity(mock_hmc):
    xml = feed(
        f'<entry><content><Job xmlns="{UOM}"><JobID>bad/id</JobID>'
        "<Status>COMPLETED_OK</Status></Job></content></entry>"
    )
    mock_hmc.get("/rest/api/uom/jobs/abc").respond(200, text=xml)
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await api.get_job(hmc, "abc")


async def test_ssh_read_refuses_foreign_partition_detail(mock_hmc, monkeypatch):
    fleet(mock_hmc)
    mock_hmc.get(PARTITION).respond(200, text=feed(partition().replace(LPAR, PROFILE)))
    description = AsyncMock(return_value="wrong")
    monkeypatch.setattr("hmcpctl.ssh.profiles.run_hmc_command", description)
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await api.get_lpar_description(hmc, LPAR, system_name_or_uuid=SYSTEM)
    description.assert_not_called()


async def test_ambiguous_description_is_not_an_owner(mock_hmc):
    fleet(
        mock_hmc, f"<Description>{STAMP}</Description><Description>free</Description>"
    )
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await api.list_lpar_ownership(hmc)


@pytest.mark.parametrize(
    "operation", [api.list_systems, api.get_system, api.fetch_capacity_report]
)
async def test_foreign_managed_system(mock_hmc, operation):
    fleet(mock_hmc)
    mock_hmc.get(FRAME).respond(200, text=feed(captured_system_entry(OFFLINE, "off")))
    args = (SYSTEM,) if operation is api.get_system else ()
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await operation(hmc, *args)


@pytest.mark.parametrize(
    "operation", [api.list_systems, api.get_system, api.fetch_capacity_report]
)
@pytest.mark.parametrize("reply", [(204, ""), (200, ""), (200, feed())])
async def test_empty_detail_of_an_operating_system_raises(mock_hmc, operation, reply):
    fleet(mock_hmc)
    status, text = reply
    mock_hmc.get(FRAME).respond(status, text=text)
    args = (SYSTEM,) if operation is api.get_system else ()
    async with client() as hmc:
        with pytest.raises(
            api.HMCError, match=f"{SYSTEM}.*empty detail reply.*Refresh inventory"
        ):
            await operation(hmc, *args)


@pytest.mark.parametrize("state", ["power off", "no connection"])
async def test_system_that_is_not_operating_stays_sparse(mock_hmc, state):
    mock_system_summaries(mock_hmc, (SYSTEM, "frame", state))
    detail = mock_hmc.get(FRAME).respond(204)
    async with client() as hmc:
        (listed,) = await api.list_systems(hmc)
        assert listed == await api.get_system(hmc, SYSTEM)
    assert (listed.uuid, listed.name, listed.state) == (SYSTEM, "frame", state)
    assert not detail.called


async def test_capacity_normalizes_attributes(mock_hmc):
    fleet(mock_hmc)
    xml = captured_system_entry(SYSTEM, "frame").replace(
        "<SystemName>", '<SystemName ksv="v1">'
    )
    mock_hmc.get(FRAME).respond(200, text=feed(xml))
    part = partition().replace("<PartitionState>", '<PartitionState ksv="v1">')
    mock_hmc.get(FRAME + "/LogicalPartition").respond(200, text=feed(part))
    async with client() as hmc:
        (result,) = await api.fetch_capacity_report(hmc)
        assert (result.system_name, result.running_lpars) == ("frame", 1)


@pytest.mark.parametrize("case", ["header", "next", "offset"])
@pytest.mark.parametrize(
    "operation", [api.list_lpars, api.list_vios, api.list_lpar_ownership]
)
async def test_partial_partition_inventory(mock_hmc, operation, case):
    kind = "VirtualIOServer" if operation is api.list_vios else "LogicalPartition"
    member = partition().replace("LogicalPartition", kind)
    markers = {
        "header": "",
        "next": '<link rel="next" href="?page=2"/>',
        "offset": "<startIndex>2</startIndex>",
    }
    headers = {"Link": '<?page=2>; rel="next"'} if case == "header" else {}
    mock_hmc.get(f"{FRAME}/{kind}").respond(
        200, text=feed(markers[case], member), headers=headers
    )
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await operation(hmc, SYSTEM)


@pytest.mark.parametrize("value", VALID_UUIDS + INVALID_UUIDS)
async def test_identity_requires_valid_corroboration(mock_hmc, value):
    fleet(mock_hmc)
    expected = value.lower() if value in VALID_UUIDS else MIXED
    row = partition(f"<PartitionUUID>{value}</PartitionUUID>").replace(LPAR, expected)
    mock_hmc.get(FRAME + "/LogicalPartition").respond(200, text=feed(row))
    async with client() as hmc:
        if value in VALID_UUIDS:
            listing = await api.list_lpars(hmc, SYSTEM)
            assert listing.entries[0].uuid == expected
        else:
            with pytest.raises(api.HMCError):
                await api.list_lpars(hmc, SYSTEM)


@pytest.mark.parametrize("case", ["partition", "atom", "scalar"])
async def test_identity_conflict_precedes_ownership(mock_hmc, case):
    row = partition(f"<Description>{STAMP}</Description>")
    if case == "partition":
        row = partition(f"<PartitionUUID>{PROFILE}</PartitionUUID>")
    elif case == "atom":
        row = row.replace(f"<AtomID>{LPAR}", f"<AtomID>{PROFILE}")
    else:
        row = f'''<entry><id>{LPAR}</id><content>
          <LogicalPartition xmlns="{UOM}">broken</LogicalPartition></content></entry>'''
    mock_hmc.get(FRAME + "/LogicalPartition").respond(200, text=feed(row))
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await api.list_lpar_ownership(hmc, SYSTEM)


@pytest.mark.parametrize("operation", [api.get_lpar, api.get_lpar_state])
async def test_unscoped_name_must_match_before_detail_or_state(mock_hmc, operation):
    mock_hmc.get(path__startswith="/rest/api/uom/LogicalPartition/search/").respond(
        200, text=feed(partition())
    )
    quick = mock_hmc.get(PARTITION + "/quick/PartitionState").respond(
        200, text="running"
    )
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await operation(hmc, "other")
    assert not quick.called


@pytest.mark.parametrize(
    "operation", [api.get_lpar, api.get_lpar_state, api.get_lpar_description]
)
async def test_scoped_name_refuses_partial_or_contradictory_selection(
    mock_hmc, operation, monkeypatch
):
    monkeypatch.setattr(
        "hmcpctl.ssh.profiles.run_hmc_command", AsyncMock(return_value="wrong")
    )
    fleet(mock_hmc)
    body = partition(f"<PartitionUUID>{PROFILE}</PartitionUUID>")
    mock_hmc.get(FRAME + "/LogicalPartition").respond(200, text=feed(body))
    mock_hmc.get(PARTITION + "/quick/PartitionState").respond(200, text="running")
    async with client() as hmc:
        with pytest.raises(api.HMCError, match="Conflicting inventory identity"):
            await operation(hmc, "web01", system_name_or_uuid=SYSTEM)


@pytest.mark.parametrize("selector", [LPAR, "web01"])
async def test_scoped_lookup_matches_exactly_one_row(mock_hmc, selector):
    fleet(mock_hmc)
    mock_hmc.get(PARTITION + "/quick/PartitionState").respond(200, text="running")
    async with client() as hmc:
        detail = await api.get_lpar(hmc, selector, system_name_or_uuid=SYSTEM)
        assert detail and detail.uuid == LPAR and detail.profile_source == "unavailable"
        assert await api.get_lpar_state(
            hmc, selector, system_name_or_uuid=SYSTEM
        ) == api.LparState("running")
        assert await api.get_lpar(hmc, "other", system_name_or_uuid=SYSTEM) is None
        with pytest.raises(api.ResourceNotFoundError):
            await api.get_lpar_state(hmc, "other", system_name_or_uuid=SYSTEM)
        mock_hmc.get(FRAME + "/LogicalPartition").respond(
            200, text=feed(partition(), partition())
        )
        with pytest.raises((api.HMCError, ValueError)):
            await api.get_lpar(hmc, selector, system_name_or_uuid=SYSTEM)


@pytest.mark.parametrize("operation", [api.get_job, api.wait_for_job])
async def test_job_href_must_be_replayable(mock_hmc, operation):
    entry = f"""<entry><link rel="SELF" href="/rest/api/uom/LogicalPartition/abc"/>
      <content><Job xmlns="{UOM}"><Status>COMPLETED_OK</Status></Job></content></entry>"""
    path = "/rest/api/uom/jobs/abc"
    mock_hmc.get(path).respond(200, text=feed(entry))
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await operation(hmc, "abc")
        mock_hmc.get(path).respond(
            200, text=feed(entry.replace("LogicalPartition", "jobs"))
        )
        outcome = await operation(hmc, "abc")
        assert outcome.job_href == path and outcome.job_id == "abc"
        assert await operation(hmc, "abc", job_href=outcome.job_href) == outcome


async def test_wait_requires_identity_on_every_read(mock_hmc):
    unknown = f'<entry><content><Job xmlns="{UOM}"><Status>RUNNING</Status></Job></content></entry>'
    done = unknown.replace("<Status>RUNNING", "<JobID>abc</JobID><Status>COMPLETED_OK")
    route = mock_hmc.get("/rest/api/uom/jobs/abc").mock(
        side_effect=[httpx.Response(200, text=feed(row)) for row in (unknown, done)]
    )
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await api.wait_for_job(
                hmc, "abc", polling_factory=lambda: api.PollSchedule(3, 1)
            )
    assert route.call_count == 1


@pytest.mark.parametrize("operation", [api.get_job, api.wait_for_job])
@pytest.mark.parametrize("stale", [True, False])
async def test_fingerprint_failure_is_never_absence(mock_hmc, operation, stale):
    link = "/rest/api/templates/jobs/abc" if stale else None
    if link:
        mock_hmc.get(link).respond(404)
    failure = api.HMCTLSFingerprintError("Certificate fingerprint differs")
    route = mock_hmc.get("/rest/api/uom/jobs/abc").mock(side_effect=failure)
    async with client() as hmc:
        with pytest.raises(api.HMCTLSFingerprintError) as caught:
            await operation(hmc, "abc", job_href=link)
    assert caught.value is failure and route.call_count == 1


@pytest.mark.parametrize("operation", [api.get_job, api.wait_for_job])
@pytest.mark.parametrize(
    "case", ["foreign", "duplicate_id", "duplicate_status", "attributed"]
)
async def test_job_evidence_precedes_poll_classification(mock_hmc, operation, case):
    path, response = live_response("rest-job-completed-ok")
    job_id = path.rsplit("/", 1)[-1]
    body = response.text
    if case == "foreign":
        body = body.replace("JobResponse", "LogicalPartition")
    elif case == "duplicate_id":
        body = body.replace("</JobID>", "</JobID><JobID>different</JobID>")
    elif case == "duplicate_status":
        body = body.replace("</Status>", "</Status><Status>RUNNING</Status>")
    else:
        for field in ("JobID", "Status"):
            body = body.replace(f"<{field} ", f'<{field} ksv="V1_0" ')
    mock_hmc.get(path).respond(200, text=body)
    options = (
        {"polling_factory": lambda: api.PollSchedule(0, 1)}
        if operation is api.wait_for_job
        else {}
    )
    async with client() as hmc:
        if case != "attributed":
            with pytest.raises(api.HMCError):
                await operation(hmc, job_id, **options)
            return
        result = await operation(hmc, job_id, **options)
        assert (
            result.job_id == job_id
            and result.status == "COMPLETED_OK"
            and not result.timed_out
        )
        assert result.job["Resource"]["JobID"]["text"] == job_id


@pytest.mark.parametrize("operation", [api.get_lpar, api.get_lpar_state])
async def test_name_selection_requires_complete_search(mock_hmc, operation):
    mock_hmc.get(path__startswith="/rest/api/uom/LogicalPartition/search/").respond(
        200, text=feed('<link rel="next" href="?page=2"/>', partition())
    )
    quick = mock_hmc.get(PARTITION + "/quick/PartitionState").respond(
        200, text="running"
    )
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await operation(hmc, "web01")
    assert not quick.called


async def test_complete_search_and_provable_absence(mock_hmc):
    path = "/rest/api/uom/LogicalPartition/search/(PartitionName==web01)"
    mock_hmc.get(path).respond(200, text=feed(partition()))
    async with client() as hmc:
        result = await api.get_lpar(hmc, "web01")
        assert result and result.uuid == LPAR and result.system_uuid == SYSTEM
        mock_hmc.get(path).respond(204)
        mock_system_summaries(mock_hmc, (SYSTEM, "frame", "operating"))
        assert await api.get_lpar(hmc, "web01") is None
        mock_system_summaries(mock_hmc, (SYSTEM, "frame", "power off"))
        with pytest.raises(api.HMCError):
            await api.get_lpar(hmc, "web01")


@pytest.mark.parametrize("kind", ["LogicalPartition", "VirtualIOServer"])
@pytest.mark.parametrize("damaged", ["parent", "entry", "feed"])
async def test_only_vios_rows_refuse_a_damaged_link(mock_hmc, kind, damaged):
    """Partition links are outside the volume group link check (#2511)."""
    path = f"{FRAME}/{kind}"
    self_link = f'<link rel="SELF" href="/rest/api/uom/{kind}/{LPAR}"/>'
    row = partition().replace("LogicalPartition", kind)
    row = row.replace("<entry>", "<entry>" + self_link)
    page = f'<link rel="SELF" href="{path}"/>'
    if damaged == "parent":
        row = row.replace("/uom/ManagedSystem", "/uom/Managed&#9;System")
    elif damaged == "entry":
        row = row.replace(self_link, self_link.replace("/uom/", "/uom/&#10;"))
    else:
        page = page.replace("/uom/", "/uom/&#13;")
    mock_hmc.get(path).respond(200, text=feed(page, row))
    operation = api.list_vios if kind == "VirtualIOServer" else api.list_lpars
    async with client() as hmc:
        if kind == "VirtualIOServer":
            with pytest.raises(api.HMCError):
                await operation(hmc, SYSTEM)
        else:
            [observed] = (await operation(hmc, SYSTEM)).entries
            assert observed.uuid == LPAR and observed.system_uuid == SYSTEM


@pytest.mark.parametrize(
    ("link", "job_id"), [("jobs/\t1", "1"), ("\njobs/1", "1"), ("jobs/job 1", "job 1")]
)
async def test_job_link_is_not_held_to_the_volume_group_rule(link, job_id):
    href = f"https://hmc.test/rest/api/uom/{link}"
    assert job_id_at("https://hmc.test:443", href) == job_id


@pytest.mark.parametrize(
    "operation", [api.list_lpars, api.list_vios, api.list_lpar_ownership]
)
@pytest.mark.parametrize(
    "case",
    ["duplicate", "foreign", "namespace", "payload", "metadata", "base", "parent"],
)
async def test_partition_identity_in_original_entry(mock_hmc, case, operation):
    kind = "VirtualIOServer" if operation is api.list_vios else "LogicalPartition"
    row = partition().replace("LogicalPartition", kind)
    if case == "duplicate":
        row = row.replace("<entry>", f"<entry><id>urn:uuid:{PROFILE}</id>")
    elif case == "foreign":
        row = row.replace("https://hmc.test", "https://elsewhere.test")
    elif case == "namespace":
        row = row.replace("<id>", '<id xmlns="urn:other">')
    elif case == "metadata":
        row = row.replace(
            f"</{kind}>",
            f"<Metadata><Atom><AtomID>{PROFILE}</AtomID></Atom></Metadata></{kind}>",
        )
    elif case == "base":
        row = row.replace("<entry>", '<entry xml:base="https://other.test">')
    elif case == "parent":
        row = row.replace(
            '<AssociatedManagedSystem rel="related"',
            '<AssociatedManagedSystem rel="wrong"',
        )
    else:
        row = row.replace("</content>", "<Other/></content>")
    mock_hmc.get(f"{FRAME}/{kind}").respond(200, text=feed(row))
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await operation(hmc, SYSTEM)


@pytest.mark.parametrize(
    ("operation", "fixture"),
    [
        (api.list_lpars, "rest-lpar-feed-per-system"),
        (api.list_vios, "rest-ms-vios-feed-media"),
    ],
)
async def test_partition_feed_capture(mock_hmc, operation, fixture):
    captured = live_fixture(fixture)
    path = captured["path"]
    mock_hmc.get(path).respond(200, text=captured["body"])
    async with client() as hmc:
        result = await operation(hmc, path.split("/")[-2])
        assert result.entries


@pytest.mark.parametrize(
    "case",
    ["wrong_uuid", "wrong_system", "pending_system", "kind", "name", "partition_uuid"],
)
async def test_boot_order_rejects_mixed_identity(mock_hmc, case):
    fleet(mock_hmc)
    boot = "<BootListInformation><PendingBootString>p</PendingBootString><BootDeviceList>first</BootDeviceList></BootListInformation>"
    entry = partition(boot).replace("<entry>", f'<entry xmlns="{ATOM}">')
    advanced = entry
    pending = entry
    if case == "wrong_uuid":
        advanced = entry.replace(LPAR, PROFILE).replace("first", "foreign")
    elif case == "wrong_system":
        advanced = entry.replace(SYSTEM, OFFLINE)
    elif case == "pending_system":
        pending = entry.replace(SYSTEM, OFFLINE)
    elif case == "kind":
        advanced = entry.replace("LogicalPartition", "VirtualIOServer")
    elif case == "name":
        advanced = pending = entry.replace("web01", "renamed")
    else:
        pending = entry.replace(
            "</LogicalPartition>",
            f"<PartitionUUID>{PROFILE}</PartitionUUID></LogicalPartition>",
        )
    mock_hmc.get(PARTITION).mock(
        side_effect=[
            httpx.Response(200, text=advanced),
            httpx.Response(200, text=pending),
        ]
    )
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await api.read_lpar_boot_order(hmc, "web01", system_name_or_uuid=SYSTEM)


@pytest.mark.parametrize("operation", [api.get_job, api.wait_for_job])
@pytest.mark.parametrize("fallback", [True, False])
@pytest.mark.parametrize(
    "case", ["entries", "content", "status", "identifier", "page", "header", "extra"]
)
async def test_job_envelope_before_projection(mock_hmc, operation, fallback, case):
    path = "/rest/api/uom/jobs/abc"
    link = "/rest/api/templates/jobs/abc" if fallback else None
    if link:
        mock_hmc.get(link).respond(404)
    data = f'<Job xmlns="{UOM}"><JobID>abc</JobID><Status>COMPLETED_OK</Status></Job>'
    entry = f"<entry><id>abc</id><content>{data}</content></entry>"
    other = entry.replace("COMPLETED_OK", "RUNNING")
    bodies = {
        "entries": feed(entry, other),
        "content": feed(
            entry.replace(
                "<content>",
                f"<content>{data.replace('COMPLETED_OK', 'RUNNING')}</content><content>",
            )
        ),
        "status": feed(
            entry.replace(
                ">COMPLETED_OK<", "><text>COMPLETED_OK</text><Status>RUNNING</Status><"
            )
        ),
        "identifier": feed(
            entry.replace("<JobID>abc", "<JobID><text>abc</text><JobID>other</JobID>")
        ),
        "page": feed(entry, '<link rel="next" href="?next"/>'),
        "header": feed(entry),
        "extra": feed(entry.replace("</content>", f"{data}</content>")),
    }
    headers = {"Content-Range": "bytes 0-10/40"} if case == "header" else {}
    mock_hmc.get(path).respond(200, text=bodies[case], headers=headers)
    options = (
        {"polling_factory": lambda: api.PollSchedule(0, 1)}
        if operation is api.wait_for_job
        else {}
    )
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await operation(hmc, "abc", job_href=link, **options)


async def test_job_empty_feed_and_bare_resource(mock_hmc):
    path = "/rest/api/uom/jobs/abc"
    mock_hmc.get(path).respond(200, text=feed())
    async with client() as hmc:
        assert not (await api.get_job(hmc, "abc")).found
        bare = f'<Job xmlns="{UOM}"><JobID>abc</JobID><Status>RUNNING</Status></Job>'
        mock_hmc.get(path).respond(200, text=bare)
        assert (await api.get_job(hmc, "abc")).status == "RUNNING"


@pytest.mark.parametrize("case", ["link", "range", "field", "duplicate"])
async def test_incomplete_parent_feed_never_proves_coverage(mock_hmc, case):
    fleet(mock_hmc)
    row = f'{{"UUID":"{SYSTEM}","SystemName":"frame","State":"operating"}}'
    headers = {
        "link": {"Link": "<?page=2>; rel=next"},
        "range": {"Content-Range": "bytes 0-10/30"},
    }
    body = {
        "field": row.replace("{", '{"UUID":"x",'),
        "duplicate": row + "," + row,
    }.get(case, row)
    mock_hmc.get("/rest/api/uom/ManagedSystem/quick/All").respond(
        200, text=f"[{body}]", headers=headers.get(case, {})
    )
    mock_hmc.get(path__startswith="/rest/api/uom/LogicalPartition/search/").respond(204)
    async with client() as hmc:
        for operation, args in [
            (api.list_lpars, ()),
            (api.list_vios, ()),
            (api.list_lpar_ownership, ()),
            (api.list_systems, ()),
            (api.fetch_capacity_report, ()),
            (api.get_system, ("frame",)),
            (api.get_lpar, ("missing",)),
            (api.list_lpars, ("frame",)),
        ]:
            with pytest.raises(api.HMCError):
                await operation(hmc, *args)


@pytest.mark.parametrize(
    "operation", [api.get_lpar, api.get_lpar_description, api.list_lpar_refcodes]
)
@pytest.mark.parametrize("case", ["kind", "parent", "self", "multiple", "wrong_name"])
async def test_checked_detail_precedes_ssh(mock_hmc, monkeypatch, operation, case):
    fleet(mock_hmc)
    command = AsyncMock(return_value="")
    for module in ("profiles", "refcodes"):
        monkeypatch.setattr(f"hmcpctl.ssh.{module}.run_hmc_command", command)
    row = partition()
    changes = {
        "kind": row.replace("LogicalPartition", "VirtualIOServer"),
        "parent": row.replace(
            "<entry>",
            f'<entry><link rel="SELF" href="/rest/api/uom/ManagedSystem/{OFFLINE}/LogicalPartition/{LPAR}"/>',
        ),
        "self": row.replace(
            "<entry>", f'<entry><link rel="SELF" href="https://other.test{PARTITION}"/>'
        ),
        "multiple": row + row.replace(LPAR, PROFILE),
        "wrong_name": row.replace("web01", "web02"),
    }
    mock_hmc.get(PARTITION).respond(200, text=feed(changes[case]))
    selector = LPAR if operation is api.get_lpar else "web01"
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await operation(hmc, selector, system_name_or_uuid=SYSTEM)
    command.assert_not_awaited()


@pytest.mark.parametrize("operation", [api.list_lpars, api.list_vios, api.get_lpar])
async def test_self_link_origin_before_selection(mock_hmc, operation):
    kind = "VirtualIOServer" if operation is api.list_vios else "LogicalPartition"
    row = partition().replace("LogicalPartition", kind)
    row = row.replace(
        "<entry>",
        f'<entry><link rel="SELF" href="https://other.test{FRAME}/{kind}/{LPAR}"/>',
    )
    selector = SYSTEM
    if operation is api.get_lpar:
        selector = "web01"
        mock_hmc.get(path__startswith="/rest/api/uom/LogicalPartition/search/").respond(
            200, text=feed(row)
        )
    else:
        mock_hmc.get(f"{FRAME}/{kind}").respond(200, text=feed(row))
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await operation(hmc, selector)


@pytest.mark.parametrize("bare", [False, True])
async def test_pending_boot_identity_in_original_envelope(mock_hmc, bare):
    fleet(mock_hmc)
    extra = "<BootListInformation><PendingBootString>p</PendingBootString></BootListInformation>"
    entry = partition(extra).replace("<entry>", f'<entry xmlns="{ATOM}">')
    pending = entry.replace(f"urn:uuid:{LPAR}", f"urn:uuid:{PROFILE}")
    if bare:
        pending = pending.split('uom+xml">')[1].split("</content>")[0]
    mock_hmc.get(PARTITION).mock(
        side_effect=[httpx.Response(200, text=entry), httpx.Response(200, text=pending)]
    )
    async with client() as hmc:
        if bare:
            assert (
                await api.read_lpar_boot_order(hmc, LPAR, system_name_or_uuid=SYSTEM)
            ).pending_boot_string == "p"
        else:
            with pytest.raises(api.HMCError):
                await api.read_lpar_boot_order(hmc, LPAR, system_name_or_uuid=SYSTEM)


async def test_named_ssh_requires_unique_partition_for_uuid(mock_hmc, monkeypatch):
    fleet(mock_hmc)
    command = AsyncMock(return_value="")
    monkeypatch.setattr("hmcpctl.ssh.profiles.run_hmc_command", command)
    mock_hmc.get(f"{FRAME}/LogicalPartition").respond(
        200, text=feed(partition(), partition().replace(LPAR, PROFILE))
    )
    async with client() as hmc:
        with pytest.raises(api.HMCError, match="ambiguous"):
            await api.get_lpar_description(hmc, LPAR, system_name_or_uuid=SYSTEM)
    command.assert_not_awaited()


async def test_distinct_system_kind(mock_hmc):
    fleet(mock_hmc)
    body = captured_system_entry(SYSTEM, "frame").replace(
        "ManagedSystem", "VirtualIOServer"
    )
    mock_hmc.get(FRAME).respond(200, text=feed(body))
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await api.get_system(hmc, SYSTEM)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("operation", [api.get_job, api.wait_for_job])
@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize(
    "other",
    [
        "/rest/api/uom/jobs/other",
        "other",
        "nulljobs/other",
        "nulljobs%2Fabc",
        "nulljobs/abc",
        " /rest/api/uom/jobs/abc",
    ],
)
async def test_competing_job_paths(mock_hmc, reverse, operation, stale, other):
    path = "/rest/api/uom/jobs/abc"
    order = (other, path) if reverse else (path, other)
    links = "".join(f'<link rel="SELF" href="{href}"/>' for href in order)
    body = feed(
        f'<entry>{links}<content><Job xmlns="{UOM}"><Status>COMPLETED_OK</Status></Job></content></entry>'
    )
    mock_hmc.get(path).respond(200, text=body)
    link = "/rest/api/templates/jobs/abc" if stale else None
    if link:
        mock_hmc.get(link).respond(404)
    async with client() as hmc:
        if other == "nulljobs/abc":
            outcome = await operation(hmc, "abc", job_href=link)
            assert outcome.job_id == "abc" and outcome.job_href == path
        else:
            with pytest.raises(api.HMCError):
                await operation(hmc, "abc", job_href=link)


@pytest.mark.parametrize("target", ["abc", "other"])
async def test_relative_self_without_rooted_link_needs_matching_job_id(
    mock_hmc, target
):
    body = feed(
        f'<entry><link rel="SELF" href="nulljobs/{target}"/><content>'
        f'<Job xmlns="{UOM}"><JobID>abc</JobID><Status>COMPLETED_OK</Status></Job></content></entry>'
    )
    mock_hmc.get("/rest/api/uom/jobs/abc").respond(200, text=body)
    async with client() as hmc:
        if target == "abc":
            assert (await api.get_job(hmc, "abc")).job_href is None
        else:
            with pytest.raises(api.HMCError):
                await api.get_job(hmc, "abc")


@pytest.mark.parametrize("case", ["description", "attr", "parent", "state", "padding"])
async def test_original_partition_fields(mock_hmc, case):
    field = {
        "description": f"<Description>other<text>{STAMP}</text></Description>",
        "attr": f'<Description text="{STAMP}"/>',
    }.get(case, "")
    row = partition(field)
    if case == "parent":
        row = row.replace(
            'href="https://hmc.test:443',
            f'href="{FRAME.replace(SYSTEM, OFFLINE)}" xmlns:x="other" x:href="https://hmc.test:443',
        )
    if case == "padding":
        row = row.replace("web01", " web01 ")
    if case == "state":
        row = row.replace("running", "<text>running</text>")
    mock_hmc.get(FRAME + "/LogicalPartition").respond(200, text=feed(row))
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await api.list_lpar_ownership(hmc, SYSTEM)


@pytest.mark.parametrize("case", ["multiple", "ids", "self", "capacity", "padding"])
async def test_original_system_evidence(mock_hmc, case):
    fleet(mock_hmc)
    row = captured_system_entry(SYSTEM, "frame")
    if case == "multiple":
        row += row.replace(SYSTEM, OFFLINE)
    elif case == "padding":
        row = row.replace(">frame<", "> frame <")
    elif case == "capacity":
        row = row.replace(">131072<", "><text>131072</text><")
    elif case == "ids":
        row = row.replace("<entry>", f"<entry><id>{OFFLINE}</id>")
    else:
        row = row.replace(
            "<entry>",
            f'<entry><link rel="SELF" href="{FRAME.replace(SYSTEM, OFFLINE)}"/>',
        )
    mock_hmc.get(FRAME).respond(200, text=feed(row))
    async with client() as hmc:
        with pytest.raises((api.HMCError, ValueError)):
            await api.fetch_capacity_report(hmc)


@pytest.mark.parametrize("case", ["summary", "search", "valid", "multiple"])
async def test_hardware_property_recovery(mock_hmc, case):
    summary = [{"UUID": SYSTEM, "SystemName": "frame", "State": "operating"}]
    mock_hmc.get("/rest/api/uom/ManagedSystem/quick/All").mock(
        side_effect=[
            httpx.Response(200, json=summary),
            httpx.Response(401 if case == "summary" else 200, json=summary),
        ]
    )
    mock_hmc.get(FRAME).respond(500, text="Nested path contains null property")
    row = captured_system_entry(SYSTEM, "frame")
    mock_hmc.get(path__startswith="/rest/api/uom/ManagedSystem/search/").respond(
        401 if case == "search" else 200,
        text=feed(row, row if case == "multiple" else ""),
    )
    async with client() as hmc:
        if case == "valid":
            assert (await api.get_system(hmc, SYSTEM)).uuid == SYSTEM
        else:
            with pytest.raises(api.HMCError) as error:
                await api.get_system(hmc, SYSTEM)
            if case != "multiple":
                assert error.value.status_code == 401


@pytest.mark.parametrize("selector,scope", [(LPAR, None), ("web01", SYSTEM)])
@pytest.mark.parametrize("status,value", [(200, "running"), (204, "")])
async def test_checked_quick_state(mock_hmc, selector, scope, status, value):
    fleet(mock_hmc)
    path = PARTITION + "/quick/PartitionState"
    mock_hmc.get(path).respond(
        status, text=value, headers={"Content-Range": "bytes 10-16/17"}
    )
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await api.get_lpar_state(hmc, selector, system_name_or_uuid=scope)
        mock_hmc.get(path).respond(status, text='"running"' if value else "")
        result = await api.get_lpar_state(hmc, selector, system_name_or_uuid=scope)
        assert result.value == (value or None)


@pytest.mark.parametrize("field", ["UUID", "SystemName", "State"])
async def test_sparse_summary_never_invents_xml_scalars(mock_hmc, field):
    row = {"UUID": SYSTEM, "State": "power off", "SystemName": "test"}
    row[field] = {"text": row[field]}
    mock_hmc.get("/rest/api/uom/ManagedSystem/quick/All").respond(200, json=[row])
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await api.list_systems(hmc)


async def test_annotated_boot_and_description(mock_hmc):
    fields = """<Description ksv="V1"/>
    <BootListInformation><PendingBootString ksv="V1">pending</PendingBootString>
    <BootDeviceList ksv="V1">first</BootDeviceList>
    <LastBootedDeviceString ksv="V1">last</LastBootedDeviceString></BootListInformation>"""
    fleet(mock_hmc, fields)
    row = partition(fields).replace("<PartitionName>", '<PartitionName ksv="V1">')
    mock_hmc.get(PARTITION).respond(200, text=feed(row))
    async with client() as hmc:
        assert await api.read_lpar_boot_order(
            hmc, LPAR, system_name_or_uuid=SYSTEM
        ) == api.BootOrder(LPAR, "web01", "pending", "first", "last")
        (owner,) = (await api.list_lpar_ownership(hmc, SYSTEM)).entries
        assert owner.description == "" and owner.unparsed and owner.caller_token is None


@pytest.mark.parametrize(
    "operation", [api.get_lpar_description, api.list_lpar_refcodes]
)
@pytest.mark.parametrize("lengths", [(1048577, 0), (0, 1048577), (524288, 524289)])
async def test_ssh_overflow(mock_hmc, monkeypatch, operation, lengths):
    fleet(mock_hmc)
    conn, _ = bounded_connection(monkeypatch, b"x" * lengths[0], b"y" * lengths[1])
    async with client() as hmc:
        with pytest.raises(api.HMCCLIError, match="exceeded 1048576 output bytes"):
            await operation(hmc, LPAR, system_name_or_uuid=SYSTEM)
        conn.abort.assert_called_once()


async def test_partition_guard_precedes_state_read(mock_hmc):
    def refuse(uuid):
        assert uuid == LPAR
        raise api.HoldRefused("occupied", "retry")

    quick = mock_hmc.get(PARTITION + "/quick/PartitionState").respond(
        200, text="running"
    )
    async with client() as hmc:
        with (
            guarding_partitions(PartitionGuard(refuse, lambda: True)),
            pytest.raises(api.HoldRefused) as caught,
        ):
            await api.get_lpar_state(hmc, LPAR)
        assert caught.value.reason == "occupied" and not quick.called
        assert (await api.get_lpar_state(hmc, LPAR)).value == "running"


@pytest.mark.parametrize(
    "operation", [api.list_lpars, api.list_vios, api.list_lpar_ownership]
)
@pytest.mark.parametrize("code", [204, 200])
@pytest.mark.parametrize("state", ["operating", "recovery", "expired"])
async def test_empty_scoped_feed_checks_parent(mock_hmc, operation, code, state):
    kind = "VirtualIOServer" if operation is api.list_vios else "LogicalPartition"
    mock_hmc.get(FRAME + "/" + kind).respond(code, text="" if code == 204 else feed())
    mock_hmc.get("/rest/api/uom/ManagedSystem/quick/All").respond(
        401 if state == "expired" else 200,
        json=[{"UUID": SYSTEM, "State": state, "SystemName": "frame"}],
    )
    async with client() as hmc:
        if state == "operating":
            assert (await operation(hmc, SYSTEM)).entries == ()
        else:
            with pytest.raises(api.HMCError) as caught:
                await operation(hmc, SYSTEM)
            if state == "expired":
                assert caught.value.status_code == 401


@pytest.mark.parametrize("port", [12443, 443])
async def test_profile_association_uses_port_fallback(port):
    with respx.mock(assert_all_called=False) as router:
        base = "https://hmc.test:12443"
        logon = "/rest/api/web/Logon"
        router.put(url__regex=r"https://hmc\.test/rest/api/web/Logon").mock(
            side_effect=httpx.ConnectError("unreachable")
        )
        router.put(base + logon).respond(200, text=LOGON_RESPONSE)
        router.delete(base + logon).respond(204)
        part = partition("<DefaultProfileName>saved</DefaultProfileName>").replace(
            "https://hmc.test:443", base
        )
        router.get(base + PARTITION).respond(200, text=feed(part))
        router.get(base + FRAME + "/LogicalPartition").respond(200, text=feed(part))
        profile = f"""<entry xmlns="{ATOM}"><id>urn:uuid:{PROFILE}</id><content>
        <LogicalPartitionProfile xmlns="{UOM}" schemaVersion="V1_0">
        <Metadata><Atom><AtomID>{PROFILE}</AtomID><AtomCreated>created</AtomCreated></Atom></Metadata>
        <AssociatedPartition href="https://hmc.test:{port}{PARTITION}"/>
        <ProfileName>saved</ProfileName>
        <ProfileType>REG_LPAR_PROFILE_TYPE</ProfileType>
        <SettingID>17</SettingID>
        </LogicalPartitionProfile></content></entry>"""
        path = base + PARTITION + "/LogicalPartitionProfile"
        router.get(path).respond(200, text=feed(profile))
        router.get(path + "/" + PROFILE).respond(200, text=profile)
        async with client() as hmc:
            listed = await api.get_lpar(hmc, LPAR)
            assert listed and listed.profile_source == (
                "ok" if port == 12443 else "unavailable"
            )


@pytest.mark.parametrize("name", ["web01", "other"])
async def test_missing_name_cannot_prove_exact_selection(mock_hmc, name):
    fleet(mock_hmc)
    other = captured_lpar_entry(PROFILE, "second").replace(
        "<PartitionName>second</PartitionName>", ""
    )
    mock_hmc.get(FRAME + "/LogicalPartition").respond(
        200, text=feed(partition(), other)
    )
    async with client() as hmc:
        listing = await api.list_lpars(hmc, SYSTEM)
        assert listing.entries[1].name is None
        with pytest.raises(api.HMCError):
            await api.get_lpar(hmc, name, system_name_or_uuid=SYSTEM)


async def test_capacity_checks_free_units_before_rounding(mock_hmc):
    fleet(mock_hmc)
    row = captured_system_entry(SYSTEM, "frame", available_proc="20.00001")
    mock_hmc.get(FRAME).respond(200, text=feed(row))
    async with client() as hmc:
        with pytest.raises(ValueError):
            await api.fetch_capacity_report(hmc)


@pytest.mark.parametrize("state", ["power off", "recovery", ""])
async def test_capacity_refuses_contradictory_state(mock_hmc, state):
    fleet(mock_hmc)
    body = captured_system_entry(SYSTEM, "frame").replace(
        ">operating</State>", f">{state}</State>"
    )
    mock_hmc.get(FRAME).respond(200, text=feed(body))
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await api.fetch_capacity_report(hmc)
    assert not any(
        c.request.url.path.endswith("/LogicalPartition") for c in mock_hmc.calls
    )


@pytest.mark.parametrize("scope", [SYSTEM, None])
@pytest.mark.parametrize("operation", [api.list_lpars, api.list_vios])
async def test_state_filter_requires_observed_state(mock_hmc, scope, operation):
    fleet(mock_hmc)
    kind = "VirtualIOServer" if operation is api.list_vios else "LogicalPartition"
    row = partition().replace("<PartitionState>running</PartitionState>", "")
    row = row.replace("LogicalPartition", kind)
    mock_hmc.get(FRAME + "/" + kind).respond(200, text=feed(row))
    async with client() as hmc:
        assert (await operation(hmc, scope)).entries[0].state is None
        with pytest.raises(api.HMCError):
            await operation(hmc, scope, "running")


@pytest.mark.parametrize("operation", [api.get_job, api.wait_for_job])
@pytest.mark.parametrize("case", ["name", "value", "attribute", "foreign", "annotated"])
async def test_job_diagnostics_use_verified_scalars(mock_hmc, operation, case):
    path, response = live_response("rest-job-completed-with-error")
    xml = response.text
    if case == "name":
        xml = xml.replace(">result</", "><text>result</text></")
    if case == "value":
        xml = xml.replace(">HSCL3681", "><text>fake</text>HSCL3681")
    if case == "foreign":
        xml = xml.replace("<Results ", '<Results xmlns="other" ')
    if case == "attribute":
        prefix, _, message = xml.partition(">HSCL3681")
        xml = (
            prefix
            + ' xmlns:x="other" x:text="fake"/>'
            + message.partition("</ParameterValue>")[2]
        )
    if case == "annotated":
        xml = xml.replace("<ParameterValue ", '<ParameterValue ksv="V1_0" ')
    mock_hmc.get(path).respond(200, text=xml)
    async with client() as hmc:
        if case != "annotated":
            with pytest.raises(api.HMCError):
                await operation(hmc, path.rsplit("/", 1)[-1])
            return
        result = await operation(hmc, path.rsplit("/", 1)[-1])
        assert result.error.startswith("HSCL3681")
        detail = result.job["Resource"]["Results"]["JobParameter"][1]
        assert detail["ParameterValue"]["text"] == result.error


@pytest.mark.parametrize("case", ["del", "oversize", "identifier", "fallback"])
async def test_job_url_validated_before_factory(mock_hmc, case):
    long_id = "x" * 65536
    href = "/rest/api/uom/jobs/abc"
    identifier = long_id if case in {"identifier", "fallback"} else "abc"
    target = {"del": href + "\x7f", "oversize": href + long_id, "fallback": href}.get(
        case
    )

    def fail():
        pytest.fail("a malformed persisted handle reached the schedule factory")

    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await api.wait_for_job(
                hmc, identifier, job_href=target, polling_factory=fail
            )


@pytest.mark.parametrize("operation", [api.get_job, api.wait_for_job])
@pytest.mark.parametrize("case", ["del", "oversize", "identifier"])
async def test_unusable_job_response_handles(mock_hmc, operation, case):
    suffix = "&#127;" if case == "del" else "x" * 65536
    path = "/rest/api/uom/jobs/abc"
    identifier = suffix if case == "identifier" else "abc"
    link = "" if case == "identifier" else f'<link rel="SELF" href="{path}{suffix}"/>'
    body = feed(
        f'<entry>{link}<content><Job xmlns="{UOM}"><JobID>{identifier}</JobID>'
        "<Status>COMPLETED_OK</Status></Job></content></entry>"
    )
    mock_hmc.get(path).respond(200, text=body)
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await operation(hmc, "abc")


@pytest.mark.parametrize("operation", [api.get_job, api.wait_for_job])
async def test_parameterized_href_retires_actual_request(mock_hmc, operation):
    path = "/rest/api/templates/jobs/abc"
    xml = feed(
        f'<entry><link rel="SELF" href="{path}"/><content><Job xmlns="{UOM}">'
        "<JobID>abc</JobID><Status>COMPLETED_OK</Status></Job></content></entry>"
    )
    mock_hmc.get(path).respond(404)
    mock_hmc.get("/rest/api/uom/jobs/abc").respond(200, text=xml)
    async with client() as hmc:
        outcome = await operation(hmc, "abc", job_href=path + ";param")
        assert outcome.found and outcome.job_href is None


async def test_job_request_translates_transport_url_refusal(mock_hmc):
    failure = httpx.InvalidURL("invalid request")
    mock_hmc.get("/rest/api/uom/jobs/abc").mock(side_effect=failure)
    async with client() as hmc:
        with pytest.raises(api.HMCError) as caught:
            await api.get_job(hmc, "abc")
        assert caught.value.__cause__ is failure


@pytest.mark.parametrize(
    "operation", [api.get_lpar_description, api.list_lpar_refcodes]
)
@pytest.mark.parametrize("name", ["-h", "bad\x00name", "bad\nname", "bad\x7fname"])
async def test_ssh_standalone_system_name(mock_hmc, monkeypatch, operation, name):
    fleet(mock_hmc)
    mock_system_summaries(mock_hmc, (SYSTEM, name, "operating"))
    conn, _ = bounded_connection(monkeypatch, b"", b"")
    async with client() as hmc:
        with pytest.raises(ValueError, match="system_name"):
            await operation(hmc, LPAR, system_name_or_uuid=SYSTEM)
    conn.create_process.assert_not_called()


@pytest.mark.parametrize("count", [1, 2, 3])
async def test_refcodes_observe_no_more_than_requested(mock_hmc, monkeypatch, count):
    fleet(mock_hmc)
    output = b"lpar_name,time_stamp,refcode\nweb01,now,CA00E105\nweb01,then,ZZZZZZZZ\n"
    bounded_connection(monkeypatch, output, b"")
    async with client() as hmc:
        call = api.list_lpar_refcodes(hmc, LPAR, count, system_name_or_uuid=SYSTEM)
        if count == 1:
            with pytest.raises(api.HMCCLIError, match="2 rows"):
                await call
        else:
            assert [row.time_stamp for row in await call] == ["now", "then"]


@pytest.mark.parametrize("attributes", ["", ' ksv="V1"'])
@pytest.mark.parametrize("value", [None, "", "  ", "  text  ", "  " + STAMP + "  "])
async def test_preserve_original_ownership_text(mock_hmc, attributes, value):
    field = "" if value is None else f"<Description{attributes}>{value}</Description>"
    fleet(mock_hmc, field)
    async with client() as hmc:
        (entry,) = (await api.list_lpar_ownership(hmc, SYSTEM)).entries
        assert entry.description == value
        assert entry.unparsed == (value is not None and STAMP not in value)
        assert entry.caller_token == ("a1" if value and STAMP in value else None)


@pytest.mark.parametrize("operation", [api.get_job, api.wait_for_job])
@pytest.mark.parametrize(
    "stored,returned", [("ñ", "%C3%B1"), ("%C3%B1", "ñ"), ("ñ", "%c3%b1")]
)
async def test_job_retires_equivalent_wire_path(mock_hmc, operation, stored, returned):
    path = "/rest/api/templates/jobs/"
    stale = mock_hmc.get(path + "ñ").respond(404)
    job = feed(
        f'<entry><link rel="SELF" href="https://hmc.test{path}{returned}"/>'
        f'<content><Job xmlns="{UOM}"><JobID>ñ</JobID>'
        "<Status>COMPLETED_OK</Status></Job></content></entry>"
    )
    polls = [httpx.Response(200, text=job)]
    settings = {}
    if operation is api.wait_for_job:
        polls.insert(
            0, httpx.Response(200, text=job.replace("COMPLETED_OK", "RUNNING"))
        )
        settings["polling_factory"] = lambda: api.PollSchedule(30, 1)
    mock_hmc.get("/rest/api/uom/jobs/ñ").mock(side_effect=polls)
    async with client() as hmc:
        outcome = await operation(hmc, "ñ", job_href=path + stored, **settings)
        assert outcome.status == "COMPLETED_OK" and outcome.job_href is None
    assert stale.call_count == 1
    assert stale.calls[0].request.url.raw_path == b"/rest/api/templates/jobs/%C3%B1"


@pytest.mark.parametrize("operation", [api.get_job, api.wait_for_job])
@pytest.mark.parametrize("supplied", [True, False])
async def test_per_read_parameters_do_not_survive_alias_reduction(
    mock_hmc, operation, supplied
):
    path = "/rest/api/uom/jobs/abc"
    metadata = "?ref=one#details"
    link = f"https://hmc.test{path}/{PROFILE};param{metadata}"
    job = feed(
        f'<entry><link rel="SELF" href="{link}"/><content><Job xmlns="{UOM}">'
        "<JobID>abc</JobID><Status>COMPLETED_OK</Status></Job></content></entry>"
    )
    mock_hmc.get(path).respond(200, text=job)
    async with client() as hmc:
        outcome = await operation(hmc, "abc", job_href=link if supplied else None)
        assert outcome.job_href == "https://hmc.test" + path + metadata
        assert await operation(hmc, "abc", job_href=outcome.job_href) == outcome


@pytest.mark.parametrize("operation", [api.get_job, api.wait_for_job])
async def test_alias_must_replay_the_same_job_path(mock_hmc, operation):
    path = "/rest/api/uom/jobs/abc;scope"
    alias = f"{path}/{PROFILE};param"
    job = feed(
        f'<entry><link rel="SELF" href="{alias}"/><content><Job xmlns="{UOM}">'
        "<JobID>abc;scope</JobID><Status>COMPLETED_OK</Status></Job></content></entry>"
    )
    mock_hmc.get(path).respond(200, text=job)
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await operation(hmc, "abc;scope", job_href=alias)


def system_summaries(size, state):
    return [
        {
            "UUID": f"11111111-1111-4111-8111-{index:012d}",
            "State": state,
            "SystemName": f"frame{index}",
        }
        for index in range(size)
    ]


@pytest.mark.parametrize("state", ["operating", "power off", None])
@pytest.mark.parametrize("operation", [api.list_systems, api.fetch_capacity_report])
async def test_per_hmc_ceiling_before_expansion(mock_hmc, state, operation):
    rows = system_summaries(101, state) if state else [0] * 101
    mock_hmc.get("/rest/api/uom/ManagedSystem/quick/All").respond(200, json=rows)
    followup = mock_hmc.get(path__regex=r"/ManagedSystem/[0-9]").respond(204)
    async with client() as hmc:
        with pytest.raises(api.HMCError, match="100"):
            await operation(hmc)
    assert not followup.called


async def test_ceiling_precedes_filter_but_not_exact_selection(mock_hmc):
    rows = system_summaries(101, "power off")
    mock_hmc.get("/rest/api/uom/ManagedSystem/quick/All").respond(200, json=rows)
    async with client() as hmc:
        with pytest.raises(api.HMCError, match="100"):
            await api.list_systems(hmc, state="operating")
        for key in ("UUID", "SystemName"):
            selected = await api.get_system(hmc, rows[-1][key])
            assert selected.uuid == rows[-1]["UUID"]


@pytest.mark.parametrize("state", ["operating", "power off"])
async def test_full_inventory_at_per_hmc_ceiling(mock_hmc, state):
    rows = system_summaries(100, state)
    mock_hmc.get("/rest/api/uom/ManagedSystem/quick/All").respond(200, json=rows)

    def detail(request):
        system = request.url.path.rsplit("/", 1)[-1]
        name = f"frame{int(system[-12:])}"
        return httpx.Response(200, text=feed(captured_system_entry(system, name)))

    mock_hmc.get(path__regex=r"/ManagedSystem/[0-9-]+$").mock(side_effect=detail)
    mock_hmc.get(path__regex=r"/ManagedSystem/[0-9-]+/LogicalPartition$").respond(
        200, text=feed(captured_lpar_entry(LPAR, "web01"))
    )
    async with client() as hmc:
        systems = await api.list_systems(hmc)
        assert [item.uuid for item in systems] == [row["UUID"] for row in rows]
        if state == "operating":
            assert len(await api.fetch_capacity_report(hmc)) == 100
        else:
            with pytest.raises(api.HMCError, match="No managed system"):
                await api.fetch_capacity_report(hmc)


@pytest.mark.parametrize("operation", [api.get_job, api.wait_for_job])
@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize(
    "attributes",
    [
        'src="/rest/api/uom/jobs/other"',
        'xmlns:x="urn:test" x:src=""',
        'xmlns:x="urn:test" x:type="application/xml"',
        'type="application/vnd.ibm.powervm.uom+xml; type=LogicalPartition"',
        'type="application/vnd.ibm.powervm.uom+xml; type=JobResponse"',
        'type="application/vnd.ibm.powervm.web+xml; type=LogicalPartition"',
        'type="application/xml; type=JobResponse; TYPE=JobResponse"',
        "type=\"application/xml; type*=UTF-8''LogicalPartition\"",
        'type="text/plain"',
        'type="application/xml; charset="',
    ],
)
async def test_contradictory_job_content(mock_hmc, operation, fallback, attributes):
    path, response = live_response("rest-job-completed-ok")
    body = response.text.replace(
        'type="application/vnd.ibm.powervm.web+xml; type=JobResponse"', attributes
    )
    link = "/rest/api/templates/jobs/abc" if fallback else None
    if link:
        mock_hmc.get(link).respond(404)
    route = mock_hmc.get(path).respond(200, text=body)
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await operation(hmc, path.rsplit("/", 1)[-1], job_href=link)
    assert route.call_count == 1


async def test_captured_ownership_requires_matching_declared_type(mock_hmc):
    path, response = live_response("rest-lpar-feed-per-system")
    system = path.split("/")[-2]
    route = mock_hmc.get(path).respond(200, text=response.text)
    async with client() as hmc:
        assert len((await api.list_lpar_ownership(hmc, system)).entries) == 2
        body = response.text.replace("type=LogicalPartition", "type=VirtualIOServer", 1)
        route.respond(200, text=body)
        with pytest.raises(api.HMCError):
            await api.list_lpar_ownership(hmc, system)


@pytest.mark.parametrize(
    "media",
    [
        "application/xml",
        "text/xml",
        "application/vnd.ibm.powervm.web+xml",
        "application/xml; charset=UTF-8; TYPE=&quot;JobResponse&quot;",
    ],
)
async def test_generic_inline_job_content(mock_hmc, media):
    path, response = live_response("rest-job-completed-ok")
    body = response.text.replace(
        "application/vnd.ibm.powervm.web+xml; type=JobResponse", media
    )
    mock_hmc.get(path).respond(200, text=body)
    async with client() as hmc:
        assert (
            await api.get_job(hmc, path.rsplit("/", 1)[-1])
        ).status == "COMPLETED_OK"


@pytest.mark.parametrize("operation", [api.get_job, api.wait_for_job])
@pytest.mark.parametrize(
    "aliases", [("j-1", "j%2D1"), ("j%2D1", "j-1"), ("ñ", "%C3%B1")]
)
@pytest.mark.parametrize("evidence", ["links", "feed", "atom", "resource"])
async def test_job_id_and_feed_use_one_alias_key(
    mock_hmc, operation, aliases, evidence
):
    prefix = "/rest/api/uom/jobs/"
    stored = prefix + ("j%2D1" if "j-1" in aliases else "%C3%B1")
    links = "".join(f'<link rel="SELF" href="{prefix}{part}"/>' for part in aliases)
    atom = "<id>entry</id>" if evidence in {"atom", "resource"} else ""
    field = "<JobID>job</JobID>" if evidence == "resource" else ""
    entry = (
        f'<entry>{atom}{links}<content><Job xmlns="{UOM}">{field}'
        "<Status>COMPLETED_OK</Status></Job></content></entry>"
    )
    plain = "j-1" if "j-1" in aliases else "ñ"
    marker = f'<link rel="SELF" href="{prefix}{plain}"/>' if evidence == "feed" else ""
    route = mock_hmc.get(stored).respond(200, text=feed(marker, entry))
    async with client() as hmc:
        outcome = await operation(hmc, plain, job_href=stored)
    assert outcome.job_id == {"atom": "entry", "resource": "job"}.get(evidence, plain)
    assert outcome.job_href == stored and outcome.job["link"] == prefix + aliases[-1]
    assert route.calls[0].request.url.raw_path == stored.encode()


@pytest.mark.parametrize("target", ["%FF", "j%25", "%20job", "job%20"])
async def test_invalid_decoded_self_identity(mock_hmc, target):
    path = "/rest/api/uom/jobs/"
    body = feed(
        f'<entry><link rel="SELF" href="{path}{target}"/><content>'
        f'<Job xmlns="{UOM}"><Status>COMPLETED_OK</Status></Job></content></entry>'
    )
    mock_hmc.get(path + "job").respond(200, text=body)
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await api.get_job(hmc, "job")


@pytest.mark.parametrize(
    "href",
    [
        "https://other.test/rest/api/uom/jobs/j-1",
        "/rest/api/uom/jobs/j-1?page=2",
        "/rest/api/uom/jobs/j-2",
        "/rest/api/uom/jobs/../jobs/j-1",
    ],
)
@pytest.mark.parametrize("rel", ["SELF", "last", "first"])
async def test_job_feed_alias_cannot_change_target(mock_hmc, rel, href):
    path = "/rest/api/uom/jobs/j%2D1"
    body = feed(f'<link rel="{rel}" href="{href}"/>')
    mock_hmc.get(path).respond(200, text=body)
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await api.get_job(hmc, "j-1", job_href=path)


@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize("field", ["", "<JobID>abc;scope</JobID>"])
@pytest.mark.parametrize("href", ["abc;scope", "a%62c;scope"])
async def test_direct_self_preserves_the_polled_identifier(
    mock_hmc, stale, field, href
):
    base = "/rest/api/uom/jobs/"
    path = base + "abc;scope"
    self_link = f'<link rel="SELF" href="{base}{href}"/>'
    job = feed(
        self_link if href.startswith("a%") else "",
        f'<entry>{self_link}<content><Job xmlns="{UOM}">{field}'
        "<Status>RUNNING</Status></Job></content></entry>",
    )
    correct = mock_hmc.get(path).respond(200, text=job)
    other = mock_hmc.get(base + "abc").respond(
        200, text=job.replace("RUNNING", "COMPLETED_OK")
    )
    link = "/rest/api/templates/jobs/abc" if stale else None
    if link:
        mock_hmc.get(link).respond(404)
    async with client() as hmc:
        first = await api.get_job(hmc, "abc;scope", job_href=link)
        again = await api.wait_for_job(
            hmc,
            first.job_id,
            job_href=first.job_href,
            polling_factory=lambda: api.PollSchedule(0, 1),
        )
    assert first == again and first.job_id == "abc;scope" and first.job_href is None
    assert first.job["link"] == base + href
    assert correct.call_count == 2 and not other.called


@pytest.mark.parametrize(
    "encoding,declaration,charset",
    [
        ("iso-8859-1", None, "iso-8859-1"),
        ("iso-8859-1", "iso-8859-1", None),
        ("iso-8859-1", "UTF-8", "iso-8859-1"),
        ("utf-8-sig", "iso-8859-1", "iso-8859-1"),
        ("utf-16", "UTF-16", "iso-8859-1"),
        ("utf-32", "UTF-32", "iso-8859-1"),
    ],
)
async def test_xml_transport_encoding_precedence(
    mock_hmc, encoding, declaration, charset
):
    media = "application/atom+xml"
    if charset:
        media += f'; charset="{charset}"'
    prefix = f'<?xml version="1.0" encoding="{declaration}"?>' if declaration else ""
    row = partition().replace("web01", "café")
    for path, body in (
        (FRAME + "/LogicalPartition", feed(row)),
        (PARTITION, feed(row)),
    ):
        mock_hmc.get(path).respond(
            200,
            content=(prefix + body).encode(encoding),
            headers={"Content-Type": media},
        )
    async with client() as hmc:
        lpar = await api.get_lpar(hmc, "café", system_name_or_uuid=SYSTEM)
    assert lpar and lpar.name == "café" and lpar.uuid == LPAR


async def test_xml_transport_charset_prevents_wrong_partition_selection(mock_hmc):
    headers = {"Content-Type": "application/atom+xml; charset=iso-8859-1"}
    row = partition().replace("web01", "café")
    mock_hmc.get(FRAME + "/LogicalPartition").respond(
        200, content=feed(row).encode(), headers=headers
    )
    state = mock_hmc.get(PARTITION + "/quick/PartitionState").respond(
        200, text="running"
    )
    async with client() as hmc:
        with pytest.raises(api.ResourceNotFoundError):
            await api.get_lpar_state(hmc, "café", system_name_or_uuid=SYSTEM)
    assert not state.called


@pytest.mark.parametrize("operation", [api.get_job, api.wait_for_job])
@pytest.mark.parametrize("stale", [False, True])
async def test_xml_transport_charset_preserves_mismatch(mock_hmc, operation, stale):
    headers = {"Content-Type": "application/atom+xml; charset=iso-8859-1"}
    path = "/rest/api/templates/jobs/caf%C3%A9"
    job = f'<Job xmlns="{UOM}"><JobID>café</JobID><Status>COMPLETED_OK</Status></Job>'
    target = path
    if stale:
        mock_hmc.get(path).respond(404)
        target = "/rest/api/uom/jobs/caf%C3%A9"
    mock_hmc.get(target).respond(200, content=job.encode(), headers=headers)
    async with client() as hmc:
        outcome = await operation(hmc, "café", job_href=path)
    assert outcome.job_id == "café".encode().decode("iso-8859-1")
    assert outcome.status == "COMPLETED_OK" and outcome.job_href == (
        None if stale else path
    )


@pytest.mark.parametrize("charset", ["ascii", "unknown-fixture-charset", "base64"])
async def test_xml_transport_decoding_errors(mock_hmc, charset):
    headers = {"Content-Type": f"application/atom+xml; charset={charset}"}
    job = f'<Job xmlns="{UOM}"><JobID>café</JobID><Status>COMPLETED_OK</Status></Job>'
    mock_hmc.get("/rest/api/uom/jobs/café").respond(
        200, content=job.encode(), headers=headers
    )
    body = feed(partition().replace("web01", "café"))
    mock_hmc.get(FRAME + "/LogicalPartition").respond(
        200, content=body.encode(), headers=headers
    )
    async with client() as hmc:
        with pytest.raises(api.HMCError) as document:
            await api.get_job(hmc, "café")
        with pytest.raises(api.HMCError) as collection:
            await api.list_lpars(hmc, SYSTEM)
    assert document.value.status_code == collection.value.status_code == 200


@pytest.mark.parametrize(
    "charset",
    [
        "windows-1252; charset=macintosh",
        "macintosh; CHARSET=windows-1252",
        'utf-8; charset="iso-8859-1"',
        "iso-8859-1; charset=utf-8",
        "utf-8; charset*=UTF-8''iso-8859-1",
        "utf-8, application/xml; charset=iso-8859-1",
        "utf-8; charset",
        "bad charset",
    ],
)
async def test_ambiguous_charset_cannot_select_an_identity(mock_hmc, charset):
    headers = {"Content-Type": "application/atom+xml; charset=" + charset}
    path = FRAME + "/LogicalPartition"
    first = partition().replace("web01", "café")
    second = first.replace(LPAR, PROFILE).replace("café", "caf\x8e")
    mock_hmc.get(path).respond(
        200, content=feed(first, second).encode("latin-1"), headers=headers
    )
    state = mock_hmc.get(path__regex=r"/quick/PartitionState$").respond(
        200, text="running"
    )
    job = f'<Job xmlns="{UOM}"><JobID>café</JobID><Status>COMPLETED_OK</Status></Job>'
    mock_hmc.get("/rest/api/uom/jobs/café").respond(
        200, content=job.encode(), headers=headers
    )
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await api.get_lpar_state(hmc, "café", system_name_or_uuid=SYSTEM)
        with pytest.raises(api.HMCError):
            await api.wait_for_job(hmc, "café")
    assert not state.called


@pytest.mark.parametrize(
    "headers",
    [
        [
            ("Content-Type", "text/plain; charset=utf-8"),
            ("Content-Type", "text/plain; charset=ascii"),
        ],
        [("Content-Type", "text/plain; charset=base64")],
        [("Content-Type", "text/plain; charset=unknown-fixture")],
        [("Content-Type", "text/plain; charset=unicode_escape")],
    ],
)
async def test_unreadable_quick_responses_fail_closed(mock_hmc, headers):
    mock_hmc.get(PARTITION + "/quick/PartitionState").respond(
        200, content=b"running", headers=headers
    )
    mock_hmc.get("/rest/api/uom/ManagedSystem/quick/All").respond(
        200, content=b"[]", headers=headers
    )
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await api.list_systems(hmc)
        with pytest.raises(api.HMCError):
            await api.get_lpar_state(hmc, LPAR)


@pytest.mark.parametrize("charset", ["base64", "utf-16", "ascii; charset=utf-8"])
@pytest.mark.parametrize(
    "operation, path, args",
    [
        (api.get_lpar, PARTITION, (LPAR,)),
        (api.get_job, "/rest/api/uom/jobs/abc", ("abc",)),
        (api.get_lpar_state, PARTITION + "/quick/PartitionState", (LPAR,)),
        (api.list_systems, "/rest/api/uom/ManagedSystem/quick/All", ()),
    ],
)
async def test_unreadable_session_failure_keeps_status(
    mock_hmc, operation, path, args, charset
):
    headers = {"Content-Type": "application/xml; charset=" + charset}
    mock_hmc.get(path).respond(401, content=b"Session expired", headers=headers)
    async with client() as hmc:
        with pytest.raises(api.HMCError) as caught:
            await operation(hmc, *args)
    assert caught.value.status_code == 401 and not caught.value.body


@pytest.mark.parametrize("operation", [api.get_job, api.wait_for_job])
async def test_unreadable_stale_link_still_confirms_globally(mock_hmc, operation):
    href = "/rest/api/templates/jobs/abc"
    mock_hmc.get(href).respond(
        404,
        content=b"No such Job",
        headers={"Content-Type": "text/plain; charset=base64"},
    )
    job = f'<Job xmlns="{UOM}"><JobID>abc</JobID><Status>COMPLETED_OK</Status></Job>'
    route = mock_hmc.get("/rest/api/uom/jobs/abc").respond(200, text=job)
    async with client() as hmc:
        outcome = await operation(hmc, "abc", job_href=href)
    assert route.call_count == 1 and outcome.found and outcome.job_href is None


@pytest.mark.parametrize("secondary", [False, True])
async def test_unreadable_partition_miss_keeps_primary_policy(mock_hmc, secondary):
    fleet(mock_hmc, "<DefaultProfileName>saved</DefaultProfileName>")
    path = PARTITION + "/LogicalPartitionProfile" if secondary else PARTITION
    route = mock_hmc.get(path).respond(
        404, content=b"Missing", headers={"Content-Type": "text/plain; charset=base64"}
    )
    async with client() as hmc:
        if secondary:
            row = await api.get_lpar(hmc, LPAR)
            assert row and row.profile_source == "unavailable"
        else:
            with pytest.raises(api.HMCError) as caught:
                await api.get_lpar(hmc, LPAR)
            assert caught.value.status_code == 404
    assert route.call_count == 1


@pytest.mark.parametrize("oversized", [True, False])
async def test_fallback_marker_needs_a_decodable_diagnostic(mock_hmc, oversized):
    fleet(mock_hmc)
    marker = b"Nested path contains null property"
    body = marker + (b" " * 65536 if oversized else b"")
    charset = "utf-8" if oversized else "base64"
    mock_hmc.get(FRAME).respond(
        500, content=body, headers={"Content-Type": "text/plain; charset=" + charset}
    )
    search = mock_hmc.get(
        path__startswith="/rest/api/uom/ManagedSystem/search/"
    ).respond(404)
    async with client() as hmc:
        with pytest.raises(api.HMCError) as caught:
            await api.get_system(hmc, SYSTEM)
    assert caught.value.status_code == 500 and not search.called


@pytest.mark.parametrize(
    "encoding,charset",
    [("iso-8859-1", "iso-8859-1"), ("utf-16", "base64; charset=utf-8")],
)
async def test_readable_diagnostic_preserves_detail_and_status(
    mock_hmc, encoding, charset
):
    xml = "<Error><Message>café</Message></Error>"
    mock_hmc.get(PARTITION).respond(
        401,
        content=xml.encode(encoding),
        headers={"Content-Type": "application/xml; charset=" + charset},
    )
    async with client() as hmc:
        with pytest.raises(api.HMCError, match="café") as caught:
            await api.get_lpar(hmc, LPAR)
    assert caught.value.status_code == 401


@pytest.mark.parametrize(
    "extension",
    [
        'profile="urn:example;charset=iso-8859-1;v=1"',
        r'note="a\",b;c=7;charset=iso-8859-1;d=1"',
        r'note="a\\"; charset="utf\-8"',
        'profile="a;charset=iso-8859-1;b=2"; charset=utf-8',
    ],
)
async def test_quoted_parameter_cannot_change_observed_identity(mock_hmc, extension):
    media = {"Content-Type": "application/atom+xml; " + extension}
    actual = "café"
    other = actual.encode().decode("iso-8859-1")
    first = partition().replace("web01", actual)
    second = partition().replace(LPAR, PROFILE).replace("web01", other)
    mock_hmc.get(FRAME + "/LogicalPartition").respond(
        200, content=feed(first, second).encode(), headers=media
    )
    wrong = mock_hmc.get(PARTITION + "/quick/PartitionState").respond(
        200, text="running"
    )
    correct = mock_hmc.get(
        PARTITION.replace(LPAR, PROFILE) + "/quick/PartitionState"
    ).respond(200, text="not activated")
    path = "/rest/api/uom/jobs/caf%C3%A9"
    job = (
        f'<Job xmlns="{UOM}"><JobID>{actual}</JobID><Status>COMPLETED_OK</Status></Job>'
    )
    mock_hmc.get(path).respond(200, content=job.encode(), headers=media)
    async with client() as hmc:
        state = await api.get_lpar_state(hmc, other, system_name_or_uuid=SYSTEM)
        observed = await api.get_job(hmc, other, job_href=path)
    assert not wrong.called and correct.called and state.value == "not activated"
    assert observed.job_id == actual and observed.job_id != other


@pytest.mark.parametrize(
    "extension",
    [
        'note="x;charset=utf-8;v=2',
        r'note="x\"; charset=utf-8',
        'note="x"; charset=utf-8; note="y"; charset=latin-1',
        'note="x"trailing; charset=utf-8',
    ],
)
async def test_ambiguous_quoted_header_rejects_observation_but_keeps_status(
    mock_hmc, extension
):
    media = {"Content-Type": "text/plain; " + extension}
    route = mock_hmc.get(PARTITION + "/quick/PartitionState")
    async with client() as hmc:
        for status in (200, 401):
            route.respond(status, content=b"running", headers=media)
            with pytest.raises(api.HMCError) as caught:
                await api.get_lpar_state(hmc, LPAR)
            assert caught.value.status_code == status and not caught.value.body


@pytest.mark.parametrize(
    "operation,path,args",
    [
        (api.list_systems, "/rest/api/uom/ManagedSystem/quick/All", ()),
        (api.get_lpar_state, PARTITION + "/quick/PartitionState", (LPAR,)),
        (api.get_job, "/rest/api/uom/jobs/abc", ("abc",)),
    ],
)
@pytest.mark.parametrize("status", [401, 200])
async def test_lone_surrogate_cannot_hide_status_or_become_data(
    mock_hmc, operation, path, args, status
):
    mock_hmc.get(path).respond(
        status, content=b"+2AA-", headers={"Content-Type": "text/plain; charset=utf-7"}
    )
    async with client() as hmc:
        with pytest.raises(api.HMCError) as caught:
            await operation(hmc, *args)
    assert caught.value.status_code == status and not caught.value.body


@pytest.mark.parametrize("field", ["UUID", "SystemName", "State", "StateDetail"])
@pytest.mark.parametrize("escaped", [r"\ud800", r"\udfff"])
async def test_summary_strings_checked_after_json_unescaping(mock_hmc, field, escaped):
    body = ('[{"' + field + '":"' + escaped + '"}]').encode()
    mock_hmc.get("/rest/api/uom/ManagedSystem/quick/All").respond(
        200, content=body, headers={"Content-Type": "application/json; charset=utf-8"}
    )
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await api.list_systems(hmc)


@pytest.mark.parametrize("body", [rb'"\ud800"', rb'"\udfff"', b'"missing quote'])
async def test_invalid_quoted_quick_state(mock_hmc, body):
    mock_hmc.get(PARTITION + "/quick/PartitionState").respond(
        200, content=body, headers={"Content-Type": "application/json"}
    )
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await api.get_lpar_state(hmc, LPAR)


async def test_valid_unicode_survives_transport_and_json_unescaping(mock_hmc):
    name = "café\U0001f680"
    body = rb'[{"SystemName":"caf\u00e9\ud83d\ude80"}]'
    mock_hmc.get("/rest/api/uom/ManagedSystem/quick/All").respond(200, content=body)
    mock_hmc.get(PARTITION + "/quick/PartitionState").respond(
        200, content=rb'"caf\u00e9\ud83d\ude80"'
    )
    mock_hmc.get(PARTITION).respond(
        401,
        content=f"<Error><Message>{name}</Message></Error>".encode("utf-7"),
        headers={"Content-Type": "text/xml; charset=utf-7"},
    )
    async with client() as hmc:
        assert (await api.list_systems(hmc))[0].name == name
        assert (await api.get_lpar_state(hmc, LPAR)).value == name
        with pytest.raises(api.HMCError, match=name) as caught:
            await api.get_lpar(hmc, LPAR)
    assert caught.value.status_code == 401


async def test_inventory_rejects_dtd_before_projecting_a_feed(mock_hmc):
    prefix = '<!DOCTYPE feed [<!ATTLIST entry origin CDATA "fixture">]>'
    mock_hmc.get(FRAME + "/LogicalPartition").respond(
        200, content=(prefix + feed(partition())).encode()
    )
    async with client() as hmc:
        with pytest.raises(api.HMCError) as error:
            await api.list_lpars(hmc, SYSTEM)
    assert error.value.status_code == 200


@pytest.mark.parametrize("operation", [api.get_job, api.wait_for_job])
async def test_job_rejects_dtd_before_projecting_a_document(mock_hmc, operation):
    prefix = '<!DOCTYPE Job [<!ATTLIST Job origin CDATA "fixture">]>'
    job = f'<Job xmlns="{UOM}"><JobID>abc</JobID><Status>COMPLETED_OK</Status></Job>'
    route = mock_hmc.get("/rest/api/uom/jobs/abc").respond(
        200, content=(prefix + job).encode("utf-16")
    )
    async with client() as hmc:
        with pytest.raises(api.HMCError) as error:
            await operation(hmc, "abc")
    assert error.value.status_code == 200 and route.call_count == 1


async def test_job_withholds_dtd_diagnostic_without_losing_status(mock_hmc):
    mock_hmc.get("/rest/api/uom/jobs/abc").respond(
        401, text="<!DOCTYPE E><E><Message>private detail</Message></E>"
    )
    async with client() as hmc:
        with pytest.raises(api.HMCError) as error:
            await api.get_job(hmc, "abc")
    assert error.value.status_code == 401
    assert "private detail" not in str(error.value)
    assert "private detail" not in (error.value.body or "")


def sparse_fleet(mock_hmc, invalid_id):
    mock_system_summaries(
        mock_hmc, (invalid_id, "partial", "operating"), (SYSTEM, "frame", "operating")
    )


@pytest.mark.parametrize("invalid_id", ["frame", f" {SYSTEM} "])
async def test_sparse_system_cannot_publish_a_selector_for_another_row(
    mock_hmc, invalid_id
):
    sparse_fleet(mock_hmc, invalid_id)
    full = mock_hmc.get(FRAME).respond(
        200, text=feed(captured_system_entry(SYSTEM, "frame"))
    )
    async with client() as hmc:
        exact = await api.get_system(hmc, "partial")
        assert exact and exact.uuid is None and exact.name == "partial"
        assert exact.raw["UUID"] == invalid_id and not full.called
        partial, identified = await api.list_systems(hmc)
        assert partial == exact and identified.uuid == SYSTEM
        assert full.call_count == 1
        assert await api.get_system(hmc, SYSTEM) == identified
        assert await api.get_system(hmc, "frame") == identified


@pytest.mark.parametrize("invalid_id", ["frame", f" {SYSTEM} "])
@pytest.mark.parametrize(
    "operation", [api.list_lpar_ownership, api.list_lpars, api.list_vios]
)
async def test_fleet_omission_never_exposes_a_malformed_uuid(
    mock_hmc, invalid_id, operation
):
    sparse_fleet(mock_hmc, invalid_id)
    kind = "VirtualIOServer" if operation is api.list_vios else "LogicalPartition"
    children = mock_hmc.get(f"{FRAME}/{kind}").respond(
        200, text=feed(partition().replace("LogicalPartition", kind))
    )
    async with client() as hmc:
        with pytest.raises(api.ResourceNotFoundError):
            await operation(hmc, "partial")
        assert not children.called
        listing = await operation(hmc)
        assert listing.unreadable_systems == (
            api.UnreadableSystem("partial", None, "operating", None),
        )
        (row,) = listing.entries
        assert row.system_uuid == SYSTEM and children.call_count == 1


@pytest.mark.parametrize("placeholder", ["unknown", f" {SYSTEM} "])
async def test_repeated_uuid_placeholders_keep_partial_rows_and_healthy_system(
    mock_hmc, placeholder
):
    fleet(mock_hmc)
    mock_system_summaries(
        mock_hmc,
        (placeholder, "first", "power off"),
        (placeholder, "second", "power off"),
        (SYSTEM, "frame", "operating"),
    )
    mock_hmc.get(FRAME).respond(200, text=feed(captured_system_entry(SYSTEM, "frame")))
    mock_hmc.get(FRAME + "/VirtualIOServer").respond(200, text=feed())
    async with client() as hmc:
        first, second, healthy = await api.list_systems(hmc)
        assert first.uuid is second.uuid is None
        assert (first.name, second.name) == ("first", "second")
        assert first == await api.get_system(hmc, "first")
        assert healthy.uuid == SYSTEM and healthy == await api.get_system(hmc, SYSTEM)
        (capacity,) = await api.fetch_capacity_report(hmc)
        assert capacity.system_uuid == SYSTEM
        for listing in (api.list_lpars, api.list_vios, api.list_lpar_ownership):
            observed = await listing(hmc)
            assert observed.unreadable_systems == (
                api.UnreadableSystem("first", None, "power off", None),
                api.UnreadableSystem("second", None, "power off", None),
            )


async def test_repeated_placeholder_cannot_disambiguate_a_system_name(mock_hmc):
    mock_system_summaries(
        mock_hmc, ("unknown", "same", "power off"), ("unknown", "same", "recovery")
    )
    async with client() as hmc:
        with pytest.raises(ValueError, match="Ambiguous"):
            await api.get_system(hmc, "same")
        with pytest.raises(ValueError, match="Ambiguous"):
            await api.list_lpars(hmc, "same")


@pytest.mark.parametrize("uppercase", [False, True])
async def test_repeated_valid_system_uuid_is_still_ambiguous(mock_hmc, uppercase):
    valid = "aaaaaaaa-1111-4111-8111-111111111111"
    mock_system_summaries(
        mock_hmc,
        (valid, "first", "power off"),
        (valid.upper() if uppercase else valid, "second", "power off"),
    )
    async with client() as hmc:
        with pytest.raises(api.HMCError, match="Duplicate managed system identity"):
            await api.list_systems(hmc)


@pytest.mark.parametrize("size", [256, 257])
async def test_namespace_limit_applies_to_feeds_and_jobs(mock_hmc, size):
    declaration = f'xmlns:x="{"n" * size}"'
    body = feed(partition()).replace("<feed ", f"<feed {declaration} ")
    mock_hmc.get(FRAME + "/LogicalPartition").respond(200, content=body.encode())
    job = f'<Job xmlns="{UOM}" {declaration}><JobID>abc</JobID><Status>COMPLETED_OK</Status></Job>'
    mock_hmc.get("/rest/api/uom/jobs/abc").respond(200, content=job.encode("utf-16"))
    async with client() as hmc:
        if size == 256:
            assert (await api.list_lpars(hmc, SYSTEM)).entries[0].uuid == LPAR
            assert (await api.get_job(hmc, "abc")).status == "COMPLETED_OK"
            return
        with pytest.raises(api.HMCError) as collection:
            await api.list_lpars(hmc, SYSTEM)
        with pytest.raises(api.HMCError) as document:
            await api.get_job(hmc, "abc")
        assert collection.value.status_code == document.value.status_code == 200


@pytest.mark.parametrize("status", [401, 500])
async def test_namespace_limit_withholds_diagnostic_and_preserves_status(
    mock_hmc, status
):
    body = f'<Error xmlns:x="{"n" * 257}"><Message>private detail</Message></Error>'
    mock_hmc.get("/rest/api/uom/jobs/abc").respond(status, text=body)
    async with client() as hmc:
        with pytest.raises(api.HMCError) as failure:
            await api.get_job(hmc, "abc")
    assert failure.value.status_code == status
    assert "private detail" not in str(failure.value)
    assert "private detail" not in (failure.value.body or "")


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "utf-32", "iso-8859-1"])
@pytest.mark.parametrize("transport", [False, True])
async def test_profile_uses_only_the_checked_atom_tree(
    mock_hmc, monkeypatch, encoding, transport
):
    fleet(mock_hmc, "<DefaultProfileName>café</DefaultProfileName>")
    xml = contained_profile("café")
    path = PARTITION + "/LogicalPartitionProfile"
    mock_hmc.get(path).respond(200, text=feed(xml))
    declaration = f'<?xml version="1.0" encoding="{encoding}"?>'
    media = "application/atom+xml" + (f"; charset={encoding}" if transport else "")
    detail = mock_hmc.get(path + "/" + PROFILE).respond(
        200,
        content=(declaration + xml).encode(encoding),
        headers={"Content-Type": media},
    )
    async with client() as hmc:
        legacy = Mock(wraps=DET.fromstring)
        expanding = Mock(wraps=DET.XMLParser)
        monkeypatch.setattr(DET, "fromstring", legacy)
        monkeypatch.setattr(DET, "XMLParser", expanding)
        row = await api.get_lpar(hmc, LPAR)
        assert row and row.profile_source == "ok"
        assert row.default_profile == api.PartitionProfileIdentity(
            PROFILE, "café", LPAR
        )
        assert detail.call_count == 1
        legacy.assert_not_called()
        # Partition detail, parent listing, profile listing and one profile entry.
        assert expanding.call_count == 4


@pytest.mark.parametrize(
    "detail",
    [
        feed(contained_profile("saved")),
        contained_profile("saved", PARTITION.replace(LPAR, OFFLINE)),
        contained_profile("saved", uuid=OFFLINE),
        contained_profile("saved").replace("AssociatedPartition", "Other"),
        contained_profile("saved").replace("SettingID", "Other"),
        contained_profile("saved").replace(">17<", "> <"),
        contained_profile("saved").replace("AtomCreated", "Other"),
        contained_profile("saved").replace("created", "<nested/>"),
        contained_profile("saved").replace("<Metadata>", "<ProfileType/><Metadata>"),
        contained_profile("saved").replace(
            "<Metadata>", "<n>" * 129 + "</n>" * 129 + "<Metadata>"
        ),
    ],
    ids=[
        "feed",
        "parent",
        "uuid",
        "no-parent",
        "no-setting",
        "blank",
        "no-created",
        "nested",
        "duplicate",
        "depth",
    ],
)
async def test_invalid_profile_detail_preserves_primary(mock_hmc, detail):
    fleet(mock_hmc, "<DefaultProfileName>saved</DefaultProfileName>")
    path = PARTITION + "/LogicalPartitionProfile"
    mock_hmc.get(path).respond(200, text=feed(contained_profile("saved")))
    route = mock_hmc.get(path + "/" + PROFILE).respond(200, text=detail)
    async with client() as hmc:
        row = await api.get_lpar(hmc, LPAR)
    assert route.call_count == 1 and row and row.uuid == LPAR
    assert row.profile_source == "unavailable" and row.default_profile is None


@pytest.mark.parametrize("bound", ["individual", "aggregate"])
@pytest.mark.parametrize("excess", [0, 1])
async def test_profile_detail_size_bounds_use_the_checked_input(
    mock_hmc, monkeypatch, bound, excess
):
    fleet(mock_hmc, "<DefaultProfileName>café</DefaultProfileName>")
    path = PARTITION + "/LogicalPartitionProfile"
    saved = contained_profile("café")
    other = contained_profile("next", uuid=OFFLINE)
    mock_hmc.get(path).respond(200, text=feed(saved, other))
    padding = " " * 2048
    # A transport-decoded document counts its UTF-8 bytes, including non-ASCII.
    first = saved + padding
    second = other + padding
    mock_hmc.get(path + "/" + PROFILE).respond(
        200,
        content=first.encode("latin-1"),
        headers={"Content-Type": "application/atom+xml; charset=iso-8859-1"},
    )
    mock_hmc.get(path + "/" + OFFLINE).respond(200, content=second.encode())
    size = len(first.encode())
    async with client() as hmc:
        if bound == "individual":
            monkeypatch.setattr(
                "hmcpctl.documents.partition_profile._MAX_PROFILE_BYTES", size - excess
            )
        else:
            hmc.config.max_response_bytes = size + len(second.encode()) - excess
        expanding = Mock(wraps=DET.XMLParser)
        monkeypatch.setattr(DET, "XMLParser", expanding)
        row = await api.get_lpar(hmc, LPAR)
    assert row and row.uuid == LPAR
    before_rejection = 3 if bound == "individual" else 4
    assert expanding.call_count == (before_rejection if excess else 5)
    assert row.profile_source == ("unavailable" if excess else "ok")
    assert (row.default_profile is None) == bool(excess)


@pytest.mark.parametrize(
    "operation", [api.list_lpars, api.list_vios, api.list_lpar_ownership]
)
@pytest.mark.parametrize("code", [204, 200])
@pytest.mark.parametrize("state", ["operating", "no connection"])
async def test_empty_unscoped_feed_rechecks_one_parent(
    mock_hmc, operation, code, state
):
    kind = "VirtualIOServer" if operation is api.list_vios else "LogicalPartition"
    healthy = {"UUID": SYSTEM, "SystemName": "frame", "State": "operating"}
    first = {"UUID": OFFLINE, "SystemName": "off", "State": "operating"}
    updated = {**first, "State": state, "StateDetail": "checked"}
    summary = mock_hmc.get("/rest/api/uom/ManagedSystem/quick/All").mock(
        side_effect=[
            httpx.Response(200, json=[first, healthy]),
            httpx.Response(200, json=[updated, healthy]),
        ]
    )
    mock_hmc.get(FRAME.replace(SYSTEM, OFFLINE) + "/" + kind).respond(
        code, text="" if code == 204 else feed()
    )
    mock_hmc.get(FRAME + "/" + kind).respond(
        200, text=feed(partition().replace("LogicalPartition", kind))
    )
    async with client() as hmc:
        result = await operation(hmc, " ")
    assert summary.call_count == 2
    (row,) = result.entries
    assert row.system_uuid == SYSTEM
    assert result.unreadable_systems == (
        ()
        if state == "operating"
        else (api.UnreadableSystem("off", OFFLINE, state, "checked"),)
    )


@pytest.mark.parametrize(
    "case", ["missing", "unknown", "expired", "transport", "tls", "incomplete"]
)
async def test_empty_unscoped_feed_requires_confirmation(mock_hmc, case):
    first = {"UUID": SYSTEM, "SystemName": "frame", "State": "operating"}
    check = {
        "missing": httpx.Response(200, json=[]),
        "unknown": httpx.Response(200, json=[{"UUID": SYSTEM}]),
        "expired": httpx.Response(401),
        "transport": httpx.ReadError("lost"),
        "tls": api.HMCTLSFingerprintError("fingerprint changed"),
        "incomplete": httpx.Response(200, json=[first], headers={"link": "more"}),
    }
    summary = mock_hmc.get("/rest/api/uom/ManagedSystem/quick/All").mock(
        side_effect=[httpx.Response(200, json=[first]), check[case]]
    )
    mock_hmc.get(FRAME + "/LogicalPartition").respond(204)
    expected = {"transport": api.HMCTransportError, "tls": api.HMCTLSFingerprintError}
    async with client() as hmc:
        with pytest.raises(expected.get(case, api.HMCError)) as failure:
            await api.list_lpars(hmc)
    if case == "expired":
        assert failure.value.status_code == 401
    assert summary.call_count == 2


@pytest.mark.parametrize("operation", [api.get_job, api.wait_for_job])
@pytest.mark.parametrize("status", [400, 406, 500, 503, None])
async def test_stale_link_failure_ends_confirmation(mock_hmc, operation, status):
    link = "/rest/api/templates/jobs/abc"
    stale = mock_hmc.get(link).respond(404)
    confirm = mock_hmc.get("/rest/api/uom/jobs/abc")
    if status is None:
        confirm.mock(side_effect=httpx.ReadError("lost"))
    else:
        confirm.respond(status)
    async with client() as hmc:
        with pytest.raises(
            api.HMCTransportError if status is None else api.HMCError
        ) as failure:
            await operation(hmc, "abc", job_href=link)
    assert failure.value.status_code == status
    assert stale.call_count == confirm.call_count == 1


@pytest.mark.parametrize(
    "case", ["depth", "self", "parent", "duplicate", "metadata", "padding", "count"]
)
async def test_rejected_profile_feed_precedes_conversion(mock_hmc, monkeypatch, case):
    fleet(mock_hmc, "<DefaultProfileName>saved</DefaultProfileName>")
    path = PARTITION + "/LogicalPartitionProfile"
    xml = contained_profile("saved")
    if case == "depth":
        nested = "<n>" * 129 + "<q/>" + "</n>" * 129
        xml = xml.replace(
            "</LogicalPartitionProfile>", nested + "</LogicalPartitionProfile>"
        )
    elif case == "self":
        xml = xml.replace(
            "<content>", f'<link rel="SELF" href="{path}/{OFFLINE}"/><content>'
        )
    elif case == "parent":
        xml = xml.replace(LPAR, OFFLINE)
    elif case == "duplicate":
        xml += xml
    elif case == "padding":
        xml = xml.replace("</id>", " </id>")
    elif case == "metadata":
        xml = xml.replace(f"<AtomID>{PROFILE}", f"<AtomID>{OFFLINE}")
    else:
        xml += contained_profile("other", uuid=OFFLINE)
        monkeypatch.setattr("hmcpctl.operations.lpar.profiles.core._MAX_PROFILES", 1)
    mock_hmc.get(path).respond(200, text=feed(xml))
    async with client() as hmc:
        conversion = Mock(wraps=xmlutil.element_to_dict)
        monkeypatch.setattr(xmlutil, "element_to_dict", conversion)
        row = await api.get_lpar(hmc, LPAR)
    assert row and row.uuid == LPAR and row.profile_source == "unavailable"
    assert not any(
        call.args[0].tag == f"{{{UOM}}}LogicalPartitionProfile"
        for call in conversion.call_args_list
    )


async def test_size_check_converts_each_accepted_profile_once(mock_hmc, monkeypatch):
    fleet(mock_hmc, "<DefaultProfileName>saved</DefaultProfileName>")
    path = PARTITION + "/LogicalPartitionProfile"
    xml = contained_profile("saved")
    mock_hmc.get(path).respond(200, text=feed(xml))
    detail = mock_hmc.get(path + "/" + PROFILE).respond(200, text=xml)
    async with client() as hmc:
        conversion = Mock(wraps=xmlutil.element_to_dict)
        monkeypatch.setattr(xmlutil, "element_to_dict", conversion)
        monkeypatch.setattr("hmcpctl.operations.lpar.profiles.core.LIMIT", 1)
        row = await api.get_lpar(hmc, LPAR)
    assert row and row.uuid == LPAR and row.profile_source == "unavailable"
    assert not detail.called
    assert (
        sum(
            call.args[0].tag == f"{{{UOM}}}LogicalPartitionProfile"
            for call in conversion.call_args_list
        )
        == 1
    )
