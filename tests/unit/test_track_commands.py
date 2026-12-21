"""Unit tests for track-level MCP tools."""
import sys
import os
from unittest.mock import MagicMock, patch

# Mock MCP dependencies before importing server
_mock_mcp_module = MagicMock()
_mock_fastmcp = MagicMock()
_mock_fastmcp.FastMCP.return_value.tool.return_value = lambda fn: fn
sys.modules['mcp'] = _mock_mcp_module
sys.modules['mcp.server'] = MagicMock()
sys.modules['mcp.server.fastmcp'] = _mock_fastmcp

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))

from MCP_Server.server import (
    delete_track,
    get_track_deletion_status,
    get_track_volume,
    set_track_volume,
)


class TestDeleteTrackSafetyGuard:
    """Prevent deleting the final remaining session track."""

    @patch('MCP_Server.server.get_ableton_connection')
    def test_blocks_delete_by_index_when_only_one_track_remains(self, mock_conn):
        mock_ableton = MagicMock()
        mock_ableton.send_command.return_value = {"track_count": 1}
        mock_conn.return_value = mock_ableton

        result = delete_track(MagicMock(), track_index=1)

        assert "Cannot delete the last remaining session track" in result
        assert "Create a new track before deleting" in result
        mock_ableton.send_command.assert_called_once_with("get_session_info")

    @patch('MCP_Server.server.get_ableton_connection')
    def test_blocks_delete_by_name_when_only_one_track_remains(self, mock_conn):
        mock_ableton = MagicMock()
        mock_ableton.send_command.return_value = {"track_count": 1}
        mock_conn.return_value = mock_ableton

        result = delete_track(MagicMock(), track_index=0, track_name="My Track")

        assert "Cannot delete the last remaining session track" in result
        assert "Create a new track before deleting" in result
        mock_ableton.send_command.assert_called_once_with("get_session_info")


class TestDeleteTrackBehavior:
    """Normal delete behavior when more than one track exists."""

    @patch('MCP_Server.server.get_ableton_connection')
    def test_delete_by_index_still_works_with_multiple_tracks(self, mock_conn):
        mock_ableton = MagicMock()
        mock_ableton.send_command.side_effect = [
            {"track_count": 3},  # get_session_info
            {"deleted_track": "Bass", "remaining_tracks": 2},  # delete_track
        ]
        mock_conn.return_value = mock_ableton

        result = delete_track(MagicMock(), track_index=2, confirm_has_content=True)

        assert "Deleted track 'Bass'" in result
        calls = mock_ableton.send_command.call_args_list
        assert calls[1][0][0] == "delete_track"
        assert calls[1][0][1]["track_index"] == 1  # 2 -> 1

    @patch('MCP_Server.server.get_ableton_connection')
    def test_delete_by_name_resolves_and_deletes(self, mock_conn):
        mock_ableton = MagicMock()
        mock_ableton.send_command.side_effect = [
            {"track_count": 3},  # get_session_info
            {"name": "Drums"},   # get_track_info index 0
            {"name": "Bass"},    # get_track_info index 1
            {"deleted_track": "Bass", "remaining_tracks": 2},  # delete_track
        ]
        mock_conn.return_value = mock_ableton

        result = delete_track(MagicMock(), track_index=0, track_name="Bass",
                              confirm_has_content=True)

        assert "Deleted track 'Bass'" in result
        delete_call = mock_ableton.send_command.call_args_list[-1]
        assert delete_call[0][0] == "delete_track"
        assert delete_call[0][1]["track_index"] == 1


class TestTrackDeletionStatus:
    """Tests for get_track_deletion_status precheck tool."""

    @patch('MCP_Server.server.get_ableton_connection')
    def test_reports_blocked_when_one_track_remains(self, mock_conn):
        mock_ableton = MagicMock()
        mock_ableton.send_command.return_value = {"track_count": 1}
        mock_conn.return_value = mock_ableton

        result = get_track_deletion_status(MagicMock())

        assert "Track deletion blocked" in result
        assert "Create a new track before deleting" in result

    @patch('MCP_Server.server.get_ableton_connection')
    def test_reports_max_deletions_when_multiple_tracks_exist(self, mock_conn):
        mock_ableton = MagicMock()
        mock_ableton.send_command.return_value = {"track_count": 4}
        mock_conn.return_value = mock_ableton

        result = get_track_deletion_status(MagicMock())

        assert "Track deletion available" in result
        assert "up to 3 more track(s)" in result


