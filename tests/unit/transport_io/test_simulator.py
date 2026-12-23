"""Tests for the simulator channel."""

import asyncio

import pytest

from dnp3.transport_io.channel import (
    ChannelClosedError,
    ChannelError,
    ChannelState,
    ChannelTimeoutError,
    SimulatorConfig,
)
from dnp3.transport_io.simulator import (
    SimulatorChannel,
    SimulatorClient,
    SimulatorServer,
    create_channel_pair,
)


class TestSimulatorChannel:
    """Tests for SimulatorChannel."""

    def test_initial_state_closed(self) -> None:
        """New channel starts in CLOSED state."""
        channel = SimulatorChannel()
        assert channel.state == ChannelState.CLOSED
        assert channel.is_open is False

    @pytest.mark.asyncio
    async def test_open_channel(self) -> None:
        """Opening channel transitions to OPEN state."""
        channel = SimulatorChannel()
        await channel.open()
        assert channel.state == ChannelState.OPEN
        assert channel.is_open is True

    @pytest.mark.asyncio
    async def test_close_channel(self) -> None:
        """Closing channel transitions to CLOSED state."""
        channel = SimulatorChannel()
        await channel.open()
        await channel.close()
        assert channel.state == ChannelState.CLOSED
        assert channel.is_open is False

    @pytest.mark.asyncio
    async def test_close_already_closed(self) -> None:
        """Closing already closed channel is no-op."""
        channel = SimulatorChannel()
        await channel.close()  # Should not raise
        assert channel.state == ChannelState.CLOSED

    @pytest.mark.asyncio
    async def test_statistics_connect_count(self) -> None:
        """Opening channel increments connect count."""
        channel = SimulatorChannel()
        assert channel.statistics.connect_count == 0
        await channel.open()
        assert channel.statistics.connect_count == 1

    @pytest.mark.asyncio
    async def test_statistics_disconnect_count(self) -> None:
        """Closing channel increments disconnect count."""
        channel = SimulatorChannel()
        await channel.open()
        assert channel.statistics.disconnect_count == 0
        await channel.close()
        assert channel.statistics.disconnect_count == 1

    @pytest.mark.asyncio
    async def test_read_on_closed_raises(self) -> None:
        """Reading from closed channel raises error."""
        channel = SimulatorChannel()
        with pytest.raises(ChannelClosedError):
            await channel.read(100)

    @pytest.mark.asyncio
    async def test_write_on_closed_raises(self) -> None:
        """Writing to closed channel raises error."""
        channel = SimulatorChannel()
        with pytest.raises(ChannelClosedError):
            await channel.write(b"test")

    @pytest.mark.asyncio
    async def test_write_without_peer_raises(self) -> None:
        """Writing without peer raises error."""
        channel = SimulatorChannel()
        await channel.open()
        with pytest.raises(ChannelError, match="No peer"):
            await channel.write(b"test")

    def test_connect_to_peer(self) -> None:
        """Connecting to peer establishes bidirectional link."""
        a = SimulatorChannel(name="a")
        b = SimulatorChannel(name="b")
        a.connect_to(b)
        assert a.peer is b
        assert b.peer is a

    def test_connect_to_already_connected_raises(self) -> None:
        """Connecting to different peer when already connected raises."""
        a = SimulatorChannel(name="a")
        b = SimulatorChannel(name="b")
        c = SimulatorChannel(name="c")
        a.connect_to(b)
        with pytest.raises(ChannelError, match="Already connected"):
            a.connect_to(c)

    def test_connect_to_same_peer_ok(self) -> None:
        """Connecting to same peer again is ok."""
        a = SimulatorChannel(name="a")
        b = SimulatorChannel(name="b")
        a.connect_to(b)
        a.connect_to(b)  # Should not raise
        assert a.peer is b


