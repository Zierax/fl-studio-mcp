"""Tests for MIDI concurrency serialization, recovery, and Piano Roll triggers."""

from __future__ import annotations

import json
import sys
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor

import pytest

from fl_studio_mcp.tools import piano_roll
from fl_studio_mcp.utils import fl_trigger, midi_connection
from fl_studio_mcp.utils.midi_response import (
    COMMAND_MANUFACTURER,
    CommandAssembler,
    encode_response,
)


class SysexMessage:
    def __init__(self, kind: str, data: bytes = b"", note: int | None = None, velocity: int | None = None):
        self.type = kind
        self.data = data
        self.note = note
        self.velocity = velocity


class QueuedInputPort:
    """Fake mido input port supporting non-blocking iter_pending()."""

    def __init__(self, name: str):
        self.name = name
        self._lock = threading.Lock()
        self._queue: list[SysexMessage] = []
        self.closed = False

    def push(self, raw_sysex: bytes) -> None:
        data = raw_sysex[1:-1] if raw_sysex.startswith(b"\xf0") else raw_sysex
        with self._lock:
            self._queue.append(SysexMessage("sysex", data=data))

    def iter_pending(self) -> list[SysexMessage]:
        with self._lock:
            items = list(self._queue)
            self._queue.clear()
            return items

    def close(self) -> None:
        self.closed = True


class SysexOutputPort:
    def __init__(self, name: str, on_send=None):
        self.name = name
        self.on_send = on_send
        self.closed = False

    def send(self, message: SysexMessage) -> None:
        if self.on_send is not None:
            self.on_send(message)

    def close(self) -> None:
        self.closed = True


class LoopbackMido(types.ModuleType):
    PORT = "FLStudioMCP 1"

    def __init__(self):
        super().__init__("mido")
        self.input_port: QueuedInputPort | None = None
        self.output_port: SysexOutputPort | None = None
        self.on_sysex_command = None
        self._cmd_assembler = CommandAssembler()

    def get_output_names(self) -> list[str]:
        return ["Microsoft GS Wavetable Synth 0", self.PORT]

    def get_input_names(self) -> list[str]:
        return [self.PORT]

    def open_output(self, name: str) -> SysexOutputPort:
        self.output_port = SysexOutputPort(name, on_send=self._handle_send)
        return self.output_port

    def open_input(self, name: str) -> QueuedInputPort:
        self.input_port = QueuedInputPort(name)
        return self.input_port

    def Message(self, kind: str, note: int | None = None, velocity: int | None = None, data: bytes = b""):
        return SysexMessage(kind, data=data, note=note, velocity=velocity)

    def _handle_send(self, message: SysexMessage) -> None:
        if message.type != "sysex":
            return
        data = bytes(message.data)
        if data[:3] != COMMAND_MANUFACTURER:
            return
        text = self._cmd_assembler.add(data)
        if text is None:
            return
        if self.on_sysex_command is not None:
            self.on_sysex_command(json.loads(text))


@pytest.fixture
def loopback(tmp_path, monkeypatch):
    hardware = tmp_path / "FLStudioMCP"
    hardware.mkdir()
    fake = LoopbackMido()
    monkeypatch.setitem(sys.modules, "mido", fake)
    conn = midi_connection.MIDIConnection(hardware_dir=hardware)
    assert conn.connect() is True
    try:
        yield conn, fake, hardware
    finally:
        conn.disconnect()


def test_sequential_sysex_requests(loopback):
    conn, fake, _ = loopback

    def responder(cmd: dict) -> None:
        reply = {
            "id": cmd["id"],
            "success": True,
            "action": cmd["action"],
            "seq": cmd["params"]["seq"],
        }
        for chunk in encode_response(json.dumps(reply)):
            fake.input_port.push(chunk)

    fake.on_sysex_command = responder

    for i in range(5):
        result = conn.send_command("transport.getStatus", {"seq": i}, timeout=2.0)
        assert result["success"] is True
        assert result["action"] == "transport.getStatus"
        assert result["seq"] == i


def test_concurrent_requests_are_serialized(loopback):
    conn, fake, _ = loopback
    state_guard = threading.Lock()
    in_flight = 0
    max_in_flight = 0

    def responder(cmd: dict) -> None:
        nonlocal in_flight, max_in_flight
        with state_guard:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)

        def _finish() -> None:
            nonlocal in_flight
            time.sleep(0.015)
            reply = {
                "id": cmd["id"],
                "success": True,
                "worker": cmd["params"]["worker"],
                "padding": "x" * 900,  # forces chunked SysEx responses
            }
            for chunk in encode_response(json.dumps(reply), chunk_size=300):
                fake.input_port.push(chunk)
            with state_guard:
                in_flight -= 1

        threading.Thread(target=_finish, daemon=True).start()

    fake.on_sysex_command = responder

    def call_worker(i: int) -> tuple[int, dict]:
        return i, conn.send_command("project.info", {"worker": i}, timeout=3.0)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(call_worker, range(8)))

    assert max_in_flight == 1, f"Expected strictly serialized requests, saw {max_in_flight} in flight"
    for worker_id, result in results:
        assert result["success"] is True, result
        assert result["worker"] == worker_id
        assert len(result["padding"]) == 900


