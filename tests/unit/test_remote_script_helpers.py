"""Unit tests for AbletonMCP Remote Script helpers."""

import os
import sys
import types
from unittest.mock import MagicMock


class _StubControlSurface:
    def __init__(self, c_instance):
        pass

    def log_message(self, msg):
        pass


_framework = types.ModuleType("_Framework")
_cs_module = types.ModuleType("_Framework.ControlSurface")
_cs_module.ControlSurface = _StubControlSurface
sys.modules.setdefault("_Framework", _framework)
sys.modules.setdefault("_Framework.ControlSurface", _cs_module)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from AbletonMCP_Remote_Script import AbletonMCP  # noqa: E402


class _NormalTrack:
    is_foldable = False

    def __init__(self, name="Track", arm=False, has_midi_input=True,
                 has_audio_input=False, arrangement_clips=None):
        self.name = name
        self.arm = arm
        self.mute = False
        self.solo = False
        self.has_midi_input = has_midi_input
        self.has_audio_input = has_audio_input
        self.clip_slots = []
        self.devices = []
        self.arrangement_clips = list(arrangement_clips or [])
        self.mixer_device = MagicMock()
        self.mixer_device.volume.value = 0.85
        self.mixer_device.panning.value = 0.0


class _GroupTrack:
    is_foldable = True

    def __init__(self, name="Mix Bus"):
        self.name = name
        self.mute = False
        self.solo = False
        self.has_midi_input = False
        self.has_audio_input = False
        self.clip_slots = []
        self.devices = []
        self.mixer_device = MagicMock()
        self.mixer_device.volume.value = 0.85
        self.mixer_device.panning.value = 0.0

    @property
    def arm(self):
        raise RuntimeError("Master and Return Tracks have no 'Arm' state!")

    @property
    def arrangement_clips(self):
        raise RuntimeError(
            "Master, Group and Return Tracks have no arrangement clips")


class _ReturnTrack:
    is_foldable = False

    def __init__(self, name="A-Reverb", devices=()):
        self.name = name
        self.mute = False
        self.solo = False
        self.devices = list(devices)
        self.mixer_device = MagicMock()
        self.mixer_device.volume.value = 0.85
        self.mixer_device.panning.value = 0.0

    @property
    def arm(self):
        raise RuntimeError("Master and Return Tracks have no 'Arm' state!")

    @property
    def clip_slots(self):
        raise RuntimeError("return track clip_slots must not be read")


def _make_script(tracks=(), return_tracks=()):
    script = AbletonMCP.__new__(AbletonMCP)
    script._song = MagicMock()
    script._song.tracks = list(tracks)
    script._song.return_tracks = list(return_tracks)
    script._song.master_track = MagicMock()
    return script


class TestGetTrackInfoOnGroupTrack:
    def test_returns_info_without_raising(self):
        script = _make_script([_GroupTrack("Mix Bus")])

        result = script._get_track_info(0)

        assert result["name"] == "Mix Bus"
        assert result["is_group_track"] is True
        assert result["arm"] is None

    def test_normal_track_still_reports_arm(self):
        script = _make_script([_NormalTrack("Synth", arm=True)])

        result = script._get_track_info(0)

        assert result["arm"] is True
        assert result["is_group_track"] is False


class TestGetTrackInfoOnReturnTrack:
    def test_return_track_resolved_after_session_tracks(self):
        device = MagicMock()
        device.name = "Reverb"
        device.class_name = "Reverb"
        script = _make_script(
            [_NormalTrack("Synth")],
            [_ReturnTrack("A-Reverb", devices=[device]), _ReturnTrack("B-Delay")],
        )
        script._get_device_type = MagicMock(return_value="audio_effect")

        result = script._get_track_info(1)

        assert result["name"] == "A-Reverb"
        assert result["index"] == 1
        assert result["track_number"] == 2
        assert result["is_return_track"] is True
        assert result["clip_slots"] == []
        assert result["arm"] is None
        assert [d["name"] for d in result["devices"]] == ["Reverb"]
        assert script._get_track_info(2)["name"] == "B-Delay"

    def test_session_track_keeps_fields_and_adds_track_number(self):
        script = _make_script([_NormalTrack("Synth")], [_ReturnTrack()])

        result = script._get_track_info(0)

        assert result["index"] == 0
        assert result["track_number"] == 1
        assert "is_return_track" not in result
        assert result["is_midi_track"] is True

    def test_index_past_return_tracks_raises(self):
        script = _make_script([_NormalTrack("Synth")], [_ReturnTrack()])
        script.log_message = MagicMock()

        try:
            script._get_track_info(2)
        except IndexError:
            pass
        else:
            raise AssertionError("expected IndexError")


