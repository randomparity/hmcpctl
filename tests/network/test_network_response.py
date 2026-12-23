"""Offline observations through the four HMC client paths."""

import traceback
from unittest.mock import patch

import httpx
import pytest
from conftest import live_response, make_config
from resource_uuid_cases import INVALID_UUIDS, MIXED, VALID_UUIDS

from hmcpctl.client.core import MEDIA_UOM, HMCClient
from hmcpctl.documents.adapters import ClientNetworkAdapterSpec
from hmcpctl.documents.common import UOM_NS
from hmcpctl.errors import HMCError
from hmcpctl.xmlutil import ATOM_NS, parse_feed

PARENT = "00000003-aBcD-4ef0-8abc-000000000003"
MEMBER = "00000008-AbCd-4ef0-8abc-000000000008"
NETWORK = "VirtualNetwork"
ADAPTER = "ClientNetworkAdapter"
SEARCH = "http://a9.com/-/spec/opensearch/1.1/"
REGISTRY = "http://www.iana.org/assignments/relation/"
FEED = f'<feed xmlns="{ATOM_NS}" xmlns:s="{SEARCH}">'
EMPTY = FEED + "</feed>"
pytestmark = pytest.mark.asyncio


@pytest.fixture(params=[NETWORK, ADAPTER])
def family(request):
    return request.param


@pytest.fixture(params=["GET", "PUT"])
def method(request):
    return request.param


def _resource(family, extra=""):
    field = "NetworkVLANID" if family == NETWORK else "PortVLANID"
    return (
        f'<{family} xmlns="{UOM_NS}" schemaVersion="V1_0">'
        f"<Metadata><Atom><AtomID>{MEMBER}</AtomID><AtomCreated>1</AtomCreated></Atom></Metadata>"
        f'<{field} kb="CUR" kxe="false">1</{field}>'
        f'<DeviceName ksv="V1_0">eth0</DeviceName>{extra}</{family}>'
    )


def _entry(family, extra=""):
    return (
        f'<entry xmlns="{ATOM_NS}"><id>urn:uuid:{MEMBER}</id><title>{family}:1</title>'
        f'<link rel="related" type="text/html" href="/help"/>'
        f'<link rel="related" href="/console"/>'
        f'<link rel="SELF" href="/{family}/{MEMBER}"/>'
        f'<link rel="alternate" type="{MEDIA_UOM}; type={family}" href="/{family}/{MEMBER}"/>'
        f'<content type="application/xml; type={family}">{_resource(family, extra)}</content>'
        "</entry>"
    )


async def _call(
    router, method, family, response, *, absence=False, switch_id=None, switch_uuid=None
):
    parent = "ManagedSystem" if family == NETWORK else "LogicalPartition"
    path = f"/rest/api/uom/{parent}/{PARENT}/{family}"
    route = (router.get(path) if method == "GET" else router.put(path)).mock(
        return_value=response
    )
    async with HMCClient(make_config()) as client:
        if method == "GET":
            if family == NETWORK:
                return await client.list_virtual_networks(PARENT)
            return await client.list_adapters(
                PARENT, ADAPTER, allow_empty_network=absence
            )
        if family == NETWORK:
            result = await client.create_virtual_network(
                PARENT,
                "net",
                1,
                0 if switch_id is None else switch_id,
                switch_uuid=switch_uuid,
            )
        else:
            result = await client.add_network_adapter(
                PARENT, ClientNetworkAdapterSpec(1, virtual_switch_id=switch_id)
            )
        request = route.calls.last.request
        assert request.headers["Accept"] == "*/*"
        assert request.headers["Content-Type"] == f"{MEDIA_UOM}; type={family}"
        assert "X-HMC-Schema-Version" not in request.headers
        return result


@pytest.mark.parametrize("peer", ["VolumeGroup", "VirtualIOServer", "FutureField"])
@pytest.mark.parametrize(
    "where", ["resource", "scalar", "metadata", "atom", "feed", "author"]
)
@pytest.mark.parametrize("first", [True, False])
async def test_misplaced(mock_hmc, family, method, peer, *, where, first):
    extra = f'<{peer} xmlns="{UOM_NS}" kb="ROR" kxe="false">value</{peer}>'
    entry = _entry(family).replace("<title>", "<author><name>x</name></author><title>")
    xml = FEED + entry + "</feed>"
    parent = {
        "resource": family,
        "scalar": "DeviceName",
        "metadata": "Metadata",
        "atom": "Atom",
        "feed": "feed",
        "author": "author",
    }[where]
    offset = (
        xml.index(">", xml.index(f"<{parent}")) + 1
        if first
        else xml.index(f"</{parent}>")
    )
    invalid = xml[:offset] + extra + xml[offset:]
    with pytest.raises(HMCError, match="Unsupported"):
        await _call(mock_hmc, method, family, httpx.Response(200, text=invalid))


def _invalid_cases(family):
    other = ADAPTER if family == NETWORK else NETWORK
    body = _resource(family)
    wrong = "NetworkName" if family == ADAPTER else "PortVLANID"
    return {
        "total": ("<entry", "<s:totalResults>2</s:totalResults><entry"),
        "offset": ("<entry", "<s:startIndex>2</s:startIndex><entry"),
        "page": ("<entry", "<s:itemsPerPage>0</s:itemsPerPage><entry"),
        "next": ("<entry", '<link rel="Next" href="/more"/><entry'),
        "content": (body, ""),
        "duplicate": ("</entry>", "<content/></entry>"),
        "id": ("<id>", "<id>x</id><id>"),
        "blank": (f"<id>urn:uuid:{MEMBER}</id>", "<id>urn:uuid:</id>"),
        "direct": ("<Metadata>", "<AdapterUUID/><Metadata>"),
        "repeat": (
            "<Metadata>",
            "<AdapterUUID>a</AdapterUUID><AdapterUUID>b</AdapterUUID><Metadata>",
        ),
        "empty-meta": (f"<AtomID>{MEMBER}</AtomID>", "<AtomID/>"),
        "inline": ("application/xml; type=" + family, "application/xml; type=" + other),
        "title": (f"{family}:1", other),
        "qualified": ("<content ", '<content s:type="bad" '),
        "namespace": (UOM_NS, ATOM_NS),
        "mixed": ("</entry>", "x</entry>"),
        "atom": ("<Atom>", "<Atom><AtomID>x</AtomID>"),
        "peer": ("</feed>", _resource(other) + "</feed>"),
        "body": (body, _resource(other)),
        "second": (body, body + body),
        "metadata": ("<Metadata>", "<Metadata/><Metadata>"),
        "wrong-field": ("</Metadata>", f"</Metadata><{wrong}/>"),
        "nested": ("</feed>", "<feed/></feed>"),
        "attribute": ("<Metadata>", '<Metadata type="VolumeGroup">'),
        "feed-category": ("<entry", f'<category term="{other}"/><entry'),
        "category": ("<id>", f'<category term="{other}"/><id>'),
    }


