"""Contract tests for the live-run evidence renderer.

The output's purpose is to be pasted into a pull request, so the allowlist
cases below are the load-bearing ones: a leak here is public.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SCRIPTS_ROOT = Path(__file__).parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS_ROOT))
import live_test_evidence as evidence  # noqa: E402

_SENTINEL = "SENTINEL-9ac1"


def _document(**overrides) -> dict:
    document = {
        "run": {
            "tested_commit": "a" * 40,
            "tree_clean": True,
            "group": "dedicated",
            "subtasks": [24],
            "finished": "2026-09-21T10:00:00+00:00",
        },
        "config": {"system_name": "sys-R1"},
        "hmc": {
            "host": f"{_SENTINEL}-host.internal",
            "port": 12443,
            "user": f"{_SENTINEL}-user",
            "verify_ssl": False,
        },
        "artifacts": {"pcie_run_marker": "pcie-deadbeef"},
        "results": [
            {
                "subtask": 24,
                "tool": "hmc_list_dedicated_pcie_slots",
                "status": "PASS",
                "result": "passed",
                "timestamp": "2026-09-21T09:59:00+00:00",
                "note": f"note carries {_SENTINEL}",
                "data": {"nested": [f"data carries {_SENTINEL}"]},
            }
        ],
    }
    document.update(overrides)
    return document


def _write(tmp_path: Path, document: dict) -> Path:
    path = tmp_path / "test-results-dedicated.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Only allowlisted, sanitised fields are emitted (Validation 6)
# ---------------------------------------------------------------------------


def test_no_sentinel_from_data_note_or_the_hmc_block_reaches_the_output(
    tmp_path, capsys
):
    assert evidence.main([str(_write(tmp_path, _document()))]) == 0

    captured = capsys.readouterr()
    assert _SENTINEL not in captured.out
    assert _SENTINEL not in captured.err
    assert "hmc_list_dedicated_pcie_slots" in captured.out


@pytest.mark.parametrize("field", ["tool", "status", "timestamp", "subtask"])
@pytest.mark.parametrize("delimiter", ["\n", "\r", "\x1b"])
def test_control_characters_cannot_inject_markdown(field, delimiter):
    document = _document()
    document["results"][0][field] = f"diagnostic{delimiter}{_SENTINEL}"
    assert _SENTINEL not in evidence.render(document)


@pytest.mark.parametrize("field", ["tool", "timestamp", "subtask", "status"])
def test_unknown_printable_row_values_remain_private(field):
    document = _document()
    row = dict(document["results"][0], result="observed")
    row[field] = f"diagnostic {_SENTINEL}"
    document["results"].append(row)
    rendered = evidence.render(document)
    assert rendered and _SENTINEL not in rendered
    assert _SENTINEL in row[field]


@pytest.mark.parametrize("field", ["group", "schema_version", "subtasks", "finished"])
def test_private_run_labels_are_not_exported(field):
    document = _document()
    document["run"][field] = [_SENTINEL] if field == "subtasks" else _SENTINEL
    rendered = evidence.render(document)
    assert rendered and _SENTINEL not in rendered


def test_a_tool_label_built_from_an_hmc_response_is_truncated(tmp_path, capsys):
    """`vmedia.py` builds labels as `f"tool ({name})"` from HMC text."""
    document = _document()
    document["results"][0]["tool"] = f"hmc_delete_optical_media ({_SENTINEL}.iso)"

    assert evidence.main([str(_write(tmp_path, document))]) == 0

    output = capsys.readouterr().out
    assert _SENTINEL not in output
    assert "hmc_delete_optical_media" in output


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("hmc_list_lpars", "hmc_list_lpars"),
        ("hmc_delete_optical_media (secret.iso)", "hmc_delete_optical_media"),
        ("hmc_run_command (chsyscfg -r prof -i 'x(y)')", "hmc_run_command"),
        ("  hmc_list_lpars  ", "hmc_list_lpars"),
        ("CLI jobs show", "CLI jobs show"),
        ("hmc_unregistered", "?"),
        (None, "?"),
        ("(leading)", "?"),
    ],
)
def test_tool_sanitisation_keeps_only_the_leading_identifier(label, expected):
    assert evidence.sanitise_tool(label) == expected


@pytest.mark.parametrize(
    "label",
    [
        "chsyscfg-io-slots-add",
        "chsyscfg-io-slots-remove",
        "chsyscfg-io-slots-remove-last",
        "chsyscfg-io-slots-remove-required",
        "hmc_modify_lpar-dedicated",
    ],
)
def test_source_verification_labels_require_an_exact_match(label):
    document = _document()
    row = document["results"][0]
    row["tool"] = label
    document["results"].append(dict(row, tool=f"{label}-{_SENTINEL}"))
    rendered = evidence.render(document)
    assert rendered and f"`{label}`" in rendered
    assert _SENTINEL not in rendered


def test_the_allowlist_is_closed_over_a_document_that_grew_a_field(tmp_path, capsys):
    """A field added to a row later must not appear merely by existing."""
    document = _document()
    document["results"][0]["future_field"] = f"added later, carries {_SENTINEL}"

    assert evidence.main([str(_write(tmp_path, document))]) == 0
    assert _SENTINEL not in capsys.readouterr().out


def test_allowlisted_row_emits_exactly_the_allowlisted_keys():
    row = evidence.allowlisted_row(
        {"subtask": 1, "tool": "t", "status": "PASS", "note": "x", "data": "y"}
    )

    assert set(row) == set(evidence._ROW_ALLOWLIST)


def test_a_row_that_is_not_an_object_does_not_crash_the_render():
    assert set(evidence.allowlisted_row("not a row")) == set(evidence._ROW_ALLOWLIST)


def test_every_allowlisted_field_has_a_column_title():
    """The table is generated from the allowlist; a missing title is a KeyError."""
    assert set(evidence._ROW_ALLOWLIST) <= set(evidence._COLUMN_TITLES)


def test_a_pipe_in_a_value_cannot_forge_a_table_column():
    value = "label | FAIL | forged"
    assert evidence.allowlisted_row({"tool": value})["tool"] == "?"
    assert evidence._cell("tool", value) == r"`label \| FAIL \| forged`"


# ---------------------------------------------------------------------------
# An unattributable run is refused (Validation 7)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "run",
    [
        None,
        {},
        {"tested_commit": None},
        {"tested_commit": ""},
        {"tested_commit": "  "},
        {"tested_commit": _SENTINEL},
    ],
    ids=["no-block", "empty-block", "null", "empty", "blank", "private"],
)
def test_a_document_without_a_commit_is_refused_with_no_output(tmp_path, capsys, run):
    document = _document()
    if run is None:
        del document["run"]
    else:
        document["run"] = run

    assert evidence.main([str(_write(tmp_path, document))]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "cannot be attributed" in captured.err


def test_a_run_block_that_is_not_an_object_is_refused(tmp_path, capsys):
    assert evidence.main([str(_write(tmp_path, _document(run="a" * 40)))]) == 1
    assert capsys.readouterr().out == ""


def test_an_unreadable_document_is_refused(tmp_path, capsys):
    assert evidence.main([str(tmp_path / "absent.json")]) == 1
    assert "cannot read" in capsys.readouterr().err


def test_a_json_document_that_is_not_an_object_is_refused(tmp_path, capsys):
    path = tmp_path / "results.json"
    path.write_text("[1, 2, 3]", encoding="utf-8")

    assert evidence.main([str(path)]) == 1
    assert "not a results document" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# The matrix matches the document (Validation 8)
# ---------------------------------------------------------------------------


def test_totals_and_rows_match_the_document(tmp_path, capsys):
    document = _document()
    tools = ["hmc_get_system", "hmc_list_lpars", "CLI jobs show", "hmc_run_command"]
    document["results"] = [
        {
            "subtask": n,
            "tool": tools[n],
            "status": status,
            "result": "r",
            "timestamp": "t",
        }
        for n, status in enumerate(["PASS", "PASS", "FAIL", "SKIP"])
    ]

    assert evidence.main([str(_write(tmp_path, document))]) == 0

    output = capsys.readouterr().out
    assert "**TOTAL 4** · PASS 2 · FAIL 1 · SKIP 1" in output
    for tool in tools:
        assert f"`{tool}`" in output


def test_the_commit_and_group_appear_in_the_header(tmp_path, capsys):
    assert evidence.main([str(_write(tmp_path, _document()))]) == 0

    output = capsys.readouterr().out
    assert "a" * 40 in output
    assert "`dedicated`" in output


@pytest.mark.parametrize("recorded", ["V1_0", "(not set)"])
def test_the_recorded_schema_version_appears_in_the_header(tmp_path, capsys, recorded):
    document = _document()
    document["run"]["schema_version"] = recorded

    assert evidence.main([str(_write(tmp_path, document))]) == 0

    assert f"Schema version: `{recorded}`" in capsys.readouterr().out


@pytest.mark.parametrize("recorded", [None, "", "  ", 7, ["V1_0"]])
def test_a_missing_or_malformed_schema_version_renders_a_placeholder(
    tmp_path, capsys, recorded
):
    """Results documents from before #1089 carry no field; none may crash the render."""
    document = _document()
    if recorded is not None:
        document["run"]["schema_version"] = recorded

    assert evidence.main([str(_write(tmp_path, document))]) == 0

    assert "Schema version: `(not recorded)`" in capsys.readouterr().out


