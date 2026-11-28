"""Whole-song mix check: aggregate per-slice live analysis into one report.

Pure Python (no numpy, no Live). The analyze_song job (see SongJob below) plays the
arrangement, listens to the "MCP Mix Analyzer" devices in slices and records, per slice,
each track's pre- and post-fader metrics (mixcheck.live_metrics / apply_fader). This module
turns those slices into:
  - per-track aggregates over the slices where the track is actually playing
    (median/spread of band levels, median rms and crest, max peak, first/last active bar),
  - findings with consistency ("flagged in 7 of 8 slices, bars 1-150"),
  - the drums-vs-rest balance per slice, with the sections that depart from the song's norm.
"""
import math
import statistics
from typing import Any, Dict, List, Optional, Tuple


def _import_mixcheck():
    """Return the mixcheck module under either launch style (see server._import_plugin_aliases)."""
    try:
        import mixcheck
    except ImportError:
        from MCP_Server import mixcheck
    return mixcheck


# A slice counts as "active" for a track when its pre-fader rms is above this. The analyzer
# floor is -120 dB; hardware inputs and noisy chains idle well above it, so -100 is too low.
ACTIVE_RMS_DB = -70.0
# Findings seen in fewer slices than this (count and share) are listed as occasional.
OCCASIONAL_MAX_COUNT = 1
OCCASIONAL_MAX_SHARE = 0.25
BALANCE_CALLOUT_DB = 3.0
BAND_SPREAD_NOTE_DB = 6.0


# --- bars and beats -----------------------------------------------------------

def beats_per_bar(num: int = 4, denom: int = 4) -> float:
    return num * (4.0 / denom)


def bar_to_beat(bar: float, num: int = 4, denom: int = 4) -> float:
    return (bar - 1) * beats_per_bar(num, denom)


def beat_to_bar(beat: float, num: int = 4, denom: int = 4) -> int:
    """1-based bar that contains `beat`."""
    return int(math.floor(beat / beats_per_bar(num, denom) + 1e-9)) + 1


def arrangement_end_beat(arrangement: Dict[str, Any]) -> Optional[float]:
    """End of the last arrangement clip (any track), or None if there are no clips."""
    ends = [float(c.get("end_time", 0.0)) for t in arrangement.get("tracks", [])
            for c in t.get("arrangement_clips", [])]
    return max(ends) if ends else None


def song_range(arrangement: Dict[str, Any], start_bar: int = 0, end_bar: int = 0) -> Dict[str, Any]:
    """Resolve the bar range to analyze. end_bar is inclusive; 0 means "end of the last clip".

    Returns {start_beat, end_beat, start_bar, end_bar, num, denom} or {error}.
    """
    transport = arrangement.get("transport", {})
    num = int(transport.get("signature_numerator", 4) or 4)
    denom = int(transport.get("signature_denominator", 4) or 4)
    start_bar = int(start_bar) if start_bar and int(start_bar) > 0 else 1
    start_beat = bar_to_beat(start_bar, num, denom)
    if end_bar and int(end_bar) > 0:
        end_bar = int(end_bar)
        end_beat = bar_to_beat(end_bar + 1, num, denom)
    else:
        end_beat = arrangement_end_beat(arrangement)
        if end_beat is None:
            return {"error": "No arrangement clips found; give end_bar to analyze a range anyway."}
        end_bar = beat_to_bar(max(start_beat, end_beat - 1e-6), num, denom)
    if end_beat <= start_beat:
        return {"error": "end_bar ({0}) is before start_bar ({1}).".format(end_bar, start_bar)}
    return {"start_beat": start_beat, "end_beat": end_beat, "start_bar": start_bar,
            "end_bar": end_bar, "num": num, "denom": denom}


def estimate_seconds(start_beat: float, end_beat: float, tempo: float) -> float:
    return (end_beat - start_beat) * 60.0 / max(1.0, float(tempo or 120.0))


# --- slice records ------------------------------------------------------------