@pytest.mark.parametrize("case", _invalid_cases(NETWORK))
async def test_invalid_structure(mock_hmc, family, method, case):
    xml = (FEED + _entry(family) + "</feed>").replace(*_invalid_cases(family)[case], 1)
    with pytest.raises(HMCError):
        await _call(mock_hmc, method, family, httpx.Response(200, text=xml))


@pytest.mark.parametrize("populated", [False, True])
@pytest.mark.parametrize(
    "prefix",
    [
        "",
        REGISTRY,
        "HtTp://www.iana.org/assignments/relation/",
        "http://WwW.IANA.org/assignments/relation/",
        "HTTP://WWW.IANA.ORG/assignments/relation/",
    ],
)
@pytest.mark.parametrize(
    "relation",
    [
        "first",
        "last",
        "previous",
        "prev",
        "next",
        "nExT",
        "prev-archive",
        "next-archive",
        "current",
    ],
)
async def test_pagination(mock_hmc, method, family, *, populated, prefix, relation):
    entry = _entry(family) if populated else ""
    link = f'<link rel="{prefix}{relation}" href="/more"/>'
    with pytest.raises(HMCError, match="incomplete"):
        await _call(
            mock_hmc,
            method,
            family,
            httpx.Response(200, content=FEED + entry + link + "</feed>"),
        )


@pytest.mark.parametrize("populated", [False, True])
async def test_unrelated_relations(mock_hmc, method, family, populated):
    from hmcpctl.client import _network_response as boundary

    links = [
        {"rel": REGISTRY + "related", "href": "/help/next"},
        {"rel": "HTTP://WWW.IANA.ORG/assignments/relation/ReLaTeD", "href": "/docs"},
        {"rel": "https://www.iana.org/assignments/relation/next", "href": "/secure"},
        {"rel": "http://example.test/assignments/relation/next", "href": "/foreign"},
        {"rel": "http://www.iana.org/Assignments/relation/next", "href": "/other"},
        {"rel": "https://example.test/next", "href": "/console"},
    ]
    xml = FEED + "".join(
        f'<link rel="{link["rel"]}" href="{link["href"]}"/>' for link in links
    )
    xml += (_entry(family) if populated else "") + "</feed>"
    with patch.object(boundary, "_validate", wraps=boundary._validate) as validate:
        result = await _call(mock_hmc, method, family, httpx.Response(200, content=xml))
    raw, root, *_ = validate.call_args.args
    assert raw.content == xml.encode()
    assert [node.attrib for node in root.findall(f"{{{ATOM_NS}}}link")] == links
    rows = parse_feed(xml)
    expected = rows[0] if populated else None
    assert result == (rows if method == "GET" else expected)


@pytest.mark.parametrize(
    "headers",
    [
        {"Content-Range": "items 0-0/2"},
        {"Link": '</more>; rel="next"'},
        {"Content-Type": "application/vnd.ibm.powervm.web+xml; type=LogonResponse"},
        {"Content-Type": "text/xml; TYPE=VolumeGroup"},
        {"Content-Type": MEDIA_UOM + "; type=VirtualIOServer"},
        {"Content-Type": "application/atom+xml; type=entry"},
        [("Content-Type", "application/xml"), ("Content-Type", "text/xml")],
    ],
)
async def test_headers(mock_hmc, method, family, headers):
    with pytest.raises(HMCError):
        await _call(
            mock_hmc,
            method,
            family,
            httpx.Response(200, content=EMPTY, headers=headers),
        )


@pytest.mark.parametrize("term", ["VolumeGroup", "VirtualIOServer"])
@pytest.mark.parametrize("populated", [False, True])
async def test_conflicting_category(mock_hmc, family, method, term, *, populated):
    category = f'<category scheme="{UOM_NS}" term="{term}"/>'
    xml = FEED + category + (_entry(family) if populated else "") + "</feed>"
    with pytest.raises(HMCError):
        await _call(mock_hmc, method, family, httpx.Response(200, content=xml))


async def test_numeric_length(mock_hmc, family, method):
    xml = FEED + f'<category scheme="{UOM_NS}" term="{family}"/></feed>'
    headers = {"Content-Length": "00" + str(len(xml.encode()))}
    result = await _call(
        mock_hmc, method, family, httpx.Response(200, content=xml, headers=headers)
    )
    assert result == ([] if method == "GET" else None)


@pytest.mark.parametrize(
    "media", [MEDIA_UOM, "text/xml", "application/xml", "application/atom+xml"]
)
async def test_complete(mock_hmc, method, family, media):
    extra = (
        f"<AdapterUUID>{MEMBER}</AdapterUUID>"
        f'<AssociatedVirtualSwitch><link rel="related" href="/{MEMBER}"/></AssociatedVirtualSwitch>'
        if family == ADAPTER
        else "<NetworkName>net</NetworkName>"
    )
    xml = (
        FEED
        + '<category term="synthetic"/><s:totalResults>1</s:totalResults>'
        + _entry(family, extra)
        + "</feed>"
    )
    declared = "feed" if media == "application/atom+xml" else family
    headers = {"Content-Type": f'{media}; type="{declared}"'}
    response = httpx.Response(200, headers=headers, content=xml)
    result = await _call(mock_hmc, method, family, response)
    rows = parse_feed(xml)
    assert result == (rows if method == "GET" else rows[0])


