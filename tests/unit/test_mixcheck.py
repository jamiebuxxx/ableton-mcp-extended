"""Unit tests for mix check rules and intent handling (pure Python, no numpy)."""
import copy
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

from MCP_Server import mixcheck as mc
from MCP_Server.server import mixcheck_accept

QUIET = -120.0


def metrics(peak=-8.0, rms=-20.0, crest=12.0, bands=None, corr=0.5, side_mid=-6.0,
            low_side_mid=-30.0, mono_loss=-0.5, clipped=0, dc=0.0, mono_file=False,
            resonances=None, silent=False):
    b = {"31.5": -60.0, "63.0": -40.0, "125": -30.0, "250": -30.0, "500": -30.0,
         "1000": -30.0, "2000": -30.0, "4000": -32.0, "8000": -36.0, "16000": -50.0}
    b.update(bands or {})
    return {"peak_db": peak, "rms_db": rms, "crest_db": crest, "clipped_samples": clipped,
            "dc_offset": dc, "silent": silent, "is_mono_file": mono_file, "bands_db": b,
            "resonances": resonances or [], "centroid_hz": 1000,
            "stereo": {"correlation": corr, "side_mid_db": side_mid,
                       "low_side_mid_db": low_side_mid, "mono_loss_db": mono_loss}}


def flags(findings):
    return {(f["track"], f["flag"]) for f in findings}


def run(stems, overrides=None, intent=None, show=False):
    intent = intent or {"accepted": [], "roles": {}}
    return mc.build_report(stems, overrides, intent, show)


class TestRoles:
    def test_detects_roles_from_studio_style_names(self):
        assert mc.detect_role("DFAM_Kick_Dry") == "kick"
        assert mc.detect_role("NGEN_DrmGn") == "drums"
        assert mc.detect_role("P12_Pad_Wet") == "pad"
        assert mc.detect_role("Snare_Top") == "snare"
        assert mc.detect_role("OPXY_Aud") == "other"

    def test_override_wins(self):
        assert mc.detect_role("OPXY_Aud", {"OPXY_Aud": "bass"}) == "bass"


class TestGainAndLow:
    def test_clipping_and_hot_peak(self):
        f, _, _ = run({"A": metrics(peak=0.0, clipped=12), "B": metrics(peak=-0.3)})
        assert ("A", "clipping") in flags(f) and ("B", "peak_hot") in flags(f)
        assert ("A", "peak_hot") not in flags(f)

    def test_very_quiet_is_info(self):
        f, _, _ = run({"A": metrics(peak=-40, rms=-52)})
        assert [x["severity"] for x in f if x["flag"] == "very_quiet"] == ["info"]

    def test_sub_rumble_for_non_bass_but_not_for_bass_or_kick(self):
        rumble = metrics(bands={"31.5": -30.0})
        f, _, _ = run({"Pad_Wet": rumble, "Bass_Dry": copy.deepcopy(rumble), "Kick_Dry": copy.deepcopy(rumble)})
        assert ("Pad_Wet", "sub_rumble") in flags(f)
        assert ("Bass_Dry", "sub_rumble") not in flags(f)
        assert ("Kick_Dry", "sub_rumble") not in flags(f)

    def test_low_cut_needed_for_pad(self):
        f, _, _ = run({"Pad_Wet": metrics(bands={"63.0": -28.0})})
        assert ("Pad_Wet", "low_cut_needed") in flags(f)