def slice_tracks(summaries: Dict[int, Dict[str, Any]], states: Dict[int, Dict[str, Any]],
                 faders: Dict[int, Tuple[float, bool]], include_groups: bool = False) -> Tuple[Dict[str, Any], List[str]]:
    """Build the per-track part of one slice record from analyzer summaries.

    states: {track_id: {name, mute, solo, is_group}} read at the start of the run.
    faders: {track_id: (fader_db, exact)} read for this slice.
    Returns ({name: entry}, skipped_names). Muted tracks (and groups, unless include_groups)
    are skipped so a group and its children are not counted twice.
    """
    mc = _import_mixcheck()
    tracks: Dict[str, Any] = {}
    skipped: List[str] = []
    for track_id, summary in sorted(summaries.items()):
        state = states.get(track_id) or {"name": "track_%d" % track_id}
        name = state["name"]
        if state.get("mute") or (state.get("is_group") and not include_groups):
            skipped.append(name)
            continue
        pre = mc.live_metrics(summary)
        gain, exact = faders.get(track_id, (0.0, False))
        post = mc.apply_fader(pre, gain)
        active = (not pre["silent"]) and pre["rms_db"] > ACTIVE_RMS_DB and not post["silent"]
        tracks[name] = {"track_id": track_id, "pre": pre, "post": post, "fader_db": gain,
                        "fader_exact": exact, "active": active,
                        "rate_mismatch": bool(summary.get("rate_mismatch")),
                        "built_for_hz": summary.get("built_for_hz"), "live_hz": summary.get("live_hz")}
    return tracks, skipped


def make_slice(index: int, start_beat: float, end_beat: float, seconds: float,
               tracks: Dict[str, Any], num: int = 4, denom: int = 4) -> Dict[str, Any]:
    return {"index": index, "start_beat": start_beat, "end_beat": end_beat, "seconds": seconds,
            "start_bar": beat_to_bar(start_beat, num, denom),
            "end_bar": beat_to_bar(max(start_beat, end_beat - 1e-6), num, denom),
            "tracks": tracks}


# --- aggregation --------------------------------------------------------------

def _median(values: List[float]) -> float:
    return statistics.median(values)


