"""Send levels and MIDI note reading: MCP tools and Remote Script handlers."""
import os
import sys
import types
from unittest.mock import MagicMock, patch

_mock_fastmcp = MagicMock()
_mock_fastmcp.FastMCP.return_value.tool.return_value = lambda fn: fn
sys.modules['mcp'] = MagicMock()
sys.modules['mcp.server'] = MagicMock()
sys.modules['mcp.server.fastmcp'] = _mock_fastmcp


class _StubControlSurface:
    def __init__(self, c_instance):
        pass

    def log_message(self, msg):
        pass


_cs = types.ModuleType("_Framework.ControlSurface")
_cs.ControlSurface = _StubControlSurface
sys.modules.setdefault("_Framework", types.ModuleType("_Framework"))
sys.modules.setdefault("_Framework.ControlSurface", _cs)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))

import pytest  # noqa: E402

from MCP_Server import server  # noqa: E402
from AbletonMCP_Remote_Script import AbletonMCP  # noqa: E402


class TestSendRef:
    NAMES = ["A-Reverb", "B-Delay"]

    def test_number_letter_and_name(self):
        assert server._send_ref(2, self.NAMES) == 1
        assert server._send_ref("1", self.NAMES) == 0
        assert server._send_ref("b", self.NAMES) == 1
        assert server._send_ref("Delay", self.NAMES) == 1
        assert server._send_ref("A-Reverb", self.NAMES) == 0

    def test_unknown_name(self):
        with pytest.raises(ValueError):
            server._send_ref("Chorus", self.NAMES)

    def test_pitch_names_follow_live(self):
        assert server._pitch_name(60) == "C3"
        assert server._pitch_name(36) == "C1"
        assert server._pitch_name(0) == "C-2"


class TestSendTools:
    @patch('MCP_Server.server.get_ableton_connection')
    def test_set_send_by_letter(self, mock_conn):
        conn = MagicMock()

        def send(cmd, params=None):
            if cmd == "get_track_sends":
                return {"track_name": "Vox", "sends": [{"index": 0, "return_name": "A-Reverb"},
                                                       {"index": 1, "return_name": "B-Delay"}]}
            if cmd == "set_track_send":
                assert params == {"track_index": 2, "send_index": 1, "value": 0.5}
                return {"track_name": "Vox", "return_name": "B-Delay", "display": "-12.0 dB", "value": 0.5}
        conn.send_command.side_effect = send
        mock_conn.return_value = conn
        result = server.set_track_send(MagicMock(), track_index=3, send="B", value=0.5)
        assert "send 2 (B-Delay) on 'Vox' to -12.0 dB" in result

    @patch('MCP_Server.server.get_ableton_connection')
    def test_get_sends(self, mock_conn):
        conn = MagicMock()
        conn.send_command.return_value = {"track_name": "Vox", "sends": [
            {"index": 0, "return_name": "A-Reverb", "display": "-inf dB", "value": 0.0}]}
        mock_conn.return_value = conn
        assert "1. A-Reverb: -inf dB" in server.get_track_sends(MagicMock(), track_index=1)


class TestClipNotesTool:
    @patch('MCP_Server.server.get_ableton_connection')
    def test_arrangement_clip(self, mock_conn):
        conn = MagicMock()
        conn.send_command.return_value = {"track_name": "Bass", "clip_name": "Verse", "length": 4.0,
                                          "start_time": 16.0,
                                          "notes": [{"pitch": 36, "start": 0.0, "duration": 0.5,
                                                     "velocity": 100.0, "mute": False}]}
        mock_conn.return_value = conn
        result = server.get_clip_notes(MagicMock(), track_index=2, arrangement_clip_index=1)
        assert conn.send_command.call_args[0][1] == {"track_index": 1, "arrangement": True,
                                                     "clip_index": 0, "clip_name": None}
        assert "0 | C1 (36) | 0.5 | 100" in result and "starts at beat 16" in result

    def test_needs_a_clip(self):
        with patch('MCP_Server.server.get_ableton_connection'):
            assert server.get_clip_notes(MagicMock(), track_index=1).startswith("Give clip_index")


def _script():
    script = AbletonMCP.__new__(AbletonMCP)
    script._song = MagicMock()
    script.log_message = lambda msg: None
    script._param_display = lambda p: "%.1f" % p.value
    return script


class TestRemoteSends:
    def test_get_and_set(self):
        script = _script()
        rev, dly = MagicMock(), MagicMock()
        rev.name, dly.name = "A-Reverb", "B-Delay"
        script._song.return_tracks = [rev, dly]
        p1, p2 = MagicMock(), MagicMock()
        for p in (p1, p2):
            p.value, p.min, p.max = 0.0, 0.0, 1.0
        track = MagicMock()
        track.name = "Vox"
        track.mixer_device.sends = [p1, p2]
        script._song.tracks = [track]
        out = script._get_track_sends(0)
        assert [x["return_name"] for x in out["sends"]] == ["A-Reverb", "B-Delay"]
        res = script._set_track_send(0, 1, 1.7)
        assert p2.value == 1.0 and res["return_name"] == "B-Delay"
        with pytest.raises(IndexError):
            script._set_track_send(0, 2, 0.5)


class TestRemoteNotes:
    def _note(self, pitch, start):
        n = MagicMock()
        n.pitch, n.start_time, n.duration, n.velocity, n.mute = pitch, start, 0.25, 90, False
        return n

    def test_session_clip_notes_sorted(self):
        script = _script()
        clip = MagicMock()
        clip.name, clip.length, clip.is_midi_clip = "Beat", 4.0, True
        clip.get_notes_extended.return_value = [self._note(38, 1.0), self._note(36, 0.0)]
        slot = MagicMock()
        slot.has_clip, slot.clip = True, clip
        track = MagicMock()
        track.name = "Drums"
        track.clip_slots = [slot]
        script._song.tracks = [track]
        out = script._get_clip_notes(0, 0)
        assert [n["pitch"] for n in out["notes"]] == [36, 38]

    def test_audio_clip_is_refused(self):
        script = _script()
        clip = MagicMock()
        clip.name, clip.is_midi_clip = "Vox", False
        slot = MagicMock()
        slot.has_clip, slot.clip = True, clip
        track = MagicMock()
        track.clip_slots = [slot]
        script._song.tracks = [track]
        with pytest.raises(ValueError):
            script._get_clip_notes(0, 0)