@pytest.mark.parametrize("method,body", [("GET", True), ("PUT", True), ("PUT", False)])
async def test_original_evidence(mock_hmc, method, family, body):
    xml = FEED + _entry(family) + "</feed>" if body else ""
    first, second, third = ("/" + value for value in (MEMBER, MIXED, PARENT))
    headers = [
        ("Location", first),
        ("Location", second),
        ("Content-Location", third),
    ]
    response = httpx.Response(200, headers=headers, content=xml)
    raw, root = await _check_layers(
        mock_hmc, method, family, response, link_valid=True, valid=False
    )
    assert raw.request.method == method and PARENT in raw.request.url.path
    assert raw.headers.get_list("location") == [first, second]
    assert raw.headers["content-location"] == third
    assert raw.content == xml.encode()
    if not body:
        assert root is None
        return
    assert root.findtext(f".//{{{ATOM_NS}}}id") == f"urn:uuid:{MEMBER}"
    assert (
        root.find(f".//{{{ATOM_NS}}}content").get("type")
        == f"application/xml; type={family}"
    )
    assert [node.get("rel") for node in root.iter(f"{{{ATOM_NS}}}link")] == [
        "related",
        "related",
        "SELF",
        "alternate",
    ]
    assert root.findtext(f".//{{{UOM_NS}}}AtomID") == MEMBER


async def test_ordinary_error(mock_hmc, method, family):
    with pytest.raises(HMCError, match=f"{method} .* failed") as error:
        await _call(
            mock_hmc,
            method,
            family,
            httpx.Response(400, text="<Message>rejected</Message>"),
        )
    assert error.value.status_code == 400
    assert "rejected" in error.value.body


async def test_empty_feed(mock_hmc, method, family):
    result = await _call(mock_hmc, method, family, httpx.Response(200, text=EMPTY))
    assert result == ([] if method == "GET" else None)


@pytest.mark.parametrize("empty", [True, False])
async def test_requires_inventory(mock_hmc, family, empty):
    body = (
        ""
        if empty
        else FEED
        + _entry(family).replace(f"<id>urn:uuid:{MEMBER}</id>", "")
        + "</feed>"
    )
    with pytest.raises(HMCError):
        await _call(mock_hmc, "GET", family, httpx.Response(200, text=body))


@pytest.mark.parametrize(
    "headers, body",
    [
        ({"Content-Length": "1"}, b""),
        ({"Transfer-Encoding": "chunked"}, b""),
        ([("Content-Length", "0"), ("Content-Length", "0")], b""),
        ({}, EMPTY.encode()),
    ],
)
async def test_framing(mock_hmc, family, method, headers, body):
    with pytest.raises(HMCError):
        await _call(
            mock_hmc,
            method,
            family,
            httpx.Response(204, headers=headers, content=body),
            absence=True,
        )


async def test_clean_204(mock_hmc, family, method):
    response = httpx.Response(204, headers={"Content-Type": "text/plain"})
    result = await _call(mock_hmc, method, family, response, absence=True)
    assert result == ([] if method == "GET" else None)


async def test_decoding(mock_hmc, family):
    response = httpx.Response(
        201,
        content=bytes([255]),
        headers={"Content-Type": "application/xml; charset=utf-8"},
    )
    with pytest.raises(HMCError, match="PUT") as error:
        await _call(mock_hmc, "PUT", family, response)
    assert error.value.status_code == 201
    assert "Invalid encoding for GET" not in "".join(
        traceback.format_exception(error.value)
    )


@pytest.mark.parametrize("shape", ["entry", "bare", "empty", "no-id", "feed"])
async def test_ack(mock_hmc, family, shape):
    field = (
        "<MACAddress>001122334455</MACAddress><PortVLANID>42</PortVLANID>"
        "<VirtualSlotNumber>4</VirtualSlotNumber><VirtualSwitchID>0</VirtualSwitchID>"
        "<TaggedVLANIDs>2 3</TaggedVLANIDs>"
        if family == ADAPTER
        else "<NetworkName>net</NetworkName>"
    )
    raw = f'<{family} xmlns="{UOM_NS}" schemaVersion="V1_0">{field}</{family}>'
    entry = f'<entry xmlns="{ATOM_NS}"><content>{raw}</content></entry>'
    body = {
        "entry": _entry(family),
        "bare": raw,
        "empty": "",
        "no-id": entry,
        "feed": FEED + entry + "</feed>",
    }[shape]
    response = httpx.Response(
        201, content=body, headers={} if body else {"Location": "/" + MEMBER}
    )
    result = await _call(mock_hmc, "PUT", family, response)
    assert result == (parse_feed(body)[0] if body else None)


async def test_multiple_writes(mock_hmc, family):
    with pytest.raises(HMCError):
        await _call(
            mock_hmc,
            "PUT",
            family,
            httpx.Response(200, text=FEED + _entry(family) * 2 + "</feed>"),
        )


async def test_captured_feed(mock_hmc):
    path, response = live_response("rest-virtual-network-feed")
    mock_hmc.get(path).mock(return_value=response)
    async with HMCClient(make_config()) as client:
        result = await client.list_virtual_networks(path.split("/")[-2])
    assert len(result) == 2 and result == parse_feed(response.content)


def _uri_response(family, source, href, rel=None, media=""):
    attrs = f'href="{href}"'
    if rel is not None:
        attrs += f' rel="{rel}"'
    if media:
        attrs += f' type="{media}"'
    link = (
        f'<link rel="edit" type="text/xml" href="{href}"/>'
        if rel is None
        else f"<link {attrs}/>"
    )
    association = (
        f"<AssociatedSwitch {attrs}/>"
        if family == NETWORK
        else f"<AssociatedVirtualSwitch>{link}</AssociatedVirtualSwitch>"
    )
    entry = _entry(family, association if source == "switch" else "")
    if source == "entry":
        entry = entry.replace("</entry>", link + "</entry>")
    body = FEED + (link if source == "feed" else "") + entry + "</feed>"
    headers = [(source, href)] if "Location" in source else []
    return httpx.Response(200, headers=headers, text=body)


