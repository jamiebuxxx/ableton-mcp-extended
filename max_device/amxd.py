"""Read and write Max for Live .amxd device files (patcher JSON only, no bundled dependencies).

Layout, as found in real devices (all chunk lengths include their own 8-byte header):

  file header (32 bytes)
    "ampf" | LE32 4 | type tag ("aaaa" audio effect, "iiii" instrument, "mmmm" MIDI effect)
    "meta" | LE32 4 | LE32 7
    "ptch" | LE32 payload length
  payload
    "mx@c" | BE32 16 | BE32 0 | BE32 data length (+16, covering patcher + dlst header)
    patcher JSON, NUL-terminated (sz32 counts the NUL), followed by any bundled files
    "dlst" | BE32 len                      dependency list
      "dire" | BE32 len                    one record per file; the first one describes the patcher
        "type" JSON | "fnam" <name> | "sz32" <size> | "of32" <offset>
        "vers" 0 | "flag" 0x11 | "mdat" <modified, seconds since 1904-01-01>
"""
import struct
import time
from typing import Dict, List, Optional

DEVICE_TYPES = {"audio_effect": b"aaaa", "instrument": b"iiii", "midi_effect": b"mmmm"}
TYPE_NAMES = {v.decode(): k for k, v in DEVICE_TYPES.items()}
_MAC_EPOCH_OFFSET = 2082844800  # seconds between 1904-01-01 and 1970-01-01
META_VALUE = 7


def _chunk(tag: bytes, body: bytes) -> bytes:
    return tag + struct.pack(">I", 8 + len(body)) + body


def _u32(tag: bytes, value: int) -> bytes:
    return _chunk(tag, struct.pack(">I", value))


def _padded_name(name: str) -> bytes:
    raw = name.encode("utf-8") + b"\x00"
    return raw + b"\x00" * (-len(raw) % 4)


def build_amxd(patcher_json: str, name: str, device_type: str = "audio_effect",
               modified: Optional[float] = None, flag: int = 0x11) -> bytes:
    """Wrap patcher JSON text into a .amxd file (no bundled dependencies)."""
    data = patcher_json.encode("utf-8")
    if not data.endswith(b"\x00"):
        data += b"\x00"
    mdat = int(modified if modified is not None else time.time()) + _MAC_EPOCH_OFFSET
    fields = (
        _chunk(b"type", b"JSON")
        + _chunk(b"fnam", _padded_name(name))
        + _u32(b"sz32", len(data))
        + _u32(b"of32", 16)
        + _u32(b"vers", 0)
        + _u32(b"flag", flag)
        + _u32(b"mdat", mdat)
    )
    dire = _chunk(b"dire", fields)
    dlst_head = b"dlst" + struct.pack(">I", 8 + len(dire))
    dire_head = dire[:8]
    payload = (
        b"mx@c" + struct.pack(">III", 16, 0, len(data) + 16)
        + data + dlst_head + dire_head + fields
    )
    header = (
        b"ampf" + struct.pack("<I", 4) + DEVICE_TYPES[device_type]
        + b"meta" + struct.pack("<I", 4) + struct.pack("<I", META_VALUE)
        + b"ptch" + struct.pack("<I", len(payload))
    )
    return header + payload


def _chunks(buf: bytes):
    pos = 0
    while pos + 8 <= len(buf):
        tag = buf[pos:pos + 4]
        length = struct.unpack(">I", buf[pos + 4:pos + 8])[0]
        if length < 8:
            return
        yield tag, buf[pos + 8:pos + length]
        pos += length


def parse_amxd(raw: bytes) -> Dict[str, object]:
    """Return {type, name, json, dependencies, mdat, legacy} for a .amxd file."""
    if raw[:4] != b"ampf":
        raise ValueError("Not a .amxd file")
    type_tag = raw[8:12].decode("ascii", "replace")
    if raw[24:28] == b"ptch":
        payload = raw[32:]
    elif raw[12:16] == b"ptch":  # oldest layout: no "meta" chunk
        payload = raw[20:]
    else:
        raise ValueError("Not a .amxd file")
    if payload[:4] != b"mx@c":
        # Older Max versions store bare patcher JSON with no wrapper.
        return {"type": type_tag, "name": "", "json": payload.decode("utf-8", "replace").rstrip("\x00"),
                "dependencies": [], "mdat": None, "legacy": True}
    data_len = struct.unpack(">I", payload[12:16])[0]
    dlst_at = data_len  # payload offset: 16 header bytes + (data_len - 16) of data
    if payload[dlst_at:dlst_at + 4] != b"dlst":
        raise ValueError("Missing dependency list")
    dlst_len = struct.unpack(">I", payload[dlst_at + 4:dlst_at + 8])[0]
    records: List[Dict[str, object]] = []
    for tag, body in _chunks(payload[dlst_at + 8:dlst_at + dlst_len]):
        if tag != b"dire":
            continue
        rec: Dict[str, object] = {}
        for ftag, fbody in _chunks(body):
            rec[ftag.decode("ascii", "replace")] = fbody
        records.append(rec)
    if not records:
        raise ValueError("Empty dependency list")
    main = records[0]
    size = struct.unpack(">I", main["sz32"])[0]
    offset = struct.unpack(">I", main["of32"])[0]
    text = payload[offset:offset + size].decode("utf-8", "replace").rstrip("\x00")
    return {
        "type": type_tag,
        "name": bytes(main.get("fnam", b"")).rstrip(b"\x00").decode("utf-8", "replace"),
        "json": text,
        "dependencies": [
            {"name": bytes(r.get("fnam", b"")).rstrip(b"\x00").decode("utf-8", "replace"),
             "type": bytes(r.get("type", b"")).decode("ascii", "replace")}
            for r in records[1:]
        ],
        "mdat": struct.unpack(">I", main["mdat"])[0] if "mdat" in main else None,
        "legacy": False,
    }
