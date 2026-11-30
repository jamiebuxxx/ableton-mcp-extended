"""device_path: reaching any device inside racks, including nested racks.

Remote Script side runs against small fake Live objects; the server side is
checked for payloads and output; the snapshot round trip routes the server's
commands through the real Remote Script _process_command.
"""
import json
import os
import sys
import tempfile
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_mock_fastmcp = MagicMock()
_mock_fastmcp.FastMCP.return_value.tool.return_value = lambda fn: fn
sys.modules.setdefault('mcp', MagicMock())
sys.modules.setdefault('mcp.server', MagicMock())
sys.modules.setdefault('mcp.server.fastmcp', _mock_fastmcp)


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
from MCP_Server import server  # noqa: E402
from MCP_Server.server import (  # noqa: E402
    get_device_parameters, set_device_parameter, enable_device, disable_device,
    delete_device, navigate_device_preset, get_chain_info,
    save_snapshot, compare_snapshot, restore_snapshot,
)


# ── Fake Live objects ────────────────────────────────────────────────

class FParam:
    def __init__(self, name, value=0.5):
        self.name = name
        self.value = value
        self.min = 0.0
        self.max = 1.0
        self.is_enabled = True
        self.is_quantized = False
        self.value_items = []

    def __str__(self):
        return "{0:.2f}".format(self.value)


class FDevice:
    def __init__(self, name, n_params=3, chains=None, presets=()):
        self.name = name
        self.class_name = "AudioEffectGroupDevice" if chains is not None else "PluginDevice"
        self.class_display_name = name
        self.parameters = [FParam("Device On", 1.0)] + [
            FParam("{0} P{1}".format(name, i)) for i in range(1, n_params)]
        self.chains = list(chains or [])
        self.can_have_chains = chains is not None
        self.can_have_drum_pads = False
        self.is_active = True
        self.presets = list(presets)
        self.selected_preset_index = 0


class FChain:
    def __init__(self, name, devices):
        self.name = name
        self.devices = list(devices)
        self.mute = False
        self.solo = False

    def delete_device(self, index):
        del self.devices[index]


class FTrack:
    is_foldable = False

    def __init__(self, name, devices):
        self.name = name
        self.devices = list(devices)
        self.mute = False
        self.solo = False
        self.arm = False
        self.has_midi_input = False
        self.has_audio_input = True
        self.clip_slots = []
        self.mixer_device = MagicMock()
        self.mixer_device.volume.value = 0.85
        self.mixer_device.panning.value = 0.0

    def delete_device(self, index):
        del self.devices[index]


def _channel_strip():
    names = ["Utility", "Simplon", "Pro-Q 4", "Pro-G", "Pro-C 3", "Saturn 2", "Pro-MB", "Utility"]
    devices = [FDevice(n, n_params=13 if n == "Pro-C 3" else 4, presets=["Init", "Warm"])
               for n in names]
    return FDevice("Channel_Strip", n_params=17, chains=[FChain("Chain", devices)])


def _nested_strip():
    """Rack at 1 > chain 1: [Utility, Inner_Rack, Pro-L 2]; Inner_Rack > chain 1: [A, B, Comp]."""
    inner = FDevice("Inner_Rack", n_params=9, presets=["Init"], chains=[
        FChain("Inner", [FDevice("EQ Eight"), FDevice("Saturator"), FDevice("Comp", n_params=6)]),
    ])
    return FDevice("Nest_Rack", n_params=9, chains=[
        FChain("Main", [FDevice("Utility"), inner, FDevice("Pro-L 2")]),
        FChain("Side", []),
    ])


def _script(tracks):
    script = AbletonMCP.__new__(AbletonMCP)
    script._song = MagicMock()
    script._song.tracks = list(tracks)
    script._song.return_tracks = []
    script.log_message = lambda msg: None
    script.schedule_message = lambda delay, fn: fn()
    return script


def _song():
    """Track 0: plain EQ then Channel_Strip; track 1: nested racks."""
    t0 = FTrack("Vox", [FDevice("EQ Eight"), _channel_strip()])
    t1 = FTrack("Bus", [_nested_strip()])
    return _script([t0, t1]), t0, t1


def _err(fn):
    with pytest.raises((ValueError, IndexError)) as exc:
        fn()
    return str(exc.value)


# ── Parsing ──────────────────────────────────────────────────────────