def _check_uri_error(error, method, family, code):
    assert f"{method} /rest/api/uom/" in str(error)
    assert f"/{PARENT}/{family} response" in str(error)
    assert error.status_code == code and error.body is None
    chain = "".join(traceback.format_exception(error)).lower()
    assert "marker" not in chain
    assert all(value.lower() not in chain for value in (MEMBER, MIXED, VALID_UUIDS[-1]))
    cause = error.__cause__
    assert isinstance(cause, ValueError)
    assert error.__context__ is cause
    assert cause.__cause__ is cause.__context__ is None


@pytest.mark.parametrize(
    "source", ["feed", "entry", "switch", "Location", "Content-Location"]
)
@pytest.mark.parametrize(
    "bad",
    [
        "1foo:marker/..",
        "/marker|/..",
        "/marker[/..",
        "/marker%xy/..",
        "https://[marker]",
        "https://host:marker",
        "?marker|",
        "#marker%",
    ],
)
async def test_invalid_uri(mock_hmc, family, method, source, bad):
    from hmcpctl.client import _network_response as boundary

    href = bad + f"/{family}/{MEMBER}"
    response = _uri_response(family, source, href)
    with (
        patch.object(boundary, "flatten", wraps=boundary.flatten) as project,
        pytest.raises(HMCError) as error,
    ):
        await _call(mock_hmc, method, family, response)
    _check_uri_error(error.value, method, family, 200)
    assert not project.called and len(mock_hmc.calls) == 3


@pytest.mark.parametrize(
    "source", ["feed", "entry", "switch", "Location", "Content-Location"]
)
@pytest.mark.parametrize(
    "prefix", ["./1foo:marker/..", "/docs/..", "https://example.test", "/a//.."]
)
async def test_allowed_uri(mock_hmc, family, method, source, prefix):
    kind = "VirtualSwitch" if source == "switch" else family
    response = _uri_response(family, source, f"{prefix}/{kind}/{MEMBER}")
    result = await _call(mock_hmc, method, family, response)
    rows = parse_feed(response.content)
    assert result == (rows if method == "GET" else rows[0])
    assert len(mock_hmc.calls) == 3


@pytest.mark.parametrize("header", ["Location", "Content-Location"])
async def test_empty_uri_reply(mock_hmc, family, header):
    response = httpx.Response(
        201, headers=[(header, "/" + MEMBER), (header, "//[marker]")]
    )
    with pytest.raises(HMCError) as error:
        await _call(mock_hmc, "PUT", family, response)
    _check_uri_error(error.value, "PUT", family, 201)
    assert len(mock_hmc.calls) == 3


@pytest.mark.parametrize("fragment", ["#", "#marker"])
async def test_content_location_fragment(mock_hmc, family, fragment):
    response = httpx.Response(
        201, headers={"Content-Location": "/" + MEMBER + fragment}
    )
    with pytest.raises(HMCError) as error:
        await _call(mock_hmc, "PUT", family, response)
    _check_uri_error(error.value, "PUT", family, 201)
    assert len(mock_hmc.calls) == 3


async def test_uri_sources(mock_hmc, method, family):
    from hmcpctl.client import _network_response as boundary

    response = _uri_response(family, "switch", f"./VirtualSwitch//{MEMBER}#info")
    response.headers.update(
        [("Location", MEMBER + "#info"), ("Content-Location", "../" + MEMBER + "%23")]
    )
    refs = []
    collect = boundary._references

    def capture(raw, root):
        refs.extend(collect(raw, root))
        return refs

    with (
        patch.object(boundary, "_references", side_effect=capture) as check,
        pytest.raises(HMCError) as error,
    ):
        await _call(mock_hmc, method, family, response)
    _check_uri_error(error.value, method, family, 200)
    assert len(mock_hmc.calls) == 3
    _, root = check.call_args.args
    assert [name for name, _ in refs[:2]] == ["location", "content-location"]
    assert [node for node, _ in refs[2:]] == [
        node for node in root.iter() if "href" in node.attrib
    ]
    assert [value.raw for _, value in refs[:2]] == [
        MEMBER + "#info",
        "../" + MEMBER + "%23",
    ]
    assert refs[-1][1].supplied.path == f"./VirtualSwitch//{MEMBER}"
    assert refs[-1][1].resolved.path.endswith(f"/{PARENT}/VirtualSwitch//{MEMBER}")


@pytest.mark.parametrize("header", ["Location", "Content-Location"])
async def test_empty_header_reference(mock_hmc, family, method, header):
    response = (
        _uri_response(family, header, "")
        if method == "GET"
        else httpx.Response(201, headers={header: ""})
    )
    result = await _call(mock_hmc, method, family, response)
    assert result == (parse_feed(response.content) if method == "GET" else None)
    assert len(mock_hmc.calls) == 3


@pytest.mark.parametrize("source", ["feed", "entry", "switch"])
async def test_empty_xml_reference(mock_hmc, family, method, source):
    with pytest.raises(HMCError, match="Unsupported"):
        await _call(mock_hmc, method, family, _uri_response(family, source, ""))


async def _check_layers(router, method, family, reply, *, link_valid, valid, **kwargs):
    from hmcpctl.client import _network_response as boundary

    with patch.object(boundary, "_validate", wraps=boundary._validate) as validate:
        await _check_reply(router, method, family, reply, valid, **kwargs)
    raw, root, kind = validate.call_args.args

    def check_links():
        from hmcpctl.client._network_links import check_agreement

        refs = boundary._references(raw, root)
        links = boundary.observations(root, refs, kind, method)
        check_agreement(links, kind)

    if link_valid:
        check_links()
    else:
        with pytest.raises(ValueError):
            check_links()
    return raw, root