class TestChannelPairCommunication:
    """Tests for communication between channel pairs."""

    @pytest.mark.asyncio
    async def test_write_and_read(self) -> None:
        """Data written to one channel can be read from peer."""
        a, b = create_channel_pair()
        await a.open()
        await b.open()

        await a.write(b"hello")
        data = await b.read(100)
        assert data == b"hello"

    @pytest.mark.asyncio
    async def test_bidirectional_communication(self) -> None:
        """Both channels can send and receive."""
        a, b = create_channel_pair()
        await a.open()
        await b.open()

        await a.write(b"from a")
        await b.write(b"from b")

        data_a = await a.read(100)
        data_b = await b.read(100)

        assert data_a == b"from b"
        assert data_b == b"from a"

    @pytest.mark.asyncio
    async def test_partial_read(self) -> None:
        """Can read less than available data."""
        a, b = create_channel_pair()
        await a.open()
        await b.open()

        await a.write(b"hello world")
        data1 = await b.read(5)
        data2 = await b.read(6)

        assert data1 == b"hello"
        assert data2 == b" world"

    @pytest.mark.asyncio
    async def test_read_exactly(self) -> None:
        """read_exactly returns exact number of bytes."""
        a, b = create_channel_pair()
        await a.open()
        await b.open()

        await a.write(b"hello")
        data = await b.read_exactly(5)
        assert data == b"hello"

    @pytest.mark.asyncio
    async def test_read_exactly_multiple_writes(self) -> None:
        """read_exactly accumulates across multiple writes."""
        a, b = create_channel_pair()
        await a.open()
        await b.open()

        await a.write(b"hel")
        await a.write(b"lo")
        data = await b.read_exactly(5)
        assert data == b"hello"

    @pytest.mark.asyncio
    async def test_write_all(self) -> None:
        """write_all sends all data."""
        a, b = create_channel_pair()
        await a.open()
        await b.open()

        await a.write_all(b"complete message")
        data = await b.read(100)
        assert data == b"complete message"

    @pytest.mark.asyncio
    async def test_statistics_bytes_sent(self) -> None:
        """Writing updates bytes_sent statistic."""
        a, b = create_channel_pair()
        await a.open()
        await b.open()

        await a.write(b"12345")
        assert a.statistics.bytes_sent == 5

    @pytest.mark.asyncio
    async def test_statistics_bytes_received(self) -> None:
        """Reading updates bytes_received statistic."""
        a, b = create_channel_pair()
        await a.open()
        await b.open()

        await a.write(b"12345")
        await b.read(100)
        assert b.statistics.bytes_received == 5

    @pytest.mark.asyncio
    async def test_statistics_messages_sent(self) -> None:
        """Writing updates messages_sent statistic."""
        a, b = create_channel_pair()
        await a.open()
        await b.open()

        await a.write(b"msg1")
        await a.write(b"msg2")
        assert a.statistics.messages_sent == 2

    @pytest.mark.asyncio
    async def test_close_signals_eof(self) -> None:
        """Closing channel signals EOF to peer."""
        a, b = create_channel_pair()
        await a.open()
        await b.open()

        await a.close()
        data = await b.read(100)
        assert data == b""  # EOF

    @pytest.mark.asyncio
    @pytest.mark.parametrize("buffer_size", [0, 1])
    async def test_read_exactly_eof_raises(self, buffer_size: int) -> None:
        """read_exactly raises on EOF before requested bytes."""
        a, b = create_channel_pair(config=SimulatorConfig(buffer_size=buffer_size))
        await a.open()
        await b.open()

        await a.write(b"hi")
        await a.close()

        async with asyncio.timeout(0.2):
            with pytest.raises(ChannelClosedError, match="EOF"):
                await b.read_exactly(10)

    @pytest.mark.asyncio
    async def test_read_parked_own_close_raises_closed(self) -> None:
        """A read already parked on this channel's own queue is woken by
        this channel's own close(), not left waiting for its read timeout.
        """
        config = SimulatorConfig(read_timeout=0.2)
        a, _b = create_channel_pair(config=config)
        await a.open()
        await _b.open()

        read_task = asyncio.create_task(a.read(100))
        await asyncio.sleep(0)  # let read() park on the empty queue

        await a.close()

        with pytest.raises(ChannelClosedError, match="not open"):
            await read_task

    @pytest.mark.asyncio
    async def test_read_parked_peer_close_still_returns_eof(self) -> None:
        """A read parked while this channel stays OPEN still returns b""
        (EOF) when the PEER closes: only this channel's own close() raises.
        """
        a, b = create_channel_pair()
        await a.open()
        await b.open()

        read_task = asyncio.create_task(b.read(100))
        await asyncio.sleep(0)  # let read() park on the empty queue

        await a.close()  # peer of b; b itself stays open

        assert await read_task == b""
        assert b.state == ChannelState.OPEN

    @pytest.mark.asyncio
    @pytest.mark.parametrize("read_timeout", [0.0, 0.05])
    async def test_close_with_peer_queue_full_does_not_raise(self, read_timeout: float) -> None:
        """close() completes when the peer's queue has no room for the EOF
        sentinel, and the data already queued there is not lost.
        """
        config = SimulatorConfig(buffer_size=1, read_timeout=read_timeout)
        a, b = create_channel_pair(config=config)
        await a.open()
        await b.open()

        await a.write(b"xy")  # fills b's read queue to its capacity of 1

        await a.close()

        assert a.state == ChannelState.CLOSED
        assert a.peer is None
        assert b.peer is None
        async with asyncio.timeout(0.2):
            chunks = [await b.read(1), await b.read(1), await b.read(100), await b.read(100)]
        if chunks != [b"x", b"y", b"", b""]:
            pytest.fail(f"Expected both queued bytes followed by repeated EOF, got {chunks!r}")
        assert b.state == ChannelState.OPEN
        with pytest.raises(ChannelError, match="No peer connected"):
            await b.write(b"y")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("buffer_size", [1, 2])
    @pytest.mark.parametrize("reconnect", [False, True])
    async def test_peer_eof_does_not_survive_reuse(self, reconnect: bool, buffer_size: int) -> None:
        """Start clean whether or not the old queue had room for the EOF marker."""
        config = SimulatorConfig(buffer_size=buffer_size, read_timeout=0.05)
        a, b = create_channel_pair(config=config)
        await a.open()
        await b.open()
        await a.write(b"x")
        await a.close()
        if await b.read(1) != b"x":
            pytest.fail("Peer close lost the queued byte")

        if reconnect:
            await a.open()
            a.connect_to(b)
        else:
            await b.close()
            await b.open()

        with pytest.raises(ChannelTimeoutError):
            await b.read(1)

    @pytest.mark.asyncio
    async def test_reconnect_discards_previous_connection_data(self) -> None:
        """A partially read message and a full queue both belong to the old peer."""
        a, b = create_channel_pair(config=SimulatorConfig(buffer_size=1, read_timeout=0.2))
        await a.open()
        await b.open()
        await a.write(b"old")
        await b.read(1)
        await a.write(b"queued")
        await a.close()

        await a.open()
        b.connect_to(a)
        await a.write(b"fresh")
        if await b.read(100) != b"fresh":
            pytest.fail("The first read after reconnect returned stale data")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("payload", [b"", b"old"], ids=["parked", "delayed"])
    async def test_reconnect_isolates_in_flight_read(self, payload: bytes) -> None:
        """A read waiting for data or simulating latency belongs to the old connection."""
        a, b = create_channel_pair(config_b=SimulatorConfig(buffer_size=1, latency=0.01))
        await a.open()
        await b.open()
        if payload:
            await a.write(payload)
        pending = asyncio.create_task(b.read(1))
        await asyncio.sleep(0)  # let the read reach the queue or the latency delay
        await a.close()

        await a.open()
        a.connect_to(b)
        await a.write(b"fresh")
        async with asyncio.timeout(0.5):
            old, new = await pending, await b.read(100)
        if (old, new) != (payload[:1], b"fresh"):
            pytest.fail(f"Expected separate reads across reconnect, got {old!r} then {new!r}")

    @pytest.mark.asyncio
    async def test_reopened_channel_reads_nothing_stale(self) -> None:
        """close() then open() leaves no false EOF for the first read."""
        a, b = create_channel_pair(config_a=SimulatorConfig(read_timeout=0.1))
        await a.open()
        await b.open()

        await a.close()
        await a.open()
        with pytest.raises(ChannelTimeoutError):
            await a.read(100)

        a.connect_to(b)
        await b.write(b"fresh")
        assert await a.read(100) == b"fresh"

    @pytest.mark.asyncio
    async def test_completed_read_does_not_leave_stale_parked_count(self) -> None:
        """A read that already returned does not leave close() thinking one is
        still parked: that would queue a false EOF for the channel's next life
        after close() and open().
        """
        config = SimulatorConfig(read_timeout=0.1)
        a, b = create_channel_pair(config=config)
        await a.open()
        await b.open()

        await b.write(b"x")
        assert await a.read(1) == b"x"  # parks on the queue, then completes

        await a.close()
        await a.open()

        with pytest.raises(ChannelTimeoutError):
            await a.read(1)

    @pytest.mark.asyncio
    async def test_reopened_channel_still_sees_peer_eof(self) -> None:
        """After a reopen, a genuine peer close still reads as EOF."""
        a, b = create_channel_pair()
        await a.open()
        await b.open()
        await a.close()
        await a.open()
        a.connect_to(b)

        await b.close()

        assert await a.read(100) == b""
        assert a.state == ChannelState.OPEN


