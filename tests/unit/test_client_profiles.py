"""Fixed profile routes, raw preservation and exact HMC/partition containment."""

import codecs
import xml.etree.ElementTree as ET
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from conftest import live_fixture
from defusedxml.common import EntitiesForbidden
from defusedxml.ElementTree import fromstring
from resource_uuid_cases import INVALID_UUIDS, MIXED

from hmcpctl.client.client_profiles import (
    NativeProfile,
    profile_path,
    read_native_profile,
    require_fresh_profile,
    write_native_profile,
)
from hmcpctl.client.core import HMCClient
from hmcpctl.config import HMCConfig
from hmcpctl.documents.partition_profile import ATOM, UOM, N
from hmcpctl.errors import HMCError

P = "11111111-1111-4111-8111-111111111111"
S = "22222222-2222-4222-8222-222222222222"
F = "33333333-3333-4333-8333-333333333333"


def native_xml(*, href=None, uuid=F, published="before"):
    href = href or f"https://hmc.test:443/rest/api/uom/LogicalPartition/{P}"
    return f'''<entry xmlns="{ATOM}"><id>urn:uuid:{uuid}</id><published>{published}</published><content>
      <LogicalPartitionProfile xmlns="{UOM}" schemaVersion="V1_0">
      <Metadata><Atom><AtomID>{uuid}</AtomID><AtomCreated>created</AtomCreated></Atom></Metadata>
      <AssociatedPartition kb="ROR" href="{href}"/>
      <ProfileName kb="CUR">saved</ProfileName><ProfileType kb="ROR">REG_LPAR_PROFILE_TYPE</ProfileType><SettingID kb="ROO">17</SettingID>
      </LogicalPartitionProfile></content></entry>'''


def client(*responses):
    hmc = MagicMock(spec=HMCClient)
    hmc.config = HMCConfig.from_mapping({"host": "hmc.test", "user": "test"})
    hmc._request_with_uuid_path_arguments = AsyncMock(side_effect=responses)
    return hmc


def response(xml=None, *, status=200, etag="opaque"):
    return httpx.Response(
        status,
        content=native_xml() if xml is None else xml,
        headers={"ETag": etag} if etag else {},
    )