class TestParseDevicePath:
    def test_valid_paths(self):
        s, _, _ = _song()
        assert s._parse_device_path("1") == [1]
        assert s._parse_device_path("1.1.5") == [1, 1, 5]
        assert s._parse_device_path(" 1.1.2.1.3 ") == [1, 1, 2, 1, 3]

    @pytest.mark.parametrize("bad, fragment", [
        ("", "empty"),
        ("   ", "empty"),
        ("1.", "part 2 ('') is not a whole number"),
        ("1..5", "part 2 ('') is not a whole number"),
        ("a.1.1", "part 1 ('a') is not a whole number"),
        ("1.1.x", "part 3 ('x') is not a whole number"),
        ("-1", "part 1 ('-1') is not a whole number"),
        ("1.-1.2", "part 2 ('-1') is not a whole number"),
        ("1.5e0.1", "not a whole number"),
        ("1/1/5", "not a whole number"),
        ("0", "part 1 is 0; numbers start at 1"),
        ("1.0.1", "part 2 is 0; numbers start at 1"),
        ("1.1.0", "part 3 is 0; numbers start at 1"),
        ("1.1", "ends on a chain"),
        ("1.1.2.1", "ends on a chain"),
    ])
    def test_malformed_paths_rejected(self, bad, fragment):
        s, _, _ = _song()
        msg = _err(lambda: s._parse_device_path(bad))
        assert fragment in msg

    def test_non_string_rejected(self):
        s, _, _ = _song()
        assert "must be a string" in _err(lambda: s._parse_device_path(5))


# ── Resolution ───────────────────────────────────────────────────────

class TestResolveDevicePath:
    def test_top_level_device(self):
        s, t0, _ = _song()
        track, dev, container, idx = s._resolve_device_path(0, "1")
        assert dev is t0.devices[0] and container is t0 and idx == 0

    def test_device_in_chain(self):
        s, t0, _ = _song()
        rack = t0.devices[1]
        for path, name in (("2.1.1", "Utility"), ("2.1.2", "Simplon"), ("2.1.3", "Pro-Q 4"),
                           ("2.1.5", "Pro-C 3"), ("2.1.8", "Utility")):
            _, dev, container, idx = s._resolve_device_path(0, path)
            assert dev.name == name
            assert container is rack.chains[0]
            assert idx == int(path.split(".")[-1]) - 1
        # 2.1.1 and 2.1.8 are both "Utility" but different objects
        assert s._resolve_device_path(0, "2.1.1")[1] is not s._resolve_device_path(0, "2.1.8")[1]

    def test_nested_rack(self):
        s, _, t1 = _song()
        _, dev, container, idx = s._resolve_device_path(1, "1.1.2.1.3")
        inner = t1.devices[0].chains[0].devices[1]
        assert dev.name == "Comp"
        assert container is inner.chains[0] and idx == 2
        # the nested rack itself is addressable too
        assert s._resolve_device_path(1, "1.1.2")[1] is inner

    def test_track_device_out_of_range(self):
        s, _, _ = _song()
        assert _err(lambda: s._resolve_device_path(0, "3")) == \
            "device_path '3': track 'Vox' has 2 devices, no device 3"

    def test_chain_device_out_of_range_names_chain_and_rack(self):
        s = _script([FTrack("Vox", [_channel_strip()])])
        assert _err(lambda: s._resolve_device_path(0, "1.1.9")) == \
            "device_path '1.1.9': chain 1 of 'Channel_Strip' has 8 devices, no device 9"

    def test_chain_out_of_range(self):
        s, _, _ = _song()
        assert _err(lambda: s._resolve_device_path(0, "2.3.1")) == \
            "device_path '2.3.1': 'Channel_Strip' has 1 chain, no chain 3"

    def test_empty_chain(self):
        s, _, _ = _song()
        assert _err(lambda: s._resolve_device_path(1, "1.2.1")) == \
            "device_path '1.2.1': chain 2 of 'Nest_Rack' has 0 devices, no device 1"

    def test_chain_step_on_non_rack_top_level(self):
        s, _, _ = _song()
        assert _err(lambda: s._resolve_device_path(0, "1.1.1")) == \
            "device_path '1.1.1': device 1 'EQ Eight' is not a rack, so it has no chain 1"

    def test_chain_step_on_non_rack_nested(self):
        s, _, _ = _song()
        assert _err(lambda: s._resolve_device_path(0, "2.1.3.1.1")) == \
            "device_path '2.1.3.1.1': device 2.1.3 'Pro-Q 4' is not a rack, so it has no chain 1"

    def test_nested_device_out_of_range(self):
        s, _, _ = _song()
        assert _err(lambda: s._resolve_device_path(1, "1.1.2.1.4")) == \
            "device_path '1.1.2.1.4': chain 1 of 'Inner_Rack' has 3 devices, no device 4"

    def test_bad_track_index_still_raises(self):
        s, _, _ = _song()
        assert "Track index 5 out of range" in _err(lambda: s._resolve_device_path(5, "1"))


