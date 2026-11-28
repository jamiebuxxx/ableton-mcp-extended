"""Tests for the MCP Mix Analyzer UDP link and the .amxd writer."""
import json
import os
import socket
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "MCP_Server"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "max_device"))

import analyzer_link as al  # noqa: E402
import amxd  # noqa: E402
import build_analyzer  # noqa: E402


def _frame_args(track=1, level=-30.0):
    return [track] + [level] * 10 + [-20.0, -35.0, -6.0, -7.0]


class TestOsc:
    def test_roundtrip(self):
        msg = al.parse_osc(al.build_osc("/mcp_mix", [3, -1.5, 2.0]))
        assert msg["address"] == "/mcp_mix"
        assert msg["args"][0] == 3 and abs(msg["args"][1] + 1.5) < 1e-6

    def test_garbage_is_not_osc(self):
        assert al.parse_osc(b"hello") is None
        assert al.parse_osc(b"/x\x00\x00") is None

    def test_frame_requires_address_and_arity(self):
        assert al.packet_to_frame({"address": "/other", "args": _frame_args()}) is None
        assert al.packet_to_frame({"address": "/mcp_mix", "args": [1, 2]}) is None
        frame = al.packet_to_frame({"address": "/mcp_mix", "args": _frame_args(2)})
        assert frame["track_id"] == 2 and len(frame["bands_db"]) == 10

    def test_floor_clamp(self):
        args = _frame_args()
        args[1] = -999.0
        assert al.packet_to_frame({"address": "/mcp_mix", "args": args})["bands_db"][0] == al.FLOOR_DB


class TestSummary:
    def test_mono_signal_is_fully_correlated(self):
        args = _frame_args()
        args[12] = -200.0  # side far below mid
        frame = al.packet_to_frame({"address": "/mcp_mix", "args": args})
        assert al.summarize([frame])[1]["correlation"] > 0.99

    def test_out_of_phase_is_negative(self):
        args = _frame_args()
        args[11], args[12] = -40.0, -10.0
        frame = al.packet_to_frame({"address": "/mcp_mix", "args": args})
        assert al.summarize([frame])[1]["correlation"] < -0.9

    def test_silence_has_no_correlation(self):
        frame = al.packet_to_frame({"address": "/mcp_mix", "args": _frame_args(1, -120.0)[:11] + [-120.0, -120.0, -120.0, -120.0]})
        assert al.summarize([frame])[1]["correlation"] is None

    def test_sample_rate_mismatch_flag(self):
        ok = al.packet_to_frame({"address": "/mcp_mix", "args": _frame_args() + [48000, 48000]})
        bad = al.packet_to_frame({"address": "/mcp_mix", "args": _frame_args() + [48000, 44100]})
        assert al.summarize([ok])[1]["rate_mismatch"] is False
        assert al.summarize([bad])[1]["rate_mismatch"] is True
        old = al.packet_to_frame({"address": "/mcp_mix", "args": _frame_args()})  # 15-value packets still parse
        assert al.summarize([old])[1]["rate_mismatch"] is False

    def test_groups_by_track(self):
        frames = [al.packet_to_frame({"address": "/mcp_mix", "args": _frame_args(t)}) for t in (1, 2, 2)]
        out = al.summarize(frames)
        assert out[1]["frames"] == 1 and out[2]["frames"] == 2


class TestListen:
    def test_receives_udp(self):
        port = 39877

        def send():
            time.sleep(0.3)
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            for _ in range(3):
                sock.sendto(al.build_osc("/mcp_mix", _frame_args(5)), ("127.0.0.1", port))
                time.sleep(0.05)
        thread = threading.Thread(target=send)
        thread.start()
        result = al.listen(1.0, port)
        thread.join()
        assert result["frames"] == 3 and 5 in result["tracks"]
        assert "frame_list" not in result

    def test_stop_event_ends_early_and_frames_returned(self):
        port = 39878
        stop = threading.Event()

        def send():
            time.sleep(0.2)
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.sendto(al.build_osc("/mcp_mix", _frame_args(2)), ("127.0.0.1", port))
            time.sleep(0.1)
            stop.set()
        thread = threading.Thread(target=send)
        thread.start()
        started = time.time()
        result = al.listen(10.0, port, stop_event=stop, return_frames=True)
        thread.join()
        assert time.time() - started < 2.0
        assert len(result["frame_list"]) == 1 and result["frame_list"][0]["track_id"] == 2


class TestAmxd:
    def test_roundtrip(self):
        text = json.dumps({"patcher": {"boxes": [], "lines": []}})
        raw = amxd.build_amxd(text, "X.amxd", "audio_effect", modified=0)
        info = amxd.parse_amxd(raw)
        assert info["type"] == "aaaa" and info["name"] == "X.amxd"
        assert json.loads(info["json"]) == {"patcher": {"boxes": [], "lines": []}}

    def test_analyzer_patch_is_consistent(self):
        top = {"fileversion": 1, "classnamespace": "box", "gridsize": [8.0, 8.0]}
        patcher = build_analyzer.build_patcher(top)
        ids = {b["box"]["id"] for b in patcher["boxes"]}
        assert len(ids) == len(patcher["boxes"])
        for line in patcher["lines"]:
            src, dst = line["patchline"]["source"], line["patchline"]["destination"]
            assert src[0] in ids and dst[0] in ids
        texts = [b["box"].get("text", "") for b in patcher["boxes"]]
        assert any(t.startswith("udpsend 127.0.0.1 9879") for t in texts)
        assert any(t.startswith("plugin~") for t in texts) and any(t.startswith("plugout~") for t in texts)
