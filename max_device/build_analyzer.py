"""Generate the "MCP Mix Analyzer" Max for Live audio effect.

The device passes audio through untouched and, every 100 ms, sends one UDP packet to
127.0.0.1:9879 (Max's udpsend wraps it as OSC) with the address "/mcp_mix" and these values:

    track_id, band_31 .. band_16k (10 octave bands of the mid signal, dBFS RMS),
    mid_db, side_db, peak_l_db, peak_r_db

`track_id` comes from a "Track ID" parameter, which Claude sets through AbletonMCP so the
receiver can tell devices apart. Correlation is derived from mid/side: (M^2-S^2)/(M^2+S^2).

Usage:  python3 max_device/build_analyzer.py [output_dir]
"""
import copy
import json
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
INTERVAL_MS = 100
AVERAGE_SAMPLES = 4410  # about 100 ms at 44.1 kHz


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


def build_patcher(template_top: dict) -> dict:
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

    # 10 octave bands of the mid signal
    bank = p.newobj("fffb~ %d @basefreq %s @ratio 2 @q 1.4" % (BAND_COUNT, BASE_FREQ),
                    2, BAND_COUNT, [sig] * BAND_COUNT, 200, 150, 260)
    p.connect(mid, 0, bank, 0)

    # one measurement chain per value: average~ rms -> snapshot~ -> atodb -> pack
    pack_args = "0 " + " ".join(["0."] * (BAND_COUNT + 4))
    pack_inlets = BAND_COUNT + 5
    trigger = p.newobj("t b b", 1, 2, ["bang", "bang"], 700, 200, 50)
    metro = p.newobj("metro %d @active 1" % INTERVAL_MS, 2, 1, ["bang"], 700, 160, 130)
    p.connect(metro, 0, trigger, 0)
    pack = p.newobj("pack " + pack_args, pack_inlets, 1, [""], 30, 360, 640)

    snapshots: List[Tuple[str, int]] = []
    sources: List[Tuple[str, int]] = [(bank, i) for i in range(BAND_COUNT)] + [(mid, 0), (side, 0)]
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


def build(user_library: str) -> bytes:
    top = load_template_top(user_library)
    patcher = {"patcher": build_patcher(top)}
    text = json.dumps(patcher, indent="\t")
    return amxd.build_amxd(text, DEVICE_NAME + ".amxd", "audio_effect")


if __name__ == "__main__":
    library = os.path.expanduser("~/Music/Ableton/User Library")
    if not os.path.isdir(library):
        library = os.path.expanduser("~/mnt/User Library")
    out_dir = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "dist")
    os.makedirs(out_dir, exist_ok=True)
    target = os.path.join(out_dir, DEVICE_NAME + ".amxd")
    with open(target, "wb") as handle:
        handle.write(build(library))
    print("wrote", target)
