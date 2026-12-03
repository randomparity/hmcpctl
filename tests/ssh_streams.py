"""Synthetic SSH streams with observable bounded reads and command dispatch."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import asyncssh


class Reader:
    def __init__(self, data=b"", first_read=None):
        self.data = data
        self.first_read = first_read
        self.sizes = []
        self.tasks = []

    async def read(self, size):
        assert 0 < size <= 4096
        if not self.sizes and self.first_read is not None:
            await asyncio.wait_for(self.first_read.wait(), 5)
        self.sizes.append(size)
        self.tasks.append(asyncio.current_task())
        await asyncio.sleep(0)
        result, self.data = self.data[:size], self.data[size:]
        return result


def bounded_connection(
    monkeypatch, stdout=b"", stderr=b"", *, first_read=None, **metadata
):
    process = SimpleNamespace(
        stdout=Reader(stdout, first_read),
        stderr=Reader(stderr, first_read),
        env={},
        command="lshmc -V",
        subsystem=None,
        exit_status=0,
        exit_signal=None,
        returncode=0,
        close=MagicMock(),
        wait_closed=AsyncMock(),
    )
    for key, value in metadata.items():
        setattr(process, key, value)
    conn = AsyncMock()
    conn.__aenter__.return_value = conn
    conn.__aexit__.return_value = False
    conn.create_process.return_value = process
    conn.abort = MagicMock()
    conn.run.side_effect = AssertionError("unbounded collector selected")
    monkeypatch.setattr(asyncssh, "connect", MagicMock(return_value=conn))
    return conn, process