@pytest.mark.asyncio
async def test_native_read_retains_xml_etag_identity_and_fixed_route():
    hmc = client(response())
    r = await read_native_profile(hmc, "LogicalPartition", P, F, S)
    assert (r.uuid, r.name, r.setting_id, r.etag) == (F, "saved", "17", "opaque")
    assert r.raw == native_xml()
    assert r.element.tag == N + "LogicalPartitionProfile"
    assert hmc._request_with_uuid_path_arguments.call_args.args == (
        "GET",
        f"/rest/api/uom/LogicalPartition/{P}/LogicalPartitionProfile/{F}",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("charset", [False, True])
@pytest.mark.parametrize(
    "declared,codec,bom",
    [
        ("UTF-8", "utf-8", b""),
        ("UTF-16", "utf-16-le", codecs.BOM_UTF16_LE),
        ("UTF-16", "utf-16-be", codecs.BOM_UTF16_BE),
        ("UTF-32", "utf-32-le", codecs.BOM_UTF32_LE),
        ("UTF-32", "utf-32-be", codecs.BOM_UTF32_BE),
        ("ISO-8859-1", "latin-1", b""),
    ],
)
async def test_native_profile_preserves_declared_text(declared, codec, bom, charset):
    xml = f"<?xml version='1.0' encoding='{declared}'?>\r\n" + native_xml().replace(
        "saved", "café"
    )
    media = "application/atom+xml" + (f"; charset={declared}" if charset else "")
    reply = httpx.Response(
        200,
        content=bom + xml.encode(codec),
        headers={"Content-Type": media, "ETag": "opaque"},
    )
    result = await read_native_profile(client(reply), "LogicalPartition", P, F, S)
    assert (result.uuid, result.name, result.setting_id, result.etag) == (
        F,
        "café",
        "17",
        "opaque",
    )
    assert result.raw == xml
    assert result.element.findtext(N + "ProfileName") == "café"
    assert result.resource["ProfileName"] == "café"
    assert result.resource["Metadata"]["Atom"]["AtomID"] == F


@pytest.mark.asyncio
async def test_native_profile_honors_http_charset_without_xml_declaration():
    xml = native_xml().replace("saved", "café")
    reply = httpx.Response(
        200,
        content=xml.encode("latin-1"),
        headers={"Content-Type": "application/atom+xml; charset=ISO-8859-1"},
    )
    result = await read_native_profile(client(reply), "LogicalPartition", P, F, S)
    assert result.raw == xml
    assert result.name == result.resource["ProfileName"] == "café"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        native_xml().replace("saved", "café").encode("latin-1"),
        b'<?xml version="1.0" encoding="unknown"?>' + native_xml().encode(),
        b'<?xml version="1.0" encoding="unicode-escape"?>' + native_xml().encode(),
        native_xml().encode("utf-16")[:-1],
    ],
)
async def test_native_profile_rejects_invalid_encoding(body):
    with pytest.raises(
        HMCError,
        match=f"GET /rest/api/uom/LogicalPartition/{P}/LogicalPartitionProfile/{F}",
    ):
        await read_native_profile(client(response(body)), "LogicalPartition", P, F, S)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "xml",
    [
        native_xml(uuid=S),
        native_xml().replace(f"<AtomID>{F}", f"<AtomID>{S}"),
        native_xml().replace(f"<AtomID>{F}", f"<AtomID>urn:uuid:{F}"),
        native_xml().replace(f"<AtomID>{F}", f"<AtomID>{F} "),
        native_xml().replace("<id>", "<id> "),
        native_xml().replace("<id>", f"<id>urn:uuid:{S}</id><id>"),
        native_xml().replace("</content>", "</content><content><other/></content>"),
        native_xml(href=f"https://hmc.test/rest/api/uom/LogicalPartition/{S}"),
    ],
)
async def test_native_profile_checks_encoded_identity_and_parent(xml):
    reply = response(xml.encode("utf-16"))
    with pytest.raises(
        ValueError, match="identity differs|different partition|ambiguous"
    ):
        await read_native_profile(client(reply), "LogicalPartition", P, F, S)


