"""Audio analysis for exported stems (numpy only; no Live dependency).

Reads WAV stems and measures what mixing decisions depend on: level and
headroom, octave-band balance, narrow resonances, dynamics, and stereo
behaviour (correlation, side/mid, low-end width, mono compatibility).
numpy is imported lazily so the MCP server still starts without it.
"""
import struct
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

OCTAVE_CENTERS = [31.5, 63.0, 125.0, 250.0, 500.0, 1000.0, 2000.0, 4000.0, 8000.0, 16000.0]
ACTIVE_FRAME_FLOOR_DB = -60.0   # frames quieter than this are ignored in spectra
SILENT_DB = -120.0


def _np():
    try:
        import numpy as np
    except ImportError as e:  # pragma: no cover - environment dependent
        raise RuntimeError(
            "Stem analysis needs numpy. Install it in the server's environment "
            "(for example `.venv/bin/pip install numpy`)."
        ) from e
    return np


def _db(power: float) -> float:
    import math
    return SILENT_DB if power <= 1e-12 else 10.0 * math.log10(power)


def _ratio_db(num: float, den: float) -> float:
    """10*log10(num/den), clamped to [-120, +60] so silent or cancelled channels stay finite."""
    import math
    if num <= 1e-12 and den <= 1e-12:
        return SILENT_DB
    r = 10.0 * math.log10(max(num, 1e-12) / max(den, 1e-12))
    return max(SILENT_DB, min(60.0, r))


