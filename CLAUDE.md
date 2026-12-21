# AbletonMCP Extended: working notes for Claude

Fork: jamiebuxxx/ableton-mcp-extended. `MCP_Server/server.py` is the MCP server (tools stay thin);
`AbletonMCP_Remote_Script/__init__.py` runs inside Live and answers JSON commands on TCP 9877.

## Layout and code style
- Pure logic lives in small modules with unit tests: `mixcheck.py` (rules, intent),
  `songcheck.py` (whole-song aggregation and the analyze_song job), `analyzer_link.py` (UDP/OSC
  from the analyzer), `mixanalysis.py` (stem files), `hygiene.py`, `snapshots.py`.
- server.py imports them with the sibling-module pattern (`_import_mixcheck()` and friends):
  try `import mixcheck`, fall back to `from MCP_Server import mixcheck`. Keep that for new modules.
- numpy only where needed and imported lazily (stem analysis). Live analysis is standard library only.
- Tools expose 1-based track numbers; the Remote Script is 0-based (`_to_zero_based`).
- Devices inside racks: `device_path` ("1.1.5" = track device 1, chain 1, device 5; nested racks
  add `.chain.device`). It stays a 1-based string end to end; the Remote Script's
  `_resolve_device_path` is the one parser/resolver, used by every device handler. Without
  `device_path` the legacy `device_index`/`chain_index` path is untouched (chain_index = first
  device of the chain). Path payloads also send `device_index: -1` so an old Remote Script fails
  instead of acting on device 1. `get_chain_info` prints paths; snapshots store `rack_devices` by path.

- The Main (master) track: tools take `track_index="main"`; `_track_ref` maps it to
  `MAIN_TRACK_INDEX` (-100), which the Remote Script's `_resolve_track` turns into
  `song.master_track`. The Main analyzer uses the reserved Track ID 127 (`analyzer_link.MAIN_TRACK_ID`)
  and is reported apart from the tracks.
- Loads keep the MCP Mix Analyzer last (`_keep_analyzer_last`, via `Song.move_device`).
- Playback: `start_playing()` ignores a position set while stopped, so the Remote Script remembers
  it and uses `continue_playing()`.

## Studio conventions
- Track names: strict snake_case, hardware names in caps (`DFAM_Kick_Dry`, `NGEN_DrmGn`).
  Hyphenated hardware names stay whole: `OP-XY`, never `OP_XY`.
- Mix rules: drums and percussion forward; kick and snare mono; bass mono under ~120 Hz;
  stems go to Mixbus 12 afterwards. Mix checks judge post-fader levels by default;
  `levels="pre"` is an opt-in gain-staging pass.
- Never auto-assign roles or hide flags; the user confirms via `mixcheck_accept`.
- Faders never above 0 dB: `set_track_volume` refuses > 0.85 unless `allow_above_0db=True`.
- Empty tracks: only when no devices, no session clips and no arrangement clips (unknown = not empty).
  `delete_track` refuses tracks with content unless `confirm_has_content=True`.

## Talking to Live
- All Live commands must be serialized. `AbletonConnection.send_command` and
  `get_ableton_connection` hold `_live_lock` (an RLock); never bypass it or open a second socket.
- The analyzer streams to UDP 127.0.0.1:9879. Only one client may listen at a time: one MCP
  server process, and within it analyze_song owns the port while it runs (analyzer_listen and
  live_mixcheck refuse). Do not listen from a CLI session while the Claude Desktop session is.
- Don't touch the user's Live session from a CLI session unless asked; hand them the exact
  tool calls to run in the Desktop session instead.

## Reloading after changes
- `MCP_Server/*` changes: restart Claude Desktop (it runs the server from this working tree, so
  the checked-out branch is what runs).
- `AbletonMCP_Remote_Script/*` changes: restart Live (or reselect the control surface).
  Install location per OS: see INSTALLATION.md.

## MCP Mix Analyzer (Max for Live device)
- Build both variants (48 kHz "MCP Mix Analyzer", 44.1 kHz "MCP Mix Analyzer 44k"):
  `python3 max_device/build_analyzer.py` -> `max_device/dist/` (gitignored). It reads a template
  from `~/Music/Ableton/User Library`.
- Install: copy the .amxd files to Ableton User Library > Presets > Audio Effects > Max Audio Effect
  (`~/Music/Ableton/User Library/Presets/Audio Effects/Max Audio Effect/`). `analyzer_setup` loads
  them from there and sets each device's Track ID to its track number.
- The device sits at the end of the chain, before the fader; the server adds fader gain.

## Tests
- `.venv/bin/python -m pytest tests/unit -q` (system python has no pytest). No unit test may need
  Live: mock `get_ableton_connection` and `analyzer_link.listen`. Patch modules through
  `server._import_*()` because tests can load both `songcheck` and `MCP_Server.songcheck`.
- `tests/integration` needs a running Live and is deselected by default (`-m integration`).
- Standard run: `scripts/run_tests.sh` (unit; `--integration` needs Live; extra args go to pytest).
  Reports go to `test_reports/<timestamp>/` (summary.txt, pytest.log, junit.xml), newest at
  `test_reports/latest`; the folder is gitignored.

## Git
- Feature branch + PR per topic; small commits, one topic each. The user pushes/merges unless asked.
- End every commit message with `Co-Authored-By: Claude <noreply@anthropic.com>`.
- No force pushes, history rewrites, `reset --hard` or `branch -D`.
- Never commit `setup_claude_mcp.sh` (deliberately untracked).