class TestChannelPairFactory:
    """Tests for create_channel_pair factory."""

    def test_creates_connected_pair(self) -> None:
        """Factory creates connected channels."""
        a, b = create_channel_pair()
        assert a.peer is b
        assert b.peer is a

    def test_shared_config(self) -> None:
        """Shared config applies to both channels."""
        config = SimulatorConfig(latency=0.1)
        a, b = create_channel_pair(config=config)
        assert a.config.latency == 0.1
        assert b.config.latency == 0.1

    def test_separate_configs(self) -> None:
        """Can set different configs for each channel."""
        config_a = SimulatorConfig(latency=0.1)
        config_b = SimulatorConfig(latency=0.2)
        a, b = create_channel_pair(config_a=config_a, config_b=config_b)
        assert a.config.latency == 0.1
        assert b.config.latency == 0.2

    def test_channel_names(self) -> None:
        """Factory sets channel names."""
        a, b = create_channel_pair()
        assert a.name == "channel_a"
        assert b.name == "channel_b"


class TestSimulatedConditions:
    """Tests for simulated network conditions."""

    @pytest.mark.asyncio
    async def test_simulated_latency(self) -> None:
        """Latency delays read operations."""
        config = SimulatorConfig(latency=0.05)
        a, b = create_channel_pair(config=config)
        await a.open()
        await b.open()

        await a.write(b"test")

        start = asyncio.get_event_loop().time()
        await b.read(100)
        elapsed = asyncio.get_event_loop().time() - start

        assert elapsed >= 0.05

    @pytest.mark.asyncio
    async def test_read_timeout(self) -> None:
        """Read times out when no data available."""
        config = SimulatorConfig(read_timeout=0.05)
        a, b = create_channel_pair(config=config)
        await a.open()
        await b.open()

        with pytest.raises(ChannelTimeoutError):
            await b.read(100)


