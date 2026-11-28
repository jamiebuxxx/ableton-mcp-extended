"""Role suggestions: guesses from the spectrum, never written to the intent file."""
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

_mock_fastmcp = MagicMock()
_mock_fastmcp.FastMCP.return_value.tool.return_value = lambda fn: fn
sys.modules['mcp'] = MagicMock()
sys.modules['mcp.server'] = MagicMock()
sys.modules['mcp.server.fastmcp'] = _mock_fastmcp

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))

from MCP_Server import server
from MCP_Server import songcheck as sc

KEYS = ["31.5", "63.0", "125", "250", "500", "1000", "2000", "4000", "8000", "16000"]


def agg(bands, crest, corr=0.99, side=-40.0):
    return {"slices_active": 3, "bands_median": dict(zip(KEYS, bands)), "crest_median": crest,
            "corr_median": corr, "side_mid_median": side}


LOW = [-30, -20, -22, -40, -50, -60, -65, -70, -75, -80]
HIGH = [-90, -85, -80, -70, -60, -50, -40, -25, -22, -28]
MID = [-80, -70, -50, -30, -28, -28, -32, -45, -55, -65]


class TestGuess:
    def test_low_sustained_mono_is_bass(self):
        g = sc.guess_role(agg(LOW, crest=8.0))
        assert (g["role"], g["confidence"]) == ("bass", "likely")

    def test_low_spiky_is_kick(self):
        assert sc.guess_role(agg(LOW, crest=18.0))["role"] == "kick"

    def test_high_spiky_is_hat(self):
        assert sc.guess_role(agg(HIGH, crest=18.0))["role"] == "hat"

    def test_mid_sustained_is_pad_or_keys(self):
        assert sc.guess_role(agg(MID, crest=8.0, corr=0.5, side=-6.0))["role"] == "pad"
        assert sc.guess_role(agg(MID, crest=8.0))["role"] == "keys"

    def test_unclear_and_silent(self):
        assert sc.guess_role(agg(HIGH, crest=12.0)) is None
        assert sc.guess_role({"slices_active": 0}) is None

    def test_rows_and_text(self):
        rows = sc.suggest_roles({"OP-XY_a": agg(LOW, 8.0), "kick": agg(LOW, 18.0), "hats": agg(HIGH, 12.0)},
                                {"OP-XY_a": "other", "kick": "kick", "hats": "hat"})
        text = sc.format_role_suggestions(rows, "test")
        assert 'mixcheck_accept(track="OP-XY_a", role="bass")' in text
        assert 'track="kick"' not in text and "kick: kick agrees" in text
        assert "hats: now hat; no clear guess" in text
        assert "never hide a flag" in text


class TestTool:
    def setup_method(self):
        server._song_job["job"] = None

    def test_live_fallback_does_not_write_intent(self):
        heard = {"frames": 10, "tracks": {1: {"bands_db": LOW, "mid_db": -14.0, "side_db": -60.0,
                                              "side_minus_mid_db": -46.0, "correlation": 0.99, "peak_db": -6.0}}}
        conn = MagicMock()
        conn.send_command.side_effect = lambda cmd, params=None: (
            {"name": "OP-XY_a", "mute": False, "solo": False, "is_group_track": False}
            if cmd == "get_track_info" else {"volume": 0.85, "volume_display": "0.0 dB"})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "intent.json"
            path.write_text(json.dumps({"accepted": [], "roles": {}}))
            before = path.read_text()
            with patch.object(server, "get_ableton_connection", return_value=conn), \
                    patch.object(server, "_mixcheck_intent_path", return_value=path), \
                    patch.object(server._import_analyzer_link(), "listen", return_value=heard):
                text = server.suggest_roles(None, seconds=1)
            assert path.read_text() == before
        assert 'mixcheck_accept(track="OP-XY_a", role="bass")' in text and "1s of live playback" in text

    def test_uses_last_song_run(self):
        job = MagicMock()
        job.slices = [{"index": 0, "start_bar": 1, "end_bar": 16, "seconds": 30.0, "tracks": {}}]
        job.is_running.return_value = False
        server._song_job["job"] = job
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(server, "_mixcheck_intent_path", return_value=Path(tmp) / "i.json"), \
                patch.object(server._import_analyzer_link(), "listen") as listen:
            text = server.suggest_roles(None)
        listen.assert_not_called()
        assert "the last analyze_song run (1 slices)" in text
        server._song_job["job"] = None
