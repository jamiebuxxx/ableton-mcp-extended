"""analyze_song job: playback control, restore-in-finally, cancel and stop detection.

Live and the analyzer are faked; a fake clock makes a 5-minute song run in milliseconds.
"""
import os
import sys
import tempfile
import threading
import time
from unittest.mock import MagicMock, patch

_mock_fastmcp = MagicMock()
_mock_fastmcp.FastMCP.return_value.tool.return_value = lambda fn: fn
sys.modules['mcp'] = MagicMock()
sys.modules['mcp.server'] = MagicMock()
sys.modules['mcp.server.fastmcp'] = _mock_fastmcp

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))

from MCP_Server import analyzer_link as al
from MCP_Server import server
from MCP_Server import songcheck as sc


def frame(track_id, level=-30.0, peak=-8.0):
    return {"track_id": track_id, "bands_db": [level] * 10, "mid_db": level + 10, "side_db": -70.0,
            "peak_l_db": peak, "peak_r_db": peak, "built_for_hz": 48000, "live_hz": 48000}


class FakeLive:
    """Transport, tracks and an analyzer, all driven by one fake clock."""

    def __init__(self, tracks=None, end_beat=600.0, tempo=120.0, playing=False, time_=37.0, loop=False):
        self.tracks = tracks or [{"name": "kick"}, {"name": "bass"}, {"name": "lead"}]
        self.end_beat, self.tempo = end_beat, tempo
        self.playing, self.time, self.loop = playing, time_, loop
        self.loop_start, self.loop_length = 16.0, 32.0
        self.now = 1000.0
        self.calls = []
        self.fail = {}          # command -> exception to raise
        self.user_stops_at = None
        self.user_jumps_at = None
        self.send_frames = True

    # Live commands
    def send(self, cmd, params=None):
        self.calls.append((cmd, params))
        if cmd in self.fail:
            raise self.fail[cmd]
        transport = {"is_playing": self.playing, "current_time": self.time, "tempo": self.tempo,
                     "signature_numerator": 4, "signature_denominator": 4, "loop_enabled": self.loop,
                     "loop_start": self.loop_start, "loop_length": self.loop_length}
        if cmd == "get_session_info":
            return {"track_count": len(self.tracks), "tempo": self.tempo, "file_path": ""}
        if cmd == "get_arrangement_info":
            clips = [{"end_time": self.end_beat}]
            return {"transport": transport, "tracks": [{"arrangement_clips": clips}]}
        if cmd == "get_track_info":
            t = self.tracks[params["track_index"]]
            return {"name": t["name"], "mute": t.get("mute", False), "solo": t.get("solo", False),
                    "is_group_track": t.get("group", False)}
        if cmd == "get_track_volume":
            return {"volume": 0.85, "volume_display": self.tracks[params["track_index"]].get("fader", "0.0 dB")}
        if cmd == "set_song_time":
            self.time = params["time"]
            return {}
        if cmd == "start_playback":
            self.playing = True
            return {}
        if cmd == "stop_playback":
            self.playing = False
            return {}
        if cmd == "set_arrangement_loop":
            self.loop = params["enabled"]
            self.loop_start = params.get("start", self.loop_start)
            self.loop_length = params.get("length", self.loop_length)
            return {}
        raise AssertionError("unexpected command %s" % cmd)

    # analyzer
    def listen(self, seconds, stop_event=None, return_frames=False):
        self.now += seconds
        if self.playing:
            self.time += seconds * self.tempo / 60.0
            if self.user_stops_at is not None and self.time >= self.user_stops_at:
                self.playing = False
            if self.user_jumps_at is not None and self.time >= self.user_jumps_at:
                self.time, self.user_jumps_at = 0.0, None
        frames = []
        if self.send_frames:
            frames = [frame(1, -26.0), frame(2, -24.0), frame(3, -46.0)]
            frames += [frame(i + 1) for i in range(3, len(self.tracks))]
        return {"frames": len(frames), "frame_list": frames, "tracks": {}}

    def clock(self):
        return self.now

    def commands(self):
        return [c for c, _ in self.calls]


def make_job(live, **kw):
    job = sc.SongJob(live.send, live.listen, al.summarize, clock=live.clock, **kw)
    meta = job.prepare()
    assert "error" not in meta, meta
    return job


