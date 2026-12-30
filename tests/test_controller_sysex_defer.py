"""Unit tests for deferred SysEx execution, MC echo handling, and caching."""

from __future__ import annotations

import json
import sys
import types

import pytest

from fl_studio_mcp.utils.midi_response import (
    COMMAND_MANUFACTURER,
    MANUFACTURER,
    ResponseAssembler,
    encode_chunk,
    encode_command,
    encode_response,
)
from tests.conftest import (
    DEVICE_SCRIPT,
    FL_UNAVAILABLE_MODULES,
    BlockedImports,
    install_stubs,
    restore_modules,
)


class FakeSysExEvent:
    def __init__(self, data: bytes):
        self.sysex = data
        self.status = 0xF0
        self.handled = False


@pytest.fixture
def fl21_controller(tmp_path, monkeypatch):
    """Load the repo controller script in an FL Studio 21-like sandbox."""
    hardware = tmp_path / "FLStudioMCP"
    hardware.mkdir()
    script_copy = hardware / DEVICE_SCRIPT.name
    script_copy.write_text(DEVICE_SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")

    stubs = install_stubs()
    device = sys.modules["device"]
    device.isAssigned = lambda: True
    sent: list[bytes] = []
    device.midiOutSysex = lambda message: sent.append(bytes(message))

    # Override general.getVersion() to match FL Studio 21 API 28.
    sys.modules["general"].getVersion = lambda: 28

    monkeypatch.syspath_prepend(str(hardware))
    source = DEVICE_SCRIPT.read_text(encoding="utf-8")
    controller = types.ModuleType("device_FLStudioMCP_test")
    controller.__file__ = str(script_copy)
    with BlockedImports(FL_UNAVAILABLE_MODULES):
        exec(compile(source, str(controller.__file__), "exec"), controller.__dict__)

    write_attempts = {"count": 0}

    def readonly_open(path, mode="r", *args, **kwargs):
        if "w" in mode or "+" in mode or "a" in mode or "x" in mode:
            write_attempts["count"] += 1
            raise RuntimeError("File access disabled")
        raise FileNotFoundError(path)

    controller._open = readonly_open
    controller._file_exists = lambda path: False

    # Use deterministic clock for assembly timeout tests.
    clock = {"now": 100.0}
    controller._now = lambda: clock["now"]

    # Avoid hot-reload filesystem checks during unit tests.
    controller._check_hot_reload = lambda: None

    yield controller, sent, write_attempts, clock

    restore_modules(stubs)


def _decode_responses(sent: list[bytes]) -> list[dict]:
    asm = ResponseAssembler()
    out: list[dict] = []
    for frame in sent:
        text = asm.add(frame)
        if text is not None:
            out.append(json.loads(text))
    return out


def test_onsysex_enqueues_without_executing(fl21_controller):
    controller, sent, _, _ = fl21_controller
    cmd = {"id": "c1", "action": "transport.getStatus", "params": {}}
    chunk = encode_command(json.dumps(cmd))[0]

    event = FakeSysExEvent(chunk)
    controller.OnSysEx(event)

    assert event.handled is True
    assert len(controller._pending_commands) == 1
    assert sent == []


def test_onidle_executes_queued_command(fl21_controller):
    controller, sent, _, _ = fl21_controller
    cmd = {"id": "c2", "action": "transport.getStatus", "params": {}}
    event = FakeSysExEvent(encode_command(json.dumps(cmd))[0])
    controller.OnSysEx(event)

    controller.OnIdle()

    assert len(controller._pending_commands) == 0
    assert len(sent) == 1
    decoded = _decode_responses(sent)
    assert len(decoded) == 1
    assert decoded[0]["id"] == "c2"
    assert decoded[0]["success"] is True


def test_multiple_commands_preserve_fifo_order(fl21_controller):
    controller, sent, _, _ = fl21_controller
    ids = ["fifo-1", "fifo-2", "fifo-3"]
    for req_id in ids:
        cmd = {"id": req_id, "action": "transport.getStatus", "params": {}}
        ev = FakeSysExEvent(encode_command(json.dumps(cmd))[0])
        controller.OnSysEx(ev)
        assert ev.handled is True

    # Each OnIdle call executes at most one pending command.
    controller.OnIdle()
    assert len(controller._pending_commands) == 2
    controller.OnIdle()
    assert len(controller._pending_commands) == 1
    controller.OnIdle()
    assert len(controller._pending_commands) == 0

    decoded = _decode_responses(sent)
    assert [d["id"] for d in decoded] == ids


def test_duplicate_command_is_deduplicated_while_queued_and_after(fl21_controller):
    controller, sent, _, _ = fl21_controller
    cmd = {"id": "dup-1", "action": "transport.getStatus", "params": {}}
    frame = encode_command(json.dumps(cmd))[0]

    controller.OnSysEx(FakeSysExEvent(frame))
    controller.OnSysEx(FakeSysExEvent(frame))  # echo while queued
    assert len(controller._pending_commands) == 1

    controller.OnIdle()
    controller.OnSysEx(FakeSysExEvent(frame))  # echo after execution
    controller.OnIdle()

    assert len(_decode_responses(sent)) == 1


def test_incomplete_chunks_are_not_executed_or_enqueued(fl21_controller):
    controller, sent, _, _ = fl21_controller
    cmd = {"id": "mc-1", "action": "channels.setName", "params": {"index": 0, "name": "A" * 1000}}
    chunks = encode_command(json.dumps(cmd), chunk_size=300)
    assert len(chunks) > 2

    ev = FakeSysExEvent(chunks[0])
    controller.OnSysEx(ev)

    assert ev.handled is True
    assert controller._pending_commands == []
    controller.OnIdle()
    assert sent == []


def test_outgoing_mc_frames_are_handled_and_ignored(fl21_controller):
    controller, sent, _, _ = fl21_controller
    mc_frame = encode_response(json.dumps({"id": "resp-1", "success": True}))[0]
    ev = FakeSysExEvent(mc_frame)

    controller.OnSysEx(ev)

    assert ev.handled is True
    assert controller._pending_commands == []
    controller.OnIdle()
    assert sent == []


def test_incoming_mr_and_foreign_sysex_handling(fl21_controller):
    controller, _, _, _ = fl21_controller
    foreign = FakeSysExEvent(bytes((0xF0, 0x7E, 0x7F, 0x06, 0x01, 0xF7)))
    controller.OnSysEx(foreign)
    assert foreign.handled is False

    mr = FakeSysExEvent(encode_command(json.dumps({"id": "mr-1", "action": "transport.getStatus"}))[0])
    controller.OnSysEx(mr)
    assert mr.handled is True
    assert len(controller._pending_commands) == 1


def test_multichunk_command_assembly_and_duplicate_chunk(fl21_controller):
    controller, sent, _, _ = fl21_controller
    cmd = {"id": "big-1", "action": "transport.getStatus", "params": {"pad": "x" * 1500}}
    chunks = encode_command(json.dumps(cmd), chunk_size=400)
    assert len(chunks) >= 4

    # Deliver out of order with a duplicate chunk in the middle.
    controller.OnSysEx(FakeSysExEvent(chunks[2]))
    controller.OnSysEx(FakeSysExEvent(chunks[0]))
    controller.OnSysEx(FakeSysExEvent(chunks[0]))  # duplicate safe
    controller.OnSysEx(FakeSysExEvent(chunks[3]))
    assert controller._pending_commands == []

    controller.OnSysEx(FakeSysExEvent(chunks[1]))
    assert len(controller._pending_commands) == 1
    controller.OnIdle()

    decoded = _decode_responses(sent)
    assert len(decoded) == 1
    assert decoded[0]["id"] == "big-1"
    assert decoded[0]["success"] is True


def test_incomplete_chunks_expire_after_timeout(fl21_controller):
    controller, sent, _, clock = fl21_controller
    first_cmd = {"id": "stale", "action": "transport.getStatus", "params": {"pad": "a" * 900}}
    first_chunks = encode_command(json.dumps(first_cmd), chunk_size=400)

    controller.OnSysEx(FakeSysExEvent(first_chunks[0]))
    assert controller._command_total is not None

    # Advance past COMMAND_ASSEMBLY_TIMEOUT (2.0s).
    clock["now"] += controller.COMMAND_ASSEMBLY_TIMEOUT + 0.5

    # Sending a fresh single-chunk command resets expired state cleanly.
    second_cmd = {"id": "fresh", "action": "transport.getStatus", "params": {"pad": "b" * 900}}
    second_chunks = encode_command(json.dumps(second_cmd), chunk_size=400)
    for ch in second_chunks:
        controller.OnSysEx(FakeSysExEvent(ch))

    assert len(controller._pending_commands) == 1
    assert controller._pending_commands[0]["id"] == "fresh"
    controller.OnIdle()
    assert _decode_responses(sent)[0]["id"] == "fresh"


def test_malformed_and_conflicting_chunks_reset_assembly(fl21_controller):
    controller, _, _, _ = fl21_controller
    # Payload larger than declared total is rejected and resets state.
    bad = encode_chunk(0, 2, b"toolong", manufacturer=COMMAND_MANUFACTURER)
    assert controller._add_command_chunk(bad) is None
    assert controller._command_chunks == {}
    assert controller._command_total is None

    # Conflicting duplicate index resets state.
    c0_a = encode_chunk(0, 10, b"hello", manufacturer=COMMAND_MANUFACTURER)
    c0_b = encode_chunk(0, 10, b"world", manufacturer=COMMAND_MANUFACTURER)
    assert controller._add_command_chunk(c0_a) is None
    assert controller._add_command_chunk(c0_b) is None
    assert controller._command_chunks == {}
    assert controller._command_total is None


def test_file_write_capability_is_cached_and_diagnostics_paced(fl21_controller):
    controller, sent, write_attempts, _ = fl21_controller
    controller.OnInit()
    assert write_attempts["count"] == 1  # single probe in OnInit()

    cmd = {"id": "diag-1", "action": "system.diagnostics", "params": {}}
    controller.OnSysEx(FakeSysExEvent(encode_command(json.dumps(cmd))[0]))
    assert write_attempts["count"] == 1  # no file ops in OnSysEx()

    # Execute diagnostics; response should be chunked and paced 1 chunk / OnIdle.
    controller.OnIdle()
    assert write_attempts["count"] == 1  # zero repeated failing writes!
    assert len(sent) == 1
    ticks = 1
    while controller._pending_response_chunks:
        controller.OnIdle()
        ticks += 1
        assert ticks < 20

    assert len(sent) == ticks
    decoded = _decode_responses(sent)
    assert len(decoded) == 1
    assert decoded[0]["id"] == "diag-1"
    assert decoded[0]["success"] is True
    assert decoded[0]["diagnostics"]["fl_api_version"] == 28
    assert decoded[0]["diagnostics"]["response_channel"] == "midi"
    assert write_attempts["count"] == 1


def test_framing_and_manufacturer_constants_unchanged(fl21_controller):
    controller, sent, _, _ = fl21_controller
    assert controller.MIDI_MANUFACTURER == MANUFACTURER == bytes((0x7D, 0x4D, 0x43))
    assert controller.COMMAND_MANUFACTURER == COMMAND_MANUFACTURER == bytes((0x7D, 0x4D, 0x52))
    assert controller.MIDI_CHUNK_SIZE == 700

    messages = controller._build_response_messages("z" * 1500)
    assert len(messages) == 3
    for msg in messages:
        assert msg[0] == 0xF0
        assert msg[-1] == 0xF7
        assert msg[1:4] == MANUFACTURER
        assert len(msg) <= 709


def test_reentrancy_guard_blocks_nested_execute(fl21_controller):
    controller, sent, _, _ = fl21_controller
    controller._is_executing_command = True
    try:
        assert controller.execute_command({"id": "reent-1", "action": "transport.getStatus"}) is False
        controller.OnIdle()
        assert sent == []
    finally:
        controller._is_executing_command = False