async def _check_reply(router, method, family, reply, valid, **kwargs):
    from hmcpctl.client import _network_response as boundary

    if valid:
        result = await _call(router, method, family, reply, **kwargs)
        rows = parse_feed(reply.content) if reply.content else []
        assert result == (rows if method == "GET" else next(iter(rows), None))
    else:
        with (
            patch.object(boundary, "flatten", wraps=boundary.flatten) as project,
            pytest.raises(HMCError) as error,
        ):
            await _call(router, method, family, reply, **kwargs)
        assert not project.called
        _check_uri_error(error.value, method, family, reply.status_code)
    assert len(router.calls) == 3


@pytest.mark.parametrize(
    "source", ["feed", "entry", "switch", "Location", "Content-Location"]
)
@pytest.mark.parametrize(
    "pattern",
    [
        "{m}",
        "./{m}",
        "../{p}/{m}",
        "/rest/api/uom/{o}/{p}/{m}",
        "{k}/{m}",
        "./{k}/{m}",
        "../{p}/{k}/{m}",
        "/rest/api/uom/{o}/{p}/{k}/{m}",
    ],
)
@pytest.mark.parametrize("valid", [True, False])
async def test_member_forms(mock_hmc, family, method, source, *, pattern, valid):
    kind = "VirtualSwitch" if source == "switch" else family
    owner = "LogicalPartition" if kind == ADAPTER else "ManagedSystem"
    href = pattern.format(
        m=MEMBER if valid else MEMBER[:-1] + "G", p=PARENT, o=owner, k=kind
    )
    reply = _uri_response(family, source, href, "alternate", "application/xml")
    await _check_reply(mock_hmc, method, family, reply, valid)


@pytest.mark.parametrize(
    "source", ["feed", "entry", "switch", "Location", "Content-Location"]
)
@pytest.mark.parametrize(
    "pattern",
    [
        "../{k}/{m}",
        "/rest/api/uom/{o}/{k}/{m}",
        "/{o}//{k}/{m}",
        "../marker/{k}/{m}",
        "/{o}/marker/{m}",
        "/{o}//{m}",
        "..//{m}",
        "/{o}/%20/{k}/{m}",
        "/{k}//{m}",
        "/{k}/",
        "/{o}",
    ],
)
async def test_required_positions(mock_hmc, family, method, source, pattern):
    kind = "VirtualSwitch" if source == "switch" else family
    owner = "LogicalPartition" if kind == ADAPTER else "ManagedSystem"
    href = pattern.format(k=kind, m=MEMBER, o=owner)
    reply = _uri_response(family, source, href, "related", "text/html")
    await _check_reply(mock_hmc, method, family, reply, False)


ATOM = "application/atom+xml; type="
POWER = MEDIA_UOM + "; type="
CONSOLE = "/rest/api/uom/ManagementConsole/{m}"


@pytest.mark.parametrize("source", ["feed", "entry"])
@pytest.mark.parametrize(
    "rel,media,path,valid",
    [
        ("help", "application/xml", "./guide", True),
        (REGISTRY + "help", "text/xml", "/help", True),
        ("help", "application/xml", "/{k}/marker", False),
        (REGISTRY + "help", "text/xml; type={k}", "/help", False),
        ("related", "text/html", "./help/guide", True),
        ("related", "text/html; x-view=compact", "./help/guide", True),
        ("related", "text/html; x-view=compact; type=VirtualSwitch", "/{k}/{m}", False),
        ("MANAGEMENT_CONSOLE", "", CONSOLE, True),
        ("MANAGEMENT_CONSOLE", POWER + "ManagementConsole", CONSOLE, True),
        ("MANAGEMENT_CONSOLE", ATOM + "entry", CONSOLE, True),
        ("MANAGEMENT_CONSOLE", POWER + "{k}", CONSOLE, False),
        ("MANAGEMENT_CONSOLE", ATOM + "feed", CONSOLE, False),
        ("edit", ATOM + "entry", CONSOLE, False),
        ("related", "", "help/guide", True),
        ("related", "", "{m}", True),
        ("edit", "text/xml", "marker/path", False),
        ("alternate", "text/html", "./console", True),
        ("related", "text/html", "/{k}/marker", False),
        ("parent", "application/xml", "/{o}/{p}", True),
        ("parent", "application/xml", "../{p}", True),
        ("parent", "application/xml", "../{p}/{m}", False),
        ("parent", "application/xml", "/{o}/{p}/{m}", False),
        (REGISTRY + "parent", ATOM + "entry", "{p}", True),
        ("parent", "", "/{k}/{m}", False),
        ("parent", "", "/{o}/marker", False),
        ("edit", POWER + "{k}", "urn:uuid:{m}", True),
        (REGISTRY + "EDIT", "text/xml", "marker", False),
        ("alternate", "application/xml; type={k}", "/{k}/{m}", True),
        ("alternate", "text/html", "/VirtualSwitch/{m}", False),
        ("alternate", POWER + "VirtualSwitch", "/{k}/{m}", False),
        ("edit", "text/xml; type=VirtualSwitch", "{m}", False),
        ("edit", "text/xml; type={k}; type={k}", "{m}", False),
        ("related", ATOM + "entry", "/{k}/{m}", True),
        ("related", ATOM + "entry", "/{k}", False),
        ("related", ATOM + "feed", "/{o}/{p}/{k}", True),
        ("related", ATOM + "feed", "/{k}/{m}", False),
        ("related", ATOM + "{k}", "{m}", False),
        ("related", POWER + "{k}", "/VirtualSwitch/{m}", False),
        (
            "related",
            POWER + "VirtualSwitch",
            "/ManagedSystem/{p}/VirtualSwitch/{m}",
            True,
        ),
        ("related", "", "/{other}/{p}/{k}/{m}", False),
        ("related", "", "/{o}/{p}/{k}/{m}/marker", False),
    ],
)
async def test_declarations(
    mock_hmc, family, method, source, *, rel, media, path, valid
):
    owner, other = ("ManagedSystem", "LogicalPartition")
    if family == ADAPTER:
        owner, other = other, owner
    href = path.format(o=owner, p=PARENT, k=family, m=MEMBER, other=other)
    reply = _uri_response(family, source, href, rel, media.format(k=family))
    await _check_reply(mock_hmc, method, family, reply, valid)