class TestTone:
    def test_mud_detected_with_concrete_cut(self):
        f, _, _ = run({"Keys_Dry": metrics(bands={"250": -20.0, "500": -20.0})})
        mud = [x for x in f if x["flag"] == "mud"][0]
        assert "300 Hz" in mud["text"] and "2-3 dB" in mud["text"]

    def test_harsh_not_flagged_for_hats_but_flagged_for_lead(self):
        bright = metrics(bands={"2000": -24.0, "4000": -22.0})
        f, _, _ = run({"Lead_Dry": bright, "Hat_Closed": copy.deepcopy(bright)})
        assert ("Lead_Dry", "harsh") in flags(f)
        assert ("Hat_Closed", "harsh") not in flags(f)

    def test_snare_gets_more_headroom_before_harsh(self):
        mild = metrics(bands={"2000": -25.0, "4000": -25.0})  # +5 dB over 500-1k
        f, _, _ = run({"Snare_Top": mild, "Lead_Dry": copy.deepcopy(mild)})
        assert ("Lead_Dry", "harsh") in flags(f) and ("Snare_Top", "harsh") not in flags(f)

    def test_resonance_flagged_only_when_prominent_and_not_for_hats(self):
        res = [{"freq_hz": 3047.8, "prominence_db": 18.3}]
        f, _, _ = run({"Lead_Dry": metrics(resonances=res), "Hat_Closed": metrics(resonances=res)})
        assert ("Lead_Dry", "resonance") in flags(f) and ("Hat_Closed", "resonance") not in flags(f)
        weak = [{"freq_hz": 900, "prominence_db": 8.5}]
        f2, _, _ = run({"Lead_Dry": metrics(resonances=weak)})
        assert ("Lead_Dry", "resonance") not in flags(f2)


class TestDynamicsAndStereo:
    def test_over_compressed_drums_and_over_dynamic_pad(self):
        f, _, _ = run({"Kick_Dry": metrics(crest=3.0), "Pad_Wet": metrics(crest=24.0)})
        assert ("Kick_Dry", "over_compressed") in flags(f)
        assert ("Pad_Wet", "over_dynamic") in flags(f)

    def test_core_drums_must_be_mono_but_other_roles_may_be_wide(self):
        wide = metrics(corr=0.2, side_mid=-4.0)
        f, _, _ = run({"Kick_Dry": wide, "Snare_Top": copy.deepcopy(wide), "Pad_Wet": copy.deepcopy(wide)})
        assert ("Kick_Dry", "not_mono") in flags(f) and ("Snare_Top", "not_mono") in flags(f)
        assert ("Pad_Wet", "not_mono") not in flags(f)

    def test_mono_core_passes_when_mono(self):
        f, _, _ = run({"Kick_Dry": metrics(corr=1.0, side_mid=-60.0, mono_file=False)})
        assert ("Kick_Dry", "not_mono") not in flags(f)

    def test_bass_wide_below_120(self):
        f, _, _ = run({"Bass_Dry": metrics(low_side_mid=-10.0)})
        assert ("Bass_Dry", "bass_wide_low") in flags(f)

    def test_phase_and_mono_compat(self):
        f, _, _ = run({"Pad_Wet": metrics(corr=-0.6, mono_loss=-9.0), "Keys_Dry": metrics(corr=0.3, mono_loss=-4.5)})
        assert ("Pad_Wet", "phase_issue") in flags(f) and ("Keys_Dry", "mono_compat") in flags(f)


class TestMixLevel:
    def test_drums_back_flagged_with_amount(self):
        stems = {"NGEN_DrmGn": metrics(rms=-30.0), "P12_Pad_Wet": metrics(rms=-18.0)}
        f, _, _ = run(stems)
        d = [x for x in f if x["flag"] == "drums_back"][0]
        assert "12" in d["text"] and "forward" in d["text"]

    def test_drums_forward_not_flagged(self):
        stems = {"NGEN_DrmGn": metrics(rms=-14.0), "P12_Pad_Wet": metrics(rms=-20.0)}
        f, _, _ = run(stems)
        assert ("MIX", "drums_back") not in flags(f)

    def test_kick_bass_clash(self):
        k = metrics(bands={"63.0": -22.0, "125": -28.0})
        b = metrics(bands={"63.0": -24.0, "125": -30.0})
        f, _, _ = run({"Kick_Dry": k, "Bass_Dry": b})
        assert ("MIX", "kick_bass_clash") in flags(f)

    def test_band_crowded_needs_four_stems(self):
        crowd = {n: metrics(bands={"250": -20.0}) for n in ("A_Keys", "B_Pad", "C_Synth", "D_Lead")}
        f, _, _ = run(crowd)
        assert ("MIX", "band_crowded") in flags(f)
        f2, _, _ = run({n: crowd[n] for n in ("A_Keys", "B_Pad", "C_Synth")})
        assert ("MIX", "band_crowded") not in flags(f2)

    def test_silent_and_error_stems_are_handled(self):
        f, _, _ = run({"Quiet": metrics(silent=True), "Broken": {"error": "bad file"}})
        assert ("Broken", "unreadable") in flags(f)


