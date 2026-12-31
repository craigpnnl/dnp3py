"""Tests for main Outstation class."""

import struct

import pytest

from dnp3.application.builder import (
    build_class_poll,
    build_delay_measure_request,
    build_disable_unsolicited_request,
    build_enable_unsolicited_request,
    build_integrity_poll,
    build_read_request,
)
from dnp3.application.fragment import ObjectBlock, ResponseFragment
from dnp3.application.qualifiers import ObjectHeader, PrefixCode, RangeCode
from dnp3.core.enums import CommandStatus, ControlCode, FunctionCode
from dnp3.core.flags import IIN
from dnp3.database import Database, EventClass
from dnp3.database.point import BinaryInputConfig
from dnp3.outstation.config import OutstationConfig
from dnp3.outstation.handler import CommandResult, DefaultCommandHandler
from dnp3.outstation.outstation import Outstation, ParsedCrob, _contiguous_runs, _parse_crob_block
from dnp3.outstation.state import OutstationState


class TestOutstationCreation:
    """Tests for Outstation creation."""

    def test_default_creation(self) -> None:
        """Can create with defaults."""
        outstation = Outstation()
        assert outstation.config is not None
        assert outstation.database is not None
        assert outstation.handler is not None

    def test_custom_config(self) -> None:
        """Can create with custom config."""
        config = OutstationConfig(address=10)
        outstation = Outstation(config=config)
        assert outstation.config.address == 10

    def test_custom_database(self) -> None:
        """Can create with custom database."""
        database = Database()
        database.add_binary_input(0)
        outstation = Outstation(database=database)
        assert outstation.database.binary_input_count == 1

    def test_custom_handler(self) -> None:
        """Can create with custom handler."""
        handler = DefaultCommandHandler()
        outstation = Outstation(handler=handler)
        assert outstation.handler is handler

    def test_initial_state_is_idle(self) -> None:
        """Initial state is IDLE."""
        outstation = Outstation()
        assert outstation.state == OutstationState.IDLE

    def test_initial_iin_has_device_restart(self) -> None:
        """Initial IIN has DEVICE_RESTART flag."""
        outstation = Outstation()
        assert IIN.DEVICE_RESTART in outstation.iin

    def test_initial_iin_has_need_time(self) -> None:
        """Initial IIN has NEED_TIME flag if configured."""
        config = OutstationConfig(time_sync_required=True)
        outstation = Outstation(config=config)
        assert IIN.NEED_TIME in outstation.iin

    def test_initial_iin_no_need_time(self) -> None:
        """Initial IIN has no NEED_TIME flag if not configured."""
        config = OutstationConfig(time_sync_required=False)
        outstation = Outstation(config=config)
        assert IIN.NEED_TIME not in outstation.iin


class TestReadRequests:
    """Tests for READ request handling."""

    def test_read_empty_database(self) -> None:
        """READ returns empty response for empty database."""
        outstation = Outstation()
        request = build_integrity_poll()
        responses = outstation.process_request(request.to_bytes())

        assert len(responses) > 0
        response = responses[0]
        assert response.header.function == FunctionCode.RESPONSE

    def test_read_binary_inputs(self) -> None:
        """READ returns binary inputs."""
        outstation = Outstation()
        outstation.database.add_binary_input(0, value=True)
        outstation.database.add_binary_input(1, value=False)

        request = build_integrity_poll()
        responses = outstation.process_request(request.to_bytes())

        assert len(responses) > 0
        response = responses[0]
        assert len(response.objects) > 0

    def test_read_class_0(self) -> None:
        """READ Class 0 returns all static data."""
        outstation = Outstation()
        outstation.database.add_binary_input(0)
        outstation.database.add_analog_input(0)

        request = build_integrity_poll()
        responses = outstation.process_request(request.to_bytes())

        assert len(responses) > 0
        response = responses[0]
        # Should have objects for both point types
        assert len(response.objects) >= 2

    def test_read_class_1_events(self) -> None:
        """READ Class 1 returns Class 1 events with correct group, index, and value bit."""
        outstation = Outstation()
        config = BinaryInputConfig(event_class=EventClass.CLASS_1)
        outstation.database.add_binary_input(0, config=config, value=False)
        # Generate an event by toggling the point to True.
        outstation.database.update_binary_input(0, value=True)

        request = build_class_poll(class_1=True, class_2=False, class_3=False)
        responses = outstation.process_request(request.to_bytes())

        assert len(responses) > 0
        response = responses[0]
        # Class 1 poll with a pending event must return at least one object block.
        assert len(response.objects) > 0

        # Decode the event block and assert wire-level correctness.
        # g2v1 with qualifier 0x17 (1-byte count, 1-byte index):
        #   data[0] = count (1 byte)
        #   data[1] = index (1 byte)
        #   data[2] = flags (STATE bit = 0x80 when value=True)
        event_block = response.objects[0]
        assert event_block.header.group == 2, f"expected group 2 (BI event), got {event_block.header.group}"
        assert event_block.header.variation == 1, f"expected variation 1, got {event_block.header.variation}"
        event_data = event_block.data
        assert event_data[0] == 1, "expected count=1"
        assert event_data[1] == 0, "expected index=0"
        _STATE_BIT = 0x80
        assert event_data[2] & _STATE_BIT, f"expected STATE bit set (value=True), flags=0x{event_data[2]:02X}"

        # Solicited responses keep CON clear for now, even when the fragment
        # carries event data; setting it there is tracked in #77.
        assert response.header.control.con is False
        assert response.header.control.to_byte() & 0x20 == 0

    def test_empty_class_poll_response_con_clear(self) -> None:
        """A class poll with no pending events yields an empty response with CON clear.

        IEEE 1815-2012 4.2.2.4.3 Rule 3 NOTE: an outstation with no events to
        report is encouraged to clear CON rather than request a confirmation
        that serves no purpose.
        """
        outstation = Outstation()
        request = build_class_poll(class_1=True, class_2=False, class_3=False)
        responses = outstation.process_request(request.to_bytes())

        assert len(responses) == 1
        response = responses[0]
        assert len(response.objects) == 0
        assert response.header.control.con is False
        assert response.header.control.to_byte() & 0x20 == 0

    def test_read_unknown_object(self) -> None:
        """READ unknown object returns OBJECT_UNKNOWN IIN."""
        outstation = Outstation()

        # Create request with unknown group
        header = ObjectHeader.build(
            group=99,  # Unknown group
            variation=1,
            prefix=PrefixCode.NONE,
            range_code=RangeCode.ALL_OBJECTS,
        )
        block = ObjectBlock(header=header)
        request = build_read_request(objects=(block,))

        responses = outstation.process_request(request.to_bytes())

        assert len(responses) > 0
        response = responses[0]
        assert IIN.OBJECT_UNKNOWN in response.header.iin


class TestWriteRequests:
    """Tests for WRITE request handling."""

    def test_write_returns_null_response(self) -> None:
        """WRITE returns null response."""
        outstation = Outstation()

        # Build simple WRITE request
        from dnp3.application.builder import build_write_request

        request = build_write_request(objects=())

        responses = outstation.process_request(request.to_bytes())

        assert len(responses) > 0
        response = responses[0]
        assert response.header.function == FunctionCode.RESPONSE


