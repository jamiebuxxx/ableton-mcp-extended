"""Generate the "MCP Mix Analyzer" Max for Live audio effect.

The device passes audio through untouched and, every 100 ms, sends one UDP packet to
127.0.0.1:9879 (Max's udpsend wraps it as OSC) with the address "/mcp_mix" and these values:

    track_id, band_31 .. band_16k (10 octave bands of the mid signal, dBFS RMS),
    mid_db, side_db, peak_l_db, peak_r_db, built_for_hz, live_hz

`track_id` comes from a "Track ID" parameter, which Claude sets through AbletonMCP so the
receiver can tell devices apart. Correlation is derived from mid/side: (M^2-S^2)/(M^2+S^2).

Usage:  python3 max_device/build_analyzer.py [output_dir]
"""
import copy
import json
import math
import os
import sys
from typing import Dict, List, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import amxd  # noqa: E402

DEVICE_NAME = "MCP Mix Analyzer"
PORT = 9879
ADDRESS = "/mcp_mix"
BAND_COUNT = 10
BASE_FREQ = 31.25  # 31.25 Hz * 2^9 = 16 kHz
BAND_Q = 1.4
SAMPLE_RATE = float(os.environ.get('MCP_ANALYZER_SR', 48000))  # coefficients are baked for this rate
INTERVAL_MS = 100
AVERAGE_SAMPLES = 4410  # about 100 ms at 44.1 kHz


def bandpass_coefficients(freq: float, q: float, sample_rate: float) -> Tuple[float, float, float, float, float]:
    """RBJ constant-0-dB-peak bandpass as Max biquad~ arguments (a0 a1 a2 b1 b2).

    biquad~ computes y[n] = a0*x[n] + a1*x[n-1] + a2*x[n-2] - b1*y[n-1] - b2*y[n-2].
    """
    w0 = 2 * math.pi * freq / sample_rate
    alpha = math.sin(w0) / (2 * q)
    norm = 1 + alpha
    return (alpha / norm, 0.0, -alpha / norm, -2 * math.cos(w0) / norm, (1 - alpha) / norm)


class Patch:
    def __init__(self) -> None:
        self.boxes: List[dict] = []
        self.lines: List[dict] = []
        self._n = 0

    def add(self, maxclass: str, text: str, inlets: int, outlets: int, outlettype: List[str],
            x: float, y: float, w: float = 60.0, h: float = 22.0, **extra) -> str:
        self._n += 1
        box_id = "obj-%d" % self._n
        box = {
            "id": box_id, "maxclass": maxclass, "numinlets": inlets, "numoutlets": outlets,
            "outlettype": outlettype, "patching_rect": [x, y, w, h],
        }
        if text:
            box["text"] = text
        box.update(extra)
        self.boxes.append({"box": box})
        return box_id

    def newobj(self, text: str, inlets: int, outlets: int, outlettype: List[str],
               x: float, y: float, w: float = 60.0) -> str:
        return self.add("newobj", text, inlets, outlets, outlettype, x, y, w)

    def connect(self, src: str, src_out: int, dst: str, dst_in: int = 0) -> None:
        self.lines.append({"patchline": {"source": [src, src_out], "destination": [dst, dst_in]}})


