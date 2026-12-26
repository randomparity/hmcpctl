"""Resource UUID readbacks shared by the live-test arms (#2376)."""

from __future__ import annotations

import copy
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from xml.etree.ElementTree import Element, SubElement, tostring

import pytest
from defusedxml.ElementTree import fromstring
from resource_uuid_cases import INVALID_UUIDS, MIXED, NIL, NON_STRING_UUIDS

sys.path.insert(0, str(Path(__file__).parents[2] / "scripts"))

from live_test import packets, runner
from live_test.arms import bare_cec, connectivity, lpar_config, metrics
from live_test.results import (
    comparable_record,
    comparable_xml,
    link_key,
    profile_link_uuid,
    same_resource,
)

UNREADABLE = (*INVALID_UUIDS, *NON_STRING_UUIDS)
PROFILES = (
    f"https://hmc.test/rest/api/uom/LogicalPartition/{NIL}/LogicalPartitionProfile"
)


def _met(assertions: list[Any]) -> dict[str, bool]:
    return {assertion.id: assertion.holds for assertion in assertions}


@pytest.mark.parametrize("found", [MIXED, MIXED.lower(), MIXED.upper()])
def test_same_resource_ignores_case_only(found):
    assert same_resource(found, MIXED)
    assert not same_resource(found, NIL)


@pytest.mark.parametrize("value", UNREADABLE)
def test_unreadable_values_name_no_resource(value):
    assert not same_resource(value, MIXED)
    assert not same_resource(MIXED, value)
    assert not same_resource(value, value)


@pytest.mark.parametrize("slash", ["", "/"])
@pytest.mark.parametrize("attributes", [False, True])
def test_profile_link_keeps_the_uuid_as_spelled(attributes, slash):
    link: dict[str, Any] = {"href": f"{PROFILES}/{MIXED}{slash}"}
    link = {"@attrs": link} if attributes else link
    assert profile_link_uuid(link) == MIXED
    data = {"Resource": {"AssociatedPartitionProfile": link}}
    assert lpar_config._profile_uuid(data) == MIXED


@pytest.mark.parametrize(
    "link",
    [
        None,
        f"{PROFILES}/{MIXED}",
        {},
        {"href": None},
        {"href": MIXED},
        {"href": f"{PROFILES}/{MIXED}//"},
        {"href": f"{PROFILES}/{MIXED}?group=None"},
        {"href": f"{PROFILES}/{MIXED}#x"},
        {"href": f"{PROFILES}/{MIXED}/Metadata"},
        {"@attrs": None, "href": f"{PROFILES}/{MIXED}"},
        *({"href": f"{PROFILES}/{value}"} for value in INVALID_UUIDS),
    ],
)
def test_malformed_profile_links_are_refused(link):
    assert profile_link_uuid(link) is None
    data = {"Resource": {"AssociatedPartitionProfile": link}}
    assert lpar_config._profile_uuid(data) is None


@pytest.mark.parametrize(
    ("token", "found", "matches"),
    [
        ("run-1", MIXED.upper(), True),
        ("RUN-1", MIXED, False),
        ("run-1", NIL, False),
        *(("run-1", value, False) for value in UNREADABLE),
    ],
)
def test_bare_cec_identity_needs_the_exact_token_and_a_readable_uuid(
    token, found, matches
):
    fixture: Any = SimpleNamespace(run_marker="run-1", lpar_uuid=MIXED)
    observed = SimpleNamespace(caller_token=token, lpar_uuid=found)
    assert bare_cec._identity_matches(fixture, observed) is matches


def test_bare_cec_identity_is_not_confirmed_by_two_missing_uuids():
    fixture: Any = SimpleNamespace(run_marker="run-1", lpar_uuid=None)
    observed = SimpleNamespace(caller_token="run-1", lpar_uuid=None)
    assert not bare_cec._identity_matches(fixture, observed)


