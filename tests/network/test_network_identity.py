"""Compare member fields, typed links and location claims through the client."""

import httpx
import pytest
from resource_uuid_cases import INVALID_UUIDS, MIXED, VALID_UUIDS
from test_network_response import (
    ADAPTER,
    FEED,
    MEMBER,
    NETWORK,
    _check_reply,
    _entry,
    _resource,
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
