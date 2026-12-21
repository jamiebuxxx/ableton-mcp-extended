"""Unit tests for session hygiene (module and MCP tool)."""
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

_mock_mcp_module = MagicMock()
_mock_fastmcp = MagicMock()
_mock_fastmcp.FastMCP.return_value.tool.return_value = lambda fn: fn
sys.modules['mcp'] = _mock_mcp_module
sys.modules['mcp.server'] = MagicMock()
sys.modules['mcp.server.fastmcp'] = _mock_fastmcp

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))

from MCP_Server import hygiene as hyg
from MCP_Server.server import session_hygiene

ACR = hyg.acronym_set()


def _track(num, name, devices=1, clips=0, ret=False, solo=False, arm=False, mute=False,
           arrangement=0, group=False):
    return {"index": num - 1, "track_number": num, "name": name, "is_return_track": ret,
            "is_group_track": group, "arrangement_clip_count": arrangement,
            "solo": solo, "arm": arm, "mute": mute, "volume": 0.85, "panning": 0.0,
            "clip_slots": [{"index": i, "has_clip": True} for i in range(clips)],
            "devices": [{"index": i, "name": "EQ", "class_name": "X"} for i in range(devices)]}


class TestNormalize:
    def test_spaces_hyphens_and_specials_become_underscores(self):
        assert hyg.normalize_track_name("Kick (dry) - take 2!", ACR) == "Kick_dry_take_2"

    def test_known_acronyms_are_uppercased_case_insensitively(self):
        assert hyg.normalize_track_name("dfam kick dry", ACR) == "DFAM_kick_dry"
        assert hyg.normalize_track_name("opxy audio capture", ACR) == "OPXY_audio_capture"
        assert hyg.normalize_track_name("p12 Pad Wet", ACR) == "P12_Pad_Wet"

    def test_other_capitalization_is_left_alone(self):
        assert hyg.normalize_track_name("snare_top", ACR) == "snare_top"
        assert hyg.normalize_track_name("Snare Top", ACR) == "Snare_Top"

    def test_already_compliant_name_is_unchanged(self):
        assert hyg.normalize_track_name("DFAM_Kick_Dry", ACR) == "DFAM_Kick_Dry"

    def test_hyphenated_hardware_name_is_kept_whole(self):
        assert hyg.normalize_track_name("OP-XY_MT1", ACR) == "OP-XY_MT1"
        assert hyg.normalize_track_name("op-xy audio", ACR) == "OP-XY_audio"
        assert hyg.normalize_track_name("My OP-XY Kick", ACR) == "My_OP-XY_Kick"
        assert hyg.normalize_track_name("OP-XY_AT1", ACR) == "OP-XY_AT1"  # idempotent

    def test_hyphen_inside_other_words_still_splits(self):
        assert hyg.normalize_track_name("JaM-Verb", ACR) == "JaM_Verb"
        assert hyg.normalize_track_name("TOP-XYZ", ACR) == "TOP_XYZ"

    def test_nothing_usable_returns_empty(self):
        assert hyg.normalize_track_name("---", ACR) == ""

    def test_extra_acronyms_and_env(self):
        assert hyg.normalize_track_name("ob6 pad", hyg.acronym_set(["OB6"])) == "OB6_pad"
        with patch.dict(os.environ, {"ABLETON_MCP_ACRONYMS": "TB303, JX3P"}):
            assert hyg.normalize_track_name("tb303 bass", hyg.acronym_set()) == "TB303_bass"

    def test_default_name_detection(self):
        for name in ("1-MIDI", "12-Audio", "MIDI", "Audio 3", "audio"):
            assert hyg.is_default_name(name), name
        for name in ("DFAM_Kick", "Audio_Capture", "MIDI_Notes"):
            assert not hyg.is_default_name(name), name


