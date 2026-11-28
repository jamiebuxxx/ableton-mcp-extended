"""Mix check: turn stem measurements into role-aware, concrete suggestions.

Pure Python (no numpy, no Live). Input is the metrics dict produced by
mixanalysis.analyze_stem for each stem. Studio rules baked in:
- drums sit forward in the mix
- core drum elements (kick, snare) stay mono for body and presence
- bass is mono below ~120 Hz
Anything the user marks as intentional is stored in an intent file and silently
left out of later reports.
"""
import json
import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DRUM_ROLES = {"kick", "snare", "clap", "hat", "tom", "perc", "drums"}
MONO_CORE = {"kick", "snare"}
LOW_ROLES = {"kick", "bass", "drums"}
SUSTAINED = {"bass", "pad", "keys", "vox", "synth", "lead", "guitar", "strings"}
SKIP_RESONANCE = {"hat", "perc", "fx", "drums"}
SKIP_HARSH = {"hat", "perc", "fx", "clap"}

_ROLE_WORDS = [
    ("kick", {"kick", "kck", "bd", "bassdrum"}),
    ("snare", {"snare", "snr", "sd"}),
    ("clap", {"clap", "claps"}),
    ("hat", {"hat", "hats", "hh", "hihat", "cymbal", "ride", "crash"}),
    ("tom", {"tom", "toms"}),
    ("perc", {"perc", "shaker", "rim", "conga", "bongo", "cowbell", "tamb", "percussion"}),
    ("drums", {"drum", "drums", "drm", "drms", "drmgn", "beat", "kit", "break"}),
    ("bass", {"bass", "sub"}),
    ("pad", {"pad", "pads", "drone"}),
    ("lead", {"lead", "solo"}),
    ("keys", {"keys", "piano", "rhodes", "organ", "wurli"}),
    ("vox", {"vox", "vocal", "vocals", "voice"}),
    ("synth", {"synth", "arp", "pluck", "chord", "chords"}),
    ("fx", {"fx", "sfx", "riser", "impact", "noise"}),
    ("guitar", {"gtr", "guitar"}),
    ("strings", {"strings", "string"}),
]

SEVERITY = {"issue": 3, "warn": 2, "info": 1}


def detect_role(name: str, overrides: Optional[Dict[str, str]] = None) -> str:
    if overrides and name in overrides:
        return overrides[name]
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name or "")
    tokens = {t for t in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if t}
    for role, words in _ROLE_WORDS:
        if tokens & words:
            return role
    return "other"


# --- scratch folder for exported stems ----------------------------------------

def scratch_stems_dir(set_path: Optional[str], fallback_root: Optional[Path] = None) -> Path:
    """Folder where exported stems are put for analysis; emptied after each check."""
    if set_path:
        return Path(set_path).parent / "mixcheck" / "stems"
    root = Path(fallback_root) if fallback_root else Path("~/Music/Ableton/mcp_snapshots").expanduser()
    return root / "_unsaved_mixcheck" / "stems"


def is_scratch_dir(folder: Path, set_path: Optional[str], fallback_root: Optional[Path] = None) -> bool:
    try:
        return Path(folder).expanduser().resolve() == scratch_stems_dir(set_path, fallback_root).resolve()
    except OSError:
        return False


def is_safe_cleanup_folder(folder: Path) -> bool:
    """Never clean a filesystem root, the home folder or a top-level folder."""
    folder = Path(folder).expanduser().resolve()
    return folder != Path.home().resolve() and len(folder.parts) >= 4


def stems_to_cleanup(folder: Path, stems: Dict[str, Dict[str, Any]]) -> List[Path]:
    """Top-level .wav files that were analyzed successfully (never symlinks, never failures)."""
    folder = Path(folder)
    out = []
    for name, metrics in stems.items():
        if "error" in metrics:
            continue
        f = folder / (name + ".wav")
        if f.is_file() and not f.is_symlink():
            out.append(f)
    return out


# --- intent (things the user has said are deliberate) -------------------------

def intent_path_for(set_path: Optional[str], fallback_root: Optional[Path] = None) -> Path:
    if set_path:
        return Path(set_path).parent / "mixcheck" / "intent.json"
    root = Path(fallback_root) if fallback_root else Path("~/Music/Ableton/mcp_snapshots").expanduser()
    return root / "_unsaved_mixcheck" / "intent.json"


