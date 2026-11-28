"""live_mixcheck applies fader gain, skips muted tracks and honours levels="pre" (Live mocked)."""
import os
import sys
import tempfile
from unittest.mock import MagicMock, patch

_mock_fastmcp = MagicMock()
_mock_fastmcp.FastMCP.return_value.tool.return_value = lambda fn: fn
sys.modules['mcp'] = MagicMock()
sys.modules['mcp.server'] = MagicMock()
sys.modules['mcp.server.fastmcp'] = _mock_fastmcp

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))

from MCP_Server import server


def _summary(level, peak):
    return {"bands_db": [level] * 10, "mid_db": level + 10, "side_db": -80.0,
            "side_minus_mid_db": -80.0 - (level + 10), "correlation": 0.99, "peak_db": peak,
            "rate_mismatch": False}


TRACKS = {
    0: {"name": "bass", "mute": False, "solo": False, "is_group_track": False},
    1: {"name": "lead", "mute": False, "solo": False, "is_group_track": False},
    2: {"name": "old_take", "mute": True, "solo": False, "is_group_track": False},
}
FADERS = {0: "0.0 dB", 1: "-20.0 dB", 2: "0.0 dB"}


def _fake_ableton(tmp):
    ableton = MagicMock()

    def send(cmd, params=None):
        if cmd == "get_session_info":
            return {"file_path": os.path.join(tmp, "song.als")}
        if cmd == "get_track_info":
            return TRACKS[params["track_index"]]
        if cmd == "get_track_volume":
            return {"volume": 0.5, "volume_display": FADERS[params["track_index"]]}
        raise AssertionError(cmd)
    ableton.send_command.side_effect = send
    return ableton


def _heard():
    return {"frames": 30, "unparsed": 0, "raw_samples": [],
            "tracks": {1: _summary(-30.0, -6.0), 2: _summary(-30.0, -6.0), 3: _summary(-30.0, -6.0)}}


def test_post_fader_default_finds_buried_lead_and_skips_muted():
    with tempfile.TemporaryDirectory() as tmp, \
            patch.object(server, "get_ableton_connection", return_value=_fake_ableton(tmp)), \
            patch.object(server._import_analyzer_link(), "listen", return_value=_heard()):
        text = server.live_mixcheck(None, seconds=1)
    assert "lead: Sits 20.0 dB" in text
    assert "Skipped (muted): old_take" in text
    assert "old_take [" not in text
    assert "Levels: post-fader" in text


def test_pre_fader_mode_skips_balance():
    with tempfile.TemporaryDirectory() as tmp, \
            patch.object(server, "get_ableton_connection", return_value=_fake_ableton(tmp)), \
            patch.object(server._import_analyzer_link(), "listen", return_value=_heard()):
        text = server.live_mixcheck(None, seconds=1, levels="pre")
    assert "level_hierarchy" not in text and "Sits 20.0 dB" not in text
    assert "PRE-fader" in text


def test_bad_levels_value():
    assert "must be" in server.live_mixcheck(None, levels="sideways")
