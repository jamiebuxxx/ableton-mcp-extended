# apply_fix: design (not built)

Goal: turn one mix-check finding into concrete, reversible device changes, always as
**preview -> snapshot -> apply -> undo**, and never without the user's confirmation.

## Tool surface

```
apply_fix(track, flag, apply=False, variant="")   -> preview (default) or apply one fix
undo_fix(fix_id="latest")                          -> reverse a fix applied by apply_fix
list_fixes()                                       -> fixes applied this session, with ids
```

- `apply=False` (default) returns the plan only: the finding it answers, the exact devices and
  parameter values, and what undo will do. Nothing in Live changes.
- `apply=True` requires the same `(track, flag)` to have been previewed in this session, and the
  finding to still be present in the latest report (live_mixcheck / analyze_song / analyze_stems).
  This makes "confirm" a separate call by design: Claude previews, the user says yes, Claude applies.
- Flags accepted with `mixcheck_accept` are refused ("marked intentional on <date>; un-accept it first"),
  including `track="*"` and `flag="*"` entries. `apply_fix` never edits the intent file.
- One fix per call; no "fix everything".

## Flow per apply

1. Re-read the target track (`get_track_info`) and check that the plan still matches: same track
   name and device list as at preview time. Otherwise stop and preview again.
2. `save_snapshot(label="apply_fix <track> <flag>")` (names, volume, pan, plugin parameters).
3. Apply the steps, recording each one in a fix journal (in the mixcheck folder next to the set, like
   intent.json): device added (track, device index, name), parameter (device, name, old -> new),
   fader (old -> new), clip gain (clip, old -> new).
4. Return what changed and the fix id. Suggest re-running live_mixcheck on the same section.

`undo_fix` replays the journal backwards: it restores parameters and the fader from the old values,
and deletes the devices the fix added (`delete_device`, only when the device at that index still has the
recorded name). It never deletes a device the user added. The snapshot is the fallback for values.

## Finding -> change map (starting points, always shown in the preview)

| Flag | Change |
|---|---|
| `sub_rumble` | EQ Eight: band 1 high-pass 48 dB/oct at 35-40 Hz (reuse an existing EQ Eight at the end of the chain if there is one) |
| `low_cut_needed` | EQ Eight band 1 high-pass 12-24 dB/oct at 90-120 Hz (80 Hz for fuller roles) |
| `mud` | EQ Eight bell -2..-3 dB at ~300 Hz, Q 1.2 |
| `harsh` | EQ Eight bell -2 dB at ~3.5 kHz, Q 1.5 |
| `dull` | EQ Eight high shelf +2..+3 dB at 8-10 kHz |
| `resonance` | EQ Eight bell at the reported frequency, -(prominence-4) dB capped at 6, Q 8 |
| `not_mono` (kick/snare) | Utility Width 0% |
| `bass_wide_low`, `wide_lows` | Utility Bass Mono on, frequency 120 Hz |
| `phase_issue` | Preview only: suggest Utility polarity flip on one side; the user decides (no auto apply) |
| `over_dynamic` | Compressor: ratio 3:1, attack 20-30 ms, auto release, threshold set from the measured rms to land at 2-4 dB GR |
| `over_compressed` | Preview only: points at the compressor/limiter that is squashing it (no auto apply) |
| `peak_hot`, `clipping` | Track fader down by the suggested dB, or clip gain if the fader is already low |
| `very_quiet` (pre mode) | Clip gain toward -12 dBFS peaks; beyond +24 dB, preview only with the capture-gain note |
| `level_hierarchy`, `drums_back` | Fader moves capped at 6 dB per step |
| `kick_bass_clash`, `band_crowded` | Preview only: lists the options (bass cut, sidechain); needs a routing decision |

## Existing MCP tools it would use

- Reading state: `get_track_info`, `get_track_volume`, `get_device_parameters`, `get_arrangement_info`
- Safety: `save_snapshot`, `restore_snapshot` (values only), the mixcheck intent file (read only)
- Changes: `load_instrument_or_effect` / `load_browser_item` (EQ Eight, Utility, Compressor),
  `set_device_parameter`, `set_track_volume`, `set_arrangement_clip_property` (`gain` on
  arrangement clips), `delete_device` (undo), `set_device_enabled` (bypass a fix temporarily for A/B)
- Checking: `live_mixcheck`, `analyze_song_*`, `analyze_stems`

## Missing in the Remote Script

1. **Insert a device at a position.** `load_browser_item` always appends to the end of the chain. A
   high-pass should usually go first and the analyzer must stay last, so we need
   `load_browser_item(track, uri, device_index)` or `move_device(track, from, to)`
   (Live: `song.move_device`).
2. **Session clip gain.** Arrangement clip gain is settable; session-view clips are not
   (`clip.gain` on `ClipSlot.clip`).
3. **Undo hook.** `song.undo()` / `song.can_undo` would give a "one Live undo step" fallback; the
   journal is still the main mechanism, because Live's undo stack mixes in the user's own edits.
4. **Undo step grouping (nice to have).** `song.begin_undo_step()` / `end_undo_step()` around a fix so a
   single Cmd+Z reverses it in Live.
5. **Utility polarity and Bass Mono by name.** These work through `set_device_parameter` already, but
   parameter names differ between Live versions; add a lookup table with a test per version.

## Open questions

- Should the journal survive a server restart (file) or only the session (memory)? Proposal: a file,
  so undo works after a Claude Desktop restart.
- Where to insert EQ when the chain has hardware I/O (External Audio Effect) or a rack: before the
  analyzer at the end, or at the start? Proposal: the end, before the analyzer, so it shapes what the
  analyzer measures.
