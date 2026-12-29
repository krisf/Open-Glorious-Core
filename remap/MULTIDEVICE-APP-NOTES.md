# G20 — Multi-device + protocol fixes applied to open-glorious-core

All findings from the two-identical-GMMK-Pro-WB session (2026-12-28) applied to
the desktop app (`src/open_glorious_core/`) and pinned by 694 passing tests
(including 8 new device-free multi-device tests in `tests/test_multidevice.py`).

## 1. Multi-device isolation (stable USB port identity)
- `device.py`: `_has_config_signature()` accepts bare or `/dev/hidrawN` names;
  `enumerate_boards()` normalizes `config` to a bare hidraw name.
- `app.py` `_group_devices()`: adds `device_id`, `config_hidraw`, `selected`,
  and deduplicated `interfaces`. Two boards with identical name/VID/PID differ
  only by `physical_id` (`5-1.2` vs `5-1.3.3`).
- `backend.py`: `StockGmmkProBackend(..., device_id=...)` and
  `create_targeted_backend(hidraw, device_id)` bind a backend to ONE explicit
  config hidraw — never auto-detect.
- `app.py` `select_device()` (`POST /api/device/select`): with >1 board,
  startup does NOT auto-select (no lexical `hidraw11 < hidraw7` gamble); the
  UI requires an explicit card click. Selection switches the backend, loads
  THAT board's local store record (preserving the board's active profile/layer),
  and clears any armed verify timer from the previous board.
- `_assert_target_consistent()` guards EVERY backend IO call: refuses writes
  if the selected board is unplugged or its hidraw node was renumbered.
- `store.py` / `app.py`: store records are keyed by `device_id` under
  `devices.<physical_id>`, so macros, lighting and settings never leak between
  identical boards.
- UI (`index.html`, `app.js`, `styles.css`): device cards show USB port id and
  Selected state, are clickable, and call `/api/device/select`; active board
  drives all panels.

## 2. 15-bit macro delay cap + explicit splitter
- `backend.py` `MACRO_DELAY_MAX = 0x7FFF` (32767 ms), replacing 0xFFFF: byte 0
  bit 7 is the keydown flag, so wire delays are 15-bit; 0xFFFF is the
  Repeat-While-Holding sentinel. `build_macro_events_bytes()` rejects >32767.
  `store.py` validation, `app.js` inputs (all 11 literals), `index.html`
  (`max="32767"`), and JS/Python test pins updated.
