"""Live commands are serialized: two threads never talk to the socket at the same time."""
import os
import sys
import threading
import time
from unittest.mock import MagicMock

_mock_fastmcp = MagicMock()
_mock_fastmcp.FastMCP.return_value.tool.return_value = lambda fn: fn
sys.modules['mcp'] = MagicMock()
sys.modules['mcp.server'] = MagicMock()
sys.modules['mcp.server.fastmcp'] = _mock_fastmcp

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))

from MCP_Server import server


def test_send_command_is_serialized(monkeypatch):
    conn = server.AbletonConnection(host="localhost", port=0)
    active, overlaps = [0], [0]

    def fake_locked(command_type, params=None):
        active[0] += 1
        if active[0] > 1:
            overlaps[0] += 1
        time.sleep(0.01)
        active[0] -= 1
        return {}

    monkeypatch.setattr(conn, "_send_command_locked", fake_locked)
    threads = [threading.Thread(target=lambda: [conn.send_command("x") for _ in range(5)]) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert overlaps[0] == 0


def test_lock_is_reentrant():
    with server._live_lock:
        with server._live_lock:
            pass