class TestTrackVolumeDisplay:
    def _volume_track(self):
        track = _NormalTrack("Bass")
        vol = MagicMock()
        vol.value = 0.7
        vol.min = 0.0
        vol.max = 1.0
        vol.__str__ = lambda self: "-3.2 dB"
        track.mixer_device.volume = vol
        return track

    def test_get_track_volume_returns_live_display_string(self):
        script = _make_script([self._volume_track()])

        result = script._get_track_volume(0)

        assert result["volume"] == 0.7
        assert result["volume_display"] == "-3.2 dB"

    def test_set_track_volume_returns_live_display_string(self):
        script = _make_script([self._volume_track()])

        result = script._set_track_volume(0, 0.7)

        assert result["volume_display"] == "-3.2 dB"


class TestLoadBrowserItemReportsDevices:
    def _script_with_track(self, track, appended_names):
        script = _make_script([track])
        browser = MagicMock()

        def _load(item):
            for name in appended_names:
                dev = MagicMock()
                dev.name = name
                track.devices.append(dev)

        browser.load_item.side_effect = _load
        app = MagicMock()
        app.browser = browser
        script.application = MagicMock(return_value=app)
        item = MagicMock()
        item.name = "Wavetable"
        script._find_browser_item_by_uri = MagicMock(return_value=item)
        return script

    def test_reports_new_and_all_device_names(self):
        track = _NormalTrack("Synth")
        eq = MagicMock()
        eq.name = "EQ Eight"
        track.devices.append(eq)
        script = self._script_with_track(track, ["Wavetable"])

        result = script._load_browser_item(0, "query:Synths#Wavetable")

        assert result["loaded"] is True
        assert result["new_devices"] == ["Wavetable"]
        assert result["devices_after"] == ["EQ Eight", "Wavetable"]

    def test_duplicate_device_name_still_counts_as_new(self):
        track = _NormalTrack("Synth")
        eq = MagicMock()
        eq.name = "EQ Eight"
        track.devices.append(eq)
        script = self._script_with_track(track, ["EQ Eight"])

        result = script._load_browser_item(0, "uri")

        assert result["new_devices"] == ["EQ Eight"]
        assert result["devices_after"] == ["EQ Eight", "EQ Eight"]


class TestGetArrangementInfoSkipsGroupTracks:
    def test_all_tracks_skips_group(self):
        normal = _NormalTrack("Drums")
        group = _GroupTrack("Mix Bus")
        script = _make_script([group, normal])

        result = script._get_arrangement_info(-1)

        names = [t["name"] for t in result["tracks"]]
        assert names == ["Drums"]

    def test_explicit_group_returns_empty_clips(self):
        script = _make_script([_GroupTrack("Mix Bus")])

        result = script._get_arrangement_info(0)

        assert len(result["tracks"]) == 1
        assert result["tracks"][0]["arrangement_clips"] == []
        assert result["tracks"][0]["is_group_track"] is True

    def test_normal_track_unaffected(self):
        script = _make_script([_NormalTrack("Drums")])

        result = script._get_arrangement_info(0)

        assert result["tracks"][0]["name"] == "Drums"
        assert result["tracks"][0]["is_group_track"] is False


