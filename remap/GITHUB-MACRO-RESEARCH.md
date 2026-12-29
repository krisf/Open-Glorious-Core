# GitHub research — GMMK Pro WB (320F:5092) repeat macros

Research date: 2026-12-28. Read-only research; no device writes performed in this round.
The second keyboard remains unplugged (original keyboard's Space works normally).

## Headline root cause

**Macro event delays are 15-bit: 1..32767 ms (0x7FFF), NOT 1..65535 ms.**

In the cmd-0x05 macro step, byte 0 is `(delay >> 8) | (0x80 if keydown)`, byte 1 is `delay & 0xFF`, byte 2 is the HID usage. Bit 7 of byte 0 is the keydown flag, so only 15 bits remain for the delay. Any delay >= 32768 ms corrupts the firmware's macro timer — matching our live measurements:

| Attempted delays (ms) | Observed Space cadence | Verdict |
|---|---|---|
| 20 + 1000 + 2000 + 1 | 3.036 s repeat (exact) | valid, <= 32767 |
| 20 + 65535 + 54445 | 1 tap, no repeat; 65535 = 0xFFFF sentinel | invalid |
| 20 + 60000 + 59980 + 1 | 54.5 s, then 27.2 s (irregular), left Space stuck down on `hidraw10` | invalid |
| **20 + 30000×3 + 29980 + 1** | **not yet tested** — all delays <= 32767, sums to 120000 ms | **correct encoding** |

Second quirk (independently confirmed): the **last event's delay is ignored** when Toggle mode wraps. Our 3 s calibration (20+1000+2000+1 → 3.036 s) and the vendor's `MagnetonMacro.ts` ("The last element's post-delay is 1 ms for now") both confirm this, so a 1 ms trailing terminator is required.

## Primary GitHub code samples

### 1. `djshiye/wheelguard` — `wheelguard/hw/gmmk.py` (Python, MIT)
https://github.com/djshiye/wheelguard/blob/main/wheelguard/hw/gmmk.py
https://github.com/djshiye/wheelguard/blob/main/docs/gmmk-protocol.md

Decoded from Glorious CORE 2.1.23. Key constants and validator:
```python
MAX_MACRO_EVENTS = 82
MACRO_MODES = {"once": 1, "repeat": 0xFFFF, "toggle": 0}
DELAY_KEYS = 0.15
DELAY_LONG = 0.55

def macro_problem(events):
    for e in events:
        if not isinstance(e.get("code"), int) or not 4 <= e["code"] <= 231: ...
        if not isinstance(e.get("delay"), int) or not 1 <= e["delay"] <= 0x7FFF:
            return "Delays are 1 to 32767 ms."

def macro_frame(slot, events):
    f = _frame(CMD_MACRO_DATA)   # 264-byte buffer, report ID 7, cmd 0x05
    f[2] = slot                  # 1..10 (MacroID 0..9 on the wire in CORE's TS)
    for i, e in enumerate(events):
        off = 8 + i * 3
        f[off]     = (e["delay"] >> 8) | (0x80 if e["type"] == "press" else 0)
        f[off + 1] = e["delay"] & 0xFF
        f[off + 2] = e["code"]
```
Frame order / pauses (from `docs/gmmk-protocol.md` and `wheelguard/gui/keyboard.py`):
- macro mode `0x04` and each used macro `0x05`, 150 ms apart
- key assignment `0x03`, 150 ms
- profile commit `0x01` **twice**, 550 ms apart (Pro only, `commit_keys: True`)
- all frames padded to the descriptor's feature-report size (256 bytes on this board)

### 2. `OpenMouse-Project/keyboard-protocol` — `src/glorious/index.ts` (TypeScript)
https://github.com/OpenMouse-Project/keyboard-protocol/blob/main/src/glorious/index.ts
https://github.com/OpenMouse-Project/keyboard-protocol/blob/main/docs/glorious-support.md

Port of Wheelguard commit `e34953e`. Same 15-bit cap:
```ts
export interface GloriousMacroEvent {
  type: "press" | "release";
  code: number;                 // HID keyboard usage, 4..231
  /** Milliseconds until the next event, 1 to 32767. */
  delay: number;
}
if (!Number.isInteger(e.delay) || e.delay < 1 || e.delay > 0x7fff)
  return "Delays are 1 to 32767 ms.";
f[off]     = (e.delay >> 8) | (e.type === "press" ? 0x80 : 0);
f[off + 1] = e.delay & 0xff;
f[off + 2] = e.code;
```
Explicitly lists our exact board `320F:5092` as `gmmk-pro-ansi-alt` (ANSI with `/` and `\` swapped in the map), GMMK protocol, feature report 7, `macros: true`, `commitKeys: true`. Both projects state their frames are **unverified on hardware** — our live captures supply the hardware verification.

### 3. Vendor CORE 2.1.22 (local extracted source)
`~/scratch/project-archive-20261126/scratch/prevart/src_extracted/.../keyboard__GmmkSeries.ts`
`MacroToData()` encodes `iDelay >> 8 | 0x80`, `iDelay & 0xFF`, `KeyCode`; `SetMacroDataToDevice()` copies 248 bytes into a 264-byte report at [8..255] with 100 ms post-frame delay. `Magneton__MagnetonMacro.ts` line 122: "The last element's post-delay is 1 ms for now".

### 4. Alternative firmware (if stock macro engine remains unusable)
`arkku/aakbd/gmmkpro1/README.md` — QMK/TinyUSB firmware for GMMK Pro rev1 (STM32F303, DFU bootloader `dfu-util -d 0483:DF11`), with QMK macros, layers, Vial support (`VIAL_ENABLE=1`). Requires replacing stock firmware via DFU; not attempted.

## Corroborating community reports (Reddit live OAuth via redditkit)
- `r/glorious/comments/1hy2b6m/` "Macros ignore timestamps" — recorded 15,592 ms wait + 100 ms click with Toggle; CORE "completely ignores the timestamps and spams left click (±126 clicks/15s)", same for Repeat While Holding. Exact same failure class as our long-delay attempts.
- `r/glorious/comments/po9ru9/` "Macros problem in Glorious Core: Repeating when 'No Repeat' Is selected" — stale macro state across edits, matching the stuck-Space symptom when overwriting macro data mid-playback.
- `r/glorious/comments/1d019di/`, `tigvuk`, `vcjrwb`, `1ozmuiz` — broader CORE macro reliability/delay complaints.

## Correct 2-minute Space macro (to test once the new board is replugged)

All delays <= 32767 ms, all keycodes 0x2C (44, valid 4..231), 6 events (<= 82):
```
e0: down 0x2C, delay 20      -> 80 14 2C
e1: up   0x2C, delay 30000   -> 75 30 2C
e2: up   0x2C, delay 30000   -> 75 30 2C
e3: up   0x2C, delay 30000   -> 75 30 2C
e4: up   0x2C, delay 29980   -> 75 1C 2C
e5: up   0x2C, delay 1       -> 00 01 2C   (trailing terminator, delay ignored)
```
Honored cycle = 20 + 30000×3 + 29980 = **120000 ms (2 minutes)**.

Send order (Wheelguard/CORE): 0x08 polling/EP2 -> 0x04 mode at slot 12 -> 0x05 macro data -> 0x03 keymap (F12 type 0x05 code 0; slots 34/54/74/94 = Del/Ins/Home/End) -> 0x07 properties + 0x02 effect + 0x06×3 erase pages (lights off) -> 0x01 commit twice with 550 ms pause. 256-byte wire reports on `/dev/hidraw11`, 150–550 ms pauses.

**CORRECTION (device-proven on the WB5092, 2026-12-29, MULTIDEVICE-APP-NOTES §7 G22):**
wheelguard's `MACRO_MODES` mapping (`toggle: 0`) does NOT hold on this board. A 12 s probe cycle with only the 0x04 slot value varied gave: `0x0000` → played once, `0x0001` → played once, `0xFFFF` → loops until F12 is pressed again. So **Toggle = 0xFFFF**, Hold = 0x0000, No Repeat = 0x0001. (The pre-fix app sent Toggle=0x0000 and, once the G21 selector fix made the table land, the macro stopped after one cycle.)

## Safety gate before applying
The new keyboard caused a stuck Space key on its composite HID interface (`hidraw10`) after an invalid macro; unplugging it cleared the stuck state and restored Space on the original keyboard. Before re-applying: plug in ONLY the new board, verify original board `5-1.2` mirror + `store.json` hash unchanged, send the valid 15-bit-delay macro, and capture `hidraw10` for ~4 minutes to verify a 120 s interval and clean press/release pairs.