class TestSimulatorServer:
    """Tests for SimulatorServer."""

    def test_initial_state(self) -> None:
        """Server starts in CLOSED state."""
        server = SimulatorServer()
        assert server.state == ChannelState.CLOSED
        assert server.is_listening is False
        assert server.local_address is None

    @pytest.mark.asyncio
    async def test_start_server(self) -> None:
        """Starting server transitions to OPEN state."""
        server = SimulatorServer()
        await server.start()
        assert server.state == ChannelState.OPEN
        assert server.is_listening is True
        assert server.local_address is not None

    @pytest.mark.asyncio
    async def test_stop_server(self) -> None:
        """Stopping server transitions to CLOSED state."""
        server = SimulatorServer()
        await server.start()
        await server.stop()
        assert server.state == ChannelState.CLOSED
        assert server.is_listening is False

    @pytest.mark.asyncio
    async def test_accept_raises_when_not_listening(self) -> None:
        """Accept raises when server not listening."""
        server = SimulatorServer()
        with pytest.raises(ChannelClosedError):
            await server.accept()


class TestSimulatorClient:
    """Tests for SimulatorClient."""

    def test_initial_state(self) -> None:
        """Client starts disconnected."""
        client = SimulatorClient()
        assert client.channel is None
        assert client.is_connected is False

    @pytest.mark.asyncio
    async def test_connect_to_server(self) -> None:
        """Client can connect to server."""
        server = SimulatorServer()
        await server.start()

        client = SimulatorClient()
        channel = await client.connect(server)

        assert client.is_connected is True
        assert channel.is_open is True

    @pytest.mark.asyncio
    async def test_disconnect(self) -> None:
        """Client can disconnect."""
        server = SimulatorServer()
        await server.start()

        client = SimulatorClient()
        await client.connect(server)
        await client.disconnect()

        assert client.is_connected is False

    @pytest.mark.asyncio
    async def test_connect_raises_when_server_not_listening(self) -> None:
        """Connect raises when server not listening."""
        server = SimulatorServer()
        client = SimulatorClient()

        with pytest.raises(ChannelError, match="not listening"):
            await client.connect(server)