@pytest.mark.asyncio
async def test_native_profile_size_limit_counts_decoded_utf8_bytes(monkeypatch):
    xml = '<?xml version="1.0" encoding="ISO-8859-1"?>' + native_xml().replace(
        "saved", "café"
    )
    bound = "hmcpctl.documents.partition_profile._MAX_PROFILE_BYTES"
    monkeypatch.setattr(bound, len(xml.encode()))
    reply = response(xml.encode("latin-1"))
    assert (
        await read_native_profile(client(reply), "LogicalPartition", P, F, S)
    ).raw == xml
    monkeypatch.setattr(bound, len(xml.encode()) - 1)
    with pytest.raises(ValueError, match="exceeds the response bound"):
        await read_native_profile(
            client(response(xml.encode("latin-1"))), "LogicalPartition", P, F, S
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("upper_caller", [False, True])
@pytest.mark.parametrize("upper_entry", [False, True])
@pytest.mark.parametrize("upper_parent", [False, True])
async def test_native_profile_uuid_case(upper_caller, upper_entry, upper_parent):
    parent = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    profile = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
    system = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    caller_parent = parent.upper() if upper_caller else parent
    caller_profile = profile.upper() if upper_caller else profile
    caller_system = system.upper() if upper_caller else system
    linked_parent = parent.upper() if upper_parent else parent
    linked_system = system.upper() if upper_parent else system
    raw = native_xml(
        uuid=profile.upper() if upper_entry else profile,
        href=f"https://hmc.test/rest/api/uom/ManagedSystem/{linked_system}/LogicalPartition/{linked_parent}",
    ).replace(">17</SettingID>", ">MiXeD-SettingID</SettingID>")
    hmc = client(response(raw))
    result = await read_native_profile(
        hmc, "LogicalPartition", caller_parent, caller_profile, caller_system
    )
    assert result.uuid == caller_profile
    assert result.raw == raw and result.setting_id == "MiXeD-SettingID"
    assert (
        hmc._request_with_uuid_path_arguments.call_args.args[1]
        == f"/rest/api/uom/LogicalPartition/{caller_parent}/LogicalPartitionProfile/{caller_profile}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["logicalpartition", "VirtualIOServer"])
async def test_native_profile_uuid_case_keeps_resource_kind(kind):
    with pytest.raises(ValueError):
        await read_native_profile(
            client(
                response(native_xml(href=f"https://hmc.test/rest/api/uom/{kind}/{P}"))
            ),
            "LogicalPartition",
            P,
            F,
            S,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "href",
    [
        f"https://other.test:443/rest/api/uom/LogicalPartition/{P}",
        f"https://hmc.test:12443/rest/api/uom/LogicalPartition/{P}",
        f"https://user@hmc.test/rest/api/uom/LogicalPartition/{P}",
        f"https://hmc.test/rest/api/uom/LogicalPartition/{S}",
        f"https://hmc.test/rest/api/uom/VirtualIOServer/{P}",
        f"https://hmc.test/rest/api/uom/LogicalPartition/{P}?query=1",
    ],
)
async def test_parent_or_hmc_confusion_refused(href):
    hmc = client(response(native_xml(href=href)))
    with pytest.raises(ValueError):
        await read_native_profile(hmc, "LogicalPartition", P, F, S)


@pytest.mark.asyncio
async def test_vios_and_managed_system_anchored_parent_are_contained():
    hmc = client(
        response(
            native_xml(
                href=f"https://hmc.test/rest/api/uom/ManagedSystem/{S}/VirtualIOServer/{P}"
            )
        )
    )
    r = await read_native_profile(hmc, "VirtualIOServer", P, F, S)
    assert r.uuid == F


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        native_xml(uuid=S),
        "<entry/>",
        native_xml().replace('<SettingID kb="ROO">17</SettingID>', ""),
    ],
)
async def test_foreign_or_malformed_identity_refused(raw):
    hmc = client(response(raw))
    with pytest.raises(ValueError):
        await read_native_profile(hmc, "LogicalPartition", P, F, S)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw,cause_type",
    [
        ("<entry", ET.ParseError),
        (
            '<!DOCTYPE entry [<!ENTITY unsafe "value">]><entry>&unsafe;</entry>',
            EntitiesForbidden,
        ),
    ],
)
async def test_native_profile_xml_failures_name_the_contained_get(raw, cause_type):
    hmc = client(response(raw))
    path = f"/rest/api/uom/LogicalPartition/{P}/LogicalPartitionProfile/{F}"
    with pytest.raises(HMCError) as caught:
        await read_native_profile(hmc, "LogicalPartition", P, F, S)
    assert f"GET {path}" in str(caught.value)
    assert isinstance(caught.value.__cause__, ValueError)
    assert isinstance(caught.value.__cause__.__cause__, cause_type)
    assert caught.value.body is None
    hmc._request_with_uuid_path_arguments.assert_awaited_once()


@pytest.mark.asyncio
async def test_non_success_native_read_is_not_absence():
    hmc = client(response(status=404))
    with pytest.raises(HMCError):
        await read_native_profile(hmc, "LogicalPartition", P, F, S)


@pytest.mark.asyncio
async def test_native_post_carries_opaque_if_match_and_preserves_document():
    hmc = client(response(), response(status=200))
    r = await read_native_profile(hmc, "LogicalPartition", P, F, S)
    await write_native_profile(hmc, "LogicalPartition", P, r.element, r)
    call = hmc._request_with_uuid_path_arguments.call_args
    assert call.args == (
        "POST",
        f"/rest/api/uom/LogicalPartition/{P}/LogicalPartitionProfile/{F}",
    )
    assert call.kwargs["headers"]["If-Match"] == "opaque"
    assert ET.fromstring(call.kwargs["content"]).find(N + "SettingID").text == "17"
    assert "X-HMC-Schema-Version" not in call.kwargs["headers"]
    with pytest.raises(ValueError):
        await write_native_profile(
            hmc, "LogicalPartition", P, r.element, replace(r, etag=None)
        )