def load_intent(path: Path) -> Dict[str, Any]:
    try:
        with open(path) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        data = {}
    data.setdefault("accepted", [])
    data.setdefault("roles", {})
    return data


def save_intent(path: Path, data: Dict[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    with open(tmp, "w") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    tmp.replace(path)


def accept_flag(data: Dict[str, Any], track: str, flag: str = "*") -> bool:
    entry = {"track": track, "flag": flag}
    if entry in data["accepted"]:
        return False
    data["accepted"].append(entry)
    return True


def is_accepted(data: Dict[str, Any], track: str, flag: str) -> bool:
    for e in data.get("accepted", []):
        if e["track"] in (track, "*") and e["flag"] in (flag, "*"):
            return True
    return False


# --- rules --------------------------------------------------------------------

def _f(track: str, flag: str, severity: str, text: str) -> Dict[str, str]:
    return {"track": track, "flag": flag, "severity": severity, "text": text}


def _band(m: Dict[str, Any], key: str) -> float:
    return m["bands_db"].get(key, -120.0)


def _total_db(m: Dict[str, Any]) -> float:
    return 10.0 * math.log10(sum(10 ** (v / 10.0) for v in m["bands_db"].values()) + 1e-12)


def _mean(*vals: float) -> float:
    return sum(vals) / len(vals)


QUIET_TARGET_PEAK_DB = -12.0


def _very_quiet_text(peak: float) -> str:
    gain = round(QUIET_TARGET_PEAK_DB - peak)
    text = ("Very quiet (peak {0} dBFS). Raise clip gain so peaks land around {1:g} dBFS (about +{2} dB), "
            "so compressors and saturators work in their sweet spot.".format(peak, QUIET_TARGET_PEAK_DB, gain))
    if gain > 24:
        text += (" That is a big jump: hardware captures here often sit 20-40 dB low, so check the "
                 "interface/capture gain (or normalize the clip) rather than stacking Utility gain.")
    return text


def stem_findings(name: str, m: Dict[str, Any], role: str) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    if m.get("silent"):
        return out
    peak, rms, crest = m["peak_db"], m["rms_db"], m["crest_db"]
    st = m["stereo"]
    total = _total_db(m)

    # --- gain staging
    if m["clipped_samples"] > 0:
        out.append(_f(name, "clipping", "issue",
                      "Clipped {0} samples (peak {1} dBFS). Pull the source/track gain down about {2} dB; if it clips "
                      "after a plugin, turn that plugin's output down instead of the fader.".format(
                          m["clipped_samples"], peak, max(1, round(peak + 6)))))
    elif peak > -1.0:
        out.append(_f(name, "peak_hot", "warn",
                      "Peaks at {0} dBFS, almost no headroom. Trim about {1} dB; stems for Mixbus sit comfortably "
                      "with peaks around -6 to -3 dBFS.".format(peak, max(1, round(peak + 6)))))
    elif peak < -30:
        out.append(_f(name, "very_quiet", "info", _very_quiet_text(peak)))
    if m["dc_offset"] > 0.005:
        out.append(_f(name, "dc_offset", "warn",
                      "DC offset {0}. Add a 20-30 Hz high-pass (EQ Eight, band 1 at 24 dB/oct) before processing.".format(
                          m["dc_offset"])))

    # --- low end
    if role not in LOW_ROLES:
        if _band(m, "31.5") - total > -25:
            out.append(_f(name, "sub_rumble", "warn",
                          "Sub rumble under 45 Hz is taking headroom. High-pass at about 35-40 Hz (12-24 dB/oct)."))
        elif role in SUSTAINED | {"hat", "perc", "fx", "clap", "tom"} and _band(m, "63.0") - total > -12:
            out.append(_f(name, "low_cut_needed", "warn",
                          "Low end under 90 Hz that the kick and bass should own. High-pass at 90-120 Hz "
                          "(80 Hz for a fuller {0}).".format(role)))

    # --- tonal balance
    if role not in {"bass", "kick", "hat", "perc", "fx"}:
        mud = _mean(_band(m, "250"), _band(m, "500")) - _mean(_band(m, "1000"), _band(m, "2000"))
        if mud > 8:
            out.append(_f(name, "mud", "warn",
                          "Low-mid build-up: 250-500 Hz sits {0} dB above 1-2 kHz. Cut 2-3 dB around 300 Hz, "
                          "Q about 1.2 (a dynamic band if it only builds on some notes).".format(round(mud))))
    if role not in SKIP_HARSH:
        harsh = _mean(_band(m, "2000"), _band(m, "4000")) - _mean(_band(m, "500"), _band(m, "1000"))
        limit = 6 if role == "snare" else 3
        if harsh > limit:
            extra = " A de-esser around 5-7 kHz helps if it is sibilance." if role == "vox" else ""
            out.append(_f(name, "harsh", "warn",
                          "2-5 kHz is {0} dB above 500 Hz-1 kHz, which reads as harsh. Cut about 2 dB near 3.5 kHz, "
                          "Q about 1.5, or tame it with a dynamic/multiband band.{1}".format(round(harsh), extra)))
    dull_limit = {"hat": -25, "perc": -28, "snare": -35, "clap": -35, "lead": -35, "vox": -35, "synth": -38}.get(role)
    if dull_limit is not None and _band(m, "8000") - total < dull_limit:
        out.append(_f(name, "dull", "info",
                      "Little air above 6 kHz for a {0}. A +2 to +3 dB high shelf around 8-10 kHz would "
                      "help it cut through.".format(role)))
    if role not in SKIP_RESONANCE:
        for r in [r for r in m.get("resonances", []) if r["prominence_db"] >= 10][:2]:
            cut = min(6, max(2, round(r["prominence_db"] - 4)))
            out.append(_f(name, "resonance", "info",
                          "Narrow resonance near {0:.0f} Hz ({1} dB above its surroundings). Cut about {2} dB with "
                          "Q around 8, or sweep to confirm it before cutting.".format(
                              r["freq_hz"], r["prominence_db"], cut)))

    # --- dynamics
    if role in SUSTAINED and crest > 20:
        out.append(_f(name, "over_dynamic", "info",
                      "Wide dynamics (crest {0} dB). Compress about 3:1, attack 20-30 ms, auto release, "
                      "aiming for 2-4 dB of gain reduction to keep it steady.".format(crest)))
    if role in {"kick", "snare", "drums"} and crest < 5.5:
        out.append(_f(name, "over_compressed", "warn",
                      "Very flat (crest {0} dB), so the transients look squashed. Ease off the compressor or "
                      "limiter; a slower attack (20+ ms) lets the hit through.".format(crest)))

    # --- stereo
    if not m["is_mono_file"]:
        if role in MONO_CORE and (st["correlation"] < 0.9 or st["side_mid_db"] > -20):
            out.append(_f(name, "not_mono", "warn",
                          "Core {0} should be mono for body and presence, but this is wide (correlation {1}, side "
                          "{2} dB vs mid). Set Utility Width to 0% (or Mono) on the track and add space with a "
                          "separate room/reverb return.".format(role, st["correlation"], st["side_mid_db"])))
        if role == "bass" and st["low_side_mid_db"] > -20:
            out.append(_f(name, "bass_wide_low", "warn",
                          "Stereo content under 120 Hz (side only {0} dB below mid). Make it mono below about "
                          "120 Hz: Utility Bass Mono at 120 Hz or a multiband stereo width.".format(
                              abs(st["low_side_mid_db"]))))
        if st["correlation"] < 0:
            out.append(_f(name, "phase_issue", "issue",
                          "Out-of-phase content (correlation {0}); the mono sum loses {1} dB. Check polarity and any "
                          "widener/chorus, and test with Utility set to Mono.".format(
                              st["correlation"], abs(st["mono_loss_db"]))))
        elif st["mono_loss_db"] < -3:
            out.append(_f(name, "mono_compat", "warn",
                          "Loses {0} dB when summed to mono. Narrow it a little or check phase between left and "
                          "right.".format(abs(st["mono_loss_db"]))))
        if role in {"pad", "keys", "synth", "lead", "vox", "guitar", "strings", "other"} and st["low_side_mid_db"] > -12 \
                and _band(m, "63.0") - total > -20:
            out.append(_f(name, "wide_lows", "info",
                          "Stereo spread reaches the lows. Keep everything under 120 Hz centered (Utility Bass Mono, "
                          "or high-pass the sides)."))
    return out


def mix_findings(stems: Dict[str, Dict[str, Any]], roles: Dict[str, str]) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    live = {n: m for n, m in stems.items() if "error" not in m and not m.get("silent")}
    if not live:
        return out

    def power(m):
        return 10 ** (m["rms_db"] / 10.0)

    drums = [n for n in live if roles[n] in DRUM_ROLES]
    others = [n for n in live if roles[n] not in DRUM_ROLES]
    if drums and others:
        dp = 10 * math.log10(sum(power(live[n]) for n in drums))
        op = 10 * math.log10(sum(power(live[n]) for n in others))
        diff = dp - op
        if diff < -3:
            out.append(_f("MIX", "drums_back", "warn",
                          "Drums sit {0} dB behind everything else, and they should be forward. Bring the drum faders up "
                          "about {1} dB (or pull the rest down), and check the kick and snare lead the level hierarchy.".format(
                              round(-diff, 1), min(6, max(1, round(-diff))))))

    out.extend(_hierarchy_findings(live, roles))

    kicks = [n for n in live if roles[n] == "kick"]
    basses = [n for n in live if roles[n] == "bass"]
    for k in kicks:
        for b in basses:
            mk, mb = live[k], live[b]
            if abs(_band(mk, "63.0") - _band(mb, "63.0")) < 6 and abs(_band(mk, "125") - _band(mb, "125")) < 8:
                out.append(_f("MIX", "kick_bass_clash", "warn",
                              "{0} and {1} compete at 45-180 Hz. Carve 2-3 dB from the bass where the kick peaks, or "
                              "sidechain the bass to the kick (2-4 dB, fast attack, ~120 ms release), and give the "
                              "sub below 60 Hz to one of them.".format(k, b)))

    for key, label in (("125", "90-180 Hz"), ("250", "180-350 Hz"), ("500", "350-700 Hz"),
                       ("1000", "700-1.4 kHz"), ("2000", "1.4-2.8 kHz"), ("4000", "2.8-5.6 kHz")):
        levels = {n: _band(m, key) for n, m in live.items() if _band(m, key) > -50}
        if len(levels) < 4:
            continue
        top = max(levels.values())
        crowd = [n for n, v in levels.items() if v >= top - 6]
        if len(crowd) >= 4:
            out.append(_f("MIX", "band_crowded", "info",
                          "{0} stems pile up in {1}: {2}. Give each a pocket with high/low-passes and a "
                          "complementary cut on the less important ones.".format(len(crowd), label, ", ".join(sorted(crowd)))))
    return out


FOREGROUND_ROLES = {"lead", "vox", "synth", "keys"}
ANCHOR_ROLES = {"bass", "kick", "snare", "drums"}
# Roles that are often meant to sit low (hats, shakers, risers), so the generic check skips them.
HIERARCHY_SKIP = {"hat", "perc", "fx"}
FOREGROUND_GAP_DB = 12.0
GENERIC_GAP_DB = 18.0


def _hierarchy_findings(live: Dict[str, Dict[str, Any]], roles: Dict[str, str]) -> List[Dict[str, str]]:
    """Relative level checks that work even when track names say nothing about the role."""
    out: List[Dict[str, str]] = []
    anchors = [n for n in live if roles[n] in ANCHOR_ROLES]
    flagged = set()
    if anchors:
        ref = max(anchors, key=lambda n: live[n]["rms_db"])
        for n in sorted(live):
            if roles[n] not in FOREGROUND_ROLES:
                continue
            gap = live[ref]["rms_db"] - live[n]["rms_db"]
            if gap >= FOREGROUND_GAP_DB:
                flagged.add(n)
                out.append(_f(n, "level_hierarchy", "warn",
                              "Sits {0} dB (rms) under {1}. A {2} usually lands within about 3-8 dB of the "
                              "bass and drums; try the fader up about {3} dB and re-check.".format(
                                  round(gap, 1), ref, roles[n], min(12, max(2, round(gap - 6))))))
    if len(live) >= 3:
        for n in sorted(live):
            if n in flagged or roles[n] in HIERARCHY_SKIP:
                continue
            others = sorted(live[o]["rms_db"] for o in live if o != n)
            mid = len(others) // 2
            median = others[mid] if len(others) % 2 else (others[mid - 1] + others[mid]) / 2.0
            gap = median - live[n]["rms_db"]
            if gap >= GENERIC_GAP_DB:
                out.append(_f(n, "level_hierarchy", "info",
                              "Sits {0} dB (rms) under the typical track here, so it may be buried. If it should "
                              "be heard, bring the fader up; if it is a background texture, mark it intentional "
                              "with mixcheck_accept.".format(round(gap, 1))))
    return out


def build_report(stems: Dict[str, Dict[str, Any]], roles_override: Optional[Dict[str, str]],
                 intent: Dict[str, Any], show_accepted: bool = False,
                 levels: str = "post") -> Tuple[List[Dict[str, str]], int, Dict[str, str]]:
    """levels="post" (default) runs every rule; "pre" is a gain-staging pass on pre-fader levels and
    skips the mix-wide balance rules, since pre-fader balance says nothing about the mix."""
    roles = {n: detect_role(n, roles_override) for n in stems}
    findings: List[Dict[str, str]] = []
    for n, m in stems.items():
        if "error" in m:
            findings.append(_f(n, "unreadable", "warn", "Could not analyze: {0}".format(m["error"])))
        else:
            findings.extend(stem_findings(n, m, roles[n]))
    if levels != "pre":
        findings.extend(mix_findings(stems, roles))
    hidden = 0
    if not show_accepted:
        kept = []
        for f in findings:
            if is_accepted(intent, f["track"], f["flag"]):
                hidden += 1
            else:
                kept.append(f)
        findings = kept
    findings.sort(key=lambda f: (-SEVERITY[f["severity"]], f["track"] == "MIX", f["track"], f["flag"]))
    return findings, hidden, roles


def format_report(stems: Dict[str, Dict[str, Any]], findings: List[Dict[str, str]], hidden: int,
                  roles: Dict[str, str]) -> str:
    lines = ["Mix check: {0} stem(s)".format(len(stems)), ""]
    for n in sorted(stems):
        m = stems[n]
        if "error" in m:
            lines.append("  {0} [{1}]: unreadable".format(n, roles[n]))
        elif m.get("silent"):
            lines.append("  {0} [{1}]: silent".format(n, roles[n]))
        else:
            st = m["stereo"]
            width = "mono file" if m["is_mono_file"] else "corr {0}".format(st["correlation"])
            lines.append("  {0} [{1}]: peak {2}, rms {3}, crest {4}, {5}".format(
                n, roles[n], m["peak_db"], m["rms_db"], m["crest_db"], width))
    lines.append("")
    if not findings:
        lines.append("Nothing to flag.")
    else:
        tag = {"issue": "FIX", "warn": "CHECK", "info": "TIP"}
        for f in findings:
            lines.append("[{0}] {1}: {2}".format(tag[f["severity"]], f["track"], f["text"]))
    if hidden:
        lines.append("")
        lines.append("({0} flag(s) hidden because you marked them intentional.)".format(hidden))
    return "\n".join(lines)


# --- live analysis ------------------------------------------------------------

# Band keys used by the stem analysis (mixanalysis.octave_band_db), in analyzer band order.
LIVE_BAND_KEYS = ["31.5", "63.0", "125", "250", "500", "1000", "2000", "4000", "8000", "16000"]
SILENT_DB = -100.0


def live_metrics(summary: Dict[str, Any]) -> Dict[str, Any]:
    """Convert one analyzer_link.summarize() entry into the metrics dict the stem rules expect.

    The live device reports octave bands of the mid signal, mid/side level and L/R peak, so a
    few stem measurements are approximated or unavailable:
      - rms is derived from mid and side power (rms of L/R = sqrt(M^2 + S^2)),
      - clipping is inferred from a peak at or above -0.1 dBFS,
      - dc offset, narrow resonances and the under-120 Hz stereo measurement are not available
        (the rules that need them simply do not fire).
    """
    mid, side = float(summary["mid_db"]), float(summary["side_db"])
    power = 10 ** (mid / 10.0) + 10 ** (side / 10.0)
    rms_db = 10.0 * math.log10(power) if power > 0 else -120.0
    peak_db = float(summary["peak_db"])
    silent = max(mid, side) <= SILENT_DB
    mono_loss = (mid - rms_db) if not silent else 0.0
    corr = summary.get("correlation")
    return {
        "live": True,
        "is_mono_file": False,
        "peak_db": round(peak_db, 1),
        "rms_db": round(rms_db, 1),
        "crest_db": round(peak_db - rms_db, 1) if not silent else 0.0,
        "clipped_samples": 1 if peak_db >= -0.1 else 0,
        "dc_offset": 0.0,
        "silent": silent,
        "bands_db": {k: round(float(v), 1) for k, v in zip(LIVE_BAND_KEYS, summary["bands_db"])},
        "resonances": [],
        "stereo": {
            "correlation": round(float(corr), 3) if corr is not None else 1.0,
            "side_mid_db": round(float(summary["side_minus_mid_db"]), 1),
            "low_side_mid_db": -120.0,  # not measured live
            "mono_loss_db": round(mono_loss, 1),
        },
    }


UNITY_FADER = 0.85
_DB_RE = re.compile(r"(-?inf|[-+]?\d+(?:\.\d+)?)\s*dB", re.I)


def fader_db(value: Optional[float], display: Optional[str] = None) -> Tuple[float, bool]:
    """Fader gain in dB from Live's display text ("-3.2 dB", "-inf dB"); (dB, exact).

    Without display text, approximate from the normalized value (0.85 = 0 dB, 1.0 = +6 dB,
    roughly 40 dB per unit down to about -18 dB, steeper below) and report exact=False.
    """
    if display:
        match = _DB_RE.search(str(display))
        if match:
            token = match.group(1).lower()
            return (float("-inf") if token.endswith("inf") else float(token)), True
    if value is None:
        return 0.0, False
    v = float(value)
    if v <= 0.0:
        return float("-inf"), False
    if v >= 0.4:
        return round(40.0 * (v - UNITY_FADER), 1), False
    return round(-18.0 + 20.0 * math.log10(v / 0.4) * 2.0, 1), False


def apply_fader(m: Dict[str, Any], gain_db: float) -> Dict[str, Any]:
    """Shift a live metrics dict by the fader gain so the rules see post-fader levels.

    Crest, correlation and band shape do not change. A fader at -inf makes the track silent.
    """
    out = dict(m)
    out["pre_fader_peak_db"] = m["peak_db"]
    out["fader_db"] = gain_db
    if m.get("silent"):
        return out
    if gain_db == float("-inf"):
        out["silent"] = True
        return out
    out["peak_db"] = round(m["peak_db"] + gain_db, 1)
    out["rms_db"] = round(m["rms_db"] + gain_db, 1)
    out["bands_db"] = {k: round(v + gain_db, 1) for k, v in m["bands_db"].items()}
    if m.get("live"):
        out["clipped_samples"] = 1 if out["peak_db"] >= -0.1 else 0
    return out


def format_live_report(stems: Dict[str, Dict[str, Any]], findings: List[Dict[str, str]], hidden: int,
                       roles: Dict[str, str], seconds: float, levels: str = "post") -> str:
    text = format_report(stems, findings, hidden, roles)
    text = text.replace("Mix check: {0} stem(s)".format(len(stems)),
                        "Live mix check: {0} track(s), {1:g}s of playback".format(len(stems), seconds), 1)
    text += "\n\n" + LIVE_LIMITS_NOTE + " " + levels_note(levels)
    return text


LIVE_LIMITS_NOTE = ("Live mode does not measure: narrow resonances, DC offset, or stereo content under 120 Hz "
                    "(bass_wide_low / wide_lows). Use analyze_stems on exported stems for those.")


def levels_note(levels: str) -> str:
    if levels == "pre":
        return ("Levels: PRE-fader (gain-staging pass). These are the levels after each track's devices, "
                "before its fader, so they show clip/chain headroom; mix-balance rules are skipped. "
                "Run again with levels=\"post\" for the mix.")
    return ("Levels: post-fader. The analyzer reads after each track's devices and the fader gain is "
            "added, so this matches what you hear and what goes to the stems. Use levels=\"pre\" for a "
            "gain-staging pass.")