def test_a_newline_in_the_schema_version_cannot_add_a_line(tmp_path, capsys):
    document = _document()
    document["run"]["schema_version"] = "V1_0\n| forged | row |"

    assert evidence.main([str(_write(tmp_path, document))]) == 0

    assert "forged" not in capsys.readouterr().out


def test_a_dirty_tree_is_stated_beside_the_commit(tmp_path, capsys):
    """The sha names a tree nobody exercised; a reader must not cite it silently."""
    document = _document()
    document["run"]["tree_clean"] = False

    assert evidence.main([str(_write(tmp_path, document))]) == 0

    output = capsys.readouterr().out
    assert "tree was dirty" in output
    assert "does not name the code that ran" in output


def test_an_unknown_clean_tree_state_is_stated(tmp_path, capsys):
    document = _document()
    document["run"]["tree_clean"] = None

    assert evidence.main([str(_write(tmp_path, document))]) == 0
    assert "clean-tree state unknown" in capsys.readouterr().out


def test_a_clean_tree_adds_no_qualifier(tmp_path, capsys):
    assert evidence.main([str(_write(tmp_path, _document()))]) == 0

    output = capsys.readouterr().out
    assert "tree was dirty" not in output
    assert "state unknown" not in output


def test_an_empty_result_set_renders_a_zero_matrix(tmp_path, capsys):
    assert evidence.main([str(_write(tmp_path, _document(results=[])))]) == 0
    assert "**TOTAL 0** · PASS 0 · FAIL 0 · SKIP 0" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# An interrupted run is marked PARTIAL, never read as a complete one (#1340)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("partial", [True, "yes", 1])
