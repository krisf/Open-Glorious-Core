# G24 — Toggle macro workflow + e2e UI assessment (2026-12-29)

## Method / limits
- Read-only walkthrough of the served app (`GET /`, `/app.js`, `/api/state`) plus
  the full HTML/CSS/JS source. **Zero keyboard writes**; device state read only.
- A live browser screenshot pass was attempted but blocked by the user-consent
  gate, so visual findings below come from DOM structure + CSS tokens, not
  rendered pixels. No claim of pixel-level verification is made.

## Toggle macro workflow (implemented)
Device-proven WB5092 facts encoded in the UI:
- `0xFFFF` Toggle latches when the **same key** stops and restarts playback;
  reliable pattern is **START key + separate STOP key** bound to the same MacroID.
- Delays are 15-bit (`1..32767`); long waits must be split into `<=30000 ms`
  Up steps. The 120 s Space cycle is `20 + 30000*3 + 29980 + 1` → wire
  `80142c75302c75302c75302c751c2c00012c`, 120.0 s measured.

Controls in `#macro-toggle-helper` (shown **only** when Toggle repeat is selected):
1. Loop template selector (Space every 30 s / 1 min / 2 min device-proven) +
   "Load template" → sets `repeat=2` and wire-safe split steps in one click.
2. STOP key picker built from `KEYMAP_SLOT_TABLE` (free keycap slots, F11 default),
   "Assign STOP" → `POST /api/macro/assign` on the same MacroID.
3. 4-step live checklist: Save macro steps → Assign START key (Remap drawer) →
   Assign separate STOP key → `Write macros to keyboard`.
4. Warning when a Toggle macro has exactly one assigned key.

Pure helpers (`[PURE-MACRO-START]..END`): `buildPeriodicToggleSteps`,
`macroAssignedSlots`, `toggleMacroChecklist`, `toggleMacroWarning` — node-tested
in `tests/test_macros_js.py` (698 tests total green, `node --check` OK).

## Simplifications applied now (functionality retained)
- Progressive disclosure: Toggle setup card only appears for Toggle macros.
- Shorter Toggle radio copy; the latch explanation lives once in the helper.
- "Split long delays" hidden unless a draft actually has a `>32767 ms` step
  (manual inputs are already capped at 32767), removing a dead button.
- Checklist is a compact 2-column list using existing success/accent tokens;
  no new modal or wizard surface.

## Further simplification opportunities (not applied — larger contract changes)
1. **One primary write surface.** Both the Remap panel and the Macros panel show
   `Write macros to keyboard` (`#macro-apply` and `km.writeButton`, both call
   `writeKeymapBuffer`). Keep one primary button in the workspace header and
   turn the Macros chip into a pointer to it. Tests pin both element IDs.
2. **Collapse "Brightness & Speed" into Effects.** Two sliders occupy a whole
   ~140 px panel above the effects grid; an inline row in the Effects header
   saves vertical distance to Remap/Macros.
3. **Make the hero keyboard render collapsible / shorter on <1000 px viewports.**
   `.device-stage` sits above every control; on a 900 px window the Macros panel
   is several scrolls away.
4. **Sticky section jump chips** (Lighting · Remap · Macros) in the workspace
   header to avoid long linear scrolling.
5. **Merge the two Macro-panel explanatory notes** (`.macro-col-hint` +
   `MACRO_FOOTER_NOTE`) into one sentence; `FOOTER_NOTE` is an exact string pin
   in `tests/test_macros_js.py`, so this requires a coordinated test update.

## Verified
- `698 passed`, `node --check` OK, `scripts/check-launcher.sh` OK.
- Installed venv copy matches repo, app relaunched on `DISPLAY=:0`, served HTML
  and JS contain the new workflow, `/api/state` shows `macros['0'].repeat=2` and
  `macro_slots={'11':0,'12':0}` (the live two-key toggle board).