def restore_tail(live):
    """Commands sent after the last listen-driven transport poll (i.e. the restore)."""
    cmds = live.commands()
    for i in range(len(cmds) - 1, -1, -1):
        if cmds[i] in ("get_arrangement_info", "get_track_volume"):
            return cmds[i + 1:]
    return cmds


class TestFullRun:
    def test_whole_song_in_slices_then_restored(self):
        live = FakeLive()  # 600 beats at 120 BPM = 300 s
        job = make_job(live)
        assert job.meta["estimated_slices"] == 10 and (job.meta["start_bar"], job.meta["end_bar"]) == (1, 150)
        job.run()
        assert job.state == "done" and not job.result()["partial"]
        assert len(job.slices) == 10
        assert (job.slices[0]["start_bar"], job.slices[-1]["end_bar"]) == (1, 150)
        assert ("set_song_time", {"time": 0.0}) in live.calls
        # restored: was stopped at beat 37
        assert not live.playing and live.time == 37.0
        assert restore_tail(live) == ["stop_playback", "set_song_time"]

    def test_slices_carry_fader_and_skip_muted(self):
        live = FakeLive(tracks=[{"name": "kick"}, {"name": "bass", "fader": "-6.0 dB"},
                                {"name": "lead"}, {"name": "old", "mute": True}])
        job = make_job(live)
        job.run()
        s = job.slices[0]
        assert "old" not in s["tracks"] and job.result()["skipped"] == ["old"]
        assert s["tracks"]["bass"]["fader_db"] == -6.0
        assert ("get_track_volume", {"track_index": 3}) not in live.calls

    def test_report_from_run(self):
        live = FakeLive()
        job = make_job(live)
        job.run()
        text = sc.format_song_report(job.result(), {"accepted": [], "roles": {}})
        assert "flagged in 10 of 10 slices, bars 1-150" in text  # lead buried under bass

    def test_explicit_range(self):
        live = FakeLive()
        job = make_job(live, start_bar=17, end_bar=32, slice_seconds=10)
        job.run()
        assert ("set_song_time", {"time": 64.0}) in live.calls
        assert job.slices[0]["start_bar"] == 17 and job.slices[-1]["end_bar"] == 32
        assert len(job.slices) == 4  # 16 bars = 32 s at 120 BPM

    def test_was_playing_keeps_playing(self):
        live = FakeLive(playing=True, time_=200.0)
        job = make_job(live, end_bar=4)
        job.run()
        assert "stop_playback" not in live.commands()
        assert live.playing and live.time == 200.0


class TestLoop:
    def test_loop_turned_off_and_back_on(self):
        live = FakeLive(loop=True)
        live.loop_start, live.loop_length = 64.0, 16.0
        job = make_job(live, end_bar=8)
        job.run()
        assert live.calls[live.commands().index("set_arrangement_loop")] == ("set_arrangement_loop", {"enabled": False})
        assert live.calls[-1] == ("set_arrangement_loop", {"enabled": True, "start": 64.0, "length": 16.0})
        assert live.loop and (live.loop_start, live.loop_length) == (64.0, 16.0)
        assert any("loop was on" in n for n in job.result()["notes"])

    def test_loop_left_alone_when_off(self):
        live = FakeLive(loop=False)
        make_job(live, end_bar=8).run()
        assert "set_arrangement_loop" not in live.commands()

    def test_loop_restored_on_error(self):
        live = FakeLive(loop=True)
        job = make_job(live)
        live.fail["start_playback"] = RuntimeError("boom")
        job.run()
        assert job.state == "error" and "boom" in job.error
        assert live.loop and live.calls[-1][0] == "set_arrangement_loop"