class TestCreateCuePointAssignsName:
    @staticmethod
    def _wire_toggle(script, returned_cue):
        script._song.cue_points = ()

        def toggle():
            script._song.cue_points = (returned_cue,)

        script._song.set_or_delete_cue.side_effect = toggle

    def test_assigns_name_to_created_cue(self):
        script = _make_script()
        cue = MagicMock()
        cue.time = 16.0
        cue.name = ""
        self._wire_toggle(script, cue)

        script._create_cue_point(time=16.0, name="Drop")

        assert cue.name == "Drop"

    def test_blank_name_does_not_overwrite(self):
        script = _make_script()
        cue = MagicMock()
        cue.time = 16.0
        cue.name = "1.1.1"
        self._wire_toggle(script, cue)

        script._create_cue_point(time=16.0, name="")

        assert cue.name == "1.1.1"


class TestGetDeviceParameterDisplay:
    def _script(self):
        param = MagicMock()
        param.name = "HF Gain"
        param.__str__ = lambda self: "10.0 dB"
        other = MagicMock()
        other.name = "LF Gain"
        other.__str__ = lambda self: "0.0 dB"
        device = MagicMock()
        device.name = "EQ"
        device.parameters = [other, param]
        track = _NormalTrack("Synth")
        track.devices = [device]
        return _make_script([track]), param

    def test_returns_current_display_string_by_name(self):
        script, _ = self._script()

        result = script._get_device_parameter_display(0, 0, None, "HF Gain", None)

        assert result == {"parameter_name": "HF Gain", "display_value": "10.0 dB"}

    def test_returns_current_display_string_by_index(self):
        script, _ = self._script()

        result = script._get_device_parameter_display(0, 0, None, None, 1)

        assert result["display_value"] == "10.0 dB"

    def test_does_not_write_the_parameter(self):
        script, param = self._script()
        param.value = 0.25

        script._get_device_parameter_display(0, 0, None, "HF Gain", None)

        assert param.value == 0.25

    def test_command_is_routed_by_process_command(self):
        script, _ = self._script()
        script.log_message = lambda msg: None

        response = script._process_command({
            "type": "get_device_parameter_display",
            "params": {"track_index": 0, "device_index": 0,
                       "chain_index": None, "parameter_index": 1},
        })

        assert response["status"] == "success"
        assert response["result"]["display_value"] == "10.0 dB"


class _Param:
    def __init__(self, name, value=0.0, vmin=0.0, vmax=1.0, display="x"):
        self.name = name
        self.value = value
        self.min = vmin
        self.max = vmax
        self.is_enabled = True
        self.is_quantized = False
        self.value_items = []
        self._display = display

    def __str__(self):
        return self._display


class _Device:
    """Plain device: Device On at parameter 0 plus one more parameter."""

    can_have_chains = False
    can_have_drum_pads = False
    class_name = "Utility"

    def __init__(self, name="Utility"):
        self.name = name
        self.parameters = [_Param("Device On", 1.0), _Param("Gain", 0.5)]
        self.presets = ["Init", "Wide"]
        self.selected_preset_index = 0


class _EditableTrack(_NormalTrack):
    def __init__(self, name="Track", devices=()):
        _NormalTrack.__init__(self, name)
        self.devices = list(devices)

    def delete_device(self, index):
        del self.devices[index]


class _EditableReturn(_ReturnTrack):
    def delete_device(self, index):
        del self.devices[index]


def _make_two_kinds():
    """Song with two session tracks (indexes 0-1) and two returns (2-3)."""
    session = [
        _EditableTrack("Drums", [_Device("Session EQ")]),
        _EditableTrack("Bass"),
    ]
    returns = [
        _EditableReturn("A-Reverb", [_Device("Reverb"), _Device("Utility")]),
        _EditableReturn("B-Delay"),
    ]
    script = _make_script(session, returns)
    script.log_message = lambda msg: None
    return script, session, returns