@pytest.mark.parametrize(
    "path",
    [
        "ProcessedMetrics/ManagedSystem_{}_20261012T164746+0000_20261012T184700+0000_30.json",
        f"ManagedSystem/{{}}/LogicalPartition/{NIL}/ProcessedMetrics",
        "ManagedSystem/{}/ProcessedMetrics?NoOfSamples=1",
    ],
)
def test_metric_links_name_the_system_in_both_captured_forms(path):
    def met(identity: str) -> bool:
        link = f"https://hmc.test/rest/api/pcm/{path.format(identity)}"
        [assertion] = metrics._link_assertions([{"link": link}], MIXED)
        return assertion.holds

    assert met(MIXED.lower())
    assert met(MIXED.upper())
    assert not met(NIL)
    assert not any(met(value) for value in INVALID_UUIDS)


@pytest.mark.parametrize(
    "link",
    [
        None,
        {},
        {"link": None},
        {"link": f"/rest/api/pcm/ProcessedMetrics/LogicalPartition_{MIXED}_30.json"},
        {"link": f"/rest/api/pcm/ProcessedMetrics?system=/ManagedSystem/{MIXED}"},
        {"link": f"/rest/api/pcm/ManagedSystem/{NIL}/LogicalPartition/{MIXED}/x"},
    ],
)
def test_metric_links_that_place_the_uuid_elsewhere_are_refused(link):
    [assertion] = metrics._link_assertions([link], MIXED)
    assert not assertion.holds


@pytest.mark.parametrize(
    ("found", "matches"),
    [(MIXED.lower(), True), (NIL, False), *((value, False) for value in UNREADABLE)],
)
def test_metric_documents_and_templates_compare_uuid_keys(found, matches):
    document = {"systemUtil": {"utilInfo": {"uuid": found}}}
    named = _met(metrics._document_assertions(document, MIXED))
    assert named["document-names-system"] is matches
    [template] = metrics._template_get_assertions("PASS", {"UUID": found}, MIXED)
    assert template.holds is matches


def test_missing_metric_identities_never_match_each_other():
    assert not _met(metrics._document_assertions({}, ""))["document-names-system"]
    [template] = metrics._template_get_assertions("PASS", {}, "")
    assert not template.holds


def test_feed_keys_fold_case_and_refuse_malformed_entries():
    entry = {"UUID": MIXED}
    assert connectivity._uuids([entry, {}]) == {MIXED.lower()}
    for value in UNREADABLE:
        expected = {MIXED.lower()} if value is None else set()
        assert connectivity._uuids([entry, {"UUID": value}]) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("baseline_uuid", "found", "present"),
    [
        (MIXED, MIXED.upper(), True),
        (MIXED, NIL, False),
        *((MIXED, value, False) for value in UNREADABLE),
        *((value, MIXED, False) for value in UNREADABLE),
        *((value, value, False) for value in UNREADABLE),
    ],
)
async def test_core_inventory_needs_the_baseline_partition(
    monkeypatch, baseline_uuid, found, present
):
    state = runner.RunState(group="round2-core")
    state.artifacts.lp3_uuid = baseline_uuid
    entry = {"UUID": found, "Resource": {"PartitionName": state.config.lp3_name}}

    async def call(_client, tool, **_kwargs):
        return "PASS", [entry] if tool == "hmc_list_lpars" else entry

    monkeypatch.setattr(state, "call", call)
    client: Any = None
    await connectivity._discover_partitions(client, state)

    [row] = [row for row in state.observations if row["operation"] == "lpar.get"]
    assert row["observation"]["result"] == ("passed" if present else "failed")
    assert state.artifacts.lp3_uuid == baseline_uuid


@pytest.mark.parametrize("value", UNREADABLE)
def test_packets_hold_on_a_value_that_is_not_a_uuid(value):
    with pytest.raises(packets.Held, match="UUID required"):
        packets._uuid(value)


def _collection_entry(identity: str, linked: str) -> Any:
    from xml.etree import ElementTree as ET

    atom, uom = packets.ATOM, packets.UOM
    return ET.fromstring(
        f'<entry xmlns="{atom}"><id>{identity}</id>'
        f'<link rel="SELF" href="https://hmc.test/rest/api/uom/X/{linked}"/>'
        '<content type="application/vnd.ibm.powervm.uom+xml; type=X">'
        f'<X xmlns="{uom}"/></content></entry>'
    )


