"""End-to-end test of the bridge with NO filesystem access at all.

The third finding in GitHub issue #2: on some FL Studio 21.0.3 installs
`_io.open()` is blocked for reading as well as writing.  The command file
exists but the controller cannot read it, so even the v1.3.0 MIDI response
fallback answers "No command file found".

This test drives a complete round-trip where BOTH directions travel over
MIDI sysex and the controller never touches a file.
"""

from __future__ import annotations

import builtins
import json
import sys
import types

import pytest

from fl_studio_mcp.utils import midi_connection
from fl_studio_mcp.utils.midi_response import COMMAND_MANUFACTURER
from tests.conftest import (
    DEVICE_SCRIPT,
    FL_UNAVAILABLE_MODULES,
    BlockedImports,
    install_stubs,
    restore_modules,
)

builtin_open = builtins.open


class NoFileIO(types.ModuleType):
    """An `_io` replacement where every open is refused."""

    @staticmethod
    def open(path, mode="r", *args, **kwargs):
        raise RuntimeError("File access disabled")


class FakeSysExEvent:
    """An FL Studio style sysex event."""

    def __init__(self, data: bytes):
        self.sysex = data
        self.status = 0xF0
        self.handled = False


class FakeMessage:
    def __init__(self, kind, note=None, velocity=None, data=None):
        self.type = kind
        self.note = note
        self.velocity = velocity
        self.data = data or b""


class FakePort:
    def __init__(self, name, on_send=None):
        self.name = name
        self.on_send = on_send
        self.closed = False

    def send(self, message):
        if self.on_send is not None:
            self.on_send(message)

    def close(self):
        self.closed = True


class FullyMidiMido(types.ModuleType):
    """A fake MIDI driver that delivers sysex commands to the controller."""

    PORT = "FL Studio MCP 1"

    def __init__(self, controller):
        super().__init__("mido")
        self.controller = controller
        self.responses: list[bytes] = []
        self.output = None
        self.input = None

    def get_output_names(self):
        return ["Microsoft GS Wavetable Synth 0", self.PORT]

    def get_input_names(self):
        return [self.PORT]

    def open_output(self, name):
        self.output = FakePort(name, on_send=self._out)
        return self.output

    def open_input(self, name):
        self.input = FakePort(name)
        return self.input

    def Message(self, kind, note=None, velocity=None, data=None):
        return FakeMessage(kind, note, velocity, data)

    def _out(self, message):
        if message.type == "sysex":
            data = bytes(message.data)
            if data[:3] == COMMAND_MANUFACTURER:
                self.controller.OnSysEx(FakeSysExEvent(bytes((0xF0,)) + data + bytes((0xF7,))))
                # Command execution and MIDI response sending are deferred to OnIdle().
                while self.controller._pending_commands or self.controller._pending_response_chunks:
                    self.controller.OnIdle()
            else:
                self.responses.append(data)


@pytest.fixture
def no_files(tmp_path, monkeypatch):
    """A controller that cannot read or write any file."""
    hardware = tmp_path / "FLStudioMCP"
    hardware.mkdir()
    (hardware / "mcp_command.json").write_text(
        json.dumps({"id": "stale", "action": "transport.start", "params": {}}),
        encoding="utf-8",
    )
    (hardware / "mcp_response.json").write_text("", encoding="utf-8")

    stubs = install_stubs()
    device = sys.modules["device"]
    device.isAssigned = lambda: True
    responses: list[bytes] = []
    device.midiOutSysex = lambda message: responses.append(bytes(message))
    monkeypatch.syspath_prepend(str(hardware))

    source = DEVICE_SCRIPT.read_text(encoding="utf-8")
    controller = types.ModuleType("device_FLStudioMCP")
    controller.__file__ = str(hardware / DEVICE_SCRIPT.name)
    with BlockedImports(FL_UNAVAILABLE_MODULES):
        exec(compile(source, str(controller.__file__), "exec"), controller.__dict__)

    # No file access in either direction.
    controller._open = NoFileIO.open
    controller._file_exists = lambda path: False

    yield controller, hardware, responses, stubs

    restore_modules(stubs)


def test_the_command_file_is_unreadable(no_files):
    controller, hardware, responses, stubs = no_files
    ok, error = controller._write_text(str(hardware / "mcp_response.json"), "x")
    assert ok is False
    assert "File access disabled" in error


def test_a_sysex_command_is_executed(no_files):
    controller, hardware, responses, stubs = no_files
    from fl_studio_mcp.utils.midi_response import encode_command

    command = {"id": "cmd-1", "action": "transport.getStatus", "params": {}}
    for chunk in encode_command(json.dumps(command)):
        controller.OnSysEx(FakeSysExEvent(chunk))

    assert not responses, "OnSysEx must defer execution and sending to OnIdle()"
    controller.OnIdle()

    assert responses, "the controller must answer over MIDI from OnIdle()"
    text = bytes(responses[0][1:-1][7:]).decode("ascii")
    response = json.loads(text)
    assert response["id"] == "cmd-1"
    assert response["success"] is True
    assert "is_playing" in response


def test_end_to_end_without_any_file_access(no_files, monkeypatch):
    """A full round-trip where both directions travel over MIDI."""
    controller, hardware, responses, stubs = no_files

    fake_mido = FullyMidiMido(controller)
    monkeypatch.setitem(sys.modules, "mido", fake_mido)

    connection = midi_connection.MIDIConnection(hardware_dir=hardware)
    assert connection.connect() is True

    def feed_responses(message):
        """Deliver the controller's sysex response into the server's reader."""
        if message.type != "sysex":
            return
        for chunk in responses:
            data = chunk[1:-1] if chunk[0] == 0xF0 else chunk
            text = connection._assembler.add(data)
            if text is not None:
                connection._midi_response = json.loads(text)
                connection._midi_response_event.set()

    fake_mido.output.on_send = lambda message: (
        fake_mido._out(message),
        feed_responses(message),
    )

    result = connection.send_command("transport.getStatus", {}, timeout=5.0)

    assert result["success"] is True, result
    assert "is_playing" in result
    assert result["id"]
    assert responses, "the response travelled over MIDI"
