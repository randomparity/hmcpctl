"""Tests for the Atom/XML parsing helpers."""

from unittest.mock import Mock

import pytest
from defusedxml import ElementTree as DET
from defusedxml.common import DTDForbidden

from hmcpctl.xmlutil import (
    _parse_observation,
    element_to_dict,
    find_all_text,
    find_text,
    leaf_text,
    localname,
    mtms_parts,
    parse_feed,
    render_mtms,
)

MANAGED_SYSTEM_FEED = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <id>urn:uuid:feed-1</id>
  <title>ManagedSystem</title>
  <entry>
    <id>urn:uuid:aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee</id>
    <title>ManagedSystem:9179-MHD*06064FV</title>
    <link rel="SELF" href="https://hmc.example.com:12443/rest/api/uom/ManagedSystem/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"/>
    <content type="application/vnd.ibm.powervm.uom+xml">
      <ManagedSystem xmlns="http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/" kb="CUR" kxe="false" schemaVersion="V1_0">
        <Metadata><Atom/></Metadata>
        <SystemName kb="CUR" kxe="false">server1</SystemName>
        <State kb="CUR" kxe="false">operating</State>
        <MachineTypeModelAndSerialNumber kb="CUR" kxe="false">
          <MachineType kb="CUR" kxe="false">9179</MachineType>
          <Model kb="CUR" kxe="false">MHD</Model>
          <SerialNumber kb="CUR" kxe="false">06064FV</SerialNumber>
        </MachineTypeModelAndSerialNumber>
      </ManagedSystem>
    </content>
  </entry>
  <entry>
    <id>urn:uuid:11111111-2222-3333-4444-555555555555</id>
    <title>ManagedSystem:7042-CR8*212345A</title>
    <link rel="SELF" href="https://hmc.example.com:12443/rest/api/uom/ManagedSystem/11111111-2222-3333-4444-555555555555"/>
    <content type="application/vnd.ibm.powervm.uom+xml">
      <ManagedSystem xmlns="http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/" kb="CUR" kxe="false" schemaVersion="V1_0">
        <Metadata><Atom/></Metadata>
        <SystemName kb="CUR" kxe="false">server2</SystemName>
        <State kb="CUR" kxe="false">operating</State>
      </ManagedSystem>
    </content>
  </entry>
</feed>
"""

SINGLE_ENTRY = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<entry xmlns="http://www.w3.org/2005/Atom">
  <id>urn:uuid:lpar-uuid-1</id>
  <title>LogicalPartition</title>
  <link rel="SELF" href="https://hmc.example.com:12443/rest/api/uom/LogicalPartition/lpar-uuid-1"/>
  <content type="application/vnd.ibm.powervm.uom+xml">
    <LogicalPartition xmlns="http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/">
      <PartitionName>mylpar</PartitionName>
      <PartitionID>3</PartitionID>
      <PartitionState>running</PartitionState>
      <PartitionType>AIX/Linux</PartitionType>
    </LogicalPartition>
  </content>
</entry>
"""


def test_localname():
    assert localname("{http://www.w3.org/2005/Atom}entry") == "entry"
    assert localname("SystemName") == "SystemName"


