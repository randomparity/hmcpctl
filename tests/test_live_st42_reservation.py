"""Restart, history and independent recovery through the named vg-lifecycle runner."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from test_live_st42_storage import GROUP, PV, PV2, PVID, PVID2, Inventory

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
import live_test_recovery as recovery
import live_vg_lifecycle
from live_test import config as live_config
from live_test import evidence, runner, st42_history, st42_lifecycle, st42_output
from live_test import st42_reservation as custody

from hmcpctl.client.core import HMCClient

ROOT = Path(__file__).resolve().parents[1]


class Window:
    def __init__(
        self, monkeypatch, tmp_path, fault=None, fallback=False, *, second=False
    ):
        self.fs = tmp_path.resolve()
        self.account = self.fs / "account"
        self.account.mkdir(mode=0o700)
        self.result = self.fs / "test-results-vg-lifecycle.json"
        self.model = Inventory(fault)
        self.model.second = second
        self.logons = []
        monkeypatch.setattr(
            custody,
            "pwd",
            SimpleNamespace(
                getpwuid=lambda uid: SimpleNamespace(pw_dir=str(self.account))
            ),
        )
        for key in os.environ.copy():
            if key.lower().startswith(("hmc_", "live_test_")):
                monkeypatch.delenv(key)
        monkeypatch.setenv("HOME", str(self.account))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(self.account / ".config"))
        content = (ROOT / ".env.example").read_text()
        authored = {
            "LIVE_TEST_SYSTEM_NAME": "sys-A",
            "LIVE_TEST_SCRATCH_VIOS_NAME": self.model.name,
            "LIVE_TEST_SCRATCH_PVID": PVID,
            "LIVE_TEST_SCRATCH_PV_NAME": PV,
            "LIVE_TEST_SCRATCH_VG_NAME": GROUP,
            **(
                {
                    "LIVE_TEST_SCRATCH_SECOND_PV_NAME": PV2,
                    "LIVE_TEST_SCRATCH_SECOND_PVID": PVID2,
                }
                if second
                else {}
            ),
            "HMC_HOST": "hmc.test",
            "HMC_USER": "tester",
            "HMC_PASSWORD": "dummy",  # pragma: allowlist secret - offline mock HMC
            "HMC_VERIFY_SSL": "true",
            "HMC_SSH_VERIFY_HOST_KEY": "false",
        }
        content = "\n".join(
            line
            for line in content.splitlines()
            if line.partition("=")[0] not in authored
            and not line.startswith("HMC_PORT=")
        )
        env = self.fs / ".env"
        env.write_text(
            content + "\n" + "\n".join(f"{k}={v}" for k, v in authored.items())
        )
        env.chmod(0o600)
        monkeypatch.setattr(live_config, "ENV_FILE", env)
        monkeypatch.setattr(evidence, "read_environment", lambda: None)
        monkeypatch.setattr(st42_history, "protect_history", lambda: None)

        @asynccontextmanager
        async def served():
            yield self.model

        self.visits = []

        async def no_schemas(_client):
            return {}

        async def baseline(_client, _state):
            self.visits.append(0)

        monkeypatch.setattr(runner, "served_client", served)
        monkeypatch.setattr(runner, "served_schemas", no_schemas)
        monkeypatch.setitem(runner.SUBTASKS, 0, baseline)

        original_entry = st42_lifecycle.ReleasedClient._at_transport

        def entry(client, request):
            if request.method == "PUT" and request.url.path.endswith("/VolumeGroup"):
                if fault == "refused-at-create":
                    raise ValueError("local create guard refused")
                if fault == "interrupted-at-create":
                    raise asyncio.CancelledError
            if request.method == "DELETE" and "VolumeGroup/" in request.url.path:
                if fault == "terminal-refusal":
                    raise ValueError("terminal native guard refused")
                if fault == "interrupted-before":
                    raise asyncio.CancelledError
            return original_entry(client, request)

        monkeypatch.setattr(st42_lifecycle.ReleasedClient, "_at_transport", entry)

        def transport(request):
            if request.url.path == "/rest/api/web/Logon" and request.method == "PUT":
                self.logons.append((request.url.host, request.url.port or 443))
            if fallback and (request.url.port or 443) == 443:
                raise httpx.ConnectError("primary port unavailable", request=request)
            if fault == "interrupted-initial" and request.method == "GET":
                row = self.row()
                assert row["phase"] == "reserved" and row["counts"] is None
                raise asyncio.CancelledError
            answer = self.model.transport(request)
            if (
                fault == "interrupted-after"
                and request.method == "DELETE"
                and "VolumeGroup/" in request.url.path
            ):
                raise asyncio.CancelledError
            if not fallback:
                return answer
            return httpx.Response(
                answer.status_code,
                content=answer.content.replace(
                    b"https://hmc.test:443", b"https://hmc.test:12443"
                ),
                headers={
                    k: v for k, v in answer.headers.items() if k != "content-length"
                },
            )

        def new_http(client, port):
            url = httpx.URL(client.config.base_url).copy_with(port=port)
            return httpx.AsyncClient(
                base_url=url, transport=httpx.MockTransport(transport)
            )

        monkeypatch.setattr(HMCClient, "_new_http_client", new_http)

    def run(self, path=None):
        return live_vg_lifecycle.main(["--results-file", str(path or self.result)])

    def recover(self):
        before = self.writes()
        status = recovery.main(["--results", str(self.result)])
        assert self.writes() == before
        return status

    def writes(self):
        return [method for method, _ in self.model.requests if method != "GET"]

    def slots(self):
        journal = self.account / ".hmcpctl-st42"
        return [
            journal / f"{custody._key(pvid)}.json" for pvid in (PVID, PVID2.lower())
        ]

    def row(self):
        document = json.loads(self.result.read_text())
        release = custody.release_from(
            live_config.decode_saved_config(document["config"])
        )
        return custody.lookup(release, document["artifacts"]["st42_attempt"])[1]


@pytest.mark.parametrize("fault", [None, "lost-delete"])
def test_complete_attempt_recovered_after_readback(
    monkeypatch, tmp_path, fault, capsys
):
    window = Window(monkeypatch, tmp_path, fault, fallback=True)
    if fault is None:

        async def failed_baseline(_client, state):
            window.visits.append(0)
            state.record(
                0, "hmc_list_adapters CNA (baseline)", "FAIL", "private fixture detail"
            )

        monkeypatch.setitem(runner.SUBTASKS, 0, failed_baseline)
    assert window.run() == 1
    assert window.visits == [0]
    assert window.writes() == ["PUT", "DELETE"]
    assert window.row()["connection"]["negotiated_port"] == 12443
    assert window.row()["disposition"] == "outstanding"
    assert window.logons == [("hmc.test", 443), ("hmc.test", 12443)]
    capsys.readouterr()
    assert window.recover() == 0
    report = capsys.readouterr().out
    assert "ST42 restored" in report
    assert ("Saved ST42 checks reported FAIL" in report) is (fault is not None)
    assert ("ST42 consented deletion" in report) is (fault is not None)
    assert ("Saved ST0 checks reported FAIL" in report) is (fault is None)
    assert "private fixture detail" not in report
    assert window.logons[-1] == ("hmc.test", 12443) and len(window.logons) == 3
    assert window.row()["disposition"] == "restored"
    assert window.recover() == 0
    st42_history.protect(window.result)


@pytest.mark.parametrize("fault", ["lost-create", "terminal-refusal"])
def test_fresh_destination_after_zero_delete_never_recreates(
    monkeypatch, tmp_path, fault
):
    window = Window(monkeypatch, tmp_path, fault)
    assert window.run() == 1
    assert window.writes() == ["PUT"]
    old = window.result.read_bytes()
    window.model.inside = False
    window.model.fault = None
    monkeypatch.setenv("HOME", str(tmp_path / "alternate-home"))
    assert window.recover() == 2
    assert window.row()["disposition"] == "outstanding"
    assert window.run(tmp_path.resolve() / "next.json") == 1
    assert window.writes() == ["PUT"]
    assert window.result.read_bytes() == old


@pytest.mark.parametrize("damage", ["disk", "group", "counts", "selection", "binding"])
def test_missing_or_disagreeing_evidence_cannot_clear_reservation(
    monkeypatch, tmp_path, damage
):
    window = Window(monkeypatch, tmp_path)
    assert window.run() == 0
    doc = json.loads(window.result.read_text())
    if damage == "disk":
        window.model.fault = "reused-disk"
    elif damage == "group":
        window.model.fault = "occupied-name"
    elif damage == "counts":
        row = next(r for r in doc["results"] if "native_storage_dispatches" in r)
        row["native_storage_dispatches"]["DELETE"] = None
    elif damage == "binding":
        doc["artifacts"]["st42_connection"]["negotiated_port"] = 12443
    else:
        doc["run"]["subtasks"] = [0]
    window.result.write_text(json.dumps(doc))
    assert window.recover() == 2
    assert window.row()["disposition"] == "outstanding"


@pytest.mark.parametrize(
    "when,count,disposition",
    [("before", None, "outstanding"), ("after", 1, "restored")],
)
def test_partial_run_keeps_method_specific_dispatch(
    monkeypatch, tmp_path, when, count, disposition
):
    window = Window(monkeypatch, tmp_path, f"interrupted-{when}")
    with pytest.raises(asyncio.CancelledError):
        window.run()
    row = window.row()
    assert row["phase"] == "delete-intent"
    assert row["counts"]["DELETE"] == count
    window.model.inside = False
    assert window.recover() == 2
    assert window.row()["disposition"] == disposition


@pytest.mark.parametrize("when", ["before", "after"])
def test_failed_terminal_checkpoint_keeps_interruption_and_partial_report(
    monkeypatch, tmp_path, when
):
    window = Window(monkeypatch, tmp_path, f"interrupted-{when}")
    real = st42_lifecycle.private_files.write

    def full_volume(path, row, *args, **kwargs):
        if isinstance(row, dict) and row.get("counts") is not None:
            raise OSError("journal volume full")
        return real(path, row, *args, **kwargs)

    monkeypatch.setattr(st42_lifecycle.private_files, "write", full_volume)
    with pytest.raises(asyncio.CancelledError) as raised:
        window.run()
    assert "ST42 terminal checkpoint was not recorded" in str(raised.value.__notes__)
    assert json.loads(window.result.read_text())["run"]["partial"] is True
    row = window.row()
    assert row["phase"] == "delete-intent" and row["counts"] is None
    assert row["disposition"] == "outstanding"


def test_failed_terminal_checkpoint_after_completion_reports_partial(
    monkeypatch, tmp_path
):
    window = Window(monkeypatch, tmp_path)
    real = st42_lifecycle.private_files.write

    def full_volume(path, row, *args, **kwargs):
        if isinstance(row, dict) and row.get("counts") is not None:
            raise OSError("journal volume full")
        return real(path, row, *args, **kwargs)

    monkeypatch.setattr(st42_lifecycle.private_files, "write", full_volume)
    with pytest.raises(OSError, match="journal volume full"):
        window.run()
    document = json.loads(window.result.read_text())
    assert document["run"]["partial"] is True
    assert document["results"][-1]["tool"] == "ST42 reservation or release refused"
    assert window.row()["disposition"] == "outstanding"
    assert window.recover() == 2


@pytest.mark.parametrize("persisted", [True, False])
def test_reservation_write_failure_keeps_the_report_partial(
    monkeypatch, tmp_path, persisted
):
    window = Window(monkeypatch, tmp_path)
    real = custody.private_files.write

    def failing_fsync(path, row, *args, **kwargs):
        if isinstance(row, dict) and row.get("phase") == "reserved":
            if persisted:
                real(path, row, *args, **kwargs)
            raise OSError("journal fsync failed")
        return real(path, row, *args, **kwargs)

    monkeypatch.setattr(custody.private_files, "write", failing_fsync)
    with pytest.raises(OSError, match="journal fsync failed"):
        window.run()
    document = json.loads(window.result.read_text())
    assert document["run"]["partial"] is True
    assert document["artifacts"]["st42_attempt"]
    assert document["results"][-1]["tool"] == "ST42 reservation or release refused"
    assert window.writes() == []
    if persisted:
        assert window.row()["disposition"] == "outstanding"
    assert window.recover() == 2


def test_reservation_refused_before_its_write_keeps_a_final_report(
    monkeypatch, tmp_path
):
    window = Window(monkeypatch, tmp_path, "lost-create")
    assert window.run() == 1
    before = window.writes()
    second = tmp_path.resolve() / "second.json"
    assert window.run(second) == 1
    document = json.loads(second.read_text())
    assert document["run"]["partial"] is False
    assert document["artifacts"]["st42_attempt"] is None
    assert document["results"][-1]["tool"] == "ST42 reservation or release refused"
    assert "outstanding" in document["results"][-1]["data"]
    assert window.writes() == before


@pytest.mark.parametrize("fault", [None, "reused-disk"])
def test_later_attempt_archives_receipt_and_original_still_recovers(
    monkeypatch, tmp_path, fault
):
    window = Window(monkeypatch, tmp_path, fault)
    window.run()
    assert window.recover() == 0
    first = window.row()
    assert first["disposition"] == ("pre-write" if fault else "restored")
    window.model.fault = None
    window.model.inside = False
    before = window.writes()
    second = tmp_path.resolve() / "second.json"
    assert window.run(second) == 0
    assert window.writes()[len(before) :] == ["PUT", "DELETE"]
    attempt = json.loads(second.read_text())["artifacts"]["st42_attempt"]
    assert attempt != first["attempt"]
    journal = window.account / ".hmcpctl-st42"
    assert any(first["attempt"] in entry.name for entry in journal.iterdir())
    assert window.recover() == 0
    assert window.row() == first


@pytest.mark.parametrize("damage", ["missing-result", "edited-disposition"])
def test_terminal_receipt_without_matching_result_refuses_next_attempt(
    monkeypatch, tmp_path, damage
):
    window = Window(monkeypatch, tmp_path)
    assert window.run() == 0
    assert window.recover() == 0
    if damage == "missing-result":
        window.result.unlink()
    else:
        slot = next(
            entry
            for entry in (window.account / ".hmcpctl-st42").iterdir()
            if entry.suffix == ".json"
        )
        row = json.loads(slot.read_text())
        slot.write_text(json.dumps(row | {"disposition": "pre-write"}))
    before = window.writes()
    assert window.run(tmp_path.resolve() / "second.json") == 1
    assert window.writes() == before


def test_journal_checks_effective_access_on_the_open_root(monkeypatch, tmp_path):
    root = tmp_path / "account-journal"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(custody, "directory", lambda: root)

    def check(descriptor, directory):
        if directory and os.path.samestat(os.fstat(descriptor), root.stat()):
            raise ValueError("fixture declined effective directory access")
        return False

    monkeypatch.setattr(custody, "access_checks", lambda: check)
    with (
        pytest.raises(ValueError, match="fixture declined effective directory access"),
        custody.locked(PVID),
    ):
        pytest.fail("unverified directory must not acquire a disk lock")
    assert not list(root.iterdir())


def test_publication_reserves_the_journal_and_its_directory_alias(
    monkeypatch, tmp_path
):
    window = Window(monkeypatch, tmp_path)
    journal = window.account / ".hmcpctl-st42"
    journal.mkdir(mode=0o700)
    aliases = tmp_path / "journal-alias"
    aliases.symlink_to(journal, target_is_directory=True)
    make_temporary = evidence.tempfile.mkstemp

    def only_ordinary_destination(*args, **kwargs):
        assert not kwargs["dir"].samefile(journal)
        return make_temporary(*args, **kwargs)

    monkeypatch.setattr(evidence.tempfile, "mkstemp", only_ordinary_destination)
    for directory in (journal, aliases):
        path = directory / "fixture.json"
        with pytest.raises(ValueError, match="disk reservation directory"):
            evidence.write_results(path, "{}")
        assert not path.exists()
    ordinary = tmp_path / "result.json"
    evidence.write_results(ordinary, "{}")
    assert json.loads(ordinary.read_bytes()) == {}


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


@pytest.mark.parametrize(
    "fault,phase", [("reused-disk", "reserved"), ("refused-at-create", "create-intent")]
)
def test_prewrite_terminal_zero_needs_original_complete_result(
    monkeypatch, tmp_path, fault, phase
):
    window = Window(monkeypatch, tmp_path, fault)
    assert window.run() == 1
    assert window.row()["phase"] == phase
    assert window.row()["counts"] == {"PUT": 0, "POST": 0, "DELETE": 0}
    original = window.result.read_bytes()
    changed = json.loads(original)
    changed["run"]["partial"] = True
    window.result.write_text(json.dumps(changed))
    assert window.recover() == 2
    assert window.row()["disposition"] == "outstanding"
    window.result.write_bytes(original)
    before = window.logons.copy()
    assert window.recover() == 0
    assert window.row()["disposition"] == "pre-write"
    assert window.logons == before


def test_missing_assertions_cannot_certify_zero_attempt(monkeypatch, tmp_path):
    window = Window(monkeypatch, tmp_path, "reused-disk")
    assert window.run() == 1
    doc = json.loads(window.result.read_bytes())
    doc["results"] = [
        r for r in doc["results"] if r["tool"] != "ST42 native lifecycle assertions"
    ]
    window.result.write_text(json.dumps(doc))
    assert window.recover() == 2
    assert window.row()["disposition"] == "outstanding"


def test_interrupted_create_intent_remains_outstanding(monkeypatch, tmp_path):
    window = Window(monkeypatch, tmp_path, "interrupted-at-create")
    with pytest.raises(asyncio.CancelledError):
        window.run()
    assert window.row()["counts"]["PUT"] is None
    assert window.recover() == 2
    assert window.row()["disposition"] == "outstanding" and not window.writes()


def _recover_fixture_in_new_process(result):
    # Only the two hardware transports and the account database are test boundaries.
    with pytest.MonkeyPatch.context() as patch:
        model = Inventory(None)

        def new_http(client, port):
            return httpx.AsyncClient(
                base_url=httpx.URL(client.config.base_url).copy_with(port=port),
                transport=httpx.MockTransport(model.transport),
            )

        patch.setattr(HMCClient, "_new_http_client", new_http)
        patch.setattr(
            custody,
            "pwd",
            SimpleNamespace(
                getpwuid=lambda uid: SimpleNamespace(
                    pw_dir=str(result.parent / "account")
                )
            ),
        )
        patch.setattr(live_config, "ENV_FILE", result.parent / ".env")

        @asynccontextmanager
        async def served():
            yield model

        patch.setattr(runner, "served_client", served)
        status = recovery.main(["--results", str(result)])
        assert all(method == "GET" for method, _ in model.requests)
        return status


def test_fresh_standalone_program_reloads_trust_and_checks_both_inventories(
    monkeypatch, tmp_path
):
    window = Window(monkeypatch, tmp_path)
    with live_config.ENV_FILE.open("a") as config:
        config.write("\nHMC_CERT_FINGERPRINT=" + ":".join(["AB"] * 32) + "\n")
    assert window.run() == 0
    invocation = "from pathlib import Path; from test_live_st42_reservation import _recover_fixture_in_new_process as recover; import sys; raise SystemExit(recover(Path(sys.argv[1])))"
    env = {
        "HOME": str(window.account),
        "XDG_CONFIG_HOME": str(window.account / ".config"),
        "PYTHONPATH": os.pathsep.join((str(ROOT / "tests"), str(ROOT / "scripts"))),
    }
    reply = subprocess.run(
        [sys.executable, "-c", invocation, str(window.result)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert reply.returncode == 0, reply.stderr
    assert "ST42 restored" in reply.stdout
    assert window.row()["disposition"] == "restored"


@pytest.mark.asyncio
async def test_actual_default_producers_include_nested_stages_and_disabled_st42(
    monkeypatch, tmp_path
):
    from live_connection import offline_hmc_config

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HMC_AUTHORIZE_POWER_OPERATIONS", raising=False)
    tasks = runner._selected_tasks(None, None)

    async def unrelated(_client, _state):
        pass

    async def unavailable(_state, _client, _tool, **_kwargs):
        return "FAIL", "offline inventory unavailable"

    for subtask in tasks:
        if subtask not in (24, 25, 42):
            monkeypatch.setitem(runner.SUBTASKS, subtask, unrelated)
    monkeypatch.setattr(runner.RunState, "call", unavailable)
    path = tmp_path / "test-results-round2.json"
    await runner.main(
        results_path=str(path),
        config=live_config.LiveTestConfig(),
        hmc_config=offline_hmc_config(),
    )
    doc = st42_history.read_result(path)
    assert doc["run"]["subtasks"] == tasks
    assert {29, 35, 42} <= {row["subtask"] for row in doc["results"]}
    assert st42_history.kind(path, doc) == "legacy-skip"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "parent,child", [(23, 26), (23, 27), (23, 28), (24, 36), (39, 47)]
)
async def test_default_run_child_rows_keep_history_classifiable(
    monkeypatch, tmp_path, parent, child
):
    from live_connection import offline_hmc_config

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HMC_AUTHORIZE_POWER_OPERATIONS", raising=False)
    tasks = runner._selected_tasks(None, None)

    async def unrelated(_client, _state):
        pass

    async def child_row(_client, state):
        state.record(child, "child producer row", "PASS", "fixture")

    async def unavailable(_state, _client, _tool, **_kwargs):
        return "FAIL", "offline inventory unavailable"

    for subtask in tasks:
        if subtask != 42:
            monkeypatch.setitem(runner.SUBTASKS, subtask, unrelated)
    monkeypatch.setitem(runner.SUBTASKS, parent, child_row)
    monkeypatch.setattr(runner.RunState, "call", unavailable)
    path = tmp_path / "test-results-round2.json"
    await runner.main(
        results_path=str(path),
        config=live_config.LiveTestConfig(),
        hmc_config=offline_hmc_config(),
    )
    doc = st42_history.read_result(path)
    assert st42_history.kind(path, doc) == "legacy-skip"
    st42_history.protect(path)


def _recorded_subtasks(module):
    """Return the subtask numbers ``module`` passes to record/record_verified/skip.

    Only a first positional argument that is an integer literal or the name of a
    module-level integer is seen. A computed number (arithmetic, a local variable,
    an attribute, a call) or a number passed by keyword (``subtask=...``) is
    skipped, so a row recorded that way escapes the admission guard.
    """
    import ast
    import inspect

    numbers = set()
    for node in ast.walk(ast.parse(inspect.getsource(module))):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("record", "record_verified", "skip")
            and node.args
        ):
            continue
        first = node.args[0]
        if isinstance(first, ast.Constant) and type(first.value) is int:
            numbers.add(first.value)
        elif isinstance(first, ast.Name) and type(vars(module).get(first.id)) is int:
            numbers.add(vars(module)[first.id])
    return numbers


def test_every_dispatcher_child_row_is_admitted_by_history():
    import inspect

    owners = {}
    for number, dispatcher in runner.SUBTASKS.items():
        owners.setdefault(inspect.getmodule(dispatcher), set()).update(
            {number, *st42_history.CHILD_ROWS.get(number, ())}
        )
    for module, admitted in owners.items():
        assert _recorded_subtasks(module) <= admitted, module.__name__


@pytest.mark.parametrize(
    ("task", "written"), [(25, {25, 29, 30, 34, 35}), (72, {72, 41}), (73, {73, 41})]
)
def test_history_admits_only_the_rows_a_shared_function_writes(tmp_path, task, written):
    def rows(number):
        return [{"subtask": number, "tool": "x", "status": "PASS"}]

    admitted = {n for n in range(80) if st42_history._identified_rows(rows(n), [task])}
    assert admitted == written
    # The report still settles nothing: no run dispatches this task with ST42 alone.
    for number in written:
        document = {
            "run": {
                "subtasks": [task, 42],
                "partial": False,
                "tested_commit": "a" * 40,
            },
            "hmc": {"host": "h", "user": "u", "port": 443, "verify_ssl": True},
            "config": {},
            "artifacts": {},
            "results": rows(number),
        }
        with pytest.raises(ValueError, match="lacks proven"):
            st42_history.kind(tmp_path / "results.json", document)


def test_registered_worktree_with_inaccessible_history_identifies_result(
    monkeypatch, tmp_path
):
    if os.geteuid() == 0:
        pytest.skip("interception of actual EACCES requires a non-root account")
    worktree = tmp_path / "registered"
    worktree.mkdir(mode=0o700)
    monkeypatch.setattr(
        evidence,
        "_git",
        lambda *_: SimpleNamespace(returncode=0, stdout=f"worktree {worktree}\0"),
    )
    monkeypatch.chdir(tmp_path)
    worktree.chmod(0)
    try:
        with pytest.raises(ValueError, match=str(worktree)):
            st42_history.protect_history()
    finally:
        worktree.chmod(0o700)


def test_independent_native_neighbor_must_match_even_when_cli_is_unchanged(
    monkeypatch, tmp_path
):
    from test_live_st42_storage import group_xml

    window = Window(monkeypatch, tmp_path)
    assert window.run() == 0
    group = window.model.group

    def changed(*args, root=False, **kwargs):
        if root:
            return group_xml("rootvg", "hdisk0", window.model.root, "e" * 46, "c" * 42)
        return group(*args, root=root, **kwargs)

    monkeypatch.setattr(window.model, "group", changed)
    assert window.recover() == 2
    assert window.row()["disposition"] == "outstanding"


def test_competing_process_claims_preserve_the_winners_pair(tmp_path):
    result = tmp_path / "run.json"
    script = """
