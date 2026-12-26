"""Shared helpers for concurrent TCP channel close tests."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Protocol

import pytest

from dnp3.transport_io.channel import ChannelState


class _DisconnectStats(Protocol):
    disconnect_count: int


class ClosableChannel(Protocol):
    """Protocol for TCP channels tested for concurrent close serialization."""

    @property
    def state(self) -> ChannelState: ...

    @property
    def statistics(self) -> _DisconnectStats: ...

    async def close(self) -> None: ...


def _require(condition: bool, message: str) -> None:
    if not condition:
        pytest.fail(message)


async def assert_concurrent_close_counts_once_and_waits(
    channel: ClosableChannel,
    writer: asyncio.StreamWriter,
) -> None:
    """Verify a second close() waits until CLOSED and counts one disconnect."""
    entered_wait = asyncio.Event()
    release_wait = asyncio.Event()
    real_wait_closed: Callable[[], Awaitable[None]] = writer.wait_closed

    async def gated_wait_closed() -> None:
        entered_wait.set()
        await release_wait.wait()
        await real_wait_closed()

    writer.wait_closed = gated_wait_closed  # type: ignore[method-assign]

    observed_states_on_return: list[ChannelState] = []

    async def call_close() -> None:
        await channel.close()
        observed_states_on_return.append(channel.state)

    first = asyncio.create_task(call_close())
    await asyncio.wait_for(entered_wait.wait(), timeout=2.0)
    _require(channel.state == ChannelState.CLOSING, f"expected CLOSING, got {channel.state}")

    second = asyncio.create_task(call_close())
    await asyncio.sleep(0)
    _require(not second.done(), "second close() must wait for the channel to finish closing")

    release_wait.set()
    await asyncio.wait_for(asyncio.gather(first, second), timeout=5.0)

    _require(
        observed_states_on_return == [ChannelState.CLOSED, ChannelState.CLOSED],
        f"unexpected observed states: {observed_states_on_return}",
    )
    _require(channel.state == ChannelState.CLOSED, f"expected CLOSED, got {channel.state}")
    _require(
        channel.statistics.disconnect_count == 1,
        f"expected 1 disconnect, got {channel.statistics.disconnect_count}",
    )
