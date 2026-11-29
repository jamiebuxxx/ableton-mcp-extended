"""Unit tests for whole-song aggregation (pure Python, no Live)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))

from MCP_Server import mixcheck as mc
from MCP_Server import songcheck as sc

NO_INTENT = {"accepted": [], "roles": {}}


def summary(level=-30.0, mid=None, side=-70.0, peak=-8.0, corr=0.99, bands=None):
    mid = level + 10 if mid is None else mid
    return {"bands_db": list(bands) if bands else [level] * 10, "mid_db": mid, "side_db": side,
            "side_minus_mid_db": side - mid, "correlation": corr, "peak_db": peak}


SILENT = summary(level=-120.0, mid=-120.0, side=-120.0, peak=-120.0, corr=None)


def make_slices(per_slice, states=None, faders=None, bars_per_slice=16, include_groups=False):
    """per_slice: list of {track_id: summary}. Each slice covers bars_per_slice bars in 4/4."""
    states = states or {}
    out = []
    for i, summaries in enumerate(per_slice):
        st = {tid: states.get(tid, {"name": "t%d" % tid}) for tid in summaries}
        fd = {tid: (faders or {}).get(tid, (0.0, True)) for tid in summaries}
        tracks, _ = sc.slice_tracks(summaries, st, fd, include_groups)
        start = i * bars_per_slice * 4.0
        out.append(sc.make_slice(i, start, start + bars_per_slice * 4.0, 30.0, tracks))
    return out


class TestRange:
    def _arr(self, ends, num=4, denom=4):
        return {"transport": {"signature_numerator": num, "signature_denominator": denom},
                "tracks": [{"arrangement_clips": [{"end_time": e} for e in ends]}]}

    def test_default_is_bar_1_to_end_of_last_clip(self):
        r = sc.song_range(self._arr([64.0, 600.0]))
        assert (r["start_bar"], r["end_bar"], r["start_beat"], r["end_beat"]) == (1, 150, 0.0, 600.0)

    def test_explicit_bars_are_inclusive(self):
        r = sc.song_range(self._arr([600.0]), start_bar=17, end_bar=32)
        assert (r["start_beat"], r["end_beat"]) == (64.0, 128.0)

    def test_no_clips_needs_end_bar(self):
        assert "error" in sc.song_range(self._arr([]))
        assert "error" not in sc.song_range(self._arr([]), end_bar=8)

    def test_end_before_start(self):
        assert "error" in sc.song_range(self._arr([600.0]), start_bar=20, end_bar=10)

    def test_three_four(self):
        r = sc.song_range(self._arr([30.0], num=3), start_bar=1)
        assert r["end_bar"] == 10 and sc.beat_to_bar(29.9, 3, 4) == 10


class TestSliceTracks:
    def test_fader_applied_and_muted_and_group_skipped(self):
        states = {1: {"name": "bass"}, 2: {"name": "old", "mute": True}, 3: {"name": "drum_grp", "is_group": True}}
        tracks, skipped = sc.slice_tracks({1: summary(), 2: summary(), 3: summary()}, states,
                                          {1: (-6.0, True)})
        assert list(tracks) == ["bass"] and sorted(skipped) == ["drum_grp", "old"]
        t = tracks["bass"]
        assert t["post"]["rms_db"] == round(t["pre"]["rms_db"] - 6.0, 1)
        assert t["post"]["pre_fader_peak_db"] == -8.0 and t["active"]

    def test_groups_kept_when_asked(self):
        tracks, skipped = sc.slice_tracks({3: summary()}, {3: {"name": "g", "is_group": True}}, {}, True)
        assert "g" in tracks and not skipped

    def test_silence_and_noise_floor_are_inactive(self):
        tracks, _ = sc.slice_tracks({1: SILENT, 2: summary(level=-95.0, mid=-85.0, side=-120.0)},
                                    {1: {"name": "a"}, 2: {"name": "b"}}, {})
        assert not tracks["a"]["active"] and not tracks["b"]["active"]

    def test_fader_at_inf_is_inactive(self):
        tracks, _ = sc.slice_tracks({1: summary()}, {1: {"name": "a"}}, {1: (float("-inf"), True)})
        assert not tracks["a"]["active"]


class TestAggregate:
    def test_stats_ignore_silent_slices_and_track_activity(self):
        # lead only enters in slice 2 (bars 33-48)
        slices = make_slices([
            {1: summary(-30.0, peak=-10.0), 2: SILENT},
            {1: summary(-28.0, peak=-4.0), 2: SILENT},
            {1: summary(-32.0, peak=-12.0), 2: summary(-40.0, peak=-20.0)},
            {1: summary(-30.0, peak=-9.0), 2: summary(-44.0, peak=-22.0)},
        ], states={1: {"name": "bass"}, 2: {"name": "lead"}})
        agg = sc.aggregate_tracks(slices)
        bass, lead = agg["bass"], agg["lead"]
        assert bass["slices_active"] == 4 and (bass["first_bar"], bass["last_bar"]) == (1, 64)
        assert bass["peak_max"] == -4.0
        assert bass["bands_median"]["1000"] == -30.0
        assert bass["bands_spread"]["1000"] > 0
        assert lead["slices_active"] == 2 and (lead["first_bar"], lead["last_bar"]) == (33, 64)
        assert lead["bands_median"]["1000"] == -42.0  # silent slices did not drag it down
        assert lead["peak_max"] == -20.0

    def test_median_rms_and_crest(self):
        slices = make_slices([{1: summary(-30.0, mid=-20.0, peak=-8.0)},
                              {1: summary(-30.0, mid=-10.0, peak=-2.0)},
                              {1: summary(-30.0, mid=-14.0, peak=-4.0)}])
        a = sc.aggregate_tracks(slices)["t1"]
        assert abs(a["rms_median"] - (-14.0)) < 0.1
        assert abs(a["crest_median"] - 10.0) < 0.2  # crests 12, 8, 10

    def test_fader_range_reported(self):
        slices = make_slices([{1: summary()}, {1: summary()}], faders={1: (-3.0, True)})
        slices[1]["tracks"]["t1"]["fader_db"] = -6.0
        a = sc.aggregate_tracks(slices)["t1"]
        assert (a["fader_db_min"], a["fader_db_max"]) == (-6.0, -3.0)

    def test_silent_whole_run(self):
        a = sc.aggregate_tracks(make_slices([{1: SILENT}, {1: SILENT}]))["t1"]
        assert a["slices_active"] == 0 and "rms_median" not in a


class TestConsistency:
    def _song(self, n=8, lead_level=-46.0, lead_from=0):
        per = []
        for i in range(n):
            per.append({1: summary(-24.0, peak=-6.0),  # bass
                        2: summary(lead_level, peak=-26.0) if i >= lead_from else SILENT})
        return make_slices(per, states={1: {"name": "bass"}, 2: {"name": "lead"}}, bars_per_slice=20)

    def test_counts_and_bars(self):
        slices = self._song()
        findings, hidden, roles = sc.consistent_findings(slices, None, NO_INTENT)
        f = [x for x in findings if (x["track"], x["flag"]) == ("lead", "level_hierarchy")][0]
        assert (f["count"], f["active"]) == (8, 8) and f["bars"] == "bars 1-160"
        assert not f["occasional"] and roles["lead"] == "lead"

    def test_active_counts_only_where_track_plays(self):
        slices = self._song(lead_from=5)
        findings, _, _ = sc.consistent_findings(slices, None, NO_INTENT)
        f = [x for x in findings if (x["track"], x["flag"]) == ("lead", "level_hierarchy")][0]
        assert (f["count"], f["active"]) == (3, 3) and f["bars"] == "bars 101-160"

    def test_one_off_is_occasional(self):
        per = [{1: summary(-24.0, peak=-6.0)} for _ in range(6)]
        per[3] = {1: summary(-24.0, peak=0.0)}  # one clipped moment
        slices = make_slices(per, states={1: {"name": "bass"}})
        findings, _, _ = sc.consistent_findings(slices, None, NO_INTENT)
        clip = [x for x in findings if x["flag"] == "clipping"][0]
        assert clip["count"] == 1 and clip["occasional"] and clip["bars"] == "bars 49-64"

    def test_split_ranges(self):
        assert sc.format_ranges(sc.bar_ranges(make_slices([{}] * 5), [0, 1, 3])) == "bars 1-32, bars 49-64"

    def test_accepted_flags_hidden_and_counted_once(self):
        slices = self._song()
        intent = {"accepted": [{"track": "lead", "flag": "level_hierarchy"}], "roles": {}}
        findings, hidden, _ = sc.consistent_findings(slices, None, intent)
        assert not any(x["flag"] == "level_hierarchy" for x in findings) and hidden == 1
        findings, hidden, _ = sc.consistent_findings(slices, None, intent, show_accepted=True)
        assert any(x["flag"] == "level_hierarchy" for x in findings) and hidden == 0

    def test_role_override_from_intent(self):
        per = [{1: summary(-24.0), 2: summary(-46.0)} for _ in range(3)]
        slices = make_slices(per, states={1: {"name": "OP-XY_a"}, 2: {"name": "OP-XY_b"}})
        findings, _, roles = sc.consistent_findings(slices, {"OP-XY_a": "bass", "OP-XY_b": "lead"}, NO_INTENT)
        assert roles["OP-XY_b"] == "lead"
        assert any((x["track"], x["flag"], x["severity"]) == ("OP-XY_b", "level_hierarchy", "warn") for x in findings)

    def test_pre_levels_ignore_fader_for_balance(self):
        per = [{1: summary(-24.0), 2: summary(-24.0)} for _ in range(3)]
        slices = make_slices(per, states={1: {"name": "bass"}, 2: {"name": "lead"}}, faders={2: (-20.0, True)})
        post, _, _ = sc.consistent_findings(slices, None, NO_INTENT, levels="post")
        pre, _, _ = sc.consistent_findings(slices, None, NO_INTENT, levels="pre")
        assert any(x["flag"] == "level_hierarchy" for x in post)
        assert not any(x["flag"] == "level_hierarchy" or x["track"] == "MIX" for x in pre)


class TestBalance:
    def test_section_where_drums_drop_back(self):
        per = []
        for i in range(6):
            kick = -16.0 if i not in (3, 4) else -26.0  # breakdown: drums pulled back
            per.append({1: summary(kick - 10), 2: summary(-28.0)})
        slices = make_slices(per, states={1: {"name": "kick"}, 2: {"name": "pad"}})
        roles = {"kick": "kick", "pad": "pad"}
        bal = sc.balance_by_slice(slices, roles)
        assert len(bal["rows"]) == 6 and bal["median_db"] is not None
        assert [(c["start_bar"], c["end_bar"], c["direction"]) for c in bal["callouts"]] == [(49, 80, "back")]

    def test_no_drums_no_number(self):
        slices = make_slices([{2: summary()}] * 3, states={2: {"name": "pad"}})
        bal = sc.balance_by_slice(slices, {"pad": "pad"})
        assert bal["median_db"] is None and not bal["callouts"]

    def test_entries_and_exits(self):
        agg = {"lead": {"slices_active": 2, "first_bar": 33, "last_bar": 64},
               "bass": {"slices_active": 4, "first_bar": 1, "last_bar": 48},
               "fx": {"slices_active": 0}}
        moves = sc.entries_and_exits(agg, 1, 64)
        assert moves == ["bass: last heard in bar 48", "fx: silent for the whole range", "lead: enters at bar 33"]


class TestReport:
    def test_report_sections(self):
        per = [{1: summary(-24.0, peak=-6.0), 2: summary(-46.0, peak=-26.0), 3: summary(-30.0)} for _ in range(4)]
        slices = make_slices(per, states={1: {"name": "bass"}, 2: {"name": "lead"}, 3: {"name": "kick"}},
                             faders={1: (-1.5, True), 3: (0.0, False)})
        text = sc.format_song_report({"slices": slices, "levels": "post", "skipped": ["old_take"],
                                      "soloed": [], "notes": ["Arrangement loop was on; turned off for the run "
                                                              "and back on afterwards."]}, NO_INTENT)
        assert text.startswith("Song mix check: bars 1-64, 4 slice(s), 2m 00s of playback, levels post-fader")
        assert "bass [bass]: bars 1-64 (4/4 slices)" in text and "fader -1.5 dB" in text
        assert "(approx)" in text
        assert "flagged in 4 of 4 slices, bars 1-64" in text
        assert "Balance by section" in text
        assert "Skipped (muted or group): old_take" in text and "Arrangement loop was on" in text
        assert "Levels: post-fader" in text

    def test_partial_and_empty(self):
        slices = make_slices([{1: summary()}])
        text = sc.format_song_report({"slices": slices, "partial": True, "reason": "you stopped playback at bar 12",
                                      "start_bar": 1, "end_bar": 150}, NO_INTENT)
        assert "PARTIAL: you stopped playback at bar 12 (requested bars 1-150)." in text
        assert "no slices" in sc.format_song_report({"slices": []}, NO_INTENT)

    def test_pre_report_has_no_balance(self):
        slices = make_slices([{1: summary(), 2: summary()}] * 3, states={1: {"name": "kick"}, 2: {"name": "pad"}})
        text = sc.format_song_report({"slices": slices, "levels": "pre"}, NO_INTENT)
        assert "Balance by section" not in text and "PRE-fader" in text
