"""Session hygiene: naming rules and housekeeping checks (no Live dependency).

Studio rules: track names are strict snake_case (letters, digits and
underscores only), with hardware names and acronyms in caps, e.g.
``OPXY_Audio_Capture`` or ``DFAM_Kick_Dry``. Everything here is analysis only;
the server applies the planned renames.
"""
import os
import re
from typing import Any, Dict, Iterable, List, Optional

# Hardware and common acronyms kept uppercase. Extend per call or with the
# ABLETON_MCP_ACRONYMS environment variable (comma-separated). An entry containing a hyphen
# (OP-XY) is the hardware's real name and is kept whole, hyphen included, instead of being
# split into OP_XY.
DEFAULT_ACRONYMS = (
    "OPXY", "OP-XY", "OP1", "NGEN", "DFAM", "P12", "MPC", "ZOIA", "UAD", "SSL", "MIDI", "FX", "EQ",
    "LFO", "DI", "DAW", "HX", "LDF3", "CV", "VCO", "VCF", "VCA", "DJ",
)

_RETURN_PREFIX = re.compile(r"^[A-Z]-")
_SNAKE_OK = re.compile(r"^[A-Za-z0-9]+(?:_[A-Za-z0-9]+)*$")
# Live's untouched names: "1-MIDI", "2-Audio", "MIDI", "Audio 3"
_DEFAULT_NAME = re.compile(r"^(?:\d+-)?(?:MIDI|Audio)(?:\s+\d+)?$", re.IGNORECASE)


def acronym_set(extra: Optional[Iterable[str]] = None) -> frozenset:
    names = list(DEFAULT_ACRONYMS)
    env = os.environ.get("ABLETON_MCP_ACRONYMS", "")
    names.extend(x for x in env.split(",") if x.strip())
    if extra:
        names.extend(extra)
    return frozenset(n.strip().upper() for n in names if n and n.strip())


def parse_acronyms(text: str) -> List[str]:
    return [x.strip() for x in (text or "").split(",") if x.strip()]


def strip_return_prefix(name: str) -> str:
    return _RETURN_PREFIX.sub("", name or "", count=1)


def is_default_name(name: str) -> bool:
    return bool(_DEFAULT_NAME.match((name or "").strip()))


def normalize_track_name(name: str, acronyms: frozenset) -> str:
    """Studio-style name: separators/specials -> '_', known acronyms uppercased.

    Only separators and acronyms change; other capitalization is left alone. Hyphenated
    acronyms such as OP-XY are protected as a unit. Returns "" when nothing usable is left.
    """
    text = (name or "").strip()
    protected: List[str] = []
    for acr in sorted((a for a in acronyms if "-" in a), key=len, reverse=True):
        pattern = re.compile(r"(?<![A-Za-z0-9])" + re.escape(acr) + r"(?![A-Za-z0-9])", re.IGNORECASE)

        def keep(_match, acr=acr):
            protected.append(acr)
            return "ZZPROT%dZZ" % (len(protected) - 1)
        text = pattern.sub(keep, text)
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_")
    tokens = [t for t in cleaned.split("_") if t]
    fixed = [t.upper() if t.upper() in acronyms else t for t in tokens]
    result = "_".join(fixed)
    for i, acr in enumerate(protected):
        result = result.replace("ZZPROT%dZZ" % i, acr)
    return result


def track_content(track: Dict[str, Any]) -> Dict[str, Any]:
    """What a get_track_info result holds, for empty-track checks and delete guards.

    ``arrangement_clips`` is None when the arrangement was not read (older Remote
    Script and no arrangement lookup merged in), which means "unknown", never "none".
    """
    session_clips = sum(1 for slot in track.get("clip_slots", []) if slot.get("has_clip"))
    arr = track.get("arrangement_clip_count")
    return {
        "devices": len(track.get("devices") or []),
        "session_clips": session_clips,
        "arrangement_clips": None if arr is None else int(arr),
    }


def _is_empty_track(track: Dict[str, Any]) -> bool:
    """True only when the track is known to hold nothing.

    Return tracks and group tracks are never empty (groups hold their children).
    A track whose arrangement was not read is not called empty: arrangement-only
    tracks used to be reported empty because only session slots were checked.
    """
    if track.get("is_return_track") or track.get("is_group_track"):
        return False
    c = track_content(track)
    if c["arrangement_clips"] is None:
        return False
    return c["devices"] == 0 and c["session_clips"] == 0 and c["arrangement_clips"] == 0