class TestTrackVolumeDisplay:
    """Fader readout comes from Live's own display string, never a formula."""

    @patch('MCP_Server.server.get_ableton_connection')
    def test_set_volume_prints_live_display_string(self, mock_conn):
        mock_ableton = MagicMock()
        mock_ableton.send_command.return_value = {
            "track_name": "Bass", "volume": 0.7, "volume_display": "-3.2 dB",
        }
        mock_conn.return_value = mock_ableton

        result = set_track_volume(MagicMock(), track_index=1, volume=0.7)

        assert result == "Set 'Bass' fader to 0.7000 (Live shows -3.2 dB)"

    @patch('MCP_Server.server.get_ableton_connection')
    def test_set_volume_without_display_prints_only_normalized_value(self, mock_conn):
        mock_ableton = MagicMock()
        mock_ableton.send_command.return_value = {"track_name": "Bass", "volume": 0.7}
        mock_conn.return_value = mock_ableton

        result = set_track_volume(MagicMock(), track_index=1, volume=0.7)

        assert result == "Set 'Bass' fader to 0.7000"
        assert "dB" not in result

    @patch('MCP_Server.server.get_ableton_connection')
    def test_get_volume_prints_live_display_string(self, mock_conn):
        mock_ableton = MagicMock()
        mock_ableton.send_command.return_value = {
            "track_name": "Bass", "volume": 0.7, "volume_min": 0.0,
            "volume_max": 1.0, "volume_display": "-3.2 dB", "panning": 0.0,
        }
        mock_conn.return_value = mock_ableton

        result = get_track_volume(MagicMock(), track_index=1)

        assert "Volume: 0.7000 (range 0.00–1.00) (Live shows -3.2 dB)" in result
        assert "≈" not in result

    @patch('MCP_Server.server.get_ableton_connection')
    def test_get_volume_without_display_omits_db_claim(self, mock_conn):
        mock_ableton = MagicMock()
        mock_ableton.send_command.return_value = {
            "track_name": "Bass", "volume": 0.7, "volume_min": 0.0,
            "volume_max": 1.0, "panning": 0.0,
        }
        mock_conn.return_value = mock_ableton

        result = get_track_volume(MagicMock(), track_index=1)

        assert "Volume: 0.7000 (range 0.00–1.00)\n" in result
        assert "Live shows" not in result


def _info(name, devices=0, session_clips=0, arrangement=None, group=False):
    return {"index": 1, "track_number": 2, "name": name, "is_group_track": group,
            "devices": [{"name": "EQ"}] * devices,
            "clip_slots": [{"has_clip": True}] * session_clips,
            "arrangement_clip_count": arrangement}


class TestDeleteTrackContentGuard:
    """Tracks with content are refused unless the user confirmed."""

    def _run(self, info, arrangement_reply=None, **kw):
        mock_ableton = MagicMock()
        replies = {"get_session_info": {"track_count": 3},
                   "get_track_info": info,
                   "get_arrangement_info": arrangement_reply or {"tracks": []},
                   "delete_track": {"deleted_track": info["name"], "remaining_tracks": 2}}
        mock_ableton.send_command.side_effect = lambda cmd, params=None: replies[cmd]
        with patch('MCP_Server.server.get_ableton_connection', return_value=mock_ableton):
            result = delete_track(MagicMock(), track_index=2, **kw)
        cmds = [c[0][0] for c in mock_ableton.send_command.call_args_list]
        return result, cmds

    def test_arrangement_only_track_is_refused(self):
        result, cmds = self._run(_info("Vox", arrangement=4))
        assert "Not deleted" in result and "4 arrangement clip(s)" in result
        assert "delete_track" not in cmds

    def test_arrangement_counts_are_read_when_the_remote_script_omits_them(self):
        reply = {"tracks": [{"index": 1, "clip_count": 2}]}
        result, cmds = self._run(_info("Vox"), arrangement_reply=reply)
        assert "2 arrangement clip(s)" in result
        assert "delete_track" not in cmds

    def test_unreadable_arrangement_is_refused(self):
        result, cmds = self._run(_info("Vox"))
        assert "could not be checked" in result
        assert "delete_track" not in cmds

    def test_group_track_is_refused(self):
        result, cmds = self._run(_info("Drums", group=True))
        assert "group track" in result
        assert "delete_track" not in cmds

    def test_truly_empty_track_is_deleted(self):
        result, cmds = self._run(_info("Spare", arrangement=0))
        assert "Deleted track 'Spare'" in result
        assert cmds[-1] == "delete_track"

    def test_confirmed_delete_skips_the_guard(self):
        result, cmds = self._run(_info("Vox", devices=2, arrangement=4), confirm_has_content=True)
        assert "Deleted track 'Vox'" in result
        assert "get_track_info" not in cmds
