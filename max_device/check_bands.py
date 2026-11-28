"""Listen to the MCP Mix Analyzer while analyzer_tone_steps.wav plays and print what each step read.

Usage (Live open, the wav on a track that has the analyzer, then press play, then run):
    python3 max_device/check_bands.py [seconds=14] [track_id]
Each row is one 0.6 s slice; the "peak band" should walk 31 Hz -> 16 kHz in 1.2 s steps.
"""
import os
import socket
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "MCP_Server"))
import analyzer_link as al  # noqa: E402

seconds = float(sys.argv[1]) if len(sys.argv) > 1 else 14.0
want = int(sys.argv[2]) if len(sys.argv) > 2 else None
sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
sock.bind(("127.0.0.1", al.DEFAULT_PORT))
sock.settimeout(0.2)
print("listening for %.0fs... press play now" % seconds)
frames, start = [], time.time()
while time.time() - start < seconds:
    try:
        data, _ = sock.recvfrom(4096)
    except socket.timeout:
        continue
    msg = al.parse_osc(data)
    frame = al.packet_to_frame(msg) if msg else None
    if frame and (want is None or frame["track_id"] == want):
        frame["t"] = time.time() - start
        frames.append(frame)
print("%d frames" % len(frames))
active = [f for f in frames if f["mid_db"] > -100]
if not active:
    sys.exit("no signal seen - is the wav playing on the analyzer track?")
t0 = active[0]["t"]
print("%5s  %-9s  %s" % ("t(s)", "peak band", "bands dB (31 62 125 250 500 1k 2k 4k 8k 16k)"))
slice_len, i = 0.6, 0
while True:
    group = [f for f in active if t0 + i * slice_len <= f["t"] < t0 + (i + 1) * slice_len]
    if not group and t0 + i * slice_len > active[-1]["t"]:
        break
    if group:
        n = len(group)
        bands = [sum(f["bands_db"][b] for f in group) / n for b in range(10)]
        top = max(range(10), key=lambda b: bands[b])
        print("%5.1f  %-9s  %s" % (i * slice_len, "%g Hz" % al.BAND_CENTERS_HZ[top], " ".join("%4.0f" % b for b in bands)))
    i += 1