def test_a_partial_run_is_marked_and_does_not_claim_what_ran(tmp_path, capsys, partial):
    """A non-boolean marker fails closed: the runner only ever writes a bool."""
    document = _document()
    document["run"]["partial"] = partial

    assert evidence.main([str(_write(tmp_path, document))]) == 0

    output = capsys.readouterr().out
    assert output.startswith("**PARTIAL run**")
    assert "Subtasks selected (not all ran): `[24]`" in output
    assert "Interrupted: `2026-09-21T10:00:00+00:00`" in output
    assert "Subtasks dispatched" not in output
    assert "Finished" not in output
    assert "a" * 40 in output


def test_a_complete_run_renders_as_before(tmp_path, capsys):
    document = _document()
    document["run"]["partial"] = False

    assert evidence.main([str(_write(tmp_path, document))]) == 0

    output = capsys.readouterr().out
    assert output.startswith("Live run on `" + "a" * 40 + "`")
    assert "PARTIAL" not in output
    assert "Subtasks dispatched: `[24]`" in output
    assert "Finished: `2026-09-21T10:00:00+00:00`" in output


def test_a_missing_marker_renders_unconfirmed_completion(tmp_path, capsys):
    """A document written before #1336 has no `partial` key."""
    document = _document()
    document["run"].pop("partial", None)

    assert evidence.main([str(_write(tmp_path, document))]) == 0

    output = capsys.readouterr().out
    assert output.startswith("**PARTIAL run** — completion unconfirmed")
    assert "Subtasks selected: `[24]`" in output
    assert "Recorded: `2026-09-21T10:00:00+00:00`" in output
    assert "Interrupted" not in output and "Finished" not in output