def test_reader_callback_not_blocked_by_request_lock(loopback):
    conn, fake, _ = loopback

    def responder(cmd: dict) -> None:
        reply = {"id": cmd["id"], "success": True, "ok": True}
        chunks = encode_response(json.dumps(reply))

        def _deliver() -> None:
            # _request_lock is held by send_command() right now; feeding the
            # response into the reader must still complete without deadlocking.
            for chunk in chunks:
                fake.input_port.push(chunk)

        threading.Thread(target=_deliver, daemon=True).start()

    fake.on_sysex_command = responder
    result = conn.send_command("system.diagnostics", {}, timeout=2.0)
    assert result["success"] is True
    assert result["ok"] is True


def test_chunked_out_of_order_sysex_assembly_through_reader(loopback):
    conn, fake, _ = loopback

    def responder(cmd: dict) -> None:
        reply = {"id": cmd["id"], "success": True, "payload": "A" * 1600}
        chunks = encode_response(json.dumps(reply), chunk_size=500)
        assert len(chunks) >= 4
        # Deliver chunks out of order via the background reader thread.
        for idx in (2, 0, 3, 1):
            fake.input_port.push(chunks[idx])

    fake.on_sysex_command = responder
    result = conn.send_command("channels.getAll", {}, timeout=2.0)
    assert result["success"] is True
    assert result["payload"] == "A" * 1600


def test_late_mismatched_sysex_response_is_ignored(loopback):
    conn, fake, _ = loopback

    def responder(cmd: dict) -> None:
        stale = {"id": "stale-foreign-id", "success": True, "stale": True}
        for chunk in encode_response(json.dumps(stale)):
            fake.input_port.push(chunk)

    fake.on_sysex_command = responder
    result = conn.send_command("transport.getStatus", {}, timeout=0.25)
    assert result["success"] is False
    assert "Timeout" in result["error"]


def test_timeout_cleans_partial_chunks_and_recovers(loopback):
    conn, fake, _ = loopback
    attempt = {"n": 0}

    def responder(cmd: dict) -> None:
        attempt["n"] += 1
        if attempt["n"] == 1:
            # Send only the first chunk of a multi-chunk response and hang.
            partial_reply = {"id": cmd["id"], "success": True, "blob": "Z" * 1500}
            chunks = encode_response(json.dumps(partial_reply), chunk_size=400)
            fake.input_port.push(chunks[0])
            return
        reply = {"id": cmd["id"], "success": True, "recovered": True}
        for chunk in encode_response(json.dumps(reply)):
            fake.input_port.push(chunk)

    fake.on_sysex_command = responder

    first = conn.send_command("transport.getStatus", {}, timeout=0.25)
    assert first["success"] is False
    assert "Timeout" in first["error"]

    # After timeout cleanup, the next request succeeds cleanly.
    second = conn.send_command("transport.getStatus", {}, timeout=2.0)
    assert second["success"] is True
    assert second["recovered"] is True


def test_disconnect_closes_ports_and_stops_reader(loopback):
    conn, fake, _ = loopback
    reader = conn._reader
    input_port = fake.input_port
    output_port = fake.output_port

    conn.disconnect()

    assert input_port.closed is True
    assert output_port.closed is True
    assert conn.is_connected is False
    if reader is not None:
        assert not reader.is_alive()


class _FakeMCP:
    def __init__(self) -> None:
        self.tools: dict[str, object] = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def test_piano_roll_trigger_info_uses_valid_properties(monkeypatch, tmp_path):
    monkeypatch.setattr(piano_roll, "_get_fl_scripts_dir", lambda: tmp_path)
    mcp = _FakeMCP()
    piano_roll.register_piano_roll_tools(mcp)

    info = mcp.tools["fl_get_piano_roll_info"]()
    trigger = fl_trigger.get_trigger()

    assert info["trigger_keystroke"] == trigger.piano_roll_keystroke
    assert info["piano_roll_keystroke"] == trigger.piano_roll_keystroke
    assert info["control_plane_keystroke"] == trigger.control_plane_keystroke


def test_piano_roll_trigger_failure_messages_do_not_raise(monkeypatch):
    class FakeTrigger:
        is_supported = True
        platform = "Windows"
        piano_roll_keystroke = "Ctrl+Alt+Y"
        control_plane_keystroke = "Ctrl+Alt+M"

    monkeypatch.setattr(piano_roll, "get_trigger", lambda: FakeTrigger())
    monkeypatch.setattr(piano_roll, "trigger_fl_studio", lambda delay=2.0: False)

    warning = piano_roll._get_trigger_info(auto_trigger=True)
    assert "Ctrl+Alt+Y" in warning

    mcp = _FakeMCP()
    piano_roll.register_piano_roll_tools(mcp)
    msg = mcp.tools["fl_trigger_script"]()
    assert "Failed to trigger FL Studio" in msg
    assert "Ctrl+Alt+Y" in msg


def test_piano_roll_source_has_no_stale_keystroke_attr():
    from pathlib import Path

    source = Path(piano_roll.__file__).read_text(encoding="utf-8")
    assert "trigger.keystroke" not in source