import sys
from pathlib import Path
from live_test import evidence, st42_output
path = Path(sys.argv[1])
print("ready", flush=True)
sys.stdin.readline()
try:
    print(st42_output.claim([(path, {}), (evidence.observations_path(path), [])]))
except (FileExistsError, ValueError):
    print("refused")
"""
    env = os.environ | {"PYTHONPATH": str(ROOT / "scripts")}

    def start():
        return subprocess.Popen(
            [sys.executable, "-c", script, str(result)],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )

    with start() as left, start() as right:
        assert (
            left.stdout.readline().strip() == right.stdout.readline().strip() == "ready"
        )
        for child in (left, right):
            child.stdin.write("claim\n")
            child.stdin.flush()
        outcomes = [child.communicate(timeout=15)[0].strip() for child in (left, right)]
        assert left.returncode == right.returncode == 0
    owner = st42_output._receipt(result)
    assert sorted(outcomes) == sorted([owner["owner"], "refused"])
    assert owner == st42_output._receipt(evidence.observations_path(result))
    assert json.loads(result.read_bytes()) == {}


@pytest.mark.parametrize("leaf", ["run.json", "unclaimed.json"])
def test_separate_process_publishers_preserve_a_claimed_output(tmp_path, leaf):
    directory = tmp_path.resolve()
    result = directory / "run.json"
    owner = st42_output.claim([(result, {}), (evidence.observations_path(result), [])])
    original = result.read_bytes()
    script = """
