"""Unit tests for stem analysis (needs numpy; skipped where it is not installed)."""
import os
import struct
import sys
import tempfile
import wave
from pathlib import Path
from unittest.mock import MagicMock, patch

_mock_mcp_module = MagicMock()
_mock_fastmcp = MagicMock()
_mock_fastmcp.FastMCP.return_value.tool.return_value = lambda fn: fn
sys.modules['mcp'] = _mock_mcp_module
sys.modules['mcp.server'] = MagicMock()
sys.modules['mcp.server.fastmcp'] = _mock_fastmcp

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None

if np is not None:
    from MCP_Server import mixanalysis as ma
    from MCP_Server.server import analyze_stems, mixcheck_accept

    SR = 48000
    T = np.arange(SR * 4) / SR

    def write_pcm(path, data, bits=16):
        """Write float stereo data (frames x 2) as integer PCM WAV."""
        with wave.open(str(path), "wb") as w:
            w.setnchannels(data.shape[1])
            w.setsampwidth(bits // 8)
            w.setframerate(SR)
            scaled = np.clip(data, -1, 1)
            if bits == 16:
                w.writeframes((scaled * 32767).astype("<i2").tobytes())
            elif bits == 24:
                ints = (scaled * 8388607).astype(np.int32).reshape(-1)
                w.writeframes(b"".join(struct.pack("<i", int(v))[:3] for v in ints))

    def write_float32(path, data):
        raw = data.astype("<f4").tobytes()
        fmt = struct.pack("<HHIIHH", 3, data.shape[1], SR, SR * data.shape[1] * 4, data.shape[1] * 4, 32)
        body = b"WAVE" + b"fmt " + struct.pack("<I", 16) + fmt + b"data" + struct.pack("<I", len(raw)) + raw
        Path(path).write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)

    def stereo(l, r=None):
        return np.stack([l, l if r is None else r], 1).astype(np.float32)

    class TestReadWav:
        def test_reads_16_24_bit_and_float(self):
            sig = stereo(0.5 * np.sin(2 * np.pi * 440 * T))
            with tempfile.TemporaryDirectory() as tmp:
                for name, writer in (("a16", lambda p: write_pcm(p, sig, 16)),
                                     ("a24", lambda p: write_pcm(p, sig, 24)),
                                     ("f32", lambda p: write_float32(p, sig))):
                    p = Path(tmp) / (name + ".wav")
                    writer(p)
                    data, sr = ma.read_wav(p)
                    assert sr == SR and data.shape == sig.shape
                    assert abs(float(np.abs(data).max()) - 0.5) < 0.01, name

        def test_rejects_non_wav(self):
            with tempfile.TemporaryDirectory() as tmp:
                p = Path(tmp) / "x.wav"
                p.write_bytes(b"not a wav file at all")
                try:
                    ma.read_wav(p)
                    raise AssertionError("expected ValueError")
                except ValueError:
                    pass

    class TestMetrics:
        def test_sine_levels_and_band(self):
            m = ma.analyze_stem(stereo(0.5 * np.sin(2 * np.pi * 100 * T)), SR)
            assert m["peak_db"] == -6.0 and m["rms_db"] == -9.0 and m["crest_db"] == 3.0
            assert m["bands_db"]["125"] > -10 and m["bands_db"]["1000"] < -90

        def test_resonance_is_found(self):
            rng = np.random.default_rng(1)
            x = rng.standard_normal(len(T)) * 0.05 + 0.05 * np.sin(2 * np.pi * 3000 * T)
            res = ma.analyze_stem(stereo(x), SR)["resonances"]
            assert res and abs(res[0]["freq_hz"] - 3000) < 150 and res[0]["prominence_db"] > 10

        def test_stereo_measurements(self):
            tone = 0.3 * np.sin(2 * np.pi * 220 * T)
            inv = ma.analyze_stem(stereo(tone, -tone), SR)["stereo"]
            assert inv["correlation"] == -1.0 and inv["side_mid_db"] == 60.0 and inv["mono_loss_db"] < -60
            same = ma.analyze_stem(stereo(tone), SR)["stereo"]
            assert same["correlation"] == 1.0 and same["side_mid_db"] < -60 and same["mono_loss_db"] == 0.0

        def test_out_of_phase_stem_still_has_a_real_spectrum(self):
            tone = 0.3 * np.sin(2 * np.pi * 220 * T)
            m = ma.analyze_stem(stereo(tone, -tone), SR)
            assert m["bands_db"]["250"] > -15          # the 220 Hz tone is in the 250 Hz octave
            assert m["bands_db"]["31.5"] < -90         # and there is no phantom sub energy
            assert 150 < m["centroid_hz"] < 300

        def test_wide_bass_shows_low_side_energy(self):
            a = 0.3 * np.sin(2 * np.pi * 60 * T)
            b = 0.3 * np.sin(2 * np.pi * 60 * T + 1.5)
            assert ma.analyze_stem(stereo(a, b), SR)["stereo"]["low_side_mid_db"] > -6

        def test_clipping_dc_and_silence(self):
            rng = np.random.default_rng(2)
            c = np.clip(rng.standard_normal(len(T)) * 0.6 + 0.02, -1, 1)
            m = ma.analyze_stem(stereo(c), SR)
            assert m["clipped_samples"] > 0 and m["dc_offset"] > 0.005 and m["peak_db"] == 0.0
            z = ma.analyze_stem(np.zeros((SR, 2), np.float32), SR)
            assert z["silent"] and z["resonances"] == []

        def test_mono_file(self):
            m = ma.analyze_stem((0.4 * np.sin(2 * np.pi * 200 * T)).astype(np.float32)[:, None], SR)
            assert m["is_mono_file"] and m["stereo"]["correlation"] == 1.0

    class TestAnalyzeStemsTool:
        def _make_stems(self, folder):
            rng = np.random.default_rng(3)
            env = np.exp(-6 * (T % 0.5))
            kick = 0.9 * np.sin(2 * np.pi * 55 * T) * env
            write_pcm(folder / "Kick_Dry.wav", stereo(kick, 0.6 * np.roll(kick, 40)), 16)   # wide, not mono
            write_pcm(folder / "Pad_Wet.wav", stereo(0.02 * np.sin(2 * np.pi * 330 * T)), 24)  # quiet pad
            write_pcm(folder / "Lead_Dry.wav", stereo(0.4 * rng.standard_normal(len(T)) * np.sin(2 * np.pi * 3000 * T)), 16)
            write_float32(folder / "Silent_Track.wav", np.zeros((SR, 2), np.float32))

        @patch('MCP_Server.server.get_ableton_connection')
        def test_end_to_end_report(self, mock_conn):
            with tempfile.TemporaryDirectory() as tmp:
                stems = Path(tmp) / "stems"
                stems.mkdir()
                self._make_stems(stems)
                conn = MagicMock()
                conn.send_command.return_value = {"file_path": str(Path(tmp) / "p" / "s.als")}
                mock_conn.return_value = conn
                report = analyze_stems(MagicMock(), str(stems))
                assert "Mix check: 4 stem(s)" in report
                assert "Kick_Dry [kick]" in report and "Silent_Track [other]: silent" in report
                assert "[CHECK] Kick_Dry: Core kick should be mono" in report

                # once the user says the wide kick is intentional it is no longer flagged
                mixcheck_accept(MagicMock(), track="Kick_Dry", flag="not_mono")
                again = analyze_stems(MagicMock(), str(stems))
                assert "Core kick should be mono" not in again
                assert "hidden because you marked them intentional" in again
                shown = analyze_stems(MagicMock(), str(stems), show_accepted=True)
                assert "Core kick should be mono" in shown

        @patch('MCP_Server.server.get_ableton_connection')
        def test_bad_folder_and_empty_folder(self, mock_conn):
            mock_conn.return_value = MagicMock()
            assert "is not a folder" in analyze_stems(MagicMock(), "/definitely/not/here")
            with tempfile.TemporaryDirectory() as tmp:
                assert "No .wav stems found" in analyze_stems(MagicMock(), tmp)

        def _tool_setup(self, mock_conn, tmp):
            set_path = str(Path(tmp) / "Song Project" / "song.als")
            conn = MagicMock()
            conn.send_command.return_value = {"file_path": set_path}
            mock_conn.return_value = conn
            from MCP_Server import mixcheck as _mc
            scratch = _mc.scratch_stems_dir(set_path)
            scratch.mkdir(parents=True)
            return scratch

        def _drop_stems(self, folder):
            tone = 0.4 * np.sin(2 * np.pi * 200 * T)
            write_pcm(folder / "Pad_Wet.wav", stereo(tone), 16)
            write_pcm(folder / "Lead_Dry.wav", stereo(tone * 0.5), 16)

        @patch('MCP_Server.server.get_ableton_connection')
        def test_scratch_folder_is_cleaned_after_analysis(self, mock_conn):
            with tempfile.TemporaryDirectory() as tmp:
                scratch = self._tool_setup(mock_conn, tmp)
                self._drop_stems(scratch)
                (scratch / "broken.wav").write_bytes(b"not audio")
                (scratch / "notes.txt").write_text("keep me")
                report = analyze_stems(MagicMock())          # no folder -> scratch
                assert "Pad_Wet [pad]" in report and "Cleaned up: deleted 2 analyzed stem(s)" in report
                assert sorted(p.name for p in scratch.iterdir()) == ["broken.wav", "notes.txt"]

        @patch('MCP_Server.server.get_ableton_connection')
        def test_other_folders_are_left_alone_by_default(self, mock_conn):
            with tempfile.TemporaryDirectory() as tmp:
                self._tool_setup(mock_conn, tmp)
                final = Path(tmp) / "Mixbus_Handoff" / "stems"
                final.mkdir(parents=True)
                self._drop_stems(final)
                report = analyze_stems(MagicMock(), str(final))
                assert "no cleanup" in report
                assert len(list(final.glob("*.wav"))) == 2

        @patch('MCP_Server.server.get_ableton_connection')
        def test_explicit_cleanup_true_and_false(self, mock_conn):
            with tempfile.TemporaryDirectory() as tmp:
                scratch = self._tool_setup(mock_conn, tmp)
                self._drop_stems(scratch)
                analyze_stems(MagicMock(), str(scratch), cleanup=False)
                assert len(list(scratch.glob("*.wav"))) == 2          # scratch but cleanup=False
                other = Path(tmp) / "x" / "y"
                other.mkdir(parents=True)
                self._drop_stems(other)
                analyze_stems(MagicMock(), str(other), cleanup=True)
                assert list(other.glob("*.wav")) == []                # explicit opt-in in another folder

        @patch('MCP_Server.server.get_ableton_connection')
        def test_empty_scratch_tells_where_to_export(self, mock_conn):
            with tempfile.TemporaryDirectory() as tmp:
                scratch = self._tool_setup(mock_conn, tmp)
                msg = analyze_stems(MagicMock())
                assert "No .wav stems found" in msg and "into this folder" in msg and str(scratch) in msg