# ── Handlers with device_path ────────────────────────────────────────

class TestHandlersWithPath:
    def test_get_device_parameters(self):
        s, _, _ = _song()
        r = s._get_device_parameters(0, 0, None, True, device_path="2.1.5")
        assert r["device_name"] == "Pro-C 3" and r["parameter_count"] == 13

    def test_set_device_parameter_writes_only_target(self):
        s, t0, _ = _song()
        chain = t0.devices[1].chains[0]
        r = s._set_device_parameter(0, 0, None, None, 1, 0.9, device_path="2.1.3")
        assert chain.devices[2].parameters[1].value == 0.9
        assert chain.devices[0].parameters[1].value == 0.5
        assert t0.devices[0].parameters[1].value == 0.5
        assert r["parameter_name"] == "Pro-Q 4 P1"

    def test_parameter_display(self):
        s, _, _ = _song()
        r = s._get_device_parameter_display(1, 0, None, "Comp P2", None, device_path="1.1.2.1.3")
        assert r == {"parameter_name": "Comp P2", "display_value": "0.50"}

    def test_set_device_enabled(self):
        s, t0, _ = _song()
        r = s._set_device_enabled(0, 0, None, False, device_path="2.1.8")
        assert r == {"device_name": "Utility", "is_active": False}
        chain = t0.devices[1].chains[0]
        assert chain.devices[7].parameters[0].value == 0.0
        assert chain.devices[0].parameters[0].value == 1.0

    def test_navigate_preset(self):
        s, t0, _ = _song()
        r = s._navigate_preset(0, 0, None, "next", device_path="2.1.2")
        assert r["device_name"] == "Simplon" and r["preset_name"] == "Warm"
        assert t0.devices[1].chains[0].devices[1].selected_preset_index == 1

    def test_delete_device_in_nested_chain(self):
        s, _, t1 = _song()
        r = s._delete_device(1, 0, device_path="1.1.2.1.2")
        inner = t1.devices[0].chains[0].devices[1]
        assert r == {"deleted_device": "Saturator", "remaining_devices": 2}
        assert [d.name for d in inner.chains[0].devices] == ["EQ Eight", "Comp"]
        assert len(t1.devices) == 1

    def test_delete_top_level_by_path(self):
        s, t0, _ = _song()
        r = s._delete_device(0, 99, device_path="1")
        assert r["deleted_device"] == "EQ Eight"
        assert [d.name for d in t0.devices] == ["Channel_Strip"]

    def test_path_ignores_device_and_chain_index(self):
        s, _, _ = _song()
        # device_index -1 (the server's tripwire) and a chain_index are ignored
        r = s._get_device_parameters(0, -1, 0, True, device_path="2.1.5")
        assert r["device_name"] == "Pro-C 3"

    def test_errors_propagate_from_every_handler(self):
        s = _script([FTrack("Vox", [_channel_strip()])])
        calls = [
            lambda: s._get_device_parameters(0, 0, None, True, device_path="1.1.9"),
            lambda: s._set_device_parameter(0, 0, None, None, 0, 0.5, device_path="1.1.9"),
            lambda: s._get_device_parameter_display(0, 0, None, None, 0, device_path="1.1.9"),
            lambda: s._set_device_enabled(0, 0, None, True, device_path="1.1.9"),
            lambda: s._navigate_preset(0, 0, None, "next", device_path="1.1.9"),
            lambda: s._delete_device(0, 0, device_path="1.1.9"),
            lambda: s._get_chain_info(0, 0, None, device_path="1.1.9"),
        ]
        for call in calls:
            assert "chain 1 of 'Channel_Strip' has 8 devices, no device 9" in _err(call)

    @pytest.mark.parametrize("command, extra", [
        ("get_device_parameters", {"show_all": True}),
        ("get_device_parameter_display", {"parameter_index": 1}),
        ("set_device_parameter", {"parameter_index": 1, "value": 0.25}),
        ("set_device_enabled", {"enabled": False}),
        ("navigate_preset", {"direction": "current"}),
        ("get_chain_info", {}),
    ])
    def test_process_command_routes_device_path(self, command, extra):
        s, _, _ = _song()
        params = dict({"track_index": 1, "device_index": -1, "device_path": "1.1.2"}, **extra)
        resp = s._process_command({"type": command, "params": params})
        assert resp["status"] == "success", resp
        assert resp["result"].get("device_name") in ("Inner_Rack", None)

    def test_process_command_delete_by_path(self):
        s, _, t1 = _song()
        resp = s._process_command({"type": "delete_device", "params": {
            "track_index": 1, "device_index": -1, "device_path": "1.1.3"}})
        assert resp["status"] == "success"
        assert [d.name for d in t1.devices[0].chains[0].devices] == ["Utility", "Inner_Rack"]

    def test_process_command_reports_path_error(self):
        s, _, _ = _song()
        resp = s._process_command({"type": "get_device_parameters", "params": {
            "track_index": 0, "device_index": -1, "device_path": "1.1.1"}})
        assert resp["status"] == "error"
        assert "device 1 'EQ Eight' is not a rack" in resp["message"]