@pytest.mark.parametrize("marker", [True, None])
def test_round2_core_reports_unconfirmed_completion(tmp_path, capsys, marker):
    document = _document()
    document["run"].update(group="round2-core", subtasks=[0, 1, 4, 8, 10, 12])
    if marker is not None:
        document["run"]["partial"] = marker
    document["results"][0].update(
        subtask=4, tool="hmc_get_lpar_description", status="FAIL", result="failed"
    )
    assert evidence.main([str(_write(tmp_path, document))]) == 0
    output = capsys.readouterr().out
    assert output.startswith("**PARTIAL run**")
    assert "completion unconfirmed" in output
    assert "Subtasks selected" in output
    assert "Finished" not in output
    assert "in flight" not in output
    assert _SENTINEL not in output


def test_system_profiles_private_filtered():
    document = _document()
    document["run"]["group"] = "system-profiles"
    document["run"]["subtasks"] = [44]
    document["artifacts"] = {
        "system_profile_baseline": {"private": _SENTINEL},
        "system_profile_jobs": [{"private": _SENTINEL}],
    }
    document["config"] = {"system_profile_members_json": _SENTINEL}
    document["results"] = [
        {
            "subtask": 44,
            "tool": "hmc_create_system_profile",
            "status": "PASS",
            "data": _SENTINEL,
        }
    ]
    rendered = evidence.render(document)
    assert rendered is not None and _SENTINEL not in rendered
    assert "hmc_create_system_profile" in rendered


def _vios_source_document():
    return {
        "schema_version": 1,
        "source_only": True,
        "run": {
            "group": "vios-ame-source",
            "subtasks": [],
            "tree_clean": True,
            "tested_commit": "a" * 40,
            "partial": False,
        },
        "cases": [
            {
                "outcome": "observed-accepted",
                "deletion": "confirmed-absent",
                "native_error": "PRIVATE-SENTINEL",
                "name": "PRIVATE-SENTINEL",
            }
        ],
        "results": [{"status": "PASS", "tool": "PRIVATE-SENTINEL"}],
        "hmc": {"host": "PRIVATE-SENTINEL"},
    }


def test_vios_source_is_never_a_product_matrix():
    rendered = evidence.render(_vios_source_document())
    assert rendered is not None and "SOURCE ONLY" in rendered
    assert "PRIVATE-SENTINEL" not in rendered and "PASS" not in rendered
    assert "observed-accepted" in rendered


@pytest.mark.parametrize("version", [None, 2, True, 1.0, "1", "missing"])
def test_vios_source_requires_supported_schema_version(version):
    document = _vios_source_document()
    document.pop("schema_version")
    if version != "missing":
        document["schema_version"] = version
    assert evidence.render(document) is None


@pytest.mark.parametrize("fault", ["flag", "group", "subtask", "commit", "outcome"])
def test_vios_source_contradiction_never_falls_through(fault):
    document = _vios_source_document()
    if fault == "flag":
        document["source_only"] = False
    elif fault == "group":
        document["run"]["group"] = "dedicated"
    elif fault == "subtask":
        document["run"]["subtasks"] = [58]
    elif fault == "commit":
        document["run"]["tested_commit"] = "PRIVATE-SENTINEL"
    else:
        document["cases"][0]["outcome"] = "PRIVATE-SENTINEL"
    assert evidence.render(document) is None


@pytest.mark.parametrize("field", ["outcome", "deletion"])
@pytest.mark.parametrize("value", [None, [], {}, True, 1, "PRIVATE-SENTINEL"])
def test_vios_source_malformed_observations_are_refused(field, value):
    document = _vios_source_document()
    document["cases"][0][field] = value
    assert evidence.render(document) is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("run", None),
        ("run", []),
        ("cases", None),
        ("cases", {}),
        ("cases", [None]),
        ("cases", [{}, {}, {}]),
        ("schema_version", 2),
    ],
)
def test_vios_source_malformed_envelope_is_refused(field, value):
    document = _vios_source_document()
    document[field] = value
    assert evidence.render(document) is None


@pytest.mark.parametrize(
    "commit", [None, "A" * 40, "a" * 39, "a" * 41, "a" * 40 + "\n"]
)
def test_vios_source_commit_is_strict_lowercase_sha(commit):
    document = _vios_source_document()
    document["run"]["tested_commit"] = commit
    assert evidence.render(document) is None