class TestClientServerCommunication:
    """Tests for client/server communication."""

    @pytest.mark.asyncio
    async def test_basic_communication(self) -> None:
        """Client and server can exchange data."""
        server = SimulatorServer()
        await server.start()

        client = SimulatorClient()
        client_channel = await client.connect(server)
        server_channel = await server.accept()

        await server_channel.open()

        # Client sends to server
        await client_channel.write(b"request")
        data = await server_channel.read(100)
        assert data == b"request"

        # Server sends to client
        await server_channel.write(b"response")
        data = await client_channel.read(100)
        assert data == b"response"

    @pytest.mark.asyncio
    async def test_multiple_clients(self) -> None:
        """Server can handle multiple clients."""
        server = SimulatorServer()
        await server.start()

        client1 = SimulatorClient(name="client1")
        client2 = SimulatorClient(name="client2")

        client1_channel = await client1.connect(server)
        server_channel1 = await server.accept()
        await server_channel1.open()

        client2_channel = await client2.connect(server)
        server_channel2 = await server.accept()
        await server_channel2.open()

        assert server.connection_count == 2

        # Both can communicate independently
        await client1_channel.write(b"from client1")
        await client2_channel.write(b"from client2")

        data1 = await server_channel1.read(100)
        data2 = await server_channel2.read(100)

        assert data1 == b"from client1"
        assert data2 == b"from client2"

    @pytest.mark.asyncio
    async def test_server_stop_closes_connections(self) -> None:
        """Stopping server closes all client connections."""
        server = SimulatorServer()
        await server.start()

        client = SimulatorClient()
        await client.connect(server)
        server_channel = await server.accept()
        await server_channel.open()

        await server.stop()

        assert server_channel.state == ChannelState.CLOSED
        assert server.connection_count == 0


class TestChannelProtocolCompliance:
    """Tests that SimulatorChannel matches Channel protocol."""

    def test_has_state_property(self) -> None:
        """Channel has state property."""
        channel = SimulatorChannel()
        assert hasattr(channel, "state")
        assert isinstance(channel.state, ChannelState)

    def test_has_is_open_property(self) -> None:
        """Channel has is_open property."""
        channel = SimulatorChannel()
        assert hasattr(channel, "is_open")
        assert isinstance(channel.is_open, bool)

    def test_has_statistics_property(self) -> None:
        """Channel has statistics property."""
        channel = SimulatorChannel()
        assert hasattr(channel, "statistics")

    @pytest.mark.asyncio
    async def test_has_open_method(self) -> None:
        """Channel has open method."""
        channel = SimulatorChannel()
        assert hasattr(channel, "open")
        await channel.open()

    @pytest.mark.asyncio
    async def test_has_close_method(self) -> None:
        """Channel has close method."""
        channel = SimulatorChannel()
        await channel.open()
        assert hasattr(channel, "close")
        await channel.close()

    @pytest.mark.asyncio
    async def test_has_read_method(self) -> None:
        """Channel has read method."""
        a, b = create_channel_pair()
        await a.open()
        await b.open()
        await a.write(b"x")
        assert hasattr(b, "read")
        await b.read(1)

    @pytest.mark.asyncio
    async def test_has_write_method(self) -> None:
        """Channel has write method."""
        a, b = create_channel_pair()
        await a.open()
        await b.open()
        assert hasattr(a, "write")
        await a.write(b"x")

    @pytest.mark.asyncio
    async def test_has_read_exactly_method(self) -> None:
        """Channel has read_exactly method."""
        a, b = create_channel_pair()
        await a.open()
        await b.open()
        await a.write(b"xx")
        assert hasattr(b, "read_exactly")
        await b.read_exactly(2)

    @pytest.mark.asyncio
    async def test_has_write_all_method(self) -> None:
        """Channel has write_all method."""
        a, b = create_channel_pair()
        await a.open()
        await b.open()
        assert hasattr(a, "write_all")
        await a.write_all(b"x")
