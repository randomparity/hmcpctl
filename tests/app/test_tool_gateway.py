"""hmc_search_tools and hmc_invoke_tool over MCP (#1219, ADR 0189 Decision 3)."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterator
from typing import Literal
from unittest.mock import AsyncMock, call

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from hmcpctl.audit import sink as audit_sink
from hmcpctl.authorization.access_policy import compile_access_policy
from hmcpctl.authorization.dispatch_scope import dispatch_authorizer
from hmcpctl.server import TOOL_SECURITY, create_mcp
from hmcpctl.server_tools.command import configure_arbitrary_command_tool
from hmcpctl.server_tools.gateway import register_gateway_tools
from hmcpctl.tool_security import ToolSecurity

SEARCH = "hmc_search_tools"
INVOKE = "hmc_invoke_tool"
TIER_META_KEY = "io.github.randomparity.hmcpctl/catalog-tier"
_GATEWAY = [SEARCH, INVOKE]
_STATUS = "hmc_operation_status"


@pytest.fixture(autouse=True)
def environment_only_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep build_config off a developer's own TOML profiles (AGENTS.md, HMC_* leaks)."""
    monkeypatch.setenv("HMC_HOST", "hmc.test")
    monkeypatch.delenv("HMC_AGENT_ID", raising=False)


@pytest.fixture
def records() -> Iterator[list[dict]]:
    """Every authorization audit record emitted during the test, parsed."""
    parsed: list[dict] = []

    class _Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            parsed.append(json.loads(record.getMessage()))

    logger = logging.getLogger(audit_sink.AUDIT_LOGGER_NAME)
    handler, level, propagate = _Collect(), logger.level, logger.propagate
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    yield parsed
    logger.removeHandler(handler)
    logger.setLevel(level)
    logger.propagate = propagate


def _policy(*grants: dict):
    return compile_access_policy(
        {"policies": {"test": {"grants": list(grants)}}},
        "test",
        TOOL_SECURITY,
        "test-tool-gateway.toml",
    )


def _grant(*tools: str, connections: tuple[str, ...] = ("<default>",)) -> dict:
    return {
        "tools": list(tools),
        "connections": list(connections),
        "targets": "all-targets",
    }


def _app(*tools: str, catalog: Literal["primary", "registered"] = "primary") -> FastMCP:
    return create_mcp(_policy(_grant(*_GATEWAY, *tools)), catalog=catalog)


def _call(app: FastMCP, name: str, arguments: dict):
    async def go():
        async with Client(app) as client:
            return (await client.call_tool(name, arguments)).structured_content

    return asyncio.run(go())


def _listed(app: FastMCP):
    async def go():
        async with Client(app) as client:
            return {tool.name: tool for tool in await client.list_tools()}

    return asyncio.run(go())


def _names(result: dict) -> list[str]:
    return [entry["name"] for entry in result["tools"]]


def test_security_classification_is_conservative():
    search, invoke = TOOL_SECURITY[SEARCH], TOOL_SECURITY[INVOKE]
    assert (search.effect, search.operation) == ("read", "tools.search")
    assert (invoke.effect, invoke.operation) == ("destructive", "tools.invoke")
    listed = _listed(_app())
    assert listed[SEARCH].annotations.read_only_hint is True
    assert listed[INVOKE].annotations.destructive_hint is True


def test_search_by_query_ranks_bounded_matches_without_schemas():
    app = create_mcp(
        _policy(
            _grant(
                SEARCH,
                "hmc_power_on_lpar",
                "hmc_power_off_lpar",
                "hmc_list_lpars",
                "hmc_list_systems",
            )
        )
    )
    result = _call(app, SEARCH, {"query": "power off lpar", "limit": 1})
    assert _names(result) == ["hmc_power_off_lpar"]
    assert (result["limit"], result["truncated"]) == (1, True)
    entry = result["tools"][0]
    assert entry["effect"] == "destructive"
    assert entry["summary"] and "\n" not in entry["summary"]
    assert set(entry["maturity"]) >= {"implementation", "verification"}
    assert entry["input_schema"] is None


def test_search_by_exact_name_returns_its_full_input_schema():
    app = _app(_STATUS)
    result = _call(app, SEARCH, {"name": _STATUS})
    (entry,) = result["tools"]
    assert entry["name"] == _STATUS
    assert entry["input_schema"] == _listed(app)[_STATUS].input_schema


def test_search_sees_only_what_the_policy_exposes():
    app = _app(_STATUS)
    assert _call(app, SEARCH, {"name": "hmc_power_off_lpar"})["tools"] == []
    assert "hmc_power_off_lpar" not in _names(
        _call(app, SEARCH, {"query": "power off partition", "limit": 20})
    )