import sys
from pathlib import Path
from live_test import evidence
from live_test.arms import partition_profile_contract
path = Path(sys.argv[2])
try:
    if sys.argv[1] == "results":
        evidence.write_results(path, "{}")
    else:
        partition_profile_contract.save(path, {"profile": 1})
    print("published")
except ValueError as error:
    print("refused" if "owned output" in str(error) else repr(error))
"""
    env = os.environ | {"PYTHONPATH": str(ROOT / "scripts")}
    outcomes = [
        subprocess.run(
            [sys.executable, "-c", script, writer, str(directory / leaf)],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        ).stdout.strip()
        for writer in ("results", "profile")
    ]
    claimed = leaf == "run.json"
    assert outcomes == ["refused" if claimed else "published"] * 2
    assert result.read_bytes() == original
    assert st42_output._receipt(result)["owner"] == owner


def test_checked_recovery_source_reaches_pre_logon_boundary(monkeypatch, tmp_path):
    from live_test import st42_connection

    window = Window(monkeypatch, tmp_path)
    assert window.run() == 0
    pin = st42_connection.pin_for_recovery

    def drift(config, witness):
        admitted = pin(config, witness)
        config.ssh_verify_host_key = not config.ssh_verify_host_key
        return admitted

    monkeypatch.setattr(st42_connection, "pin_for_recovery", drift)
    before = window.logons.copy()
    assert window.recover() == 2
    assert before == window.logons
    assert window.row()["disposition"] == "outstanding"


@pytest.mark.parametrize("partial", [False, True])
def test_absent_and_incomplete_release_through_preflight_and_runner(
    monkeypatch, tmp_path, partial, capsys
):
    import live_test_preflight as preflight

    window = Window(monkeypatch, tmp_path)
    env = live_config.ENV_FILE
    lines = env.read_text().splitlines()
    env.write_text(
        "\n".join(
            line.split("=")[0] + "="
            if line.partition("=")[0]
            in {
                "LIVE_TEST_SCRATCH_VG_NAME",
                "LIVE_TEST_SCRATCH_VIOS_NAME",
                "LIVE_TEST_SCRATCH_PV_NAME",
                "LIVE_TEST_SCRATCH_PVID",
            }
            and not (partial and line.startswith("LIVE_TEST_SCRATCH_PVID="))
            else line
            for line in lines
        )
    )
    config, error = preflight._check_configuration("vg-lifecycle")
    assert bool(error) is partial
    if not partial:
        assert preflight._vg_lifecycle_verdict(config).reason == custody.NO_RELEASE
    if not partial:

        async def failed_baseline(_client, state):
            state.record(
                0, "hmc_list_adapters CNA (baseline)", "FAIL", "private fixture detail"
            )

        monkeypatch.setitem(runner.SUBTASKS, 0, failed_baseline)
    assert window.run() == 1
    if not partial:
        capsys.readouterr()
        assert window.recover() == 0
        assert "Saved ST0 checks reported FAIL" in capsys.readouterr().out
    assert not window.logons and not window.writes()


def test_named_skip_requires_independent_disabled_output_receipt(monkeypatch, tmp_path):
    window = Window(monkeypatch, tmp_path, "reused-disk")
    assert window.run() == 1
    document = json.loads(window.result.read_text())
    for key in (
        "scratch_pvid",
        "scratch_vg_name",
        "scratch_vios_name",
        "scratch_pv_name",
    ):
        document["config"][key] = ""
    document["artifacts"].update(st42_connection={}, st42_attempt=None)
    producer = runner.RunState()
    producer.skip(42, "ST42 release disabled", custody.NO_RELEASE)
    document["results"] = producer.results
    window.result.write_text(json.dumps(document))
    assert window.recover() == 2


def test_preflight_identifies_each_requested_mutation_and_refusal(
    monkeypatch, tmp_path
):
    import live_test_preflight as preflight

    Window(monkeypatch, tmp_path)
    config, error = preflight._check_configuration("vg-lifecycle")
    assert not error
    summary = " ".join(preflight._vg_lifecycle_verdict(config).mutates)
    for action in (
        "last-disk reduce",
        "already-member extend",
        "unconsented delete",
        "one consented delete",
    ):
        assert action in summary


def test_named_preflight_and_runner_check_ssh_trust_before_baseline(
    monkeypatch, tmp_path
):
    import live_test_preflight as preflight

    window = Window(monkeypatch, tmp_path)
    ssh = window.account / ".ssh"
    ssh.mkdir(mode=0o700)
    (ssh / "config").write_text("Host *\n    ProxyCommand rejected\n")
    assert preflight.main(["--group", "vg-lifecycle", "--skip-hardware"]) == 1
    assert window.run() == 1
    assert not window.visits and not window.logons and not window.result.exists()


def test_delayed_named_create_blocks_fresh_legacy_runner(monkeypatch, tmp_path):
    from live_connection import offline_hmc_config
    from test_live_volume_group import FakeVIOS, mutations

    window = Window(monkeypatch, tmp_path, "lost-create")
    assert window.run() == 1
    assert window.writes() == ["PUT"]
    original = window.result.read_bytes()
    legacy = FakeVIOS()

    async def seed_target(_client, state):
        state.artifacts.vios_uuid = "vios-A"
        state.artifacts.vios_partition_id = 1

    monkeypatch.setitem(runner.SUBTASKS, 0, seed_target)
    monkeypatch.setattr(runner.RunState, "call", legacy.call)
    output = window.fs / "fresh-legacy.json"
    result = asyncio.run(
        runner.main(
            group="vg-if-match",
            results_path=str(output),
            config=live_config.LiveTestConfig(
                system_name="sys-A", scratch_pv_name=PV, scratch_vg_name=GROUP
            ),
            hmc_config=offline_hmc_config(),
        )
    )
    assert result == 1
    assert any(
        "outstanding" in str(row["data"])
        for row in json.loads(output.read_bytes())["results"]
    )
    assert not mutations(legacy)
    assert window.writes() == ["PUT"] and window.result.read_bytes() == original
    document = st42_history.read_result(output)
    assert st42_history.kind(output, document) == "legacy-skip"
    st42_history.protect(output)
    refusal = document["results"][-1]
    created = dict(refusal, tool="hmc_create_volume_group", status="PASS")
    document["results"][-1:] = [created, refusal]
    with pytest.raises(ValueError, match="pre-write"):
        st42_history.kind(output, document)


def test_fresh_conventional_alias_checked_on_actual_volume(tmp_path):
    probe = tmp_path / "case"
    probe.touch()
    same_case = (tmp_path / "CASE").exists()
    result = tmp_path / "TEST-RESULTS-STORAGE.JSON"
    side = evidence.observations_path(str(result))
    if same_case:
        with pytest.raises(ValueError, match="different arm"):
            st42_output.claim([(result, {}), (side, [])])
        assert not result.exists() and not side.exists()
    else:
        assert st42_output.claim([(result, {}), (side, [])])


def test_unowned_atomic_publication_preserves_symlink_target(tmp_path):
    target = tmp_path / "unrelated"
    target.write_text("original")
    destination = tmp_path / "receipt"
    destination.symlink_to(target)
    evidence.write_results(destination, "replacement")
    assert not destination.is_symlink()
    assert destination.read_text() == "replacement"
    assert target.read_text() == "original"


def _config(**values):
    base = {
        "system_name": "sys-A",
        "scratch_vios_name": "vios-A",
        "scratch_pv_name": PV,
        "scratch_pvid": PVID,
        "scratch_vg_name": GROUP,
    }
    return live_config.LiveTestConfig(**(base | values))


@pytest.mark.parametrize(
    "values,error",
    [
        ({}, None),
        ({"scratch_second_pv_name": PV2, "scratch_second_pvid": PVID2}, None),
        ({"scratch_second_pv_name": PV2}, "released hdisk and PVID"),
        ({"scratch_second_pvid": PVID2}, "released hdisk and PVID"),
        (
            {"scratch_second_pv_name": PV2, "scratch_second_pvid": "0" * 16},
            "released hdisk and PVID",
        ),
        (
            {"scratch_second_pv_name": "disk;x", "scratch_second_pvid": PVID2},
            "released hdisk and PVID",
        ),
        (
            {"scratch_second_pv_name": PV, "scratch_second_pvid": PVID2},
            "repeats the first",
        ),
        (
            {"scratch_second_pv_name": PV2, "scratch_second_pvid": PVID.upper()},
            "repeats the first",
        ),
    ],
)
def test_second_disk_settings(values, error):
    config = _config(**values)
    if error is None:
        release, second = custody.release_pair(config)
        assert (second is None) is (not values)
        assert custody.pvids(release, second) == [PVID] + ([PVID2] if values else [])
    else:
        with pytest.raises(ValueError, match=error):
            custody.release_pair(config)


def test_second_disk_without_primary_release_is_refused():
    config = live_config.LiveTestConfig(
        system_name="sys-A", scratch_second_pv_name=PV2, scratch_second_pvid=PVID2
    )
    assert not custody.release_absent(config)
    with pytest.raises(ValueError):
        custody.release_pair(config)


def test_dispatch_evidence_admits_two_membership_posts_only():
    def rows(posts):
        return [
            {
                "subtask": 42,
                "tool": "ST42 native storage dispatches",
                "status": "PASS",
                "native_storage_dispatches": {"PUT": 1, "POST": posts, "DELETE": 1},
            },
            {
                "subtask": 42,
                "tool": "ST42 native lifecycle assertions",
                "status": "PASS",
            },
        ]

    assert custody.terminal_dispatch(rows(2))[0]["POST"] == 2
    with pytest.raises(ValueError, match="incomplete"):
        custody.terminal_dispatch(rows(3))
    row = {
        "phase": "delete-intent",
        "completed": True,
        "counts": {"PUT": 1, "POST": 0, "DELETE": 1},
        "group": {"uuid": "11111111-0000-4000-8000-000000000001", "disk": PV},
        "release": {"disk": PV, "group": GROUP},
        "second": {"disk": PV2, "pvid": PVID2},
    }
    row["group"]["name"] = GROUP
    with pytest.raises(ValueError, match="unresolved"):
        custody.storage_submitted(row)
    assert custody.storage_submitted(row | {"counts": row["counts"] | {"POST": 2}})
    extended = row["group"] | {"second": [PV2, ["d", "v"]]}
    with pytest.raises(ValueError, match="unresolved"):
        custody.storage_submitted(
            row | {"counts": row["counts"] | {"POST": 2}, "group": extended}
        )


def test_two_disk_attempt_reserves_both_slots_and_recovers_both(
    monkeypatch, tmp_path, capsys
):
    window = Window(monkeypatch, tmp_path, second=True)
    assert window.run() == 0
    assert window.writes() == ["PUT", "POST", "POST", "DELETE"]
    primary, mirror = window.slots()
    assert json.loads(primary.read_text()) == json.loads(mirror.read_text())
    assert window.row()["second"] == {"disk": PV2, "pvid": PVID2}
    assert window.row()["counts"] == {"PUT": 1, "POST": 2, "DELETE": 1}
    capsys.readouterr()
    assert window.recover() == 0
    assert "ST42 restored" in capsys.readouterr().out
    assert [
        json.loads(slot.read_text())["disposition"] for slot in (primary, mirror)
    ] == [
        "restored",
        "restored",
    ]
    before = window.writes()
    later = tmp_path.resolve() / "later.json"
    assert window.run(later) == 0
    assert window.writes()[len(before) :] == ["PUT", "POST", "POST", "DELETE"]
    journal = window.account / ".hmcpctl-st42"
    attempt = json.loads(window.result.read_text())["artifacts"]["st42_attempt"]
    archived = {entry.name for entry in journal.iterdir() if attempt in entry.name}
    assert archived == {
        f"{custody._key(pvid)}-{attempt}.json" for pvid in (PVID, PVID2.lower())
    }
    assert window.recover() == 0


def test_terminal_mirror_satisfies_the_legacy_guard_on_the_second_disk(
    monkeypatch, tmp_path
):
    window = Window(monkeypatch, tmp_path, second=True)
    assert window.run() == 0
    with (
        custody.locked(PVID2) as journal,
        pytest.raises(ValueError, match="requires recovery"),
    ):
        custody.prior_terminal(custody.slot(PVID2, journal), journal)
    assert window.recover() == 0
    with custody.locked(PVID2) as journal:
        old = custody.prior_terminal(custody.slot(PVID2, journal), journal)
    assert old == window.row()


def test_started_runs_before_either_slot_is_written_in_two_disk_mode(
    monkeypatch, tmp_path
):
    Window(monkeypatch, tmp_path, second=True)
    release, second = custody.release_pair(
        _config(scratch_second_pv_name=PV2, scratch_second_pvid=PVID2)
    )
    assert second is not None
    seen = []
    with custody.locked(*custody.pvids(release, second)) as journal:

        def started(row):
            seen.append([slot.exists() for slot in custody.slots(row, journal)])

        row = custody.reserve(
            release,
            tmp_path / "result.json",
            {"connection": "binding-A"},
            "owner-A",
            journal,
            second,
            started=started,
        )
        assert [slot.exists() for slot in custody.slots(row, journal)] == [True, True]
    assert seen == [[False, False]]


@pytest.mark.parametrize("fault", ["lost-extend", "rejected-reduce"])
def test_failure_between_steps_preserves_both_reservations(
    monkeypatch, tmp_path, fault
):
    window = Window(monkeypatch, tmp_path, fault, second=True)
    assert window.run() == 1
    assert "DELETE" not in window.writes()
    assert window.recover() == 2
    primary, mirror = window.slots()
    for slot in (primary, mirror):
        assert json.loads(slot.read_text())["disposition"] == "outstanding"
    before = window.writes()
    window.model.fault = None
    assert window.run(tmp_path.resolve() / "next.json") == 1
    assert window.writes() == before


def test_recovery_completes_a_mirror_one_write_behind(monkeypatch, tmp_path):
    window = Window(monkeypatch, tmp_path, second=True)
    assert window.run() == 0
    primary, mirror = window.slots()
    real = custody.private_files.write

    def lost_mirror(path, row, *args, **kwargs):
        if Path(path) == mirror:
            raise OSError("crash before the mirror write")
        return real(path, row, *args, **kwargs)

    monkeypatch.setattr(custody.private_files, "write", lost_mirror)
    assert window.recover() == 2
    assert json.loads(primary.read_text())["disposition"] == "restored"
    assert json.loads(mirror.read_text())["disposition"] == "outstanding"
    monkeypatch.setattr(custody.private_files, "write", real)
    assert window.recover() == 0
    assert json.loads(mirror.read_text()) == json.loads(primary.read_text())


def test_mirror_holding_another_attempt_preserves_both(monkeypatch, tmp_path):
    window = Window(monkeypatch, tmp_path, second=True)
    assert window.run() == 0
    primary, mirror = window.slots()
    foreign = json.loads(mirror.read_text()) | {
        "attempt": "00000000-0000-4000-8000-000000000000"
    }
    mirror.write_text(json.dumps(foreign))
    assert window.recover() == 2
    assert json.loads(primary.read_text())["disposition"] == "outstanding"
    assert json.loads(mirror.read_text()) == foreign


def test_preflight_names_both_disks_and_membership_writes(monkeypatch, tmp_path):
    import live_test_preflight as preflight

    Window(monkeypatch, tmp_path, second=True)
    config, error = preflight._check_configuration("vg-lifecycle")
    assert not error
    verdict = preflight._vg_lifecycle_verdict(config)
    summary = " ".join(verdict.mutates)
    assert verdict.runnable
    assert f"released disks {PV} and {PV2}" in summary
    assert f"extend {GROUP} with {PV2}, then reduce {PV2}" in summary
    assert "skipped" not in summary


def test_result_must_name_the_reserved_second_disk(monkeypatch, tmp_path, capsys):
    window = Window(monkeypatch, tmp_path, second=True)
    assert window.run() == 0
    document = json.loads(window.result.read_text())
    document["config"].update(scratch_second_pv_name="", scratch_second_pvid="")
    window.result.write_text(json.dumps(document))
    capsys.readouterr()
    assert window.recover() == 2
    assert "result and private reservation disagree" in capsys.readouterr().err
    assert json.loads(window.slots()[0].read_text())["disposition"] == "outstanding"


@pytest.mark.parametrize("held", [PVID, PVID2])
def test_two_disk_attempt_refuses_while_either_disk_is_locked(
    monkeypatch, tmp_path, held
):
    window = Window(monkeypatch, tmp_path, second=True)
    with custody.locked(held):
        assert window.run() == 1
    assert not window.writes()
    rows = json.loads(window.result.read_text())["results"]
    assert any("held by another operation" in str(row.get("data")) for row in rows)


def test_one_disk_run_on_the_second_disk_refuses_while_the_pair_is_held(
    monkeypatch, tmp_path
):
    window = Window(monkeypatch, tmp_path, "lost-extend", second=True)
    assert window.run() == 1
    before = window.writes()
    env = live_config.ENV_FILE
    lines = [
        line
        for line in env.read_text().splitlines()
        if not line.startswith(("LIVE_TEST_SCRATCH_PV", "LIVE_TEST_SCRATCH_SECOND"))
    ]
    env.write_text(
        "\n".join(
            [
                *lines,
                f"LIVE_TEST_SCRATCH_PV_NAME={PV2}",
                f"LIVE_TEST_SCRATCH_PVID={PVID2}",
            ]
        )
    )
    later = tmp_path.resolve() / "one-disk-on-b.json"
    assert window.run(later) == 1
    assert window.writes() == before
    rows = json.loads(later.read_text())["results"]
    assert any("requires recovery" in str(row.get("data")) for row in rows)


def test_recovery_finds_the_saved_group_in_any_letter_case(monkeypatch, tmp_path):
    window = Window(monkeypatch, tmp_path)
    window.model.root = "abcdef01-0000-4000-8000-000000000001"
    assert window.run() == 0
    listed = window.model.root.upper()
    document = json.loads(window.result.read_text())
    document["artifacts"]["st42_checkpoint"]["group"]["uuid"] = listed
    window.result.write_text(json.dumps(document))
    slot = window.slots()[0]
    row = json.loads(slot.read_text())
    row["group"]["uuid"] = listed
    slot.write_text(json.dumps(row))
    assert window.recover() == 2
    assert window.row()["disposition"] == "outstanding"