@pytest.mark.parametrize(
    "pattern", ["{m}", "./{m}", "../{p}/{m}", "/rest/api/uom/{o}/{p}/{m}"]
)
@pytest.mark.parametrize("media", [MEDIA_UOM, "application/xml", "text/xml"])
@pytest.mark.parametrize("valid", [True, False])
async def test_related_xml(mock_hmc, family, method, pattern, *, media, valid):
    owner = "LogicalPartition" if family == ADAPTER else "ManagedSystem"
    href = pattern.format(m=MEMBER if valid else MEMBER[:-1] + "G", p=PARENT, o=owner)
    reply = _uri_response(family, "entry", href, "related", media)
    await _check_reply(mock_hmc, method, family, reply, valid)


@pytest.mark.parametrize("source", ["feed", "entry", "switch"])
@pytest.mark.parametrize("member", [True, False])
async def test_self_placement(mock_hmc, method, family, source, member):
    kind = "VirtualSwitch" if source == "switch" else family
    path = "/" + kind + ("/" + MEMBER if member else "")
    reply = _uri_response(family, source, path, REGISTRY + "SELF", "")
    await _check_reply(mock_hmc, method, family, reply, member == (source != "feed"))


async def test_switch_help(mock_hmc, method, family):
    reply = _uri_response(family, "switch", "./guide", "help", "application/xml")
    await _check_reply(mock_hmc, method, family, reply, False)


async def test_switch_parent_relation(mock_hmc, method, family):
    reply = _uri_response(family, "switch", MEMBER, REGISTRY + "parent", "")
    await _check_reply(mock_hmc, method, family, reply, False)


@pytest.mark.parametrize("suffix", ["?detail=1", "#info"])
@pytest.mark.parametrize("full", [True, False])
async def test_collection_context(mock_hmc, family, suffix, full):
    owner = "LogicalPartition" if family == ADAPTER else "ManagedSystem"
    href = (f"/rest/api/uom/{owner}/{PARENT}/{family}" if full else "") + suffix
    reply = _uri_response(family, "feed", href, "self", ATOM + "feed")
    await _check_reply(mock_hmc, "PUT", family, reply, True)


@pytest.mark.parametrize("header", ["Location", "Content-Location"])
@pytest.mark.parametrize("value", [MEMBER, "marker", "?detail=1", "#ref"])
async def test_empty_put_links(mock_hmc, family, header, value):
    reply = httpx.Response(201, headers=[(header, MEMBER), (header, value)])
    valid = value == MEMBER or (value.startswith("?") and header == "Content-Location")
    await _check_layers(mock_hmc, "PUT", family, reply, link_valid=valid, valid=False)


@pytest.mark.parametrize("source", ["feed", "entry", "switch"])
async def test_link_observations(mock_hmc, method, family, source):
    from hmcpctl.client import _network_response as boundary

    owner = (
        "LogicalPartition"
        if family == ADAPTER and source != "switch"
        else "ManagedSystem"
    )
    path = f"/{owner}/{PARENT}/{MEMBER}"
    reply = _uri_response(family, source, path, "related", ATOM + "entry")
    reply.headers.update([("Location", MEMBER), ("Content-Location", "./" + MEMBER)])
    seen = []
    observe = boundary.observations

    def capture(*args):
        seen.extend(observe(*args))
        return seen

    with patch.object(boundary, "observations", side_effect=capture):
        await _check_reply(mock_hmc, method, family, reply, True)
    assert [link.reference.raw for link in seen[:2]] == [MEMBER, "./" + MEMBER]
    assert all(
        link.target.owner is None and link.reference.inherited for link in seen[:2]
    )
    (link,) = [link for link in seen if link.reference.raw == path]
    assert link.source.placement == source
    assert link.source.node in link.source.context.iter()
    assert link.source.relation == "related" and link.source.atom == "entry"
    assert link.target.kind == ("VirtualSwitch" if source == "switch" else None)
    assert (link.target.owner_kind, link.target.owner, link.target.member) == (
        owner,
        PARENT,
        MEMBER,
    )


@pytest.mark.parametrize("value", [*VALID_UUIDS, *INVALID_UUIDS])
async def test_uuid_corpus(mock_hmc, family, method, value):
    from urllib.parse import quote

    href = f"/{family}/{quote(value, safe='')}"
    reply = _uri_response(family, "entry", href, "edit", "text/xml")
    if value in VALID_UUIDS:
        reply = httpx.Response(200, text=reply.text.replace(MEMBER, value))
    await _check_reply(mock_hmc, method, family, reply, value in VALID_UUIDS)


def _target_link(href, rel="related", media="text/html"):
    return f'<link rel="{rel}" href="{href}" type="{media}"/>'


def _switch_content(family, href):
    if family == NETWORK:
        link = f'<AssociatedSwitch href="{href}"/>'
    else:
        link = (
            f"<AssociatedVirtualSwitch>{_target_link(href)}</AssociatedVirtualSwitch>"
        )
    return f"<content>{_resource(family, link)}</content>"


def _member_reply(parts, headers=()):
    entry = f"<entry><id>{MEMBER}</id>{parts}</entry>"
    return httpx.Response(200, headers=headers, text=FEED + entry + "</feed>")


def _link_reply(family, placement, links, *, headers=()):
    entry = _entry(family)
    if placement == "entry":
        entry = entry.replace("</title>", "</title>" + links)
        links = ""
    return httpx.Response(200, headers=headers, text=FEED + links + entry + "</feed>")


def _owner(family):
    return "ManagedSystem" if family == NETWORK else "LogicalPartition"


