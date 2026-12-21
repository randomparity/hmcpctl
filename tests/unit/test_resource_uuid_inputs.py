"""HMC resource fields within reconfiguration schemas and job paths."""

import pytest
from pydantic import ValidationError
from resource_uuid_cases import INVALID_UUIDS, NON_STRING_UUIDS, VALID_UUIDS

from hmcpctl.jobs.core import canonical_job_path
from hmcpctl.operations.lpar.reconfiguration.core import DiskAdd, DiskDetach


@pytest.mark.parametrize("area", ["uom", "templates"])
@pytest.mark.parametrize("value", VALID_UUIDS + INVALID_UUIDS)
def test_uuid_input_self_path(area, value):
    path = f"/rest/api/{area}/jobs/aBc"
    link = f"{path}/{value}"
    assert canonical_job_path(link) == (path if value in VALID_UUIDS else link)


@pytest.mark.parametrize("value", VALID_UUIDS + INVALID_UUIDS + NON_STRING_UUIDS)
@pytest.mark.parametrize(
    "model, field",
    [(DiskAdd, "vg_uuid"), (DiskAdd, "vios_uuid"), (DiskDetach, "vios_uuid")],
)
def test_uuid_input_schema(model, field, value):
    data = {"name": "Data", "vios_uuid": VALID_UUIDS[0]}
    if model is DiskAdd:
        data.update(vg_uuid=VALID_UUIDS[1], capacity_mib=1024)
    data[field] = value
    if value in VALID_UUIDS:
        assert model.model_validate(data).model_dump() == data
        assert model.model_json_schema()["properties"][field]["maxLength"] == 36
    else:
        with pytest.raises(ValidationError) as err:
            model.model_validate(data)
        assert err.value.errors()[0]["loc"] == (field,)