@pytest.mark.parametrize("partial", [True, None, 0, "false"])
def test_vios_source_only_literal_false_claims_completed(partial):
    document = _vios_source_document()
    document["run"]["partial"] = partial
    rendered = evidence.render(document)
    assert rendered is not None and "Interrupted/held" in rendered
    assert "Source observations completed" not in rendered


def test_vios_source_empty_observations_remain_source_only():
    document = _vios_source_document()
    document["cases"] = []
    rendered = evidence.render(document)
    assert rendered is not None and "SOURCE ONLY" in rendered
    assert "TOTAL" not in rendered and "PASS" not in rendered


def _boot_source_document():
    return {
        "schema_version": 1,
        "source_only": True,
        "run": {
            "group": "vios-boot-source",
            "subtasks": [],
            "tested_commit": "a" * 40,
            "tree_clean": True,
            "partial": False,
        },
        "cases": [
            {
                "index": i,
                "observation": "exact",
                "record": "PRIVATE-SENTINEL",
                "native_readback": "PRIVATE-SENTINEL",
            }
            for i in range(8)
        ],
        "deletion": {"execution": "acknowledged", "observation": {"outcome": "exact"}},
        "results": [{"status": "PASS", "tool": "PRIVATE-SENTINEL"}],
        "hmc": {"host": "PRIVATE-SENTINEL"},
    }


def test_boot_source_renderer_allowlist():
    rendered = evidence.render(_boot_source_document())
    assert rendered is not None and "SOURCE ONLY" in rendered
    assert "PRIVATE-SENTINEL" not in rendered and "PASS" not in rendered
    for i in range(1, 9):
        assert f"| {i} | exact |" in rendered


@pytest.mark.parametrize(
    "fault",
    [
        "schema",
        "bool-index",
        "order",
        "group",
        "flag",
        "commit",
        "partial",
        "outcome",
        "delete",
        "run",
        "cases",
    ],
)
def test_boot_source_renderer_never_falls_through(fault):
    d = _boot_source_document()
    if fault == "schema":
        d["schema_version"] = True
    elif fault == "bool-index":
        d["cases"][0]["index"] = False
    elif fault == "order":
        d["cases"].reverse()
    elif fault == "group":
        d["run"]["group"] = "dedicated"
    elif fault == "flag":
        d["source_only"] = False
    elif fault == "commit":
        d["run"]["tested_commit"] = "PRIVATE-SENTINEL"
    elif fault == "partial":
        d["run"]["partial"] = "PRIVATE-SENTINEL"
    elif fault == "outcome":
        d["cases"][0]["observation"] = "PRIVATE-SENTINEL"
    elif fault == "delete":
        d["deletion"]["observation"]["outcome"] = "PRIVATE-SENTINEL"
    elif fault == "run":
        d["run"] = None
    elif fault == "cases":
        d["cases"] = [None]
    assert evidence.render(d) is None


def _boot_start_document():
    return {
        "group": "lpar-boot-start",
        "mode": "recover",
        "case": "boot-raw",
        "source_only": False,
        "run": {
            "group": "lpar-boot-start",
            "tested_commit": "a" * 40,
            "tree_clean": True,
        },
        "complete": True,
        "clean": True,
        "history_verified": True,
        "session": {"closed": True, "local_closed": True},
        "original_results_sha256": "b" * 64,
        "private": {"raw": _SENTINEL, "hostname": _SENTINEL},
    }


def test_boot_start_renderer_requires_recovery_and_filters_all_provider_data():
    result = evidence.render(_boot_start_document())
    assert result is not None and "CLEAN" in result and _SENTINEL not in result
    assert "boot-raw" in result and "a" * 40 in result


@pytest.mark.parametrize(
    "field,value",
    [
        ("mode", "run"),
        ("complete", False),
        ("history_verified", False),
        ("clean", False),
        ("source_only", True),
        ("case", _SENTINEL),
    ],
)
def test_boot_start_incomplete_or_source_evidence_cannot_qualify(field, value):
    d = _boot_start_document()
    d[field] = value
    result = evidence.render(d)
    assert result is None or "CLEAN" not in result
    assert result is None or _SENTINEL not in result


@pytest.mark.parametrize(
    "document",
    [
        {"group": "client-ethernet-update"},
        {
            "group": "client-ethernet-update",
            "schema_version": 1,
            "result": "retained_verified_change",
        },
    ],
)
def test_st69_unattributed_or_fabricated_result_has_no_matrix(document):
    assert evidence.render(document) is None