@pytest.mark.parametrize(
    ("placement", "other"),
    [
        ("entry", "feed"),
        ("entry", "split-feed"),
        ("entry", "Location"),
        ("entry", "Content-Location"),
        ("feed", "entry"),
        ("feed", "Location"),
        ("feed", "Content-Location"),
    ],
)
@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("split", [True, False])
@pytest.mark.parametrize(
    ("owner", "member", "valid"),
    [
        (PARENT.upper(), MEMBER.lower(), True),
        (MIXED, MEMBER, False),
        (MIXED, VALID_UUIDS[-1], True),
    ],
)
async def test_member_owner_across_links(
    mock_hmc, family, method, *, placement, other, first, split, owner, member, valid
):
    base = "/rest/api/uom/" + _owner(family)
    primary, secondary = (member, MEMBER) if other == "entry" else (MEMBER, member)
    relation = "SELF" if placement == "entry" else "edit"
    if split:
        links = [
            _target_link(f"/{family}/{primary}", relation),
            _target_link(f"{base}/{owner}", "parent"),
        ]
    else:
        links = [
            _target_link(f"{base}/{owner}/{family}/{primary}", relation),
            _target_link("./help/guide"),
        ]
    declarations = {"entry": "", "feed": ""}
    declarations[placement] = "".join(links if first else links[::-1])
    href = f"{base}/{PARENT}/{family}/{secondary}"
    headers = {}
    if other == "split-feed":
        parent = _target_link(f"{base}/{PARENT}", "parent")
        edit = _target_link(f"/{family}/{secondary}", "edit")
        declarations["feed"] = parent + edit if first else edit + parent
    elif other in declarations:
        declarations[other] = _target_link(href, "SELF" if other == "entry" else "edit")
    else:
        headers[other] = href
    entry = (
        f"<entry><id>urn:uuid:{MEMBER}</id>{declarations['entry']}"
        f"<content>{_resource(family)}</content></entry>"
    )
    feed = declarations["feed"]
    body = FEED + (feed + entry if first else entry + feed) + "</feed>"
    reply = httpx.Response(200, headers=headers, text=body)
    matches = not headers or member != VALID_UUIDS[-1]
    await _check_layers(
        mock_hmc,
        method,
        family,
        reply,
        link_valid=valid,
        valid=valid
        and matches
        and (owner != MIXED or (other == "entry" and not split)),
    )


@pytest.mark.parametrize("first", [True, False])
async def test_unrelated_feed_members(mock_hmc, family, method, first):
    base = "/rest/api/uom/" + _owner(family)
    links = [
        _target_link(f"{base}/{PARENT}/{family}/{MEMBER}", "edit"),
        _target_link(f"{base}/{MIXED}/{family}/{VALID_UUIDS[-1]}", "edit"),
    ]
    reply = _link_reply(family, "feed", "".join(links if first else links[::-1]))
    await _check_reply(mock_hmc, method, family, reply, True)


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("related", [VALID_UUIDS[-1], MEMBER.lower()])
async def test_mixed_feed_owners(mock_hmc, family, method, first, related):
    base = "/rest/api/uom/" + _owner(family)
    pair = _target_link(f"{base}/{PARENT}", "parent") + _target_link(
        f"/{family}/{MEMBER}", "edit"
    )
    sibling = _target_link(f"{base}/{MIXED}/{family}/{related}")
    links = sibling + pair if first else pair + sibling
    entry = _entry(family).replace(
        f"/{family}/{MEMBER}", f"{base}/{PARENT}/{family}/{MEMBER}"
    )
    reply = httpx.Response(200, text=FEED + links + entry + "</feed>")
    await _check_reply(mock_hmc, method, family, reply, related != MEMBER.lower())


@pytest.mark.parametrize("parent", [False, True])
async def test_mixed_switch_owner(mock_hmc, method, parent):
    base = "/rest/api/uom/ManagedSystem"
    switch = f"{base}/{PARENT}/VirtualSwitch/{VALID_UUIDS[-1]}"
    body = _uri_response(NETWORK, "switch", switch).text
    if parent:
        link = _target_link(f"{base}/{PARENT}", "parent")
        body = body.replace("</entry>", link + "</entry>")
    location = f"{base}/{MIXED}/{NETWORK}/{MEMBER}"
    reply = httpx.Response(200, text=body, headers={"Location": location})
    await _check_layers(
        mock_hmc, method, NETWORK, reply, link_valid=not parent, valid=False
    )


async def test_mixed_collection_owner(mock_hmc, method, family):
    base = "/rest/api/uom/" + _owner(family)
    links = _target_link(f"{base}/{PARENT}/{family}", "SELF")
    links += _target_link(f"/{family}/{MEMBER}", "edit")
    location = f"{base}/{MIXED}/{family}/{MEMBER}"
    reply = _link_reply(family, "feed", links, headers={"Location": location})
    await _check_layers(mock_hmc, method, family, reply, link_valid=True, valid=False)


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("source", ["inline", "parent", "Location"])
@pytest.mark.parametrize("conflict", [False, True])
async def test_entry_collection_owner(
    mock_hmc, family, method, *, first, source, conflict
):
    base = "/rest/api/uom/" + _owner(family)
    path = f"/{family}/{MEMBER}"
    collection = _target_link(
        f"{base}/{MIXED}/{family}", media="application/atom+xml; type=feed"
    )
    links = [
        _target_link(base + "/" + PARENT + path if source == "inline" else path, "SELF")
    ]
    headers = {}
    if source == "parent":
        links.append(_target_link(f"{base}/{PARENT}", "parent"))
    if source == "Location":
        headers["Location"] = f"{base}/{PARENT}{path}"
    if conflict:
        if source == "inline":
            links.append(_target_link(f"{base}/{MIXED}", "parent"))
        else:
            links.append(_target_link(f"{base}/{MIXED}{path}", "edit"))
    links.append(collection)
    claims = "".join(links if first else links[::-1])
    reply = _member_reply(claims + f"<content>{_resource(family)}</content>", headers)
    await _check_reply(mock_hmc, method, family, reply, not conflict)


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("member_form", ["short", "full", "split"])
@pytest.mark.parametrize("switch_form", ["short", "full"])
@pytest.mark.parametrize("alias", ["none", "member", "switch", "ambiguous", "conflict"])
async def test_qualified_destinations(
    mock_hmc, family, method, *, first, member_form, switch_form, alias
):
    member = f"/rest/api/uom/{_owner(family)}/{PARENT}"
    switch = f"/rest/api/uom/ManagedSystem/{MIXED}"
    suffix = "/" + MEMBER.lower()
    member_path = member + suffix if member_form == "short" else f"/{family}{suffix}"
    if member_form == "full":
        member_path = member + member_path
    switch_path = switch + ("/VirtualSwitch" if switch_form == "full" else "") + suffix
    claims = _target_link(member_path, "SELF")
    if member_form == "split":
        claims += _target_link(member, "parent")
    claims += {
        "none": "",
        "member": _target_link(member + suffix),
        "switch": _target_link(switch + suffix),
        "ambiguous": _target_link("./" + MEMBER),
        "conflict": _target_link(
            member.replace(PARENT, VALID_UUIDS[-1]) + suffix, "edit"
        ),
    }[alias]
    content = _switch_content(family, switch_path)
    reply = _member_reply(claims + content if first else content + claims)
    link_valid = alias not in {"ambiguous", "conflict"}
    await _check_layers(
        mock_hmc,
        method,
        family,
        reply,
        link_valid=link_valid,
        valid=link_valid and family == ADAPTER,
    )