def test_search_with_no_match_is_an_empty_page():
    result = _call(_app(), SEARCH, {"query": "zzzqqq"})
    assert result == {"tools": [], "limit": 10, "truncated": False}


def test_search_omits_the_arbitrary_command_tool_unless_enabled():
    policy = _policy(_grant(SEARCH, "hmc_run_command"))
    app = create_mcp(policy)
    assert _call(app, SEARCH, {"name": "hmc_run_command"})["tools"] == []
    asyncio.run(
        configure_arbitrary_command_tool(
            True,
            app,
            permits=policy.permits_tool,
            authorize=dispatch_authorizer(policy),
        )
    )
    assert _names(_call(app, SEARCH, {"name": "hmc_run_command"})) == [
        "hmc_run_command"
    ]


@pytest.mark.parametrize(
    ("arguments", "reason"),
    [
        ({}, "invalid_arguments: "),
        ({"query": "power", "name": _STATUS}, "invalid_arguments: "),
        ({"query": ""}, "invalid_query: "),
        ({"query": "hmc --"}, "invalid_query: "),
        ({"query": "x" * 201}, "invalid_query: "),
        ({"query": "power", "limit": 0}, "invalid_limit: "),
        ({"query": "power", "limit": 21}, "invalid_limit: "),
    ],
)
def test_malformed_searches_are_tool_errors(arguments, reason):
    with pytest.raises(ToolError, match=reason):
        _call(_app(), SEARCH, arguments)


def test_invoke_returns_the_invoked_tools_own_result(records):
    app = _app(_STATUS)
    direct = _call(app, _STATUS, {"limit": 3})
    records.clear()
    assert _call(app, INVOKE, {"name": _STATUS, "arguments": {"limit": 3}}) == {
        "name": _STATUS,
        "result": direct,
    }
    assert [(r["tool"], r["decision"]) for r in records] == [
        (INVOKE, "allow"),
        (_STATUS, "allow"),
    ]


def _toy_app() -> FastMCP:
    """Tools whose results take each shape FastMCP can give a direct call."""
    app = FastMCP(name="toy")

    def toy_list() -> list[int]:
        return [1, 2]

    def toy_none() -> None:
        return None

    def toy_object() -> dict[str, int]:
        return {"a": 1}

    def toy_text() -> str:
        return "hi"

    def toy_empty() -> list[object]:
        return []

    for handler in (toy_list, toy_none, toy_object):
        app.tool(handler)
    # No output schema: the result reaches a client as content blocks only.
    for handler in (toy_text, toy_empty):
        app.tool(handler, output_schema=None)
    security = {
        name: ToolSecurity("read", f"toy.{name}", "none", connection_argument=None)
        for name in ("toy_list", "toy_none", "toy_object", "toy_text", "toy_empty")
    }
    register_gateway_tools(
        app, security, permits=lambda _name: True, authorize=lambda *_args: None
    )
    return app


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("toy_list", [1, 2]),
        ("toy_none", None),
        ("toy_object", {"a": 1}),
        ("toy_text", "hi"),
        ("toy_empty", None),
    ],
)
def test_invoke_result_is_what_a_direct_call_returns(name, expected):
    app = _toy_app()

    async def go():
        async with Client(app) as client:
            direct = await client.call_tool(name, {})
            invoked = await client.call_tool(INVOKE, {"name": name, "arguments": {}})
            return direct, invoked.structured_content

    direct, invoked = asyncio.run(go())
    assert invoked == {"name": name, "result": expected}
    texts = [getattr(block, "text", None) for block in direct.content]
    assert direct.data == expected or texts == ([expected] if expected else [])


def test_invoke_reenters_the_invoked_tools_authorization(records):
    app = create_mcp(_policy(_grant(*_GATEWAY), _grant(_STATUS, connections=("lab",))))
    with pytest.raises(ToolError, match="access policy"):
        _call(app, INVOKE, {"name": _STATUS, "arguments": {}})
    assert (records[-1]["tool"], records[-1]["decision"]) == (_STATUS, "deny")


def test_invoke_runs_the_invoked_tools_argument_validation():
    with pytest.raises(ToolError, match="invalid_limit: "):
        _call(_app(_STATUS), INVOKE, {"name": _STATUS, "arguments": {"limit": 0}})
    with pytest.raises(ToolError, match="(?i)validation error"):
        _call(_app(_STATUS), INVOKE, {"name": _STATUS, "arguments": {"limit": "many"}})