class TestStopping:
    def test_cancel_mid_run(self):
        live = FakeLive()
        job = make_job(live)
        calls = [0]
        real_listen = live.listen

        def listen(seconds, stop_event=None, return_frames=False):
            calls[0] += 1
            if calls[0] == 14:  # partway into slice 3
                job.cancel()
            return real_listen(seconds, stop_event, return_frames)
        job._listen = listen
        job.run()
        assert job.state == "cancelled" and job.result()["partial"]
        assert len(job.slices) == 3 and "cancelled at bar" in job.reason
        assert not live.playing and live.time == 37.0
        assert restore_tail(live) == ["stop_playback", "set_song_time"]

    def test_cancel_from_another_thread(self):
        live = FakeLive()
        job = make_job(live)
        gate = threading.Event()
        real_listen = live.listen

        def listen(seconds, stop_event=None, return_frames=False):
            out = real_listen(seconds, stop_event, return_frames)
            if len(job.slices) == 1:
                gate.set()
                stop_event.wait(2.0)
            return out
        job._listen = listen
        job.start()
        assert gate.wait(2.0)
        assert job.is_running() and job.status()["state"] == "running"
        job.cancel()
        job.join(2.0)
        assert job.state == "cancelled" and not live.playing

    def test_user_stops_playback(self):
        live = FakeLive()
        live.user_stops_at = 250.0  # bar 63
        job = make_job(live)
        job.run()
        assert job.state == "stopped_by_user" and "you stopped playback at bar 63" in job.reason
        assert job.slices[-1]["end_bar"] <= 63
        text = sc.format_song_report(job.result(), {"accepted": [], "roles": {}})
        assert "PARTIAL: you stopped playback at bar 63 (requested bars 1-150)." in text
        assert live.time == 37.0

    def test_playhead_jump_ends_run(self):
        live = FakeLive()
        live.user_jumps_at = 100.0
        job = make_job(live)
        job.run()
        assert job.state == "stopped_by_user" and "jumped" in job.reason

    def test_playhead_jump_forward_ends_run(self):
        live = FakeLive()
        job = make_job(live)
        real_listen = live.listen
        calls = [0]

        def listen(seconds, stop_event=None, return_frames=False):
            out = real_listen(seconds, stop_event, return_frames)
            calls[0] += 1
            if calls[0] == 3:
                live.time = 400.0  # user clicked far ahead
            return out
        job._listen = listen
        job.run()
        assert job.state == "stopped_by_user" and "ahead to bar 101" in job.reason

    def test_loop_restored_when_disable_reply_is_lost(self):
        live = FakeLive(loop=True)
        job = make_job(live, end_bar=4)
        real_send = live.send

        def send(cmd, params=None):
            out = real_send(cmd, params)
            if cmd == "set_arrangement_loop" and params == {"enabled": False}:
                raise RuntimeError("Timeout waiting for Ableton response")  # Live applied it anyway
            return out
        job._send = send
        job.run()
        assert job.state == "error" and live.loop

    def test_no_analyzer_data(self):
        live = FakeLive()
        live.send_frames = False
        job = make_job(live)
        job.run()
        assert job.state == "error" and "analyzer_setup" in job.error and not job.slices
        assert not live.playing and live.time == 37.0

    def test_error_mid_run_keeps_slices_and_restores(self):
        live = FakeLive()
        job = make_job(live)
        polls = [0]
        real_send = live.send

        def send(cmd, params=None):
            if cmd == "get_arrangement_info" and params == {"track_index": 0}:
                polls[0] += 1
                if polls[0] == 13:
                    raise RuntimeError("Connection to Ableton lost")
            return real_send(cmd, params)
        job._send = send
        job.run()
        assert job.state == "error" and len(job.slices) == 2
        assert not live.playing and live.time == 37.0

    def test_restore_continues_past_a_failing_step(self):
        live = FakeLive(loop=True)
        job = make_job(live, end_bar=4)
        live.fail["stop_playback"] = RuntimeError("nope")
        job.run()
        assert live.time == 37.0 and live.loop
        notes = " ".join(job.result()["notes"])
        assert "Could not fully restore Live: stop playback (nope)" in notes


class TestStatusAndPlan:
    def test_status_lines(self):
        live = FakeLive()
        job = make_job(live)
        job.run()
        st = job.status()
        assert st["state"] == "done" and st["slices_done"] == 10 and st["progress"] == 1.0
        text = sc.format_status(st)
        assert text.startswith("Finished: bar 150 of 1-150, slice 10/10")
        assert "slice 1, bars 1-15: 3 active, drums vs rest" in text and "loudest bass" in text
        assert "analyze_song_report" in text

    def test_plan_text(self):
        live = FakeLive(tracks=[{"name": "kick", "solo": True}])
        job = make_job(live)
        text = sc.format_plan(job.meta, job.slice_seconds, "post")
        assert "bars 1-150 at 120 BPM, about 5m 00s of playback in ~10 slice(s) of 30s" in text
        assert "solo is on (kick)" in text

    def test_slice_seconds_clamped(self):
        assert sc.SongJob(None, None, None, slice_seconds=1).slice_seconds == 5.0
        assert sc.SongJob(None, None, None, slice_seconds=999).slice_seconds == 120.0

    def test_range_error_from_prepare(self):
        live = FakeLive()
        live.end_beat = None
        live.send = lambda cmd, params=None: (
            {"track_count": 0} if cmd == "get_session_info" else {"transport": {}, "tracks": []})
        job = sc.SongJob(live.send, live.listen, al.summarize)
        assert "error" in job.prepare() and job.state == "error" and not job.is_running()


