"""SSH transport: a connection that refuses channels is replaced, not kept."""

import asyncssh
import pytest

from atlas.config import SSHSection
from atlas.transport.base import HostUnreachable
from atlas.transport.ssh import SSHTransport


class _Completed:
    exit_status = 0
    stdout = "ok\n"
    stderr = ""


class _Process:
    def __init__(self) -> None:
        self.closed = False

    async def wait(self, check: bool = False, timeout: float | None = None) -> _Completed:
        return _Completed()

    def close(self) -> None:
        self.closed = True


class _Conn:
    def __init__(self, refuse: bool) -> None:
        self.refuse = refuse
        self.closed = False
        self.processes: list[_Process] = []

    def is_closed(self) -> bool:
        return self.closed

    async def create_process(self, command: str, **kwargs: object) -> _Process:
        if self.refuse:
            raise asyncssh.ChannelOpenError(asyncssh.OPEN_CONNECT_FAILED, "open failed")
        process = _Process()
        self.processes.append(process)
        return process

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None


def _transport(conns: list[_Conn]) -> SSHTransport:
    transport = SSHTransport("web-1", "192.0.2.10", SSHSection())
    pending = list(conns)

    async def connect() -> _Conn:
        return pending.pop(0)

    transport._connect = connect  # type: ignore[method-assign]
    return transport


async def test_refused_channel_reconnects_and_succeeds() -> None:
    stale, fresh = _Conn(refuse=True), _Conn(refuse=False)
    transport = _transport([stale, fresh])
    result = await transport.run(["true"])
    assert result.stdout == "ok\n"
    assert stale.closed  # the refusing connection is dropped
    assert fresh.processes and fresh.processes[0].closed  # and the channel given back


async def test_refused_on_fresh_connection_too_is_unreachable() -> None:
    transport = _transport([_Conn(refuse=True), _Conn(refuse=True)])
    with pytest.raises(HostUnreachable):
        await transport.run(["true"])
    assert transport._conn is None  # next attempt starts from a new connection
