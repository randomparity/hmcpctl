"""ST42 disk, result and observation custody through the live-run entry points."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from live_test import evidence, st42_output


def test_claim_survives_replacement_and_missing_observations(tmp_path):
    result = tmp_path / "result.json"
    sidecar = evidence.observations_path(result)
    owner = st42_output.claim([(result, {}), (sidecar, [])])
    evidence.write_results(result, '{"owned":true}', st42_owner=owner)
    assert json.loads(result.read_bytes()) == {"owned": True}
    sidecar.unlink()
    with pytest.raises(ValueError, match="owned output"):
        evidence.write_results(sidecar, "[]")
    with pytest.raises(ValueError, match="owned output"):
        evidence.write_results(result, "{}")
    assert json.loads(result.read_bytes()) == {"owned": True}
    assert not sidecar.exists()
    evidence.write_results(sidecar, "[]", st42_owner=owner)


def test_case_equivalent_owner_uses_actual_filesystem(tmp_path):
    result = tmp_path / "output.json"
    sidecar = evidence.observations_path(result)
    st42_output.claim([(result, {}), (sidecar, [])])
    alternate = tmp_path / "OUTPUT.JSON"
    if alternate.exists():
        with pytest.raises(ValueError, match="owned output"):
            evidence.write_results(alternate, '"other"')
    else:
        evidence.write_results(alternate, '"other"')
        assert json.loads(alternate.read_bytes()) == "other"
    assert json.loads(result.read_bytes()) == {}


def test_conflicting_second_destination_preserves_both_owners(tmp_path):
    result = tmp_path / "first.json"
    sidecar = evidence.observations_path(result)
    st42_output.claim([(result, {}), (sidecar, [])])
    fresh = tmp_path / "next.json"
    with pytest.raises((ValueError, FileExistsError)):
        st42_output.claim([(fresh, {}), (sidecar, [])])
    assert not fresh.exists() and not st42_output._owner(fresh).exists()
    assert (
        json.loads(result.read_bytes()) == {} and json.loads(sidecar.read_bytes()) == []
    )
