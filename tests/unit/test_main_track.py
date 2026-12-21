"""Main (master) track access from the MCP tools, and the Main analyzer."""
import os
import sys
from unittest.mock import MagicMock, patch

_mock_fastmcp = MagicMock()
_mock_fastmcp.FastMCP.return_value.tool.return_value = lambda fn: fn
sys.modules['mcp'] = MagicMock()
sys.modules['mcp.server'] = MagicMock()
sys.modules['mcp.server.fastmcp'] = _mock_fastmcp

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))

import pytest  # noqa: E402

from MCP_Server import server  # noqa: E402
from MCP_Server import analyzer_link, songcheck  # noqa: E402


class TestTrackRef:
    def test_main_and_master_words(self):
        assert server._track_ref("main") == server.MAIN_TRACK_INDEX
        assert server._track_ref(" Master ") == server.MAIN_TRACK_INDEX

    def test_numbers_stay_one_based(self):
        assert server._track_ref(3) == 2
        assert server._track_ref("3") == 2

    def test_zero_and_junk_are_rejected(self):
        with pytest.raises(ValueError):
            server._track_ref(0)
        with pytest.raises(ValueError):
            server._track_ref("bus")


class TestTools:
    @patch('MCP_Server.server.get_ableton_connection')
    def test_get_track_info_main(self, mock_conn):
        conn = MagicMock()
        conn.send_command.return_value = {"name": "Main", "devices": []}
        mock_conn.return_value = conn
        server.get_track_info(MagicMock(), "main")
        conn.send_command.assert_called_once_with("get_track_info", {"track_index": server.MAIN_TRACK_INDEX})

    @patch('MCP_Server.server.get_ableton_connection')
    def test_get_device_parameters_main(self, mock_conn):
        conn = MagicMock()
        conn.send_command.return_value = {"device_name": "Limiter", "parameters": []}
        mock_conn.return_value = conn
        server.get_device_parameters(MagicMock(), track_index="main", device_index=1)
        assert conn.send_command.call_args[0][1]["track_index"] == server.MAIN_TRACK_INDEX


class TestFaderRule:
    @patch('MCP_Server.server.get_ableton_connection')
    def test_above_0db_is_refused(self, mock_conn):
        result = server.set_track_volume(MagicMock(), track_index=1, volume=0.9)
        assert result.startswith("Not set")
        mock_conn.assert_not_called()

    @patch('MCP_Server.server.get_ableton_connection')
    def test_above_0db_allowed_when_asked(self, mock_conn):
        conn = MagicMock()
        conn.send_command.return_value = {"track_name": "Kick", "volume": 0.9}
        mock_conn.return_value = conn
        result = server.set_track_volume(MagicMock(), track_index=1, volume=0.9, allow_above_0db=True)
        assert "Set 'Kick'" in result

    @patch('MCP_Server.server.get_ableton_connection')
    def test_unity_is_fine(self, mock_conn):
        conn = MagicMock()
        conn.send_command.return_value = {"track_name": "Kick", "volume": 0.85}
        mock_conn.return_value = conn
        assert "Set 'Kick'" in server.set_track_volume(MagicMock(), track_index=1, volume=0.85)


class TestAnalyzerSetupMain:
    @patch('MCP_Server.server.get_ableton_connection')
    def test_main_gets_reserved_track_id(self, mock_conn):
        calls = []
        state = {"loaded": False}

        def send(cmd, params=None):
            calls.append((cmd, params))
            if cmd == "get_session_info":
                return {"track_count": 2}
            if cmd == "get_track_info":
                devs = [{"name": "Limiter"}] + ([{"name": "MCP Mix Analyzer"}] if state["loaded"] else [])
                return {"name": "Main", "devices": devs}
            if cmd == "load_browser_item":
                state["loaded"] = True
                return {}
            return {}
        conn = MagicMock()
        conn.send_command.side_effect = send
        mock_conn.return_value = conn
        result = server.analyzer_setup(MagicMock(), tracks="main")
        assert "Main (Main): analyzer ready, Track ID 127" in result
        load = [p for c, p in calls if c == "load_browser_item"][0]
        assert load["track_index"] == server.MAIN_TRACK_INDEX
        setp = [p for c, p in calls if c == "set_device_parameter"][0]
        assert setp["value"] == 1.0 and setp["device_index"] == 1


class TestMainAnalyzerReporting:
    def test_split_main(self):
        main, rest = analyzer_link.split_main({1: {"peak_db": -9}, 127: {"peak_db": -3}})
        assert main == {"peak_db": -3} and list(rest) == [1]

    def test_main_peak_line(self):
        assert songcheck.main_peak_line([None, -6.5, -3.25]) == (
            "Main: highest peak -3.2 dBFS (headroom 3.2 dB, Main analyzer, before the Main fader).")
        assert songcheck.main_peak_line([None]) == ""
        assert songcheck.main_peak_line([-120.0]).startswith("Main: silent")


class TestAnalyzerMoveNote:
    def test_moved(self):
        note = server._analyzer_move_note({"analyzer_move": "moved",
                                           "devices_after": ["EQ", "Pro-C 3", "MCP Mix Analyzer"]})
        assert "in front of the MCP Mix Analyzer" in note and "EQ > Pro-C 3 > MCP Mix Analyzer" in note

    def test_error(self):
        assert "WARNING" in server._analyzer_move_note({"analyzer_move": "error: nope"})

    def test_nothing(self):
        assert server._analyzer_move_note({"analyzer_move": None}) == ""


class TestStartPlaybackAtBar:
    @patch('MCP_Server.server._get_time_signature', return_value=(4, 4))
    @patch('MCP_Server.server.get_ableton_connection')
    def test_positions_first_then_starts(self, mock_conn, _sig):
        conn = MagicMock()
        conn.send_command.side_effect = lambda cmd, params=None: {"time": 8.0} if cmd == "start_playback" else {}
        mock_conn.return_value = conn
        result = server.start_playback(MagicMock(), bar=3)
        cmds = [c[0] for c in conn.send_command.call_args_list]
        assert cmds[0] == ("set_song_time", {"time": 8.0})
        assert cmds[1] == ("start_playback",)
        assert "bar 3" in result