# ---------------------------------------------------------------------------
# vNIC update-mode source recovery records (ADR 0371)
# ---------------------------------------------------------------------------

# Synthetic private values: a VLAN ID and a MAC in the HMC's 12-hex form.
_VNIC_VLAN, _VNIC_MAC = "3917", "0a1b2c3d4e5f"  # pragma: allowlist secret


def _vnic_recovery(**overrides) -> dict:
    document = {
        "group": "vnic-creation-policy",
        "stage": "recover",
        "packet_sha256": "b" * 64,
        "expected_commit": "c" * 40,
        "complete": True,
        "status": "CLEAN",
        "intents": [],
        "version": 2,
        "purpose": "update-mode-source",
        "evidence_class": "source-only",
        "case": "finite-update",
        "baseline": {
            "identity": {
                "system": f"{_SENTINEL}-sys",
                "lpar": f"{_SENTINEL}-lpar",
                "description": f"{_SENTINEL}-owner",
            },
            "vnics": [
                {
                    "slot_num": f"{_SENTINEL}-slot",
                    "allowed_vlan_ids": _VNIC_VLAN,
                    "allowed_os_mac_addrs": _VNIC_MAC,
                }
            ],
        },
        "session": {"logged_on": True, "logged_off": True},
        "counts": {"rest": 3, "ssh": 4},
    }
    document.update(overrides)
    return document


@pytest.mark.parametrize(
    "case,status,row",
    [
        (
            "finite-update",
            "CLEAN",
            "| finite-update | completed | verified | unchanged | CLEAN |",
        ),
        (
            "vlan-remove-last",
            "MANUAL_RECOVERY",
            (
                "| vlan-remove-last | not established | not established | "
                "not established | HELD |"
            ),
        ),
    ],
)
def test_vnic_source_recovery_renders_fixed_row(case, status, row):
    result = evidence.render(_vnic_recovery(case=case, status=status))
    assert result is not None
    assert row in result.splitlines()
    assert f"`{'c' * 40}`" in result
    assert f"Packet: sha256 `{'b' * 64}`" in result


def test_vnic_source_recovery_withholds_private_values(tmp_path, capsys):
    document = _vnic_recovery(
        error=f"{_SENTINEL}-error", reason=f"HSCLAB1F {_SENTINEL} {_VNIC_VLAN}"
    )

    assert evidence.main([str(_write(tmp_path, document))]) == 0

    out = capsys.readouterr().out
    assert "| finite-update | completed |" in out
    for private in (_SENTINEL, _VNIC_VLAN, _VNIC_MAC, "HSCLAB1F"):
        assert private not in out


_VNIC_FIXTURE = {"version": 3, "purpose": "vnic-source-fixture", "case": None}


@pytest.mark.parametrize(
    "overrides",
    [
        {"stage": "preflight"},
        {"stage": "capture"},
        {"complete": False},
        {"session": {"logged_on": True, "logged_off": False}},
        {"intents": ["create"]},
        {"effect_commands": []},
        {"expected_commit": "C" * 40},
        {"expected_commit": "c" * 39},
        {"packet_sha256": "x"},
        {"case": f"{_SENTINEL}-case"},
        {"status": "READY"},
        {"version": 1},
        {"version": True},
        {"purpose": "vnic-source-fixture"},
        _VNIC_FIXTURE,
        {"evidence_class": "product"},
    ],
    ids=lambda overrides: ",".join(overrides),
)
def test_vnic_source_non_recovery_records_refuse(overrides):
    document = _vnic_recovery(**overrides)
    # A valid generic run block proves a refusal cannot fall through to the matrix.
    document["run"] = {"tested_commit": "a" * 40, "tree_clean": True}

    assert evidence.render(document) is None


def test_vnic_source_refusal_exits_without_output(tmp_path, capsys):
    path = _write(tmp_path, _vnic_recovery(**_VNIC_FIXTURE))

    assert evidence.main([str(path)]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "cannot be attributed" in captured.err
    assert "run.tested_commit" not in captured.err.splitlines()[0]


def test_unknown_result_is_private():
    assert evidence.allowlisted_row({"result": _SENTINEL})["result"] == "?"