class TestIntent:
    def test_accepted_flags_are_hidden_and_counted_silently(self):
        stems = {"Kick_Dry": metrics(corr=0.2, side_mid=-4.0)}
        intent = {"accepted": [{"track": "Kick_Dry", "flag": "not_mono"}], "roles": {}}
        f, hidden, roles = run(stems, intent=intent)
        assert ("Kick_Dry", "not_mono") not in flags(f) and hidden == 1
        f2, hidden2, _ = run(stems, intent=intent, show=True)
        assert ("Kick_Dry", "not_mono") in flags(f2) and hidden2 == 0

    def test_wildcards(self):
        stems = {"Kick_Dry": metrics(corr=0.2, side_mid=-4.0, peak=-0.2)}
        intent = {"accepted": [{"track": "Kick_Dry", "flag": "*"}], "roles": {}}
        f, hidden, _ = run(stems, intent=intent)
        assert f == [] and hidden >= 2

    def test_intent_file_roundtrip_and_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = mc.intent_path_for(str(Path(tmp) / "My Song Project" / "song.als"))
            assert p == Path(tmp) / "My Song Project" / "mixcheck" / "intent.json"
            data = mc.load_intent(p)
            assert data == {"accepted": [], "roles": {}}
            assert mc.accept_flag(data, "Kick_Dry", "not_mono") is True
            assert mc.accept_flag(data, "Kick_Dry", "not_mono") is False
            mc.save_intent(p, data)
            assert mc.is_accepted(mc.load_intent(p), "Kick_Dry", "not_mono")
            assert not mc.is_accepted(mc.load_intent(p), "Kick_Dry", "harsh")

    def test_report_text_lists_findings_by_severity(self):
        stems = {"Kick_Dry": metrics(peak=0.0, clipped=5, crest=3.0)}
        f, hidden, roles = run(stems)
        text = mc.format_report(stems, f, hidden, roles)
        assert text.index("[FIX]") < text.index("[CHECK]")
        assert "Kick_Dry [kick]" in text


class TestAcceptTool:
    @patch('MCP_Server.server.get_ableton_connection')
    def test_accept_persists_next_to_the_set_and_sets_roles(self, mock_conn):
        with tempfile.TemporaryDirectory() as tmp:
            conn = MagicMock()
            conn.send_command.return_value = {"file_path": str(Path(tmp) / "p" / "s.als")}
            mock_conn.return_value = conn
            r1 = mixcheck_accept(MagicMock(), track="Kick_Dry", flag="not_mono")
            r2 = mixcheck_accept(MagicMock(), track="Kick_Dry", flag="not_mono")
            r3 = mixcheck_accept(MagicMock(), track="OPXY_Aud", role="bass")
            assert "intentional" in r1 and "Already noted" in r2 and "set to bass" in r3
            data = mc.load_intent(Path(tmp) / "p" / "mixcheck" / "intent.json")
            assert data["accepted"] == [{"track": "Kick_Dry", "flag": "not_mono"}]
            assert data["roles"] == {"OPXY_Aud": "bass"}