# ── Legacy calls (no device_path) ────────────────────────────────────

class TestLegacyBehaviourUnchanged:
    def test_chain_index_still_reaches_first_device_only(self):
        s, _, _ = _song()
        assert s._get_device_parameters(0, 1, 0)["device_name"] == "Utility"
        assert s._get_device_parameter_display(0, 1, 0, None, 0)["parameter_name"] == "Device On"
        assert s._set_device_enabled(0, 1, 0, True)["device_name"] == "Utility"
        assert s._navigate_preset(0, 1, 0, "current")["device_name"] == "Utility"

    def test_no_chain_index_is_top_level(self):
        s, _, _ = _song()
        assert s._get_device_parameters(0, 1)["device_name"] == "Channel_Strip"
        s._set_device_parameter(0, 0, None, None, 1, 0.1)
        assert s._song.tracks[0].devices[0].parameters[1].value == 0.1

    def test_legacy_errors_unchanged(self):
        s, _, _ = _song()
        assert "Device 'EQ Eight' is not a rack" in _err(lambda: s._get_device_parameters(0, 0, 0))
        assert "Chain index 4 out of range" in _err(lambda: s._get_device_parameters(0, 1, 4))
        assert "Device index 5 out of range on track 'Vox'" in _err(
            lambda: s._get_device_parameters(0, 5))

    def test_old_server_payload_without_device_path(self):
        s, _, _ = _song()
        resp = s._process_command({"type": "get_device_parameters", "params": {
            "track_index": 0, "device_index": 1, "chain_index": 0, "show_all": True}})
        assert resp["result"]["device_name"] == "Utility"

    def test_legacy_delete_device(self):
        s, t0, _ = _song()
        assert s._delete_device(0, 0)["deleted_device"] == "EQ Eight"
        assert len(t0.devices) == 1

    def test_empty_device_path_falls_back_to_legacy(self):
        s, _, _ = _song()
        assert s._get_device_parameters(0, 1, 0, True, device_path="")["device_name"] == "Utility"
        assert s._get_device_parameters(0, 1, 0, True, device_path=None)["device_name"] == "Utility"


# ── get_chain_info (Remote Script tree) ──────────────────────────────

class TestChainInfoTree:
    def test_paths_and_recursion(self):
        s, _, _ = _song()
        r = s._get_chain_info(1, 0)
        assert r["path"] == "1" and r["chain_count"] == 2
        main = r["chains"][0]["devices"]
        assert [d["path"] for d in main] == ["1.1.1", "1.1.2", "1.1.3"]
        inner = main[1]["chains"][0]["devices"]
        assert [(d["path"], d["name"], d["parameter_count"]) for d in inner] == [
            ("1.1.2.1.1", "EQ Eight", 3), ("1.1.2.1.2", "Saturator", 3), ("1.1.2.1.3", "Comp", 6)]
        assert "chains" not in main[0]

    def test_rack_by_path(self):
        s, _, _ = _song()
        r = s._get_chain_info(1, 0, None, device_path="1.1.2")
        assert r["device_name"] == "Inner_Rack" and r["path"] == "1.1.2"
        assert r["chains"][0]["devices"][2]["path"] == "1.1.2.1.3"

    def test_chain_detail_keeps_legacy_keys(self):
        s, _, _ = _song()
        r = s._get_chain_info(0, 1, 0)
        assert r["chain_name"] == "Chain"
        assert r["devices"][4]["path"] == "2.1.5"
        assert r["devices"][4]["parameter_count"] == 13

    def test_not_a_rack(self):
        s, _, _ = _song()
        assert "'Pro-C 3' is not a rack" in _err(lambda: s._get_chain_info(0, 0, None, "2.1.5"))