class TestResolveTrack:
    def test_session_tracks_come_first(self):
        script, session, _ = _make_two_kinds()

        assert script._resolve_track(0) is session[0]
        assert script._resolve_track(1) is session[1]

    def test_return_tracks_follow_session_tracks(self):
        script, _, returns = _make_two_kinds()

        assert script._resolve_track(2) is returns[0]
        assert script._resolve_track(3) is returns[1]

    def test_out_of_range_message_spans_both_kinds(self):
        script, _, _ = _make_two_kinds()

        for bad in (4, -1):
            try:
                script._resolve_track(bad)
            except IndexError as exc:
                assert str(exc) == "Track index {0} out of range (0-3)".format(bad)
            else:
                raise AssertionError("expected IndexError for {0}".format(bad))

    def test_no_return_tracks_behaves_like_session_only(self):
        script = _make_script([_EditableTrack("Only")])

        assert script._resolve_track(0).name == "Only"
        try:
            script._resolve_track(1)
        except IndexError as exc:
            assert str(exc) == "Track index 1 out of range (0-0)"
        else:
            raise AssertionError("expected IndexError")


class TestSetTrackNameOnReturnTrack:
    def test_renames_return_track(self):
        script, session, returns = _make_two_kinds()

        result = script._set_track_name(2, "A-Verb")

        assert result == {"name": "A-Verb"}
        assert returns[0].name == "A-Verb"
        assert [t.name for t in session] == ["Drums", "Bass"]

    def test_renames_session_track_as_before(self):
        script, session, returns = _make_two_kinds()

        script._set_track_name(1, "Sub")

        assert session[1].name == "Sub"
        assert returns[0].name == "A-Reverb"

    def test_index_past_return_tracks_raises(self):
        script, _, _ = _make_two_kinds()

        try:
            script._set_track_name(4, "x")
        except IndexError as exc:
            assert "out of range (0-3)" in str(exc)
        else:
            raise AssertionError("expected IndexError")


class TestLoadBrowserItemOnReturnTrack:
    def test_selects_return_track_and_reports_new_device(self):
        script, _, returns = _make_two_kinds()
        target = returns[1]
        browser = MagicMock()
        browser.load_item.side_effect = lambda item: target.devices.append(_Device("Utility"))
        app = MagicMock()
        app.browser = browser
        script.application = MagicMock(return_value=app)
        item = MagicMock()
        item.name = "Utility"
        script._find_browser_item_by_uri = MagicMock(return_value=item)

        result = script._load_browser_item(3, "query:AudioFx#Utility")

        assert script._song.view.selected_track is target
        assert result["loaded"] is True
        assert result["track_name"] == "B-Delay"
        assert result["new_devices"] == ["Utility"]
        assert result["devices_after"] == ["Utility"]

    def test_index_past_return_tracks_raises(self):
        script, _, _ = _make_two_kinds()

        try:
            script._load_browser_item(4, "uri")
        except IndexError as exc:
            assert "out of range (0-3)" in str(exc)
        else:
            raise AssertionError("expected IndexError")