class TestAnalyze:
    def test_plans_rename_and_leaves_compliant_tracks(self):
        res = hyg.analyze_session([_track(1, "dfam kick"), _track(2, "Bass_Dry")], ACR)
        assert [(r["track_number"], r["new"]) for r in res["renames"]] == [(1, "DFAM_kick")]
        assert res["ok"] == 1

    def test_default_names_are_flagged_not_renamed(self):
        res = hyg.analyze_session([_track(5, "5-MIDI")], ACR)
        assert res["renames"] == []
        assert res["flags"][0]["kind"] == "default_name"

    def test_collision_is_flagged_and_not_renamed(self):
        res = hyg.analyze_session([_track(1, "Kick Dry"), _track(2, "Kick_Dry")], ACR)
        assert res["renames"] == []
        kinds = [f["kind"] for f in res["flags"]]
        assert kinds.count("duplicate_name") == 2

    def test_return_prefix_is_kept_and_not_passed_to_setter(self):
        res = hyg.analyze_session([_track(3, "A-Long Reverb", ret=True, devices=1)], ACR)
        r = res["renames"][0]
        assert r["new"] == "Long_Reverb"        # what set_track_name receives
        assert r["display"] == "A-Long_Reverb"  # what Live will show

    def test_clean_return_with_prefix_is_not_a_rename(self):
        res = hyg.analyze_session([_track(3, "A-Reverb", ret=True)], ACR)
        assert res["renames"] == []

    def test_solo_arm_mute_and_empty_flags(self):
        res = hyg.analyze_session([
            _track(1, "Kick", solo=True), _track(2, "Snare", arm=True),
            _track(3, "Hat", mute=True), _track(4, "Unused", devices=0, clips=0)], ACR)
        kinds = sorted(f["kind"] for f in res["flags"])
        assert kinds == ["armed", "empty_track", "muted", "solo_on"]

    def test_track_with_clip_but_no_devices_is_not_empty(self):
        res = hyg.analyze_session([_track(1, "Loop", devices=0, clips=1)], ACR)
        assert [f for f in res["flags"] if f["kind"] == "empty_track"] == []

    def test_arrangement_only_track_is_not_empty(self):
        # Regression: tracks holding only arrangement clips were flagged empty.
        res = hyg.analyze_session([_track(1, "Lead_Vox", devices=0, clips=0, arrangement=3)], ACR)
        assert [f for f in res["flags"] if f["kind"] == "empty_track"] == []

    def test_unknown_arrangement_is_not_called_empty(self):
        res = hyg.analyze_session([_track(1, "Lead_Vox", devices=0, clips=0, arrangement=None)], ACR)
        assert [f for f in res["flags"] if f["kind"] == "empty_track"] == []

    def test_group_track_is_never_empty(self):
        res = hyg.analyze_session([_track(1, "Drums", devices=0, clips=0, group=True)], ACR)
        assert [f for f in res["flags"] if f["kind"] == "empty_track"] == []

    def test_report_marks_preview(self):
        text = hyg.format_report(hyg.analyze_session([_track(1, "dfam kick")], ACR))
        assert text.startswith("PREVIEW - nothing changed.")
        assert "'dfam kick' -> 'DFAM_kick'" in text


def _fake_live(tracks, file_path="", arrangement=None):
    calls = []

    def send(command, params=None):
        params = params or {}
        calls.append((command, params))
        if command == "get_session_info":
            n_ret = len([t for t in tracks if t["is_return_track"]])
            return {"tempo": 120.0, "signature_numerator": 4, "signature_denominator": 4,
                    "track_count": len(tracks) - n_ret, "return_track_count": n_ret,
                    "file_path": file_path, "master_track": {"name": "Master", "volume": 0.85, "panning": 0.0}}
        if command == "get_track_info":
            return tracks[params["track_index"]]
        if command == "get_device_parameters":
            return {"device_name": "EQ", "parameters": []}
        if command == "get_cue_points":
            return {"cue_points": []}
        if command == "get_arrangement_info":
            if arrangement is None:
                raise RuntimeError("arrangement unavailable")
            return {"tracks": [{"index": i, "clip_count": n} for i, n in arrangement.items()]}
        if command == "set_track_name":
            return {"name": params["name"]}
        raise AssertionError("Unexpected command: {0}".format(command))

    conn = MagicMock()
    conn.send_command.side_effect = send
    return conn, calls