# ── Server tools ─────────────────────────────────────────────────────

PATH_REF = {"track_index": 2, "device_index": -1, "device_path": "1.1.5"}


class TestServerTools:
    @patch('MCP_Server.server.get_ableton_connection')
    def test_get_device_parameters_sends_path(self, mock_conn):
        conn = mock_conn.return_value
        conn.send_command.return_value = {"device_name": "Pro-C 3", "parameters": []}
        get_device_parameters(MagicMock(), track_index=3, device_path=" 1.1.5 ")
        conn.send_command.assert_called_with("get_device_parameters", dict(PATH_REF, show_all=True))

    @patch('MCP_Server.server.get_ableton_connection')
    def test_set_device_parameter_uses_path_for_all_three_calls(self, mock_conn):
        conn = mock_conn.return_value
        conn.send_command.side_effect = [
            {"device_name": "Pro-C 3"},
            {"parameter_name": "Threshold", "new_value": 0.4},
            {"display_value": "-18 dB"},
        ]
        msg = set_device_parameter(MagicMock(), track_index=3, device_path="1.1.5",
                                   parameter_name="Threshold", value=0.4)
        cmds = conn.send_command.call_args_list
        assert [c[0][0] for c in cmds] == [
            "get_device_parameters", "set_device_parameter", "get_device_parameter_display"]
        for c in cmds:
            assert {k: c[0][1][k] for k in PATH_REF} == PATH_REF
            assert "chain_index" not in c[0][1]
        assert "-18 dB" in msg

    @patch('MCP_Server.server.get_ableton_connection')
    def test_enable_disable_send_path_and_skip_name_lookup(self, mock_conn):
        conn = mock_conn.return_value
        conn.send_command.return_value = {"device_name": "Pro-C 3", "is_active": False}
        assert disable_device(MagicMock(), track_index=3, device_name="ignored",
                              device_path="1.1.5") == "Pro-C 3 disabled"
        conn.send_command.assert_called_once_with("set_device_enabled", dict(PATH_REF, enabled=False))
        conn.send_command.reset_mock()
        conn.send_command.return_value = {"device_name": "Pro-C 3", "is_active": True}
        assert enable_device(MagicMock(), track_index=3, device_path="1.1.5") == "Pro-C 3 enabled"

    @patch('MCP_Server.server.get_ableton_connection')
    def test_delete_device_by_path(self, mock_conn):
        conn = mock_conn.return_value
        conn.send_command.return_value = {"deleted_device": "Pro-C 3", "remaining_devices": 7}
        msg = delete_device(MagicMock(), track_index=3, device_path="1.1.5")
        conn.send_command.assert_called_once_with("delete_device", PATH_REF)
        assert msg == "Deleted Pro-C 3 at 1.1.5. 7 devices remaining in that chain."

    @patch('MCP_Server.server.get_ableton_connection')
    def test_navigate_preset_by_path(self, mock_conn):
        conn = mock_conn.return_value
        conn.send_command.return_value = {"device_name": "Pro-C 3", "preset_name": "Vocal",
                                          "preset_index": 1, "preset_count": 4}
        navigate_device_preset(MagicMock(), track_index=3, device_path="1.1.5", direction="next")
        conn.send_command.assert_called_with("navigate_preset", dict(PATH_REF, direction="next"))

    @patch('MCP_Server.server.get_ableton_connection')
    def test_legacy_payloads_have_no_device_path(self, mock_conn):
        conn = mock_conn.return_value
        conn.send_command.return_value = {"device_name": "X", "parameters": [],
                                          "is_active": True, "preset_name": "", "preset_index": 0,
                                          "preset_count": 0, "deleted_device": "X"}
        get_device_parameters(MagicMock(), track_index=3, device_index=1, chain_index=1)
        enable_device(MagicMock(), track_index=3, device_index=1)
        delete_device(MagicMock(), track_index=3, device_index=1)
        navigate_device_preset(MagicMock(), track_index=3)
        for c in conn.send_command.call_args_list:
            assert "device_path" not in c[0][1]
        assert conn.send_command.call_args_list[0][0][1] == {
            "track_index": 2, "device_index": 0, "chain_index": 0, "show_all": True}

    @patch('MCP_Server.server.get_ableton_connection')
    def test_old_remote_script_gets_restart_hint(self, mock_conn):
        conn = mock_conn.return_value
        conn.send_command.side_effect = Exception(
            "Device index -1 out of range on track 'Vox' (0-0)")
        msg = set_device_parameter(MagicMock(), track_index=3, device_path="1.1.5",
                                   parameter_index=2, value=0.3)
        assert "restart Live" in msg

    @patch('MCP_Server.server.get_ableton_connection')
    def test_get_chain_info_output_lists_paths_recursively(self, mock_conn):
        s, _, _ = _song()
        conn = mock_conn.return_value

        def send(cmd, params):
            resp = s._process_command({"type": cmd, "params": params})
            if resp["status"] != "success":
                raise Exception(resp["message"])
            return resp["result"]
        conn.send_command.side_effect = send

        out = get_chain_info(MagicMock(), track_index=2)
        lines = out.splitlines()
        assert lines[0] == "Nest_Rack (1): 2 chains"
        assert "  Chain 1: Main" in lines
        assert "    1.1.1  Utility (3 params)" in lines
        assert "    1.1.2  Inner_Rack (rack, 9 params)" in lines
        assert "      Chain 1: Inner" in lines
        assert "        1.1.2.1.3  Comp (6 params)" in lines
        assert "  Chain 2: Side (empty)" in lines

        strip = get_chain_info(MagicMock(), track_index=1, device_index=2)
        assert "    2.1.5  Pro-C 3 (13 params)" in strip.splitlines()

        nested = get_chain_info(MagicMock(), track_index=2, device_path="1.1.2")
        assert nested.splitlines()[0] == "Inner_Rack (1.1.2): 1 chain"
        assert "    1.1.2.1.2  Saturator (3 params)" in nested.splitlines()

        one = get_chain_info(MagicMock(), track_index=2, chain_index=1)
        assert one.splitlines()[0] == "Nest_Rack (1), chain 1 'Main': 3 devices"
        assert "        1.1.2.1.1  EQ Eight (3 params)" in one.splitlines()

    @patch('MCP_Server.server.get_ableton_connection')
    def test_get_chain_info_tolerates_reply_without_paths(self, mock_conn):
        # An older Remote Script returns no "path"; the server derives it.
        conn = mock_conn.return_value
        conn.send_command.return_value = {"device_name": "Rack", "chains": [
            {"index": 0, "name": "A", "devices": [{"index": 1, "name": "Serum", "type": "instrument"}]}]}
        out = get_chain_info(MagicMock(), track_index=1, device_index=3)
        assert "    3.1.2  Serum (? params)" in out.splitlines()