class TestDeviceHandlersOnReturnTrack:
    def test_get_device_parameters(self):
        script, _, _ = _make_two_kinds()

        result = script._get_device_parameters(2, 0)

        assert result["device_name"] == "Reverb"
        assert [p["name"] for p in result["parameters"]] == ["Device On", "Gain"]

    def test_set_device_parameter_writes_return_track_device(self):
        script, session, returns = _make_two_kinds()
        gain = returns[0].devices[1].parameters[1]

        result = script._set_device_parameter(2, 1, None, "Gain", None, 0.75)

        assert gain.value == 0.75
        assert result["parameter_name"] == "Gain"
        assert session[0].devices[0].parameters[1].value == 0.5

    def test_set_device_enabled(self):
        script, _, returns = _make_two_kinds()

        result = script._set_device_enabled(2, 0, None, False)

        assert result == {"device_name": "Reverb", "is_active": False}
        assert returns[0].devices[0].parameters[0].value == 0.0

    def test_delete_device_removes_only_the_named_return_device(self):
        script, session, returns = _make_two_kinds()

        result = script._delete_device(2, 1)

        assert result == {"deleted_device": "Utility", "remaining_devices": 1}
        assert [d.name for d in returns[0].devices] == ["Reverb"]
        assert [d.name for d in session[0].devices] == ["Session EQ"]

    def test_navigate_preset(self):
        script, _, returns = _make_two_kinds()

        result = script._navigate_preset(2, 0, None, "next")

        assert result["preset_name"] == "Wide"
        assert returns[0].devices[0].selected_preset_index == 1

    def test_get_chain_info_resolves_return_track(self):
        script, _, _ = _make_two_kinds()

        # Reverb is not a rack: reaching this error proves the device resolved.
        try:
            script._get_chain_info(2, 0)
        except ValueError as exc:
            assert "'Reverb' is not a rack" in str(exc)
        else:
            raise AssertionError("expected ValueError")

    def test_get_drum_pad_info_resolves_return_track(self):
        script, _, _ = _make_two_kinds()

        try:
            script._get_drum_pad_info(2, 0)
        except ValueError as exc:
            assert "'Reverb' is not a Drum Rack" in str(exc)
        else:
            raise AssertionError("expected ValueError")

    def test_device_index_out_of_range_names_the_return_track(self):
        script, _, _ = _make_two_kinds()

        try:
            script._get_device_parameters(3, 0)
        except IndexError as exc:
            assert "on track 'B-Delay'" in str(exc)
        else:
            raise AssertionError("expected IndexError")

    def test_track_index_past_return_tracks_raises(self):
        script, _, _ = _make_two_kinds()

        for call in (
            lambda: script._get_device_parameters(4, 0),
            lambda: script._set_device_parameter(4, 0, None, "Gain", None, 0.5),
            lambda: script._set_device_enabled(4, 0, None, True),
            lambda: script._delete_device(4, 0),
            lambda: script._navigate_preset(4, 0, None, "current"),
            lambda: script._get_chain_info(4, 0),
            lambda: script._get_drum_pad_info(4, 0),
        ):
            try:
                call()
            except IndexError as exc:
                assert "Track index 4 out of range (0-3)" in str(exc)
            else:
                raise AssertionError("expected IndexError")


class TestClipHandlersStillSessionOnly:
    def test_create_clip_rejects_a_return_track_index(self):
        script, _, _ = _make_two_kinds()

        try:
            script._create_clip(2, 0, 4.0)
        except IndexError:
            pass
        else:
            raise AssertionError("return tracks have no clips; expected IndexError")

    def test_delete_track_rejects_a_return_track_index(self):
        script, _, _ = _make_two_kinds()

        try:
            script._delete_track(2)
        except IndexError:
            pass
        else:
            raise AssertionError("expected IndexError")


class TestMainTrack:
    def _script(self):
        main = _ReturnTrack("Main", devices=[])
        dev = MagicMock()
        dev.name = "Glue Compressor"
        dev.class_name = "GlueCompressor"
        main.devices = [dev]
        main.mixer_device.volume.value = 0.85
        main.mixer_device.panning.value = 0.0
        script = _make_script([_NormalTrack("Kick")])
        script._song.master_track = main
        script._param_display = lambda p: "0.0 dB"
        script._get_device_type = lambda d: "audio_effect"
        return script, main

    def test_resolve_track_reaches_main(self):
        from AbletonMCP_Remote_Script import MAIN_TRACK_INDEX
        script, main = self._script()
        assert script._resolve_track(MAIN_TRACK_INDEX) is main

    def test_get_track_info_on_main_lists_devices(self):
        from AbletonMCP_Remote_Script import MAIN_TRACK_INDEX
        script, _ = self._script()
        info = script._get_track_info(MAIN_TRACK_INDEX)
        assert info["is_main_track"] is True
        assert info["track_number"] == "main"
        assert [d["name"] for d in info["devices"]] == ["Glue Compressor"]
        assert info["clip_slots"] == []

    def test_track_volume_reaches_main(self):
        from AbletonMCP_Remote_Script import MAIN_TRACK_INDEX
        script, _ = self._script()
        assert script._get_track_volume(MAIN_TRACK_INDEX)["track_name"] == "Main"

    def test_other_negative_index_still_rejected(self):
        import pytest
        script, _ = self._script()
        with pytest.raises(IndexError):
            script._resolve_track(-1)


