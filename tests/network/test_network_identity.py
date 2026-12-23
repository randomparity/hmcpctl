"""Compare member fields, typed links and location claims through the client."""

import httpx
import pytest
from resource_uuid_cases import INVALID_UUIDS, MIXED, VALID_UUIDS
from test_network_response import (
    ADAPTER,
    FEED,
    MEMBER,
    NETWORK,
    PARENT,
    _check_layers,
    _check_reply,
    _entry,
    _member_reply,
    _owner,
    _resource,
    _switch_content,
    _target_link,
)

from hmcpctl.documents.common import UOM_NS

pytestmark = pytest.mark.asyncio
families = pytest.mark.parametrize("family", [NETWORK, ADAPTER])


def _feed(entries, headers=()):
    return httpx.Response(200, text=FEED + entries + "</feed>", headers=headers)


@pytest.mark.parametrize("method", ["GET", "PUT"])
@pytest.mark.parametrize(
    "family,field",
    [(kind, tag) for kind in (NETWORK, ADAPTER) for tag in ("id", "wrapped", "AtomID")]
    + [(ADAPTER, "AdapterUUID")],
)
@pytest.mark.parametrize("value", [*VALID_UUIDS, *INVALID_UUIDS])
async def test_field_corpus(mock_hmc, family, method, field, value):
    identifier = value if value in VALID_UUIDS else MIXED
    fields = ""
    if field == "AtomID":
        fields = f"<Metadata><Atom><AtomID>{value}</AtomID></Atom></Metadata>"
    elif field == "AdapterUUID":
        fields = f"<AdapterUUID>{value}</AdapterUUID>"
    else:
        identifier = f"urn:uuid:{value}" if field == "wrapped" else value
    resource = f'<{family} xmlns="{UOM_NS}">{fields}</{family}>'
    entry = f"<entry><id>{identifier}</id><content>{resource}</content></entry>"
    valid = value in VALID_UUIDS or (field == "id" and value == "urn:uuid:" + MIXED)
    await _check_reply(mock_hmc, method, family, _feed(entry), valid)


@families
@pytest.mark.parametrize("method", ["GET", "PUT"])
@pytest.mark.parametrize("other", [MEMBER.upper(), MIXED])
@pytest.mark.parametrize("prefix", ["<AtomID>", "<id>urn:uuid:"])
async def test_metadata(mock_hmc, family, method, other, prefix):
    entry = _entry(family).replace(prefix + MEMBER, prefix + other)
    await _check_reply(mock_hmc, method, family, _feed(entry), other != MIXED)


@pytest.mark.parametrize("method", ["GET", "PUT"])
@pytest.mark.parametrize("other", [MEMBER.upper(), MIXED])
async def test_adapter_fields(mock_hmc, method, other):
    entry = _entry(ADAPTER, f"<AdapterUUID>{other}</AdapterUUID>")
    await _check_reply(mock_hmc, method, ADAPTER, _feed(entry), other != MIXED)


@families
@pytest.mark.parametrize("method", ["GET", "PUT"])
@pytest.mark.parametrize("rel", ["SELF", "alternate", "edit", "related"])
@pytest.mark.parametrize("other", [MIXED, MEMBER.lower()])
async def test_entry_link(mock_hmc, family, method, *, rel, other):
    link = _target_link(f"/{family}/{other}", rel)
    entry = (
        f"<entry><id>{MEMBER}</id>{link}<content>{_resource(family)}</content></entry>"
    )
    valid = other != MIXED or rel == "related"
    await _check_reply(mock_hmc, method, family, _feed(entry), valid)


@families
@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize(
    "fault", ["exact", "case", "metadata", "missing", "split", "ok"]
)
async def test_inventory(mock_hmc, family, first, fault):
    one = _entry(family)
    values = {"exact": MEMBER, "case": MEMBER.lower()}
    other = one.replace(MEMBER, values.get(fault, MIXED))
    if fault == "metadata":
        other = other.replace(f"<AtomID>{MIXED}", f"<AtomID>{MEMBER}")
    entries = one + other if first else other + one
    headers = [
        ("Location", MIXED.upper() if fault == "split" else MEMBER),
        ("Content-Location", MEMBER.lower()),
    ]
    if fault == "missing":
        entries = ""
    if fault == "exact":
        headers = []
    reply = _feed("<id>feed</id>" + entries, headers)
    await _check_reply(mock_hmc, "GET", family, reply, fault == "ok")


