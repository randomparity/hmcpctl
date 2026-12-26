"""HMC UUID syntax, schema and identity comparison share one owner."""

import re
import subprocess
import sys

import pytest
from pydantic import TypeAdapter, ValidationError
from resource_uuid_cases import INVALID_UUIDS, MIXED, NON_STRING_UUIDS, VALID_UUIDS

from hmcpctl import resource_identity
from hmcpctl._resource_uuid import (
    ResourceUUID,
    is_uuid,
    resource_link_key,
    resource_uuid_key,
)


def test_leaf_import_does_not_load_resolution():
    subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, hmcpctl._resource_uuid\n"
                "assert 'hmcpctl.resource_identity' not in sys.modules\n"
                "assert 'hmcpctl.client.client_resolution' not in sys.modules"
            ),
        ],
        check=True,
    )


def test_resolution_exposes_the_shared_predicate():
    assert resource_identity.is_uuid is is_uuid


@pytest.mark.parametrize("value", VALID_UUIDS + INVALID_UUIDS)
def test_predicate_and_emitted_constraints_match_corpus(value):
    expected = value in VALID_UUIDS
    assert is_uuid(value) is expected
    schema = TypeAdapter(ResourceUUID).json_schema()
    assert schema["type"] == "string"
    matches = re.search(schema["pattern"], value) is not None
    assert (matches and len(value) <= schema["maxLength"]) is expected


@pytest.mark.parametrize("value", VALID_UUIDS)
def test_schema_preserves_wire_spelling(value):
    assert TypeAdapter(ResourceUUID).validate_python(value) == value


@pytest.mark.parametrize("value", NON_STRING_UUIDS)
def test_non_string_cannot_fall_through_as_a_name(value):
    with pytest.raises(TypeError):
        resource_identity.is_uuid(value)


@pytest.mark.parametrize("value", INVALID_UUIDS + NON_STRING_UUIDS)
def test_schema_rejects_invalid_inputs(value):
    with pytest.raises(ValidationError):
        TypeAdapter(ResourceUUID).validate_python(value)


@pytest.mark.parametrize("value", INVALID_UUIDS + NON_STRING_UUIDS)
def test_invalid_input_cannot_produce_a_key(value):
    with pytest.raises(ValueError, match="^Expected an HMC resource UUID$"):
        resource_uuid_key(value)


@pytest.mark.parametrize("value", VALID_UUIDS)
def test_keys_fold_case_only(value):
    assert resource_uuid_key(value) == value.lower()


@pytest.mark.parametrize(
    "link",
    [
        "https://HMC.test:443/rest/api/uom/LogicalPartition/{}",
        "https://HMC.test/rest/api/uom/ManagedSystem/{}/SharedProcessorPool/{}",
        # Captured SELF links repeat the UUID after one resource type.
        "https://HMC.test/rest/api/uom/VirtualIOServer/{}/{}",
        "https://HMC.test/rest/api/uom/ManagedSystem/{}/LogicalPartition",
        "/rest/api/uom/LogicalPartition/{}/LogicalPartitionProfile/{}",
        "/rest/api/uom/VirtualIOServer/{}?group=ViosSCSIMapping",
    ],
)
def test_link_keys_fold_only_the_uuids_in_the_path(link):
    assert resource_link_key(link.replace("{}", MIXED)) == link.replace(
        "{}", MIXED.lower()
    )


@pytest.mark.parametrize(
    "link",
    [
        *(f"/rest/api/uom/LogicalPartition/{value}" for value in INVALID_UUIDS),
        f"/rest/api/uom/LogicalPartition/{MIXED}/LogicalPartitionProfile/{MIXED[:-1]}",
        f"/rest/api/uom/LogicalPartition/{MIXED}/VirtualDisk/Work",
        f"/rest/api/uom/LogicalPartition/{MIXED}/",
        f"/rest/api/uom/{MIXED}",
        f"/rest/api/uom/jobs/{MIXED}",
        f"/rest/api/web/File/{MIXED}",
        f"https://{MIXED}/rest/api/uom/LogicalPartition",
        f"/other?next=/rest/api/uom/LogicalPartition/{MIXED}",
        MIXED,
    ],
)
def test_other_links_keep_their_exact_text(link):
    assert resource_link_key(link) == link


def test_link_keys_keep_uuids_outside_the_path():
    tail = f"?after=/rest/api/uom/LogicalPartition/{MIXED}#{MIXED}"
    link = "/rest/api/uom/LogicalPartition/"
    assert resource_link_key(link + MIXED + tail) == link + MIXED.lower() + tail