class TestHygieneTool:
    @patch('MCP_Server.server.get_ableton_connection')
    def test_preview_changes_nothing(self, mock_conn):
        tracks = [_track(1, "dfam kick"), _track(2, "5-MIDI")]
        mock_conn.return_value, calls = _fake_live(tracks)
        result = session_hygiene(MagicMock())
        assert "PREVIEW" in result and "'dfam kick' -> 'DFAM_kick'" in result
        assert "default name" in result
        assert not [c for c in calls if c[0] == "set_track_name"]

    @patch('MCP_Server.server.get_ableton_connection')
    def test_apply_saves_snapshot_first_then_renames_zero_based(self, mock_conn):
        with tempfile.TemporaryDirectory() as tmp:
            tracks = [_track(1, "dfam kick"), _track(2, "Bass_Dry")]
            set_path = str(Path(tmp) / "song Project" / "song.als")
            mock_conn.return_value, calls = _fake_live(tracks, file_path=set_path)
            result = session_hygiene(MagicMock(), apply=True)
            assert "Saved snapshot" in result and "pre_hygiene" in result
            assert list((Path(tmp) / "song Project" / "snapshots").glob("*_pre_hygiene.json"))
            renames = [c for c in calls if c[0] == "set_track_name"]
            assert renames == [("set_track_name", {"track_index": 0, "name": "DFAM_kick"})]
            assert "rename(s) applied" in result

    @patch('MCP_Server.server.get_ableton_connection')
    def test_apply_with_nothing_to_rename_skips_snapshot(self, mock_conn):
        with tempfile.TemporaryDirectory() as tmp:
            tracks = [_track(1, "Bass_Dry")]
            set_path = str(Path(tmp) / "p" / "s.als")
            mock_conn.return_value, calls = _fake_live(tracks, file_path=set_path)
            result = session_hygiene(MagicMock(), apply=True)
            assert "Saved snapshot" not in result
            assert not (Path(tmp) / "p" / "snapshots").exists()

    @patch('MCP_Server.server.get_ableton_connection')
    def test_return_rename_sends_name_without_prefix(self, mock_conn):
        tracks = [_track(1, "Kick"), _track(2, "A-Long Reverb", ret=True)]
        with tempfile.TemporaryDirectory() as tmp:
            mock_conn.return_value, calls = _fake_live(tracks, file_path=str(Path(tmp) / "p" / "s.als"))
            session_hygiene(MagicMock(), apply=True)
            renames = [c[1] for c in calls if c[0] == "set_track_name"]
            assert renames == [{"track_index": 1, "name": "Long_Reverb"}]

    @patch('MCP_Server.server.get_ableton_connection')
    def test_old_remote_script_arrangement_clips_are_looked_up(self, mock_conn):
        # Older Remote Script: get_track_info has no arrangement_clip_count.
        vox = _track(1, "Lead_Vox", devices=0, clips=0)
        spare = _track(2, "Spare", devices=0, clips=0)
        del vox["arrangement_clip_count"], spare["arrangement_clip_count"]
        mock_conn.return_value, _ = _fake_live([vox, spare], arrangement={0: 5, 1: 0})
        result = session_hygiene(MagicMock())
        assert "Track 1 'Lead_Vox'" not in result
        assert "Track 2 'Spare': no devices" in result

    @patch('MCP_Server.server.get_ableton_connection')
    def test_unreadable_arrangement_flags_nothing_empty(self, mock_conn):
        vox = _track(1, "Lead_Vox", devices=0, clips=0)
        del vox["arrangement_clip_count"]
        mock_conn.return_value, _ = _fake_live([vox], arrangement=None)
        result = session_hygiene(MagicMock())
        assert "no devices" not in result

    @patch('MCP_Server.server.get_ableton_connection')
    def test_apply_report_shows_new_names_in_flags(self, mock_conn):
        with tempfile.TemporaryDirectory() as tmp:
            tracks = [_track(1, "dfam kick", devices=0, clips=0)]
            mock_conn.return_value, _ = _fake_live(tracks, file_path=str(Path(tmp) / "p" / "s.als"))
            result = session_hygiene(MagicMock(), apply=True)
            assert "Track 1 'DFAM_kick': no devices, no session clips and no arrangement clips" in result
            assert "Track 1 'dfam kick': no devices" not in result