@families
@pytest.mark.parametrize("method", ["GET", "PUT"])
@pytest.mark.parametrize("name", ["Location", "Content-Location"])
@pytest.mark.parametrize("second", ["", MEMBER, MEMBER.lower(), MIXED])
async def test_repeat(mock_hmc, family, method, *, name, second):
    headers = [(name, MEMBER), (name.lower(), second)]
    reply = _feed(_entry(family), headers)
    await _check_reply(mock_hmc, method, family, reply, False)


@families
@pytest.mark.parametrize("method", ["GET", "PUT"])
@pytest.mark.parametrize("name", ["Location", "Content-Location"])
@pytest.mark.parametrize("other", [MEMBER.upper(), MIXED])
async def test_header_match(mock_hmc, family, method, *, name, other):
    reply = _feed(_entry(family), [(name, other)])
    await _check_reply(mock_hmc, method, family, reply, other != MIXED)


@families
@pytest.mark.parametrize("body", ["bare", "link", "none", "empty"])
@pytest.mark.parametrize("other", [MEMBER.upper(), MIXED])
async def test_sparse_put(mock_hmc, family, body, other):
    link = _target_link(f"/{family}/{MEMBER}", "edit")
    resource = f'<{family} xmlns="{UOM_NS}"/>'
    entry = f"<entry>{link}<content>{resource}</content></entry>"
    xml = {
        "bare": _resource(family),
        "link": FEED + entry + "</feed>",
        "none": "",
        "empty": resource,
    }[body]
    headers = [("Location", other)]
    if body == "none":
        headers.append(("Content-Location", MEMBER))
    reply = httpx.Response(201, content=xml, headers=headers)
    await _check_reply(
        mock_hmc, "PUT", family, reply, body == "empty" or other != MIXED
    )


@families
@pytest.mark.parametrize("method", ["GET", "PUT"])
async def test_collection_header(mock_hmc, family, method):
    headers = [("Location", MEMBER), ("Content-Location", "/" + family)]
    await _check_reply(mock_hmc, method, family, _feed(_entry(family), headers), True)


both_methods = pytest.mark.parametrize("method", ["GET", "PUT"])
both_orders = pytest.mark.parametrize("first", [True, False])


@both_methods
@both_orders
@pytest.mark.parametrize("alias", [MIXED, VALID_UUIDS[-1]])
async def test_shared_uuid(mock_hmc, method, first, alias):
    member = _target_link(f"/LogicalPartition/{PARENT}/{ADAPTER}/{MEMBER}", "SELF")
    content = _switch_content(ADAPTER, f"/ManagedSystem/{MIXED}/VirtualSwitch/{MEMBER}")
    extra = _target_link(f"../{alias}/{MEMBER.lower()}") * 2
    parts = extra + member + content if first else member + content + extra
    await _check_reply(mock_hmc, method, ADAPTER, _member_reply(parts), alias == MIXED)


@both_orders
@pytest.mark.parametrize("second", [MIXED, PARENT])
async def test_adapter_switch_systems(mock_hmc, first, second):
    link = _target_link(f"/VirtualSwitch/{MEMBER}")
    first_row = _entry(ADAPTER).replace("</entry>", link + "</entry>")
    alias = _target_link(f"../{MIXED}/{MEMBER}")
    first_row = first_row.replace(
        f"/{ADAPTER}/", f"/LogicalPartition/{PARENT}/{ADAPTER}/"
    )
    link = _target_link(f"/ManagedSystem/{second}/VirtualSwitch/{PARENT}")
    second_row = (
        _entry(ADAPTER).replace(MEMBER, MIXED).replace("</entry>", link + "</entry>")
    )
    rows = [alias, first_row, second_row]
    await _check_reply(
        mock_hmc,
        "GET",
        ADAPTER,
        _feed("".join(rows if first else rows[::-1])),
        second == MIXED,
    )


@families
@both_methods
@pytest.mark.parametrize(
    "location", ["SELF", "parent", "feed", "header", "alias", "unknown"]
)
async def test_owner_scope(mock_hmc, family, method, location):
    base = f"/{_owner(family)}/{MIXED}"
    path = f"{base}/{family}"
    full = f"{path}/{MEMBER}"
    claims = {
        "SELF": _target_link(full, "SELF"),
        "parent": _target_link(base, "parent"),
        "alias": _target_link(f"{base}/{MEMBER}"),
        "unknown": _target_link(f"{base}/{VALID_UUIDS[-1]}"),
    }
    headers = [("Content-Location", full)] if location == "header" else []
    feed = _target_link(path, "SELF") if location == "feed" else ""
    row = _member_reply(
        claims.get(location, "") + f"<content>{_resource(family)}</content>"
    )
    reply = httpx.Response(
        200, text=row.text.replace(FEED, FEED + feed), headers=headers
    )
    await _check_layers(
        mock_hmc, method, family, reply, link_valid=True, valid=location == "unknown"
    )