def analyze_session(tracks: List[Dict[str, Any]], acronyms: frozenset) -> Dict[str, Any]:
    """Findings for a list of get_track_info results.

    Returns {"renames": [...], "flags": [...], "ok": int}. Each rename has the
    1-based ``track_number``, the displayed ``old`` name, the ``new`` name to
    pass to set_track_name (without a return prefix), and the final ``display``.
    """
    renames: List[Dict[str, Any]] = []
    flags: List[Dict[str, Any]] = []
    planned: Dict[str, List[int]] = {}  # final base name -> track numbers
    plan_entries: List[Dict[str, Any]] = []

    for t in tracks:
        tnum = t.get("track_number", t.get("index", 0) + 1)
        is_return = bool(t.get("is_return_track"))
        shown = t.get("name") or ""
        base = strip_return_prefix(shown) if is_return else shown

        if is_default_name(shown):
            flags.append({"kind": "default_name", "track_number": tnum, "name": shown,
                          "detail": "still has Live's default name; give it a real name"})
            continue

        new_base = normalize_track_name(base, acronyms)
        if not new_base:
            flags.append({"kind": "unusable_name", "track_number": tnum, "name": shown,
                          "detail": "no letters or digits to build a name from"})
            continue

        plan_entries.append({"track_number": tnum, "is_return": is_return, "base": base, "final": new_base,
                             "old": shown, "changed": new_base != base})

    # Collisions among final names (return and session tracks share one namespace here)
    for e in plan_entries:
        planned.setdefault(e["final"].lower(), []).append(e["track_number"])
    colliding = {k for k, v in planned.items() if len(v) > 1}

    for e in plan_entries:
        if e["final"].lower() in colliding and e["final"]:
            others = [n for n in planned[e["final"].lower()] if n != e["track_number"]]
            flags.append({"kind": "duplicate_name", "track_number": e["track_number"], "name": e.get("old", e["base"]),
                          "detail": "would share the name '{0}' with track(s) {1}; not renamed".format(
                              e["final"], ", ".join(str(n) for n in others))})
            continue
        if e.get("changed"):
            display = ("{0}-".format(e["old"][0]) if e["is_return"] and _RETURN_PREFIX.match(e["old"]) else "") + e["final"]
            renames.append({"track_number": e["track_number"], "old": e["old"], "new": e["final"],
                            "display": display, "is_return": e["is_return"]})

    for t in tracks:
        tnum = t.get("track_number", t.get("index", 0) + 1)
        shown = t.get("name") or ""
        if t.get("solo"):
            flags.append({"kind": "solo_on", "track_number": tnum, "name": shown,
                          "detail": "solo is on; it will silence everything else in a stem export"})
        if t.get("arm"):
            flags.append({"kind": "armed", "track_number": tnum, "name": shown,
                          "detail": "record-armed"})
        if t.get("mute"):
            flags.append({"kind": "muted", "track_number": tnum, "name": shown,
                          "detail": "muted; make sure it should stay out of the stems"})
        if _is_empty_track(t):
            flags.append({"kind": "empty_track", "track_number": tnum, "name": shown,
                          "detail": "no devices, no session clips and no arrangement clips; delete it if it is unused (never done automatically)"})

    flagged_tracks = {f["track_number"] for f in flags} | {r["track_number"] for r in renames}
    ok = len([t for t in tracks if t.get("track_number", t.get("index", 0) + 1) not in flagged_tracks])
    return {"renames": renames, "flags": flags, "ok": ok}


def format_report(result: Dict[str, Any], applied: Optional[Dict[str, Any]] = None) -> str:
    lines: List[str] = []
    ren, flags = result["renames"], result["flags"]
    if applied is None:
        lines.append("PREVIEW - nothing changed.")
    if ren:
        lines.append("{0} rename(s) {1}:".format(len(ren), "applied" if applied is not None else "planned"))
        for r in ren:
            lines.append("  Track {0}: '{1}' -> '{2}'".format(r["track_number"], r["old"], r["display"]))
    else:
        lines.append("No renames needed.")
    if flags:
        lines.append("Needs your attention ({0}):".format(len(flags)))
        for f in flags:
            lines.append("  Track {0} '{1}': {2}".format(f["track_number"], f["name"], f["detail"]))
    lines.append("{0} track(s) clean.".format(result["ok"]))
    return "\n".join(lines)