def test_parse_feed_multiple_entries():
    entries = parse_feed(MANAGED_SYSTEM_FEED)
    assert len(entries) == 2

    first = entries[0]
    assert first["UUID"] == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    assert first["ResourceType"] == "ManagedSystem"
    assert first["link"].endswith(
        "/rest/api/uom/ManagedSystem/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    )
    assert first["Resource"]["SystemName"] == "server1"
    assert first["Resource"]["State"] == "operating"
    mtms = first["Resource"]["MachineTypeModelAndSerialNumber"]
    assert mtms["MachineType"] == "9179"
    assert mtms["Model"] == "MHD"
    assert mtms["SerialNumber"] == "06064FV"

    assert entries[1]["Resource"]["SystemName"] == "server2"


def test_parse_single_entry():
    entries = parse_feed(SINGLE_ENTRY)
    assert len(entries) == 1
    lpar = entries[0]["Resource"]
    assert lpar["PartitionName"] == "mylpar"
    assert lpar["PartitionID"] == "3"
    assert lpar["PartitionState"] == "running"


def test_find_text():
    xml = '<r xmlns="x"><X-API-Session>tok123</X-API-Session></r>'
    assert find_text(xml, "X-API-Session") == "tok123"
    assert find_text(xml, "Nope") is None


def test_find_all_text():
    xml = "<r><Nickname>State</Nickname><other/><Nickname>SystemName</Nickname></r>"
    assert find_all_text(xml, "Nickname") == ["State", "SystemName"]
    assert find_all_text(xml, "Nope") == []


def test_find_all_text_keeps_arity_at_one():
    """One match is a one-element list, not the bare value.

    find_text collapses to a scalar by design; this helper must not, or its
    callers get a different type for a single-element document.
    """
    assert find_all_text("<r><Nickname>State</Nickname></r>", "Nickname") == ["State"]


def test_find_all_text_keeps_empty_elements_as_empty_strings():
    """An empty match contributes "" so the length counts elements, not values."""
    xml = "<r><Nickname>State</Nickname><Nickname/></r>"
    assert find_all_text(xml, "Nickname") == ["State", ""]


def test_repeated_children_become_list():
    xml = "<r><item>1</item><item>2</item><item>3</item></r>"
    result = element_to_dict(
        __import__("xml.etree.ElementTree", fromlist=["fromstring"]).fromstring(xml)
    )
    assert result["item"] == ["1", "2", "3"]


def test_leaf_text_unwraps_attributed_leaf():
    attributed = {"@attrs": {"ksv": "V1_2_0"}, "text": "[hmcpctl owner:a]"}
    assert leaf_text(attributed) == "[hmcpctl owner:a]"
    assert leaf_text("plain") == "plain"


def test_leaf_text_passes_other_values_through():
    no_text = {"ksv": "V1_2_0"}
    bad_text = {"@attrs": {"ksv": "V1_2_0"}, "text": 5}
    assert leaf_text(None) is None
    assert leaf_text(no_text) is no_text
    assert leaf_text(bad_text) is bad_text


@pytest.mark.parametrize("malformed_first", [True, False])
def test_a_malformed_relative_self_link_never_displaces_the_real_one(malformed_first):
    """A job read carries `nulljobs/{JobID}` beside its real SELF link (#1160)."""
    real = (
        '<link rel="SELF" href="https://hmc.example.test/rest/api/uom/jobs/'
        '1787837921264/ae9d19a9-0000-4000-8000-000000000001"/>'
    )
    malformed = '<link rel="SELF" href="nulljobs/1787837921264"/>'
    links = malformed + real if malformed_first else real + malformed
    entry = (
        f'<entry xmlns="http://www.w3.org/2005/Atom"><id>2dd9cdd8</id>{links}</entry>'
    )

    [parsed] = parse_feed(entry)

    assert parsed["link"] == (
        "https://hmc.example.test/rest/api/uom/jobs/"
        "1787837921264/ae9d19a9-0000-4000-8000-000000000001"
    )


def test_a_lone_relative_self_link_is_still_reported():
    entry = (
        '<entry xmlns="http://www.w3.org/2005/Atom"><id>x</id>'
        '<link rel="SELF" href="nulljobs/1"/></entry>'
    )

    assert parse_feed(entry)[0]["link"] == "nulljobs/1"


CAPTURED_MTMS_ENTRY = """<entry xmlns="http://www.w3.org/2005/Atom">
  <id>urn:uuid:sys-1</id>
  <content type="application/vnd.ibm.powervm.uom+xml">
    <ManagedSystem xmlns="http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/">
      <MachineTypeModelAndSerialNumber kxe="false" kb="ROR" schemaVersion="V1_0">
        <Metadata><Atom/></Metadata>
        <MachineType kb="CUR">8375</MachineType>
        <Model kb="CUR">42A</Model>
        <SerialNumber kb="CUR">SN00001</SerialNumber>
      </MachineTypeModelAndSerialNumber>
    </ManagedSystem>
  </content>
</entry>"""


def test_render_mtms_reads_the_served_element_with_attributed_children():
    resource = parse_feed(CAPTURED_MTMS_ENTRY)[0]["Resource"]
    assert mtms_parts(resource) == ("8375", "42A", "SN00001")
    assert render_mtms(resource) == "8375-42A*SN00001"


@pytest.mark.parametrize(
    "resource",
    [
        {},
        {"MachineTypeModelSerialNumber": {"MachineType": "8375"}},
        {"MachineTypeModelAndSerialNumber": "8375-42A*SN00001"},
        {"MachineTypeModelAndSerialNumber": {"MachineType": "8375", "Model": "42A"}},
        {
            "MachineTypeModelAndSerialNumber": {
                "MachineType": "8375",
                "Model": " ",
                "SerialNumber": "SN00001",
            }
        },
    ],
    ids=["absent", "unserved-name", "scalar", "missing-serial", "blank-model"],
)
def test_render_mtms_is_none_unless_all_three_parts_are_present(resource):
    assert render_mtms(resource) is None


@pytest.mark.parametrize("extra", ["<x:c/>", '<x:b x:c="value"/>'])
def test_distinct_expanded_names_count_tags_and_attributes(monkeypatch, extra):
    # The repeated tag and attribute share two distinct names, {ns}a and {ns}b.
    monkeypatch.setattr("hmcpctl.xmlutil._MAX_XML_NAME_CHARS", 10)
    start = '<x:a xmlns:x="ns" x:b="1"><x:a x:b="2"/>'
    assert _parse_observation(start + "</x:a>").tag == "{ns}a"
    monkeypatch.setattr("hmcpctl.xmlutil._MAX_XML_NAME_CHARS", 14)
    with pytest.raises(DET.ParseError, match="Expanded XML names"):
        _parse_observation(start + extra + "</x:a>")


@pytest.mark.parametrize(
    "body",
    [
        '<x:a x:b="1" x:c="2" x:d="3" xmlns:x="ns"/>',
        '<a xmlns="ns" b="1" c="2" d="3" e="4" f="5" g="6"/>',
        '<x:a xmlns:x="ns"><x:a xmlns:x="ab"/><x:a x:b="1"/></x:a>',
        '<a xmlns="ns"><a xmlns="ab"/><a xmlns=""/></a>',
        '<a xml:lang="en"/>',
        '<a xmlns:x="&#110;s" xmlns:y="ns"><y:b/><x:c/></a>',
        '<a xmlns:x="ns&#110;" x:b="1" x:c="2"/>',
    ],
)
@pytest.mark.parametrize("as_bytes", [True, False])
def test_over_budget_names_never_reach_expanding_parser(monkeypatch, body, as_bytes):
    monkeypatch.setattr("hmcpctl.xmlutil._MAX_XML_NAME_CHARS", 10)
    expanding = Mock(wraps=DET.XMLParser)
    monkeypatch.setattr(DET, "XMLParser", expanding)
    with pytest.raises(DET.ParseError, match="Expanded XML names"):
        _parse_observation(body.encode("utf-16") if as_bytes else body)
    expanding.assert_not_called()


def test_dtd_and_excessive_namespace_never_reach_expanding_parser(monkeypatch):
    monkeypatch.setattr("hmcpctl.xmlutil._MAX_NAMESPACE_CHARS", 2)
    expanding = Mock(wraps=DET.XMLParser)
    monkeypatch.setattr(DET, "XMLParser", expanding)
    with pytest.raises(DTDForbidden):
        _parse_observation("<!DOCTYPE a><a/>")
    with pytest.raises(DET.ParseError, match="namespace URI"):
        _parse_observation('<a xmlns:x="ns&#110;"/>')
    expanding.assert_not_called()


def test_namespace_aliases_restore_outer_bindings_and_count_once(monkeypatch):
    monkeypatch.setattr("hmcpctl.xmlutil._MAX_XML_NAME_CHARS", 11)
    body = (
        '<a xmlns="ns" xmlns:x="ns" xmlns:y="ns" a="1">'
        '<x:a y:a="2"/><a xmlns=""/><a xmlns:x="ab"><x:a/></a><x:a/>'
        "</a>"
    )
    root = _parse_observation(body)
    assert [node.tag for node in root.iter()] == [
        "{ns}a",
        "{ns}a",
        "a",
        "{ns}a",
        "{ab}a",
        "{ns}a",
    ]


@pytest.mark.parametrize(
    "body",
    ["<unknown:a/>", '<a b:value="x"/>', '<r><a xmlns:b="ns"><b:c/></a><b:d/></r>'],
)
def test_invalid_namespaces_are_parse_errors(body):
    with pytest.raises(DET.ParseError, match="Unbound XML namespace prefix"):
        _parse_observation(body)


@pytest.mark.parametrize("as_bytes", [True, False])
def test_name_check_and_tree_use_the_same_declared_encoding(monkeypatch, as_bytes):
    monkeypatch.setattr("hmcpctl.xmlutil._MAX_XML_NAME_CHARS", 5)
    text = '<?xml version="1.0" encoding="ISO-8859-1"?><a xmlns="éx">café</a>'
    root = _parse_observation(text.encode("latin-1") if as_bytes else text)
    assert root.tag == "{éx}a" and root.text == "café"