def read_wav(path: Path) -> Tuple[Any, int]:
    """Read a PCM/float WAV into float32 array shape (frames, channels) and its sample rate."""
    np = _np()
    raw = Path(path).read_bytes()
    if raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        raise ValueError("{0}: not a WAV file".format(Path(path).name))
    pos, fmt, data = 12, None, None
    while pos + 8 <= len(raw):
        cid = raw[pos:pos + 4]
        size = struct.unpack("<I", raw[pos + 4:pos + 8])[0]
        body = raw[pos + 8:pos + 8 + size]
        if cid == b"fmt ":
            tag, ch, sr, _, _, bits = struct.unpack("<HHIIHH", body[:16])
            if tag == 0xFFFE and len(body) >= 26:  # WAVE_FORMAT_EXTENSIBLE
                tag = struct.unpack("<H", body[24:26])[0]
            fmt = (tag, ch, sr, bits)
        elif cid == b"data":
            data = raw[pos + 8:pos + 8 + size] if size != 0xFFFFFFFF else raw[pos + 8:]
        pos += 8 + size + (size & 1)
    if fmt is None or data is None:
        raise ValueError("{0}: missing fmt or data chunk".format(Path(path).name))
    tag, ch, sr, bits = fmt
    if tag == 1:  # integer PCM
        if bits == 16:
            x = np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768.0
        elif bits == 24:
            b = np.frombuffer(data[: len(data) // 3 * 3], dtype=np.uint8).reshape(-1, 3).astype(np.int32)
            v = b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16)
            v = np.where(v & 0x800000, v - 0x1000000, v)
            x = v.astype(np.float32) / 8388608.0
        elif bits == 32:
            x = np.frombuffer(data[: len(data) // 4 * 4], dtype="<i4").astype(np.float32) / 2147483648.0
        elif bits == 8:
            x = (np.frombuffer(data, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
        else:
            raise ValueError("Unsupported PCM bit depth: {0}".format(bits))
    elif tag == 3:  # IEEE float
        dt = "<f4" if bits == 32 else "<f8"
        width = bits // 8
        x = np.frombuffer(data[: len(data) // width * width], dtype=dt).astype(np.float32)
    else:
        raise ValueError("Unsupported WAV format tag: {0}".format(tag))
    frames = len(x) // ch
    return x[: frames * ch].reshape(frames, ch), int(sr)


def welch_power(x, sr: int, nfft: int = 8192):
    """Average one-sided power per FFT bin (sums to mean-square) over active frames only."""
    np = _np()
    hop = nfft // 2
    if len(x) < nfft:
        x = np.pad(x, (0, nfft - len(x)))
    n_frames = 1 + (len(x) - nfft) // hop
    idx = np.arange(nfft)[None, :] + hop * np.arange(n_frames)[:, None]
    frames = x[idx]
    rms_db = 10.0 * np.log10(np.maximum((frames ** 2).mean(axis=1), 1e-12))
    active = rms_db > ACTIVE_FRAME_FLOOR_DB
    if not active.any():
        return np.zeros(nfft // 2 + 1), np.fft.rfftfreq(nfft, 1.0 / sr), active
    w = np.hanning(nfft).astype(np.float32)
    spec = np.fft.rfft(frames[active] * w, axis=1)
    p = (np.abs(spec) ** 2).mean(axis=0) / (nfft * (w ** 2).sum())
    p[1:-1] *= 2.0
    return p, np.fft.rfftfreq(nfft, 1.0 / sr), active


def band_power(p, freqs, lo: float, hi: float) -> float:
    m = (freqs >= lo) & (freqs < hi)
    return float(p[m].sum())


def octave_band_db(p, freqs) -> Dict[str, float]:
    out = {}
    for c in OCTAVE_CENTERS:
        out[str(int(c)) if c >= 100 else str(c)] = _db(band_power(p, freqs, c / 2 ** 0.5, c * 2 ** 0.5))
    return out


def find_resonances(p, freqs, max_peaks: int = 3, prominence_db: float = 8.0) -> List[Dict[str, float]]:
    """Narrow peaks standing out of the local spectral floor (log-frequency grid, 12 pts/octave)."""
    np = _np()
    lo, hi = 60.0, 12000.0
    octaves = np.log2(hi / lo)
    grid = lo * 2 ** (np.arange(0, int(octaves * 12) + 1) / 12.0)
    edges = np.concatenate([[grid[0] / 2 ** (1 / 24)], np.sqrt(grid[:-1] * grid[1:]), [grid[-1] * 2 ** (1 / 24)]])
    levels = np.array([
        _db(float(p[(freqs >= edges[i]) & (freqs < edges[i + 1])].sum())) for i in range(len(grid))
    ])
    if (levels <= SILENT_DB + 1).all():
        return []
    win = 13  # +-1/2 octave
    pad = np.pad(levels, (win // 2, win // 2), mode="edge")
    windows = np.lib.stride_tricks.sliding_window_view(pad, win)
    baseline = np.median(windows, axis=1)
    prom = levels - baseline
    peaks = []
    for i in range(1, len(grid) - 1):
        if prom[i] >= prominence_db and levels[i] >= levels[i - 1] and levels[i] >= levels[i + 1]:
            peaks.append({"freq_hz": round(float(grid[i]), 1), "prominence_db": round(float(prom[i]), 1)})
    peaks.sort(key=lambda d: -d["prominence_db"])
    return peaks[:max_peaks]


def analyze_stem(data, sr: int) -> Dict[str, Any]:
    """Metrics for one stem (frames x channels float array)."""
    np = _np()
    n, ch = data.shape
    left = data[:, 0]
    right = data[:, 1] if ch >= 2 else data[:, 0]
    mid = (left + right) / 2.0
    side = (left - right) / 2.0

    peak = float(np.max(np.abs(data))) if n else 0.0
    ms = float((data[:, : min(ch, 2)] ** 2).mean()) if n else 0.0
    rms_db = _db(ms)
    peak_db = SILENT_DB if peak <= 1e-6 else 20.0 * float(np.log10(peak))
    clipped = int((np.abs(data) >= 0.999).sum())
    dc = float(abs(mid.mean())) if n else 0.0

    p_mid, freqs, _ = welch_power(mid, sr)
    p_side, _, _ = welch_power(side, sr)
    # Tonal balance comes from the average of both channels, so an out-of-phase
    # signal (silent mid) still reads correctly.
    p_l, _, _ = welch_power(left, sr)
    p_r, _, _ = welch_power(right, sr)
    p_lr = (p_l + p_r) / 2.0
    bands = octave_band_db(p_lr, freqs)

    # Dynamics: crest factor over the active portion
    crest = peak_db - rms_db if rms_db > SILENT_DB else 0.0

    # Stereo
    is_mono_file = ch == 1
    if is_mono_file or float(np.std(left)) < 1e-9 or float(np.std(right)) < 1e-9:
        corr = 1.0
    else:
        corr = float(np.corrcoef(left, right)[0, 1])
    mid_ms = float((mid ** 2).mean()) if n else 0.0
    side_ms = float((side ** 2).mean()) if n else 0.0
    side_mid_db = _ratio_db(side_ms, mid_ms)
    low_mid = band_power(p_mid, freqs, 20, 120)
    low_side = band_power(p_side, freqs, 20, 120)
    low_side_mid_db = _ratio_db(low_side, low_mid)
    stereo_ms = (float((left ** 2).mean()) + float((right ** 2).mean())) / 2.0
    mono_loss_db = _db(mid_ms) - _db(stereo_ms) if stereo_ms > 1e-12 else 0.0

    total_power = float(p_lr.sum())
    centroid = float((freqs * p_lr).sum() / total_power) if total_power > 1e-12 else 0.0

    return {
        "duration_s": round(n / float(sr), 2),
        "sample_rate": sr,
        "channels": ch,
        "is_mono_file": is_mono_file,
        "peak_db": round(peak_db, 1),
        "rms_db": round(rms_db, 1),
        "crest_db": round(crest, 1),
        "clipped_samples": clipped,
        "dc_offset": round(dc, 5),
        "silent": rms_db <= SILENT_DB + 1,
        "bands_db": {k: round(v, 1) for k, v in bands.items()},
        "centroid_hz": round(centroid, 0),
        "resonances": find_resonances(p_lr, freqs),
        "stereo": {
            "correlation": round(corr, 3),
            "side_mid_db": round(side_mid_db, 1),
            "low_side_mid_db": round(low_side_mid_db, 1),
            "mono_loss_db": round(mono_loss_db, 1),
        },
    }


def analyze_folder(folder: Path, max_files: int = 64) -> Dict[str, Dict[str, Any]]:
    """Analyze every .wav in a folder; returns {stem name: metrics} (errors recorded per file)."""
    results: Dict[str, Dict[str, Any]] = {}
    files = sorted(Path(folder).glob("*.wav"))[:max_files]
    for f in files:
        try:
            data, sr = read_wav(f)
            results[f.stem] = analyze_stem(data, sr)
        except Exception as e:
            results[f.stem] = {"error": str(e)}
    return results