@pytest.mark.asyncio
async def test_native_write_failure_carries_hmc_message():
    token = "tok-session-E5f6G7h8"
    body = live_fixture("rest-profile-create-name-too-long")["body"]
    body = body.replace("&lt;REDACTED-SESSION&gt;", token).replace(
        "HSCL059F", f"HSCL059F {token}"
    )
    hmc = client(response(), httpx.Response(500, text=body))
    r = await read_native_profile(hmc, "LogicalPartition", P, F, S)
    with pytest.raises(HMCError) as raised:
        await write_native_profile(hmc, "LogicalPartition", P, r.element)
    assert "HSCL059F <redacted>" in str(raised.value) and "31 characters" in str(
        raised.value
    )
    assert "HSCL059F" in raised.value.body
    assert token not in f"{raised.value} {raised.value.body}"


@pytest.mark.parametrize("cut", ["message-less", "not-xml"])
@pytest.mark.asyncio
async def test_native_write_failure_never_carries_echoed_headers(cut):
    body = live_fixture("rest-profile-create-name-too-long")["body"]
    if cut == "message-less":
        start, end = body.index("<Message"), body.index("</Message>") + 10
        body = body[:start] + body[end:]
    else:
        body = body[body.index("<RequestHeaders") :]
    hmc = client(response(), httpx.Response(500, text=body))
    r = await read_native_profile(hmc, "LogicalPartition", P, F, S)
    with pytest.raises(HMCError) as raised:
        await write_native_profile(hmc, "LogicalPartition", P, r.element)
    assert "REDACTED-SESSION" not in str(raised.value)
    assert "REDACTED-SESSION" not in (raised.value.body or "")


@pytest.mark.asyncio
async def test_freshness_matches_selectors_and_xml_in_any_letter_case():
    raw = native_xml(uuid=MIXED)
    hmc = client(response(raw), response(raw))
    a = await read_native_profile(hmc, "LogicalPartition", P, MIXED.lower(), S)
    b = await read_native_profile(hmc, "LogicalPartition", P, MIXED.upper(), S)
    assert hmc._request_with_uuid_path_arguments.call_args.args == (
        "GET",
        f"/rest/api/uom/LogicalPartition/{P}/LogicalPartitionProfile/{MIXED.upper()}",
    )
    require_fresh_profile(a, b)
    require_fresh_profile(a, replace(b, raw=native_xml(uuid=MIXED.upper())))
    with pytest.raises(ValueError, match="content/identity changed"):
        require_fresh_profile(a, replace(b, raw=native_xml(uuid=F)))
    with pytest.raises(ValueError, match="ETag"):
        require_fresh_profile(a, replace(b, etag="Opaque"))
    for invalid in INVALID_UUIDS:
        with pytest.raises(ValueError):
            require_fresh_profile(replace(a, uuid=invalid), replace(b, uuid=invalid))


def nested_profile(raw=None, uuid=MIXED):
    """A saved read that holds one UUID in every place known to name a resource."""
    link = f"https://hmc.test/rest/api/uom/LogicalPartition/{uuid}"
    raw = (
        raw
        or f"""<entry xmlns="{ATOM}"><id>urn:uuid:{uuid}</id>
      <link rel="SELF" href="{link}/LogicalPartitionProfile/{uuid}/{uuid}?group=None"/>
      <content><LogicalPartitionProfile xmlns="{UOM}">
      <Metadata><Atom><AtomID>{uuid}</AtomID></Atom></Metadata>
      <AssociatedPartition kb="ROR" href="{link}"/>
      <ProfileName>{MIXED}</ProfileName><Description>{link.lower()}</Description>
      <PowerControlPartitions><link href="{link}"/><link href="{link}/bad-Id"/>
      </PowerControlPartitions>
      <Port kb="CUD"><Metadata><Atom><AtomID kb="ROO">{uuid}</AtomID></Atom></Metadata>
      <PartitionUUID>{uuid}</PartitionUUID><AssignedUUIDs>{MIXED}</AssignedUUIDs></Port>
      </LogicalPartitionProfile></content></entry>"""
    )
    # The link that is not made of UUIDs only compares as text, so it keeps one spelling.
    raw = raw.replace(f"{uuid}/bad-Id", f"{MIXED}/bad-Id")
    return NativeProfile(uuid, "saved", "17", "opaque", fromstring(raw), raw, {})