def build_patcher(template_top: dict, sample_rate: float = SAMPLE_RATE) -> dict:
    p = Patch()
    sig = "signal"

    plugin = p.newobj("plugin~", 1, 2, [sig, sig], 30, 20)
    plugout = p.newobj("plugout~", 2, 0, [], 30, 420)
    p.connect(plugin, 0, plugout, 0)
    p.connect(plugin, 1, plugout, 1)

    # mid = (L+R)/2, side = (L-R)/2
    add = p.newobj("+~", 2, 1, [sig], 200, 60, 30)
    sub = p.newobj("-~", 2, 1, [sig], 520, 60, 30)
    mid = p.newobj("*~ 0.5", 2, 1, [sig], 200, 100, 50)
    side = p.newobj("*~ 0.5", 2, 1, [sig], 520, 100, 50)
    p.connect(plugin, 0, add, 0)
    p.connect(plugin, 1, add, 1)
    p.connect(plugin, 0, sub, 0)
    p.connect(plugin, 1, sub, 1)
    p.connect(add, 0, mid, 0)
    p.connect(sub, 0, side, 0)

    # 10 octave bands of the mid signal: one biquad~ bandpass per band, with RBJ coefficients
    # computed here for SAMPLE_RATE (0 dB gain at the centre, 6 dB/oct skirts both sides).
    # fffb~ only produced four bands and reson~ leaked about -9 dB in its stopband, so neither is used.
    band_filters = []
    for i in range(BAND_COUNT):
        freq = BASE_FREQ * 2 ** i
        coeffs = " ".join("%.9g" % c for c in bandpass_coefficients(freq, BAND_Q, sample_rate))
        filt = p.newobj("biquad~ " + coeffs, 2, 1, [sig], 200 + i * 150, 150, 140)
        p.connect(mid, 0, filt, 0)
        band_filters.append(filt)

    # one measurement chain per value: average~ rms -> snapshot~ -> atodb -> pack
    pack_args = "0 " + " ".join(["0."] * (BAND_COUNT + 4)) + " %d 0" % int(sample_rate)
    pack_inlets = BAND_COUNT + 7
    trigger = p.newobj("t b b", 1, 2, ["bang", "bang"], 700, 200, 50)
    metro = p.newobj("metro %d @active 1" % INTERVAL_MS, 2, 1, ["bang"], 700, 160, 130)
    p.connect(metro, 0, trigger, 0)
    pack = p.newobj("pack " + pack_args, pack_inlets, 1, [""], 30, 360, 640)

    snapshots: List[Tuple[str, int]] = []
    sources: List[Tuple[str, int]] = [(f, 0) for f in band_filters] + [(mid, 0), (side, 0)]
    for i, (src, outlet) in enumerate(sources):
        x = 30 + i * 52
        avg = p.newobj("average~ %d rms" % AVERAGE_SAMPLES, 2, 1, [sig], x, 220, 52)
        snap = p.newobj("snapshot~", 3, 1, ["float"], x, 260, 52)
        db = p.newobj("atodb", 1, 1, [""], x, 300, 52)
        p.connect(src, outlet, avg, 0)
        p.connect(avg, 0, snap, 0)
        p.connect(snap, 0, db, 0)
        p.connect(db, 0, pack, 1 + i)  # pack inlet 0 is the track id
        snapshots.append((snap, 0))

    for j, ch in enumerate((0, 1)):  # peak L / peak R
        x = 30 + (len(sources) + j) * 52
        peak = p.newobj("peakamp~ %d" % INTERVAL_MS, 2, 1, ["float"], x, 260, 52)
        db = p.newobj("atodb", 1, 1, [""], x, 300, 52)
        p.connect(plugin, ch, peak, 0)
        p.connect(peak, 0, db, 0)
        p.connect(db, 0, pack, 1 + len(sources) + j)

    # fire the snapshots first (t's right outlet), then output the packet (left outlet)
    for snap, _ in snapshots:
        p.connect(trigger, 1, snap, 0)
    p.connect(trigger, 0, pack, 0)

    # live sample rate -> last pack inlet (cold); lets the receiver spot a build/session mismatch
    loadbang = p.newobj("loadbang", 1, 1, ["bang"], 900, 20, 60)
    dsp = p.newobj("dspstate~", 1, 4, ["int", "float", "int", "int"], 900, 60, 70)
    p.connect(loadbang, 0, dsp, 0)
    p.connect(dsp, 1, pack, pack_inlets - 1)

    prepend = p.newobj("prepend " + ADDRESS, 1, 1, [""], 30, 400, 130)
    udp = p.newobj("udpsend 127.0.0.1 %d" % PORT, 1, 0, [], 30, 440, 170)
    p.connect(pack, 0, prepend, 0)
    p.connect(prepend, 0, udp, 0)

    # Track ID parameter (set from Claude through AbletonMCP); drives pack's left inlet
    numbox_id = "obj-%d" % (p._n + 1)
    p.add(
        "live.numbox", "", 1, 2, ["", "float"], 700, 260, 44.0, 15.0,
        parameter_enable=1, parameter_mappable=0, presentation=1,
        presentation_rect=[8.0, 8.0, 60.0, 15.0],
        saved_attribute_attributes={"valueof": {
            "parameter_initial": [0], "parameter_initial_enable": 1,
            "parameter_linknames": 1, "parameter_longname": "Track ID",
            "parameter_mmax": 127, "parameter_mmin": 0, "parameter_modmode": 3,
            "parameter_shortname": "Track ID", "parameter_type": 1, "parameter_unitstyle": 0,
        }},
        varname="Track ID",
    )
    p.connect(numbox_id, 0, pack, 0)

    patcher = {k: copy.deepcopy(v) for k, v in template_top.items()
               if k not in ("boxes", "lines", "dependency_cache", "project", "parameters",
                            "openrect", "rect", "devicewidth")}
    patcher["rect"] = [100.0, 100.0, 900.0, 520.0]
    patcher["openrect"] = [0.0, 0.0, 80.0, 40.0]
    patcher["devicewidth"] = 80.0
    patcher["openinpresentation"] = 1
    patcher["boxes"] = p.boxes
    patcher["lines"] = p.lines
    patcher["parameters"] = {
        numbox_id: ["Track ID", "Track ID", 0],
        "parameterbanks": {"0": {"index": 0, "name": "", "parameters": ["-"] * 8}},
        "inherited_shortname": 1,
    }
    patcher["dependency_cache"] = []
    return patcher


def load_template_top(user_library: str) -> dict:
    """Reuse the top-level patcher settings of a real audio effect so Live accepts ours."""
    path = os.path.join(user_library, "Devices", "M4L", "Remove Silence.amxd")
    with open(path, "rb") as handle:
        info = amxd.parse_amxd(handle.read())
    return json.loads(info["json"])["patcher"]


VARIANTS = {48000: DEVICE_NAME, 44100: DEVICE_NAME + " 44k"}


def build(user_library: str, sample_rate: float = SAMPLE_RATE) -> bytes:
    top = load_template_top(user_library)
    patcher = {"patcher": build_patcher(top, sample_rate)}
    text = json.dumps(patcher, indent="\t")
    name = VARIANTS.get(int(sample_rate), "%s %dk" % (DEVICE_NAME, int(sample_rate) // 1000))
    return amxd.build_amxd(text, name + ".amxd", "audio_effect")


if __name__ == "__main__":
    library = os.path.expanduser("~/Music/Ableton/User Library")
    if not os.path.isdir(library):
        library = os.path.expanduser("~/mnt/User Library")
    out_dir = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "dist")
    os.makedirs(out_dir, exist_ok=True)
    for rate, name in VARIANTS.items():
        target = os.path.join(out_dir, name + ".amxd")
        with open(target, "wb") as handle:
            handle.write(build(library, rate))
        print("wrote", target)
