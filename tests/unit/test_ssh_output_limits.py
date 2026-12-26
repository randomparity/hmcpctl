"""Opt-in aggregate SSH output bounds, including real local flow control."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import asyncssh
import pytest
from conftest import make_config
from ssh_streams import bounded_connection

from hmcpctl.ssh.transport import HMCCLIError, run_hmc_command


@pytest.mark.asyncio
@pytest.mark.parametrize("include_stderr", [False, True])
@pytest.mark.parametrize(
    ("stdout", "stderr", "limit", "overflow"),
    [
        (b"abc", b"", 3, False),
        (b"", b"abc", 3, False),
        (b"abc", b"def", 6, False),
        (b"abc", b"def", 5, True),
        (b"abcd", b"", 3, True),
        (b"", b"abcd", 3, True),
        (b"abcd", b"efgh", 3, True),
        ("éé".encode(), b"", 4, False),
        ("éé".encode(), b"", 3, True),
        (b"a" * 65536, b"x", 65536, True),
    ],
    ids=[
        "stdout-exact",
        "stderr-exact",
        "combined-exact",
        "combined-over",
        "stdout-over",
        "stderr-over",
        "both-over",
        "utf8-exact",
        "utf8-over",
        "chunked-over",
    ],
)
async def test_limit_stdout_stderr_combined(
    monkeypatch, stdout, stderr, limit, overflow, include_stderr
):
    conn, process = bounded_connection(monkeypatch, stdout, stderr)
    if overflow:
        with pytest.raises(HMCCLIError, match="completion.*unknown") as caught:
            await run_hmc_command(
                make_config(),
                "lshmc -V",
                max_output_bytes=limit,
                include_stderr=include_stderr,
            )
        assert not isinstance(caught.value.__cause__, asyncssh.ProcessError)
        conn.abort.assert_called_once()
        process.close.assert_called_once()
    else:
        result = await run_hmc_command(
            make_config(),
            "lshmc -V",
            max_output_bytes=limit,
            include_stderr=include_stderr,
        )
        expected = stdout.decode()
        if include_stderr and stderr:
            expected += ("\n" if expected else "") + "[stderr]\n" + stderr.decode()
        assert result == expected
        conn.abort.assert_not_called()
    conn.create_process.assert_awaited_once_with(
        "lshmc -V", encoding=None, window=4096, max_pktsize=4096
    )
    assert process.stdout.sizes and process.stderr.sizes
    assert all(task.done() for task in process.stdout.tasks + process.stderr.tasks)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["success", "exit", "signal", "missing", "utf8", "overflow"]
)
async def test_bounded_exit_metadata(monkeypatch, case):
    metadata = {}
    if case in {"exit", "overflow"}:
        metadata = {"exit_status": 3, "returncode": 3}
    elif case == "signal":
        metadata = {
            "exit_status": -1,
            "exit_signal": ("TERM", False, "", ""),
            "returncode": -15,
        }
    elif case == "missing":
        metadata = {"exit_status": None, "returncode": None}
    stdout = b"\xff" if case == "utf8" else b"out"
    stderr = b"x" * 33 if case == "overflow" else b"err"
    _, process = bounded_connection(monkeypatch, stdout, stderr, **metadata)
    if case == "success":
        assert (
            await run_hmc_command(make_config(), "lshmc -V", max_output_bytes=32)
            == "out"
        )
        process.wait_closed.assert_awaited_once()
        return
    with pytest.raises(HMCCLIError) as caught:
        await run_hmc_command(make_config(), "lshmc -V", max_output_bytes=32)
    cause = caught.value.__cause__
    if case in {"exit", "signal"}:
        assert isinstance(cause, asyncssh.ProcessError)
        assert cause.exit_status == process.exit_status
        assert cause.exit_signal == process.exit_signal
        assert cause.returncode == process.returncode
        assert cause.stdout == "out" and cause.stderr == "err"
    else:
        assert "completion" in str(caught.value) and "unknown" in str(caught.value)
        assert not isinstance(cause, asyncssh.ProcessError)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("phase", "stop"),
    [
        (phase, stop)
        for phase in ["create", "stdout", "stderr", "exit"]
        for stop in ["cancel", "timeout", "reader-error"]
        if stop != "reader-error" or phase in {"stdout", "stderr"}
    ],
)
async def test_bounded_cleanup(monkeypatch, phase, stop):
    conn, process = bounded_connection(monkeypatch)
    entered = asyncio.Event()
    finished = asyncio.Event()

    async def blocked(*args, **kwargs):
        entered.set()
        try:
            if stop == "reader-error":
                raise OSError("read failed")
            await asyncio.Future()
        finally:
            finished.set()

    if phase == "create":
        conn.create_process.side_effect = blocked
    elif phase == "exit":
        process.wait_closed.side_effect = blocked
    else:
        getattr(process, phase).read = blocked
    config = make_config(ssh_timeout=0.05 if stop == "timeout" else 5)
    task = asyncio.create_task(run_hmc_command(config, "lshmc -V", max_output_bytes=32))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if stop == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(HMCCLIError):
                await asyncio.wait_for(task, 2)
        assert finished.is_set()
        conn.abort.assert_called_once()
        if phase != "create":
            process.close.assert_called_once()
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, -1, True, 1.5, "10"])
async def test_invalid_limit_precedes_io(monkeypatch, limit):
    connect = MagicMock()
    monkeypatch.setattr(asyncssh, "connect", connect)
    with pytest.raises(ValueError, match="max_output_bytes"):
        await run_hmc_command(make_config(), "lshmc -V", max_output_bytes=limit)
    connect.assert_not_called()


@pytest.mark.asyncio
async def test_omitted_limit_compatibility(monkeypatch):
    conn, _ = bounded_connection(monkeypatch)
    conn.run.side_effect = None
    conn.run.return_value = SimpleNamespace(
        exit_status=0, stdout="old\n", stderr="detail"
    )
    for kwargs in [{}, {"max_output_bytes": None}]:
        assert (
            await run_hmc_command(
                make_config(), "lshmc -V", include_stderr=True, **kwargs
            )
            == "old\n[stderr]\ndetail"
        )
    conn.create_process.assert_not_awaited()
    assert conn.run.await_count == 2
    conn.run.assert_awaited_with("lshmc -V", check=True, timeout=300.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["success", "overflow", "delayed-exit"])
async def test_loopback_bounded_streams(monkeypatch, case):
    peers = []
    started = asyncio.Event()
    release = asyncio.Event()
    overflow = case == "overflow"

    class Server(asyncssh.SSHServer):
        def connection_made(self, conn):
            peers.append(conn)

        def begin_auth(self, username):
            return False

    async def serve(process):
        process.stdout.write(b"a" * 17000)
        process.stderr.write(b"b" * (70000 if overflow else 9000))
        started.set()
        if case == "delayed-exit":
            process.stdout.write_eof()
            await release.wait()
        process.exit(0)

    key = asyncssh.generate_private_key("ssh-ed25519")
    async with asyncssh.create_server(
        Server,
        "127.0.0.1",
        0,
        server_host_keys=[key],
        process_factory=serve,
        encoding=None,
    ) as listener:
        connect = asyncssh.connect
        monkeypatch.setattr(
            asyncssh,
            "connect",
            lambda **kw: connect(port=listener.get_port(), config=None, **kw),
        )
        config = make_config(host="127.0.0.1", ssh_verify_host_key=False, ssh_timeout=5)
        task = asyncio.create_task(
            run_hmc_command(
                config, "fixed-read", max_output_bytes=26000, include_stderr=True
            )
        )
        try:
            await asyncio.wait_for(started.wait(), 2)
            if case == "delayed-exit":
                assert not task.done()
                release.set()
            if overflow:
                with pytest.raises(HMCCLIError, match="completion.*unknown"):
                    await task
            else:
                assert await task == ("a" * 17000 + "\n[stderr]\n" + "b" * 9000)
        finally:
            release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            for peer in peers:
                peer.abort()
            await asyncio.gather(*(peer.wait_closed() for peer in peers))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stdout_size", "stderr_size", "exit_status", "expected"),
    [
        (21, 21, 0, "stdout"),
        (512 * 1024, 512 * 1024, 0, "stdout"),
        (1024 * 1024 + 1, 0, 0, "overflow"),
        (0, 1024 * 1024 + 1, 1, "overflow"),
        (512 * 1024, 512 * 1024 + 1, 0, "overflow"),
        (512 * 1024 + 1, 512 * 1024, 1, "overflow"),
        (21, 21, 7, "nonzero"),
    ],
)
async def test_registered_command_collects_bounded_output(
    monkeypatch, stdout_size, stderr_size, exit_status, expected
):
    command = "lshmc -V synthetic-command-value"
    stdout = (b"synthetic-stdout".ljust(stdout_size - 1, b"x") + b"\n")[:stdout_size]
    stderr = b"synthetic-stderr".ljust(stderr_size, b"y")[:stderr_size]
    conn, process = bounded_connection(
        monkeypatch,
        stdout,
        stderr,
        first_read=asyncio.Barrier(2),
        exit_status=exit_status,
        returncode=exit_status,
    )
    result = await call_served_command(monkeypatch, command)

    assert conn.create_process.await_count == 1
    assert conn.create_process.call_args.args == (command,)
    conn.run.assert_not_awaited()
    text = result.content[0].text
    if expected == "overflow":
        assert result.is_error
        assert "exceeded 1048576 output bytes" in text
        assert "completion is unknown" in text
        assert all(
            marker not in text
            for marker in ("synthetic-command", "synthetic-stdout", "synthetic-stderr")
        )
        conn.abort.assert_called_once()
    else:
        assert result.is_error == (expected == "nonzero")
        if expected == "nonzero":
            assert "synthetic-stderr" in text
        else:
            assert text == stdout.decode()
        if not exit_status:
            conn.abort.assert_not_called()
    for reader, size in ((process.stdout, stdout_size), (process.stderr, stderr_size)):
        if size > 4096:
            assert len(reader.sizes) > 1


async def call_served_command(monkeypatch, command):
    from fastmcp import Client

    from hmcpctl.authorization.access_policy import DEFAULT_CONNECTION_TOKEN
    from hmcpctl.cli_commands.legacy_policy import compile_legacy_policy
    from hmcpctl.server import TOOL_SECURITY, _serve_application

    monkeypatch.setattr(
        "hmcpctl.server_tools.command.build_config", lambda **_: make_config()
    )
    policy = compile_legacy_policy(
        TOOL_SECURITY, (DEFAULT_CONNECTION_TOKEN,), include_arbitrary_command=True
    )
    application = await asyncio.to_thread(_serve_application, True, policy)
    async with Client(application) as client:
        return await client.call_tool(
            "hmc_run_command", {"cmd": command}, raise_on_error=False
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("observed", ["overflow", "missing-status", "invalid-utf8"])
@pytest.mark.parametrize("cleanup", ["normal", "timeout", "disconnect"])
async def test_served_command_incomplete_errors_hide_arguments_and_output(
    monkeypatch, capfd, observed, cleanup
):
    from hmcpctl.audit import sink

    command = "lshmc -V synthetic-command-marker"
    stdout = b"synthetic-stdout"
    stderr = b"synthetic-stderr"
    if observed == "overflow":
        stdout = stdout.ljust(1024 * 1024, b"x")
    elif observed == "invalid-utf8":
        stdout += b"\xff"
    conn, _ = bounded_connection(monkeypatch, stdout, stderr, exit_status=None)
    if cleanup != "normal":

        async def interrupt_disconnect(*_):
            conn.abort.assert_called_once()
            if cleanup == "disconnect":
                raise OSError("synthetic-cleanup-marker")
            # Move this command loop past its outer deadline only after the abort.
            loop = asyncio.get_running_loop()
            expired = loop.time() + 2 * make_config().ssh_timeout
            with monkeypatch.context() as clock:
                clock.setattr(loop, "time", lambda: expired)
                await loop.create_future()

        conn.__aexit__.side_effect = interrupt_disconnect

    assert sink._sink().drain(5)
    capfd.readouterr()
    result = await call_served_command(monkeypatch, command)
    assert result.is_error
    assert sink._sink().drain(5)
    logged = capfd.readouterr().err
    assert "Error calling tool 'hmc_run_command'" in logged
    cause = {
        "overflow": "exceeded 1048576 output bytes",
        "missing-status": "no exit status",
        "invalid-utf8": "invalid UTF-8",
    }[observed]
    for text in (result.content[0].text, logged):
        assert cause in text
        assert "completion is unknown" in text
        for marker in (
            "synthetic-command-marker",
            "synthetic-stdout",
            "synthetic-stderr",
            "synthetic-cleanup-marker",
        ):
            assert marker not in text
    conn.create_process.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("reader_failure", ["overflow", "read-error"])
async def test_new_cancellation_wins_race_with_reader_failure(
    monkeypatch, reader_failure
):
    conn, process = bounded_connection(monkeypatch)
    sibling_started = asyncio.Event()
    sibling_done = asyncio.Event()
    cancellations = []

    def cancel_command():
        cancellations.append(command.cancel())

    async def read_stdout(_size):
        await sibling_started.wait()
        # Queue cancellation before gather can deliver this reader's failure.
        asyncio.get_running_loop().call_soon(cancel_command)
        if reader_failure == "read-error":
            raise OSError("simulated reader close")
        return b"xx"

    async def read_stderr(_size):
        sibling_started.set()
        try:
            await asyncio.get_running_loop().create_future()
        finally:
            sibling_done.set()

    process.stdout.read = read_stdout
    process.stderr.read = read_stderr
    command = asyncio.create_task(
        run_hmc_command(make_config(), "lshmc -V", max_output_bytes=1)
    )
    with pytest.raises(asyncio.CancelledError):
        await command
    assert cancellations == [True]
    assert sibling_done.is_set()
    conn.abort.assert_called_once()
    conn.create_process.assert_awaited_once()