def _check_entry(identity: str, linked: str) -> None:
    config = SimpleNamespace(host="hmc.test", port=443)
    node = _collection_entry(identity, linked)
    before = copy.deepcopy(node)
    packets._collection_entry(node, "X", config, "/rest/api/uom/X")
    assert node.find(f"{{{packets.ATOM}}}id").text == before[0].text


@pytest.mark.parametrize("prefix", ["", "urn:uuid:"])
def test_packet_entries_parse_the_envelope_apart_from_the_uuid(prefix):
    _check_entry(prefix + MIXED, MIXED)


@pytest.mark.parametrize("prefix", ["urn:uuid:urn:uuid:", "URN:UUID:", "uuid:", "urn:"])
def test_packet_entries_refuse_other_envelopes(prefix):
    with pytest.raises(packets.Held, match="UUID required"):
        _check_entry(prefix + MIXED, MIXED)


def test_packet_uuid_returns_the_shared_key():
    assert packets._uuid(MIXED) == MIXED.lower()


@pytest.mark.parametrize("console", [MIXED, *INVALID_UUIDS])
def test_packet_console_links_carry_one_uuid(console):
    from xml.etree import ElementTree as ET

    path = f"/rest/api/uom/ManagementConsole/{console}"
    node = ET.Element("link", rel="MANAGEMENT_CONSOLE", href=f"https://hmc.test{path}")
    config = SimpleNamespace(host="hmc.test", port=443)
    if console == MIXED:
        packets._collection_link(node, config, "", console=True)
        return
    with pytest.raises(packets.Held):
        packets._collection_link(node, config, "", console=True)


def test_link_key_changes_only_uuid_segments():
    link = f"https://HMC.test/rest/api/uom/LogicalPartition/{MIXED}?group={MIXED}"
    assert link_key(link) == link.replace(f"/{MIXED}", f"/{MIXED.lower()}"), (
        "the query keeps its spelling"
    )
    for text in (f"/x-{MIXED}/Name", f"/{MIXED}0", "", "Name"):
        assert link_key(text) == text


def test_comparable_record_changes_only_the_named_fields_in_a_copy():
    def record(uuid, name=MIXED):
        return {
            "UUID": uuid,
            "Resource": {
                "AtomID": {"@attrs": {"kb": "ROR"}, "#text": uuid},
                "PartitionName": name,
                "links": [{"href": f"/rest/{uuid}/Name"}, {"href": None}],
            },
        }

    original = record(MIXED)
    fields = {"UUID", "AtomID", "href"}
    assert comparable_record(original, fields) == record(MIXED.lower())
    assert original == record(MIXED)
    for value in UNREADABLE:
        assert comparable_record({"UUID": value}, fields) == {"UUID": value}


def test_comparable_xml_changes_only_identity_uuids_in_a_copy():
    def document(uuid, name=MIXED):
        return fromstring(
            '<entry xmlns="http://www.w3.org/2005/Atom" xmlns:u="urn:uom">'
            f'<id>urn:uuid:{uuid}</id><link href="/rest/{uuid}" title="{name}"/>'
            f"<content><u:AtomID>{uuid}</u:AtomID><u:Name>{name}</u:Name></content>"
            "</entry>"
        )

    original = document(MIXED)
    before = tostring(original)
    assert tostring(comparable_xml(original)) == tostring(document(MIXED.lower()))
    assert tostring(original) == before
    assert tostring(comparable_xml(document(NIL))) == tostring(document(NIL))


@pytest.mark.parametrize(
    "value", [v for v in INVALID_UUIDS if not v.startswith("urn:uuid:")]
)
def test_comparable_xml_keeps_malformed_identities(value):
    root = Element("{urn:uom}Atom")
    SubElement(root, "{urn:uom}AtomID").text = value
    assert tostring(comparable_xml(root)) == tostring(root)
