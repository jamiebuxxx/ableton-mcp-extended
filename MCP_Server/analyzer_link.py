"""Receive live analysis packets from the "MCP Mix Analyzer" Max for Live device.

The device sends OSC-style UDP packets to 127.0.0.1:9879, address "/mcp_mix", arguments:
    track_id, 10 octave-band levels (dBFS, 31.25 Hz .. 16 kHz), mid_db, side_db, peak_l_db, peak_r_db

This module is pure Python (sockets only) so it can be unit tested without Live.
"""
import socket
import struct
import time
from typing import Dict, List, Optional

DEFAULT_PORT = 9879
ADDRESS = "/mcp_mix"
BAND_CENTERS_HZ = [31.25, 62.5, 125.0, 250.0, 500.0, 1000.0, 2000.0, 4000.0, 8000.0, 16000.0]
FLOOR_DB = -120.0


def _read_padded_string(data: bytes, pos: int):
    end = data.index(b"\x00", pos)
    text = data[pos:end].decode("utf-8", "replace")
    return text, (end + 4) & ~3


def parse_osc(data: bytes) -> Optional[Dict[str, object]]:
    """Parse one OSC message with float/int/string arguments; None if it is not OSC."""
    if not data.startswith(b"/"):
        return None
    try:
        address, pos = _read_padded_string(data, 0)
        tags, pos = _read_padded_string(data, pos)
        if not tags.startswith(","):
            return None
        args: List[object] = []
        for tag in tags[1:]:
            if tag == "f":
                args.append(struct.unpack(">f", data[pos:pos + 4])[0]); pos += 4
            elif tag == "i":
                args.append(struct.unpack(">i", data[pos:pos + 4])[0]); pos += 4
            elif tag == "d":
                args.append(struct.unpack(">d", data[pos:pos + 8])[0]); pos += 8
            elif tag == "s":
                text, pos = _read_padded_string(data, pos)
                args.append(text)
            else:
                return None
        return {"address": address, "args": args}
    except (ValueError, struct.error):
        return None


def build_osc(address: str, args: List[object]) -> bytes:
    """Encode an OSC message (used by tests and the self-check)."""
    def pad(raw: bytes) -> bytes:
        return raw + b"\x00" * (4 - len(raw) % 4)
    tags = ","
    body = b""
    for value in args:
        if isinstance(value, float):
            tags += "f"; body += struct.pack(">f", value)
        elif isinstance(value, int):
            tags += "i"; body += struct.pack(">i", value)
        else:
            tags += "s"; body += pad(str(value).encode())
    return pad(address.encode()) + pad(tags.encode()) + body


def packet_to_frame(message: Dict[str, object]) -> Optional[Dict[str, object]]:
    if message.get("address") != ADDRESS:
        return None
    args = message["args"]
    if len(args) < 15 or not all(isinstance(a, (int, float)) for a in args[:15]):
        return None
    clamp = lambda v: max(FLOOR_DB, float(v)) if v == v else FLOOR_DB  # NaN-safe floor
    return {
        "track_id": int(args[0]),
        "bands_db": [clamp(v) for v in args[1:11]],
        "mid_db": clamp(args[11]),
        "side_db": clamp(args[12]),
        "peak_l_db": clamp(args[13]),
        "peak_r_db": clamp(args[14]),
        "built_for_hz": int(args[15]) if len(args) > 15 else None,
        "live_hz": int(args[16]) if len(args) > 16 and args[16] else None,
    }


# Track ID reserved for the analyzer on the Main (master) track. Session tracks use their
# 1-based track number, so a set with 127 or more tracks cannot also analyze the Main.
MAIN_TRACK_ID = 127


def split_main(summaries: Dict[int, Dict[str, object]]):
    """(main summary or None, the other tracks' summaries) from a summarize() result."""
    rest = dict(summaries)
    return rest.pop(MAIN_TRACK_ID, None), rest


def summarize(frames: List[Dict[str, object]]) -> Dict[int, Dict[str, object]]:
    """Average frames per track id (in the power domain for levels, max for peaks)."""
    by_track: Dict[int, List[Dict[str, object]]] = {}
    for frame in frames:
        by_track.setdefault(frame["track_id"], []).append(frame)

    def mean_db(values):
        power = sum(10 ** (v / 10.0) for v in values) / len(values)
        return max(FLOOR_DB, 10 * __import__("math").log10(power)) if power > 0 else FLOOR_DB

    result: Dict[int, Dict[str, object]] = {}
    for track_id, group in by_track.items():
        bands = [mean_db([f["bands_db"][i] for f in group]) for i in range(len(BAND_CENTERS_HZ))]
        mid = mean_db([f["mid_db"] for f in group])
        side = mean_db([f["side_db"] for f in group])
        m2, s2 = 10 ** (mid / 10.0), 10 ** (side / 10.0)
        # At the floor (silence) correlation is undefined; report None instead of a misleading 0.
        silent = mid <= FLOOR_DB + 1.0 and side <= FLOOR_DB + 1.0
        correlation = None if silent else (m2 - s2) / (m2 + s2)
        built = group[-1].get("built_for_hz")
        live = group[-1].get("live_hz")
        result[track_id] = {
            "frames": len(group),
            "built_for_hz": built,
            "live_hz": live,
            "rate_mismatch": bool(built and live and abs(built - live) > 1),
            "bands_db": bands,
            "mid_db": mid,
            "side_db": side,
            "side_minus_mid_db": side - mid,
            "correlation": correlation,
            "peak_db": max(max(f["peak_l_db"], f["peak_r_db"]) for f in group),
        }
    return result


def listen(seconds: float = 2.0, port: int = DEFAULT_PORT, max_raw: int = 3,
           stop_event=None, return_frames: bool = False) -> Dict[str, object]:
    """Collect packets for `seconds` and return {frames, tracks, raw_samples, unparsed}.

    stop_event: optional threading.Event; listening ends early (within ~0.2 s) once it is set.
    return_frames: also return the raw frames under "frame_list" so callers can merge chunks.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("127.0.0.1", port))
    except OSError as exc:
        return {"error": "Could not listen on UDP %d: %s" % (port, exc)}
    sock.settimeout(0.2)
    frames: List[Dict[str, object]] = []
    raw_samples: List[str] = []
    unparsed = 0
    deadline = time.time() + max(0.2, seconds)
    try:
        while time.time() < deadline:
            if stop_event is not None and stop_event.is_set():
                break
            try:
                data, _ = sock.recvfrom(4096)
            except socket.timeout:
                continue
            frame = None
            message = parse_osc(data)
            if message:
                frame = packet_to_frame(message)
            if frame:
                frames.append(frame)
            else:
                unparsed += 1
                if len(raw_samples) < max_raw:
                    raw_samples.append(data[:120].hex())
    finally:
        sock.close()
    result = {"frames": len(frames), "unparsed": unparsed, "raw_samples": raw_samples,
              "tracks": summarize(frames)}
    if return_frames:
        result["frame_list"] = frames
    return result