def _percentile(values: List[float], q: float) -> float:
    """Linear-interpolated percentile (q in 0..1) of a non-empty list."""
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = q * (len(ordered) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def aggregate_tracks(slices: List[Dict[str, Any]], levels: str = "post") -> Dict[str, Dict[str, Any]]:
    """Per-track statistics over the slices where the track is active (silent slices ignored)."""
    key = "pre" if levels == "pre" else "post"
    names: List[str] = []
    for s in slices:
        for n in s["tracks"]:
            if n not in names:
                names.append(n)
    out: Dict[str, Dict[str, Any]] = {}
    for n in names:
        present = [s for s in slices if n in s["tracks"]]
        active = [s for s in present if s["tracks"][n]["active"]]
        faders = [s["tracks"][n]["fader_db"] for s in present]
        finite = [f for f in faders if f != float("-inf")]
        agg: Dict[str, Any] = {
            "name": n,
            "slices_present": len(present),
            "slices_active": len(active),
            "active_slice_indexes": [s["index"] for s in active],
            "fader_db_min": min(finite) if finite else float("-inf"),
            "fader_db_max": max(finite) if finite else float("-inf"),
            "fader_exact": all(s["tracks"][n]["fader_exact"] for s in present),
        }
        if active:
            ms = [s["tracks"][n][key] for s in active]
            band_keys = list(ms[0]["bands_db"].keys())
            agg.update({
                "first_bar": min(s["start_bar"] for s in active),
                "last_bar": max(s["end_bar"] for s in active),
                "bands_median": {k: round(_median([m["bands_db"][k] for m in ms]), 1) for k in band_keys},
                "bands_spread": {k: round(_percentile([m["bands_db"][k] for m in ms], 0.9)
                                          - _percentile([m["bands_db"][k] for m in ms], 0.1), 1)
                                 for k in band_keys},
                "rms_median": round(_median([m["rms_db"] for m in ms]), 1),
                "rms_spread": round(_percentile([m["rms_db"] for m in ms], 0.9)
                                    - _percentile([m["rms_db"] for m in ms], 0.1), 1),
                "peak_max": round(max(m["peak_db"] for m in ms), 1),
                "crest_median": round(_median([m["crest_db"] for m in ms]), 1),
                "corr_median": round(_median([m["stereo"]["correlation"] for m in ms]), 3),
                "side_mid_median": round(_median([m["stereo"]["side_mid_db"] for m in ms]), 1),
            })
        out[n] = agg
    return out


# --- findings with consistency ------------------------------------------------

def bar_ranges(slices: List[Dict[str, Any]], indexes: List[int]) -> List[Tuple[int, int]]:
    """Merge consecutive slice indexes into (start_bar, end_bar) ranges."""
    by_index = {s["index"]: s for s in slices}
    ranges: List[Tuple[int, int]] = []
    prev = None
    for i in sorted(indexes):
        s = by_index[i]
        if prev is not None and i == prev + 1 and ranges:
            ranges[-1] = (ranges[-1][0], s["end_bar"])
        else:
            ranges.append((s["start_bar"], s["end_bar"]))
        prev = i
    return ranges


def format_ranges(ranges: List[Tuple[int, int]]) -> str:
    return ", ".join("bar %d" % a if a == b else "bars %d-%d" % (a, b) for a, b in ranges)


def slice_stems(s: Dict[str, Any], levels: str = "post") -> Dict[str, Dict[str, Any]]:
    """Metrics of the tracks active in one slice, ready for mixcheck.build_report."""
    key = "pre" if levels == "pre" else "post"
    return {n: t[key] for n, t in s["tracks"].items() if t["active"]}


def consistent_findings(slices: List[Dict[str, Any]], roles_override: Optional[Dict[str, str]],
                        intent: Dict[str, Any], show_accepted: bool = False,
                        levels: str = "post") -> Tuple[List[Dict[str, Any]], int, Dict[str, str]]:
    """Run the mix-check rules on every slice and count how consistently each flag fires.

    Each finding gets: count (slices it fired in), active (slices the track was active in; for
    MIX, slices with any active track), slice_indexes, bars (text), occasional (bool). The text
    is taken from the slice where the track's level is closest to its median, so the numbers
    in it are typical rather than extreme. Returns (findings, hidden_count, roles).
    """
    mc = _import_mixcheck()
    hits: Dict[Tuple[str, str], List[Tuple[int, Dict[str, str]]]] = {}
    roles: Dict[str, str] = {}
    active_count: Dict[str, int] = {}
    mix_active = 0
    for s in slices:
        stems = slice_stems(s, levels)
        if not stems:
            continue
        mix_active += 1
        for n in stems:
            active_count[n] = active_count.get(n, 0) + 1
        found, _, slice_roles = mc.build_report(stems, roles_override, intent, True, levels)
        roles.update(slice_roles)
        for f in found:
            hits.setdefault((f["track"], f["flag"]), []).append((s["index"], f))

    aggregates = aggregate_tracks(slices, levels)
    key = "pre" if levels == "pre" else "post"
    by_index = {s["index"]: s for s in slices}
    findings: List[Dict[str, Any]] = []
    hidden = 0
    for (track, flag), occurrences in hits.items():
        if not show_accepted and mc.is_accepted(intent, track, flag):
            hidden += 1
            continue
        indexes = sorted({i for i, _ in occurrences})  # a flag can fire twice in one slice (two pairs)
        active = mix_active if track == "MIX" else active_count.get(track, len(indexes))
        if track != "MIX" and aggregates.get(track, {}).get("rms_median") is not None:
            median = aggregates[track]["rms_median"]
            pick = min(occurrences, key=lambda o: abs(by_index[o[0]]["tracks"][track][key]["rms_db"] - median))
        else:
            pick = occurrences[len(occurrences) // 2]
        severities = [f["severity"] for _, f in occurrences]
        worst = max(severities, key=lambda sev: mc.SEVERITY[sev])
        count = len(indexes)
        findings.append({
            "track": track, "flag": flag, "severity": worst, "text": pick[1]["text"],
            "count": count, "active": active, "slice_indexes": indexes,
            "bars": format_ranges(bar_ranges(slices, indexes)),
            "occasional": count <= OCCASIONAL_MAX_COUNT and active > 1
                          and count / float(active) < OCCASIONAL_MAX_SHARE,
        })
    findings.sort(key=lambda f: (f["occasional"], -mc.SEVERITY[f["severity"]], -f["count"] / float(max(1, f["active"])),
                                 f["track"] == "MIX", f["track"], f["flag"]))
    for n in aggregates:
        roles.setdefault(n, mc.detect_role(n, roles_override))
    return findings, hidden, roles


# --- balance across the song --------------------------------------------------

def _power_sum_db(values: List[float]) -> float:
    return 10.0 * math.log10(sum(10 ** (v / 10.0) for v in values))


def balance_by_slice(slices: List[Dict[str, Any]], roles: Dict[str, str]) -> Dict[str, Any]:
    """Drums vs everything else (post-fader rms, power sum) per slice, and the sections that
    differ from the song's median balance by BALANCE_CALLOUT_DB or more."""
    mc = _import_mixcheck()
    rows: List[Dict[str, Any]] = []
    for s in slices:
        stems = slice_stems(s, "post")
        if not stems:
            continue
        drums = [m["rms_db"] for n, m in stems.items() if roles.get(n) in mc.DRUM_ROLES]
        rest = [m["rms_db"] for n, m in stems.items() if roles.get(n) not in mc.DRUM_ROLES]
        loudest = max(stems, key=lambda n: stems[n]["rms_db"])
        rows.append({"index": s["index"], "start_bar": s["start_bar"], "end_bar": s["end_bar"],
                     "drums_vs_rest_db": round(_power_sum_db(drums) - _power_sum_db(rest), 1)
                     if drums and rest else None,
                     "loudest": loudest, "loudest_rms_db": stems[loudest]["rms_db"],
                     "active": sorted(stems)})
    values = [r["drums_vs_rest_db"] for r in rows if r["drums_vs_rest_db"] is not None]
    median = round(_median(values), 1) if values else None
    callouts: List[Dict[str, Any]] = []
    if median is not None and len(values) >= 3:
        for r in rows:
            d = r["drums_vs_rest_db"]
            if d is None or abs(d - median) < BALANCE_CALLOUT_DB:
                continue
            direction = "forward" if d > median else "back"
            last = callouts[-1] if callouts else None
            if last and last["direction"] == direction and last["end_index"] == r["index"] - 1:
                last.update(end_bar=r["end_bar"], end_index=r["index"],
                            extreme_db=max(last["extreme_db"], abs(d - median)))
            else:
                callouts.append({"start_bar": r["start_bar"], "end_bar": r["end_bar"], "direction": direction,
                                 "end_index": r["index"], "extreme_db": abs(d - median)})
    return {"rows": rows, "median_db": median, "callouts": callouts}


def entries_and_exits(aggregates: Dict[str, Dict[str, Any]], start_bar: int, end_bar: int,
                      slack_bars: int = 0) -> List[str]:
    """Tracks that enter late or drop out early (they are judged only where they play)."""
    out = []
    for n in sorted(aggregates):
        a = aggregates[n]
        if not a["slices_active"]:
            out.append("%s: silent for the whole range" % n)
            continue
        parts = []
        if a["first_bar"] > start_bar + slack_bars:
            parts.append("enters at bar %d" % a["first_bar"])
        if a["last_bar"] < end_bar - slack_bars:
            parts.append("last heard in bar %d" % a["last_bar"])
        if parts:
            out.append("%s: %s" % (n, ", ".join(parts)))
    return out


# --- report -------------------------------------------------------------------

def _fmt_db(v: float) -> str:
    return "-inf" if v == float("-inf") else "%+.1f" % v


def format_song_report(result: Dict[str, Any], intent: Dict[str, Any],
                       roles_override: Optional[Dict[str, str]] = None, show_accepted: bool = False) -> str:
    """Text report for a finished (or partial) song run.

    result keys: slices, levels, start_bar, end_bar, state, reason, notes (list), skipped,
    soloed, partial (bool).
    """
    mc = _import_mixcheck()
    slices = result.get("slices", [])
    levels = result.get("levels", "post")
    if not slices:
        return "Song mix check: no slices recorded yet." + (
            " " + result["reason"] if result.get("reason") else "")
    findings, hidden, roles = consistent_findings(slices, roles_override, intent, show_accepted, levels)
    aggregates = aggregate_tracks(slices, levels)
    total_seconds = sum(s["seconds"] for s in slices)
    covered = "bars %d-%d" % (slices[0]["start_bar"], slices[-1]["end_bar"])
    head = "Song mix check: %s, %d slice(s), %dm %02ds of playback, levels %s-fader" % (
        covered, len(slices), int(total_seconds) // 60, int(total_seconds) % 60, levels)
    lines = [head]
    if result.get("partial"):
        lines.append("PARTIAL: %s (requested bars %d-%d)." % (
            result.get("reason") or "run did not finish", result.get("start_bar", 0), result.get("end_bar", 0)))
    lines.append("")
    lines.append("Tracks (stats over the slices where each track plays):")
    for n in sorted(aggregates):
        a = aggregates[n]
        role = roles.get(n, "other")
        fader = _fmt_db(a["fader_db_min"]) if a["fader_db_min"] == a["fader_db_max"] else "%s..%s" % (
            _fmt_db(a["fader_db_min"]), _fmt_db(a["fader_db_max"]))
        fader += " dB" + ("" if a["fader_exact"] else " (approx)")
        if not a["slices_active"]:
            lines.append("  %s [%s]: silent in every slice (fader %s)" % (n, role, fader))
            continue
        line = "  %s [%s]: bars %d-%d (%d/%d slices), rms %.1f, peak %.1f max, crest %.1f, corr %.2f, fader %s" % (
            n, role, a["first_bar"], a["last_bar"], a["slices_active"], a["slices_present"],
            a["rms_median"], a["peak_max"], a["crest_median"], a["corr_median"], fader)
        wide = max(a["bands_spread"].items(), key=lambda kv: kv[1])
        if wide[1] >= BAND_SPREAD_NOTE_DB:
            line += ", most variable band %s Hz (%.0f dB swing)" % (wide[0], wide[1])
        lines.append(line)
    lines.append("")
    main = [f for f in findings if not f["occasional"]]
    occasional = [f for f in findings if f["occasional"]]
    tag = {"issue": "FIX", "warn": "CHECK", "info": "TIP"}
    if not main and not occasional:
        lines.append("Nothing to flag.")
    for f in main:
        lines.append("[%s] %s: %s (flagged in %d of %d slices, %s)" % (
            tag[f["severity"]], f["track"], f["text"], f["count"], f["active"], f["bars"]))
    if occasional:
        lines.append("")
        lines.append("Occasional (one slice only, likely a moment rather than the mix): " + "; ".join(
            "%s %s (%s)" % (f["track"], f["flag"], f["bars"]) for f in occasional))
    if hidden:
        lines.append("")
        lines.append("(%d flag(s) hidden because you marked them intentional.)" % hidden)

    if levels != "pre":
        bal = balance_by_slice(slices, roles)
        if bal["median_db"] is not None:
            lines.append("")
            lines.append("Balance by section (drums vs rest, post-fader rms; song median %+.1f dB):" % bal["median_db"])
            lines.append("  " + " | ".join(
                "%d-%d %s" % (r["start_bar"], r["end_bar"],
                              "n/a" if r["drums_vs_rest_db"] is None else "%+.1f" % r["drums_vs_rest_db"])
                for r in bal["rows"]))
            for c in bal["callouts"]:
                where = "bars %d-%d" % (c["start_bar"], c["end_bar"])
                lines.append("  %s: drums sit %s by up to %.1f dB compared with the rest of the song." % (
                    where, "further forward" if c["direction"] == "forward" else "further back", c["extreme_db"]))
    moves = entries_and_exits(aggregates, slices[0]["start_bar"], slices[-1]["end_bar"])
    if moves:
        lines.append("")
        lines.append("Arrangement: " + "; ".join(moves))

    notes = list(result.get("notes", []))
    if result.get("skipped"):
        notes.insert(0, "Skipped (muted or group): " + ", ".join(sorted(set(result["skipped"]))))
    if result.get("soloed"):
        notes.insert(0, "Solo is on (%s): other tracks may read as silent." % ", ".join(result["soloed"]))
    mismatched = sorted({n for s in slices for n, t in s["tracks"].items() if t["rate_mismatch"]})
    if mismatched:
        notes.append("Analyzer sample-rate mismatch on %s; reload with analyzer_setup(sample_rate=..., "
                     "replace=True)." % ", ".join(mismatched))
    if notes:
        lines.append("")
        lines.extend(notes)
    lines.append("")
    lines.append(mc.LIVE_LIMITS_NOTE + " " + mc.levels_note(levels))
    return "\n".join(lines)