# ── Snapshot round trip with a nested rack ───────────────────────────

def _live_through_remote_script(script, file_path):
    """send_command that answers session/cue calls itself and the rest via the RS."""
    calls = []

    def send(command, params=None):
        params = params or {}
        calls.append((command, params))
        if command == "get_session_info":
            return {"tempo": 120.0, "signature_numerator": 4, "signature_denominator": 4,
                    "track_count": len(script._song.tracks), "return_track_count": 0,
                    "file_path": file_path,
                    "master_track": {"name": "Master", "volume": 0.85, "panning": 0.0}}
        if command == "get_cue_points":
            return {"cue_points": []}
        resp = script._process_command({"type": command, "params": params})
        if resp["status"] != "success":
            raise Exception(resp["message"])
        return resp["result"]

    conn = MagicMock()
    conn.send_command.side_effect = send
    return conn, calls


class TestSnapshotRoundTripWithRacks:
    @patch('MCP_Server.server.get_ableton_connection')
    def test_save_compare_restore_nested(self, mock_conn):
        s, t0, t1 = _song()
        with tempfile.TemporaryDirectory() as tmp:
            set_path = str(Path(tmp) / "song Project" / "song.als")
            mock_conn.return_value, calls = _live_through_remote_script(s, set_path)

            msg = save_snapshot(MagicMock(), label="racks")
            assert "Inside racks: 14 devices" in msg
            files = list((Path(tmp) / "song Project" / "snapshots").glob("*.json"))
            data = json.loads(files[0].read_text())
            paths = [d["path"] for d in data["tracks"][1]["rack_devices"]]
            assert paths == ["1.1.1", "1.1.2", "1.1.2.1.1", "1.1.2.1.2", "1.1.2.1.3", "1.1.3"]
            assert [d["path"] for d in data["tracks"][0]["rack_devices"]][4] == "2.1.5"

            comp = t1.devices[0].chains[0].devices[1].chains[0].devices[2]
            pro_c = t0.devices[1].chains[0].devices[4]
            comp.parameters[3].value = 0.9
            pro_c.parameters[12].value = 0.1

            diff = compare_snapshot(MagicMock(), name="latest")
            assert "Track 2 'Bus' / 1.1.2.1.3 Comp: Comp P3 0.50 -> 0.90" in diff
            assert "Track 1 'Vox' / 2.1.5 Pro-C 3: Pro-C 3 P12 0.50 -> 0.10" in diff

            dry = restore_snapshot(MagicMock(), name="latest")
            assert "2 change(s) planned" in dry
            assert comp.parameters[3].value == 0.9

            calls.clear()
            applied = restore_snapshot(MagicMock(), name="latest", apply=True)
            assert "Applied 2 of 2" in applied
            assert comp.parameters[3].value == 0.5
            assert pro_c.parameters[12].value == 0.5
            writes = [c[1] for c in calls if c[0] == "set_device_parameter"]
            assert sorted(w["device_path"] for w in writes) == ["1.1.2.1.3", "2.1.5"]
            assert all(w["device_index"] == -1 for w in writes)
            assert "No differences" in compare_snapshot(MagicMock(), name="latest")

    @patch('MCP_Server.server.get_ableton_connection')
    def test_changed_rack_contents_are_reported_not_restored(self, mock_conn):
        s, _, t1 = _song()
        with tempfile.TemporaryDirectory() as tmp:
            set_path = str(Path(tmp) / "song Project" / "song.als")
            mock_conn.return_value, calls = _live_through_remote_script(s, set_path)
            save_snapshot(MagicMock(), label="racks")
            inner_chain = t1.devices[0].chains[0].devices[1].chains[0]
            inner_chain.delete_device(1)
            assert "devices inside racks changed" in compare_snapshot(MagicMock())
            out = restore_snapshot(MagicMock(), apply=True)
            assert "devices inside racks differ from the snapshot" in out
            assert not [c for c in calls if c[0] == "set_device_parameter"]

    @patch('MCP_Server.server.get_ableton_connection')
    def test_older_snapshot_without_rack_devices_still_loads(self, mock_conn):
        s, t0, _ = _song()
        with tempfile.TemporaryDirectory() as tmp:
            set_path = str(Path(tmp) / "song Project" / "song.als")
            mock_conn.return_value, calls = _live_through_remote_script(s, set_path)
            save_snapshot(MagicMock(), label="old")
            f = next((Path(tmp) / "song Project" / "snapshots").glob("*.json"))
            data = json.loads(f.read_text())
            for t in data["tracks"]:
                t.pop("rack_devices")
            f.write_text(json.dumps(data))

            t0.devices[1].chains[0].devices[4].parameters[2].value = 0.2  # inside rack
            t0.devices[0].parameters[1].value = 0.3                       # top level
            diff = compare_snapshot(MagicMock())
            assert "EQ Eight P1" in diff and "Pro-C 3" not in diff
            out = restore_snapshot(MagicMock(), apply=True)
            assert "Applied 1 of 1" in out
            assert "snapshot predates rack capture" in out
            assert t0.devices[0].parameters[1].value == 0.5
            assert t0.devices[1].chains[0].devices[4].parameters[2].value == 0.2

    def test_capture_skips_rack_contents_when_paths_missing(self):
        # Old Remote Script: get_chain_info has no paths -> record nothing, not wrong devices.
        conn = MagicMock()
        conn.send_command.return_value = {"chains": [{"index": 0, "devices": [{"index": 0, "name": "X"}]}]}
        assert server._capture_rack_devices(conn, 0, [{"index": 0, "type": "rack"}]) is None
        assert server._capture_rack_devices(conn, 0, [{"index": 0, "type": "audio_effect"}]) == []