@pytest.mark.parametrize("first", [True, False])
async def test_same_qualified_shorthand(mock_hmc, method, first):
    href = f"/ManagedSystem/{PARENT}/{MEMBER}"
    one = _target_link(href, "edit")
    two = _target_link(
        href.replace(MEMBER, MEMBER.lower()), media="text/xml; type=VirtualSwitch"
    )
    reply = _link_reply(NETWORK, "entry", one + two if first else two + one)
    await _check_reply(mock_hmc, method, NETWORK, reply, False)


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("qualified_switch", [True, False])
@pytest.mark.parametrize("declaration", ["omitted", "same", "conflict", "unbound"])
async def test_repeated_destination(
    mock_hmc, method, family, *, first, qualified_switch, declaration
):
    qualified, other = (
        ("VirtualSwitch", family) if qualified_switch else (family, "VirtualSwitch")
    )
    parent = "/ManagedSystem" if family == NETWORK else ".."
    path = f"{parent}/{PARENT}/{MEMBER}"
    omitted = f"/{other}/{MEMBER}"
    identity, switch = (omitted, path) if qualified_switch else (path, omitted)
    generic = path if declaration != "unbound" else f"./{MEMBER}"
    media = {
        "same": "application/xml; type=" + qualified,
        "conflict": "application/xml; type=" + other,
    }.get(declaration, "application/xml")
    link = _target_link(generic, "related", media)
    anchors = _target_link(identity, "SELF") + _switch_content(family, switch)
    reply = _member_reply(link + anchors if first else anchors + link)
    await _check_reply(
        mock_hmc, method, family, reply, declaration in {"omitted", "same"}
    )


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize(
    "one,two,valid",
    [
        (("parent", "/{o}/{p}"), ("SELF", "/{o}/{p}/{f}"), True),
        (("parent", "/{o}/{p}"), ("SELF", "/{o}/{x}/{f}"), False),
        (("SELF", "/{o}/{p}/{f}"), ("SELF", "/{o}/{x}/{f}"), False),
        (("edit", "{m}"), ("related", "/{o}/{p}/{m}"), True),
        (("edit", "/{o}/{p}/{f}/{m}"), ("related", "/{o}/{x}/{m}"), False),
        (("related", "/{o}/{p}/{m}"), ("related", "/{o}/{x}/{m}"), False),
        (("related", "/VirtualSwitch/{m}"), ("related", "./{m}"), False),
        (("related", "/VirtualSwitch/{x}"), ("related", "/{o}/{p}/{m}"), True),
    ],
)
async def test_feed_claims(mock_hmc, family, method, *, first, one, two, valid):
    claims = []
    for rel, path in (one, two) if first else (two, one):
        href = path.format(o=_owner(family), f=family, p=PARENT, x=MIXED, m=MEMBER)
        claims.append(_target_link(href, rel))
    reply = _link_reply(family, "feed", "".join(claims))
    await _check_reply(mock_hmc, method, family, reply, valid)


@pytest.mark.parametrize("first", [True, False])
async def test_unbound_qualification(mock_hmc, family, method, first):
    switch = _target_link("/VirtualSwitch/" + MEMBER)
    alias = _target_link(f"/ManagedSystem/{PARENT}/{MEMBER}")
    reply = _link_reply(family, "feed", alias + switch if first else switch + alias)
    await _check_reply(mock_hmc, method, family, reply, family == ADAPTER)


@pytest.mark.parametrize("rel", ["edit", "alternate"])
async def test_entry_subject(mock_hmc, method, family, rel):
    reply = _link_reply(family, "entry", _target_link(MIXED, rel))
    await _check_reply(mock_hmc, method, family, reply, False)


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("child", ["ManagementConsole", "VirtualSwitch"])
async def test_inherited_owner_role(mock_hmc, family, method, first, child):
    path = f"../{PARENT}/{MIXED}"
    typed = _target_link(path, media="application/xml; type=" + child)
    alias = _target_link(path, media="application/xml")
    reply = _link_reply(family, "feed", typed + alias if first else alias + typed)
    await _check_reply(mock_hmc, method, family, reply, child == "VirtualSwitch")


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("other", [PARENT.upper(), MIXED])
async def test_empty_put_owners(mock_hmc, family, first, other):
    headers = [
        ("Location", f"/{_owner(family)}/{PARENT}/{family}/{MEMBER}"),
        (
            "Content-Location",
            f"/{_owner(family)}/{other}/{family}/{MEMBER.lower()}?marker",
        ),
    ]
    reply = httpx.Response(201, headers=headers if first else headers[::-1])
    await _check_reply(mock_hmc, "PUT", family, reply, other == PARENT.upper())
