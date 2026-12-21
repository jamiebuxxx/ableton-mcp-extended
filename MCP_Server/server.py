# ableton_mcp_server.py
from mcp.server.fastmcp import FastMCP, Context
import socket
import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from contextlib import asynccontextmanager
from typing import AsyncIterator, Dict, Any, List, Union

# Configure logging
logging.basicConfig(level=logging.INFO, 
                    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger("AbletonMCPServer")

# Serializes all traffic with Live (re-entrant: connecting validates with send_command).
_live_lock = threading.RLock()


@dataclass
class AbletonConnection:
    host: str
    port: int
    sock: socket.socket = None
    
    def connect(self) -> bool:
        """Connect to the Ableton Remote Script socket server"""
        if self.sock:
            return True
            
        try:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.sock.connect((self.host, self.port))
            logger.info(f"Connected to Ableton at {self.host}:{self.port}")
            return True
        except Exception as e:
            logger.error(f"Failed to connect to Ableton: {str(e)}")
            self.sock = None
            return False
    
    def disconnect(self):
        """Disconnect from the Ableton Remote Script"""
        if self.sock:
            try:
                self.sock.close()
            except Exception as e:
                logger.error(f"Error disconnecting from Ableton: {str(e)}")
            finally:
                self.sock = None

    def receive_full_response(self, sock, buffer_size=8192):
        """Receive the complete response, potentially in multiple chunks"""
        chunks = []
        sock.settimeout(15.0)  # Increased timeout for operations that might take longer
        
        try:
            while True:
                try:
                    chunk = sock.recv(buffer_size)
                    if not chunk:
                        if not chunks:
                            raise Exception("Connection closed before receiving any data")
                        break
                    
                    chunks.append(chunk)
                    
                    # Check if we've received a complete JSON object
                    try:
                        data = b''.join(chunks)
                        json.loads(data.decode('utf-8'))
                        logger.info(f"Received complete response ({len(data)} bytes)")
                        return data
                    except json.JSONDecodeError:
                        # Incomplete JSON, continue receiving
                        continue
                except socket.timeout:
                    logger.warning("Socket timeout during chunked receive")
                    break
                except (ConnectionError, BrokenPipeError, ConnectionResetError) as e:
                    logger.error(f"Socket connection error during receive: {str(e)}")
                    raise
        except Exception as e:
            logger.error(f"Error during receive: {str(e)}")
            raise
            
        # If we get here, we either timed out or broke out of the loop
        if chunks:
            data = b''.join(chunks)
            logger.info(f"Returning data after receive completion ({len(data)} bytes)")
            try:
                json.loads(data.decode('utf-8'))
                return data
            except json.JSONDecodeError:
                raise Exception("Incomplete JSON response received")
        else:
            raise Exception("No data received")

    def send_command(self, command_type: str, params: Dict[str, Any] = None) -> Dict[str, Any]:
        """Send a command to Ableton and return the response.

        Commands share one socket and Live handles them one at a time, so every send/receive
        pair runs under _live_lock (a background analyze_song job and tool calls can overlap).
        """
        with _live_lock:
            return self._send_command_locked(command_type, params)

    def _send_command_locked(self, command_type: str, params: Dict[str, Any] = None) -> Dict[str, Any]:
        if not self.sock and not self.connect():
            raise ConnectionError("Not connected to Ableton")
        
        command = {
            "type": command_type,
            "params": params or {}
        }
        
        # Check if this is a state-modifying command
        is_modifying_command = command_type in [
            "create_midi_track", "create_audio_track", "set_track_name",
            "create_clip", "add_notes_to_clip", "set_clip_name",
            "set_tempo", "fire_clip", "stop_clip", "set_device_parameter",
            "start_playback", "stop_playback", "load_instrument_or_effect",
            "set_song_time", "set_arrangement_loop", "jump_to_cue",
            "create_cue_point", "delete_cue_point",
            "create_arrangement_clip", "create_arrangement_audio_clip",
            "duplicate_to_arrangement", "delete_arrangement_clip",
            "set_arrangement_clip_property",
            "set_view", "control_arrangement_view",
            "manage_clip_automation",
            "add_notes_to_arrangement_clip",
            "set_device_parameter", "set_device_enabled",
            "delete_device", "navigate_preset",
            "set_track_volume", "set_track_panning", "set_track_send",
        ]
        
        try:
            logger.info(f"Sending command: {command_type} with params: {params}")
            
            # Send the command
            self.sock.sendall(json.dumps(command).encode('utf-8'))
            logger.info(f"Command sent, waiting for response...")
            
            # For state-modifying commands, add a small delay to give Ableton time to process
            if is_modifying_command:
                import time
                time.sleep(0.1)  # 100ms delay
            
            # Set timeout based on command type
            timeout = 15.0 if is_modifying_command else 10.0
            self.sock.settimeout(timeout)
            
            # Receive the response
            response_data = self.receive_full_response(self.sock)
            logger.info(f"Received {len(response_data)} bytes of data")
            
            # Parse the response
            response = json.loads(response_data.decode('utf-8'))
            logger.info(f"Response parsed, status: {response.get('status', 'unknown')}")
            
            if response.get("status") == "error":
                logger.error(f"Ableton error: {response.get('message')}")
                raise Exception(response.get("message", "Unknown error from Ableton"))
            
            # For state-modifying commands, add another small delay after receiving response
            if is_modifying_command:
                import time
                time.sleep(0.1)  # 100ms delay
            
            return response.get("result", {})
        except socket.timeout:
            logger.error("Socket timeout while waiting for response from Ableton")
            self.sock = None
            raise Exception("Timeout waiting for Ableton response")
        except (ConnectionError, BrokenPipeError, ConnectionResetError) as e:
            logger.error(f"Socket connection error: {str(e)}")
            self.sock = None
            raise Exception(f"Connection to Ableton lost: {str(e)}")
        except json.JSONDecodeError as e:
            logger.error(f"Invalid JSON response from Ableton: {str(e)}")
            if 'response_data' in locals() and response_data:
                logger.error(f"Raw response (first 200 bytes): {response_data[:200]}")
            self.sock = None
            raise Exception(f"Invalid response from Ableton: {str(e)}")
        except Exception as e:
            logger.error(f"Error communicating with Ableton: {str(e)}")
            self.sock = None
            raise Exception(f"Communication error with Ableton: {str(e)}")

@asynccontextmanager
async def server_lifespan(server: FastMCP) -> AsyncIterator[Dict[str, Any]]:
    """Manage server startup and shutdown lifecycle"""
    try:
        logger.info("AbletonMCP server starting up")
        
        try:
            ableton = get_ableton_connection()
            logger.info("Successfully connected to Ableton on startup")
        except Exception as e:
            logger.warning(f"Could not connect to Ableton on startup: {str(e)}")
            logger.warning("Make sure the Ableton Remote Script is running")
        
        yield {}
    finally:
        global _ableton_connection
        if _ableton_connection:
            logger.info("Disconnecting from Ableton on shutdown")
            _ableton_connection.disconnect()
            _ableton_connection = None
        job = _song_job.get("job")
        if job is not None and job.is_running():
            logger.info("Cancelling analyze_song so Live's transport is restored")
            job.cancel()
            job.join(10.0)
        _invalidate_external_plugin_cache()
        logger.info("AbletonMCP server shut down")

# Create the MCP server with lifespan support
mcp = FastMCP(
    "AbletonMCP",
    instructions="Ableton Live integration through the Model Context Protocol",
    lifespan=server_lifespan
)

# ── Index conversion helpers ─────────────────────────────────────
#
# Convention: every MCP tool exposes **1-based** indices to callers.
# The Remote Script expects **0-based** indices.  These helpers
# enforce the rule in one place so individual tools stay simple.


def _to_zero_based(index: int, field_name: str = "index") -> int:
    """Convert a required 1-based MCP index to 0-based for the Remote Script.

    Raises ValueError when the caller passes 0 or a negative value.
    """
    if index < 1:
        raise ValueError(
            f"{field_name} must be >= 1 (1-based), got {index}"
        )
    return index - 1


MAIN_TRACK_INDEX = -100  # Remote Script's index for the Main (master) track
UNITY_FADER = 0.85  # normalized fader value for 0 dB


def _track_ref(track_index) -> int:
    """1-based track number, or "main"/"master" for the Main track, to the Remote Script index."""
    if isinstance(track_index, str):
        text = track_index.strip().lower()
        if text in ("main", "master"):
            return MAIN_TRACK_INDEX
        try:
            track_index = int(text)
        except ValueError:
            raise ValueError('track_index must be a track number (1-based) or "main", got {0!r}'.format(track_index))
    return _to_zero_based(int(track_index), "track_index")


def _optional_to_zero_based(index: int, field_name: str = "index") -> int | None:
    """Convert an optional 1-based index to 0-based.

    Returns None when *index* is 0 (meaning "not specified").
    Raises ValueError for negative values.
    """
    if index < 0:
        raise ValueError(
            f"{field_name} must be >= 0 (0 = unset, 1+ = 1-based), got {index}"
        )
    if index == 0:
        return None
    return index - 1


def _device_ref(ti: int, device_path: str) -> Dict[str, Any]:
    """Device address by path for a Remote Script command.

    The path stays 1-based; the Remote Script parses and checks it, so its
    errors quote the path as the user wrote it. Callers use this only when a
    device_path was given; without one they send device_index/chain_index as
    before, so legacy calls keep the same payload.
    """
    # device_index -1 is a tripwire: the current Remote Script ignores it when
    # device_path is set, but an older one (Live not restarted) would ignore the
    # path and fall back to device_index; -1 makes it fail instead of acting on
    # track device 1.
    return {"track_index": ti, "device_index": -1, "device_path": (device_path or "").strip()}


def _device_error(e: Exception) -> str:
    """Error text, with a hint when Live still runs a Remote Script without device_path."""
    msg = str(e)
    if "Device index -1 out of range" in msg:
        msg += (" (device_path needs the updated Remote Script: restart Live or reselect "
                "the AbletonMCP control surface)")
    return msg


def _import_plugin_aliases():
    """Return the plugin_aliases module under either launch style.

    Try the sibling-module import first. When the server runs as a script
    the ``MCP_Server`` folder is on sys.path, and if the package is also
    importable (for example after ``pip install -e .``) a package-qualified
    import would load server.py a second time as ``MCP_Server.server``,
    because ``MCP_Server/__init__.py`` imports it. Fall back to the package
    import when the sibling import is not possible (package-style use).
    """
    try:
        import plugin_aliases
    except ImportError:
        from MCP_Server import plugin_aliases
    return plugin_aliases


def _import_hygiene():
    """Return the hygiene module under either launch style (see _import_plugin_aliases)."""
    try:
        import hygiene
    except ImportError:
        from MCP_Server import hygiene
    return hygiene


def _import_mixcheck():
    """Return the mixcheck module under either launch style (see _import_plugin_aliases)."""
    try:
        import mixcheck
    except ImportError:
        from MCP_Server import mixcheck
    return mixcheck


def _import_mixanalysis():
    """Return the mixanalysis module under either launch style (see _import_plugin_aliases)."""
    try:
        import mixanalysis
    except ImportError:
        from MCP_Server import mixanalysis
    return mixanalysis


def _import_analyzer_link():
    """Return the analyzer_link module under either launch style (see _import_plugin_aliases)."""
    try:
        import analyzer_link
    except ImportError:
        from MCP_Server import analyzer_link
    return analyzer_link


def _import_songcheck():
    """Return the songcheck module under either launch style (see _import_plugin_aliases)."""
    try:
        import songcheck
    except ImportError:
        from MCP_Server import songcheck
    return songcheck


def _import_snapshots():
    """Return the snapshots module under either launch style (see _import_plugin_aliases)."""
    try:
        import snapshots
    except ImportError:
        from MCP_Server import snapshots
    return snapshots


# Parameter normalization utilities


def normalize_param(value: float, min_val: float, max_val: float) -> float:
    """Normalize a raw parameter value to 0.0-1.0 range.

    Parameters:
    - value: raw parameter value
    - min_val: parameter minimum
    - max_val: parameter maximum

    Returns normalized value clamped to 0.0-1.0.
    """
    if max_val == min_val:
        return 0.0
    normalized = (value - min_val) / (max_val - min_val)
    return max(0.0, min(1.0, normalized))


def denormalize_param(normalized: float, min_val: float, max_val: float) -> float:
    """Convert a normalized 0.0-1.0 value to raw parameter range.

    Parameters:
    - normalized: value in 0.0-1.0 range
    - min_val: parameter minimum
    - max_val: parameter maximum

    Returns raw value. Input is clamped to 0.0-1.0 before conversion.
    """
    clamped = max(0.0, min(1.0, normalized))
    return min_val + clamped * (max_val - min_val)


# Bar/beat conversion utilities

def bar_to_beat(bar: int, numerator: int = 4, denominator: int = 4) -> float:
    """Convert a 1-based bar number to a beat position.

    Parameters:
    - bar: 1-based bar number (bar 1 = beat 0)
    - numerator: time signature numerator (e.g., 4 in 4/4)
    - denominator: time signature denominator (e.g., 4 in 4/4)
    """
    return (bar - 1) * numerator * (4 / denominator)


def beat_to_bar(beat: float, numerator: int = 4, denominator: int = 4) -> int:
    """Convert a beat position to a 1-based bar number.

    Parameters:
    - beat: beat position (0-based)
    - numerator: time signature numerator
    - denominator: time signature denominator
    """
    beats_per_bar = numerator * (4 / denominator)
    return int(beat / beats_per_bar) + 1


# Global connection for resources
_ableton_connection = None
_EXTERNAL_PLUGIN_CACHE_TTL_SECONDS = 120.0
_external_plugin_cache_lock = threading.Lock()
_external_plugin_cache: Dict[str, Any] = {
    "plugins": None,
    "built_at": 0.0,
}


def _invalidate_external_plugin_cache() -> None:
    """Invalidate cached external plugin discovery results."""
    with _external_plugin_cache_lock:
        _external_plugin_cache["plugins"] = None
        _external_plugin_cache["built_at"] = 0.0

def get_ableton_connection():
    """Get or create a persistent Ableton connection (thread-safe, see _live_lock)."""
    with _live_lock:
        return _get_ableton_connection_locked()


def _get_ableton_connection_locked():
    global _ableton_connection
    
    if _ableton_connection is not None:
        try:
            # Test the connection with a simple ping
            # We'll try to send an empty message, which should fail if the connection is dead
            # but won't affect Ableton if it's alive
            _ableton_connection.sock.settimeout(1.0)
            _ableton_connection.sock.sendall(b'')
            return _ableton_connection
        except Exception as e:
            logger.warning(f"Existing connection is no longer valid: {str(e)}")
            try:
                _ableton_connection.disconnect()
            except:
                pass
            _ableton_connection = None
            _invalidate_external_plugin_cache()
    
    # Connection doesn't exist or is invalid, create a new one
    if _ableton_connection is None:
        # Try to connect up to 3 times with a short delay between attempts
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            try:
                logger.info(f"Connecting to Ableton (attempt {attempt}/{max_attempts})...")
                _ableton_connection = AbletonConnection(host="localhost", port=9877)
                if _ableton_connection.connect():
                    logger.info("Created new persistent connection to Ableton")
                    
                    # Validate connection with a simple command
                    try:
                        # Get session info as a test
                        _ableton_connection.send_command("get_session_info")
                        logger.info("Connection validated successfully")
                        return _ableton_connection
                    except Exception as e:
                        logger.error(f"Connection validation failed: {str(e)}")
                        _ableton_connection.disconnect()
                        _ableton_connection = None
                        _invalidate_external_plugin_cache()
                        # Continue to next attempt
                else:
                    _ableton_connection = None
            except Exception as e:
                logger.error(f"Connection attempt {attempt} failed: {str(e)}")
                if _ableton_connection:
                    _ableton_connection.disconnect()
                    _ableton_connection = None
                    _invalidate_external_plugin_cache()
            
            # Wait before trying again, but only if we have more attempts left
            if attempt < max_attempts:
                import time
                time.sleep(1.0)
        
        # If we get here, all connection attempts failed
        if _ableton_connection is None:
            logger.error("Failed to connect to Ableton after multiple attempts")
            raise Exception("Could not connect to Ableton. Make sure the Remote Script is running.")
    
    return _ableton_connection


# Core Tool endpoints

@mcp.tool()
def get_session_info(ctx: Context) -> str:
    """Get detailed information about the current Ableton session"""
    try:
        ableton = get_ableton_connection()
        result = ableton.send_command("get_session_info")
        return json.dumps(result, indent=2)
    except Exception as e:
        logger.error(f"Error getting session info from Ableton: {str(e)}")
        return f"Error getting session info: {str(e)}"

@mcp.tool()
def get_track_info(ctx: Context, track_index: Union[int, str]) -> str:
    """
    Get detailed information about a specific track in Ableton.

    Return tracks come after session tracks and report "is_return_track": true
    with no clip slots. "track_number" is the 1-based number to pass back to
    other tools; "index" is the Remote Script's 0-based index.

    Parameters:
    - track_index: Track number (1-based). Return tracks come after session tracks. Use "main" for the Main (master) track.
    """
    try:
        ableton = get_ableton_connection()
        ti = _track_ref(track_index)
        result = ableton.send_command("get_track_info", {"track_index": ti})
        return json.dumps(result, indent=2)
    except Exception as e:
        logger.error(f"Error getting track info from Ableton: {str(e)}")
        return f"Error getting track info: {str(e)}"

@mcp.tool()
def create_midi_track(ctx: Context, index: int = -1) -> str:
    """
    Create a new MIDI track in the Ableton session.
    
    Parameters:
    - index: The index to insert the track at (-1 = end of list)
    """
    try:
        ableton = get_ableton_connection()
        result = ableton.send_command("create_midi_track", {"index": index})
        return f"Created new MIDI track: {result.get('name', 'unknown')}"
    except Exception as e:
        logger.error(f"Error creating MIDI track: {str(e)}")
        return f"Error creating MIDI track: {str(e)}"


@mcp.tool()
def set_track_name(ctx: Context, track_index: int, name: str) -> str:
    """
    Set the name of a track.

    Parameters:
    - track_index: Track number (1-based). Return tracks come after session tracks.
    - name: The new name for the track.
    """
    try:
        ableton = get_ableton_connection()
        ti = _to_zero_based(track_index, "track_index")
        result = ableton.send_command("set_track_name", {"track_index": ti, "name": name})
        return f"Renamed track to: {result.get('name', name)}"
    except Exception as e:
        logger.error(f"Error setting track name: {str(e)}")
        return f"Error setting track name: {str(e)}"


@mcp.tool()
def get_track_volume(ctx: Context, track_index: Union[int, str]) -> str:
    """Get the current fader volume and panning for a track.

    Returns the raw normalized value, its min/max range, and the panning.
    Volume 0.85 = 0 dB unity gain. Use this before set_track_volume to
    understand the current state.

    Parameters:
    - track_index: Track number (1-based). Return tracks come after session tracks. Use "main" for the Main (master) track.
    """
    try:
        ableton = get_ableton_connection()
        ti = _track_ref(track_index)
        result = ableton.send_command("get_track_volume", {"track_index": ti})
        vol = result.get("volume", 0)
        pan = result.get("panning", 0)
        name = result.get("track_name", "?")
        vol_min = result.get("volume_min", 0)
        vol_max = result.get("volume_max", 1)
        # Live's own fader readout (e.g. "-3.2 dB"); never approximated here
        display = result.get("volume_display")
        display_str = f" (Live shows {display})" if display else ""
        pan_str = "center" if abs(pan) < 0.01 else (f"{abs(pan):.2f} {'L' if pan < 0 else 'R'}")
        return (
            f"Track '{name}':\n"
            f"  Volume: {vol:.4f} (range {vol_min:.2f}–{vol_max:.2f}){display_str}\n"
            f"  Panning: {pan:.4f} ({pan_str})\n"
            f"  Unity gain (0 dB) = 0.85"
        )
    except Exception as e:
        logger.error(f"Error getting track volume: {str(e)}")
        return f"Error getting track volume: {str(e)}"


@mcp.tool()
def set_track_volume(ctx: Context, track_index: Union[int, str], volume: float,
                     allow_above_0db: bool = False) -> str:
    """Set the mixer fader volume for a track directly.

    This controls the actual track fader, not any device parameter.

    Volume scale (normalized):
      0.0   = silence
      0.85  = 0 dB (unity gain, Ableton's default fader position)
      1.0   = maximum (~+6 dB)

    Parameters:
    - track_index: Track number (1-based). Return tracks come after session tracks. Use "main" for the Main (master) track.
    - volume: Normalized volume 0.0–1.0. Use 0.85 for unity (0 dB).
    - allow_above_0db: Studio rule: faders never go above 0 dB (add level with clip gain or a
      Utility instead). Values above 0.85 are refused unless the user explicitly asked for it.
    """
    try:
        if float(volume) > UNITY_FADER + 1e-6 and not allow_above_0db:
            return ("Not set: {0:.4f} is above 0 dB (0.85). Studio rule: faders stay at or below 0 dB; "
                    "add level with clip gain or a Utility device. Pass allow_above_0db=True only if "
                    "the user asked for it.").format(float(volume))
        ableton = get_ableton_connection()
        ti = _track_ref(track_index)
        result = ableton.send_command("set_track_volume", {
            "track_index": ti,
            "volume": volume,
        })
        name = result.get("track_name", "?")
        vol = result.get("volume", volume)
        # Live's own fader readout (e.g. "-3.2 dB"); never approximated here
        display = result.get("volume_display")
        display_str = f" (Live shows {display})" if display else ""
        return f"Set '{name}' fader to {vol:.4f}{display_str}"
    except Exception as e:
        logger.error(f"Error setting track volume: {str(e)}")
        return f"Error setting track volume: {str(e)}"


@mcp.tool()
def set_track_panning(ctx: Context, track_index: Union[int, str], panning: float) -> str:
    """Set the mixer panning for a track.

    Parameters:
    - track_index: Track number (1-based). Use "main" for the Main (master) track.
    - panning: -1.0 = full left, 0.0 = center, +1.0 = full right.
    """
    try:
        ableton = get_ableton_connection()
        ti = _track_ref(track_index)
        result = ableton.send_command("set_track_panning", {
            "track_index": ti,
            "panning": panning,
        })
        name = result.get("track_name", "?")
        pan = result.get("panning", panning)
        pan_str = "center" if abs(pan) < 0.01 else (f"{abs(pan):.2f} {'L' if pan < 0 else 'R'}")
        return f"Set '{name}' panning to {pan:.4f} ({pan_str})"
    except Exception as e:
        logger.error(f"Error setting track panning: {str(e)}")
        return f"Error setting track panning: {str(e)}"


@mcp.tool()
def get_track_sends(ctx: Context, track_index: Union[int, str]) -> str:
    """Read a track's send levels, one per return track (A, B, ...).

    Parameters:
    - track_index: Track number (1-based). Return tracks come after session tracks.
    """
    try:
        ableton = get_ableton_connection()
        result = ableton.send_command("get_track_sends", {"track_index": _track_ref(track_index)})
        sends = result.get("sends", [])
        if not sends:
            return "Track '{0}' has no sends (no return tracks).".format(result.get("track_name", "?"))
        lines = ["Sends on '{0}':".format(result.get("track_name", "?"))]
        for snd in sends:
            lines.append("  {0}. {1}: {2} (value {3:.4f})".format(
                snd["index"] + 1, snd.get("return_name") or "?", snd.get("display") or "?", snd.get("value", 0.0)))
        return "\n".join(lines)
    except Exception as e:
        logger.error(f"Error getting track sends: {str(e)}")
        return f"Error getting track sends: {str(e)}"


def _send_ref(send: Union[int, str], return_names: List[str]) -> int:
    """0-based send index from 1, "1", "A" (Live's return letter) or a return track's name."""
    text = str(send).strip()
    if text.isdigit():
        n = int(text)
        if n < 1:
            raise ValueError("send numbers are 1-based, got {0}".format(text))
        return n - 1
    if len(text) == 1 and text.isalpha():
        return ord(text.upper()) - ord("A")
    wanted = text.lower()
    for i, name in enumerate(return_names):
        bare = re.sub(r"^[A-Z]-", "", name or "")
        if (name or "").lower() == wanted or bare.lower() == wanted:
            return i
    raise ValueError("No return track matches send '{0}' (returns: {1})".format(
        text, ", ".join(return_names) or "none"))


@mcp.tool()
def set_track_send(ctx: Context, track_index: Union[int, str], send: str, value: float) -> str:
    """Set one send level on a track.

    Parameters:
    - track_index: Track number (1-based). Return tracks come after session tracks.
    - send: Which send: its number (1 = first return), Live's letter ("A"), or the return
      track's name ("A-Reverb" or "Reverb").
    - value: Normalized 0.0 (off, -inf dB) to 1.0 (0 dB, the send maximum). Check the
      result's dB readout; get_track_sends shows current values.
    """
    try:
        ableton = get_ableton_connection()
        ti = _track_ref(track_index)
        current = ableton.send_command("get_track_sends", {"track_index": ti})
        names = [snd.get("return_name") for snd in current.get("sends", [])]
        si = _send_ref(send, names)
        result = ableton.send_command("set_track_send", {"track_index": ti, "send_index": si, "value": value})
        return "Set send {0} ({1}) on '{2}' to {3} (value {4:.4f})".format(
            si + 1, result.get("return_name") or "?", result.get("track_name", "?"),
            result.get("display") or "?", result.get("value", value))
    except Exception as e:
        logger.error(f"Error setting track send: {str(e)}")
        return f"Error setting track send: {str(e)}"


_NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


def _pitch_name(pitch: int) -> str:
    """MIDI pitch to Live's note name (60 = C3)."""
    return "{0}{1}".format(_NOTE_NAMES[pitch % 12], pitch // 12 - 2)


@mcp.tool()
def get_clip_notes(ctx: Context, track_index: int, clip_index: int = 0,
                   arrangement_clip_index: int = 0, clip_name: str = "", max_notes: int = 500) -> str:
    """Read the MIDI notes in a clip.

    Give either a session clip (clip_index = slot number) or an arrangement clip
    (arrangement_clip_index, as listed by get_arrangement_info, or clip_name).

    Parameters:
    - track_index: Track number (1-based).
    - clip_index: Session clip slot (1-based). 0 = not a session clip.
    - arrangement_clip_index: Arrangement clip number on the track (1-based). 0 = not used.
    - clip_name: Arrangement clip name (alternative to arrangement_clip_index).
    - max_notes: Most notes to list (the rest are counted).

    Times are in beats from the clip start. Pitch names follow Live (60 = C3).
    """
    try:
        ableton = get_ableton_connection()
        ti = _to_zero_based(track_index, "track_index")
        if arrangement_clip_index > 0 or clip_name:
            params = {"track_index": ti, "arrangement": True,
                      "clip_index": _optional_to_zero_based(arrangement_clip_index, "arrangement_clip_index"),
                      "clip_name": clip_name or None}
        elif clip_index > 0:
            params = {"track_index": ti, "arrangement": False,
                      "clip_index": _to_zero_based(clip_index, "clip_index")}
        else:
            return "Give clip_index (session slot), arrangement_clip_index or clip_name."
        result = ableton.send_command("get_clip_notes", params)
        notes = result.get("notes", [])
        head = "'{0}' on '{1}': {2} note(s), length {3:g} beats".format(
            result.get("clip_name") or "(unnamed)", result.get("track_name", "?"), len(notes),
            result.get("length", 0.0))
        if result.get("start_time") is not None:
            head += ", starts at beat {0:g}".format(result["start_time"])
        lines = [head, "start | pitch | dur | vel" + (" | mute" if any(n.get("mute") for n in notes) else "")]
        for n in notes[:max(1, int(max_notes))]:
            lines.append("{0:g} | {1} ({2}) | {3:g} | {4:g}{5}".format(
                n["start"], _pitch_name(int(n["pitch"])), n["pitch"], n["duration"], n["velocity"],
                " | muted" if n.get("mute") else ""))
        if len(notes) > max_notes:
            lines.append("... {0} more not shown".format(len(notes) - max_notes))
        return "\n".join(lines)
    except Exception as e:
        logger.error(f"Error getting clip notes: {str(e)}")
        return f"Error getting clip notes: {str(e)}"


@mcp.tool()
def create_clip(ctx: Context, track_index: int, clip_index: int, length: float = 4.0) -> str:
    """
    Create a new MIDI clip in the specified track and clip slot.

    Parameters:
    - track_index: Track number (1-based).
    - clip_index: Clip slot number (1-based).
    - length: The length of the clip in beats (default: 4.0).
    """
    try:
        ableton = get_ableton_connection()
        ti = _to_zero_based(track_index, "track_index")
        ci = _to_zero_based(clip_index, "clip_index")
        result = ableton.send_command("create_clip", {
            "track_index": ti,
            "clip_index": ci,
            "length": length
        })
        return f"Created new clip at track {track_index}, slot {clip_index} with length {length} beats"
    except Exception as e:
        logger.error(f"Error creating clip: {str(e)}")
        return f"Error creating clip: {str(e)}"

@mcp.tool()
def add_notes_to_clip(
    ctx: Context,
    track_index: int,
    clip_index: int,
    notes: List[Dict[str, Union[int, float, bool]]]
) -> str:
    """
    Add MIDI notes to a clip.

    Parameters:
    - track_index: Track number (1-based).
    - clip_index: Clip slot number (1-based).
    - notes: List of note dictionaries, each with pitch, start_time, duration, velocity, and mute.
    """
    try:
        ableton = get_ableton_connection()
        ti = _to_zero_based(track_index, "track_index")
        ci = _to_zero_based(clip_index, "clip_index")
        result = ableton.send_command("add_notes_to_clip", {
            "track_index": ti,
            "clip_index": ci,
            "notes": notes
        })
        return f"Added {len(notes)} notes to clip at track {track_index}, slot {clip_index}"
    except Exception as e:
        logger.error(f"Error adding notes to clip: {str(e)}")
        return f"Error adding notes to clip: {str(e)}"

@mcp.tool()
def set_clip_name(ctx: Context, track_index: int, clip_index: int, name: str) -> str:
    """
    Set the name of a clip.

    Parameters:
    - track_index: Track number (1-based).
    - clip_index: Clip slot number (1-based).
    - name: The new name for the clip.
    """
    try:
        ableton = get_ableton_connection()
        ti = _to_zero_based(track_index, "track_index")
        ci = _to_zero_based(clip_index, "clip_index")
        result = ableton.send_command("set_clip_name", {
            "track_index": ti,
            "clip_index": ci,
            "name": name
        })
        return f"Renamed clip at track {track_index}, slot {clip_index} to '{name}'"
    except Exception as e:
        logger.error(f"Error setting clip name: {str(e)}")
        return f"Error setting clip name: {str(e)}"

@mcp.tool()
def set_tempo(ctx: Context, tempo: float) -> str:
    """
    Set the tempo of the Ableton session.
    
    Parameters:
    - tempo: The new tempo in BPM
    """
    try:
        ableton = get_ableton_connection()
        result = ableton.send_command("set_tempo", {"tempo": tempo})
        return f"Set tempo to {tempo} BPM"
    except Exception as e:
        logger.error(f"Error setting tempo: {str(e)}")
        return f"Error setting tempo: {str(e)}"


def _analyzer_move_note(result: Dict[str, Any]) -> str:
    """Sentence about keeping the MCP Mix Analyzer last after a load ("" when nothing moved)."""
    move = result.get("analyzer_move")
    order = result.get("devices_after") or []
    chain = " Chain now: {0}.".format(" > ".join(order)) if order else ""
    if move == "moved":
        return " Moved it in front of the MCP Mix Analyzer so the analyzer stays last." + chain
    if move and str(move).startswith("error"):
        return (" WARNING: it landed after the MCP Mix Analyzer and could not be moved ({0}); "
                "run analyzer_setup(replace=True) on this track.").format(move) + chain
    return ""


@mcp.tool()
def load_instrument_or_effect(ctx: Context, track_index: Union[int, str], uri: str) -> str:
    """
    Load an instrument or effect onto a track using its URI.

    Parameters:
    - track_index: Track number (1-based). Return tracks come after session tracks. Use "main" for the Main (master) track.
    - uri: The URI of the instrument or effect to load (e.g., 'query:Synths#Instrument%20Rack:Bass:FileId_5116').
    """
    try:
        ableton = get_ableton_connection()
        ti = _track_ref(track_index)
        result = ableton.send_command("load_browser_item", {
            "track_index": ti,
            "item_uri": uri
        })
        
        # Check if the instrument was loaded successfully
        if result.get("loaded", False):
            note = _analyzer_move_note(result)
            new_devices = result.get("new_devices", [])
            if new_devices:
                return f"Loaded instrument with URI '{uri}' on track {track_index}. New devices: {', '.join(new_devices)}." + note
            else:
                devices = result.get("devices_after", [])
                if devices:
                    return f"Loaded instrument with URI '{uri}' on track {track_index}. Devices on track: {', '.join(devices)}." + note
                return f"Loaded instrument with URI '{uri}' on track {track_index}." + note
        else:
            return f"Failed to load instrument with URI '{uri}'"
    except Exception as e:
        logger.error(f"Error loading instrument by URI: {str(e)}")
        return f"Error loading instrument by URI: {str(e)}"

@mcp.tool()
def fire_clip(ctx: Context, track_index: int, clip_index: int) -> str:
    """
    Start playing a clip.

    Parameters:
    - track_index: Track number (1-based).
    - clip_index: Clip slot number (1-based).
    """
    try:
        ableton = get_ableton_connection()
        ti = _to_zero_based(track_index, "track_index")
        ci = _to_zero_based(clip_index, "clip_index")
        result = ableton.send_command("fire_clip", {
            "track_index": ti,
            "clip_index": ci
        })
        return f"Started playing clip at track {track_index}, slot {clip_index}"
    except Exception as e:
        logger.error(f"Error firing clip: {str(e)}")
        return f"Error firing clip: {str(e)}"

@mcp.tool()
def stop_clip(ctx: Context, track_index: int, clip_index: int) -> str:
    """
    Stop playing a clip.

    Parameters:
    - track_index: Track number (1-based).
    - clip_index: Clip slot number (1-based).
    """
    try:
        ableton = get_ableton_connection()
        ti = _to_zero_based(track_index, "track_index")
        ci = _to_zero_based(clip_index, "clip_index")
        result = ableton.send_command("stop_clip", {
            "track_index": ti,
            "clip_index": ci
        })
        return f"Stopped clip at track {track_index}, slot {clip_index}"
    except Exception as e:
        logger.error(f"Error stopping clip: {str(e)}")
        return f"Error stopping clip: {str(e)}"

@mcp.tool()
def start_playback(ctx: Context, bar: int = 0, beat: float = -1.0) -> str:
    """Start playing the Ableton session.

    With no position it plays from where set_song_time last put the playhead (or, if
    nothing was set, from Live's start marker). Give bar (1-based) or beat (0-based) to
    start from that position in one step.
    """
    try:
        ableton = get_ableton_connection()
        if bar > 0 or beat >= 0:
            # Position first, as its own command: Live applies a new playhead position on
            # its next tick, and the Remote Script then starts from it.
            ableton.send_command("set_song_time", {"time": _convert_bar_to_beat(bar, max(beat, 0.0))})
        result = ableton.send_command("start_playback")
        if isinstance(result, dict) and result.get("time") is not None:
            num, denom = _get_time_signature()
            return "Started playback at bar {0} (beat {1:g})".format(
                beat_to_bar(result["time"], num, denom), result["time"])
        return "Started playback"
    except Exception as e:
        logger.error(f"Error starting playback: {str(e)}")
        return f"Error starting playback: {str(e)}"

@mcp.tool()
def stop_playback(ctx: Context) -> str:
    """Stop playing the Ableton session."""
    try:
        ableton = get_ableton_connection()
        result = ableton.send_command("stop_playback")
        return "Stopped playback"
    except Exception as e:
        logger.error(f"Error stopping playback: {str(e)}")
        return f"Error stopping playback: {str(e)}"

@mcp.tool()
def get_browser_tree(ctx: Context, category_type: str = "all") -> str:
    """
    Get a hierarchical tree of browser categories from Ableton.
    
    Parameters:
    - category_type: Type of categories to get ('all', 'instruments', 'sounds', 'drums', 'audio_effects', 'midi_effects')
    """
    try:
        ableton = get_ableton_connection()
        result = ableton.send_command("get_browser_tree", {
            "category_type": category_type
        })
        
        # Check if we got any categories
        if "available_categories" in result and len(result.get("categories", [])) == 0:
            available_cats = result.get("available_categories", [])
            return (f"No categories found for '{category_type}'. "
                   f"Available browser categories: {', '.join(available_cats)}")
        
        # Format the tree in a more readable way
        total_folders = result.get("total_folders", 0)
        formatted_output = f"Browser tree for '{category_type}' (showing {total_folders} folders):\n\n"
        
        def format_tree(item, indent=0):
            output = ""
            if item:
                prefix = "  " * indent
                name = item.get("name", "Unknown")
                path = item.get("path", "")
                has_more = item.get("has_more", False)
                
                # Add this item
                output += f"{prefix}• {name}"
                if path:
                    output += f" (path: {path})"
                if has_more:
                    output += " [...]"
                output += "\n"
                
                # Add children
                for child in item.get("children", []):
                    output += format_tree(child, indent + 1)
            return output
        
        # Format each category
        for category in result.get("categories", []):
            formatted_output += format_tree(category)
            formatted_output += "\n"
        
        return formatted_output
    except Exception as e:
        error_msg = str(e)
        if "Browser is not available" in error_msg:
            logger.error(f"Browser is not available in Ableton: {error_msg}")
            return f"Error: The Ableton browser is not available. Make sure Ableton Live is fully loaded and try again."
        elif "Could not access Live application" in error_msg:
            logger.error(f"Could not access Live application: {error_msg}")
            return f"Error: Could not access the Ableton Live application. Make sure Ableton Live is running and the Remote Script is loaded."
        else:
            logger.error(f"Error getting browser tree: {error_msg}")
            return f"Error getting browser tree: {error_msg}"

@mcp.tool()
def get_browser_items_at_path(ctx: Context, path: str) -> str:
    """
    Get browser items at a specific path in Ableton's browser.
    
    Parameters:
    - path: Path in the format "category/folder/subfolder"
            where category is one of the available browser categories in Ableton
    """
    try:
        ableton = get_ableton_connection()
        result = ableton.send_command("get_browser_items_at_path", {
            "path": path
        })
        
        # Check if there was an error with available categories
        if "error" in result and "available_categories" in result:
            error = result.get("error", "")
            available_cats = result.get("available_categories", [])
            return (f"Error: {error}\n"
                   f"Available browser categories: {', '.join(available_cats)}")
        
        return json.dumps(result, indent=2)
    except Exception as e:
        error_msg = str(e)
        if "Browser is not available" in error_msg:
            logger.error(f"Browser is not available in Ableton: {error_msg}")
            return f"Error: The Ableton browser is not available. Make sure Ableton Live is fully loaded and try again."
        elif "Could not access Live application" in error_msg:
            logger.error(f"Could not access Live application: {error_msg}")
            return f"Error: Could not access the Ableton Live application. Make sure Ableton Live is running and the Remote Script is loaded."
        elif "Unknown or unavailable category" in error_msg:
            logger.error(f"Invalid browser category: {error_msg}")
            return f"Error: {error_msg}. Please check the available categories using get_browser_tree."
        elif "Path part" in error_msg and "not found" in error_msg:
            logger.error(f"Path not found: {error_msg}")
            return f"Error: {error_msg}. Please check the path and try again."
        else:
            logger.error(f"Error getting browser items at path: {error_msg}")
            return f"Error getting browser items at path: {error_msg}"


def _normalize_plugin_search_text(value: str) -> str:
    """Normalize plugin names/queries for tolerant matching."""
    if not value:
        return ""
    cleaned = re.sub(r"[\s\-_]+", " ", value.strip().lower())
    return re.sub(r"\s+", " ", cleaned)


def _plugin_match_score(plugin_name: str, query: str) -> int:
    """Compute a rough match score for plugin name search."""
    normalized_name = _normalize_plugin_search_text(plugin_name)
    normalized_query = _normalize_plugin_search_text(query)

    if not normalized_query:
        return 1
    if normalized_name == normalized_query:
        return 1000  # exact match
    if normalized_name.startswith(normalized_query):
        return 900  # strong prefix match

    query_tokens = [t for t in normalized_query.split(" ") if t]
    if query_tokens and all(token in normalized_name for token in query_tokens):
        # token coverage, weighted by total query token length
        return 700 + sum(len(t) for t in query_tokens)

    if normalized_query in normalized_name:
        return 600 + len(normalized_query)  # simple substring match

    return 0


# Preferred plugin formats when the same plugin appears more than once in Live's
# browser (lower index wins). VST3 first: it exposes the full parameter list.
_PLUGIN_FORMAT_PREFERENCE = ["VST3", "AUv2", "VST", "AUv3"]


def _plugin_identity_from_path(path: str) -> Dict[str, str]:
    """Derive format and vendor from a browser path like 'plugins/VST3/FabFilter/Pro-Q 4'."""
    parts = [p for p in (path or "").split("/") if p]
    fmt = parts[1] if len(parts) >= 3 else ""
    vendor = parts[2] if len(parts) >= 4 else ""
    return {"format": fmt, "vendor": vendor}


def _plugin_format_rank(plugin: Dict[str, Any]) -> int:
    fmt = plugin.get("format", "")
    try:
        return _PLUGIN_FORMAT_PREFERENCE.index(fmt)
    except ValueError:
        return len(_PLUGIN_FORMAT_PREFERENCE)


def _plugin_query_score(plugin: Dict[str, Any], query: str) -> int:
    """Score a plugin against a query using its name, then 'vendor name', then vendor alone."""
    name = plugin.get("name", "")
    vendor = plugin.get("vendor", "")
    best = _plugin_match_score(name, query)
    if vendor:
        best = max(best, _plugin_match_score("{0} {1}".format(vendor, name), query) - 1)
        norm_vendor = _normalize_plugin_search_text(vendor)
        norm_query = _normalize_plugin_search_text(query)
        if norm_query and (norm_vendor == norm_query or norm_vendor.startswith(norm_query)):
            best = max(best, 500)  # vendor-only query lists that vendor's plugins
    return best


def _plugin_sort_key(score: int, plugin: Dict[str, Any]):
    return (
        -score,
        _plugin_format_rank(plugin),
        _normalize_plugin_search_text(plugin.get("vendor", "")),
        _normalize_plugin_search_text(plugin.get("name", "")),
    )


def _dedupe_plugin_formats(plugins: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Keep one entry per (vendor, name), preferring the best format."""
    best: Dict[tuple, Dict[str, Any]] = {}
    for plugin in plugins:
        key = (
            _normalize_plugin_search_text(plugin.get("vendor", "")),
            _normalize_plugin_search_text(plugin.get("name", "")),
        )
        current = best.get(key)
        if current is None or _plugin_format_rank(plugin) < _plugin_format_rank(current):
            best[key] = plugin
    return list(best.values())


def _collect_external_plugins_from_root(
    ableton: AbletonConnection,
    root_path: str,
    max_depth: int = 8,
    max_visited_paths: int = 2000,
) -> List[Dict[str, Any]]:
    """Recursively walk a browser root path and collect loadable plugin items."""
    stack: List[tuple[str, int]] = [(root_path, 0)]
    visited: set[str] = set()
    plugins: List[Dict[str, Any]] = []

    while stack:
        current_path, depth = stack.pop()
        if current_path in visited:
            continue
        visited.add(current_path)

        if len(visited) > max_visited_paths:
            raise RuntimeError(
                "Plugin traversal exceeded safety limit ({0} paths).".format(max_visited_paths)
            )

        result = ableton.send_command("get_browser_items_at_path", {"path": current_path})
        if "error" in result:
            # Root errors matter; deeper path misses are expected from stale paths.
            if depth == 0:
                raise ValueError(result.get("error", "Unknown browser root error"))
            continue

        items = result.get("items", [])
        for item in items:
            name = (item.get("name") or "").strip()
            if not name:
                continue

            child_path = "{0}/{1}".format(current_path, name)
            is_folder = bool(item.get("is_folder", False))
            is_loadable = bool(item.get("is_loadable", False))
            uri = item.get("uri")

            if is_loadable and uri:
                identity = _plugin_identity_from_path(child_path)
                plugins.append({
                    "name": name,
                    "uri": uri,
                    "path": child_path,
                    "is_device": bool(item.get("is_device", False)),
                    "root": root_path,
                    "format": identity["format"],
                    "vendor": identity["vendor"],
                })

            if is_folder and depth < max_depth:
                stack.append((child_path, depth + 1))

    return plugins


def _discover_external_plugins(ableton: AbletonConnection) -> List[Dict[str, Any]]:
    """Discover loadable external plugins from common browser roots."""
    # Include aliases to survive differences in browser category naming.
    candidate_roots = ["plugins", "vst3", "vst2", "au", "plug-ins"]
    discovered_any_root = False
    errors: List[str] = []

    for root in candidate_roots:
        try:
            found = _collect_external_plugins_from_root(ableton, root_path=root)
            discovered_any_root = True
            if not found:
                continue

            # First successful non-empty root is enough; aliases can point to the same tree
            # and rescanning them is expensive.
            found.sort(key=lambda p: _normalize_plugin_search_text(p.get("name", "")))
            return found
        except Exception as e:
            errors.append("{0}: {1}".format(root, str(e)))

    if discovered_any_root:
        return []

    raise ValueError(
        "Could not discover external plugins. Tried roots: {0}. Last errors: {1}".format(
            ", ".join(candidate_roots),
            " | ".join(errors) if errors else "none",
        )
    )


def _get_cached_external_plugins(
    ableton: AbletonConnection,
    force_refresh: bool = False,
) -> List[Dict[str, Any]]:
    """Get external plugins using a short-lived cache to avoid repeated deep scans."""
    now = time.monotonic()
    with _external_plugin_cache_lock:
        cached_plugins = _external_plugin_cache.get("plugins")
        built_at = float(_external_plugin_cache.get("built_at", 0.0) or 0.0)
        if (
            not force_refresh
            and cached_plugins is not None
            and (now - built_at) <= _EXTERNAL_PLUGIN_CACHE_TTL_SECONDS
        ):
            return list(cached_plugins)

    discovered = _discover_external_plugins(ableton)
    with _external_plugin_cache_lock:
        _external_plugin_cache["plugins"] = list(discovered)
        _external_plugin_cache["built_at"] = time.monotonic()
    return discovered


@mcp.tool()
def list_external_plugins(
    ctx: Context,
    query: str = "",
    max_results: int = 50,
    refresh_cache: bool = False,
    include_duplicates: bool = False,
    summary: bool = False,
) -> str:
    """List external plugins (VST3/AU/VST) that Live's browser exposes.

    Matches plugin names and vendor folders, so "FabFilter", "Soundtoys" or
    "Kilohearts" list everything from that vendor. Only plugins Live itself has
    scanned appear; if one is missing, rescan in Live (Preferences > Plug-ins).

    Parameters:
    - query: Optional case-insensitive search (plugin name and/or vendor).
    - max_results: Maximum number of plugins to display.
    - refresh_cache: If True, re-read Live's browser instead of using the cache.
    - include_duplicates: If True, show every format copy (VST3, AUv2, ...) of a plugin.
      By default only the preferred format per plugin is shown (VST3 first).
    - summary: If True, show plugin counts per vendor instead of a plugin list.
    """
    try:
        ableton = get_ableton_connection()
        plugins = _get_cached_external_plugins(ableton, force_refresh=refresh_cache)
        if not include_duplicates:
            plugins = _dedupe_plugin_formats(plugins)

        if query:
            scored = []
            for plugin in plugins:
                score = _plugin_query_score(plugin, query)
                if score > 0:
                    scored.append((score, plugin))
            scored.sort(key=lambda x: _plugin_sort_key(x[0], x[1]))
            filtered = [item for _, item in scored]
        else:
            filtered = sorted(plugins, key=lambda p: _plugin_sort_key(0, p))

        if not filtered:
            if query:
                return (
                    "No external plugins matched query '{0}'. If it is installed, Live may "
                    "not have scanned it yet (Preferences > Plug-ins > Rescan)."
                ).format(query)
            return "No external plugins were discovered."

        if summary:
            counts: Dict[str, int] = {}
            for plugin in filtered:
                key = plugin.get("vendor") or "(no vendor folder)"
                counts[key] = counts.get(key, 0) + 1
            lines = ["External plugins by vendor: {0} plugins, {1} vendors".format(
                len(filtered), len(counts)), ""]
            for vendor in sorted(counts, key=lambda v: v.lower()):
                lines.append("  {0}: {1}".format(vendor, counts[vendor]))
            return "\n".join(lines)

        max_results = max(1, int(max_results))
        shown = filtered[:max_results]
        lines = [
            "External plugins discovered: {0} total, showing {1}".format(len(filtered), len(shown)),
            "",
        ]
        for idx, plugin in enumerate(shown, start=1):
            vendor = plugin.get("vendor", "")
            fmt = plugin.get("format", "")
            tag = " [{0}]".format(fmt) if fmt else ""
            lines.append(
                "  {0}. {1}{2}{3} (path: {4})".format(
                    idx,
                    "{0} - ".format(vendor) if vendor else "",
                    plugin.get("name", "Unknown"),
                    tag,
                    plugin.get("path", "?"),
                )
            )

        if len(filtered) > len(shown):
            lines.append("")
            lines.append(
                "Use max_results={0} (or a tighter query) to see more.".format(len(filtered))
            )
        return "\n".join(lines)
    except Exception as e:
        logger.error(f"Error listing external plugins: {str(e)}")
        return f"Error listing external plugins: {str(e)}"


@mcp.tool()
def load_external_plugin(
    ctx: Context,
    track_index: Union[int, str],
    plugin_name: str,
    exact_match: bool = False,
    refresh_cache: bool = False,
) -> str:
    """Load an external plugin onto a track by plugin name (no URI required).

    Parameters:
    - track_index: Track number (1-based). Return tracks come after session tracks. Use "main" for the Main (master) track.
    - plugin_name: Plugin name to match (e.g., "FabFilter Pro-Q 3").
    - exact_match: If True, require exact normalized name match.
    - refresh_cache: If True, force a rescan before matching.
    """
    try:
        if not plugin_name or not plugin_name.strip():
            return "Error: plugin_name is required."

        ableton = get_ableton_connection()
        ti = _track_ref(track_index)
        plugins = _get_cached_external_plugins(ableton, force_refresh=refresh_cache)

        plugins = _dedupe_plugin_formats(plugins)
        scored = []
        for plugin in plugins:
            score = _plugin_query_score(plugin, plugin_name)
            if exact_match and score < 1000:
                continue
            if score > 0:
                scored.append((score, plugin))

        scored.sort(key=lambda x: _plugin_sort_key(x[0], x[1]))
        if not scored:
            return (
                "No external plugin matched '{0}'. Try list_external_plugins(query='{0}') "
                "to inspect candidates."
            ).format(plugin_name)

        top_score = scored[0][0]
        top_plugins = [plugin for score, plugin in scored if score == top_score]

        # For non-exact lookup, avoid guessing when multiple strongest candidates exist.
        if len(top_plugins) > 1 and top_score < 1000:
            options = ", ".join(
                "{0} - {1}".format(p.get("vendor", ""), p.get("name", "?")) if p.get("vendor")
                else p.get("name", "?")
                for p in top_plugins[:5]
            )
            return (
                "Multiple plugins match '{0}': {1}. "
                "Please be more specific or set exact_match=True."
            ).format(plugin_name, options)

        chosen = top_plugins[0]
        result = ableton.send_command("load_browser_item", {
            "track_index": ti,
            "item_uri": chosen.get("uri"),
        })

        if result.get("loaded", False):
            return (
                "Loaded external plugin '{0}' on track {1} (matched '{2}')."
            ).format(chosen.get("name", "?"), track_index, plugin_name) + _analyzer_move_note(result)
        return "Failed to load external plugin '{0}'.".format(chosen.get("name", "?"))
    except Exception as e:
        logger.error(f"Error loading external plugin: {str(e)}")
        return f"Error loading external plugin: {str(e)}"


# --- Session snapshots ---


def _snapshot_params(result: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [
        {
            "index": p["index"],
            "name": p["name"],
            "value": p.get("value"),
            "display_value": p.get("display_value"),
            "is_enabled": p.get("is_enabled", True),
        }
        for p in result.get("parameters", [])
    ]


def _walk_chain_tree(chains: List[Dict[str, Any]]):
    """Every device in a get_chain_info tree, depth first (nested racks included)."""
    for c in chains:
        for d in c.get("devices", []):
            yield d
            for inner in _walk_chain_tree(d.get("chains", [])):
                yield inner


def _capture_rack_devices(ableton: AbletonConnection, idx: int,
                          devices: List[Dict[str, Any]]) -> List[Dict[str, Any]] | None:
    """Parameters of every device inside the track's racks, keyed by device path.

    Returns None when the rack contents could not be read by path (for example
    Live still runs a Remote Script without device_path support), so the
    snapshot records nothing rather than wrong devices.
    """
    out: List[Dict[str, Any]] = []
    for dev in devices:
        if dev.get("type") not in ("rack", "drum_machine"):
            continue
        try:
            tree = ableton.send_command("get_chain_info", {
                "track_index": idx, "device_index": dev["index"], "chain_index": None})
            for d in _walk_chain_tree(tree.get("chains", [])):
                if not d.get("path"):
                    return None
                params = ableton.send_command(
                    "get_device_parameters", dict(_device_ref(idx, d["path"]), show_all=True))
                out.append({
                    "path": d["path"],
                    "name": d.get("name"),
                    "class_name": d.get("class_name"),
                    "type": d.get("type"),
                    "parameters": _snapshot_params(params),
                })
        except Exception as e:
            logger.warning(f"Snapshot: could not read rack contents on track {idx + 1}: {e}")
            return None
    return out


def _capture_session_state(ableton: AbletonConnection) -> Dict[str, Any]:
    """Read tracks, devices (including inside racks) and parameters from Live."""
    session = ableton.send_command("get_session_info")
    total = int(session.get("track_count", 0)) + int(session.get("return_track_count", 0))
    tracks: List[Dict[str, Any]] = []
    for idx in range(total):
        info = ableton.send_command("get_track_info", {"track_index": idx})
        devices = []
        for dev in info.get("devices", []):
            params = ableton.send_command("get_device_parameters", {
                "track_index": idx,
                "device_index": dev["index"],
                "show_all": True,
            })
            devices.append({
                "index": dev["index"],
                "name": dev.get("name"),
                "class_name": dev.get("class_name"),
                "type": dev.get("type"),
                "parameters": _snapshot_params(params),
            })
        track = {
            "index": info.get("index", idx),
            "track_number": info.get("track_number", idx + 1),
            "name": info.get("name"),
            "is_return_track": bool(info.get("is_return_track", False)),
            "is_audio_track": info.get("is_audio_track"),
            "is_midi_track": info.get("is_midi_track"),
            "is_group_track": info.get("is_group_track"),
            "mute": info.get("mute"),
            "solo": info.get("solo"),
            "arm": info.get("arm"),
            "volume": info.get("volume"),
            "panning": info.get("panning"),
            "devices": devices,
        }
        rack_devices = _capture_rack_devices(ableton, idx, info.get("devices", []))
        if rack_devices is not None:
            track["rack_devices"] = rack_devices
        tracks.append(track)
    try:
        cues = ableton.send_command("get_cue_points").get("cue_points", [])
    except Exception:
        cues = []
    return {"session": session, "tracks": tracks, "cue_points": cues}


def _snapshot_directory(ableton: AbletonConnection, snaps) -> Any:
    session = ableton.send_command("get_session_info")
    return snaps.snapshot_dir_for(session.get("file_path"))


@mcp.tool()
def save_snapshot(ctx: Context, label: str, note: str = "") -> str:
    """Save a snapshot of the session to a snapshots/ folder next to the saved set.

    Records tempo, every track's name/volume/pan/mute/solo/arm, each device chain
    and all plugin parameter values (with Live's display strings), including devices
    inside racks and nested racks (by device path, e.g. "1.1.5"), and cue points.
    Not captured: audio, clips, automation, routing, colors. Unsaved sets fall back
    to ~/Music/Ableton/mcp_snapshots/_unsaved.

    Parameters:
    - label: Short name for the snapshot (stored as snake_case).
    - note: Optional free-text note stored with it.
    """
    try:
        snaps = _import_snapshots()
        ableton = get_ableton_connection()
        state = _capture_session_state(ableton)
        data = snaps.build_snapshot(label, note, state["session"], state["tracks"], state["cue_points"])
        directory = snaps.snapshot_dir_for(state["session"].get("file_path"))
        path = snaps.write_snapshot(directory, data, label)
        n_dev = sum(len(t["devices"]) for t in state["tracks"])
        n_rack = sum(len(t.get("rack_devices", [])) for t in state["tracks"])
        n_par = sum(len(d["parameters"]) for t in state["tracks"]
                    for d in t["devices"] + t.get("rack_devices", []))
        missed = [t["name"] for t in state["tracks"] if "rack_devices" not in t]
        where = "next to your set" if state["session"].get("file_path") else "in the fallback folder (set is unsaved)"
        msg = (
            "Saved snapshot {0}\n  Location: {1} ({2})\n"
            "  Captured: {3} tracks, {4} devices, {5} parameters, {6} cue points"
        ).format(path.name, path.parent, where, len(state["tracks"]), n_dev, n_par, len(state["cue_points"]))
        if n_rack:
            msg += "\n  Inside racks: {0} devices (included above as parameters)".format(n_rack)
        if missed:
            msg += "\n  Rack contents not captured on: {0}".format(", ".join(missed[:10]))
        return msg
    except Exception as e:
        logger.error(f"Error saving snapshot: {str(e)}")
        return f"Error saving snapshot: {str(e)}"


@mcp.tool()
def list_snapshots(ctx: Context) -> str:
    """List snapshots saved for the open set, newest last."""
    try:
        snaps = _import_snapshots()
        ableton = get_ableton_connection()
        directory = _snapshot_directory(ableton, snaps)
        files = snaps.list_snapshot_files(directory)
        if not files:
            return "No snapshots yet in {0}".format(directory)
        lines = ["Snapshots in {0}:".format(directory)]
        for f in files:
            try:
                data = snaps.load_snapshot(f)
                note = " - {0}".format(data["note"]) if data.get("note") else ""
                lines.append("  {0}  ({1} tracks){2}".format(f.name, len(data["tracks"]), note))
            except Exception:
                lines.append("  {0}  (unreadable)".format(f.name))
        return "\n".join(lines)
    except Exception as e:
        logger.error(f"Error listing snapshots: {str(e)}")
        return f"Error listing snapshots: {str(e)}"


@mcp.tool()
def compare_snapshot(ctx: Context, name: str = "latest", max_lines: int = 60) -> str:
    """Show what changed in the session since a snapshot (read-only).

    Parameters:
    - name: Snapshot file name, a unique part of it, or "latest".
    - max_lines: Maximum number of differences to show.
    """
    try:
        snaps = _import_snapshots()
        ableton = get_ableton_connection()
        directory = _snapshot_directory(ableton, snaps)
        path = snaps.find_snapshot(directory, name)
        old = snaps.load_snapshot(path)
        new = _capture_session_state(ableton)
        diff = snaps.diff_state(old, {"session": new["session"], "tracks": new["tracks"]})
        if not diff:
            return "No differences from {0}.".format(path.name)
        shown = diff[:max(1, int(max_lines))]
        lines = ["{0} difference(s) from {1}:".format(len(diff), path.name)] + ["  " + d for d in shown]
        if len(diff) > len(shown):
            lines.append("  ... {0} more (raise max_lines)".format(len(diff) - len(shown)))
        return "\n".join(lines)
    except Exception as e:
        logger.error(f"Error comparing snapshot: {str(e)}")
        return f"Error comparing snapshot: {str(e)}"


@mcp.tool()
def restore_snapshot(ctx: Context, name: str = "latest", apply: bool = False, max_lines: int = 60) -> str:
    """Restore names, volume, pan and plugin parameters (also inside racks) from a snapshot.

    Dry run by default: lists what would change and changes nothing. Pass apply=True
    to make the changes. Tip: save_snapshot first so the restore itself can be undone.
    Mute/solo/arm, device chain changes, routing and automation are not restored;
    anything skipped is listed.

    Parameters:
    - name: Snapshot file name, a unique part of it, or "latest".
    - apply: If True, apply the changes; otherwise only preview them.
    - max_lines: Maximum number of planned changes to show.
    """
    try:
        snaps = _import_snapshots()
        ableton = get_ableton_connection()
        directory = _snapshot_directory(ableton, snaps)
        path = snaps.find_snapshot(directory, name)
        snap = snaps.load_snapshot(path)
        current = _capture_session_state(ableton)
        ops, skipped = snaps.plan_restore(snap, {"session": current["session"], "tracks": current["tracks"]})

        lines = []
        if not apply:
            lines.append("DRY RUN - nothing changed. {0} change(s) planned from {1}:".format(len(ops), path.name))
            shown = ops[:max(1, int(max_lines))]
            lines.extend("  " + o["describe"] for o in shown)
            if len(ops) > len(shown):
                lines.append("  ... {0} more (raise max_lines)".format(len(ops) - len(shown)))
        else:
            done, failed = 0, []
            for o in ops:
                try:
                    ti = o["track_number"] - 1
                    if o["op"] == "set_track_name":
                        ableton.send_command("set_track_name", {"track_index": ti, "name": o["name"]})
                    elif o["op"] == "set_track_volume":
                        ableton.send_command("set_track_volume", {"track_index": ti, "volume": o["value"]})
                    elif o["op"] == "set_track_panning":
                        ableton.send_command("set_track_panning", {"track_index": ti, "panning": o["value"]})
                    elif o["op"] == "set_device_parameter" and o.get("device_path"):
                        ableton.send_command("set_device_parameter", dict(
                            _device_ref(ti, o["device_path"]),
                            parameter_name=None,
                            parameter_index=o["parameter_index"],
                            value=o["value"],
                        ))
                    elif o["op"] == "set_device_parameter":
                        ableton.send_command("set_device_parameter", {
                            "track_index": ti,
                            "device_index": o["device_number"] - 1,
                            "chain_index": None,
                            "parameter_name": None,
                            "parameter_index": o["parameter_index"],
                            "value": o["value"],
                        })
                    done += 1
                except Exception as op_err:
                    failed.append("{0} ({1})".format(o["describe"], op_err))
            lines.append("Applied {0} of {1} change(s) from {2}.".format(done, len(ops), path.name))
            lines.extend("  FAILED: " + f for f in failed[:20])
        if skipped:
            lines.append("Skipped:")
            lines.extend("  " + s_ for s_ in skipped[:30])
        return "\n".join(lines)
    except Exception as e:
        logger.error(f"Error restoring snapshot: {str(e)}")
        return f"Error restoring snapshot: {str(e)}"


# --- Session hygiene ---


def _merge_arrangement_counts(ableton, tracks):
    """Fill in arrangement_clip_count on session tracks that lack it.

    An older Remote Script's get_track_info does not report arrangement clips, so
    one get_arrangement_info call fills them in. If that fails the count stays
    missing, which the hygiene module treats as unknown (never as empty).
    """
    missing = [t for t in tracks
               if not t.get("is_return_track") and not t.get("is_group_track")
               and t.get("arrangement_clip_count") is None]
    if not missing:
        return tracks
    try:
        arr = ableton.send_command("get_arrangement_info", {"track_index": -1})
        counts = {int(t["index"]): int(t.get("clip_count", len(t.get("arrangement_clips", []))))
                  for t in arr.get("tracks", [])}
    except Exception as e:
        logger.warning("Could not read arrangement clips for hygiene: %s", e)
        return tracks
    for t in missing:
        idx = t.get("index", t.get("track_number", 0) - 1)
        if idx in counts:
            t["arrangement_clip_count"] = counts[idx]
    return tracks


@mcp.tool()
def session_hygiene(ctx: Context, apply: bool = False, extra_acronyms: str = "") -> str:
    """Check the session against the studio naming rules and housekeeping basics.

    Preview by default (changes nothing). With apply=True it first saves a
    "pre_hygiene" snapshot, then renames tracks that break the naming rules.

    Checks: names must be snake_case (letters, digits, underscores; spaces, hyphens
    and special characters become underscores) with known hardware acronyms in caps
    (OPXY, DFAM, P12, MPC, ZOIA, ...). Flags, without changing anything: Live default
    names (e.g. 5-MIDI), names that would collide, solo/armed/muted tracks, and empty
    tracks (no devices, no session clips and no arrangement clips; group and return
    tracks are never called empty). Return tracks keep Live's A-/B- prefix.

    Parameters:
    - apply: If True, save a snapshot then apply the renames; otherwise preview only.
    - extra_acronyms: Comma-separated extra acronyms to keep uppercase (e.g. "OB6,TB303").
    """
    try:
        hyg = _import_hygiene()
        ableton = get_ableton_connection()
        session = ableton.send_command("get_session_info")
        total = int(session.get("track_count", 0)) + int(session.get("return_track_count", 0))
        tracks = [ableton.send_command("get_track_info", {"track_index": i}) for i in range(total)]
        _merge_arrangement_counts(ableton, tracks)
        acronyms = hyg.acronym_set(hyg.parse_acronyms(extra_acronyms))
        result = hyg.analyze_session(tracks, acronyms)
        if not apply:
            return hyg.format_report(result)

        snapshot_note = ""
        if result["renames"]:
            snaps = _import_snapshots()
            state = _capture_session_state(ableton)
            data = snaps.build_snapshot("pre_hygiene", "Saved automatically before session_hygiene",
                                        state["session"], state["tracks"], state["cue_points"])
            directory = snaps.snapshot_dir_for(state["session"].get("file_path"))
            path = snaps.write_snapshot(directory, data, "pre_hygiene")
            snapshot_note = "Saved snapshot {0} first.\n".format(path.name)

        done = []
        failures = []
        for r in result["renames"]:
            try:
                ableton.send_command("set_track_name", {"track_index": r["track_number"] - 1, "name": r["new"]})
                done.append(r)
            except Exception as e:
                failures.append("Track {0}: {1}".format(r["track_number"], e))
        applied_result = dict(result)
        applied_result["renames"] = done
        # Show flags under the names the tracks now have
        new_names = {r["track_number"]: r["display"] for r in done}
        applied_result["flags"] = [
            dict(f, name=new_names.get(f["track_number"], f["name"])) for f in result["flags"]
        ]
        report = hyg.format_report(applied_result, applied={"count": len(done)})
        if failures:
            report += "\nFAILED:\n  " + "\n  ".join(failures)
        return snapshot_note + report
    except Exception as e:
        logger.error(f"Error running session hygiene: {str(e)}")
        return f"Error running session hygiene: {str(e)}"


# --- Mix check ---


def _mixcheck_intent_path(mc) -> Any:
    ableton = get_ableton_connection()
    session = ableton.send_command("get_session_info")
    return mc.intent_path_for(session.get("file_path"))


@mcp.tool()
def analyze_stems(
    ctx: Context,
    stems_dir: str = "",
    cleanup: Union[bool, None] = None,
    show_accepted: bool = False,
) -> str:
    """Analyze exported stems and suggest EQ, compression, gain staging and stereo fixes.

    Export first: File > Export Audio/Video with "All Individual Tracks" (WAV). Export into
    the scratch folder (mixcheck/stems next to your set, shown if you call this with no
    folder), then call this. Measures level/headroom, octave-band balance, resonances,
    dynamics and stereo behaviour per stem, then flags problems with concrete settings.
    Studio rules: drums forward, kick and snare mono, bass mono under ~120 Hz. Stems are
    post-fader, so levels reflect the current balance. Needs numpy in the server's environment.

    Anything you marked intentional with mixcheck_accept is left out of the report.

    Cleanup: the stems that were analyzed are deleted afterwards when they are in the scratch
    folder, so exports do not pile up. Other folders (for example final stems for Mixbus) are
    never touched unless cleanup=True. Files that could not be read are always kept.

    Parameters:
    - stems_dir: Folder with the exported .wav stems. Leave empty to use the scratch folder.
    - cleanup: None (default) = delete analyzed stems only if in the scratch folder;
      True = delete them in any folder; False = never delete.
    - show_accepted: If True, also show the flags you marked as intentional.
    """
    try:
        mc = _import_mixcheck()
        ma = _import_mixanalysis()
        ableton = get_ableton_connection()
        set_path = ableton.send_command("get_session_info").get("file_path")
        scratch = mc.scratch_stems_dir(set_path)

        folder = Path(stems_dir).expanduser() if stems_dir else scratch
        if not stems_dir:
            scratch.mkdir(parents=True, exist_ok=True)
        if not folder.is_dir():
            return "Error: '{0}' is not a folder.".format(stems_dir)
        if not list(folder.glob("*.wav")):
            return ("No .wav stems found in {0}. Export with File > Export Audio/Video (WAV, All Individual "
                    "Tracks){1}.").format(folder, " into this folder" if folder == scratch else "")

        stems = ma.analyze_folder(folder)
        intent = mc.load_intent(mc.intent_path_for(set_path))
        findings, hidden, roles = mc.build_report(stems, intent.get("roles"), intent, show_accepted)
        report = mc.format_report(stems, findings, hidden, roles)

        in_scratch = mc.is_scratch_dir(folder, set_path)
        do_cleanup = in_scratch if cleanup is None else bool(cleanup)
        if do_cleanup and not in_scratch and not mc.is_safe_cleanup_folder(folder):
            return report + "\n\nCleanup skipped: refusing to delete from {0}.".format(folder)
        if do_cleanup:
            removed, failed = [], []
            for f in mc.stems_to_cleanup(folder, stems):
                try:
                    f.unlink()
                    removed.append(f.name)
                except OSError as e:
                    failed.append("{0} ({1})".format(f.name, e))
            kept = len(stems) - len(removed)
            report += "\n\nCleaned up: deleted {0} analyzed stem(s) from {1}".format(len(removed), folder)
            if kept:
                report += "; kept {0} file(s) that could not be analyzed or removed".format(kept)
            if failed:
                report += "\nCould not delete: " + ", ".join(failed)
        else:
            report += "\n\nStems left in {0} (no cleanup).".format(folder)
        return report
    except Exception as e:
        logger.error(f"Error analyzing stems: {str(e)}")
        return f"Error analyzing stems: {str(e)}"


@mcp.tool()
def analyzer_listen(ctx: Context, seconds: float = 2.0, port: int = 0) -> str:
    """Listen for live analysis from "MCP Mix Analyzer" Max for Live devices and summarize it.

    Play the section you want to check first, then call this. Each device reports octave-band
    levels, mid/side level and peak, tagged with its "Track ID" parameter. Returns one summary
    per Track ID (mean levels, side-minus-mid, correlation, peak). `port` 0 = default (9879).
    While analyze_song is running it owns the default port, so this refuses unless you give
    another port.
    """
    try:
        busy = _song_job_busy_message()
        if busy and not port:
            return busy
        link = _import_analyzer_link()
        result = link.listen(max(0.5, min(float(seconds), 30.0)), port or link.DEFAULT_PORT)
        if "error" in result:
            return result["error"]
        if not result["frames"]:
            hint = ""
            if result["unparsed"]:
                hint = " %d packet(s) arrived but were not understood; first bytes (hex): %s" % (
                    result["unparsed"], ", ".join(result["raw_samples"]))
            return ("No analyzer packets received. Is the MCP Mix Analyzer device on a track, "
                    "enabled, and is audio playing?" + hint)
        lines = ["Analyzer: %d frames in %.1fs" % (result["frames"], seconds)]
        for track_id, t in sorted(result["tracks"].items()):
            bands = "  ".join("%g Hz: %.0f" % (c, v) for c, v in zip(link.BAND_CENTERS_HZ, t["bands_db"]))
            corr = "n/a (silent)" if t["correlation"] is None else "%.2f" % t["correlation"]
            lines.append("Track ID %d  mid %.1f dB  side-mid %.1f dB  corr %s  peak %.1f dB" % (
                track_id, t["mid_db"], t["side_minus_mid_db"], corr, t["peak_db"]))
            lines.append("  " + bands)
            if t.get("rate_mismatch"):
                lines.append("  WARNING: this device was built for %d Hz but Live runs at %d Hz - band centers are off. "
                             "Load the matching 'MCP Mix Analyzer%s' build." % (
                                 t["built_for_hz"], t["live_hz"], "" if t["live_hz"] == 48000 else " 44k"))
        return "\n".join(lines)
    except Exception as e:
        logger.error("analyzer_listen failed: %s", e)
        return "Error listening for analyzer data: %s" % e


def _song_job_busy_message() -> str:
    """Non-empty when an analyze_song job owns the analyzer UDP port."""
    job = _song_job.get("job")
    if job is not None and job.is_running():
        return ("analyze_song is running and is listening to the analyzers; check analyze_song_status, "
                "or analyze_song_cancel first.")
    return ""


_song_job: Dict[str, Any] = {"job": None}
_song_job_start_lock = threading.Lock()  # one analyze_song at a time, even if two starts race


_ANALYZER_URI = "query:UserLibrary#Presets:Audio%20Effects:Max%20Audio%20Effect:MCP%20Mix%20Analyzer{suffix}.amxd"


@mcp.tool()
def analyzer_setup(ctx: Context, tracks: str = "all", sample_rate: int = 48000, replace: bool = False) -> str:
    """Put an "MCP Mix Analyzer" on tracks and give each a Track ID equal to its track number.

    Run this once per session, then play a section and call live_mixcheck, or run
    analyze_song_start for the whole arrangement. The device is
    added at the end of each track's chain (so it hears the track after its instrument and
    effects) and passes audio through untouched.

    Parameters:
    - tracks: "all" (every session track), a list of 1-based track numbers like "1,3,4", and/or
      "main" for the Main track (e.g. "all,main"). The Main analyzer uses Track ID 127 and is
      reported on its own (peak and headroom), never mixed in with the tracks.
    - sample_rate: 48000 or 44100; picks the matching build. Use the session's rate.
    - replace: If True, remove any analyzer already on a track and load a fresh one (use this
      to switch builds); otherwise tracks that already have one are only re-numbered.
    """
    try:
        ableton = get_ableton_connection()
        count = ableton.send_command("get_session_info").get("track_count", 0)
        main_id = _import_analyzer_link().MAIN_TRACK_ID
        wanted = []
        for tok in str(tracks).replace(" ", "").lower().split(","):
            if not tok:
                continue
            if tok == "all":
                wanted.extend(range(1, count + 1))
            elif tok in ("main", "master"):
                wanted.append("main")
            else:
                wanted.append(int(tok))
        wanted = list(dict.fromkeys(wanted))  # drop repeats, keep order
        bad = [t for t in wanted if t != "main" and (t < 1 or t > count)]
        if bad:
            return "Track number(s) out of range (1-{0}): {1}".format(count, bad)
        if "main" in wanted and count >= main_id:
            return "Track ID {0} is reserved for the Main analyzer; this set has {1} tracks.".format(main_id, count)
        suffix = {48000: "", 44100: "%2044k"}.get(int(sample_rate))
        if suffix is None:
            return "No analyzer build for {0} Hz (available: 48000, 44100).".format(sample_rate)
        uri = _ANALYZER_URI.format(suffix=suffix)
        lines = []
        for t in wanted:
            is_main = t == "main"
            ti = MAIN_TRACK_INDEX if is_main else t - 1
            tid = main_id if is_main else t
            info = ableton.send_command("get_track_info", {"track_index": ti})
            name = info.get("name", "Main" if is_main else "track %d" % t)
            devices = info.get("devices", [])
            existing = [i for i, d in enumerate(devices) if str(d.get("name", "")).startswith("MCP Mix Analyzer")]
            if existing and replace:
                for i in reversed(existing):
                    ableton.send_command("delete_device", {"track_index": ti, "device_index": i})
                existing = []
            if not existing:
                if not is_main and not info.get("is_audio_track", True) and not devices:
                    lines.append("  {0} ({1}): skipped, MIDI track with no instrument yet".format(t, name))
                    continue
                ableton.send_command("load_browser_item", {"track_index": ti, "item_uri": uri})
                info = ableton.send_command("get_track_info", {"track_index": ti})
                existing = [i for i, d in enumerate(info.get("devices", []))
                            if str(d.get("name", "")).startswith("MCP Mix Analyzer")]
                if not existing:
                    lines.append("  {0} ({1}): could not load the analyzer".format(t, name))
                    continue
            ableton.send_command("set_device_parameter", {
                "track_index": ti, "device_index": existing[-1], "chain_index": None,
                "parameter_name": "Track ID", "parameter_index": None, "value": tid / 127.0})
            lines.append("  {0} ({1}): analyzer ready, Track ID {2}".format(
                "Main" if is_main else t, name, tid))
        return "Analyzer setup ({0} Hz build):\n".format(sample_rate) + "\n".join(lines)
    except Exception as e:
        logger.error("analyzer_setup failed: %s", e)
        return "Error setting up analyzers: %s" % e


def _live_track_state(ableton, mc, track_id: int) -> Dict[str, Any]:
    """Name, mute/solo/group flags and fader gain (dB) for a 1-based track number."""
    ti = track_id - 1
    try:
        info = ableton.send_command("get_track_info", {"track_index": ti})
    except Exception:
        info = {}
    state = {"name": info.get("name") or "track_%d" % track_id, "mute": bool(info.get("mute")),
             "solo": bool(info.get("solo")), "is_group": bool(info.get("is_group_track"))}
    try:
        vol = ableton.send_command("get_track_volume", {"track_index": ti})
        state["fader_db"], state["fader_exact"] = mc.fader_db(vol.get("volume"), vol.get("volume_display"))
    except Exception:
        state["fader_db"], state["fader_exact"] = mc.fader_db(info.get("volume"))
    return state


@mcp.tool()
def live_mixcheck(ctx: Context, seconds: float = 8.0, show_accepted: bool = False, levels: str = "post") -> str:
    """Mix check from live playback: no stem export needed.

    Start playback of a representative, loud section first, then call this. It listens to every
    "MCP Mix Analyzer" (see analyzer_setup), then runs the same rules as analyze_stems: gain
    staging, EQ and balance, level hierarchy, dynamics, stereo, drums-forward and kick/bass
    clashes. Anything you marked intentional with mixcheck_accept is left out. Muted tracks are
    skipped. Does not measure narrow resonances, DC offset or stereo under 120 Hz; use
    analyze_stems for those. For the whole song use analyze_song_start.

    Parameters:
    - seconds: How long to listen (0.5-30). Longer smooths out one-off hits.
    - show_accepted: If True, also show the flags you marked as intentional.
    - levels: "post" (default) adds each track's fader gain, so levels match the mix you hear.
      "pre" is a gain-staging pass on the levels after the devices but before the fader
      (clip/chain headroom); mix-balance rules are skipped in that mode.
    """
    try:
        levels = str(levels).strip().lower()
        if levels not in ("post", "pre"):
            return 'levels must be "post" or "pre".'
        busy = _song_job_busy_message()
        if busy:
            return busy
        mc = _import_mixcheck()
        link = _import_analyzer_link()
        ableton = get_ableton_connection()
        seconds = max(0.5, min(float(seconds), 30.0))
        heard = link.listen(seconds)
        if "error" in heard:
            return heard["error"]
        if not heard["frames"]:
            return ("No analyzer data. Run analyzer_setup, make sure Live is playing, and that the "
                    "analyzer devices are enabled.")
        set_path = ableton.send_command("get_session_info").get("file_path")
        stems, notes, skipped, soloed, approx = {}, [], [], [], []
        main, heard_tracks = link.split_main(heard["tracks"])
        for track_id, summary in sorted(heard_tracks.items()):
            state = _live_track_state(ableton, mc, track_id)
            name = state["name"]
            if state["mute"]:
                skipped.append(name)
                continue
            if state["solo"]:
                soloed.append(name)
            metrics = mc.live_metrics(summary)
            if levels == "post":
                metrics = mc.apply_fader(metrics, state["fader_db"])
                if not state["fader_exact"]:
                    approx.append(name)
            stems[name] = metrics
            if summary.get("rate_mismatch"):
                notes.append("%s: analyzer built for %d Hz but Live runs at %d Hz; reload with analyzer_setup(sample_rate=%d, replace=True)." % (
                    name, summary["built_for_hz"], summary["live_hz"], summary["live_hz"]))
        intent = mc.load_intent(mc.intent_path_for(set_path))
        findings, hidden, roles = mc.build_report(stems, intent.get("roles"), intent, show_accepted, levels)
        report = mc.format_live_report(stems, findings, hidden, roles, seconds, levels)
        if main is not None:
            report += "\n\n" + _import_songcheck().main_peak_line([main.get("peak_db")])
        if skipped:
            report += "\n\nSkipped (muted): " + ", ".join(skipped)
        if soloed:
            report += "\nSolo is on (" + ", ".join(soloed) + "): other tracks may read as silent."
        if approx:
            report += "\nFader dB approximated (Live gave no readout) for: " + ", ".join(approx)
        if notes:
            report += "\n\nWARNING: " + " ".join(notes)
        return report
    except Exception as e:
        logger.error("live_mixcheck failed: %s", e)
        return "Error running live mix check: %s" % e


def _song_send(command_type: str, params: Dict[str, Any] = None) -> Dict[str, Any]:
    """Live command for the analyze_song worker (serialized by _live_lock)."""
    return get_ableton_connection().send_command(command_type, params)


@mcp.tool()
def analyze_song_start(ctx: Context, start_bar: int = 0, end_bar: int = 0, slice_seconds: float = 30.0,
                       include_groups: bool = False, levels: str = "post") -> str:
    """Mix check of the whole arrangement: plays it and listens in slices, in the background.

    Returns at once. Poll analyze_song_status for progress, then analyze_song_report for the
    findings (with how consistently each one shows up, per-track stats over the bars where the
    track plays, and how the drums-vs-rest balance moves between sections). Playback is real
    time, so a run takes as long as the range plays. analyze_song_cancel stops early; stopping
    playback in Live or moving the playhead also ends the run with a partial report. If the
    arrangement loop is on it is switched off for the run. Afterwards playback, position and the
    loop are put back as they were. Muted tracks are skipped. Needs analyzer_setup.

    Parameters:
    - start_bar: First bar (1-based). 0 = bar 1.
    - end_bar: Last bar, inclusive. 0 = end of the last arrangement clip.
    - slice_seconds: Length of each analysis slice (5-120 s, default 30).
    - include_groups: Also analyze group tracks (off by default so a group and its children are
      not counted twice).
    - levels: "post" (default) adds each track's fader gain; "pre" is a gain-staging pass on
      pre-fader levels with the mix-balance rules skipped.
    """
    try:
        levels = str(levels).strip().lower()
        if levels not in ("post", "pre"):
            return 'levels must be "post" or "pre".'
        with _song_job_start_lock:
            return _start_song_job(start_bar, end_bar, slice_seconds, include_groups, levels)
    except Exception as e:
        logger.error("analyze_song_start failed: %s", e)
        return "Error starting song analysis: %s" % e


def _start_song_job(start_bar, end_bar, slice_seconds, include_groups, levels) -> str:
    busy = _song_job_busy_message()
    if busy:
        return busy
    sc = _import_songcheck()
    mc = _import_mixcheck()
    link = _import_analyzer_link()
    intent_path = _mixcheck_intent_path(mc)
    intent = mc.load_intent(intent_path)
    job = sc.SongJob(_song_send, link.listen, link.summarize, start_bar=start_bar, end_bar=end_bar,
                     slice_seconds=slice_seconds, include_groups=include_groups, levels=levels,
                     roles_override=intent.get("roles"))
    meta = job.prepare()
    if "error" in meta:
        return "Cannot analyze the song: " + meta["error"]
    job.meta["intent_path"] = str(intent_path)
    _song_job["job"] = job
    job.start()
    return sc.format_plan(meta, job.slice_seconds, levels)


@mcp.tool()
def analyze_song_status(ctx: Context) -> str:
    """Progress of the current (or last) analyze_song run: bar, slice n/N, time left and a
    one-line summary per finished slice. Does not talk to Live."""
    job = _song_job.get("job")
    if job is None:
        return "No song analysis has run yet. Start one with analyze_song_start."
    return _import_songcheck().format_status(job.status())


@mcp.tool()
def analyze_song_report(ctx: Context, show_accepted: bool = False) -> str:
    """Report for the current (or last) analyze_song run; partial while it is still running.

    Parameters:
    - show_accepted: If True, also show the flags you marked as intentional.
    """
    try:
        job = _song_job.get("job")
        if job is None:
            return "No song analysis has run yet. Start one with analyze_song_start."
        sc = _import_songcheck()
        mc = _import_mixcheck()
        intent = mc.load_intent(Path(job.meta["intent_path"]))  # re-read: accepts made since the start apply
        text = sc.format_song_report(job.result(), intent, intent.get("roles"), show_accepted)
        if job.error:
            text += "\n\nThe run failed: " + job.error
        return text
    except Exception as e:
        logger.error("analyze_song_report failed: %s", e)
        return "Error building the song report: %s" % e


@mcp.tool()
def analyze_song_cancel(ctx: Context) -> str:
    """Stop a running analyze_song. Playback, position and the loop are restored; the slices
    recorded so far stay available in analyze_song_report."""
    job = _song_job.get("job")
    if job is None or not job.is_running():
        return "No song analysis is running."
    job.cancel()
    job.join(5.0)
    if job.is_running():
        return "Cancel requested; the run is still winding down. Check analyze_song_status in a moment."
    return "Cancelled at bar %d with %d slice(s) recorded; Live restored. See analyze_song_report." % (
        job.status()["bar"], len(job.slices))


@mcp.tool()
def suggest_roles(ctx: Context, seconds: float = 8.0) -> str:
    """Guess each track's role from how it sounds, for you to confirm. Changes nothing.

    Uses the slices of the last analyze_song run when there are any (even a partial run; the most
    reliable source); otherwise listens to the analyzers for `seconds` while you play a
    representative section. Low sustained mono reads as bass, low spiky as kick, high spiky as
    hat, mid spiky as perc, mid sustained as pad/keys; tracks with no clear profile get no guess.
    Confirm a guess with mixcheck_accept(track=..., role=...); nothing is assigned automatically.

    Parameters:
    - seconds: Listening time (0.5-30) when there is no analyze_song run to use.
    """
    try:
        sc = _import_songcheck()
        mc = _import_mixcheck()
        job = _song_job.get("job")
        intent = mc.load_intent(_mixcheck_intent_path(mc))
        if job is not None and job.slices:
            slices, source = list(job.slices), "the last analyze_song run (%d slices)" % len(job.slices)
        else:
            busy = _song_job_busy_message()
            if busy:
                return busy + " Its first slice is not finished yet."
            link = _import_analyzer_link()
            seconds = max(0.5, min(float(seconds), 30.0))
            heard = link.listen(seconds)
            if "error" in heard:
                return heard["error"]
            if not heard["frames"]:
                return ("No analyzer data. Run analyzer_setup, start playback of a representative section, "
                        "or run analyze_song_start first.")
            ableton = get_ableton_connection()
            states, faders = {}, {}
            for track_id in heard["tracks"]:
                st = _live_track_state(ableton, mc, track_id)
                states[track_id] = {"name": st["name"], "mute": st["mute"], "is_group": st["is_group"]}
                faders[track_id] = (st["fader_db"], st["fader_exact"])
            tracks, _ = sc.slice_tracks(heard["tracks"], states, faders)
            slices, source = [sc.make_slice(0, 0.0, 0.0, seconds, tracks)], "%gs of live playback" % seconds
        aggregates = sc.aggregate_tracks(slices)
        current = {n: mc.detect_role(n, intent.get("roles")) for n in aggregates}
        return sc.format_role_suggestions(sc.suggest_roles(aggregates, current), source)
    except Exception as e:
        logger.error("suggest_roles failed: %s", e)
        return "Error suggesting roles: %s" % e


@mcp.tool()
def mixcheck_accept(ctx: Context, track: str, flag: str = "*", role: str = "") -> str:
    """Record that something in the mix is intentional so mix checks stop flagging it,
    or set what role a stem has.

    Parameters:
    - track: Stem/track name as it appears in the report ("*" for every track).
    - flag: Flag id to accept (e.g. not_mono, harsh, mud, resonance, over_compressed); "*" accepts all
      flags for that track.
    - role: Optional. Set the track's role (kick, snare, clap, hat, tom, perc, drums, bass, pad, lead, keys,
      vox, synth, fx, guitar, strings, other) when its name does not make it obvious (suggest_roles
      proposes roles from the sound). When given, only the role is set and no flag is accepted.
    """
    try:
        mc = _import_mixcheck()
        path = _mixcheck_intent_path(mc)
        intent = mc.load_intent(path)
        if role:
            intent["roles"][track] = role
            mc.save_intent(path, intent)
            return "Role for '{0}' set to {1}.".format(track, role)
        added = mc.accept_flag(intent, track, flag)
        mc.save_intent(path, intent)
        what = "all flags" if flag == "*" else "'{0}'".format(flag)
        return ("Noted: {0} on {1} is intentional and will not be flagged."
                if added else "Already noted: {0} on {1}.").format(what, track)
    except Exception as e:
        logger.error(f"Error saving mix intent: {str(e)}")
        return f"Error saving mix intent: {str(e)}"


@mcp.tool()
def load_drum_kit(ctx: Context, track_index: int, rack_uri: str, kit_path: str) -> str:
    """
    Load a drum rack and then load a specific drum kit into it.

    Parameters:
    - track_index: Track number (1-based). Return tracks come after session tracks.
    - rack_uri: The URI of the drum rack to load (e.g., 'Drums/Drum Rack').
    - kit_path: Path to the drum kit inside the browser (e.g., 'drums/acoustic/kit1').
    """
    try:
        ableton = get_ableton_connection()
        ti = _to_zero_based(track_index, "track_index")

        # Step 1: Load the drum rack
        result = ableton.send_command("load_browser_item", {
            "track_index": ti,
            "item_uri": rack_uri
        })
        
        if not result.get("loaded", False):
            return f"Failed to load drum rack with URI '{rack_uri}'"
        
        # Step 2: Get the drum kit items at the specified path
        kit_result = ableton.send_command("get_browser_items_at_path", {
            "path": kit_path
        })
        
        if "error" in kit_result:
            return f"Loaded drum rack but failed to find drum kit: {kit_result.get('error')}"
        
        # Step 3: Find a loadable drum kit
        kit_items = kit_result.get("items", [])
        loadable_kits = [item for item in kit_items if item.get("is_loadable", False)]
        
        if not loadable_kits:
            return f"Loaded drum rack but no loadable drum kits found at '{kit_path}'"
        
        # Step 4: Load the first loadable kit
        kit_uri = loadable_kits[0].get("uri")
        load_result = ableton.send_command("load_browser_item", {
            "track_index": ti,
            "item_uri": kit_uri
        })
        
        return f"Loaded drum rack and kit '{loadable_kits[0].get('name')}' on track {track_index}"
    except Exception as e:
        logger.error(f"Error loading drum kit: {str(e)}")
        return f"Error loading drum kit: {str(e)}"

# --- Arrangement View Tools ---

_ARRANGEMENT_TIP = "\nTip: use set_ableton_view(view='Arranger') to see changes in arrangement view."


def _get_time_signature():
    """Get current time signature from Ableton."""
    ableton = get_ableton_connection()
    info = ableton.send_command("get_session_info")
    return info.get("signature_numerator", 4), info.get("signature_denominator", 4)


def _convert_bar_to_beat(bar: int, beat: float = 0.0) -> float:
    """Convert bar (1-based) to beat, fetching time signature from Ableton."""
    if bar > 0:
        num, denom = _get_time_signature()
        return bar_to_beat(bar, num, denom)
    return beat


@mcp.tool()
def get_arrangement_info(ctx: Context, track_index: int = 0) -> str:
    """Get arrangement clips and transport state.

    Parameters:
    - track_index: Track number (1-based). 0 = all tracks.
    """
    try:
        ableton = get_ableton_connection()
        idx = _optional_to_zero_based(track_index, "track_index")
        result = ableton.send_command("get_arrangement_info", {"track_index": idx if idx is not None else -1})

        num = result.get("transport", {}).get("signature_numerator", 4)
        denom = result.get("transport", {}).get("signature_denominator", 4)
        transport = result.get("transport", {})

        lines = ["=== Arrangement Info ==="]
        lines.append(f"Tempo: {transport.get('tempo')} BPM | "
                     f"Time Sig: {num}/{denom} | "
                     f"Playing: {transport.get('is_playing')} | "
                     f"Position: bar {beat_to_bar(transport.get('current_time', 0), num, denom)}")
        if transport.get("loop_enabled"):
            ls = transport.get("loop_start", 0)
            ll = transport.get("loop_length", 0)
            lines.append(f"Loop: bars {beat_to_bar(ls, num, denom)}-"
                         f"{beat_to_bar(ls + ll, num, denom)}")

        for t in result.get("tracks", []):
            clips = t.get("arrangement_clips", [])
            lines.append(f"\nTrack {t['index'] + 1}: {t['name']} "
                         f"({'MIDI' if t.get('is_midi') else 'Audio'}) — "
                         f"{len(clips)} clip(s)")
            for c in clips:
                st = c.get("start_time", 0)
                et = c.get("end_time", 0)
                muted = " [MUTED]" if c.get("muted") else ""
                lines.append(f"  {c.get('index', 0) + 1}. \"{c.get('name', '')}\" "
                             f"bars {beat_to_bar(st, num, denom)}-"
                             f"{beat_to_bar(et, num, denom)}{muted}")

        return "\n".join(lines)
    except Exception as e:
        logger.error(f"Error getting arrangement info: {str(e)}")
        return f"Error getting arrangement info: {str(e)}"


@mcp.tool()
def get_cue_points(ctx: Context) -> str:
    """List all cue points (locators) with bar positions."""
    try:
        ableton = get_ableton_connection()
        result = ableton.send_command("get_cue_points")
        num, denom = _get_time_signature()

        cues = result.get("cue_points", [])
        if not cues:
            return "No cue points in this project."

        lines = ["=== Cue Points ==="]
        for cp in cues:
            bar = beat_to_bar(cp.get("time", 0), num, denom)
            lines.append(f"  \"{cp.get('name', '')}\" — bar {bar}")
        return "\n".join(lines)
    except Exception as e:
        logger.error(f"Error getting cue points: {str(e)}")
        return f"Error getting cue points: {str(e)}"


@mcp.tool()
def set_song_time(ctx: Context, bar: int = 0, beat: float = 0.0) -> str:
    """Jump playback to a position.

    Parameters:
    - bar: Bar number (1-based). Takes precedence over beat.
    - beat: Beat position (0-based).
    """
    try:
        ableton = get_ableton_connection()
        time_val = _convert_bar_to_beat(bar, beat)
        result = ableton.send_command("set_song_time", {"time": time_val})
        num, denom = _get_time_signature()
        return f"Jumped to bar {beat_to_bar(time_val, num, denom)} (beat {time_val})"
    except Exception as e:
        logger.error(f"Error setting song time: {str(e)}")
        return f"Error setting song time: {str(e)}"


@mcp.tool()
def set_arrangement_loop(
    ctx: Context,
    enabled: bool = True,
    start_bar: int = 0,
    end_bar: int = 0,
    start_beat: float = 0.0,
    length_beats: float = 0.0,
) -> str:
    """Enable/disable arrangement loop and set region.

    Parameters:
    - enabled: Whether loop is on.
    - start_bar: Loop start (1-based). Takes precedence over start_beat.
    - end_bar: Loop end (1-based). Used with start_bar to compute length.
    - start_beat: Loop start in beats.
    - length_beats: Loop length in beats.
    """
    try:
        ableton = get_ableton_connection()
        num, denom = _get_time_signature()

        start = None
        length = None
        if start_bar > 0:
            start = bar_to_beat(start_bar, num, denom)
            if end_bar > start_bar:
                length = bar_to_beat(end_bar, num, denom) - start
        else:
            if start_beat > 0:
                start = start_beat
            if length_beats > 0:
                length = length_beats

        params = {"enabled": enabled}
        if start is not None:
            params["start"] = start
        if length is not None:
            params["length"] = length

        result = ableton.send_command("set_arrangement_loop", params)
        state = "enabled" if result.get("enabled") else "disabled"
        ls = result.get("start", 0)
        ll = result.get("length", 0)
        return (f"Loop {state}: bars {beat_to_bar(ls, num, denom)}-"
                f"{beat_to_bar(ls + ll, num, denom)}")
    except Exception as e:
        logger.error(f"Error setting arrangement loop: {str(e)}")
        return f"Error setting arrangement loop: {str(e)}"


@mcp.tool()
def jump_to_cue_point(ctx: Context, direction: str = "", name: str = "") -> str:
    """Jump to a cue point.

    Parameters:
    - direction: "next" or "prev"
    - name: Cue point name to jump to.
    """
    try:
        ableton = get_ableton_connection()
        params = {}
        if direction:
            params["direction"] = direction
        if name:
            params["name"] = name
        result = ableton.send_command("jump_to_cue", params)
        return f"Jumped to cue point: {result}"
    except Exception as e:
        logger.error(f"Error jumping to cue point: {str(e)}")
        return f"Error jumping to cue point: {str(e)}"


@mcp.tool()
def create_cue_point(ctx: Context, bar: int = 0, beat: float = 0.0, name: str = "") -> str:
    """Create a cue point at a position.

    Parameters:
    - bar: Bar number (1-based).
    - beat: Beat position (0-based).
    - name: Name for the cue point.
    """
    try:
        ableton = get_ableton_connection()
        time_val = _convert_bar_to_beat(bar, beat)
        result = ableton.send_command("create_cue_point", {"time": time_val, "name": name})
        return f"Created cue point '{name}' at bar {bar if bar > 0 else '?'}"
    except Exception as e:
        logger.error(f"Error creating cue point: {str(e)}")
        return f"Error creating cue point: {str(e)}"


@mcp.tool()
def delete_cue_point(ctx: Context, bar: int = 0, beat: float = 0.0) -> str:
    """Delete a cue point at a position.

    Parameters:
    - bar: Bar number (1-based).
    - beat: Beat position (0-based).
    """
    try:
        ableton = get_ableton_connection()
        time_val = _convert_bar_to_beat(bar, beat)
        ableton.send_command("delete_cue_point", {"time": time_val})
        return f"Deleted cue point at bar {bar if bar > 0 else '?'}"
    except Exception as e:
        logger.error(f"Error deleting cue point: {str(e)}")
        return f"Error deleting cue point: {str(e)}"


@mcp.tool()
def create_arrangement_midi_clip(
    ctx: Context,
    track_index: int,
    start_bar: int = 0,
    end_bar: int = 0,
    start_beat: float = 0.0,
    length_beats: float = 4.0,
    name: str = "",
) -> str:
    """Create an empty MIDI clip in the arrangement.

    Parameters:
    - track_index: Track number (1-based).
    - start_bar: Start bar (1-based). Takes precedence over start_beat.
    - end_bar: End bar (1-based). Used with start_bar to compute length.
    - start_beat: Start position in beats.
    - length_beats: Clip length in beats.
    - name: Optional clip name.
    """
    try:
        ableton = get_ableton_connection()
        num, denom = _get_time_signature()

        if start_bar > 0:
            position = bar_to_beat(start_bar, num, denom)
            if end_bar > start_bar:
                length = bar_to_beat(end_bar, num, denom) - position
            else:
                length = length_beats
        else:
            position = start_beat
            length = length_beats

        ti = _to_zero_based(track_index, "track_index")
        params = {"track_index": ti, "position": position, "length": length}
        if name:
            params["name"] = name
        result = ableton.send_command("create_arrangement_clip", params)

        msg = (f"Created MIDI clip on track {track_index} at "
               f"bar {beat_to_bar(position, num, denom)}, "
               f"length {length} beats")

        overlapped = result.get("overlapped_clips", [])
        if overlapped:
            msg += f"\nWarning: overlapped existing clips: {', '.join(overlapped)}"

        return msg + _ARRANGEMENT_TIP
    except Exception as e:
        logger.error(f"Error creating arrangement MIDI clip: {str(e)}")
        return f"Error creating arrangement MIDI clip: {str(e)}"


@mcp.tool()
def create_arrangement_audio_clip(
    ctx: Context,
    track_index: int,
    file_path: str,
    start_bar: int = 0,
    start_beat: float = 0.0,
) -> str:
    """Place an audio file as a clip in the arrangement.

    Parameters:
    - track_index: Track number (1-based).
    - file_path: Path to the audio file.
    - start_bar: Start bar (1-based).
    - start_beat: Start position in beats.
    """
    try:
        ableton = get_ableton_connection()
        position = _convert_bar_to_beat(start_bar, start_beat)

        ti = _to_zero_based(track_index, "track_index")
        result = ableton.send_command("create_arrangement_audio_clip", {
            "track_index": ti,
            "position": position,
            "file_path": file_path,
        })
        return f"Created audio clip from '{file_path}' on track {track_index}" + _ARRANGEMENT_TIP
    except Exception as e:
        logger.error(f"Error creating arrangement audio clip: {str(e)}")
        return f"Error creating arrangement audio clip: {str(e)}"


@mcp.tool()
def duplicate_clip_to_arrangement(
    ctx: Context,
    track_index: int,
    clip_index: int,
    destination_bar: int = 0,
    destination_beat: float = 0.0,
) -> str:
    """Copy a session clip to the arrangement.

    Parameters:
    - track_index: Track number (1-based).
    - clip_index: Session clip slot (1-based).
    - destination_bar: Destination bar (1-based).
    - destination_beat: Destination beat.
    """
    try:
        ableton = get_ableton_connection()
        dest = _convert_bar_to_beat(destination_bar, destination_beat)

        ti = _to_zero_based(track_index, "track_index")
        ci = _to_zero_based(clip_index, "clip_index")
        result = ableton.send_command("duplicate_to_arrangement", {
            "track_index": ti,
            "clip_index": ci,
            "destination_time": dest,
        })
        return f"Duplicated session clip to arrangement on track {track_index}" + _ARRANGEMENT_TIP
    except Exception as e:
        logger.error(f"Error duplicating clip to arrangement: {str(e)}")
        return f"Error duplicating clip to arrangement: {str(e)}"


@mcp.tool()
def delete_arrangement_clip(
    ctx: Context,
    track_index: int,
    clip_index: int = 0,
    clip_name: str = "",
) -> str:
    """Delete an arrangement clip.

    Parameters:
    - track_index: Track number (1-based).
    - clip_index: Clip position in arrangement (1-based).
    - clip_name: Clip name (alternative to clip_index).
    """
    try:
        ableton = get_ableton_connection()
        ti = _to_zero_based(track_index, "track_index")
        params = {"track_index": ti}
        if clip_name:
            params["clip_name"] = clip_name
        elif clip_index > 0:
            params["clip_index"] = _to_zero_based(clip_index, "clip_index")
        else:
            return "Error: provide clip_index or clip_name"

        ableton.send_command("delete_arrangement_clip", params)
        ref = f"'{clip_name}'" if clip_name else f"#{clip_index}"
        return f"Deleted arrangement clip {ref} on track {track_index}" + _ARRANGEMENT_TIP
    except Exception as e:
        logger.error(f"Error deleting arrangement clip: {str(e)}")
        return f"Error deleting arrangement clip: {str(e)}"


@mcp.tool()
def set_arrangement_clip_property(
    ctx: Context,
    track_index: int,
    clip_index: int = 1,
    clip_name: str = "",
    name: str = "",
    muted: bool = None,
    color: int = None,
    looping: bool = None,
    loop_start: float = None,
    loop_end: float = None,
    gain: float = None,
    pitch_coarse: int = None,
    pitch_fine: float = None,
    warping: bool = None,
    warp_mode: int = None,
) -> str:
    """Set properties on an arrangement clip.

    Parameters:
    - track_index: Track number (1-based).
    - clip_index: Clip position (1-based).
    - clip_name: Clip name (alternative to clip_index).
    - name: New clip name.
    - muted: Mute state.
    - color: Color (0x00RRGGBB).
    - looping: Loop on/off.
    - loop_start: Loop start in beats.
    - loop_end: Loop end in beats.
    - gain: Audio gain (0.0-1.0).
    - pitch_coarse: Semitone pitch shift (-48 to 48).
    - pitch_fine: Fine pitch shift (-50 to 49 cents).
    - warping: Warp on/off.
    - warp_mode: Warp mode (0-6).
    """
    try:
        ableton = get_ableton_connection()
        ti = _to_zero_based(track_index, "track_index")
        ci = _to_zero_based(clip_index, "clip_index") if clip_index > 0 else 0

        props = {
            "name": name, "muted": muted, "color": color, "looping": looping,
            "loop_start": loop_start, "loop_end": loop_end, "gain": gain,
            "pitch_coarse": pitch_coarse, "pitch_fine": pitch_fine,
            "warping": warping, "warp_mode": warp_mode,
        }

        changes = []
        for prop_name, value in props.items():
            if value is not None and value != "":
                ableton.send_command("set_arrangement_clip_property", {
                    "track_index": ti,
                    "clip_index": ci,
                    "property": prop_name,
                    "value": value,
                })
                changes.append(f"{prop_name}={value}")

        if not changes:
            return "No properties specified to change."

        ref = f"'{clip_name}'" if clip_name else f"clip {clip_index}"
        return f"Updated {ref} on track {track_index}: {', '.join(changes)}"
    except Exception as e:
        logger.error(f"Error setting arrangement clip property: {str(e)}")
        return f"Error setting arrangement clip property: {str(e)}"


@mcp.tool()
def set_ableton_view(ctx: Context, view: str = "Arranger") -> str:
    """Switch Ableton's main view.

    Parameters:
    - view: View name. Options: Arranger, Session, Detail, Detail/Clip,
            Detail/DeviceChain, Browser.
    """
    try:
        ableton = get_ableton_connection()
        result = ableton.send_command("set_view", {"view_name": view})
        return f"Switched to {view} view"
    except Exception as e:
        logger.error(f"Error setting view: {str(e)}")
        return f"Error setting view: {str(e)}"


@mcp.tool()
def control_arrangement_view(ctx: Context, action: str, track_index: int = 0) -> str:
    """Control the arrangement view.

    Parameters:
    - action: One of: zoom_in, zoom_out, scroll_left, scroll_right,
              follow_on, follow_off, collapse_track, expand_track.
    - track_index: Track number (1-based, for collapse/expand).
    """
    try:
        ableton = get_ableton_connection()
        ti = _optional_to_zero_based(track_index, "track_index")
        result = ableton.send_command("control_arrangement_view", {
            "action": action,
            "track_index": ti if ti is not None else 0,
        })
        return f"Arrangement view: {action} done"
    except Exception as e:
        logger.error(f"Error controlling arrangement view: {str(e)}")
        return f"Error controlling arrangement view: {str(e)}"


@mcp.tool()
def manage_clip_automation(
    ctx: Context,
    track_index: int,
    clip_index: int = 1,
    clip_name: str = "",
    action: str = "create",
    parameter_name: str = "volume",
) -> str:
    """Create or clear automation envelopes on arrangement clips.

    Parameters:
    - track_index: Track number (1-based).
    - clip_index: Clip position (1-based).
    - clip_name: Clip name (alternative to clip_index).
    - action: "create", "clear", or "clear_all".
    - parameter_name: Parameter to automate (e.g., "volume", "panning").
    """
    try:
        ableton = get_ableton_connection()
        ti = _to_zero_based(track_index, "track_index")
        ci = _to_zero_based(clip_index, "clip_index") if clip_index > 0 else 0
        result = ableton.send_command("manage_clip_automation", {
            "track_index": ti,
            "clip_index": ci,
            "action": action,
            "parameter_name": parameter_name,
        })

        if action == "clear_all":
            return f"Cleared all automation on clip {clip_index}, track {track_index}"
        return f"Automation {action}: {parameter_name} on clip {clip_index}, track {track_index}"
    except Exception as e:
        logger.error(f"Error managing clip automation: {str(e)}")
        return f"Error managing clip automation: {str(e)}"


# ── Device / Parameter Tools ──────────────────────────────────────

@mcp.tool()
def get_device_parameters(
    ctx: Context,
    track_index: Union[int, str],
    device_index: int = 1,
    chain_index: int = 0,
    category: str = "",
    show_all: bool = False,
    device_path: str = "",
) -> str:
    """List parameters for a device on a track.

    Parameters:
    - track_index: Track number (1-based). Return tracks come after session tracks. Use "main" for the Main (master) track.
    - device_index: Device number on the track (1-based, default 1).
    - chain_index: Chain number inside a rack (1-based, 0 = no chain). Reaches only
      the first device of that chain; use device_path for any other device.
    - device_path: Device inside racks, e.g. "1.1.5" (see get_chain_info for paths).
    - category: Filter by category name (returns detail for that category).
    - show_all: If True, return all parameters in detail mode.

    Default mode returns a summary grouped by category with counts.
    Specify category or show_all=True for full parameter details.
    """
    try:
        _aliases = _import_plugin_aliases()
        get_categories = _aliases.get_categories
        get_alias_for_param = _aliases.get_alias_for_param

        ableton = get_ableton_connection()
        ti = _track_ref(track_index)
        if (device_path or "").strip():
            ref = _device_ref(ti, device_path)
        else:
            ref = {
                "track_index": ti,
                "device_index": _to_zero_based(device_index, "device_index"),
                "chain_index": _optional_to_zero_based(chain_index, "chain_index"),
            }
        result = ableton.send_command("get_device_parameters", dict(
            ref,
            show_all=True,  # Always get full list from RS, group MCP-side
        ))

        device_name = result.get("device_name", "Unknown")
        params = result.get("parameters", [])
        param_count = result.get("parameter_count", len(params))

        # Attach aliases
        for p in params:
            alias = get_alias_for_param(device_name, p["name"])
            if alias:
                p["alias"] = alias

        # Category grouping
        categories = get_categories(device_name)

        def categorize(p_name):
            if categories:
                for cat_name, prefixes in categories.items():
                    for prefix in prefixes:
                        if p_name.startswith(prefix):
                            return cat_name
            return "Other"

        # Detail mode
        if show_all or category:
            filtered = params
            if category:
                filtered = [p for p in params if categorize(p["name"]).lower() == category.lower()]
                if not filtered:
                    return "No parameters found in category '{0}'. Available categories: {1}".format(
                        category, ", ".join(sorted(set(categorize(p["name"]) for p in params))))

            lines = ["{0} — {1} parameters".format(device_name, len(filtered)), ""]
            for p in filtered:
                alias_str = " ({0})".format(p["alias"]) if p.get("alias") else ""
                enabled_str = "" if p["is_enabled"] else " [disabled]"
                lines.append("  {0}. {1}{2}: {3} (normalized {4}){5}".format(
                    p["index"] + 1, p["name"], alias_str,
                    p["display_value"], round(p["value"], 2), enabled_str))
            return "\n".join(lines)

        # Summary mode
        groups = {}
        for p in params:
            cat = categorize(p["name"])
            groups.setdefault(cat, []).append(p)

        lines = ["{0} — {1} parameters total".format(device_name, param_count), ""]
        for cat_name, cat_params in groups.items():
            lines.append("  {0}: {1} parameters".format(cat_name, len(cat_params)))
        lines.append("")
        lines.append("Use category='<name>' or show_all=True for full details.")
        return "\n".join(lines)
    except Exception as e:
        logger.error(f"Error getting device parameters: {str(e)}")
        return f"Error getting device parameters: {_device_error(e)}"


@mcp.tool()
def set_device_parameter(
    ctx: Context,
    track_index: Union[int, str],
    device_index: int = 1,
    chain_index: int = 0,
    parameter_name: str = "",
    parameter_index: int = 0,
    value: float = 0.0,
    device_path: str = "",
) -> str:
    """Set a device parameter value.

    Parameters:
    - track_index: Track number (1-based). Return tracks come after session tracks. Use "main" for the Main (master) track.
    - device_index: Device number (1-based, default 1).
    - chain_index: Chain number inside a rack (1-based, 0 = no chain). Reaches only
      the first device of that chain; use device_path for any other device.
    - device_path: Device inside racks, e.g. "1.1.5" (see get_chain_info for paths).
    - parameter_name: Parameter name, friendly alias, or partial match.
    - parameter_index: Parameter number (1-based, alternative to name).
    - value: Normalized value 0.0-1.0.
    """
    try:
        resolve_alias = _import_plugin_aliases().resolve_alias

        ableton = get_ableton_connection()
        ti = _track_ref(track_index)
        if (device_path or "").strip():
            ref = _device_ref(ti, device_path)
        else:
            ref = {
                "track_index": ti,
                "device_index": _to_zero_based(device_index, "device_index"),
                "chain_index": _optional_to_zero_based(chain_index, "chain_index"),
            }
        pi = _optional_to_zero_based(parameter_index, "parameter_index")

        # Resolve alias if parameter_name is provided
        resolved_name = parameter_name
        alias_used = None
        if parameter_name:
            # First get device name for alias resolution
            info = ableton.send_command("get_device_parameters", dict(ref, show_all=False))
            device_name = info.get("device_name", "")
            real_name = resolve_alias(device_name, parameter_name)
            if real_name:
                alias_used = parameter_name
                resolved_name = real_name

        result = ableton.send_command("set_device_parameter", dict(
            ref,
            parameter_name=resolved_name if resolved_name else None,
            parameter_index=pi,
            value=value,
        ))

        param_name = result.get("parameter_name", "?")
        new_val = result.get("new_value", value)
        clamped = result.get("clamped", False)

        # The display string in the write's own reply can be one write stale
        # (some plugins refresh it only after it has been read), so read it
        # again with one extra round trip. If that fails, omit it rather than
        # print a stale value.
        display = None
        try:
            fresh = ableton.send_command("get_device_parameter_display", dict(
                ref,
                # Mirror how the write picked the parameter: name wins over index.
                parameter_name=param_name if resolved_name else None,
                parameter_index=pi,
            ))
            display = fresh.get("display_value")
        except Exception as e:
            logger.warning(f"Could not re-read parameter display: {str(e)}")

        if display:
            msg = "Set {0} to {1} (normalized {2})".format(param_name, display, round(new_val, 2))
        else:
            msg = "Set {0} (normalized {1})".format(param_name, round(new_val, 2))
        if alias_used:
            msg += " [alias: {0}]".format(alias_used)
        if clamped:
            msg += " (value was clamped to 0.0-1.0 range)"
        return msg
    except Exception as e:
        logger.error(f"Error setting device parameter: {str(e)}")
        return f"Error setting device parameter: {_device_error(e)}"


@mcp.tool()
def enable_device(
    ctx: Context,
    track_index: Union[int, str],
    device_index: int = 0,
    device_name: str = "",
    chain_index: int = 0,
    device_path: str = "",
) -> str:
    """Enable (activate) a device on a track.

    Parameters:
    - track_index: Track number (1-based). Return tracks come after session tracks. Use "main" for the Main (master) track.
    - device_index: Device number (1-based). Use 0 if using device_name.
    - device_name: Device name (alternative to device_index; top-level devices only).
    - chain_index: Chain number inside a rack (1-based, 0 = no chain). Reaches only
      the first device of that chain; use device_path for any other device.
    - device_path: Device inside racks, e.g. "1.1.5" (see get_chain_info for paths).
    """
    return _toggle_device(track_index, device_index, device_name, chain_index, True,
                          device_path)


@mcp.tool()
def disable_device(
    ctx: Context,
    track_index: Union[int, str],
    device_index: int = 0,
    device_name: str = "",
    chain_index: int = 0,
    device_path: str = "",
) -> str:
    """Disable (bypass) a device on a track.

    Parameters:
    - track_index: Track number (1-based). Return tracks come after session tracks. Use "main" for the Main (master) track.
    - device_index: Device number (1-based). Use 0 if using device_name.
    - device_name: Device name (alternative to device_index; top-level devices only).
    - chain_index: Chain number inside a rack (1-based, 0 = no chain). Reaches only
      the first device of that chain; use device_path for any other device.
    - device_path: Device inside racks, e.g. "1.1.5" (see get_chain_info for paths).
    """
    return _toggle_device(track_index, device_index, device_name, chain_index, False,
                          device_path)


def _toggle_device(track_index, device_index, device_name, chain_index, enabled,
                   device_path=""):
    """Shared logic for enable/disable device."""
    try:
        ableton = get_ableton_connection()
        ti = _track_ref(track_index)
        if (device_path or "").strip():
            result = ableton.send_command("set_device_enabled", dict(
                _device_ref(ti, device_path), enabled=enabled))
            name = result.get("device_name", "?")
            state = "enabled" if result.get("is_active", enabled) else "disabled"
            return "{0} {1}".format(name, state)
        di = _optional_to_zero_based(device_index, "device_index")
        ci = _optional_to_zero_based(chain_index, "chain_index")

        # If device_name provided, resolve to index
        if device_name and di is None:
            info = ableton.send_command("get_track_info", {"track_index": ti})
            devices = info.get("devices", [])
            matches = [d for d in devices if d["name"].lower() == device_name.lower()]
            if len(matches) == 0:
                return "Error: Device '{0}' not found on track {1}".format(device_name, track_index)
            if len(matches) > 1:
                match_list = ", ".join("{0} (index {1})".format(d["name"], d["index"] + 1) for d in matches)
                return "Error: Multiple devices named '{0}' on track {1}: {2}".format(
                    device_name, track_index, match_list)
            di = matches[0]["index"]
        elif di is None:
            di = 0

        result = ableton.send_command("set_device_enabled", {
            "track_index": ti,
            "device_index": di,
            "chain_index": ci,
            "enabled": enabled,
        })

        name = result.get("device_name", "?")
        state = "enabled" if result.get("is_active", enabled) else "disabled"
        return "{0} {1}".format(name, state)
    except Exception as e:
        logger.error(f"Error toggling device: {str(e)}")
        return f"Error toggling device: {_device_error(e)}"


def _format_chain_lines(chains: List[Dict[str, Any]], rack_path: str, indent: int = 2) -> List[str]:
    """Indented chain/device lines with each device's path, recursing into racks."""
    lines: List[str] = []
    pad = " " * indent
    for c in chains:
        flags = (" [muted]" if c.get("mute") else "") + (" [solo]" if c.get("solo") else "")
        devices = c.get("devices", [])
        lines.append("{0}Chain {1}: {2}{3}{4}".format(
            pad, c["index"] + 1, c.get("name", "?"), flags, "" if devices else " (empty)"))
        for d in devices:
            path = d.get("path") or "{0}.{1}.{2}".format(rack_path, c["index"] + 1, d["index"] + 1)
            kind = "rack, " if d.get("type") in ("rack", "drum_machine") else ""
            active = "" if d.get("is_active", True) else " [off]"
            lines.append("{0}  {1}  {2} ({3}{4} params){5}".format(
                pad, path, d["name"], kind, d.get("parameter_count", "?"), active))
            if d.get("chains"):
                lines.extend(_format_chain_lines(d["chains"], path, indent + 4))
    return lines


@mcp.tool()
def get_chain_info(
    ctx: Context,
    track_index: Union[int, str],
    device_index: int = 1,
    chain_index: int = 0,
    device_path: str = "",
) -> str:
    """List a rack's chains and every device inside them, with device paths.

    Each device line starts with its device_path, which the device tools accept
    (get_device_parameters, set_device_parameter, enable_device, disable_device,
    delete_device, navigate_device_preset). Nested racks are listed recursively.

    device_path format: dot-separated 1-based numbers alternating device and chain,
    ending on a device. "1" = track device 1; "1.1.5" = device 5 in chain 1 of the
    rack at device 1; "1.1.2.1.3" = device 3 in chain 1 of a rack nested at 1.1.2.

    Parameters:
    - track_index: Track number (1-based). Return tracks come after session tracks. Use "main" for the Main (master) track.
    - device_index: Device number of the rack (1-based, default 1).
    - chain_index: Chain number (1-based) to show alone. 0 = all chains.
    - device_path: Path to the rack instead of device_index (for nested racks).
    """
    try:
        ableton = get_ableton_connection()
        ti = _track_ref(track_index)
        ci = _optional_to_zero_based(chain_index, "chain_index")
        if (device_path or "").strip():
            ref = _device_ref(ti, device_path)
            rack_path = ref["device_path"]
        else:
            di = _to_zero_based(device_index, "device_index")
            ref = {"track_index": ti, "device_index": di}
            rack_path = str(device_index)
        result = ableton.send_command("get_chain_info", dict(ref, chain_index=ci))
        rack_path = result.get("path") or rack_path
        rack_name = result.get("device_name", "?")

        if ci is not None:
            chain = {"index": result.get("chain_index", ci), "name": result.get("chain_name", "?"),
                     "devices": result.get("devices", [])}
            n = len(chain["devices"])
            lines = ["{0} ({1}), chain {2} '{3}': {4} device{5}".format(
                rack_name, rack_path, ci + 1, chain["name"], n, "" if n == 1 else "s"), ""]
            lines.extend(_format_chain_lines([chain], rack_path))
            return "\n".join(lines)

        chains = result.get("chains", [])
        lines = ["{0} ({1}): {2} chain{3}".format(
            rack_name, rack_path, len(chains), "" if len(chains) == 1 else "s"), ""]
        lines.extend(_format_chain_lines(chains, rack_path))
        lines.append("")
        lines.append("Pass a path as device_path to the device tools.")
        return "\n".join(lines)
    except Exception as e:
        logger.error(f"Error getting chain info: {str(e)}")
        return f"Error getting chain info: {_device_error(e)}"


@mcp.tool()
def get_drum_pad_info(ctx: Context, track_index: int, device_index: int = 1) -> str:
    """List filled drum pads in a Drum Rack.

    Parameters:
    - track_index: Track number (1-based). Return tracks come after session tracks.
    - device_index: Device number (1-based, default 1).
    """
    try:
        ableton = get_ableton_connection()
        ti = _to_zero_based(track_index, "track_index")
        di = _to_zero_based(device_index, "device_index")
        result = ableton.send_command("get_drum_pad_info", {
            "track_index": ti,
            "device_index": di,
        })

        device_name = result.get("device_name", "?")
        pads = result.get("filled_pads", [])
        lines = ["{0} — {1} filled pads".format(device_name, len(pads)), ""]
        for pad in pads:
            mute_str = " [muted]" if pad.get("mute") else ""
            solo_str = " [solo]" if pad.get("solo") else ""
            dev_names = []
            for chain in pad.get("chains", []):
                for d in chain.get("devices", []):
                    dev_names.append(d["name"])
            lines.append("  Note {0}: {1}{2}{3} → {4}".format(
                pad["note"], pad["name"], mute_str, solo_str,
                ", ".join(dev_names) or "empty"))
        return "\n".join(lines)
    except Exception as e:
        logger.error(f"Error getting drum pad info: {str(e)}")
        return f"Error getting drum pad info: {str(e)}"


@mcp.tool()
def delete_device(
    ctx: Context,
    track_index: Union[int, str],
    device_index: int = 0,
    device_name: str = "",
    device_path: str = "",
) -> str:
    """Delete a device from a track, or from inside a rack with device_path.

    Parameters:
    - track_index: Track number (1-based). Return tracks come after session tracks. Use "main" for the Main (master) track.
    - device_index: Device number (1-based).
    - device_name: Device name (alternative to device_index; top-level devices only).
    - device_path: Device inside racks, e.g. "1.1.5" (see get_chain_info for paths).
      Deletes only that device; the rest of its chain stays.
    """
    try:
        ableton = get_ableton_connection()
        ti = _track_ref(track_index)
        if (device_path or "").strip():
            result = ableton.send_command("delete_device", _device_ref(ti, device_path))
            return "Deleted {0} at {1}. {2} devices remaining in that chain.".format(
                result.get("deleted_device", "device"), device_path.strip(),
                result.get("remaining_devices", "?"))
        di = _optional_to_zero_based(device_index, "device_index")

        # Resolve by name if needed
        if device_name and di is None:
            info = ableton.send_command("get_track_info", {"track_index": ti})
            devices = info.get("devices", [])
            matches = [d for d in devices if d["name"].lower() == device_name.lower()]
            if len(matches) == 0:
                return "Error: Device '{0}' not found on track {1}".format(device_name, track_index)
            if len(matches) > 1:
                match_list = ", ".join("{0} (index {1})".format(d["name"], d["index"] + 1) for d in matches)
                return "Error: Multiple devices named '{0}': {1}".format(device_name, match_list)
            di = matches[0]["index"]
        elif di is None:
            di = 0

        result = ableton.send_command("delete_device", {
            "track_index": ti,
            "device_index": di,
        })

        return "Deleted {0}. {1} devices remaining.".format(
            result.get("deleted_device", "device"),
            result.get("remaining_devices", "?"))
    except Exception as e:
        logger.error(f"Error deleting device: {str(e)}")
        return f"Error deleting device: {_device_error(e)}"


@mcp.tool()
def get_track_deletion_status(ctx: Context) -> str:
    """Check whether session tracks can be deleted right now.

    Returns a quick safety summary so agents can avoid attempting deletes
    when Ableton's minimum-track constraint would block them.
    """
    try:
        ableton = get_ableton_connection()
        info = ableton.send_command("get_session_info")
        track_count = info.get("track_count", 0)
        max_deletions_now = max(0, track_count - 1)

        if track_count <= 1:
            return (
                "Track deletion blocked: 1 session track remaining. "
                "Ableton requires at least one session track. "
                "Create a new track before deleting."
            )

        return (
            "Track deletion available: {0} session tracks currently exist. "
            "You can delete up to {1} more track(s) before hitting Ableton's "
            "minimum-track limit."
        ).format(track_count, max_deletions_now)
    except Exception as e:
        logger.error(f"Error checking track deletion status: {str(e)}")
        return f"Error checking track deletion status: {str(e)}"


def _delete_block_reason(track):
    """Why delete_track should refuse this track without confirmation, or ""."""
    if track.get("is_group_track"):
        return "is a group track (deleting it also deletes the tracks inside)"
    c = _import_hygiene().track_content(track)
    parts = []
    if c["devices"]:
        parts.append("{0} device(s)".format(c["devices"]))
    if c["session_clips"]:
        parts.append("{0} session clip(s)".format(c["session_clips"]))
    if c["arrangement_clips"]:
        parts.append("{0} arrangement clip(s)".format(c["arrangement_clips"]))
    if parts:
        return "has " + ", ".join(parts)
    if c["arrangement_clips"] is None:
        return "could not be checked for arrangement clips"
    return ""


@mcp.tool()
def delete_track(
    ctx: Context,
    track_index: int = 0,
    track_name: str = "",
    confirm_has_content: bool = False,
) -> str:
    """Delete a track from the Ableton session.

    Safety: a track that holds anything (devices, session clips or arrangement
    clips), a group track, or a track whose arrangement could not be read is
    refused unless confirm_has_content=True. Only pass that after the user has
    confirmed this specific track should go.

    Parameters:
    - track_index: Track number (1-based). Use 0 to resolve by name instead.
    - track_name: Track name (alternative to track_index). If both are given, track_index takes priority.
    - confirm_has_content: Delete even though the track has content (user confirmed).
    """
    try:
        ableton = get_ableton_connection()
        info = ableton.send_command("get_session_info")
        track_count = info.get("track_count", 0)

        # Safety guard: Ableton requires at least one session track.
        if track_count <= 1:
            return (
                "Error: Cannot delete the last remaining session track. "
                "Ableton must always have at least one track. "
                "Create a new track before deleting."
            )

        # Resolve by name if no index given
        if track_index <= 0:
            if not track_name:
                return "Error: provide either track_index (1-based) or track_name."
            matched_index = None
            for i in range(track_count):
                t = ableton.send_command("get_track_info", {"track_index": i})
                if t.get("name", "").lower() == track_name.lower():
                    matched_index = i
                    break
            if matched_index is None:
                return f"Error: No track named '{track_name}' found."
            ti = matched_index
        else:
            ti = _to_zero_based(track_index, "track_index")

        if not confirm_has_content:
            t = ableton.send_command("get_track_info", {"track_index": ti})
            _merge_arrangement_counts(ableton, [t])
            reason = _delete_block_reason(t)
            if reason:
                return ("Not deleted: track {0} '{1}' {2}. If the user confirmed this track "
                        "should go, call again with confirm_has_content=True.").format(
                            ti + 1, t.get("name", "?"), reason)

        result = ableton.send_command("delete_track", {"track_index": ti})
        return "Deleted track '{0}'. {1} tracks remaining.".format(
            result.get("deleted_track", "unknown"),
            result.get("remaining_tracks", "?"),
        )
    except Exception as e:
        logger.error(f"Error deleting track: {str(e)}")
        return f"Error deleting track: {str(e)}"


@mcp.tool()
def navigate_device_preset(
    ctx: Context,
    track_index: Union[int, str],
    device_index: int = 1,
    chain_index: int = 0,
    direction: str = "next",
    device_path: str = "",
) -> str:
    """Navigate device presets (next/previous/current).

    Parameters:
    - track_index: Track number (1-based). Return tracks come after session tracks. Use "main" for the Main (master) track.
    - device_index: Device number (1-based, default 1).
    - chain_index: Chain number inside a rack (1-based, 0 = no chain). Reaches only
      the first device of that chain; use device_path for any other device.
    - direction: "next", "previous", or "current".
    - device_path: Device inside racks, e.g. "1.1.5" (see get_chain_info for paths).
    """
    try:
        ableton = get_ableton_connection()
        ti = _track_ref(track_index)
        if (device_path or "").strip():
            ref = _device_ref(ti, device_path)
        else:
            ref = {
                "track_index": ti,
                "device_index": _to_zero_based(device_index, "device_index"),
                "chain_index": _optional_to_zero_based(chain_index, "chain_index"),
            }
        result = ableton.send_command("navigate_preset", dict(ref, direction=direction))

        preset_name = result.get("preset_name", "?")
        preset_idx = result.get("preset_index", 0)
        preset_count = result.get("preset_count", 0)
        device_n = result.get("device_name", "?")

        if direction == "current":
            return "{0}: current preset is '{1}' ({2}/{3})".format(
                device_n, preset_name, preset_idx + 1, preset_count)
        return "{0}: loaded preset '{1}' ({2}/{3})".format(
            device_n, preset_name, preset_idx + 1, preset_count)
    except Exception as e:
        logger.error(f"Error navigating preset: {str(e)}")
        return f"Error navigating preset: {_device_error(e)}"


# Main execution
def main():
    """Run the MCP server"""
    mcp.run()

if __name__ == "__main__":
    main()