class TestCleanupHelpers:
    def test_scratch_folder_sits_next_to_the_set(self):
        assert mc.scratch_stems_dir("/Users/j/Music/Ableton/Song Project/song.als") == \
            Path("/Users/j/Music/Ableton/Song Project/mixcheck/stems")
        assert mc.scratch_stems_dir("", fallback_root=Path("/tmp/c")) == Path("/tmp/c/_unsaved_mixcheck/stems")

    def test_is_scratch_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            sp = str(Path(tmp) / "p" / "s.als")
            scratch = mc.scratch_stems_dir(sp)
            scratch.mkdir(parents=True)
            assert mc.is_scratch_dir(scratch, sp)
            assert not mc.is_scratch_dir(Path(tmp), sp)

    def test_safe_cleanup_folder_rules(self):
        assert not mc.is_safe_cleanup_folder(Path("/"))
        assert not mc.is_safe_cleanup_folder(Path.home())
        assert not mc.is_safe_cleanup_folder(Path("/Users"))
        with tempfile.TemporaryDirectory() as tmp:
            deep = Path(tmp) / "a" / "b"
            deep.mkdir(parents=True)
            assert mc.is_safe_cleanup_folder(deep)

    def test_only_successfully_analyzed_top_level_wavs_are_selected(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            for n in ("Good.wav", "Bad.wav", "notes.txt"):
                (d / n).write_bytes(b"x")
            (d / "sub").mkdir()
            (d / "sub" / "Nested.wav").write_bytes(b"x")
            (d / "Link.wav").symlink_to(d / "Good.wav")
            stems = {"Good": {"peak_db": -3}, "Bad": {"error": "unreadable"}, "Link": {"peak_db": -3}}
            picked = sorted(p.name for p in mc.stems_to_cleanup(d, stems))
            assert picked == ["Good.wav"]



class TestLiveMetrics:
    """Live analyzer summaries run through the same rules as exported stems."""

    @staticmethod
    def _summary(bands, mid=-20.0, side=-60.0, peak=-8.0, corr=0.99):
        return {"bands_db": bands, "mid_db": mid, "side_db": side, "side_minus_mid_db": side - mid,
                "correlation": corr, "peak_db": peak}

    def test_shape_matches_stem_metrics(self):
        m = mc.live_metrics(self._summary([-40.0] * 10))
        assert set(m["bands_db"]) == {"31.5", "63.0", "125", "250", "500", "1000", "2000", "4000", "8000", "16000"}
        assert m["silent"] is False and m["stereo"]["low_side_mid_db"] == -120.0

    def test_silent_track(self):
        m = mc.live_metrics(self._summary([-120.0] * 10, mid=-120.0, side=-120.0, peak=-120.0, corr=None))
        assert m["silent"] is True
        assert mc.stem_findings("x", m, "other") == []

    def test_rms_uses_mid_and_side_power(self):
        m = mc.live_metrics(self._summary([-40.0] * 10, mid=-20.0, side=-20.0))
        assert abs(m["rms_db"] - (-17.0)) < 0.1  # two equal powers add 3 dB

    def test_hot_peak_and_clipping(self):
        hot = mc.live_metrics(self._summary([-30.0] * 10, peak=-0.5))
        clipped = mc.live_metrics(self._summary([-30.0] * 10, peak=0.0))
        assert not mc.live_metrics(self._summary([-30.0] * 10))["clipped_samples"]
        assert clipped["clipped_samples"] == 1
        assert any(f["flag"] == "peak_hot" for f in mc.stem_findings("synth", hot, "synth"))
        assert any(f["flag"] == "clipping" for f in mc.stem_findings("synth", clipped, "synth"))

    def test_wide_kick_is_flagged(self):
        wide = mc.live_metrics(self._summary([-30.0] * 10, mid=-20.0, side=-24.0, corr=0.4))
        assert any(f["flag"] == "not_mono" for f in mc.stem_findings("kick", wide, "kick"))

    def test_bass_heavy_pad_needs_low_cut(self):
        bands = [-60.0, -20.0, -22.0, -30.0, -40.0, -50.0, -55.0, -60.0, -70.0, -80.0]
        m = mc.live_metrics(self._summary(bands))
        assert any(f["flag"] == "low_cut_needed" for f in mc.stem_findings("pad", m, "pad"))

    def test_report_through_build_report(self):
        stems = {"kick": mc.live_metrics(self._summary([-30.0] * 10, mid=-25.0)),
                 "pad": mc.live_metrics(self._summary([-30.0] * 10, mid=-10.0))}
        findings, hidden, roles = mc.build_report(stems, None, {})
        text = mc.format_live_report(stems, findings, hidden, roles, 8.0)
        assert text.startswith("Live mix check: 2 track(s), 8s of playback")
        assert "analyze_stems" in text
        assert any(f["flag"] == "drums_back" for f in findings)

    def test_pre_mode_skips_balance_rules(self):
        stems = {"kick": mc.live_metrics(self._summary([-30.0] * 10, mid=-25.0)),
                 "pad": mc.live_metrics(self._summary([-30.0] * 10, mid=-10.0))}
        findings, _, _ = mc.build_report(stems, None, {}, levels="pre")
        assert not any(f["track"] == "MIX" for f in findings)
        text = mc.format_live_report(stems, findings, 0, {"kick": "kick", "pad": "pad"}, 8.0, "pre")
        assert "PRE-fader" in text


class TestFader:
    def test_display_text_is_exact(self):
        assert mc.fader_db(0.7, "-3.2 dB") == (-3.2, True)
        assert mc.fader_db(0.85, "0.0 dB") == (0.0, True)
        assert mc.fader_db(1.0, "6.0 dB") == (6.0, True)
        db, exact = mc.fader_db(0.0, "-inf dB")
        assert db == float("-inf") and exact

    def test_fallback_approximation(self):
        assert mc.fader_db(0.85) == (0.0, False)
        assert mc.fader_db(1.0)[0] == 6.0
        assert mc.fader_db(0.0)[0] == float("-inf")
        assert mc.fader_db(0.2)[0] < mc.fader_db(0.4)[0] < mc.fader_db(0.6)[0] < 0

    def test_apply_fader_shifts_levels_only(self):
        m = metrics(peak=-8.0, rms=-20.0, crest=12.0)
        m["live"] = True
        post = mc.apply_fader(m, -10.0)
        assert post["peak_db"] == -18.0 and post["rms_db"] == -30.0
        assert post["bands_db"]["1000"] == -40.0
        assert post["crest_db"] == 12.0 and post["stereo"] == m["stereo"]
        assert post["pre_fader_peak_db"] == -8.0 and post["fader_db"] == -10.0
        assert m["peak_db"] == -8.0  # input untouched

    def test_hot_chain_pulled_down_by_fader_is_not_clipping(self):
        m = metrics(peak=2.0, rms=-10.0, crest=12.0, clipped=1)
        m["live"] = True
        post = mc.apply_fader(m, -8.0)
        assert post["clipped_samples"] == 0
        assert not {"clipping", "peak_hot"} & {f["flag"] for f in mc.stem_findings("synth", post, "synth")}

    def test_fader_at_inf_is_silent(self):
        assert mc.apply_fader(metrics(), float("-inf"))["silent"] is True


class TestQuietAndHierarchy:
    def test_very_quiet_targets_minus_12(self):
        f = [x for x in mc.stem_findings("OP-XY_aud", metrics(peak=-36.0, rms=-48.0), "other")
             if x["flag"] == "very_quiet"][0]
        assert "-12 dBFS" in f["text"] and "+24 dB" in f["text"] and "hardware" not in f["text"]
        f = [x for x in mc.stem_findings("OP-XY_aud", metrics(peak=-50.0, rms=-62.0), "other")
             if x["flag"] == "very_quiet"][0]
        assert "+38 dB" in f["text"] and "hardware captures" in f["text"]

    def test_lead_far_under_bass(self):
        stems = {"bass": metrics(rms=-14.0), "lead": metrics(rms=-30.0), "kick": metrics(rms=-16.0)}
        f, _, _ = run(stems)
        hits = [x for x in f if x["flag"] == "level_hierarchy"]
        assert [(x["track"], x["severity"]) for x in hits] == [("lead", "warn")]
        assert "16.0 dB" in hits[0]["text"] and "bass" in hits[0]["text"]

    def test_lead_close_to_bass_is_fine(self):
        f, _, _ = run({"bass": metrics(rms=-14.0), "lead": metrics(rms=-20.0)})
        assert not any(x["flag"] == "level_hierarchy" for x in f)

    def test_generic_name_far_below_the_rest(self):
        stems = {"OPXY_a": metrics(rms=-15.0), "OPXY_b": metrics(rms=-17.0),
                 "OPXY_c": metrics(rms=-16.0), "OPXY_d": metrics(rms=-38.0)}
        f, _, _ = run(stems)
        hits = [(x["track"], x["severity"]) for x in f if x["flag"] == "level_hierarchy"]
        assert hits == [("OPXY_d", "info")]

    def test_hats_may_sit_low(self):
        stems = {"bass": metrics(rms=-15.0), "pad": metrics(rms=-17.0),
                 "kick": metrics(rms=-16.0), "hats": metrics(rms=-38.0)}
        f, _, _ = run(stems)
        assert not any(x["flag"] == "level_hierarchy" for x in f)