class TestTrackInfoArrangementCount:
    def test_counts_arrangement_clips(self):
        script = _make_script([_NormalTrack("Vox", arrangement_clips=[object(), object()])])
        script._get_device_type = lambda d: "x"
        assert script._get_track_info(0)["arrangement_clip_count"] == 2

    def test_group_has_no_count(self):
        script = _make_script([_GroupTrack("Bus")])
        script._get_device_type = lambda d: "x"
        assert script._get_track_info(0)["arrangement_clip_count"] is None


class TestKeepAnalyzerLast:
    def _dev(self, name):
        d = MagicMock()
        d.name = name
        return d

    def _script(self, devices):
        track = _NormalTrack("Vox")
        track.devices = devices
        script = _make_script([track])

        def move(device, target, index):
            target.devices.remove(device)
            target.devices.insert(index, device)
        script._song.move_device = MagicMock(side_effect=move)
        return script, track

    def test_new_effect_moves_in_front_of_analyzer(self):
        eq, an, comp = self._dev("EQ Eight"), self._dev("MCP Mix Analyzer"), self._dev("Pro-C 3")
        script, track = self._script([eq, an, comp])
        assert script._keep_analyzer_last(track, [eq, an]) == "moved"
        assert [d.name for d in track.devices] == ["EQ Eight", "Pro-C 3", "MCP Mix Analyzer"]

    def test_no_analyzer_means_no_move(self):
        eq, comp = self._dev("EQ Eight"), self._dev("Pro-C 3")
        script, track = self._script([eq, comp])
        assert script._keep_analyzer_last(track, [eq]) is None
        script._song.move_device.assert_not_called()

    def test_loading_the_analyzer_itself_is_left_alone(self):
        eq, an = self._dev("EQ Eight"), self._dev("MCP Mix Analyzer")
        script, track = self._script([eq, an])
        assert script._keep_analyzer_last(track, [eq]) is None

    def test_refusal_is_reported(self):
        an, comp = self._dev("MCP Mix Analyzer"), self._dev("Pro-C 3")
        script, track = self._script([an, comp])
        script._song.move_device = MagicMock(side_effect=RuntimeError("nope"))
        script.log_message = lambda msg: None
        assert script._keep_analyzer_last(track, [an]).startswith("error")


class TestPlaybackPosition:
    def _script(self, playing=False):
        script = _make_script([_NormalTrack("Kick")])
        song = script._song
        song.is_playing = playing
        song.current_song_time = 0.0

        def cont():
            song.is_playing = True
        song.continue_playing = MagicMock(side_effect=cont)
        song.start_playing = MagicMock(side_effect=cont)
        script.schedule_message = lambda ticks, fn: fn()
        return script, song

    def test_set_time_while_stopped_then_play_starts_there(self):
        script, song = self._script()
        script._set_song_time(64.0)
        script._start_playback()
        song.continue_playing.assert_called_once()
        song.start_playing.assert_not_called()
        assert song.current_song_time == 64.0

    def test_explicit_time_starts_there(self):
        script, song = self._script()
        result = script._start_playback(32.0)
        song.continue_playing.assert_called_once()
        assert result["time"] == 32.0

    def test_plain_play_uses_start_marker(self):
        script, song = self._script()
        script._start_playback()
        song.start_playing.assert_called_once()

    def test_playhead_moved_by_hand_wins(self):
        script, song = self._script()
        script._set_song_time(64.0)
        song.current_song_time = 8.0  # user clicked elsewhere in Live
        script._start_playback()
        song.start_playing.assert_called_once()

    def test_pending_position_is_used_once(self):
        script, song = self._script()
        script._set_song_time(64.0)
        script._start_playback()
        song.is_playing = False
        script._start_playback()
        assert song.start_playing.call_count == 1