def test_unknown_withheld_and_disabled_names_get_one_denial():
    # hmc_run_command is granted but, without --enable-arbitrary-command, disabled.
    policy = _policy(_grant(*_GATEWAY, "hmc_run_command"))
    app = create_mcp(policy)
    messages = set()
    for name in ("hmc_no_such_tool", "hmc_power_off_lpar", "hmc_run_command"):
        with pytest.raises(ToolError) as error:
            _call(app, INVOKE, {"name": name, "arguments": {}})
        messages.add(str(error.value))
    assert len(messages) == 1
    assert "tool_unavailable: " in next(iter(messages))


@pytest.mark.parametrize("name", _GATEWAY)
def test_invoke_refuses_the_gateway_tools(name):
    with pytest.raises(ToolError, match="gateway_recursion: "):
        _call(_app(), INVOKE, {"name": name, "arguments": {}})


def test_invoke_refuses_an_enabled_arbitrary_command_tool():
    policy = _policy(_grant(*_GATEWAY, "hmc_run_command"))
    app = create_mcp(policy)
    asyncio.run(
        configure_arbitrary_command_tool(
            True,
            app,
            permits=policy.permits_tool,
            authorize=dispatch_authorizer(policy),
        )
    )
    with pytest.raises(ToolError, match="arbitrary_command_refused: "):
        _call(
            app, INVOKE, {"name": "hmc_run_command", "arguments": {"cmd": "lshmc -V"}}
        )


def test_invoke_refuses_oversized_arguments_before_dispatch(records):
    app = _app(_STATUS)
    records.clear()
    with pytest.raises(ToolError, match="arguments_too_large: "):
        _call(app, INVOKE, {"name": _STATUS, "arguments": {"cursor": "x" * 65_536}})
    assert [r["tool"] for r in records] == [INVOKE]


def test_gateway_tools_are_absent_when_the_policy_withholds_them():
    listed = _listed(create_mcp(_policy(_grant(_STATUS))))
    assert set(listed) == {_STATUS}


def test_default_listing_is_the_primary_catalog():
    listed = _listed(_app("hmc_provision_lpar", "hmc_list_lpars", _STATUS))
    assert set(listed) == {*_GATEWAY, "hmc_provision_lpar", _STATUS}
    assert {tool.meta[TIER_META_KEY] for tool in listed.values()} == {"primary"}


def test_an_unlisted_permitted_specialist_is_still_found_and_called_by_name():
    app = _app("hmc_list_lpars", _STATUS)
    assert "hmc_list_lpars" not in _listed(app)
    assert _names(_call(app, SEARCH, {"name": "hmc_list_lpars"})) == ["hmc_list_lpars"]
    with pytest.raises(ToolError, match="Missing HMC configuration"):
        _call(app, "hmc_list_lpars", {})


def test_registered_listing_marks_tiers():
    policy = _policy(_grant(*_GATEWAY, "hmc_provision_lpar", "hmc_list_lpars", _STATUS))
    listed = _listed(create_mcp(policy, catalog="registered"))
    assert set(listed) == {*_GATEWAY, "hmc_provision_lpar", "hmc_list_lpars", _STATUS}
    tiers = {name: tool.meta[TIER_META_KEY] for name, tool in listed.items()}
    assert tiers == {
        SEARCH: "primary",
        INVOKE: "primary",
        "hmc_provision_lpar": "primary",
        _STATUS: "primary",
        "hmc_list_lpars": "secondary",
    }


def test_create_mcp_refuses_an_unknown_catalog():
    with pytest.raises(ValueError, match="'primary' or 'registered'"):
        create_mcp(_policy(_grant(_STATUS)), catalog="full")  # type: ignore[arg-type]