- `backend.py` `split_long_macro_delays()` + `POST /api/macro/split`
  (`controller.split_macro_delays`): explicit expansion of any wait >32767 ms
  into `<=30000 ms` steps using redundant keyups of the SAME real key, plus a
  1 ms trailing terminator (Toggle loop ignores the last event's delay).
  Never called implicitly on save. UI adds a "Split long delays" button.
- Device-proven 2-minute Space loop:
  `20 + 30000*3 + 29980 + 1` → `80142c75302c75302c75302c751c2c00012c`,
  measured 120.018 s cadence, clean 21 ms down/up, no stuck Space.

## 3. Vendor CORE 2.1.23 / wheelguard frame spacing
- `app.py` `_macro_stage()`: order `0x04`+`0x05` → `0x03` → `0x09` → lighting
  → double commit (`[0x01, 0x01]`), with `MACRO_FRAME_PAUSE = 0.15 s` between
  key frames and `MACRO_COMMIT_PAUSE = 0.55 s` between commits (module
  constants, zeroed in device-free tests). Matches CORE/wheelguard
  `DELAY_KEYS` / `DELAY_LONG`.
- 256-byte feature-report wire length only (`320F:5092`); 264/248/32 fail
  with Broken pipe on hardware.

## 4. GUI macro-assign write fix (G20 FIX, 2026-12-28)
- **Symptom:** GUI saved M1 (Toggle Space, repeat=2) and assigned it to F12
  (slot 12) in the store, but F12 never played the macro. The live app log
  showed `apply-keymap: bind (3,1)` with NO macro stage: the matrix write
  aborted before `_macro_stage` ran.
- **Root cause:** `_write_keymap_matrix()` compared the GET mirror against
  `wire_bytes`, which carries `code=MacroID (0x00)` + type `0x05` at assigned
  slots. The WB GET mirror is a static boot snapshot echoing the PHYSICAL
  key (`0x45` F12, type `0x01`), so verification always false-errored:
  `first difference at slot 12: mirror 0x45, payload 0x00`.
- **Fix:** `set_keymap_codes()` / `_write_keymap_matrix()` accept optional
  `verify_codes` (bytes or tuple of acceptable mirrors; default unchanged).
  `apply-keymap` passes `(raw_bytes, wire_bytes)` when `macro_slots` is
  non-empty — still strict on every other slot — so the matrix write
  succeeds and `_macro_stage` sends `0x04` + `0x05` + double commit.
- **Regression test:** `test_gui_macro_assign_write_passes_static_mirror_verification`
  in `tests/test_multidevice.py` (static mirror with physical 0x45 at slot 12;
  asserts cmd order `[0x01,0x03,0x04,0x05,0x01,0x01]`, Toggle `FF FF`
  (device-proven 2026-12-29, G22 — was pinned `00 00` before the map fix),
  type 0x05, code 0x00). Suite: **695 passed**.

## Verification
- `PYTHONPATH=src:.deps /usr/bin/python3 -m pytest tests/ -q` → **695 passed**
  (686 before G20; +9 new tests).
- `node --check src/open_glorious_core/static/app.js` → OK.
- Live read-only controller smoke with both boards plugged in: ambiguity gate
  fires (`ok: False`, "2 GMMK boards detected; select one by USB port"), then
  `/api/device/select` binds `5-1.2 → hidraw7` and `5-1.3.3 → hidraw11`.
- Real-browser UI pass: two device cards with USB port labels, click selects
  `5-1.2`, macro delay inputs capped at `32767`, "Split long delays" wired.
- `~/.local/share/open-glorious-core/store.json` SHA unchanged across all
  verification: `83f32d52c2a28844…`.
- Research evidence: `remap/GITHUB-MACRO-RESEARCH.md`; working isolated
  programmer: `remap/program_second_gmmk.py`; proof capture:
  `remap/second-board-programmed/valid15bit-capture.jsonl`.

## 5. Resident onboard-flash proof (2026-12-28, no software writes during capture)
- `--flash-resident --yes` wrote the 2-minute Toggle Space macro to `5-1.2`
  profile 3/1 (`resident-20261228T145903Z-38da3b06.json`).
- F12 tap capture `~/.hermes/cache/scratch/f12-resident-verify.jsonl` showed
  clean Space down/up at `+15.872/+15.893 s` and 30.001 s timer ticks at
  `+45.895/+75.896/+105.898 s`.
- Uninterrupted 145 s capture with NO F12 press and NO app writes
  (`~/.hermes/cache/scratch/f12-two-fire-proof.jsonl`): Space down/up at
  `+0.012/+0.034 s` and `+120.036/+120.058 s` → **120.024 s interval**,
  22 ms clean press, 30 s ticks at `+30.036/+60.039/+90.041/+120.024`.
- Confirms onboard flash loop runs from the keyboard alone (any PC, no software).

## 6. G21 (2026-12-29) — cmd 0x04 selector off-by-one + all-profile resident flash
- **Symptom:** the onboard macro played in the session it was flashed, then was
  gone on the work PC ("macro is disappearing").
- **Selector bug:** `_build_macro_type_table_report()` sent `[2]=profile+1,
  [3]=layer+1` on an ALREADY 1-based API — profile 3 / layer 1 went out as
  `4 / 2` (out-of-range profile selector). Vendor `SendMacroType2Device` sets
  `[2]=iProfile+1, [3]=iLayerIndex+1` with 0-based internal indexes, i.e. the
  SAME wire values as cmd 0x03/0x09/0x01. Fixed: selector bytes now equal the
  1-based profile/layer passed (tests updated: `test_type_table_report_pinned...`,
  `test_macro_type_table_wire_is_256`, `test_macros.py` header note).
- **`--flash-resident --all-profiles`:** writes the identical config (2-min
  Toggle macro + nav map + lighting off) to profiles 1, 2 and 3 and re-asserts
  the active profile/layer in the last block, so a profile switch on another
  PC (FN+CTRL+Up/Down) can no longer look like "the macro disappeared".
  Each block is byte-identical to the proven single-profile sequence.
- Re-flashed `5-1.2` 2026-12-29 13:19Z:
  `remap/second-board-programmed/resident-20261229T131913Z-38da3b06.json`
  (`profiles_written: [1, 2, 3]`).
- Suite after G21: **695 passed** (`PYTHONPATH=src:.deps /usr/bin/python3 -m
  pytest tests/ -q`).

## 7. G22 (2026-12-29) — repeat-mode map was inverted: Toggle = 0xFFFF (device-proven)
- **Symptom after G21:** with the 0x04 table finally landing on the right
  profile/layer, F12 fired ONE Space and then stopped at the cycle wrap
  (ticks kept firing to +120 s, no second Space; captures 13:56Z and 14:05Z).
- **Cause:** `MACRO_TYPE_BY_REPEAT` assumed arrMacroType index order
  (No Repeat, Hold, Toggle) → Toggle = 0x0000. The firmware indexes the vendor
  array `[0x01, 0xffff, 0x00]` by the Magneton-style enum (Count=0, Toggle=1,
  Hold=2): Count→0x0001, Toggle→0xFFFF, Hold→0x0000. The pre-G21 selector bug
  meant the table never landed, so the firmware DEFAULT (toggle) masked this.
- **Probe** (12 s cycle, only the mode value varied; `--probe` flag):
  0x0000 → played once; 0x0001 → played once; **0xFFFF → loops**
  (Space 14:14:10.277 → 22.292 → 34.308 → 46.419, 12.02 s apart). F12 press
  while looping stops it (toggle), verified 14:17:14 (12 s probe loop stopped).
- **Fix:** `MACRO_TYPE_BY_REPEAT = {0: 0x0001, 1: 0x0000, 2: 0xFFFF}`,
  `MACRO_TYPE_WIRE_PAIRS = {0: (00,01), 1: (00,00), 2: (FF,FF)}`; tests updated
  (test_macros, test_g19_fix2_wire_length, test_multidevice); README protocol
  table + delay cap (32767) fixed.
- **Trap:** the new `probe` parameter name collided with the existing local
  `probe` (config-mirror bytes) → always truthy → the first "final" flash
  wrote the 12 s probe stream. Renamed to `probe_cycle`.
- **Final flash:** `--flash-resident --repeat 2 --all-profiles --yes` →
  `resident-20261229T141722Z-38da3b06.json` (repeat 2 = 0xFFFF, cycle 120000,
  wire `80142c75302c75302c75302c751c2c00012c`, profiles [1,2,3]).
- **Device proof:** F12 14:17:50.55 → Space 14:17:50.601; next Space
  14:19:50.623 = **120.022 s later**, 30 s ticks at +30/+60/+90
  (`~/.hermes/cache/scratch/f12-final-verify.jsonl`).
- First press after a flash did not fire a Space (tick+commit only); the
  second press started the loop immediately — same shape seen 2026-12-28.
- **Replug gate PASSED (2026-12-29):** unplug/replug (watcher re-resolved the
  node at 14:23:07Z) then ONE F12 press → Space 14:23:08.947, then
  14:25:09.059 (+120.112 s) and 14:27:09.082 (+120.024 s), 30 s ticks
  throughout (`~/.hermes/cache/scratch/f12-final-verify.jsonl`). The onboard
  Toggle loop survives a power cycle — "works on another PC" device-proven.
- Suite after G22: **695 passed**.

## 7. G23 (2026-12-29) — stop→restart latch diagnosis + two-key Toggle (`--off-slot`)

- **Problem reported:** after stopping the Toggle loop with F12, pressing F12 again
  does not restart it; user has to unplug/replug. Board unplugged at diagnosis
  time, so this is derived from the existing captures, not a new live probe.
- **Capture evidence (`f12-final-verify.jsonl`):**
  - 14:17:14.290 F12 while looping → tick + `01`, no more ticks (clean STOP).
  - 14:17:48.628 F12 while stopped → `04 f8 80 0c` + tick + `01`, **zero 30 s
    ticks / no Space** → press swallowed.
  - 14:17:50.550 F12 (1.92 s later) → Space 45 ms later, loop runs at 120 s.
  - 14:21:14.749 F12 while looping → clean STOP.
  - 14:23:07 replug → 14:23:08.95 ONE F12 press → Space, 4 cycles at 120.02 s.
  - Same shape 2026-12-28: 14:54:53.97 swallowed → 14:55:04.36 started.
- **Diagnosis:** firmware Toggle trigger latch after the stop path. `04 f8` /
  tick / `01` appear on ignored presses too, so they do not prove the toggle
  flipped. Power-cycle clears RAM. Not a lost macro / bad `0xFFFF` word — do
  NOT re-flash to "fix" it. No firmware flashing is permitted, so the latch
  code itself cannot be patched.
- **Design fix that keeps `0xFFFF` Toggle:** two-key toggle. Bind the same
  MacroID 0 (`0xFFFF`) to F12 (slot 12, START) and a dedicated OFF key
  (`--off-slot 11` = F11, slot 11, STOP). Never press the same key to stop and
  start, so no same-key trigger latch. Implemented in `program_second_gmmk.py`:
  `macro_slot_map()`, `build_target_matrix(off_slot)`, type table for all macro
  slots, artifacts record `off_slot` and `macro_slots`.
- **Dry-run proof (no device IO):** `--plan --off-slot 11` → slot 11 `0x44→0x00`
  type `0x01→0x05`, slot 12 `0x45→0x00` type `0x01→0x05`, cmd `0x04` `ffff`
  at both slots, 695 tests passed.
- **DEVICE-PROVEN (2026-12-29, `f12-g23-twokey-proof.jsonl`):** flashed
  `--flash-resident --repeat 2 --all-profiles --off-slot 11 --device-id 5-1.2
  --yes` → `resident-20261229T204432Z-38da3b06.json` (`macro_slots
  {'11':0,'12':0}`, `ffff` at both, `cycle_ms 120000`, profiles `[1,2,3]`).
  - Initial F12 20:44:52.745 → Space .756, next Space 20:46:52.953
    (+120.197 s), 30 s ticks throughout.
  - Cycle 1: F11 20:47:10.050 (stop) → F12 20:47:18.143 (start) → Space
    20:47:22.990 (+4.85 s), next Space 20:49:23.039 (+120.049 s), then
    20:51:23.062 (+120.023 s).
  - Cycle 2: F11 20:51:32.013 (stop, ticks vanish — no 20:52:23/20:52:53
    ticks) → F12 20:51:38.350 → Space 20:51:53.097 (+14.75 s).
  - Cycle 3: F11 20:52:11.337 (and again 20:52:56.937) → F12 20:53:15.993
    → Space 20:53:23.138 (+7.15 s), next Space 20:55:23.184 (+120.046 s),
    30 s ticks continuous to capture end.
  - **3/3 OFF→ON cycles succeeded with zero replugs.** First Space after a
    restart lands on the next 30 s timer boundary (4.85 / 14.75 / 7.15 s ≤ 30 s),
    then locks to 120.0 s cadence. Two-key Toggle (F12 START, F11 STOP) is
    the reliable Toggle design — no profile-gated fallback needed.