class TestServerTools:
    def setup_method(self):
        server._song_job["job"] = None

    def _patches(self, live, tmp):
        """Fake Live and intent path; the server-built job also gets the fake clock, so the
        instantly-advancing fake playhead reads as real-time playback."""
        conn = MagicMock()
        conn.send_command.side_effect = live.send
        job_cls = server._import_songcheck().SongJob  # the copy the server actually uses
        orig_init = job_cls.__init__

        def init(job, *args, **kwargs):
            kwargs.setdefault("clock", live.clock)
            orig_init(job, *args, **kwargs)
        return (patch.object(server, "get_ableton_connection", return_value=conn),
                patch.object(server, "_mixcheck_intent_path",
                             return_value=__import__("pathlib").Path(tmp) / "intent.json"),
                patch.object(job_cls, "__init__", init))

    def test_start_status_report(self):
        live = FakeLive(end_beat=8.0)  # 2 bars, 4 s: one slice
        with tempfile.TemporaryDirectory() as tmp:
            p1, p2, p3 = self._patches(live, tmp)
            with p1, p2, p3, patch.object(server._import_analyzer_link(), "listen", side_effect=live.listen):
                text = server.analyze_song_start(None)
                assert text.startswith("Song analysis started: bars 1-2")
                server._song_job["job"].join(5.0)
                assert "Finished" in server.analyze_song_status(None)
                report = server.analyze_song_report(None)
        assert report.startswith("Song mix check: bars 1-2, 1 slice(s)")
        assert not live.playing and live.time == 37.0

    def test_only_one_job_and_port_guard(self):
        live = FakeLive()
        release = threading.Event()
        real_listen = live.listen

        def slow_listen(seconds, stop_event=None, return_frames=False):
            out = real_listen(seconds, stop_event, return_frames)
            (stop_event or release).wait(2.0)
            return out
        with tempfile.TemporaryDirectory() as tmp:
            p1, p2, p3 = self._patches(live, tmp)
            with p1, p2, p3, patch.object(server._import_analyzer_link(), "listen", side_effect=slow_listen):
                assert server.analyze_song_start(None).startswith("Song analysis started")
                assert server.analyze_song_start(None).startswith("analyze_song is running")
                assert "is running" in server.live_mixcheck(None, seconds=1)
                assert "is running" in server.analyzer_listen(None, seconds=1)
                partial = server.analyze_song_report(None)
                assert partial == "Song mix check: no slices recorded yet. still running (at bar 1)"
                out = server.analyze_song_cancel(None)
        assert out.startswith("Cancelled at bar") and "Live restored" in out
        assert not live.playing and live.time == 37.0
        assert server.analyze_song_cancel(None) == "No song analysis is running."

    def test_no_job_yet(self):
        assert "No song analysis has run yet" in server.analyze_song_status(None)
        assert "No song analysis has run yet" in server.analyze_song_report(None)

    def test_bad_levels(self):
        assert "must be" in server.analyze_song_start(None, levels="loud")

    def test_range_error_is_returned(self):
        previous = MagicMock()
        previous.is_running.return_value = False
        server._song_job["job"] = previous  # a finished earlier run
        live = FakeLive()
        live.send = lambda cmd, params=None: (
            {"track_count": 0} if cmd == "get_session_info" else {"transport": {}, "tracks": []})
        with tempfile.TemporaryDirectory() as tmp:
            p1, p2, p3 = self._patches(live, tmp)
            with p1, p2, p3:
                assert server.analyze_song_start(None).startswith("Cannot analyze the song: No arrangement clips")
        assert server._song_job["job"] is previous  # a failed start never replaces the last run