@pytest.mark.parametrize("has_job", [False, True])
def test_workflow_step_job_survives_actual_mcp_schema_and_serialization(
    monkeypatch, has_job
):
    from hmcpctl.jobs import job_outcome
    from hmcpctl.operations.lpar.provisioning.core import AttachDiskResult
    from hmcpctl.operations.lpar.workflow_contract import WorkflowStep
    from hmcpctl.server_tools.storage import resources

    name = "hmc_attach_disk_to_lpar"
    job = (
        job_outcome("job-1", {"Resource": {"JobID": "job-1", "Status": "RUNNING"}})
        if has_job
        else None
    )
    result = AttachDiskResult(
        True,
        "lp-test",
        False,
        (WorkflowStep("storage", "ok", {"UUID": "volume-1"}, job),),
        (),
    )
    monkeypatch.setattr(resources, "with_client", lambda op, **kwargs: result)
    app = _app(name, catalog="registered")
    response = _call(
        app,
        name,
        {
            "lpar_name_or_uuid": "lp-test",
            "vios_uuid": "vios-test",
            "vg_uuid": "vg-test",
            "disk_name": "disk-test",
            "capacity_mib": 1,
        },
    )
    assert response["steps"][0]["result"] == {"UUID": "volume-1"}
    assert response["steps"][0]["job"] == (
        {
            "job_id": "job-1",
            "status": "RUNNING",
            "timed_out": True,
            "error": None,
            "job": {"Resource": {"JobID": "job-1", "Status": "RUNNING"}},
            "found": True,
            "job_href": None,
        }
        if has_job
        else None
    )

    async def schema():
        async with Client(app) as client:
            return next(
                tool.output_schema
                for tool in await client.list_tools()
                if tool.name == name
            )

    output_schema = asyncio.run(schema())
    job_schema = output_schema["properties"]["steps"]["items"]["properties"]["job"]
    assert job_schema["default"] is None
    assert {"type": "null"} in job_schema["anyOf"]
    assert "job_id" in job_schema["anyOf"][0]["required"]


@pytest.mark.parametrize("missing", [False, True])
def test_get_job_wire_preserves_corrected_handle_and_raw_entry(monkeypatch, missing):
    from hmcpctl.errors import HMCError
    from hmcpctl.server_tools import jobs

    stale = "/rest/api/uom/jobs/stale-job"
    raw = {
        "Resource": {"JobID": "job-1", "Status": "RUNNING"},
        "link": stale,
    }
    hmc = AsyncMock()
    hmc.get_job_entry.side_effect = [
        HMCError("missing", status_code=404),
        None if missing else raw,
    ]

    def with_client(operation, **kwargs):
        return asyncio.run(operation(hmc))

    monkeypatch.setattr(jobs, "with_client", with_client)
    app = _app("hmc_get_job", catalog="registered")
    schema = _listed(app)["hmc_get_job"].output_schema
    assert set(schema["required"]) == {
        "job_id",
        "status",
        "timed_out",
        "error",
        "job",
        "found",
        "job_href",
    }
    data = _call(app, "hmc_get_job", {"job_id": "job-1", "job_href": stale})
    assert data["job_id"] == "job-1"
    assert data["found"] is (not missing)
    assert data["job_href"] is None
    assert data["job"] == (None if missing else raw)
    assert hmc.get_job_entry.call_args_list == [
        call("job-1", job_href=stale),
        call("job-1", job_href=None),
    ]


@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize("nested", [True, False])
@pytest.mark.parametrize(
    ("disks", "message"),
    [
        (["disk"] * 65, "up to 64"),
        ([{"unexpected": ["nested"]}], "256"),
        (["d" * 257], "256"),
        ({"wrong": []}, "up to 64"),
    ],
)
def test_storage_extend_bound_precedes_generic_validation(
    monkeypatch, records, strict, nested, disks, message
):
    from fastmcp.tools import function_tool

    from hmcpctl.server_tools import gateway

    app = _app("hmc_extend_volume_group")
    app.strict_input_validation = strict

    def unexpected(*args, **kwargs):
        pytest.fail("oversized visible extend reached generic traversal")

    monkeypatch.setattr(function_tool, "_is_json_data", unexpected)
    monkeypatch.setattr(gateway, "_argument_size", unexpected)
    args = {
        "vios_name_or_uuid": "vios1",
        "vg": "group",
        "physical_volumes": disks,
    }

    async def call():
        async with Client(app) as client:
            await client.call_tool(
                INVOKE if nested else "hmc_extend_volume_group",
                {"name": "hmc_extend_volume_group", "arguments": args}
                if nested
                else args,
            )

    with pytest.raises(ToolError, match=message):
        asyncio.run(call())
    assert [r["tool"] for r in records] == ([INVOKE] if nested else [])


@pytest.mark.parametrize("strict", [True, False])
def test_withheld_extend_does_not_disclose_early_bound(strict):
    app = _app()
    app.strict_input_validation = strict

    async def call(name):
        async with Client(app) as client:
            return await client.call_tool(
                INVOKE,
                {"name": name, "arguments": {"physical_volumes": ["disk"] * 65}},
                raise_on_error=False,
            )

    withheld = asyncio.run(call("hmc_extend_volume_group"))
    unknown = asyncio.run(call("hmc_unknown_storage_tool"))
    assert withheld.is_error and withheld.content == unknown.content