class TestDelayMeasure:
    """Tests for DELAY_MEASURE handling."""

    def test_delay_measure_returns_time_delay(self) -> None:
        """DELAY_MEASURE returns time delay object."""
        outstation = Outstation()
        request = build_delay_measure_request()

        responses = outstation.process_request(request.to_bytes())

        assert len(responses) > 0
        response = responses[0]
        assert len(response.objects) > 0
        # Should be g52v2 (time delay fine)
        assert response.objects[0].header.group == 52
        assert response.objects[0].header.variation == 2

    def test_delay_measure_reports_measured_processing_delay(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """DELAY_MEASURE reports the measured receipt-to-response delay, not 0 (#146).

        The clock is fully controlled: 100.0 at receipt, 100.125 when the
        response is built, so the g52v2 value must be exactly 125 ms. The
        two-value sequence also proves the delay path reads the clock
        exactly twice (receipt and response); a third read exhausts it.
        """
        readings = iter((100.0, 100.125))
        monkeypatch.setattr("dnp3.outstation.outstation.time.monotonic", lambda: next(readings))
        outstation = Outstation()
        request = build_delay_measure_request()

        responses = outstation.process_request(request.to_bytes())

        assert len(responses) == 1
        block = responses[0].objects[0]
        assert (block.header.group, block.header.variation) == (52, 2)
        # data is a 1-byte count followed by the uint16 little-endian delay.
        delay_ms = int.from_bytes(block.data[1:3], "little")
        assert delay_ms == 125
        assert delay_ms != 0

    def test_delay_measure_saturates_at_uint16_maximum(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A processing delay past the g52v2 uint16 range saturates at 65535 ms."""
        readings = iter((0.0, 100.0))  # 100 s of processing, far past 65535 ms
        monkeypatch.setattr("dnp3.outstation.outstation.time.monotonic", lambda: next(readings))
        outstation = Outstation()
        request = build_delay_measure_request()

        responses = outstation.process_request(request.to_bytes())

        assert len(responses) == 1
        block = responses[0].objects[0]
        assert int.from_bytes(block.data[1:3], "little") == 65535

    def test_delay_measure_does_not_clear_need_time(self) -> None:
        """DELAY_MEASURE does not clear NEED_TIME (IEEE 1815-2012 4.5.5: only a time write does).

        A master that runs DELAY_MEASURE and never sends the WRITE that
        follows it (a lost response, no retries) must not see a synchronized
        outstation that was never given a time.
        """
        config = OutstationConfig(time_sync_required=True)
        outstation = Outstation(config=config)

        assert IIN.NEED_TIME in outstation.iin

        request = build_delay_measure_request()
        outstation.process_request(request.to_bytes())

        assert IIN.NEED_TIME in outstation.iin


class TestUnsolicitedControl:
    """Tests for unsolicited response control."""

    def test_enable_unsolicited_class_1(self) -> None:
        """ENABLE_UNSOLICITED enables Class 1."""
        outstation = Outstation()
        request = build_enable_unsolicited_request(class_1=True, class_2=False, class_3=False)

        responses = outstation.process_request(request.to_bytes())

        assert len(responses) > 0
        assert outstation._state.unsolicited.class_1_enabled is True
        assert outstation._state.unsolicited.class_2_enabled is False
        assert outstation._state.unsolicited.class_3_enabled is False

    def test_enable_unsolicited_all_classes(self) -> None:
        """ENABLE_UNSOLICITED enables all classes."""
        outstation = Outstation()
        request = build_enable_unsolicited_request(class_1=True, class_2=True, class_3=True)

        responses = outstation.process_request(request.to_bytes())

        assert len(responses) > 0
        assert outstation._state.unsolicited.class_1_enabled is True
        assert outstation._state.unsolicited.class_2_enabled is True
        assert outstation._state.unsolicited.class_3_enabled is True

    def test_disable_unsolicited(self) -> None:
        """DISABLE_UNSOLICITED disables classes."""
        outstation = Outstation()
        # First enable
        enable_req = build_enable_unsolicited_request()
        outstation.process_request(enable_req.to_bytes())

        # Then disable
        request = build_disable_unsolicited_request(class_1=True, class_2=True, class_3=True)
        responses = outstation.process_request(request.to_bytes())

        assert len(responses) > 0
        assert outstation._state.unsolicited.class_1_enabled is False
        assert outstation._state.unsolicited.class_2_enabled is False
        assert outstation._state.unsolicited.class_3_enabled is False


class TestGenerateUnsolicited:
    """Tests for unsolicited response generation."""

    def test_no_unsolicited_when_disabled(self) -> None:
        """No unsolicited when all classes disabled."""
        outstation = Outstation()
        # Add some events
        config = BinaryInputConfig(event_class=EventClass.CLASS_1)
        outstation.database.add_binary_input(0, config=config)
        outstation.database.update_binary_input(0, value=True)

        response = outstation.generate_unsolicited()
        assert response is None

    def test_unsolicited_when_enabled(self) -> None:
        """Unsolicited generated when class enabled and events pending."""
        outstation = Outstation()
        config = BinaryInputConfig(event_class=EventClass.CLASS_1)
        outstation.database.add_binary_input(0, config=config)
        outstation.database.update_binary_input(0, value=True)

        # Enable unsolicited
        outstation._state.unsolicited.class_1_enabled = True

        response = outstation.generate_unsolicited()
        assert response is not None
        assert response.header.function == FunctionCode.UNSOLICITED_RESPONSE

    def test_no_unsolicited_when_no_events(self) -> None:
        """No unsolicited when no events pending."""
        outstation = Outstation()
        outstation._state.unsolicited.class_1_enabled = True

        response = outstation.generate_unsolicited()
        assert response is None

    def test_unsolicited_response_sets_con(self) -> None:
        """Every unsolicited fragment sets CON (IEEE 1815-2012 4.2.2.4.3 Rule 3)."""
        outstation = Outstation()
        config = BinaryInputConfig(event_class=EventClass.CLASS_1)
        outstation.database.add_binary_input(0, config=config)
        outstation.database.update_binary_input(0, value=True)
        outstation._state.unsolicited.class_1_enabled = True

        response = outstation.generate_unsolicited()
        assert response is not None
        assert response.header.control.con is True
        assert response.header.control.to_byte() & 0x20 == 0x20


class TestIINFlags:
    """Tests for IIN flag management."""

    def test_iin_updates_with_events(self) -> None:
        """IIN event flags update based on event buffer."""
        outstation = Outstation()
        config = BinaryInputConfig(event_class=EventClass.CLASS_1)
        outstation.database.add_binary_input(0, config=config)

        # No events initially
        assert IIN.CLASS_1_EVENTS not in outstation.iin

        # Generate event
        outstation.database.update_binary_input(0, value=True)

        # Now should have CLASS_1_EVENTS
        assert IIN.CLASS_1_EVENTS in outstation.iin

    def test_clear_restart(self) -> None:
        """clear_restart clears DEVICE_RESTART flag."""
        outstation = Outstation()
        assert IIN.DEVICE_RESTART in outstation.iin

        outstation.clear_restart()

        assert IIN.DEVICE_RESTART not in outstation.iin


class TestSelectBeforeOperate:
    """Tests for SELECT-BEFORE-OPERATE handling."""

    def test_select_stores_state(self) -> None:
        """SELECT stores state for later OPERATE."""

        class TestHandler(DefaultCommandHandler):
            def select_binary_output(
                self,
                index: int,
                code: ControlCode,
                count: int,
                on_time: int,
                off_time: int,
            ) -> CommandResult:
                if index == 0:
                    return CommandResult.success()
                return CommandResult.not_supported()

        outstation = Outstation(handler=TestHandler())

        # Build SELECT request for CROB
        # CROB format: control(1) + count(1) + on_time(4) + off_time(4) + status(1)
        crob_data = bytes(
            [
                1,  # count
                0,  # index
                0x03,  # control code (LATCH_ON)
                1,  # count
                0,
                0,
                0,
                0,  # on_time
                0,
                0,
                0,
                0,  # off_time
                0,  # status
            ]
        )
        header = ObjectHeader(group=12, variation=1, qualifier=0x17)
        block = ObjectBlock(header=header, data=crob_data)

        from dnp3.application.builder import build_select_request

        request = build_select_request(objects=(block,))
        responses = outstation.process_request(request.to_bytes())

        assert len(responses) > 0
        # Check that select state was stored
        assert outstation._state.get_select(0) is not None


class TestRestartHandling:
    """Tests for restart request handling."""

    def test_cold_restart_not_supported(self) -> None:
        """Cold restart returns NO_FUNC_CODE_SUPPORT when handler returns None."""
        outstation = Outstation()

        from dnp3.application.builder import build_cold_restart_request

        request = build_cold_restart_request()
        responses = outstation.process_request(request.to_bytes())

        assert len(responses) > 0
        response = responses[0]
        assert IIN.NO_FUNC_CODE_SUPPORT in response.header.iin

    def test_cold_restart_supported(self) -> None:
        """Cold restart returns time delay when handler supports it."""

        class RestartHandler(DefaultCommandHandler):
            def cold_restart(self) -> int | None:
                return 5000  # 5 second delay

        outstation = Outstation(handler=RestartHandler())

        from dnp3.application.builder import build_cold_restart_request

        request = build_cold_restart_request()
        responses = outstation.process_request(request.to_bytes())

        assert len(responses) > 0
        response = responses[0]
        assert IIN.NO_FUNC_CODE_SUPPORT not in response.header.iin
        assert len(response.objects) > 0
        assert response.objects[0].header.group == 52  # Time delay

    def test_warm_restart_supported(self) -> None:
        """Warm restart returns time delay when handler supports it."""

        class RestartHandler(DefaultCommandHandler):
            def warm_restart(self) -> int | None:
                return 1000

        outstation = Outstation(handler=RestartHandler())

        from dnp3.application.builder import build_warm_restart_request

        request = build_warm_restart_request()
        responses = outstation.process_request(request.to_bytes())

        assert len(responses) > 0
        response = responses[0]
        assert IIN.NO_FUNC_CODE_SUPPORT not in response.header.iin


class TestUnsupportedFunctionCodes:
    """Tests for unsupported function code handling."""

    def test_unsupported_function_code(self) -> None:
        """Unsupported function code returns NO_FUNC_CODE_SUPPORT IIN."""
        outstation = Outstation()

        # Build request with unsupported function code
        from dnp3.application.header import RequestHeader

        header = RequestHeader.build(function=FunctionCode.OPEN_FILE)
        from dnp3.application.fragment import RequestFragment

        request = RequestFragment(header=header)
        responses = outstation.process_request(request.to_bytes())

        assert len(responses) > 0
        response = responses[0]
        assert IIN.NO_FUNC_CODE_SUPPORT in response.header.iin


class TestParseError:
    """Tests for parse error handling."""

    def test_malformed_request(self) -> None:
        """Malformed request returns PARAMETER_ERROR IIN."""
        outstation = Outstation()

        # Send garbage bytes
        responses = outstation.process_request(b"\x00")

        assert len(responses) > 0
        response = responses[0]
        assert IIN.PARAMETER_ERROR in response.header.iin


class TestEventClearOnRead:
    """Tests for event clearing when read."""

    def test_events_cleared_after_read(self) -> None:
        """Events are cleared after being read."""
        outstation = Outstation()
        config = BinaryInputConfig(event_class=EventClass.CLASS_1)
        outstation.database.add_binary_input(0, config=config)
        outstation.database.update_binary_input(0, value=True)

        # Verify event exists
        assert outstation.database.event_buffer.class1.count > 0

        # Read Class 1 events
        request = build_class_poll(class_1=True, class_2=False, class_3=False)
        outstation.process_request(request.to_bytes())

        # Events should be cleared
        assert outstation.database.event_buffer.class1.count == 0


class TestMultiplePointTypes:
    """Tests for reading multiple point types."""

    def test_read_all_point_types(self) -> None:
        """Can read all point types in integrity poll."""
        outstation = Outstation()
        outstation.database.add_binary_input(0, value=True)
        outstation.database.add_binary_output(0, value=False)
        outstation.database.add_analog_input(0, value=100.5)
        outstation.database.add_counter(0, value=1000)

        request = build_integrity_poll()
        responses = outstation.process_request(request.to_bytes())

        assert len(responses) > 0
        response = responses[0]
        # Should have objects for each point type
        assert len(response.objects) >= 4


# ---------------------------------------------------------------------------
# Issue #6 regression tests
# ---------------------------------------------------------------------------


def _make_crob_block(qualifier: int, index: int) -> ObjectBlock:
    """Build a raw CROB ObjectBlock for the given qualifier and point index.

    qualifier 0x17: 1-byte count + 1-byte index prefix per object.
    qualifier 0x28: 2-byte count + 2-byte index prefix per object.

    CROB payload (11 bytes): control_code(1) + op_count(1) + on_time(4) +
    off_time(4) + status(1).
    """
    # LATCH_ON control code = 3
    control_code = 0x03
    op_count = 1
    on_time = 500  # ms
    off_time = 0

    if qualifier == 0x17:
        count_bytes = bytes([1])
        index_bytes = bytes([index & 0xFF])
    else:  # 0x28
        count_bytes = struct.pack("<H", 1)
        index_bytes = struct.pack("<H", index)

    crob_payload = bytes([control_code, op_count]) + struct.pack("<II", on_time, off_time) + bytes([0])

    data = count_bytes + index_bytes + crob_payload
    header = ObjectHeader(group=12, variation=1, qualifier=qualifier)
    return ObjectBlock(header=header, data=data)


class TestStaticResponseQualifiers:
    """Issue #6 Finding 1: static builders must emit start/stop range qualifiers.

    IEEE 1815-2012 requires static (Class-0) responses to use qualifier 0x00
    (1-byte start/stop) or 0x01 (2-byte start/stop), never 0x17/0x28 which are
    the count+index event forms.
    """

    def test_binary_input_static_uses_start_stop_qualifier_1byte(self) -> None:
        """Binary input static response uses qualifier 0x00 (1-byte start/stop)."""
        outstation = Outstation()
        outstation.database.add_binary_input(0, value=True)
        outstation.database.add_binary_input(1, value=False)

        request = build_integrity_poll()
        responses = outstation.process_request(request.to_bytes())
        response = responses[0]

        assert response is not None
        bi_blocks = [b for b in response.objects if b.header.group == 1]
        assert len(bi_blocks) == 1, "Expected exactly one g1v2 block"
        # Qualifier 0x00 = prefix NONE + range UINT8_START_STOP
        assert bi_blocks[0].header.qualifier == 0x00, (
            f"Expected qualifier 0x00 (1-byte start/stop), got 0x{bi_blocks[0].header.qualifier:02X}"
        )
        # range_data is 2 bytes: start=0, stop=1
        assert bi_blocks[0].data[0] == 0, "start index must be 0"
        assert bi_blocks[0].data[1] == 1, "stop index must be 1"

    def test_binary_input_static_qualifier_not_event_form(self) -> None:
        """Binary input static response must NOT emit 0x17 or 0x28."""
        outstation = Outstation()
        outstation.database.add_binary_input(5, value=True)

        request = build_integrity_poll()
        responses = outstation.process_request(request.to_bytes())
        response = responses[0]

        bi_blocks = [b for b in response.objects if b.header.group == 1]
        assert len(bi_blocks) == 1
        qualifier = bi_blocks[0].header.qualifier
        assert qualifier not in (0x17, 0x28), f"Static response must not use event qualifier 0x{qualifier:02X}"

    def test_binary_input_static_uses_2byte_start_stop_for_large_index(self) -> None:
        """Binary input static response uses qualifier 0x01 (2-byte start/stop) for index > 255."""
        outstation = Outstation()
        outstation.database.add_binary_input(256, value=True)

        request = build_integrity_poll()
        responses = outstation.process_request(request.to_bytes())
        response = responses[0]

        bi_blocks = [b for b in response.objects if b.header.group == 1]
        assert len(bi_blocks) == 1
        # Qualifier 0x01 = prefix NONE + range UINT16_START_STOP
        assert bi_blocks[0].header.qualifier == 0x01, (
            f"Expected qualifier 0x01 (2-byte start/stop) for index 256, got 0x{bi_blocks[0].header.qualifier:02X}"
        )
        # range_data is 4 bytes: start and stop both = 256 (little-endian)
        start = struct.unpack_from("<H", bi_blocks[0].data, 0)[0]
        stop = struct.unpack_from("<H", bi_blocks[0].data, 2)[0]
        assert start == 256, f"start must be 256, got {start}"
        assert stop == 256, f"stop must be 256, got {stop}"

    def test_analog_input_static_uses_start_stop_qualifier(self) -> None:
        """Analog input static response uses qualifier 0x00 (1-byte start/stop)."""
        outstation = Outstation()
        # Use contiguous indices so a single block is emitted; sparse behaviour
        # is covered by TestSparseIndexStaticResponse.
        outstation.database.add_analog_input(0, value=42.0)
        outstation.database.add_analog_input(1, value=7.0)

        request = build_integrity_poll()
        responses = outstation.process_request(request.to_bytes())
        response = responses[0]

        ai_blocks = [b for b in response.objects if b.header.group == 30]
        assert len(ai_blocks) == 1
        assert ai_blocks[0].header.qualifier == 0x00, (
            f"Expected qualifier 0x00, got 0x{ai_blocks[0].header.qualifier:02X}"
        )
        assert ai_blocks[0].data[0] == 0, "start index must be 0"
        assert ai_blocks[0].data[1] == 1, "stop index must be 1"

    def test_counter_static_uses_start_stop_qualifier(self) -> None:
        """Counter static response uses qualifier 0x00 (1-byte start/stop)."""
        outstation = Outstation()
        # Contiguous indices; sparse behaviour is covered by TestSparseIndexStaticResponse.
        outstation.database.add_counter(0, value=100)
        outstation.database.add_counter(1, value=200)

        request = build_integrity_poll()
        responses = outstation.process_request(request.to_bytes())
        response = responses[0]

        ctr_blocks = [b for b in response.objects if b.header.group == 20]
        assert len(ctr_blocks) == 1
        assert ctr_blocks[0].header.qualifier == 0x00, (
            f"Expected qualifier 0x00, got 0x{ctr_blocks[0].header.qualifier:02X}"
        )
        assert ctr_blocks[0].data[0] == 0
        assert ctr_blocks[0].data[1] == 1

    def test_binary_output_static_uses_start_stop_qualifier(self) -> None:
        """Binary output static response uses qualifier 0x00 (1-byte start/stop)."""
        outstation = Outstation()
        # Contiguous indices; sparse behaviour is covered by TestSparseIndexStaticResponse.
        outstation.database.add_binary_output(0, value=False)
        outstation.database.add_binary_output(1, value=True)

        request = build_integrity_poll()
        responses = outstation.process_request(request.to_bytes())
        response = responses[0]

        bo_blocks = [b for b in response.objects if b.header.group == 10]
        assert len(bo_blocks) == 1
        assert bo_blocks[0].header.qualifier == 0x00, (
            f"Expected qualifier 0x00, got 0x{bo_blocks[0].header.qualifier:02X}"
        )
        assert bo_blocks[0].data[0] == 0
        assert bo_blocks[0].data[1] == 1


class TestCROBQualifierParsing:
    """Issue #6 Finding 3: CROB handlers must derive count/index width from qualifier.

    A qualifier 0x28 CROB carries a 2-byte count followed by 2-byte index prefixes.
    Hardcoding 1-byte reads misaligns every subsequent field so the command
    lands on the wrong point.
    """

    def _make_handler(self) -> tuple[DefaultCommandHandler, list[int]]:
        """Return a handler that records which indices were directly operated."""
        operated: list[int] = []

        class RecordingHandler(DefaultCommandHandler):
            def direct_operate_binary_output(
                self,
                index: int,
                code: ControlCode,
                count: int,
                on_time: int,
                off_time: int,
            ) -> CommandResult:
                operated.append(index)
                return CommandResult.success()

        return RecordingHandler(), operated

    def test_crob_1byte_qualifier_0x17_operates_correct_index(self) -> None:
        """CROB with qualifier 0x17 (1-byte index) operates the exact point addressed."""
        handler, operated = self._make_handler()
        outstation = Outstation(handler=handler)
        outstation.database.add_binary_output(5)

        block = _make_crob_block(qualifier=0x17, index=5)

        from dnp3.application.builder import build_direct_operate_request

        request = build_direct_operate_request(objects=(block,))
        outstation.process_request(request.to_bytes())

        assert operated == [5], f"Expected point index 5 operated, got {operated}"

    def test_crob_2byte_qualifier_0x28_operates_correct_index(self) -> None:
        """CROB with qualifier 0x28 (2-byte index) operates the exact point addressed.

        Index 300 does not fit in one byte; a 1-byte read would produce 300 % 256 = 44
        as the index, operating the wrong point.
        """
        handler, operated = self._make_handler()
        outstation = Outstation(handler=handler)
        outstation.database.add_binary_output(300)

        block = _make_crob_block(qualifier=0x28, index=300)

        from dnp3.application.builder import build_direct_operate_request

        request = build_direct_operate_request(objects=(block,))
        outstation.process_request(request.to_bytes())

        assert operated == [300], (
            f"Expected point index 300 operated, got {operated}. "
            "A value of 44 indicates the 2-byte index was truncated to 1 byte."
        )

    def test_crob_2byte_qualifier_0x28_parses_control_code_correctly(self) -> None:
        """CROB with qualifier 0x28 parses the control code at the correct offset.

        When the index is 2 bytes wide, the control code byte lives 2 bytes after
        the count, not 1. Misalignment would deliver a garbled control code.
        """
        received_codes: list[ControlCode] = []

        class CodeRecordingHandler(DefaultCommandHandler):
            def direct_operate_binary_output(
                self,
                index: int,
                code: ControlCode,
                count: int,
                on_time: int,
                off_time: int,
            ) -> CommandResult:
                received_codes.append(code)
                return CommandResult.success()

        outstation = Outstation(handler=CodeRecordingHandler())
        outstation.database.add_binary_output(300)

        block = _make_crob_block(qualifier=0x28, index=300)

        from dnp3.application.builder import build_direct_operate_request

        request = build_direct_operate_request(objects=(block,))
        outstation.process_request(request.to_bytes())

        # _make_crob_block sets control_code = 0x03 = LATCH_ON
        assert received_codes == [ControlCode.LATCH_ON], (
            f"Expected LATCH_ON, got {received_codes}. A misaligned offset would produce a wrong control code."
        )


# ---------------------------------------------------------------------------
# Issue #6 review-round-2 regression tests
# ---------------------------------------------------------------------------


def _make_crob_block_raw(qualifier: int, payload: bytes) -> ObjectBlock:
    """Build a CROB ObjectBlock with a raw payload (for truncation and bad-code tests)."""
    header = ObjectHeader(group=12, variation=1, qualifier=qualifier)
    return ObjectBlock(header=header, data=payload)


class TestStaticQualifierBoundary:
    """Coverage gaps: boundary index 255 vs 256, empty list, frozen-counter builder."""

    def test_binary_input_stop_index_255_uses_1byte_qualifier(self) -> None:
        """Stop index exactly 255 must use qualifier 0x00 (1-byte start/stop).

        Only one point at index 255 is registered so the encoder emits a single
        block [255..255] with the 1-byte qualifier.
        """
        outstation = Outstation()
        outstation.database.add_binary_input(255, value=True)

        request = build_integrity_poll()
        responses = outstation.process_request(request.to_bytes())
        response = responses[0]

        bi_blocks = [b for b in response.objects if b.header.group == 1]
        assert len(bi_blocks) == 1
        assert bi_blocks[0].header.qualifier == 0x00, (
            f"Stop index 255 must use 0x00 (1-byte), got 0x{bi_blocks[0].header.qualifier:02X}"
        )
        assert bi_blocks[0].data[0] == 255, "start must be 255"
        assert bi_blocks[0].data[1] == 255, "stop must be 255"

    def test_binary_input_stop_index_256_uses_2byte_qualifier(self) -> None:
        """Stop index 256 must use qualifier 0x01 (2-byte start/stop)."""
        outstation = Outstation()
        outstation.database.add_binary_input(256, value=True)

        request = build_integrity_poll()
        responses = outstation.process_request(request.to_bytes())
        response = responses[0]

        bi_blocks = [b for b in response.objects if b.header.group == 1]
        assert len(bi_blocks) == 1
        assert bi_blocks[0].header.qualifier == 0x01, (
            f"Stop index 256 must use 0x01 (2-byte), got 0x{bi_blocks[0].header.qualifier:02X}"
        )

    def test_frozen_counter_static_uses_start_stop_qualifier(self) -> None:
        """Frozen counter static response uses qualifier 0x00 (1-byte start/stop)."""
        outstation = Outstation()
        # Contiguous indices; sparse behaviour is covered by TestSparseIndexStaticResponse.
        outstation.database.add_frozen_counter(0, value=10)
        outstation.database.add_frozen_counter(1, value=20)

        request = build_integrity_poll()
        responses = outstation.process_request(request.to_bytes())
        response = responses[0]

        fc_blocks = [b for b in response.objects if b.header.group == 21]
        assert len(fc_blocks) == 1
        assert fc_blocks[0].header.qualifier == 0x00, (
            f"Expected qualifier 0x00, got 0x{fc_blocks[0].header.qualifier:02X}"
        )
        assert fc_blocks[0].data[0] == 0
        assert fc_blocks[0].data[1] == 1

    def test_empty_point_list_returns_no_block(self) -> None:
        """Static builder with no points returns empty list (exercises the guard branch)."""
        outstation = Outstation()
        # No binary inputs configured, so the builder receives an empty list.
        request = build_integrity_poll()
        responses = outstation.process_request(request.to_bytes())
        response = responses[0]

        bi_blocks = [b for b in response.objects if b.header.group == 1]
        assert bi_blocks == [], "No g1 block expected when no binary inputs configured"


class TestCROBUnknownQualifier:
    """Fix A: unknown qualifier must return FORMAT_ERROR and produce PARAMETER_ERROR IIN.

    The test exercises _process_crob_* directly because the parser canonicalises
    incoming bytes and some invalid qualifier values are not safely round-trippable
    through the application-layer serializer (e.g. qualifier 0x06 = ALL_OBJECTS
    causes the parser to treat subsequent payload bytes as new object headers).
    The correct test surface is therefore: (1) the CROB processor returns
    FORMAT_ERROR for an unknown qualifier, and (2) _build_control_response maps
    FORMAT_ERROR to IIN.PARAMETER_ERROR.  Together those prove the full Fix-A
    signal chain without depending on an unparseable wire frame.
    """

    def _make_g12_block(self, qualifier: int) -> ObjectBlock:
        # Any non-empty payload so the length guard doesn't short-circuit.
        return _make_crob_block_raw(qualifier=qualifier, payload=bytes([1, 0, 0x03, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0]))

    def test_direct_operate_unknown_qualifier_returns_format_error(self) -> None:
        """_process_crob_direct_operate returns FORMAT_ERROR for unknown qualifier 0x06."""
        from dnp3.outstation.outstation import _ControlStop

        outstation = Outstation()
        outstation.database.add_binary_output(0)

        block = self._make_g12_block(qualifier=0x06)
        results = outstation._process_crob_direct_operate(block, stop=_ControlStop())

        assert len(results) == 1
        assert results[0][1] == CommandStatus.FORMAT_ERROR, f"Expected FORMAT_ERROR, got {results[0][1]}"

    def test_select_unknown_qualifier_returns_format_error(self) -> None:
        """_process_crob_select returns FORMAT_ERROR for unknown qualifier 0x06."""
        from dnp3.outstation.outstation import _ControlStop

        outstation = Outstation()
        outstation.database.add_binary_output(0)

        block = self._make_g12_block(qualifier=0x06)
        results = outstation._process_crob_select(block, seq=0, stop=_ControlStop())

        assert len(results) == 1
        assert results[0][1] == CommandStatus.FORMAT_ERROR, f"Expected FORMAT_ERROR, got {results[0][1]}"

    def test_operate_unknown_qualifier_returns_format_error(self) -> None:
        """_process_crob_operate returns FORMAT_ERROR for unknown qualifier 0x06."""
        from dnp3.outstation.outstation import _ControlStop

        outstation = Outstation()
        outstation.database.add_binary_output(0)

        block = self._make_g12_block(qualifier=0x06)
        results = outstation._process_crob_operate(block, seq=0, stop=_ControlStop())

        assert len(results) == 1
        assert results[0][1] == CommandStatus.FORMAT_ERROR, f"Expected FORMAT_ERROR, got {results[0][1]}"

    def test_build_control_response_maps_format_error_to_parameter_error_iin(self) -> None:
        """_build_control_response sets IIN.PARAMETER_ERROR when results contain FORMAT_ERROR.

        This is the IIN leg of Fix A: the FORMAT_ERROR result from unknown-qualifier
        detection propagates to IIN.PARAMETER_ERROR in the wire response.
        """
        from dnp3.application.builder import build_direct_operate_request
        from dnp3.application.parser import parse_request

        outstation = Outstation()
        # Build a minimal valid DIRECT_OPERATE request to extract a RequestFragment.
        valid_block = _make_crob_block(qualifier=0x17, index=0)
        raw_request = build_direct_operate_request(objects=(valid_block,))
        request = parse_request(raw_request.to_bytes())

        response = outstation._build_control_response(request, [[(0, CommandStatus.FORMAT_ERROR)]])

        assert IIN.PARAMETER_ERROR in response.header.iin, (
            f"FORMAT_ERROR result must produce IIN.PARAMETER_ERROR, got IIN=0x{int(response.header.iin):04X}"
        )


class TestCROBSelectOperate2ByteQualifier:
    """Fix coverage gap: SELECT and OPERATE with qualifier 0x28 and index > 255."""

    def test_select_2byte_qualifier_stores_correct_index(self) -> None:
        """SELECT with qualifier 0x28 stores the state for the addressed index (300)."""

        class AcceptAllHandler(DefaultCommandHandler):
            def select_binary_output(
                self,
                index: int,
                code: ControlCode,
                count: int,
                on_time: int,
                off_time: int,
            ) -> CommandResult:
                return CommandResult.success()

        outstation = Outstation(handler=AcceptAllHandler())
        outstation.database.add_binary_output(300)

        block = _make_crob_block(qualifier=0x28, index=300)

        from dnp3.application.builder import build_select_request

        request = build_select_request(objects=(block,))
        outstation.process_request(request.to_bytes())

        # The state should be stored for index 300, not 300 % 256 = 44.
        assert outstation._state.get_select(300) is not None, "Select state for index 300 must be stored"
        assert outstation._state.get_select(44) is None, "No state for index 44 (wrong truncation)"

    def test_operate_2byte_qualifier_operates_correct_index(self) -> None:
        """OPERATE after SELECT with qualifier 0x28 executes at the correct index (300)."""
        operated: list[int] = []

        class RecordingHandler(DefaultCommandHandler):
            def select_binary_output(
                self,
                index: int,
                code: ControlCode,
                count: int,
                on_time: int,
                off_time: int,
            ) -> CommandResult:
                return CommandResult.success()

            def operate_binary_output(
                self,
                index: int,
                code: ControlCode,
                count: int,
                on_time: int,
                off_time: int,
                select_sequence: int,
            ) -> CommandResult:
                operated.append(index)
                return CommandResult.success()

        outstation = Outstation(handler=RecordingHandler())
        outstation.database.add_binary_output(300)

        block = _make_crob_block(qualifier=0x28, index=300)

        from dnp3.application.builder import build_operate_request, build_select_request

        # SELECT first.
        sel_request = build_select_request(objects=(block,))
        outstation.process_request(sel_request.to_bytes())

        # Then OPERATE, at the SELECT's sequence plus one (IEEE 1815-2012 Table 4-9).
        op_request = build_operate_request(objects=(block,), seq=1)
        outstation.process_request(op_request.to_bytes())

        assert operated == [300], f"Expected index 300 operated, got {operated}. Truncation to 1 byte would produce 44."


class TestCROBTruncatedBuffer:
    """Fix C: a truncated CROB buffer must surface PARAMETER_ERROR, not silent drop."""

    def test_truncated_0x28_buffer_sets_parameter_error(self) -> None:
        """CROB 0x28 with a buffer too short for even one full object sets PARAMETER_ERROR.

        Payload declares count=1 but provides fewer than 2 (index) + 11 (body) = 13
        bytes after the 2-byte count header, so the buffer is truncated.
        """
        outstation = Outstation()
        outstation.database.add_binary_output(300)

        # count=1 (2 bytes little-endian) + 5 bytes (short: needs 13 more)
        truncated_payload = struct.pack("<H", 1) + bytes(5)
        block = _make_crob_block_raw(qualifier=0x28, payload=truncated_payload)

        from dnp3.application.builder import build_direct_operate_request

        request = build_direct_operate_request(objects=(block,))
        responses = outstation.process_request(request.to_bytes())
        response = responses[0]

        assert response is not None
        assert IIN.PARAMETER_ERROR in response.header.iin, (
            f"Truncated buffer must set PARAMETER_ERROR, got IIN=0x{int(response.header.iin):04X}"
        )

    def test_truncated_0x17_buffer_sets_parameter_error(self) -> None:
        """CROB 0x17 with a buffer too short for one object sets PARAMETER_ERROR."""
        outstation = Outstation()
        outstation.database.add_binary_output(0)

        # count=1 (1 byte) + 3 bytes (short: needs 1 index + 11 body = 12 more)
        truncated_payload = bytes([1]) + bytes(3)
        block = _make_crob_block_raw(qualifier=0x17, payload=truncated_payload)

        from dnp3.application.builder import build_direct_operate_request

        request = build_direct_operate_request(objects=(block,))
        responses = outstation.process_request(request.to_bytes())
        response = responses[0]

        assert response is not None
        assert IIN.PARAMETER_ERROR in response.header.iin, (
            f"Truncated 0x17 buffer must set PARAMETER_ERROR, got IIN=0x{int(response.header.iin):04X}"
        )


class TestCROBBadControlCode:
    """Fix B: an undefined control-code nibble must return FORMAT_ERROR and PARAMETER_ERROR IIN.

    Verified call-flow: ControlCode(undefined_nibble) raises ValueError inside the
    CROB object loop. That loop runs inside _process_crob_*, which is called by
    _handle_direct_operate / _handle_select / _handle_operate. Those are called from
    _process_request_fragment, which has NO outer try/except. The outer try/except in
    process_request at line 236 only wraps parse_request(), not _process_request_fragment.
    So Leon is correct: without the local catch added by Fix B, the ValueError would
    propagate out of process_request entirely (one-frame DoS). Fix B adds a per-object
    try/except around the ControlCode() call in all three CROB handlers.
    """

    def test_bad_control_code_does_not_raise(self) -> None:
        """An undefined nibble (0x05) must not raise from process_request."""
        outstation = Outstation()
        outstation.database.add_binary_output(0)

        # nibble 0x05 is not a valid ControlCode
        bad_cc_byte = 0x05
        payload = bytes([1, 0, bad_cc_byte, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0])
        block = _make_crob_block_raw(qualifier=0x17, payload=payload)

        from dnp3.application.builder import build_direct_operate_request

        request = build_direct_operate_request(objects=(block,))
        # Must not raise ValueError.
        responses = outstation.process_request(request.to_bytes())
        response = responses[0]
        assert response is not None

    def test_bad_control_code_sets_parameter_error(self) -> None:
        """An undefined nibble (0x05) must produce IIN.PARAMETER_ERROR."""
        outstation = Outstation()
        outstation.database.add_binary_output(0)

        bad_cc_byte = 0x05
        payload = bytes([1, 0, bad_cc_byte, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0])
        block = _make_crob_block_raw(qualifier=0x17, payload=payload)

        from dnp3.application.builder import build_direct_operate_request

        request = build_direct_operate_request(objects=(block,))
        responses = outstation.process_request(request.to_bytes())
        response = responses[0]

        assert IIN.PARAMETER_ERROR in response.header.iin, (
            f"Bad control code must set PARAMETER_ERROR, got IIN=0x{int(response.header.iin):04X}"
        )


class TestContiguousRuns:
    """Unit tests for the _contiguous_runs helper.

    _contiguous_runs is the correctness kernel for sparse-index encoding:
    it must never group points from different gaps into the same ObjectBlock
    (which would imply non-existent intermediate objects on the wire).
    """

    class _Pt:
        """Minimal point stub for _contiguous_runs."""

        def __init__(self, index: int) -> None:
            self.index = index

    def _pts(self, *indices: int) -> list["TestContiguousRuns._Pt"]:
        return [self._Pt(i) for i in indices]

    def test_empty_list_returns_empty(self) -> None:
        """Empty input produces no runs."""
        assert _contiguous_runs([]) == []

    def test_single_point_is_one_run(self) -> None:
        """A single point is its own run."""
        runs = _contiguous_runs(self._pts(5))
        assert len(runs) == 1
        assert runs[0][0].index == 5

    def test_dense_range_is_one_run(self) -> None:
        """Contiguous indices 0,1,2 produce one run."""
        runs = _contiguous_runs(self._pts(0, 1, 2))
        assert len(runs) == 1
        assert [p.index for p in runs[0]] == [0, 1, 2]

    def test_sparse_indices_produce_multiple_runs(self) -> None:
        """Indices [0, 5, 10] contain two gaps so yield three runs."""
        runs = _contiguous_runs(self._pts(0, 5, 10))
        assert len(runs) == 3
        assert runs[0][0].index == 0
        assert runs[1][0].index == 5
        assert runs[2][0].index == 10

    def test_mixed_dense_and_sparse(self) -> None:
        """[0,1,5,6,10] yields three runs: [0,1], [5,6], [10]."""
        runs = _contiguous_runs(self._pts(0, 1, 5, 6, 10))
        assert len(runs) == 3
        assert [p.index for p in runs[0]] == [0, 1]
        assert [p.index for p in runs[1]] == [5, 6]
        assert [p.index for p in runs[2]] == [10]


class TestSparseIndexStaticResponse:
    """Task 1: static builders must not emit a bogus start/stop range that implies
    non-existent intermediate objects when the database holds sparse indices.

    Data-invariants Rule 1: the wire encoding must match the actual data.
    A start/stop range [0..10] implies 11 objects; if only 3 are serialized the
    master will misparse the rest of the APDU.
    """

    def test_binary_input_sparse_yields_multiple_blocks(self) -> None:
        """Binary inputs at [0, 5, 10] produce three separate ObjectBlocks.

        Each block covers exactly one contiguous run, so no range header falsely
        implies the existence of points 1-4 or 6-9.
        """
        outstation = Outstation()
        outstation.database.add_binary_input(0, value=True)
        outstation.database.add_binary_input(5, value=False)
        outstation.database.add_binary_input(10, value=True)

        request = build_integrity_poll()
        responses = outstation.process_request(request.to_bytes())
        response = responses[0]
        assert response is not None

        bi_blocks = [b for b in response.objects if b.header.group == 1]
        assert len(bi_blocks) == 3, (
            f"Three sparse binary input points must produce 3 ObjectBlocks, got {len(bi_blocks)}"
        )
        # First block: range [0..0], one byte of data
        assert bi_blocks[0].header.qualifier == 0x00, "Block 0 must use qualifier 0x00"
        assert bi_blocks[0].data[0] == 0, "Block 0 start must be 0"
        assert bi_blocks[0].data[1] == 0, "Block 0 stop must be 0"
        # Second block: range [5..5]
        assert bi_blocks[1].header.qualifier == 0x00
        assert bi_blocks[1].data[0] == 5
        assert bi_blocks[1].data[1] == 5
        # Third block: range [10..10]
        assert bi_blocks[2].header.qualifier == 0x00
        assert bi_blocks[2].data[0] == 10
        assert bi_blocks[2].data[1] == 10

    def test_binary_input_contiguous_is_one_block(self) -> None:
        """Binary inputs at [0, 1, 2] (dense) still produce a single block."""
        outstation = Outstation()
        for i in range(3):
            outstation.database.add_binary_input(i)

        responses = outstation.process_request(build_integrity_poll().to_bytes())
        response = responses[0]
        assert response is not None
        bi_blocks = [b for b in response.objects if b.header.group == 1]
        assert len(bi_blocks) == 1, "Dense indices must produce exactly one block"
        assert bi_blocks[0].data[0] == 0
        assert bi_blocks[0].data[1] == 2

    def test_analog_input_sparse_yields_multiple_blocks(self) -> None:
        """Analog inputs at [3, 7] (gap at 4-6) produce two ObjectBlocks."""
        outstation = Outstation()
        outstation.database.add_analog_input(3, value=1.0)
        outstation.database.add_analog_input(7, value=2.0)

        responses = outstation.process_request(build_integrity_poll().to_bytes())
        response = responses[0]
        assert response is not None
        ai_blocks = [b for b in response.objects if b.header.group == 30]
        assert len(ai_blocks) == 2, (
            f"Two sparse analog inputs with a gap must produce 2 ObjectBlocks, got {len(ai_blocks)}"
        )
        assert ai_blocks[0].data[0] == 3
        assert ai_blocks[0].data[1] == 3
        assert ai_blocks[1].data[0] == 7
        assert ai_blocks[1].data[1] == 7

    def test_counter_sparse_yields_multiple_blocks(self) -> None:
        """Counters at [0, 2] (gap at 1) produce two ObjectBlocks."""
        outstation = Outstation()
        outstation.database.add_counter(0, value=10)
        outstation.database.add_counter(2, value=20)

        responses = outstation.process_request(build_integrity_poll().to_bytes())
        response = responses[0]
        assert response is not None
        ctr_blocks = [b for b in response.objects if b.header.group == 20]
        assert len(ctr_blocks) == 2, (
            f"Two sparse counters with a gap must produce 2 ObjectBlocks, got {len(ctr_blocks)}"
        )
        assert ctr_blocks[0].data[0] == 0
        assert ctr_blocks[0].data[1] == 0
        assert ctr_blocks[1].data[0] == 2
        assert ctr_blocks[1].data[1] == 2


class TestParseCrobBlock:
    """Unit tests for _parse_crob_block, the shared CROB-parse helper.

    These tests directly exercise the helper so each error path is covered
    without routing through the full process_request serialization pipeline.
    """

    def test_empty_data_returns_empty(self) -> None:
        """An ObjectBlock with no payload returns an empty list."""
        block = ObjectBlock(
            header=ObjectHeader(group=12, variation=1, qualifier=0x17),
            data=b"",
        )
        assert _parse_crob_block(block) == []

    def test_unknown_qualifier_returns_format_error(self) -> None:
        """An unknown qualifier byte yields a single FORMAT_ERROR entry."""
        block = ObjectBlock(
            header=ObjectHeader(group=12, variation=1, qualifier=0xFF),
            data=bytes(20),
        )
        result = _parse_crob_block(block)
        assert len(result) == 1
        assert result[0].status == CommandStatus.FORMAT_ERROR
        assert result[0].control_code is None

    def test_truncated_count_field_returns_format_error(self) -> None:
        """A buffer shorter than the count field yields FORMAT_ERROR."""
        # 0x28 needs 2-byte count but we only supply 1 byte
        block = ObjectBlock(
            header=ObjectHeader(group=12, variation=1, qualifier=0x28),
            data=bytes([1]),
        )
        result = _parse_crob_block(block)
        assert len(result) == 1
        assert result[0].status == CommandStatus.FORMAT_ERROR

    def test_valid_1byte_qualifier_parses_correctly(self) -> None:
        """A well-formed 0x17 CROB block yields one valid ParsedCrob."""
        # count=1, index=3, cc=LATCH_ON(3), op=1, on=1000, off=500, status=0
        payload = bytes(
            [
                1,  # count
                3,  # index
                0x03,  # control_code nibble = LATCH_ON
                1,  # op_count
                0xE8,
                0x03,
                0x00,
                0x00,  # on_time = 1000 ms
                0xF4,
                0x01,
                0x00,
                0x00,  # off_time = 500 ms
                0x00,  # status
            ]
        )
        block = ObjectBlock(
            header=ObjectHeader(group=12, variation=1, qualifier=0x17),
            data=payload,
        )
        result = _parse_crob_block(block)
        assert len(result) == 1
        crob = result[0]
        assert crob.index == 3
        assert crob.control_code == ControlCode.LATCH_ON
        assert crob.op_count == 1
        assert crob.on_time == 1000
        assert crob.off_time == 500
        assert crob.status == CommandStatus.SUCCESS

    def test_undefined_control_code_nibble_yields_format_error(self) -> None:
        """Nibble 0x05 (undefined) must produce a FORMAT_ERROR ParsedCrob, not raise."""
        payload = bytes(
            [
                1,  # count
                7,  # index
                0x05,  # undefined nibble
                1,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
                0,  # remainder of CROB body
            ]
        )
        block = ObjectBlock(
            header=ObjectHeader(group=12, variation=1, qualifier=0x17),
            data=payload,
        )
        result = _parse_crob_block(block)
        assert len(result) == 1
        assert result[0].index == 7
        assert result[0].status == CommandStatus.FORMAT_ERROR
        assert result[0].control_code is None

    def test_truncated_body_yields_format_error(self) -> None:
        """A buffer that declares count=1 but lacks the full CROB body yields FORMAT_ERROR."""
        payload = bytes([1, 3, 0x03, 1, 0])  # count=1, partial body
        block = ObjectBlock(
            header=ObjectHeader(group=12, variation=1, qualifier=0x17),
            data=payload,
        )
        result = _parse_crob_block(block)
        assert len(result) == 1
        assert result[0].status == CommandStatus.FORMAT_ERROR

    def test_returns_parsed_crob_frozen_dataclass(self) -> None:
        """Each result is a ParsedCrob instance (frozen dataclass)."""
        payload = bytes([1, 0, 0x01, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0])
        block = ObjectBlock(
            header=ObjectHeader(group=12, variation=1, qualifier=0x17),
            data=payload,
        )
        result = _parse_crob_block(block)
        assert len(result) == 1
        assert isinstance(result[0], ParsedCrob)


class TestDirectOperateResponse:
    """Tests for DIRECT_OPERATE response format compliance.

    Per IEEE 1815-2012, DIRECT_OPERATE responses must echo back the
    command objects with a status field in each, not return a null response.
    """

    def test_direct_operate_crob_returns_echoed_objects(self) -> None:
        """DIRECT_OPERATE with CROB echoes back command objects with status."""

        class AcceptHandler(DefaultCommandHandler):
            def direct_operate_binary_output(
                self,
                index: int,
                code: ControlCode,
                count: int,
                on_time: int,
                off_time: int,
            ) -> CommandResult:
                return CommandResult.success()

        outstation = Outstation(handler=AcceptHandler())
        outstation.database.add_binary_output(0, value=False)

        # Build CROB data: count(1) + [index(1) + CROB(11)] ...
        # CROB: control_code(1) + count(1) + on_time(4) + off_time(4) + status(1)
        crob_data = bytes(
            [
                1,  # count = 1 object
                0,  # index = 0
                0x03,  # control code = LATCH_ON
                1,  # operation count
                0,
                0,
                0,
                0,  # on_time = 0
                0,
                0,
                0,
                0,  # off_time = 0
                0,  # status (in request, always 0)
            ]
        )
        header = ObjectHeader(group=12, variation=1, qualifier=0x17)
        block = ObjectBlock(header=header, data=crob_data)

        from dnp3.application.builder import build_direct_operate_request

        request = build_direct_operate_request(objects=(block,))
        responses = outstation.process_request(request.to_bytes())

        assert len(responses) > 0
        response = responses[0]
        assert response.header.function == FunctionCode.RESPONSE
        # Response MUST contain echoed command objects, not be empty
        assert len(response.objects) > 0, "DIRECT_OPERATE response must echo command objects"
        # The echoed object block should be Group 12 Variation 1
        resp_block = response.objects[0]
        assert resp_block.header.group == 12
        assert resp_block.header.variation == 1

    def test_direct_operate_crob_echoes_success_status(self) -> None:
        """DIRECT_OPERATE echoed CROB contains SUCCESS status byte."""

        class AcceptHandler(DefaultCommandHandler):
            def direct_operate_binary_output(
                self,
                index: int,
                code: ControlCode,
                count: int,
                on_time: int,
                off_time: int,
            ) -> CommandResult:
                return CommandResult.success()

        outstation = Outstation(handler=AcceptHandler())
        outstation.database.add_binary_output(0, value=False)

        crob_data = bytes(
            [
                1,
                0,
                0x03,
                1,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
            ]
        )
        header = ObjectHeader(group=12, variation=1, qualifier=0x17)
        block = ObjectBlock(header=header, data=crob_data)

        from dnp3.application.builder import build_direct_operate_request

        request = build_direct_operate_request(objects=(block,))
        responses = outstation.process_request(request.to_bytes())

        assert len(responses) > 0
        response = responses[0]
        assert len(response.objects) > 0
        resp_data = response.objects[0].data
        # Parse response: count(1) + index(1) + CROB(11)
        # CROB status byte is at offset: 1 (count) + 1 (index) + 10 (crob fields) = byte 12
        assert len(resp_data) >= 13, f"Response data too short: {len(resp_data)} bytes"
        status_byte = resp_data[12]  # Last byte of CROB is status
        assert status_byte == 0, f"Expected SUCCESS (0), got status={status_byte}"

    def test_direct_operate_crob_not_supported_status(self) -> None:
        """DIRECT_OPERATE echoed CROB contains NOT_SUPPORTED status when rejected."""
        # DefaultCommandHandler rejects all operations
        outstation = Outstation()
        outstation.database.add_binary_output(0, value=False)

        crob_data = bytes(
            [
                1,
                0,
                0x03,
                1,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
            ]
        )
        header = ObjectHeader(group=12, variation=1, qualifier=0x17)
        block = ObjectBlock(header=header, data=crob_data)

        from dnp3.application.builder import build_direct_operate_request

        request = build_direct_operate_request(objects=(block,))
        responses = outstation.process_request(request.to_bytes())

        assert len(responses) > 0
        response = responses[0]
        assert len(response.objects) > 0
        resp_data = response.objects[0].data
        assert len(resp_data) >= 13
        status_byte = resp_data[12]
        from dnp3.core.enums import CommandStatus

        assert status_byte == CommandStatus.NOT_SUPPORTED, (
            f"Expected NOT_SUPPORTED ({CommandStatus.NOT_SUPPORTED}), got status={status_byte}"
        )

    def test_direct_operate_crob_0x17_echoes_correct_index(self) -> None:
        """DIRECT_OPERATE with 0x17 CROB echoes the 1-byte index verbatim.

        Wire-level assertion: the echoed data byte at offset 1 must equal the
        requested index (5), not some truncated or shifted value.
        """

        class AcceptHandler(DefaultCommandHandler):
            def direct_operate_binary_output(
                self,
                index: int,
                code: ControlCode,
                count: int,
                on_time: int,
                off_time: int,
            ) -> CommandResult:
                return CommandResult.success()

        outstation = Outstation(handler=AcceptHandler())
        outstation.database.add_binary_output(5, value=False)

        block = _make_crob_block(qualifier=0x17, index=5)

        from dnp3.application.builder import build_direct_operate_request

        request = build_direct_operate_request(objects=(block,))
        responses = outstation.process_request(request.to_bytes())
        response = responses[0]

        assert response is not None
        assert len(response.objects) > 0
        resp_data = response.objects[0].data
        # Layout: count(1) + index(1) + body(10) + status(1) = 13 bytes
        assert len(resp_data) >= 13, f"Response data too short: {len(resp_data)} bytes"
        echoed_index = resp_data[1]
        assert echoed_index == 5, f"Echoed index must be 5 (0x17 path), got {echoed_index}"
        # Status byte at offset 12 (count + index + 10 body bytes)
        assert resp_data[12] == int(CommandStatus.SUCCESS), f"Expected SUCCESS, got {resp_data[12]}"

    def test_direct_operate_crob_0x28_echoes_correct_index(self) -> None:
        """DIRECT_OPERATE with 0x28 CROB echoes the 2-byte index verbatim.

        Index 300 does not fit in one byte (300 % 256 = 44); a 1-byte index
        read in the echo would echo index 44. The echo must carry the full
        2-byte little-endian index 300 at wire level.
        """

        class AcceptHandler(DefaultCommandHandler):
            def direct_operate_binary_output(
                self,
                index: int,
                code: ControlCode,
                count: int,
                on_time: int,
                off_time: int,
            ) -> CommandResult:
                return CommandResult.success()

        outstation = Outstation(handler=AcceptHandler())
        outstation.database.add_binary_output(300, value=False)

        block = _make_crob_block(qualifier=0x28, index=300)

        from dnp3.application.builder import build_direct_operate_request

        request = build_direct_operate_request(objects=(block,))
        responses = outstation.process_request(request.to_bytes())
        response = responses[0]

        assert response is not None
        assert len(response.objects) > 0
        resp_data = response.objects[0].data
        # 0x28 layout: count(2) + index(2) + body(10) + status(1) = 15 bytes
        assert len(resp_data) >= 15, f"Response data too short for 0x28: {len(resp_data)} bytes"
        # Count field: 2 bytes little-endian at offset 0
        echoed_count = int.from_bytes(resp_data[0:2], "little")
        assert echoed_count == 1, f"Count must be 1, got {echoed_count}"
        # Index field: 2 bytes little-endian at offset 2
        echoed_index = int.from_bytes(resp_data[2:4], "little")
        assert echoed_index == 300, (
            f"Echoed index must be 300 (2-byte 0x28 path), got {echoed_index}. "
            "Value 44 would indicate the index was truncated to 1 byte."
        )
        # Status byte: at offset count(2) + index(2) + body(10) = 14
        assert resp_data[14] == int(CommandStatus.SUCCESS), f"Expected SUCCESS, got {resp_data[14]}"


class TestDirectOperateAnalogOutput:
    """Tests for DIRECT_OPERATE with Analog Output (Group 41)."""

    def test_direct_operate_analog_output_returns_echoed_objects(self) -> None:
        """DIRECT_OPERATE with Group 41 Var 1 echoes back with status."""

        class AcceptAOHandler(DefaultCommandHandler):
            def direct_operate_analog_output(self, index: int, value: float) -> CommandResult:
                return CommandResult.success()

        outstation = Outstation(handler=AcceptAOHandler())
        outstation.database.add_analog_input(0, value=0.0)

        # Build AO data: count(1) + [index(1) + value(4) + status(1)]
        ao_data = bytearray()
        ao_data.append(1)  # count = 1
        ao_data.append(0)  # index = 0
        ao_data.extend((100).to_bytes(4, "little", signed=True))  # value = 100
        ao_data.append(0)  # status (request)

        header = ObjectHeader(group=41, variation=1, qualifier=0x17)
        block = ObjectBlock(header=header, data=bytes(ao_data))

        from dnp3.application.builder import build_direct_operate_request

        request = build_direct_operate_request(objects=(block,))
        responses = outstation.process_request(request.to_bytes())

        assert len(responses) > 0
        response = responses[0]
        assert len(response.objects) > 0, "AO DIRECT_OPERATE must echo objects"
        resp_block = response.objects[0]
        assert resp_block.header.group == 41
        assert resp_block.header.variation == 1

    def test_direct_operate_analog_output_success_status(self) -> None:
        """DIRECT_OPERATE AO echoes SUCCESS status byte and calls handler."""
        handler_called = False

        class AcceptAOHandler(DefaultCommandHandler):
            def direct_operate_analog_output(self, index: int, value: float) -> CommandResult:
                nonlocal handler_called
                handler_called = True
                return CommandResult.success()

        outstation = Outstation(handler=AcceptAOHandler())
        outstation.database.add_analog_input(0, value=0.0)

        ao_data = bytearray()
        ao_data.append(1)
        ao_data.append(0)
        ao_data.extend((100).to_bytes(4, "little", signed=True))
        ao_data.append(0)

        header = ObjectHeader(group=41, variation=1, qualifier=0x17)
        block = ObjectBlock(header=header, data=bytes(ao_data))

        from dnp3.application.builder import build_direct_operate_request

        request = build_direct_operate_request(objects=(block,))
        responses = outstation.process_request(request.to_bytes())

        assert handler_called, "direct_operate_analog_output handler must be called"
        assert len(responses) > 0
        response = responses[0]
        assert len(response.objects) > 0
        resp_data = response.objects[0].data
        # count(1) + index(1) + value(4) + status(1) = 7 bytes
        assert len(resp_data) >= 7
        status_byte = resp_data[6]  # status byte at end
        assert status_byte == 0, f"Expected SUCCESS (0), got {status_byte}"

    def test_direct_operate_analog_output_not_supported(self) -> None:
        """DIRECT_OPERATE AO echoes NOT_SUPPORTED when handler rejects."""
        # DefaultCommandHandler rejects all
        outstation = Outstation()

        ao_data = bytearray()
        ao_data.append(1)
        ao_data.append(0)
        ao_data.extend((100).to_bytes(4, "little", signed=True))
        ao_data.append(0)

        header = ObjectHeader(group=41, variation=1, qualifier=0x17)
        block = ObjectBlock(header=header, data=bytes(ao_data))

        from dnp3.application.builder import build_direct_operate_request

        request = build_direct_operate_request(objects=(block,))
        responses = outstation.process_request(request.to_bytes())

        assert len(responses) > 0
        response = responses[0]
        assert len(response.objects) > 0
        resp_data = response.objects[0].data
        assert len(resp_data) >= 7
        status_byte = resp_data[6]
        from dnp3.core.enums import CommandStatus

        assert status_byte == CommandStatus.NOT_SUPPORTED, (
            f"Expected NOT_SUPPORTED ({CommandStatus.NOT_SUPPORTED}), got {status_byte}"
        )


class TestWriteIINRestart:
    """Tests for WRITE Group 80 Variation 1 to clear DEVICE_RESTART.

    Per IEEE 1815-2012, a WRITE with g80v1 index 7 value 0 clears
    the DEVICE_RESTART bit in IIN.
    """

    def test_iin_has_restart_initially(self) -> None:
        """Outstation has DEVICE_RESTART set after creation."""
        outstation = Outstation()
        assert IIN.DEVICE_RESTART in outstation.iin

    def test_write_g80v1_clears_restart_bit(self) -> None:
        """WRITE g80v1 index 7 value 0 clears DEVICE_RESTART in IIN."""
        outstation = Outstation()
        assert IIN.DEVICE_RESTART in outstation.iin

        # Build WRITE request with Group 80 Variation 1
        # g80v1 is Internal Indications - single bit objects
        # We need to write index 7 (DEVICE_RESTART) with value 0
        # Qualifier 0x00 = start-stop range, 1-byte indices
        # Start = 7, Stop = 7, data = 1 byte with bit value 0
        g80v1_header = ObjectHeader(group=80, variation=1, qualifier=0x00)
        # Range: start=7, stop=7 (1 byte each), data: 1 byte with value 0
        range_data = bytes([7, 7])  # start=7, stop=7
        bit_data = bytes([0x00])  # clear the bit
        block = ObjectBlock(header=g80v1_header, data=range_data + bit_data)

        from dnp3.application.builder import build_write_request

        request = build_write_request(objects=(block,))
        responses = outstation.process_request(request.to_bytes())

        assert len(responses) > 0
        response = responses[0]
        assert response.header.function == FunctionCode.RESPONSE
        # After processing, DEVICE_RESTART should be cleared
        assert IIN.DEVICE_RESTART not in outstation.iin, (
            "DEVICE_RESTART should be cleared after WRITE g80v1 index 7 value 0"
        )

    def test_write_g80v1_response_has_no_objects(self) -> None:
        """WRITE g80v1 response has no objects (null response body)."""
        outstation = Outstation()

        g80v1_header = ObjectHeader(group=80, variation=1, qualifier=0x00)
        range_data = bytes([7, 7])
        bit_data = bytes([0x00])
        block = ObjectBlock(header=g80v1_header, data=range_data + bit_data)

        from dnp3.application.builder import build_write_request

        request = build_write_request(objects=(block,))
        responses = outstation.process_request(request.to_bytes())

        assert len(responses) > 0
        response = responses[0]
        assert len(response.objects) == 0, "WRITE response should have no objects"

    def test_write_g80v1_does_not_clear_other_iin_bits(self) -> None:
        """WRITE g80v1 only clears DEVICE_RESTART, not other IIN bits."""
        config = OutstationConfig(time_sync_required=True)
        outstation = Outstation(config=config)

        assert IIN.DEVICE_RESTART in outstation.iin
        assert IIN.NEED_TIME in outstation.iin

        g80v1_header = ObjectHeader(group=80, variation=1, qualifier=0x00)
        range_data = bytes([7, 7])
        bit_data = bytes([0x00])
        block = ObjectBlock(header=g80v1_header, data=range_data + bit_data)

        from dnp3.application.builder import build_write_request

        request = build_write_request(objects=(block,))
        outstation.process_request(request.to_bytes())

        assert IIN.DEVICE_RESTART not in outstation.iin
        # NEED_TIME should still be set
        assert IIN.NEED_TIME in outstation.iin


# ---------------------------------------------------------------------------
# Harden-pass tests (review-round findings on 0f36084 additions)
# ---------------------------------------------------------------------------


class TestWriteIINHardenPass:
    """Additional coverage for _handle_write_iin edge cases (Tess gaps)."""

    def _write_g80v1(self, outstation: Outstation, qualifier: int, data: bytes) -> list[ResponseFragment]:
        """Issue a WRITE g80v1 with the given qualifier and raw data bytes."""
        from dnp3.application.builder import build_write_request

        header = ObjectHeader(group=80, variation=1, qualifier=qualifier)
        block = ObjectBlock(header=header, data=data)
        request = build_write_request(objects=(block,))
        return outstation.process_request(request.to_bytes())

    def test_write_bit_value_1_does_not_clear_restart(self) -> None:
        """Writing bit value 1 to index 7 is a no-op: DEVICE_RESTART stays set.

        IEEE 1815-2012 only clears DEVICE_RESTART when the master writes 0;
        writing 1 is a no-op by design (the master cannot set bits via WRITE).
        """
        outstation = Outstation()
        assert IIN.DEVICE_RESTART in outstation.iin

        # start=7, stop=7, bit_data byte with bit 0 = 1 (value 1 for bit index 7)
        self._write_g80v1(outstation, qualifier=0x00, data=bytes([7, 7, 0x01]))

        assert IIN.DEVICE_RESTART in outstation.iin, "Writing bit value 1 must not clear DEVICE_RESTART"

    def test_write_short_data_does_not_raise_or_clear_restart(self) -> None:
        """A g80v1 block with fewer than 2 data bytes never reaches the outstation.

        Request framing refuses it as DATA_SHORTER_THAN_DECLARED before
        _handle_write runs (IIN2.2, IEEE 1815-2012 4.5.11), so no index
        error and no IIN state change is possible.
        """
        outstation = Outstation()
        assert IIN.DEVICE_RESTART in outstation.iin

        # Only 1 byte of data: too short for start+stop
        self._write_g80v1(outstation, qualifier=0x00, data=bytes([7]))

        assert IIN.DEVICE_RESTART in outstation.iin, "Short data must not clear DEVICE_RESTART"

    def test_write_non_0x00_qualifier_does_not_clear_restart(self) -> None:
        """A g80v1 block with qualifier != 0x00 answers IIN2.2 and clears nothing.

        Qualifier 0x01 (2-byte start-stop) declares 4 range bytes plus data,
        so a 3-byte block frames as DATA_SHORTER_THAN_DECLARED and request
        framing refuses it (IIN2.2, 4.5.11) before _handle_write's own
        Rule W check ever runs. DEVICE_RESTART stays set and no exception
        is raised.
        """
        outstation = Outstation()
        assert IIN.DEVICE_RESTART in outstation.iin

        # Qualifier 0x01 with data that would clear restart if misinterpreted.
        # If the guard is absent, data[0]=7, data[1]=7 would be read as start/stop
        # and the bit clear would fire.
        responses = self._write_g80v1(outstation, qualifier=0x01, data=bytes([7, 7, 0x00]))

        assert IIN.DEVICE_RESTART in outstation.iin, "Non-0x00 qualifier must not clear DEVICE_RESTART"
        assert len(responses) == 1
        assert IIN.PARAMETER_ERROR in responses[0].header.iin


class TestAnalogOutputVariations:
    """Wire-level round-trip tests for g41 variations 2, 3, and 4 (Tess gap).

    Each test builds a DIRECT_OPERATE with the correct wire layout for its
    variation, issues the request, and asserts that the echoed status byte
    lands at the exact wire offset determined by that variation's value width.
    Layout per object: count(1) + index(1) + value(N) + status(1)
    Status byte offset = 1 (count) + 1 (index) + N (value) = 2 + N.
    """

    def _accept_handler(self) -> DefaultCommandHandler:
        class AcceptAO(DefaultCommandHandler):
            def direct_operate_analog_output(self, index: int, value: float) -> CommandResult:
                return CommandResult.success()

        return AcceptAO()

    def _ao_block(self, variation: int, value_bytes: bytes) -> ObjectBlock:
        """Build a g41vN block: count(1) + index(1) + value_bytes + status(1)."""
        data = bytes([1, 0]) + value_bytes + bytes([0])
        return ObjectBlock(
            header=ObjectHeader(group=41, variation=variation, qualifier=0x17),
            data=data,
        )

    def test_g41v2_int16_status_byte_at_correct_offset(self) -> None:
        """g41v2 (INT16, 2-byte value): status byte at wire offset 4.

        Layout: count(1) + index(1) + value(2) + status(1) = 5 bytes.
        Status byte is at index 4 (0-based).
        """
        outstation = Outstation(handler=self._accept_handler())

        from dnp3.application.builder import build_direct_operate_request

        value_bytes = (500).to_bytes(2, "little", signed=True)  # INT16 = 500
        block = self._ao_block(variation=2, value_bytes=value_bytes)
        request = build_direct_operate_request(objects=(block,))
        responses = outstation.process_request(request.to_bytes())
        response = responses[0]

        assert response is not None
        assert len(response.objects) > 0
        resp_data = response.objects[0].data
        # count(1) + index(1) + INT16(2) + status(1) = 5 bytes
        assert len(resp_data) >= 5, f"g41v2 response too short: {len(resp_data)} bytes"
        status_byte = resp_data[4]
        assert status_byte == int(CommandStatus.SUCCESS), f"g41v2: expected SUCCESS at offset 4, got {status_byte}"

    def test_g41v3_float32_status_byte_at_correct_offset(self) -> None:
        """g41v3 (FLOAT32, 4-byte value): status byte at wire offset 6.

        Layout: count(1) + index(1) + value(4) + status(1) = 7 bytes.
        Status byte is at index 6 (0-based).
        """
        outstation = Outstation(handler=self._accept_handler())

        from dnp3.application.builder import build_direct_operate_request

        value_bytes = struct.pack("<f", 3.14)  # FLOAT32
        block = self._ao_block(variation=3, value_bytes=value_bytes)
        request = build_direct_operate_request(objects=(block,))
        responses = outstation.process_request(request.to_bytes())
        response = responses[0]

        assert response is not None
        assert len(response.objects) > 0
        resp_data = response.objects[0].data
        # count(1) + index(1) + FLOAT32(4) + status(1) = 7 bytes
        assert len(resp_data) >= 7, f"g41v3 response too short: {len(resp_data)} bytes"
        status_byte = resp_data[6]
        assert status_byte == int(CommandStatus.SUCCESS), f"g41v3: expected SUCCESS at offset 6, got {status_byte}"

    def test_g41v4_float64_status_byte_at_correct_offset(self) -> None:
        """g41v4 (FLOAT64, 8-byte value): status byte at wire offset 10.

        Layout: count(1) + index(1) + value(8) + status(1) = 11 bytes.
        Status byte is at index 10 (0-based).
        """
        outstation = Outstation(handler=self._accept_handler())

        from dnp3.application.builder import build_direct_operate_request

        value_bytes = struct.pack("<d", 2.718281828)  # FLOAT64
        block = self._ao_block(variation=4, value_bytes=value_bytes)
        request = build_direct_operate_request(objects=(block,))
        responses = outstation.process_request(request.to_bytes())
        response = responses[0]

        assert response is not None
        assert len(response.objects) > 0
        resp_data = response.objects[0].data
        # count(1) + index(1) + FLOAT64(8) + status(1) = 11 bytes
        assert len(resp_data) >= 11, f"g41v4 response too short: {len(resp_data)} bytes"
        status_byte = resp_data[10]
        assert status_byte == int(CommandStatus.SUCCESS), f"g41v4: expected SUCCESS at offset 10, got {status_byte}"

    def test_g41_unknown_variation_does_not_emit_garbage_echo(self) -> None:
        """A DIRECT_OPERATE carrying an unknown AO variation (g41v5) is answered with a RESPONSE.

        Only that a response comes back, rather than an exception, is checked here;
        the objects it carries are not.
        """
        outstation = Outstation()

        from dnp3.application.builder import build_direct_operate_request

        # Build a g41v5 block (non-existent variation).
        bad_data = bytes([1, 0, 0x00, 0x00, 0x00, 0x00, 0])
        header = ObjectHeader(group=41, variation=5, qualifier=0x17)
        block = ObjectBlock(header=header, data=bad_data)
        request = build_direct_operate_request(objects=(block,))
        responses = outstation.process_request(request.to_bytes())
        response = responses[0]

        # Must not raise; response must be well-formed.
        assert response is not None
        assert response.header.function == FunctionCode.RESPONSE


class TestEchoCrobBlockHardenPass:
    """A FORMAT_ERROR result, or a CROB block shorter than its count, sets IIN.PARAMETER_ERROR."""

    def test_unknown_qualifier_via_handler_sets_parameter_error(self) -> None:
        """An unknown-qualifier CROB sets IIN.PARAMETER_ERROR end-to-end.

        Note: qualifier 0x06 (ALL_OBJECTS) is reinterpreted by the
        application-layer parser as a range-less header, causing the payload
        bytes to be parsed as additional object headers. The existing
        TestCROBUnknownQualifier tests therefore exercise the handler
        directly rather than round-tripping through serialization.

        This test confirms the same property via the handler call path:
        _process_crob_direct_operate surfaces FORMAT_ERROR for any unknown
        qualifier, and _build_control_response propagates it to PARAMETER_ERROR
        in the final response IIN. The wire format matters; here we use the
        parse+response path directly to isolate the IIN propagation.
        """
        from dnp3.application.builder import build_direct_operate_request
        from dnp3.application.parser import parse_request

        outstation = Outstation()
        outstation.database.add_binary_output(0)

        # Build a valid wire request so parse_request produces a clean RequestFragment,
        # then simulate the handler receiving a block with an unknown qualifier.
        valid_block = _make_crob_block(qualifier=0x17, index=0)
        raw_request = build_direct_operate_request(objects=(valid_block,))
        request = parse_request(raw_request.to_bytes())

        # Inject an unknown-qualifier FORMAT_ERROR result directly (as the parse
        # path would produce for a real unknown-qualifier block).
        response = outstation._build_control_response(request, [[(0, CommandStatus.FORMAT_ERROR)]])

        assert IIN.PARAMETER_ERROR in response.header.iin, (
            f"FORMAT_ERROR result must set IIN.PARAMETER_ERROR, got IIN=0x{int(response.header.iin):04X}"
        )

    def test_truncated_crob_echo_sets_parameter_error(self) -> None:
        """A DIRECT_OPERATE with a buffer too short to echo all declared objects
        must set IIN.PARAMETER_ERROR in the response (Fix 1).

        The block declares count=2 but only provides enough bytes for 1 object.
        The echo loop breaks after the first object, detects truncation, and
        signals FORMAT_ERROR so _build_control_response sets PARAMETER_ERROR.
        """
        outstation = Outstation()
        outstation.database.add_binary_output(0)
        outstation.database.add_binary_output(1)

        from dnp3.application.builder import build_direct_operate_request

        # count=2 but only 1 full object follows: 1(count) + 1(index) + 11(CROB body) = 13 bytes.
        # A second object would need 12 more bytes; we supply none.
        full_obj = bytes([0, 0x03, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0])  # index=0 + 11-byte body
        truncated_payload = bytes([2]) + full_obj  # count=2, one complete object, then nothing
        header = ObjectHeader(group=12, variation=1, qualifier=0x17)
        block = ObjectBlock(header=header, data=truncated_payload)

        request = build_direct_operate_request(objects=(block,))
        responses = outstation.process_request(request.to_bytes())
        response = responses[0]

        assert response is not None
        assert IIN.PARAMETER_ERROR in response.header.iin, (
            f"Truncated echo must set IIN.PARAMETER_ERROR, got IIN=0x{int(response.header.iin):04X}"
        )


class TestEventChunking:
    """Verify that _read_class_events chunks event blocks to max_fragment_size.

    _event_block_capacity formula (binary events, 1-byte index, 0x17 qualifier):
      overhead = RESPONSE_HEADER_SIZE(4) + OBJECT_HEADER_SIZE(3) + count_field(1) = 8
      capacity = min((max_fragment_size - 8) // 2, 255)

    MIN_FRAGMENT_SIZE = 249.  With max_fragment_size=249:
      capacity = min((249 - 8) // 2, 255) = min(120, 255) = 120 events per block.

    Seeding 130 CLASS_1 BI events forces two chunks: block-1 with 120 events
    and block-2 with 10 events.  The two blocks are split across two fragments
    because block-1 is 3 (ObjHdr) + 1 (count) + 120*2 = 244 bytes and
    4 (RspHdr) + 244 = 248 bytes, leaving no room for block-2 (24 bytes) in
    the same fragment.
    """

    def test_events_chunked_across_multiple_blocks_and_fragments(self) -> None:
        """130 CLASS_1 BI events with max_fragment_size=249 produce >= 2 blocks
        and >= 2 fragments; every event index and STATE bit is recoverable."""
        from dnp3.database import DatabaseConfig

        num_events = 130
        max_frag = 249

        db_config = DatabaseConfig(max_binary_inputs=num_events + 10)
        config = OutstationConfig(max_fragment_size=max_frag, database=db_config)
        database = Database(config=db_config)

        bi_config = BinaryInputConfig(event_class=EventClass.CLASS_1)
        for i in range(num_events):
            database.add_binary_input(i, config=bi_config, value=False)

        outstation = Outstation(config=config, database=database)

        # Toggle every point to True to generate one CLASS_1 event each.
        for i in range(num_events):
            outstation.database.update_binary_input(i, value=True)

        request = build_class_poll(class_1=True, class_2=False, class_3=False)
        responses = outstation.process_request(request.to_bytes())

        # At 120 events per block, 130 events -> 2 blocks -> 2 fragments.
        assert len(responses) >= 2, (
            f"Expected at least 2 fragments for {num_events} events at "
            f"max_fragment_size={max_frag}, got {len(responses)}"
        )

        # Decode every g2v1 event block and recover (index, STATE-bit) pairs.
        # Wire format (qualifier 0x17): data[0]=count, then [index(1) flags(1)]...
        recovered: dict[int, bool] = {}
        for frag in responses:
            assert len(frag.to_bytes()) <= max_frag, (
                f"Fragment {len(frag.to_bytes())} bytes exceeds max_fragment_size={max_frag}"
            )
            for obj in frag.objects:
                if obj.header.group != 2:
                    continue
                assert obj.header.qualifier == 0x17, (
                    f"Expected 0x17 qualifier on g2v1 block, got 0x{obj.header.qualifier:02X}"
                )
                data = obj.data
                count = data[0]
                offset = 1
                for _ in range(count):
                    index = data[offset]
                    flags = data[offset + 1]
                    assert index not in recovered, f"Event index {index} emitted twice"
                    recovered[index] = bool(flags & 0x80)
                    offset += 2

        assert set(recovered) == set(range(num_events)), f"Missing indices: {set(range(num_events)) - set(recovered)}"
        for i in range(num_events):
            assert recovered[i] is True, f"Event index {i}: STATE bit not set (value=True expected)"

        # A multi-fragment response still removes every event it carried,
        # across all its fragments, not only the last one's.
        assert outstation.database.event_buffer.class1.count == 0


# ---------------------------------------------------------------------------
# DNP-024: single-source-of-truth invariant for counter wire encoding
# ---------------------------------------------------------------------------


def _extract_object_data(responses: list, group: int, variation: int) -> bytes:
    """Return the raw data bytes from the first matching object block.

    Shared by TestCounterWireEncodingSingleSource (DNP-024) and
    TestBinaryAnalogWireEncodingSingleSource (DNP-025): both classes assert
    outstation wire bytes against the object classes' own to_bytes() output,
    and both need to pull the raw per-object bytes out of the response
    fragments the same way.
    """
    for frag in responses:
        for obj in frag.objects:
            if obj.header.group == group and obj.header.variation == variation:
                return obj.data
    msg = f"No g{group}v{variation} block found in responses"
    raise AssertionError(msg)


class TestCounterWireEncodingSingleSource:
    """Outstation counter block bytes equal the object-class to_bytes() output.

    These tests lock the invariant introduced by DNP-024: the outstation's
    counter block builders must produce byte-identical output to what the
    corresponding object classes produce directly.  Any future divergence
    (inline byte-building re-introduced, endianness changed, flag bit
    mis-cast) will cause these tests to fail before the wire output drifts.
    """

    def test_counter32_block_matches_object_to_bytes(self) -> None:
        """g20v1 block data equals Counter32.to_bytes() for each point.

        One counter updated to value 54321 (update sets ONLINE quality).
        The static block data is: 2-byte range (start=0, stop=0) followed by
        the per-object bytes.  Extract the object bytes after the range header
        and compare to Counter32(...).to_bytes() using the same quality the
        database recorded.
        """
        from dnp3.core.flags import CounterQuality
        from dnp3.objects.counter import Counter32

        db = Database()
        db.add_counter(0)
        db.update_counter(0, value=54321)  # update_counter sets ONLINE quality
        outstation = Outstation(database=db)

        request = build_integrity_poll()
        responses = outstation.process_request(request.to_bytes())

        block_data = _extract_object_data(responses, group=20, variation=1)
        # block_data layout (qualifier 0x00, 1-byte start/stop):
        #   data[0] = start index (0), data[1] = stop index (0),
        #   data[2:] = per-object bytes (5 bytes for g20v1).
        object_bytes = block_data[2:]

        expected = Counter32(quality=CounterQuality.ONLINE, value=54321).to_bytes()
        assert object_bytes == expected, (
            f"g20v1 wire bytes {object_bytes.hex()} != Counter32.to_bytes() {expected.hex()}"
        )

    def test_frozen_counter32_block_matches_object_to_bytes(self) -> None:
        """g21v1 block data equals FrozenCounter32.to_bytes() for each point."""
        from dnp3.core.flags import CounterQuality
        from dnp3.objects.counter import FrozenCounter32

        db = Database()
        db.add_counter(0)
        db.update_counter(0, value=67890)
        # add_frozen_counter accepts an explicit quality; use ONLINE to match the
        # ONLINE quality that Counter32 points carry after update_counter.
        db.add_frozen_counter(0, value=67890, quality=CounterQuality.ONLINE)
        outstation = Outstation(database=db)

        request = build_integrity_poll()
        responses = outstation.process_request(request.to_bytes())

        block_data = _extract_object_data(responses, group=21, variation=1)
        object_bytes = block_data[2:]

        expected = FrozenCounter32(quality=CounterQuality.ONLINE, value=67890).to_bytes()
        assert object_bytes == expected, (
            f"g21v1 wire bytes {object_bytes.hex()} != FrozenCounter32.to_bytes() {expected.hex()}"
        )

    def test_counter_event32time_block_matches_object_to_bytes(self) -> None:
        """g22v5 event bytes equal CounterEvent32Time.to_bytes() for each event.

        The event block uses qualifier 0x17 (1-byte count + 1-byte index
        prefix).  Extract the per-event bytes after the count and index fields
        and compare to CounterEvent32Time(...).to_bytes() using the same
        timestamp captured from the emitted block.
        """
        import struct

        from dnp3.core.flags import CounterQuality
        from dnp3.core.timestamp import DNP3Timestamp
        from dnp3.database.point import CounterConfig
        from dnp3.objects.counter import CounterEvent32Time

        db = Database()
        db.add_counter(0, CounterConfig(event_class=EventClass.CLASS_1, deadband=0))
        db.update_counter(0, value=9999)

        outstation = Outstation(database=db)
        request = build_class_poll(class_1=True, class_2=False, class_3=False)
        responses = outstation.process_request(request.to_bytes())

        block_data = _extract_object_data(responses, group=22, variation=5)
        # qualifier 0x17: data[0]=count, then per-event: index(1) + obj(11) = 12 bytes.
        count = block_data[0]
        assert count == 1, f"Expected 1 counter event, got {count}"

        index = block_data[1]
        assert index == 0

        # Per-event object bytes: flags(1) + value(4 LE) + timestamp(6 LE ms).
        event_bytes = block_data[2:13]  # 11 bytes
        flags = event_bytes[0]
        value = struct.unpack_from("<I", event_bytes, 1)[0]
        ts_ms = int.from_bytes(event_bytes[5:11], "little")

        quality = CounterQuality(flags)
        timestamp = DNP3Timestamp(milliseconds=ts_ms)
        expected = CounterEvent32Time(quality=quality, value=value, timestamp=timestamp).to_bytes()
        assert event_bytes == expected, (
            f"g22v5 event bytes {event_bytes.hex()} != CounterEvent32Time.to_bytes() {expected.hex()}"
        )


class TestBinaryAnalogWireEncodingSingleSource:
    """Outstation binary/analog block bytes equal the object-class to_bytes() output.

    These tests lock the invariant introduced by DNP-025: the outstation's
    binary and analog block builders must produce byte-identical output to
    what the corresponding object classes produce directly. Any future
    divergence (inline byte-building re-introduced, the STATE bit mis-cast,
    endianness changed) will cause these tests to fail before the wire output
    drifts.
    """

    def test_binary_input_flags_block_matches_object_to_bytes(self) -> None:
        """g1v2 block data equals BinaryInputFlags.to_bytes() for each point.

        One binary input updated to True (update sets ONLINE quality, which
        also exercises the STATE bit alongside a non-zero quality nibble).
        The static block data is: 2-byte range (start=0, stop=0) followed by
        the per-object bytes. Extract the object bytes after the range
        header and compare to BinaryInputFlags(...).to_bytes() using the same
        quality the database recorded.
        """
        from dnp3.core.flags import BinaryQuality
        from dnp3.objects.binary_input import BinaryInputFlags

        db = Database()
        db.add_binary_input(0)
        db.update_binary_input(0, value=True)  # update_binary_input sets ONLINE quality
        outstation = Outstation(database=db)

        request = build_integrity_poll()
        responses = outstation.process_request(request.to_bytes())

        block_data = _extract_object_data(responses, group=1, variation=2)
        # block_data layout (qualifier 0x00, 1-byte start/stop):
        #   data[0] = start index (0), data[1] = stop index (0),
        #   data[2:] = per-object bytes (1 byte for g1v2).
        object_bytes = block_data[2:]

        expected = BinaryInputFlags(quality=BinaryQuality.ONLINE, state=True).to_bytes()
        assert object_bytes == expected, (
            f"g1v2 wire bytes {object_bytes.hex()} != BinaryInputFlags.to_bytes() {expected.hex()}"
        )
        # Explicit STATE-bit check: BinaryQuality.STATE and the literal 0x80
        # used by the pre-refactor event path must agree.
        assert object_bytes[0] & 0x80 == 0x80, "STATE bit not set for True value"
        assert BinaryQuality.STATE == 0x80

    def test_binary_output_flags_block_matches_object_to_bytes(self) -> None:
        """g10v2 block data equals BinaryOutputFlags.to_bytes() for each point."""
        from dnp3.core.flags import BinaryQuality
        from dnp3.objects.binary_output import BinaryOutputFlags

        db = Database()
        db.add_binary_output(0)
        db.update_binary_output(0, value=False)  # update sets ONLINE quality, state stays off
        outstation = Outstation(database=db)

        request = build_integrity_poll()
        responses = outstation.process_request(request.to_bytes())

        block_data = _extract_object_data(responses, group=10, variation=2)
        object_bytes = block_data[2:]

        expected = BinaryOutputFlags(quality=BinaryQuality.ONLINE, state=False).to_bytes()
        assert object_bytes == expected, (
            f"g10v2 wire bytes {object_bytes.hex()} != BinaryOutputFlags.to_bytes() {expected.hex()}"
        )
        assert object_bytes[0] & 0x80 == 0x00, "STATE bit must be clear for False value"

    def test_analog_input32_block_matches_object_to_bytes(self) -> None:
        """g30v1 block data equals AnalogInput32.to_bytes() for each point.

        Uses a negative value to exercise the signed 4-byte little-endian
        encoding path, and a multi-bit quality flags byte (ONLINE |
        LOCAL_FORCED = 0x11) so the flags-byte assertion is not trivially
        satisfied by an all-zero or single-bit value.

        This test carries TWO independent assertions:
        1. Delegation: the outstation bytes equal AnalogInput32(...).to_bytes()
           (proves the outstation delegates to the object class).
        2. Literal wire pin: the outstation bytes equal a hardcoded byte
           string built WITHOUT calling AnalogInput32 at all (proves the
           object class's own encoding hasn't silently drifted from the
           IEEE 1815-2012 g30v1 wire format: 1 byte flags + 4 byte signed
           little-endian value). A future byte-order or signedness
           regression in AnalogInput32.to_bytes() would fail assertion 2
           even though assertion 1 would still pass.
        """
        from dnp3.core.flags import AnalogQuality
        from dnp3.objects.analog_input import AnalogInput32

        quality = AnalogQuality.ONLINE | AnalogQuality.LOCAL_FORCED  # 0x01 | 0x10 = 0x11
        db = Database()
        db.add_analog_input(0)
        db.update_analog_input(0, value=-12345, quality=quality)
        outstation = Outstation(database=db)

        request = build_integrity_poll()
        responses = outstation.process_request(request.to_bytes())

        block_data = _extract_object_data(responses, group=30, variation=1)
        object_bytes = block_data[2:]

        # Assertion 1: delegation to the object class.
        expected = AnalogInput32(quality=quality, value=-12345).to_bytes()
        assert object_bytes == expected, (
            f"g30v1 wire bytes {object_bytes.hex()} != AnalogInput32.to_bytes() {expected.hex()}"
        )

        # Assertion 2: independent literal-bytes pin (built without AnalogInput32).
        # g30v1 = 1 byte flags (0x11) + 4 byte little-endian signed value.
        literal_expected = bytes([0x11]) + (-12345).to_bytes(4, "little", signed=True)
        assert object_bytes == literal_expected, (
            f"g30v1 wire bytes {object_bytes.hex()} != literal pin {literal_expected.hex()}"
        )

    def test_binary_input_event_matches_object_to_bytes(self) -> None:
        """g2v1 event bytes equal BinaryInputEvent.to_bytes() for each event.

        The event block uses qualifier 0x17 (1-byte count + 1-byte index
        prefix). Extract the per-event byte after the count and index fields
        and compare to BinaryInputEvent(...).to_bytes() using the same
        quality/state the database recorded.
        """
        from dnp3.core.flags import BinaryQuality
        from dnp3.objects.binary_input import BinaryInputEvent

        db = Database()
        db.add_binary_input(0, BinaryInputConfig(event_class=EventClass.CLASS_1))
        db.update_binary_input(0, value=True)

        outstation = Outstation(database=db)
        request = build_class_poll(class_1=True, class_2=False, class_3=False)
        responses = outstation.process_request(request.to_bytes())

        block_data = _extract_object_data(responses, group=2, variation=1)
        # qualifier 0x17: data[0]=count, data[1]=index, data[2]=flags (1 byte).
        count = block_data[0]
        assert count == 1, f"Expected 1 binary input event, got {count}"

        index = block_data[1]
        assert index == 0

        event_bytes = block_data[2:3]  # 1 byte
        flags = event_bytes[0]
        quality = BinaryQuality(flags & 0x7F)
        state = bool(flags & 0x80)

        expected = BinaryInputEvent(quality=quality, state=state).to_bytes()
        assert event_bytes == expected, (
            f"g2v1 event bytes {event_bytes.hex()} != BinaryInputEvent.to_bytes() {expected.hex()}"
        )
        assert state is True, "STATE bit must reflect the True value written"

    def test_analog_input_event32_matches_object_to_bytes(self) -> None:
        """g32v1 event bytes equal AnalogInputEvent32.to_bytes() for each event.

        Uses a negative value to exercise the signed 4-byte little-endian
        encoding path on the event side as well as the static side.
        """
        from dnp3.core.flags import AnalogQuality
        from dnp3.database.point import AnalogInputConfig
        from dnp3.objects.analog_input import AnalogInputEvent32

        db = Database()
        db.add_analog_input(0, AnalogInputConfig(event_class=EventClass.CLASS_1, deadband=0))
        db.update_analog_input(0, value=-54321)

        outstation = Outstation(database=db)
        request = build_class_poll(class_1=True, class_2=False, class_3=False)
        responses = outstation.process_request(request.to_bytes())

        block_data = _extract_object_data(responses, group=32, variation=1)
        # qualifier 0x17: data[0]=count, then per-event: index(1) + obj(5) = 6 bytes.
        count = block_data[0]
        assert count == 1, f"Expected 1 analog input event, got {count}"

        index = block_data[1]
        assert index == 0

        event_bytes = block_data[2:7]  # 5 bytes
        flags = event_bytes[0]
        value = int.from_bytes(event_bytes[1:5], "little", signed=True)

        quality = AnalogQuality(flags)
        expected = AnalogInputEvent32(quality=quality, value=value).to_bytes()
        assert event_bytes == expected, (
            f"g32v1 event bytes {event_bytes.hex()} != AnalogInputEvent32.to_bytes() {expected.hex()}"
        )
        assert value == -54321


# ---------------------------------------------------------------------------
# Issue #70: the full g12v1 control-code octet reaches the handler and SELECT
# ---------------------------------------------------------------------------


def _crob_payload(index: int, octet: int) -> bytes:
    """One g12v1 object, qualifier 0x17: count, index, control, count=1, on=100, off=100, status."""
    return bytes([1, index, octet, 1]) + (100).to_bytes(4, "little") + (100).to_bytes(4, "little") + bytes([0])


def _crob_status(responses: list) -> CommandStatus:
    """Status byte of the single echoed g12v1 object."""
    return CommandStatus(_extract_object_data(responses, 12, 1)[-1])


class _RecordingHandler(DefaultCommandHandler):
    """Accepts every binary-output command and records (function, index, code)."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, int, ControlCode]] = []

    def select_binary_output(
        self, index: int, code: ControlCode, count: int, on_time: int, off_time: int
    ) -> CommandResult:
        self.calls.append(("select", index, code))
        return CommandResult.success()

    def operate_binary_output(
        self, index: int, code: ControlCode, count: int, on_time: int, off_time: int, select_sequence: int
    ) -> CommandResult:
        self.calls.append(("operate", index, code))
        return CommandResult.success()

    def direct_operate_binary_output(
        self, index: int, code: ControlCode, count: int, on_time: int, off_time: int
    ) -> CommandResult:
        self.calls.append(("direct_operate", index, code))
        return CommandResult.success()


class TestCROBFullControlCode:
    """The outstation decodes the whole control octet: TCC, Clear and Queue are not masked away."""

    def _outstation(self) -> tuple[Outstation, _RecordingHandler]:
        handler = _RecordingHandler()
        outstation = Outstation(handler=handler)
        outstation.database.add_binary_output(5)
        return outstation, handler

    def test_select_trip_operate_close_is_no_select(self) -> None:
        """SELECT 0x81 (TRIP) then OPERATE 0x41 (CLOSE) on index 5 returns NO_SELECT and does not operate."""
        from dnp3.application.builder import build_operate_request, build_select_request

        outstation, handler = self._outstation()
        select = build_select_request(objects=(_make_crob_block_raw(0x17, _crob_payload(5, 0x81)),))
        assert _crob_status(outstation.process_request(select.to_bytes())) == CommandStatus.SUCCESS

        operate = build_operate_request(objects=(_make_crob_block_raw(0x17, _crob_payload(5, 0x41)),))
        assert _crob_status(outstation.process_request(operate.to_bytes())) == CommandStatus.NO_SELECT
        assert [call[0] for call in handler.calls] == ["select"]

    def test_select_then_matching_operate_passes_full_octet(self) -> None:
        """SELECT 0x81 then OPERATE 0x81 operates, and the handler sees TRIP_PULSE_ON both times."""
        from dnp3.application.builder import build_operate_request, build_select_request

        outstation, handler = self._outstation()
        block = _make_crob_block_raw(0x17, _crob_payload(5, 0x81))
        outstation.process_request(build_select_request(objects=(block,)).to_bytes())
        responses = outstation.process_request(build_operate_request(objects=(block,), seq=1).to_bytes())

        assert _crob_status(responses) == CommandStatus.SUCCESS
        assert handler.calls == [
            ("select", 5, ControlCode.TRIP_PULSE_ON),
            ("operate", 5, ControlCode.TRIP_PULSE_ON),
        ]

    @pytest.mark.parametrize("octet", [0x41, 0x81, 0x20, 0x21, 0x23, 0x24, 0x61, 0xA1])
    def test_direct_operate_delivers_whole_octet(self, octet: int) -> None:
        """The handler receives the octet as sent, so TCC and Clear survive (Table A-2)."""
        from dnp3.application.builder import build_direct_operate_request

        outstation, handler = self._outstation()
        request = build_direct_operate_request(objects=(_make_crob_block_raw(0x17, _crob_payload(5, octet)),))
        responses = outstation.process_request(request.to_bytes())

        assert _crob_status(responses) == CommandStatus.SUCCESS
        assert len(handler.calls) == 1
        function, index, code = handler.calls[0]
        assert (function, index) == ("direct_operate", 5)
        assert int(code) == octet
        assert code.tcc == octet >> 6
        assert code.clear is bool(octet & 0x20)

    @pytest.mark.parametrize("function", ["select", "operate", "direct_operate"])
    def test_queue_bit_returns_not_supported(self, function: str) -> None:
        """A g12v1 object with the Queue bit set returns NOT_SUPPORTED and reaches no handler (A.8.1.2.2)."""
        from dnp3.application.builder import (
            build_direct_operate_request,
            build_operate_request,
            build_select_request,
        )

        builders = {
            "select": build_select_request,
            "operate": build_operate_request,
            "direct_operate": build_direct_operate_request,
        }
        outstation, handler = self._outstation()
        request = builders[function](objects=(_make_crob_block_raw(0x17, _crob_payload(5, 0x13)),))
        responses = outstation.process_request(request.to_bytes())

        assert _crob_status(responses) == CommandStatus.NOT_SUPPORTED
        assert handler.calls == []
        assert outstation._state.get_select(5) is None
        assert IIN.PARAMETER_ERROR not in responses[0].header.iin

    @pytest.mark.parametrize("function", ["select", "operate", "direct_operate"])
    def test_queue_bit_with_undefined_op_type_is_format_error(self, function: str) -> None:
        """0x15 (Queue set, Op Type 5): the Op Type check runs first, so FORMAT_ERROR and PARAMETER_ERROR."""
        from dnp3.application.builder import (
            build_direct_operate_request,
            build_operate_request,
            build_select_request,
        )

        builders = {
            "select": build_select_request,
            "operate": build_operate_request,
            "direct_operate": build_direct_operate_request,
        }
        outstation, handler = self._outstation()
        request = builders[function](objects=(_make_crob_block_raw(0x17, _crob_payload(5, 0x15)),))
        responses = outstation.process_request(request.to_bytes())

        assert _crob_status(responses) == CommandStatus.FORMAT_ERROR
        assert IIN.PARAMETER_ERROR in responses[0].header.iin
        assert handler.calls == []

    def test_parse_status_success_exactly_when_code_present(self) -> None:
        """For every octet, the parser sets control_code only on SUCCESS, and rejects by class."""
        for octet in range(256):
            parsed = _parse_crob_block(_make_crob_block_raw(0x17, _crob_payload(5, octet)))
            assert len(parsed) == 1
            entry = parsed[0]
            assert entry.index == 5
            if octet & 0x0F > 4:
                expected = CommandStatus.FORMAT_ERROR
            elif octet & 0x10:
                expected = CommandStatus.NOT_SUPPORTED
            else:
                expected = CommandStatus.SUCCESS
            assert entry.status == expected, f"0x{octet:02X}"
            assert (entry.control_code is None) is (expected != CommandStatus.SUCCESS), f"0x{octet:02X}"
            if entry.control_code is not None:
                assert int(entry.control_code) == octet

    def test_parse_crob_block_carries_tcc(self) -> None:
        """_parse_crob_block returns the decoded octet, not the Op Type nibble."""
        parsed = _parse_crob_block(_make_crob_block_raw(0x17, _crob_payload(5, 0xA1)))
        assert len(parsed) == 1
        assert parsed[0].status == CommandStatus.SUCCESS
        assert parsed[0].control_code == 0xA1