@pytest.mark.parametrize("respell", [str.lower, str.upper])
def test_freshness_ignores_letter_case_in_nested_resource_uuids(respell):
    before, after = nested_profile(), nested_profile(uuid=respell(MIXED))
    saved = [(r.raw, ET.tostring(r.element)) for r in (before, after)]
    require_fresh_profile(before, after)
    require_fresh_profile(after, before)
    assert saved == [(r.raw, ET.tostring(r.element)) for r in (before, after)]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        *(
            (place + MIXED, place + value)
            for place in (
                "<id>urn:uuid:",
                "<Atom><AtomID>",
                '<AtomID kb="ROO">',
                "<PartitionUUID>",
                'kb="ROR" href="https://hmc.test/rest/api/uom/LogicalPartition/',
                "/LogicalPartitionProfile/",
            )
            for value in (F, "", MIXED[:-1])
        ),
        (f"<PartitionUUID>{MIXED}</PartitionUUID>", ""),
        ("<id>urn:uuid:", "<id>"),
        ("https://hmc.test", "https://HMC.test"),
        ("group=None", "group=none"),
        (f"{MIXED}/bad-Id", f"{MIXED.upper()}/bad-Id"),
        (f"<ProfileName>{MIXED}", f"<ProfileName>{MIXED.upper()}"),
        (f"<AssignedUUIDs>{MIXED}", f"<AssignedUUIDs>{MIXED.upper()}"),
        (f"{MIXED.lower()}</Description>", f"{MIXED}</Description>"),
        ('kb="CUD"', 'kb="cud"'),
        ("<Port ", '<Port ksv="V1_0" '),
        ("</Port>", "<Added/></Port>"),
    ],
)
def test_freshness_still_refuses_every_other_difference(old, new):
    before = nested_profile()
    assert old in before.raw
    after = nested_profile(before.raw.replace(old, new))
    with pytest.raises(ValueError, match="content/identity changed"):
        require_fresh_profile(before, after)


def test_freshness_compares_malformed_uuids_as_text():
    lower, upper = (
        nested_profile(nested_profile().raw.replace(MIXED, case(MIXED[:-1])))
        for case in (str.lower, str.upper)
    )
    with pytest.raises(ValueError, match="content/identity changed"):
        require_fresh_profile(lower, upper)


@pytest.mark.asyncio
async def test_freshness_ignores_only_outer_publication_text():
    hmc = client(response(), response(native_xml(published="later")))
    a = await read_native_profile(hmc, "LogicalPartition", P, F, S)
    b = await read_native_profile(hmc, "LogicalPartition", P, F, S)
    require_fresh_profile(a, b)
    for raw in [
        native_xml().replace("created", "changed"),
        native_xml().replace(
            "<published>before</published>",
            '<published attr="changed">before</published>',
        ),
    ]:
        with pytest.raises(ValueError):
            require_fresh_profile(a, replace(b, raw=raw))
    with pytest.raises(ValueError):
        require_fresh_profile(a, replace(b, etag="other"))


@pytest.mark.parametrize(
    "args",
    [
        ("LogicalPartition", "../other", F),
        ("Other", P, F),
        ("VirtualIOServer", P, "bad/id"),
    ],
)
def test_invalid_paths_refused_before_transport(args):
    with pytest.raises((ValueError, HMCError)):
        profile_path(*args)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 202, 204])
async def test_native_delete_preserves_acceptance_status_and_never_sends_conditional_delete(
    status,
):
    from hmcpctl.client.client_profiles import delete_native_profile

    hmc = client(response(status=status))
    assert await delete_native_profile(hmc, "LogicalPartition", P, F) == status
    call = hmc._request_with_uuid_path_arguments.call_args
    assert call.args == (
        "DELETE",
        f"/rest/api/uom/LogicalPartition/{P}/LogicalPartitionProfile/{F}",
    )
    assert "If-Match" not in call.kwargs["headers"]


@pytest.mark.asyncio
@pytest.mark.parametrize("uuid", ["not-a-uuid", F.replace("-", ""), "g" * 36])
async def test_native_profile_uuid_case_rejects_malformed_return(uuid):
    with pytest.raises(ValueError, match="identity differs"):
        await read_native_profile(
            client(response(native_xml(uuid=uuid))), "LogicalPartition", P, F, S
        )