@families
@both_methods
@pytest.mark.parametrize("other", [PARENT, MIXED])
async def test_switch_claim(mock_hmc, family, method, other):
    content = _switch_content(family, f"/VirtualSwitch/{PARENT}")
    link = _target_link(f"/VirtualSwitch/{other}")
    await _check_reply(
        mock_hmc, method, family, _member_reply(link + content), other == PARENT
    )


@both_orders
@pytest.mark.parametrize(
    "field,other,valid",
    [
        ("LocalPartitionID", "01", True),
        ("LocalPartitionID", "2", False),
        ("LocalPartitionID", "-1", False),
        ("VirtualSwitchID", "１", False),
    ],
)
async def test_partition_numbers(mock_hmc, first, field, other, valid):
    rows = [
        _entry(ADAPTER, f"<{field}>{value}</{field}>").replace(MEMBER, key)
        for key, value in [(MEMBER, "1"), (MIXED, other)]
    ]
    await _check_reply(
        mock_hmc, "GET", ADAPTER, _feed("".join(rows if first else rows[::-1])), valid
    )


@families
@both_orders
@pytest.mark.parametrize(
    "name,number,other,valid",
    [
        ("A", "00", "A", True),
        ("A", "00", "a", False),
        ("A", "1", "a", True),
        ("A", "1", "A", False),
        ("", "0", "A", False),
        (" A", "0", "A", False),
    ],
)
async def test_switch_join(mock_hmc, family, *, first, name, number, other, valid):
    tag = "VswitchID" if family == NETWORK else "VirtualSwitchID"

    def row(key, num=None, label=None, switch=None):
        text = f"<{tag}>{num}</{tag}>" if num is not None else ""
        if label is not None:
            text += f"<VirtualSwitchName>{label}</VirtualSwitchName>"
        entry = _entry(family, text).replace(MEMBER, key)
        link = _target_link(f"/VirtualSwitch/{switch}") if switch else ""
        return entry.replace("</entry>", link + "</entry>")

    rows = [
        row(MEMBER, "0", name),
        row(MIXED, number, None, PARENT),
        row(VALID_UUIDS[-1], None, other, PARENT),
    ]
    await _check_reply(
        mock_hmc, "GET", family, _feed("".join(rows if first else rows[::-1])), valid
    )


@families
@pytest.mark.parametrize("number", ["0", "1", ""])
@pytest.mark.parametrize("other", [MIXED.lower(), PARENT])
async def test_put_switch(mock_hmc, family, number, other):
    tag = "VswitchID" if family == NETWORK else "VirtualSwitchID"
    content = _switch_content(family, f"/VirtualSwitch/{other}")
    content = content.replace(f"</{family}>", f"<{tag}>{number}</{tag}></{family}>")
    reply = _member_reply(content)
    sent = MIXED if family == NETWORK else None
    valid = number == "0" and (sent is None or other == MIXED.lower())
    await _check_reply(
        mock_hmc, "PUT", family, reply, valid, switch_id=0, switch_uuid=sent
    )


@both_orders
@pytest.mark.parametrize("label", ["opaque", "OPAQUE"])
async def test_opaque_switch(mock_hmc, first, label):
    rows = [
        _entry(NETWORK, f"<VswitchID>0</VswitchID><VSwitch>{value}</VSwitch>").replace(
            MEMBER, key
        )
        for key, value in [(MEMBER, "opaque"), (MIXED, label)]
    ]
    await _check_reply(
        mock_hmc,
        "GET",
        NETWORK,
        _feed("".join(rows if first else rows[::-1])),
        label == "opaque",
    )


@pytest.mark.parametrize(
    "sent,owner,member,valid",
    [
        (MIXED, PARENT.upper(), False, True),
        (MIXED, PARENT, True, False),
        (MIXED, VALID_UUIDS[-1], False, False),
        (None, VALID_UUIDS[-1], False, True),
    ],
)
async def test_sent_switch(mock_hmc, *, sent, owner, member, valid):
    alias = _target_link(f"/ManagedSystem/{owner}/{MIXED.lower()}")
    entry = f"<entry><id>{MIXED}</id><content>{_resource(NETWORK)}</content></entry>"
    entry = entry.replace(MEMBER, MIXED) if member else ""
    await _check_layers(
        mock_hmc,
        "PUT",
        NETWORK,
        _feed(alias + entry),
        link_valid=True,
        valid=valid,
        switch_uuid=sent,
    )
