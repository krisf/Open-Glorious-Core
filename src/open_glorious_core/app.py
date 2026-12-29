from __future__ import annotations

import json
import sys
import threading
import time
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QIcon
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QApplication

from . import lastgood
from . import store
from .backend import (
    KEYMAP_SLOTS,
    KEYMAP_SLOT_LABELS,
    KEYMAP_UNASSIGNED,
    BackendError,
    KeymapEntry,
    create_backend,
    create_targeted_backend,
    split_long_macro_delays,
)
from .device import HidDevice, _has_config_signature, detect_gmmk_pro
from .keycodes import (
    all_assignable_codes,
    code_aliases,
    code_group,
    code_to_name,
    target_type,
)

STATIC_DIR = Path(__file__).with_name("static")
ICON_PATH = STATIC_DIR / "assets" / "open-glorious-core-icon.ico"
DATA_DIR = Path(__file__).with_name("data")
HOST = "127.0.0.1"

# G20: vendor CORE 2.1.23 / wheelguard frame spacing (DELAY_KEYS / DELAY_LONG).
# Module constants so the device-free test suite can zero them.
MACRO_FRAME_PAUSE = 0.15
MACRO_COMMIT_PAUSE = 0.55

# Keymap panel constants. The types table ships as the packaged factory
# default; G15: writes NEVER send it verbatim — the controller pairs every
# full-matrix write with EFFECTIVE types (build_effective_types below),
# because the WB5092 firmware honors the TYPE byte as cell activation:
# a 0xFF-typed cell ignores its code byte entirely, so an assigned cell with
# the vendor 0xFF default type is a cell that does nothing (operator proof,
# G15_TYPES_OVERLAY_PLAN.md: the GUI write codes[58]=0x54 with implicit 0xFF
# did nothing; the manual recovery write with types[58]=0x01 landed — the
# types overlay mechanism, E2E-pinned; the caps→NumpadDivide cell of that
# incident is slot 60 per the G13 sweep, G17).
KEYMAP_TYPE_LABELS = {
    0x01: "normal",
    0x02: "modifier",
    0x03: "consumer",
    # G19B: macro cells (remap/PROTOCOL_DECODE.md type mask: "0x05 Macro
    # (code = macro ID)").
    0x05: "macro",
    0xFF: "unused",
}
KEYMAP_TYPE_NORMAL = 0x01
KEYMAP_TYPE_MODIFIER = 0x02
KEYMAP_TYPE_CONSUMER = 0x03
# G19B: a slot assigned a macro is typed 0x05 and its CODE byte carries the
# MacroID (0..9) at WIRE time only — the store keeps the user's raw code.
KEYMAP_TYPE_MACRO = 0x05
# Types a write must never overwrite: the normal keys, the vendor modifier
# set (0x02) and the knob/mute consumer typing (0x03) — G15 fix spec rule 3.
KEYMAP_TYPES_PROTECTED = frozenset(
    {KEYMAP_TYPE_NORMAL, KEYMAP_TYPE_MODIFIER, KEYMAP_TYPE_CONSUMER}
)
# HID usage range of the modifier codes (Keyboard LeftControl … Right GUI).
KEYMAP_MODIFIER_CODE_RANGE = (0xE0, 0xE7)


def build_effective_types(
    codes: bytes,
    default_types: bytes,
    macro_slots: dict[str, int] | None = None,
) -> bytes:
    """G15 fix spec 1: the per-key TYPE bytes that make the firmware activate
    the cells in ``codes``.

    Start from the packaged vendor defaults (data/default_types.bin), then:

    * slots whose default type is 0x01/0x02/0x03 are NEVER touched — that
      protects the knob's 0x03 consumer typing and the vendor modifier set;
    * any slot the vendor leaves 0xFF ("unassigned") whose effective code is
      non-0xFF becomes 0x01 (normal key) — this is what activates every
      GUI-assigned spare (the factory CapsLock cell 60 is already type 0x01,
      so a plain factory vector needs no activation at all);
    * a slot assigned a modifier code (0xE0–0xE7) becomes 0x02, matching the
      vendor modifier typing;
    * an unassigned slot (code 0xFF) keeps the vendor type byte.

    G19B: ``macro_slots`` (store shape: {"<slot>": MacroID}) types those
    cells 0x05 (macro). The macro rule runs LAST and UNCONDITIONALLY — a
    macro assignment outranks even a protected vendor type (vendor evidence:
    a macro cell is 0x05 whatever the factory typing of that cell was).

    Pure function: no IO, no device (headless-testable, E2E-pinned). Without
    ``macro_slots`` the result is byte-identical to the pre-G19B function
    (hard rule 3: zero-macro writes are the old writes).
    """
    effective = bytearray(default_types)
    for slot, code in enumerate(codes[: len(default_types)]):
        if default_types[slot] in KEYMAP_TYPES_PROTECTED:
            continue
        if code == KEYMAP_UNASSIGNED:
            continue
        effective[slot] = (
            KEYMAP_TYPE_MODIFIER
            if KEYMAP_MODIFIER_CODE_RANGE[0] <= code <= KEYMAP_MODIFIER_CODE_RANGE[1]
            else KEYMAP_TYPE_NORMAL
        )
    for slot_key, macro_id in (macro_slots or {}).items():
        slot = int(slot_key)
        if 0 <= slot < len(effective):
            effective[slot] = KEYMAP_TYPE_MACRO
    return bytes(effective)


def build_macro_wire_codes(codes: bytes, macro_slots: dict[str, int]) -> bytes:
    """G19B: the cmd-0x03 CODE bytes for a matrix that contains macro cells.

    The store/last-good keep the USER's raw code per slot; at wire time a
    macro cell's code byte is the MacroID (0x05 type says "interpret this
    byte as a macro index", PROTOCOL_DECODE.md type mask). Everything else
    rides unchanged, so a matrix without macro cells produces byte-identical
    output (hard rule 3).
    """
    out = bytearray(codes)
    for slot_key, macro_id in (macro_slots or {}).items():
        slot = int(slot_key)
        if 0 <= slot < len(out):
            out[slot] = int(macro_id)
    return bytes(out)
KEYMAP_PROFILES = (1, 2, 3)
KEYMAP_LAYERS = (1, 2, 3)
# Exact banner text the UI must show when the mirror is the blank shadow
# buffer (G7 plan / PROTOCOL_DECODE.md G6: GUI shows factory defaults instead).
KEYMAP_SHADOW_BANNER = "Device buffer not initialized — showing factory default"
# Exact tooltip wording for non-active profile/layer cards.
KEYMAP_SWITCH_HINT = "switch-profile first"
# G8 live-device signature (GMMK Pro WB 320F:5092, operator gate 10-15): the
# GET mirror is fully blank — even right after a bind — so the strict backend
# read raises with this text. It is the parse-None signature /api/keystate
# degrades on (factory defaults, ok:true), never a hard panel failure.
KEYMAP_BLANK_MIRROR_SIGNATURE = "no parsable profile/layer"
# Slots of the 120-slot matrix that carry NO physical keycap on this board
# (G9 FIX A, single source of truth for the UI; remap/KEYMAP_MAP.md evidence):
#   * 14, 72, 92 — the three raw-byte matrix artifacts ("Notes on the three
#     unlabeled raw bytes", KEYMAP_MAP.md lines 32-42: knob area / ISO slot /
#     phantom Menu slot; "no keycap here", "Leave alone"; row anatomy lines
#     21, 24-25).
#   * 103, 104, 106, 107, 111 — the five `··` spacer positions of the bottom
#     row (row anatomy line 26: `LCtrl LWin LAlt ·· Space ·· RAlt Fn RCtrl ·
#     ← ↓ →`; row-6 table lines 178-186 mark them `*(unassigned spare)*`
#     with factory code 0xFF — verified against the packaged fixture
#     data/default_keymap.bin: bytes 103/104/106/107/111 == 0xFF).
#   * 55, 56, 57, 58, 59 — the head of the row-4 USB block, BEFORE Caps Lock:
#     factory 0xFF cells that carry no keycap (KEYMAP_MAP.md lines 115-119;
#     data/default_keymap.bin[55..59] are 0xFF). G17 RETRACTS the G11 claim
#     that slot 58 is this board's CapsLock cell: the G13 cell sweep wrote F13
#     (0x68) to 58 and F14 (0x69) to 60, and a Caps Lock press emitted
#     `00 00 69` twice on the OS listener with nothing from 58 — Caps Lock
#     scans at slot 60 (the vendor table's own CapsLock cell), so 58 is an
#     ordinary dead spare of the head-of-block group and is hidden exactly
#     like its neighbours. Slot 60 is a REAL keycap now (grid head of row 4).
NON_KEYCAP_SLOTS = frozenset({14, 55, 56, 57, 58, 59, 72, 92, 103, 104, 106, 107, 111})
KEYMAP_BLANK_MIRROR_MESSAGE = (
    "Config mirror is blank (shadow buffer never populates on this wireless "
    "board post-factory-reset); showing packaged factory defaults. Writes "
    "still land and physical key test is the only verification."
)
# G18 P4 (commit 3): when the GET mirror is blank AND the local store has a
# saved state for this device/profile/layer, the panel shows the STORED
# state with this exact honest banner instead of the factory defaults.
KEYMAP_STORE_FALLBACK_BANNER = (
    "Device mirror is blank — showing your last saved configuration."
)
# Settings actions whose SUCCESS persists a settings snapshot to the local
# store (G18 commit 3, "save after every successful settings write").
SETTINGS_PERSIST_ACTIONS = frozenset(
    {
        "set_brightness",
        "set_effect",
        "set_speed",
        "set_hue",
        "set_saturation",
        "set_color",
        "set_custom_color",
        "set_polling_rate",
        "set_input_latency",
        "set_side_lights",
        # G19A: these actions never write the device; they update the local
        # mirror and persist the settings snapshot (store is the source of
        # truth — the board has no LED/win-lock readback).
        "set_win_lock",
        "set_per_key_enable",
        "set_per_key_brightness",
        "set_per_key_color",
        "set_per_key_clear",
    }
)

# G19A: dedicated settings routes -> the /api/action they mirror. Same JSON
# body shape ({"value": ...}). Validation and 400s live in the backend
# setters; these routes NEVER write the device — the flag/colors reach the
# keyboard with the next lighting Apply (and persist to the local store).
SETTINGS_POST_ROUTES = {
    "/api/win-lock": "set_win_lock",
    "/api/per-key/enable": "set_per_key_enable",
    "/api/per-key/brightness": "set_per_key_brightness",
    "/api/per-key/color": "set_per_key_color",
    "/api/per-key/clear": "set_per_key_clear",
}
# G19B: dedicated MACRO routes. Same contract as SETTINGS_POST_ROUTES two
# ways: the JSON body is the payload dict and validation errors answer 400 —
# and NONE of them writes the device. The macro library/assignments live in
# the local store (the board has no readback); cmd 0x04/0x05 go out with the
# next Apply only.
MACRO_POST_ROUTES = frozenset(
    {
        "/api/macro/save",
        "/api/macro/delete",
        "/api/macro/assign",
        "/api/macro/unassign-slots-of",
    }
)
# G16 (plan item 3): after EVERY successful apply-keymap/reset-keymap the
# drawer banner states which profile/layer was written and how the operator
# resolves a profile drift himself. The GUI's profile/layer is a software
# counter (the GET mirror is blank on this wireless board — no readback), so
# FN+CTRL+↑ / re-pair / sleep can move the real active profile out from under
# it, and a matrix write aimed at a stale pair is indistinguishable from no
# write at all (the 13:07 NO CHANGE, G16_BIND_FIRST_PLAN.md). Exact operator-
# facing sentence — E2E-pinned verbatim.
KEYMAP_BIND_WRITE_BANNER = (
    "Wrote profile {profile} layer {layer} — if your key still misbehaves, "
    "the board is on a different profile: cycle profiles with FN+CTRL+↑ "
    "(or press Write again; every write now targets this exact profile)."
)

# --- G12: automated remap verification + self-healing revert -----------------
# Physics constraint (G12_AUTOVERIFY_PLAN.md): a remap's effect is observable
# ONLY through a physical keystroke. What IS automated here: the verdict is
# read from OS keyboard-event codes (this endpoint, not the operator's eyes),
# and failure is REPAIRED (auto-revert to the last-good matrix). The operator
# spends one optional keystroke; if they spend none, the app reverts.
VERIFY_TIMEOUT_SECONDS = 60.0
# G15 item 4: the 12:51 timeout was UNFOCUSED input (the operator typed in
# other windows, nothing reached the app). Operator guidance beat: the exact
# focus sentence is prepended to the arm banner.
VERIFY_ARM_BANNER = (
    "Click this app window, then press the key. "
    "press your remapped key once (60 s)"
)
VERIFY_MATCH_TEMPLATE = "VERIFIED — {key} now emits {name}"
VERIFY_REVERT_BANNER = "no input seen — auto-reverted to last good config"
VERIFY_SEED_NO_REVERT_BANNER = (
    "no input seen — NOT auto-reverted: this profile/layer has no "
    "operator-confirmed config yet (the last-good seed is only the unchanged "
    "factory table)"
)
VERIFY_NO_REVERT_BANNER = (
    "no input seen — NOT auto-reverted: this profile/layer has no "
    "operator-confirmed config yet"
)
VERIFY_REVERT_FAILED_TEMPLATE = (
    "no input seen — AUTO-REVERT FAILED: {error} (device state unverified; "
    "manual recovery required)"
)
# Kept in the app log (controller.app_log, surfaced in every verify payload).
VERIFY_LOG_LIMIT = 200

# Explicit HID usage -> KeyboardEvent.code variants (G12 plan item 3). The
# matcher maps the EXPECTED HID code of a remap to every code value the OS can
# report for it — including the NumLock-dependent keypad variants, the exact
# class the capslock incident was made of (0x59 with NumLock OFF emits End,
# NOT Numpad1). Codes with no browser keydown identity (vendor raw bytes, Fn,
# unassigned, system/editing usages) map to () : the key emits nothing the OS
# can observe, so the matcher can never match and the self-heal path decides.
KEY_EVENT_CODE_VARIANTS: dict[int, tuple[str, ...]] = {
    0x02: (),  # knob/mute vendor raw — no browser keydown identity
    0xA0: (),  # Fn — firmware-internal, emits no OS keydown
    0xFF: (),  # Unassigned — the key emits NOTHING (timeout is the answer)
    0x04: ("KeyA",), 0x05: ("KeyB",), 0x06: ("KeyC",), 0x07: ("KeyD",),
    0x08: ("KeyE",), 0x09: ("KeyF",), 0x0A: ("KeyG",), 0x0B: ("KeyH",),
    0x0C: ("KeyI",), 0x0D: ("KeyJ",), 0x0E: ("KeyK",), 0x0F: ("KeyL",),
    0x10: ("KeyM",), 0x11: ("KeyN",), 0x12: ("KeyO",), 0x13: ("KeyP",),
    0x14: ("KeyQ",), 0x15: ("KeyR",), 0x16: ("KeyS",), 0x17: ("KeyT",),
    0x18: ("KeyU",), 0x19: ("KeyV",), 0x1A: ("KeyW",), 0x1B: ("KeyX",),
    0x1C: ("KeyY",), 0x1D: ("KeyZ",),
    0x1E: ("Digit1",), 0x1F: ("Digit2",), 0x20: ("Digit3",), 0x21: ("Digit4",),
    0x22: ("Digit5",), 0x23: ("Digit6",), 0x24: ("Digit7",), 0x25: ("Digit8",),
    0x26: ("Digit9",), 0x27: ("Digit0",),
    0x28: ("Enter",), 0x29: ("Escape",), 0x2A: ("Backspace",), 0x2B: ("Tab",),
    0x2C: ("Space",), 0x2D: ("Minus",), 0x2E: ("Equal",),
    0x2F: ("BracketLeft",), 0x30: ("BracketRight",), 0x31: ("Backslash",),
    0x32: ("IntlBackslash",), 0x33: ("Semicolon",), 0x34: ("Quote",),
    0x35: ("Backquote",), 0x36: ("Comma",), 0x37: ("Period",),
    0x38: ("Slash",),
    0x39: ("CapsLock",),  # CapsLock's own code (slot 60, G13 sweep)
    0x3A: ("F1",), 0x3B: ("F2",), 0x3C: ("F3",), 0x3D: ("F4",),
    0x3E: ("F5",), 0x3F: ("F6",), 0x40: ("F7",), 0x41: ("F8",),
    0x42: ("F9",), 0x43: ("F10",), 0x44: ("F11",), 0x45: ("F12",),
    0x46: ("PrintScreen",), 0x47: ("ScrollLock",), 0x48: ("Pause",),
    0x49: ("Insert",), 0x4A: ("Home",), 0x4B: ("PageUp",), 0x4C: ("Delete",),
    0x4D: ("End",), 0x4E: ("PageDown",), 0x4F: ("RightArrow",),
    0x50: ("LeftArrow",), 0x51: ("DownArrow",), 0x52: ("UpArrow",),
    0x53: ("NumLock",), 0x54: ("NumpadDivide",), 0x55: ("NumpadMultiply",),
    0x56: ("NumpadSubtract",), 0x57: ("NumpadAdd",), 0x58: ("NumpadEnter",),
    # NumLock-dependent keypad variants (G12 plan item 3, the capslock class):
    # with NumLock OFF the keypad cells emit their navigation codes.
    0x59: ("Numpad1", "End"),
    0x5A: ("Numpad2", "Down"),
    0x5B: ("Numpad3", "PageDown"),
    0x5C: ("Numpad4", "Left"),
    0x5D: ("Numpad5", "Clear"),
    0x5E: ("Numpad6", "Right"),
    0x5F: ("Numpad7", "Home"),
    0x60: ("Numpad8", "Up"),
    0x61: ("Numpad9", "PageUp"),
    0x62: ("Numpad0", "Insert"),
    0x63: ("NumpadDecimal", "Delete"),
    0x64: ("Backslash", "IntlBackslash"),  # non-US \| , layout-dependent
    0x65: ("ContextMenu",),
    0x66: (),  # Power — system-level, never a browser keydown
    0x67: ("NumpadEqual",),
    0x68: ("F13",), 0x69: ("F14",), 0x6A: ("F15",), 0x6B: ("F16",),
    0x6C: ("F17",), 0x6D: ("F18",), 0x6E: ("F19",), 0x6F: ("F20",),
    0x70: ("F21",), 0x71: ("F22",), 0x72: ("F23",), 0x73: ("F24",),
    0x74: ("Execute",), 0x75: ("Help",), 0x76: ("ContextMenu",),
    0x77: (), 0x78: ("AudioVolumeStop",), 0x79: ("Again",), 0x7A: ("Undo",),
    0x7B: ("Cut",), 0x7C: ("Copy",), 0x7D: ("Paste",), 0x7E: ("Find",),
    0x7F: ("VolumeMute",), 0x80: ("VolumeUp",), 0x81: ("VolumeDown",),
    0x82: ("CapsLock",), 0x83: ("NumLock",), 0x84: ("ScrollLock",),
    0x85: ("NumpadComma",), 0x86: ("NumpadEqual",),
    0x87: ("IntlRo", "International1"), 0x88: ("IntlYen", "International2"),
    0x89: ("International3",), 0x8A: ("International4",),
    0x8B: ("International5",), 0x8C: ("International6",),
    0x8D: ("International7",), 0x8E: ("International8",),
    0x8F: ("International9",),
    0x90: ("Lang1",), 0x91: ("Lang2",), 0x92: ("Lang3",), 0x93: ("Lang4",),
    0x94: ("Lang5",), 0x95: ("Lang6",), 0x96: ("Lang7",), 0x97: ("Lang8",),
    0x98: ("Lang9",), 0x99: ("Lang10",),
    0xE0: ("ControlLeft",), 0xE1: ("ShiftLeft",), 0xE2: ("AltLeft",),
    0xE3: ("MetaLeft",), 0xE4: ("ControlRight",), 0xE5: ("ShiftRight",),
    0xE6: ("AltRight",), 0xE7: ("MetaRight",),
}


def key_event_variants(code: int) -> tuple[str, ...]:
    """Every KeyboardEvent.code the OS can report for an expected HID code."""
    return KEY_EVENT_CODE_VARIANTS.get(int(code), ())


# --- G10 FIX 5: matrix self-test aid (DEFAULT OFF — explicit opt-in only) ---
# The GUI never runs this scan on its own: it fires ONLY on an operator click
# of "Run matrix self-test" (POST /api/action) or the CLI flag
# `--self-test-matrix`. The scan is READ-ONLY by construction — it reads the
# config mirror through the same GET path the panel open uses and calls no
# writer, ever.
MATRIX_SELF_TEST_FLAG = "--self-test-matrix"
MATRIX_SELF_TEST_ACTION = "matrix-self-test"

SLOT_TABLE_JS_PATH = STATIC_DIR / "keymap-slots.js"
SLOT_TABLE_START = "// [KEYMAP-SLOT-TABLE-START]"
SLOT_TABLE_END = "// [KEYMAP-SLOT-TABLE-END]"


def load_slot_table(path: Path = SLOT_TABLE_JS_PATH) -> dict:
    """Parse the strict-JSON slot block shipped in static/keymap-slots.js.

    The JS file is the single source of truth for the visual-row slot
    mapping (transcribed from remap/KEYMAP_MAP.md); parsing it here keeps
    Python-side consumers (the self-test report) on the SAME table the grid
    renders — a second transcription in Python is exactly the drift class
    that produced the slot-58 incident.
    """
    text = path.read_text(encoding="utf-8")
    block = text.split(SLOT_TABLE_START, 1)[1].split(SLOT_TABLE_END, 1)[0]
    payload = block.split("var KEYMAP_SLOT_TABLE = ", 1)[1].rsplit(";", 1)[0]
    return json.loads(payload)


SLOT_TABLE = load_slot_table()

SELF_TEST_CAPS_BOUND = sum(
    1
    for row in SLOT_TABLE["rows"]
    for key in row["keys"]
    if key is not None
)


def build_matrix_self_test_report(
    codes: list[int], factory: bytes, source_label: str, notes: list[str]
) -> list[str]:
    """Scan report: which GUI-labeled keys are alive per the map.

    ``codes`` is the slot->code table to audit (device mirror, or the
    factory table on the blank-mirror degradation). Pure function — the
    headless tests feed it tables directly.
    """
    lines = [
        "MATRIX SELF-TEST — read-only scan of the config mirror (GET only, "
        "ZERO writes).",
        f"Source: {source_label}",
        "G13 sweep verdict (operator-verified 2026-10-15, G17): CapsLock = "
        "slot 60 — the vendor table's OWN CapsLock cell (factory 0x39). The "
        "G11 'empirical slot 58' claim is RETRACTED: F13@58 + F14@60 written, "
        "caps press emitted 00 00 69 twice, nothing from 58.",
    ]
    lines.extend(f"NOTE: {note}" for note in notes)
    lines.append("")
    for row in SLOT_TABLE["rows"]:
        lines.append(f"# {row['name']}")
        for slot, key in zip(row["slots"], row["keys"]):
            if key is None:
                continue  # keycap-less positions: reported in the spares block
            code = int(codes[slot])
            factory_code = int(factory[slot])
            if code == factory_code:
                status = "as mapped"
            elif code == KEYMAP_UNASSIGNED:
                status = f"UNASSIGNED (0xFF) — keycap dead (factory 0x{factory_code:02X})"
            else:
                status = f"DEVIATES (factory 0x{factory_code:02X})"
            lines.append(f"  slot {slot:>3}  {key:<12} code 0x{code:02X}  {status}")
    lines.append("")
    lines.append("Keycap-less slots (never rendered, bound to NO cap):")
    lines.append("  14, 72, 92                 matrix artifacts (KEYMAP_MAP.md 32-42)")
    lines.append("  55, 56, 57, 58, 59         head of row-4 block, factory 0xFF — dead "
                 "spare cells (G13 sweep: 58 emits nothing; the G11 caps@58 claim is "
                 "retracted)")
    lines.append("  103, 104, 106, 107, 111   row-6 spacers, factory 0xFF")
    hidden_no_cap = (55, 56, 57, 58, 59)
    bound_hidden = any(
        slot in hidden_no_cap
        for row in SLOT_TABLE["rows"]
        for slot, key in zip(row["slots"], row["keys"])
        if key is not None
    )
    lines.append(
        f"Caps bound: {SELF_TEST_CAPS_BOUND}; slots 55-59 bound to a "
        f"cap: {'YES — DEFECT' if bound_hidden else 'NO'}"
    )
    lines.append(
        "The mirror scan reports codes, not presses: physical aliveness of a "
        "labeled key is confirmed ONLY by pressing it (see KEYMAP_MAP.md "
        "provenance of the slot map)."
    )
    return lines


def _group_devices(devices: list[HidDevice]) -> list[dict[str, object]]:
    grouped: dict[tuple[str, str, str, str], dict[str, object]] = {}
    for device in devices:
        key = (device.name, device.vendor_id, device.product_id, device.physical_id)
        if key not in grouped:
            grouped[key] = {
                "name": device.name,
                "vendor_id": device.vendor_id,
                "product_id": device.product_id,
                # Stable USB port identity — also the local store's device key.
                # Two identical boards share name/VID/PID but differ here.
                "physical_id": device.physical_id,
                "device_id": device.physical_id,
                "hidraws": [],
                "interfaces": [],
                "config_hidraw": None,
                "selected": False,
            }
        grouped[key]["hidraws"].append(device.hidraw)
        grouped[key]["interfaces"].append(device.interface_id)
        if grouped[key]["config_hidraw"] is None and _has_config_signature(device.hidraw):
            grouped[key]["config_hidraw"] = Path(device.hidraw).name

    for entry in grouped.values():
        entry["hidraws"] = sorted(entry["hidraws"])
        entry["interfaces"] = sorted(set(entry["interfaces"]))

    return list(grouped.values())


class _VerifyArmed:
    """One armed verification of a written remap (G12 plan item 3).

    ``variants`` is the union of every KeyboardEvent.code the expected HID
    codes can produce (incl. the NumLock-off keypad variants — the exact class
    the capslock incident was made of). The armed object identity doubles as
    the timer token: a cancelled timer firing late sees a mismatch and stops.
    """

    def __init__(
        self,
        slot: int,
        expect: tuple[int, ...],
        variants: frozenset[str],
        profile: int,
        layer: int,
        timeout: float,
    ) -> None:
        self.slot = slot
        self.expect = expect
        self.variants = variants
        self.profile = profile
        self.layer = layer
        self.deadline = time.monotonic() + timeout
        self.timer: threading.Timer | None = None


class OpenGloriousCoreWebController:
    def __init__(self) -> None:
        self.backend = create_backend()
        # Multi-device target: stable USB port path (physical_id). None on
        # legacy single-board use; when set, EVERY device IO and store write
        # is bound to that exact board and refused if it disappears/renumbers.
        self.target_device_id: str | None = self._resolve_initial_target()
        # One HID conversation at a time: ThreadingHTTPServer hands every
        # request its own thread, and the feature-report interface is a
        # single shared device — never interleave report exchanges.
        self._io_lock = threading.Lock()
        # G12 verify-armed state: the armed matcher + its 60 s auto-revert
        # timer. _verify_state/_verify_banner carry the last verdict so the UI
        # (and the tests) can read the outcome: armed | verified | reverted |
        # no-input-no-revert | revert-failed.
        self._verify_lock = threading.Lock()
        self._verify_armed: _VerifyArmed | None = None
        self._verify_state: str | None = None
        self._verify_banner: str | None = None
        self._verify_timeout = VERIFY_TIMEOUT_SECONDS
        # The app log: audit lines for arm / match / timeout / revert
        # (surfaced in every verify payload; G12 plan item 3 "log line").
        self.app_log: list[str] = []

    def _resolve_initial_target(self) -> str | None:
        """Derive the target board id only when ONE board is connected.

        With two identical boards, auto-detect picking lexically-first hidraw
        is arbitrary and dangerous — require explicit selection instead.
        """
        grouped = _group_devices(detect_gmmk_pro())
        if len(grouped) != 1:
            return getattr(self.backend, "device_id", None)
        only = grouped[0]
        hidraw = getattr(self.backend, "hidraw", None)
        if hidraw is None or Path(str(only.get("config_hidraw") or "")).name == Path(hidraw).name:
            return str(only["device_id"])
        return getattr(self.backend, "device_id", None)

    def _assert_target_consistent(self) -> None:
        """Fail loud if the selected board was unplugged or hidraw renumbered.

        Never let a stale /dev/hidrawN path drift onto another identical board
        after a replug. Fake backends (hidraw=None) skip this check.
        """
        hidraw = getattr(self.backend, "hidraw", None)
        target = self.target_device_id or getattr(self.backend, "device_id", None)
        if hidraw is None or target is None:
            return
        match = next(
            (
                d
                for d in _group_devices(detect_gmmk_pro())
                if d["device_id"] == target
            ),
            None,
        )
        if match is None:
            raise BackendError(
                f"Target board {target} is no longer connected — refusing writes."
            )
        current = match.get("config_hidraw")
        if current and Path(current).name != Path(hidraw).name:
            raise BackendError(
                f"Target board {target} moved from {Path(hidraw).name} to "
                f"{Path(current).name} (USB renumber) — re-select the board before writing."
            )

    def _backend_io(self, call, *args):
        """Run one backend (HID-touching) call under the controller lock."""
        with self._io_lock:
            self._assert_target_consistent()
            return call(*args)

    def _load_store_into_backend(self, serial: str) -> None:
        """Restore this board's saved settings into a freshly selected backend.

        The WB5092 cannot read back lighting/macros/win-lock, so the local
        store is the truth. Loading only the selected board's record keeps
        two identical boards from sharing state.
        """
        doc = store.load()
        device = doc.get("devices", {}).get(serial, {})
        # Preserve the board's ACTIVE profile/layer (sync'd from hardware in
        # __init__): stored settings for other profiles/layers load into the
        # in-memory model only, NOT into the device's active slot.
        active_profile = self.backend.profile
        active_layer = self.backend.layer
        for profile_key, prof in sorted(device.get("profiles", {}).items()):
            for layer_key, block in sorted(prof.get("layers", {}).items()):
                settings = block.get("settings") or {}
                if not settings:
                    continue
                self.backend.profile = int(profile_key)
                self.backend.layer = int(layer_key)
                backend_state = getattr(self.backend, "state", None)
                for attr in ("brightness", "speed", "effect"):
                    if attr in settings and backend_state is not None:
                        setattr(backend_state, attr, int(settings[attr]))
                if "color_name" in settings:
                    self.backend.color_name = str(settings["color_name"])
                    rgb = self.backend.COLOR_MAP.get(self.backend.color_name)
                    if rgb is not None:
                        self.backend.color_rgb = tuple(int(c) for c in rgb)
                for attr in ("polling_rate", "input_latency_ms", "side_lights", "win_lock"):
                    if attr in settings and hasattr(self.backend, attr):
                        setattr(self.backend, attr, settings[attr])
                if "per_key" in settings and hasattr(self.backend, "per_key"):
                    try:
                        self.backend.per_key = store.validate_per_key(settings["per_key"])
                    except (store.StoreError, TypeError, ValueError):
                        pass
                self._log_line(
                    f"loaded stored settings for {serial} profile {profile_key} "
                    f"layer {layer_key}"
                )
        self.backend.profile = active_profile
        self.backend.layer = active_layer

    def select_device(self, payload: Any) -> dict[str, Any]:
        """POST /api/device/select {"device_id": "<physical_id>"}.

        Explicitly bind the controller to ONE board's config hidraw, load THAT
        board's local store state, and refuse any write to the other board.
        """
        device_id = payload.get("device_id") if isinstance(payload, dict) else payload
        if not isinstance(device_id, str) or not device_id:
            return {"ok": False, "message": "device_id must be a non-empty string."}
        match = next(
            (
                d
                for d in _group_devices(detect_gmmk_pro())
                if d["device_id"] == device_id
            ),
            None,
        )
        if match is None:
            return {
                "ok": False,
                "message": f"Board {device_id!r} is not connected.",
                "selected_device": self.target_device_id,
            }
        config_hidraw = match.get("config_hidraw")
        if not config_hidraw:
            return {
                "ok": False,
                "message": f"Board {device_id!r} has no CORE feature-report interface.",
                "selected_device": self.target_device_id,
            }
        try:
            new_backend = create_targeted_backend(
                f"/dev/{Path(config_hidraw).name}", device_id
            )
        except BackendError as exc:
            return {"ok": False, "message": str(exc)}
        with self._io_lock:
            self.backend = new_backend
            self.target_device_id = device_id
            # Any armed verify timer belonged to the previously selected board.
            self._verify_armed = None
            self._verify_state = None
            self._verify_banner = None
            self._load_store_into_backend(device_id)
            self._log_line(
                f"selected board {device_id} via /dev/{config_hidraw} "
                f"(other boards untouched)"
            )
        return self.get_state()

    # -- G12: app log + last-good insurance ---------------------------------

    def _log_line(self, text: str) -> None:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        self.app_log.append(f"[{stamp}] {text}")
        del self.app_log[:-VERIFY_LOG_LIMIT]

    def _factory_table(self) -> bytes:
        """Packaged factory codes (the last-good seed vector)."""
        return self.backend.default_keymap_table()

    def _record_last_good_apply(self, profile: int, layer: int, codes: bytes) -> None:
        """Persist a successfully applied matrix (G12 plan item 1).

        The applied codes ride in ``pending`` — the revertable last-good
        changes ONLY on an operator-confirmed press (item 4), so an
        unconfirmed write can never become its own revert target.
        """
        try:
            lastgood.record_apply(
                profile, layer, list(codes), self._factory_table()
            )
        except (OSError, lastgood.LastGoodError) as exc:
            self._log_line(f"last-good snapshot write failed: {exc}")

    # -- G12: verify-armed matcher + auto-revert -----------------------------

    def arm_verify(
        self, slot: object, expect: object, timeout: float | None = None
    ) -> dict[str, Any]:
        """POST /api/verify-remap: arm the matcher for a written slot.

        ``expect`` is the list of HID codes the remapped key must now emit;
        the server maps them to KeyboardEvent.code variants (explicit table,
        incl. NumLock-dependent keypad variants) and starts the timeout. On
        expiry with no matching keydown the last-good matrix is written back
        — ONLY if an operator has previously confirmed a press for this pair
        (item 4: a seed state is never auto-written; it is flagged honestly).
        """
        try:
            slot_index = int(slot)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return {
                "ok": False,
                "message": "verify-remap needs an integer 'slot'.",
                "verify": self.verify_view(),
            }
        if not 0 <= slot_index < KEYMAP_SLOTS:
            return {
                "ok": False,
                "message": f"Keymap slot must be 0..{KEYMAP_SLOTS - 1}, got {slot_index}.",
                "verify": self.verify_view(),
            }
        if not isinstance(expect, (list, tuple)) or not expect:
            return {
                "ok": False,
                "message": "verify-remap needs a non-empty 'expect' list of HID codes.",
                "verify": self.verify_view(),
            }
        codes: list[int] = []
        for item in expect:
            try:
                code = int(item)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return {
                    "ok": False,
                    "message": "verify-remap 'expect' entries must be integers.",
                    "verify": self.verify_view(),
                }
            if not 0 <= code <= 0xFF:
                return {
                    "ok": False,
                    "message": "verify-remap 'expect' entries must be 0x00-0xFF.",
                    "verify": self.verify_view(),
                }
            codes.append(code)
        profile = int(getattr(self.backend, "profile", 1))
        layer = int(getattr(self.backend, "layer", 1))
        try:
            lastgood.ensure_seed(profile, layer, self._factory_table())
        except (OSError, lastgood.LastGoodError) as exc:
            return {
                "ok": False,
                "message": f"verify-remap cannot seed last-good: {exc}",
                "verify": self.verify_view(),
            }
        seconds = self._verify_timeout if timeout is None else float(timeout)
        armed = _VerifyArmed(
            slot_index,
            tuple(codes),
            frozenset(v for code in codes for v in key_event_variants(code)),
            profile,
            layer,
            seconds,
        )
        with self._verify_lock:
            if self._verify_armed is not None and self._verify_armed.timer is not None:
                self._verify_armed.timer.cancel()
            self._verify_armed = armed
            self._verify_state = "armed"
            self._verify_banner = VERIFY_ARM_BANNER
            armed.timer = threading.Timer(seconds, self._on_verify_timeout, args=(armed,))
            armed.timer.daemon = True
            armed.timer.start()
        expect_text = " ".join(f"0x{code:02X}" for code in codes)
        self._log_line(
            f"verify-armed: slot {slot_index} expects [{expect_text}] on profile "
            f"{profile} layer {layer} ({seconds:.0f} s)"
        )
        return {
            "ok": True,
            "message": VERIFY_ARM_BANNER,
            "verify": self.verify_view(),
        }

    def record_key_event(self, code: object, key: object = None) -> dict[str, Any]:
        """POST /api/keyevent: one keydown observed while the app had focus.

        No storage beyond the armed verification pending (G12 plan item 2):
        the event is a live signal, matched against the armed expectation and
        dropped. A match cancels the auto-revert, marks the last-good verified
        and reports the verdict; everything else is a silent no-op.
        """
        if not isinstance(code, str) or not code:
            return {"ok": False, "message": "keyevent needs a non-empty string 'code'."}
        with self._verify_lock:
            armed = self._verify_armed
            if armed is None or code not in armed.variants:
                # Dropped: no arm, or a keydown that matches nothing. verify_view()
                # takes the same non-reentrant lock, so it runs after release.
                dropped = True
            else:
                dropped = False
                if armed.timer is not None:
                    armed.timer.cancel()
                self._verify_armed = None
                self._verify_state = "verified"
                matched_code = next(
                    (c for c in armed.expect if code in key_event_variants(c)),
                    armed.expect[0],
                )
                banner = VERIFY_MATCH_TEMPLATE.format(
                    key=key if isinstance(key, str) and key else code,
                    name=code_to_name(matched_code),
                )
                self._verify_banner = banner
                profile, layer, slot = armed.profile, armed.layer, armed.slot
        if dropped:
            return {"ok": True, "recorded": False, "verify": self.verify_view()}
        confirmed = lastgood.confirm(profile, layer)
        if confirmed is None:
            self._log_line(
                f"verify-verified: keydown {code} matched slot {slot} — last-good "
                f"NOT marked (no snapshot file)"
            )
        else:
            self._log_line(
                f"verify-verified: keydown {code} matched slot {slot} — last-good "
                f"snapshot for profile {profile} layer {layer} marked verified"
            )
        return {"ok": True, "recorded": True, "message": banner, "verify": self.verify_view()}

    def _on_verify_timeout(self, armed: _VerifyArmed) -> None:
        """60 s with no matching keydown: self-heal (G12 plan items 3 + 4)."""
        with self._verify_lock:
            if self._verify_armed is not armed:
                return  # cancelled (matched / rearmed) — stale timer
            self._verify_armed = None
        state = lastgood.load(armed.profile, armed.layer)
        if state is not None and state["verified"]:
            try:
                self._auto_revert_write(armed.profile, armed.layer, state["codes"])
            except BackendError as exc:
                self._verify_state = "revert-failed"
                self._verify_banner = VERIFY_REVERT_FAILED_TEMPLATE.format(error=exc)
                self._log_line(
                    f"verify-timeout: auto-revert FAILED for profile "
                    f"{armed.profile} layer {armed.layer}: {exc}"
                )
                return
            self._verify_state = "reverted"
            self._verify_banner = VERIFY_REVERT_BANNER
            self._log_line(
                f"verify-timeout: no input seen in {self._verify_timeout:.0f} s — "
                f"auto-reverted profile {armed.profile} layer {armed.layer} to "
                "last-good (single cmd-0x01 bind + cmd-0x03 matrix, proven path)"
            )
            return
        # Item 4: NO auto-write on an unverified state. The seed is only the
        # unchanged factory table — safe in principle, unconfirmed in fact:
        # the banner says so honestly, the keyboard stays untouched.
        banner = (
            VERIFY_SEED_NO_REVERT_BANNER
            if state is not None and state["seed"]
            else VERIFY_NO_REVERT_BANNER
        )
        self._verify_state = "no-input-no-revert"
        self._verify_banner = banner
        self._log_line(
            f"verify-timeout: no input seen and no operator-verified last-good "
            f"for profile {armed.profile} layer {armed.layer} — NOT auto-reverted "
            + ("(seed = unchanged factory table)" if state is not None and state["seed"] else "")
        )

    def _auto_revert_write(self, profile: int, layer: int, codes: list[int]) -> None:
        """Write the last-good matrix back — the proven recovery path: one
        cmd-0x01 bind + one cmd-0x03 full-matrix write (G11 recovery recipe,
        remap/KEYMAP_MAP.md EMPIRICAL-FIRMWARE note). No per-key writes, no
        retry storms: exactly one exchange per command."""

        def _revert() -> None:
            try:
                self.backend.change_profile(profile, layer)  # cmd 0x01 bind
            except BackendError as exc:
                # The WB blank mirror can never verify a bind (G8); the bind is
                # best-effort — the healing write below must not die with it.
                self._log_line(
                    f"verify-revert: profile {profile} layer {layer} bind "
                    f"unverified ({exc}) — continuing with the matrix write"
                )
            # G15: the same types overlay the apply path writes — the
            # last-good vector is a GUI-applied codes array, and restoring it
            # with the vendor 0xFF defaults would re-kill every assigned
            # 0xFF-type cell (the exact caps cell of the incident).
            codes_bytes = bytes(codes)
            default_types = self._default_types()
            effective_types = (
                build_effective_types(codes_bytes, default_types)
                if default_types is not None
                else None
            )
            self.backend.set_keymap_codes(  # cmd 0x03
                profile, layer, codes_bytes, effective_types
            )

        self._backend_io(_revert)

    def _bind_first_matrix_write(
        self, label: str, profile: int, layer: int, write, after=None
    ) -> str:
        """G16: bind the target profile/layer (cmd 0x01) IMMEDIATELY BEFORE
        one matrix write (cmd 0x03) — mirrors the proven recovery recipe
        (``_auto_revert_write`` / the G11 recovery, remap/KEYMAP_MAP.md
        EMPIRICAL-FIRMWARE note: cmd 0x01 (p,l) then cmd 0x03, both times
        the board physically answered).

        The GUI's profile/layer is a software counter (the wireless board's
        GET mirror is blank — no readback), so FN+CTRL+↑, a re-pair or a
        sleep drift the real active profile away from it, and a matrix write
        aimed at a stale pair is indistinguishable from NO write — the
        operator-confirmed 13:07 NO CHANGE. Binding first makes every GUI
        write land on exactly the profile the banner names.

        The bind is safe/reversible: it only selects the write target and
        visibly switches the board's active profile, which the operator can
        do with FN+CTRL+↑ anyway. A blank mirror can never confirm a bind
        (G8), so a failed bind verification is logged and the healing write
        proceeds: one bind + exactly ONE cmd 0x03, no blind retries.

        G19B: the optional ``after`` callback runs immediately after the
        matrix write, under the SAME io lock — the macro stage (cmd 0x04 /
        0x05, plan apply order bind → 0x03 → 0x04 → 0x05) never interleaves
        with other device IO. With ``after=None`` (every pre-G19B caller) the
        emitted report sequence is exactly what it was.
        """
        self._log_line(
            f"{label}: bind ({profile},{layer}) -> matrix {KEYMAP_SLOTS} slots"
        )
        try:
            self.backend.change_profile(profile, layer)  # cmd 0x01
        except BackendError as exc:
            self._log_line(
                f"{label}: profile {profile} layer {layer} bind unverified "
                f"({exc}) — continuing with the matrix write"
            )
        message = write()  # exactly one cmd 0x03 KeyMatrix
        if after is not None:
            after(profile, layer)  # G19B macro stage (same lock, after 0x03)
        return message

    def verify_view(self) -> dict[str, Any]:
        """Snapshot of the verify-armed state for the UI (and tests)."""
        with self._verify_lock:
            armed = self._verify_armed
            return {
                "armed": armed is not None,
                "state": self._verify_state,
                "banner": self._verify_banner if self._verify_state else None,
                "slot": armed.slot if armed is not None else None,
                "expect": list(armed.expect) if armed is not None else [],
                "timeout_seconds": self._verify_timeout,
                "log": list(self.app_log[-20:]),
            }

    def get_state(self) -> dict[str, Any]:
        devices = detect_gmmk_pro()
        grouped_devices = _group_devices(devices)
        selected_id = self.target_device_id or getattr(self.backend, "device_id", None)
        if not selected_id and len(grouped_devices) == 1:
            selected_id = str(grouped_devices[0]["device_id"])
        for entry in grouped_devices:
            entry["selected"] = entry["device_id"] == selected_id
        # G19B: the macro library + assignments ride EVERY /api/state payload
        # (top-level, next to "devices"). THE STORE IS THE TRUTH: the board
        # cannot report macros back (blank GET shadow, live evidence
        # 2026-11-15 — Windows CORE is in the same boat), so these values are
        # what THIS COMPUTER has saved for the active profile/layer, never a
        # device readback. Empty dicts when nothing is stored / no device.
        macros, macro_slots = self._macro_store_view(
            int(getattr(self.backend, "profile", 1)),
            int(getattr(self.backend, "layer", 1)),
        )
        if not devices:
            return {
                "ok": False,
                "message": "No GMMK Pro detected in /sys/class/hidraw.",
                "backend": self.backend.name,
                "devices": [],
                "selected_device": None,
                "state": None,
                "macros": macros,
                "macro_slots": macro_slots,
            }

        if len(grouped_devices) > 1 and selected_id not in {
            d["device_id"] for d in grouped_devices
        }:
            return {
                "ok": False,
                "message": (
                    f"{len(grouped_devices)} GMMK boards detected; select one by "
                    "USB port (device_id) before reading or writing."
                ),
                "backend": self.backend.name,
                "devices": grouped_devices,
                "selected_device": None,
                "state": None,
                "macros": macros,
                "macro_slots": macro_slots,
            }

        if not self.backend.is_available():
            return {
                "ok": False,
                "message": self.backend.install_hint(),
                "backend": self.backend.name,
                "devices": grouped_devices,
                "selected_device": selected_id,
                "state": None,
                "macros": macros,
                "macro_slots": macro_slots,
            }

        try:
            state = self._backend_io(self.backend.read_state)
        except BackendError as exc:
            return {
                "ok": False,
                "message": str(exc),
                "backend": self.backend.name,
                "devices": grouped_devices,
                "selected_device": selected_id,
                "state": None,
                "macros": macros,
                "macro_slots": macro_slots,
            }

        selected = next(
            (d for d in grouped_devices if d["device_id"] == selected_id),
            grouped_devices[0],
        )
        hidraws = ", ".join(selected["hidraws"])
        return {
            "ok": True,
            "message": (
                f"Connected to {selected['name']} ({selected['device_id']}) "
                f"across {hidraws} using {self.backend.name}."
            ),
            "backend": self.backend.name,
            "devices": grouped_devices,
            "selected_device": selected["device_id"],
            "macros": macros,
            "macro_slots": macro_slots,
            "state": {
                "brightness": state.brightness,
                "effect": state.effect,
                "speed": state.speed,
                "hue": state.hue,
                "saturation": state.saturation,
                "red": state.red,
                "green": state.green,
                "blue": state.blue,
                # G18 settings parity: the Performance panel renders from
                # these (None on backends that do not track them).
                "polling_rate": getattr(self.backend, "polling_rate", None),
                "input_latency_ms": getattr(self.backend, "input_latency_ms", None),
                "side_lights": getattr(self.backend, "side_lights", None),
                # G19A: Win-lock flag + the per-key local mirror. These are
                # what THIS COMPUTER last wrote to the store — the board has
                # no LED readback, and the UI says so.
                "win_lock": getattr(self.backend, "win_lock", None),
                "per_key": self._per_key_mirror(),
            },
            "effects": getattr(self.backend, "EFFECT_LABELS", {}),
            "effect_color_groups": getattr(self.backend, "EFFECT_COLOR_GROUPS", {}),
            "colors": list(self.backend.COLOR_NAMES),
        }

    def _default_types(self) -> bytes | None:
        """Packaged factory types table, for UI type labels only (never
        written by the panel; writes send it via the backend unchanged)."""
        try:
            return (DATA_DIR / "default_types.bin").read_bytes()
        except OSError:
            return None

    def get_keystate(self) -> dict[str, Any]:
        """Keymap panel state for the ACTIVE profile/layer (the GET config
        mirror only exposes the active pair — remap/PROTOCOL_DECODE.md).

        Shadow handling (G6 verdict): after a factory reset the mirror codes
        table reads all-zero forever while writes physically land. That blank
        table is NOT displayed: the panel shows the packaged factory defaults
        (``default_keymap_table()``) with ``is_dirty_source`` set, and the UI
        shows KEYMAP_SHADOW_BANNER.

        G8 live-device case: on the WB board the whole GET response is blank
        (header included), so the strict mirror read raises — the panel then
        degrades the same way (factory defaults, ``source``
        "factory-defaults", ok:true, KEYMAP_BLANK_MIRROR_MESSAGE) instead of
        losing the remapping panel; non-blank failures stay ok:false.
        """
        devices = detect_gmmk_pro()
        grouped_devices = _group_devices(devices)
        if not devices:
            return {
                "ok": False,
                "message": "No GMMK Pro detected in /sys/class/hidraw.",
                "backend": self.backend.name,
                "devices": [],
                "keymap": None,
            }
        if not self.backend.is_available():
            return {
                "ok": False,
                "message": self.backend.install_hint(),
                "backend": self.backend.name,
                "devices": grouped_devices,
                "keymap": None,
            }

        profile = int(getattr(self.backend, "profile", 1))
        layer = int(getattr(self.backend, "layer", 1))
        shadow_blank_mirror = False
        try:
            entries = self._backend_io(self.backend.read_keymap, profile, layer)
            factory = self.backend.default_keymap_table()
        except BackendError as exc:
            # G8: the live WB board's GET mirror is fully blank (parse-None
            # signature from backend._read_config_mirror), so read_keymap
            # raises — the panel must DEGRADE, not error: packaged factory
            # defaults with an honest message, ok stays true. Non-blank
            # failures (device gone, permission, ...) still surface ok:false.
            if KEYMAP_BLANK_MIRROR_SIGNATURE not in str(exc):
                return {
                    "ok": False,
                    "message": str(exc),
                    "backend": self.backend.name,
                    "devices": grouped_devices,
                    "keymap": None,
                }
            shadow_blank_mirror = True
            factory = self.backend.default_keymap_table()
            entries = [
                KeymapEntry(slot=slot, scancode=byte, label=KEYMAP_SLOT_LABELS.get(slot))
                for slot, byte in enumerate(factory)
            ]

        codes = [int(entry.scancode) for entry in entries]
        is_dirty_source = shadow_blank_mirror or all(code == 0x00 for code in codes)
        # G18 P4: a blank mirror no longer blindly means "show factory
        # defaults". When the local store holds a saved keymap for this
        # exact (device, profile, layer), the honest display is the LAST
        # SAVED configuration — shown with its own banner. Without stored
        # data, today's factory-default display is unchanged.
        stored_block: dict[str, Any] | None = None
        if is_dirty_source:
            candidate = self._stored_layer(profile, layer)
            if candidate is not None and candidate.get("keymap"):
                stored_block = candidate
        if stored_block is not None:
            source = "store"
            stored_map = stored_block["keymap"]
            # Partial stored maps merge over the factory table.
            codes = [
                int(stored_map.get(str(slot), int(factory[slot])))
                for slot in range(KEYMAP_SLOTS)
            ]
        elif shadow_blank_mirror:
            source = "factory-defaults"
        elif is_dirty_source:
            source = "factory-default"
            # Blank shadow buffer: display the packaged factory defaults.
            codes = [int(byte) for byte in factory]
        else:
            source = "device"

        types = self._default_types()
        # G17 (retracts G12 item 6): NO display overlay. The G13 cell sweep
        # put CapsLock on slot 60, where the packaged factory table already
        # carries 0x39 · normal — the factory-defaults degradation renders
        # the caps cell honestly on the raw vendor bytes; the slot-58 overlay
        # covered a claim the sweep refuted.
        # G15 item 2: the panel reports the EFFECTIVE types — the same
        # overlay apply-keymap writes. Slot 60 (code 0x39, vendor type 0x01)
        # shows type "normal", matching what the firmware honors;
        # type_name + cell_active give the UI the label and the "cell active"
        # boolean directly.
        display_codes = list(codes)
        # G19B: the macro assignments stored for this pair overlay the
        # display exactly the way apply overlays the wire: assigned cells
        # read as type 0x05 "macro" (the store is the truth — the board
        # cannot report macros back). The cell's own stored code stays
        # visible underneath; macro_label gives the UI its "M3"-style tag.
        _, macro_slots = self._macro_store_view(profile, layer)
        display_types = (
            build_effective_types(bytes(display_codes), types, macro_slots)
            if types is not None
            else None
        )
        slots = []
        for entry in entries:
            code = display_codes[entry.slot]
            type_byte = (
                display_types[entry.slot]
                if display_types is not None and entry.slot < len(display_types)
                else None
            )
            type_label = KEYMAP_TYPE_LABELS.get(type_byte, "reserved")
            macro_id = macro_slots.get(str(entry.slot))
            slots.append(
                {
                    "slot": entry.slot,
                    "code": code,
                    "code_name": code_to_name(code),
                    "code_type": type_byte,
                    "code_type_label": type_label,
                    # G15 item 2: effective-type surface for the UI.
                    "type_name": type_label,
                    "cell_active": type_byte is not None and type_byte != 0xFF,
                    # G19B: macro-cell surface (None when no macro here).
                    "macro_id": macro_id,
                    "macro_label": f"M{macro_id + 1}" if macro_id is not None else None,
                    "physical": KEYMAP_SLOT_LABELS.get(entry.slot),
                    "is_unassigned": code == KEYMAP_UNASSIGNED,
                    "factory_code": int(factory[entry.slot]),
                    # G9 FIX A + G10: False for the 13 matrix positions that
                    # carry no keycap (see NON_KEYCAP_SLOTS, incl. the
                    # head-of-block spares 55-59). The UI renders those as
                    # invisible spacers — a "#NNN" label never appears.
                    "is_keycap": entry.slot not in NON_KEYCAP_SLOTS,
                }
            )

        can_switch = [
            {
                "profile": candidate_profile,
                "layer": candidate_layer,
                "active": (candidate_profile, candidate_layer) == (profile, layer),
                "hint": (
                    ""
                    if (candidate_profile, candidate_layer) == (profile, layer)
                    else KEYMAP_SWITCH_HINT
                ),
            }
            for candidate_profile in KEYMAP_PROFILES
            for candidate_layer in KEYMAP_LAYERS
        ]

        message = f"Keymap mirror read for profile {profile} layer {layer}."
        if stored_block is not None:
            message = KEYMAP_STORE_FALLBACK_BANNER
        elif shadow_blank_mirror:
            message = KEYMAP_BLANK_MIRROR_MESSAGE
        elif is_dirty_source:
            message = (
                f"{KEYMAP_SHADOW_BANNER} — writes land on the device, the mirror "
                "cannot confirm them; physical key test is the only confirmation."
            )
        return {
            "ok": True,
            "message": message,
            "backend": self.backend.name,
            "devices": grouped_devices,
            # G12: verify-armed state (banner + verdict + recent log lines)
            # rides on every keystate fetch so the drawer banner refreshes.
            "verify": self.verify_view(),
            "keymap": {
                "profile": profile,
                "layer": layer,
                "source": source,
                "is_dirty_source": is_dirty_source,
                "slots": slots,
                "can_switch": can_switch,
                "active_profile": profile,
                "active_layer": layer,
            },
            # Remap-target catalog for the UI search dropdown (group + type
            # marker + G9 FIX C bounded search aliases, keycodes.CODE_ALIASES).
            "codes": [
                {
                    "code": code,
                    "name": code_to_name(code),
                    "group": code_group(code),
                    "target_type": target_type(code),
                    "aliases": list(code_aliases(code)),
                }
                for code in all_assignable_codes()
            ],
        }

    def matrix_self_test(self) -> dict[str, Any]:
        """G10 FIX 5: read-only matrix scan (opt-in ONLY — button click /
        CLI flag; the GUI never fires it on its own).

        Reports which GUI-labeled keys are alive per the map by auditing the
        config mirror against the slot table (keymap-slots.js /
        remap/KEYMAP_MAP.md). It performs a config-mirror GET — the same
        traffic as opening the keymap panel — and calls NO writer: apply /
        reset / switch-profile are never reached. On the G8 blank-mirror
        signature it degrades to auditing the packaged factory defaults,
        honestly labelled.
        """
        detected = detect_gmmk_pro()
        self.backend = self.backend or create_backend()
        if hasattr(self.backend, "open") and detected:
            self.backend.open(detected[0])
        try:
            if not self.backend.is_available():
                return {
                    "ok": False,
                    "message": "Matrix self-test needs the keyboard: "
                    + self.backend.install_hint(),
                    "self_test": None,
                }
            profile = int(getattr(self.backend, "profile", 1))
            layer = int(getattr(self.backend, "layer", 1))
            notes: list[str] = []
            try:
                entries = self._backend_io(self.backend.read_keymap, profile, layer)
                factory = self.backend.default_keymap_table()
                codes = [int(entry.scancode) for entry in entries]
                source = f"device mirror (profile {profile} layer {layer})"
                if all(code == 0x00 for code in codes):
                    # G6/G8 shadow buffer: all-zero mirror is not a keymap.
                    codes = [int(byte) for byte in factory]
                    source = "packaged factory defaults"
                    notes.append(
                        "device mirror is all-zero (shadow buffer) — auditing the "
                        "packaged factory defaults instead"
                    )
            except BackendError as exc:
                if KEYMAP_BLANK_MIRROR_SIGNATURE not in str(exc):
                    return {"ok": False, "message": str(exc), "self_test": None}
                factory = self.backend.default_keymap_table()
                codes = [int(byte) for byte in factory]
                source = "packaged factory defaults"
                notes.append(KEYMAP_BLANK_MIRROR_MESSAGE)
            report = build_matrix_self_test_report(codes, factory, source, notes)
            return {
                "ok": True,
                "message": "Matrix self-test complete — read-only scan, no writes sent.",
                "self_test": report,
            }
        finally:
            if hasattr(self.backend, "close"):
                self.backend.close()

    # -- G18 commit 3: local store (P4 persistence, profile export/import) ---
    #
    # The WB5092 GET mirror is blank by quirk (P4): the board cannot tell us
    # what it currently holds, so every value WE successfully wrote is
    # persisted to store.py keyed by (device serial, profile, layer). The
    # store NEVER touches the device — it is a local file only.

    def _device_serial(self) -> str | None:
        """Store key of the SELECTED device (its stable USB physical_id).

        NEVER ``devices[0]``: with two identical boards that silently routes
        the second board's settings/macros into the first board's store record.
        Ambiguity (multiple boards, no target) returns None so writes refuse.
        """
        grouped = _group_devices(detect_gmmk_pro())
        target = self.target_device_id or getattr(self.backend, "device_id", None)
        ids = {d["device_id"] for d in grouped}
        if target and target in ids:
            return str(target)
        if len(grouped) == 1:
            return str(grouped[0]["device_id"])
        return None

    def _per_key_mirror(self) -> dict[str, Any] | None:
        """JSON-safe deep copy of the backend per-key block (G19A).

        Built fresh so a concurrent setter mutating the backend dict can
        never tear the JSON serialization. None on backends without the
        block. The values are the LOCAL mirror — there is no device
        readback of LED state on this board.
        """
        per_key = getattr(self.backend, "per_key", None)
        if not isinstance(per_key, dict):
            return None
        slots_out: dict[str, Any] = {}
        slots = per_key.get("slots")
        if isinstance(slots, dict):
            for slot_key, entry in list(slots.items()):
                if not isinstance(entry, dict):
                    continue
                rgb = entry.get("rgb")
                if (
                    isinstance(rgb, (list, tuple))
                    and len(rgb) == 3
                    and all(isinstance(ch, int) and not isinstance(ch, bool) for ch in rgb)
                    and isinstance(entry.get("vis"), str)
                ):
                    slots_out[str(slot_key)] = {
                        "vis": str(entry["vis"]),
                        "rgb": [int(ch) for ch in rgb],
                    }
        brightness = per_key.get("brightness")
        return {
            "enabled": bool(per_key.get("enabled")),
            # G19-FIX3: the persisted-apply flag rides the mirror so it
            # round-trips through the store (and export/import). Records
            # without it — old stores/imports — default False.
            "applied": bool(per_key.get("applied", False)),
            "brightness": int(brightness) if isinstance(brightness, int) else 100,
            "slots": slots_out,
        }

    def _settings_snapshot(self) -> dict[str, Any]:
        """Current backend settings, restricted to the store schema keys."""
        backend_state = getattr(self.backend, "state", None)
        snapshot: dict[str, Any] = {}
        for attr, low, high in (
            ("brightness", 0, 100),
            ("speed", 0, 100),
            ("effect", 0, 255),
        ):
            value = getattr(backend_state, attr, None)
            if isinstance(value, int) and not isinstance(value, bool) and low <= value <= high:
                snapshot[attr] = int(value)
        color_name = getattr(self.backend, "color_name", None)
        if isinstance(color_name, str) and 1 <= len(color_name) <= 40:
            snapshot["color_name"] = color_name
        for attr in ("polling_rate", "input_latency_ms"):
            value = getattr(self.backend, attr, None)
            if isinstance(value, int) and not isinstance(value, bool):
                snapshot[attr] = int(value)
        side_lights = getattr(self.backend, "side_lights", None)
        if isinstance(side_lights, bool):
            snapshot["side_lights"] = side_lights
        win_lock = getattr(self.backend, "win_lock", None)
        if isinstance(win_lock, bool):
            snapshot["win_lock"] = win_lock
        per_key = self._per_key_mirror()
        if per_key is not None:
            snapshot["per_key"] = per_key
        return snapshot

    def _store_record_settings(self) -> None:
        """Persist the settings snapshot for the active profile/layer.
        Never breaks the action path: a store failure is a logged note."""
        serial = self._device_serial()
        if not serial:
            return
        profile = int(getattr(self.backend, "profile", 1))
        layer = int(getattr(self.backend, "layer", 1))
        try:
            store.record(serial, profile, layer, settings=self._settings_snapshot())
        except (store.StoreError, OSError) as exc:
            self._log_line(f"store settings write failed: {exc}")

    def _store_record_keymap(self, profile: int, layer: int, codes: bytes) -> None:
        """Persist an applied matrix for (profile, layer); log-only on error."""
        serial = self._device_serial()
        if not serial:
            return
        try:
            store.record(serial, profile, layer, keymap=store.keymap_from_codes(codes))
        except (store.StoreError, OSError) as exc:
            self._log_line(f"store keymap write failed: {exc}")

    def _stored_layer(self, profile: int, layer: int) -> dict[str, Any] | None:
        """Stored block for the connected device's pair; None when absent."""
        serial = self._device_serial()
        if not serial:
            return None
        return store.get_layer(store.load(), serial, profile, layer)

    # ------------------------------------------------------------------
    # G19B: MACROS — store is the truth. The board has no macro readback
    # (GET mirror is the blank shadow, live evidence 2026-11-15; Windows
    # CORE keeps the same one-way model), so the local store IS the macro
    # library. NOTHING in this block ever touches the device: macros reach
    # the keyboard ONLY through the apply stage below (cmd 0x04 + 0x05),
    # which the operator fires with Apply — the drawer footer says exactly
    # that. Storage shape (least disturbance to the staged-apply machinery,
    # see store.py header): macros + macro_slots ride the per-(device,
    # profile, layer) `settings` block, SCHEMA_VERSION unchanged.
    # ------------------------------------------------------------------

    def _macro_store_view(self, profile: int, layer: int) -> tuple[dict, dict]:
        """(macros, macro_slots) stored for one profile/layer pair."""
        block = self._stored_layer(profile, layer)
        settings = (block or {}).get("settings") or {}
        macros = settings.get("macros")
        slots = settings.get("macro_slots")
        return (
            dict(macros) if isinstance(macros, dict) else {},
            {str(k): int(v) for k, v in slots.items()} if isinstance(slots, dict) else {},
        )

    def _macro_context(self) -> tuple[str, int, int, dict, dict] | None:
        """Store context for macro edits: (serial, profile, layer, macros,
        macro_slots) — None when no device is connected (the store is keyed
        by the device serial, and macros belong to a profile on a board)."""
        serial = self._device_serial()
        if not serial:
            return None
        profile = int(getattr(self.backend, "profile", 1))
        layer = int(getattr(self.backend, "layer", 1))
        macros, macro_slots = self._macro_store_view(profile, layer)
        return serial, profile, layer, macros, macro_slots

    def _macro_stage(self, profile: int, layer: int) -> None:
        """G19B/G20 apply stage — runs INSIDE the io lock right after the
        bind-first matrix write (``_bind_first_matrix_write(after=...)``).

        Plan order: bind (0x01) -> matrix (0x03) -> cmd 0x04 ONLY when
        at least one key currently carries a macro (vendor: the type buffer
        is not even built otherwise) -> ONE cmd 0x05 per stored macro in
        MacroID order -> re-assert the profile bind (cmd 0x01) TWICE with
        550 ms spacing (CORE 2.1.23 / wheelguard `DELAY_LONG`, device-proven
        on WB5092 2026-12-28). With zero macros nothing extra goes out: the
        emitted sequence stays byte-identical to HEAD.

        Frame spacing follows CORE 2.1.23: 150 ms between 0x04/0x05/0x03,
        550 ms between the two final commits. Delays are module constants so
        device-free tests can zero them.
        """
        macros, macro_slots = self._macro_store_view(profile, layer)
        assignments: dict[int, int] = {}
        for slot_key, macro_id in macro_slots.items():
            macro = macros.get(str(macro_id))
            if macro is not None:  # pair guard makes misses impossible
                assignments[int(slot_key)] = int(macro["repeat"])
        sent = 0
        if assignments:
            self._log_line(
                f"macro stage: cmd 0x04 macro type table "
                f"({len(assignments)} assigned slot(s))"
            )
            self.backend.write_macro_type_table(profile, layer, assignments)
            sent += 1
            time.sleep(MACRO_FRAME_PAUSE)
        for macro_id_key in sorted(macros, key=int):
            # Store is the truth: content was validated on save, there is no
            # readback to compare against afterwards.
            self.backend.write_macro_data(
                int(macro_id_key), macros[macro_id_key]["events"]
            )
            sent += 1
            time.sleep(MACRO_FRAME_PAUSE)
        if not sent:
            return
        self._log_line(
            f"macro stage: {sent} macro report(s) sent — macros live on "
            "this computer, the board cannot report them back"
        )
        # CORE 2.1.23 / wheelguard: commit twice with 550 ms spacing after
        # macro/key changes on GMMK Pro (commit_keys=True). The first commit
        # also re-asserts the profile/layer selectors carried by cmd 0x04.
        for commit_no in (1, 2):
            try:
                self.backend.change_profile(profile, layer)
            except BackendError as exc:
                self._log_line(f"macro stage: commit {commit_no} unverified ({exc})")
            time.sleep(MACRO_COMMIT_PAUSE)

    def _store_clear_macro_slots(self, profile: int, layer: int) -> None:
        """Factory-reset companion: clearing the keymap ALSO clears every
        MACRO ASSIGNMENT (the cells revert to the factory table on the
        wire). The macro LIBRARY (macros content) stays — macros are deleted
        only on purpose, via the drawer / api/macro/delete."""
        serial = self._device_serial()
        if not serial:
            return
        block = self._stored_layer(profile, layer) or {}
        if "macro_slots" not in (block.get("settings") or {}):
            return
        try:
            store.record(serial, profile, layer, settings={"macro_slots": {}})
        except (store.StoreError, OSError) as exc:
            self._log_line(f"store macro assignment clear failed: {exc}")

    @staticmethod
    def _macro_id_or_error(value: Any) -> int | str:
        """MacroID validation shared by the four macro routes: int 0..9 or
        an error string (routes answer 400)."""
        if not isinstance(value, int) or isinstance(value, bool):
            return "id must be an integer MacroID (0..9)."
        if value not in store.MACRO_ID_RANGE:
            return "id must be between 0 and 9 (macro keys M1..M10)."
        return value

    def _target_write_error(self) -> str | None:
        """Refuse ALL writes when multiple boards exist and none is selected."""
        grouped = _group_devices(detect_gmmk_pro())
        if len(grouped) <= 1:
            return None
        target = self.target_device_id or getattr(self.backend, "device_id", None)
        if target in {d["device_id"] for d in grouped}:
            return None
        return (
            f"{len(grouped)} GMMK boards detected — select a target board "
            "(POST /api/device/select) before reading or writing."
        )

    @staticmethod
    def _macro_event_error(event: Any, where: str) -> str | None:
        """Structural check (store validator) + the keycodes CATALOG check
        the store deliberately leaves to the API (import-free module rule):
        every macro event code must be a key this board can carry."""
        try:
            store.validate_macro_event(event, where)
        except store.StoreError as exc:
            return f"Macro save rejected: {exc}"
        catalog = set(all_assignable_codes())
        if isinstance(event, dict) and event.get("code") not in catalog:
            return (
                f"Macro save rejected: event code {event.get('code')!r} is not "
                "a key in the keymap catalog."
            )
        return None

    def macro_save(self, payload: Any) -> dict[str, Any]:
        """POST /api/macro/save {id, name, repeat, events} — store write
        ONLY (the device learns about it at the next Apply)."""
        guard = self._target_write_error()
        if guard:
            return {"ok": False, "message": guard}
        ctx = self._macro_context()
        if ctx is None:
            return {"ok": False, "message": "No GMMK Pro detected in /sys/class/hidraw."}
        serial, profile, layer, macros, macro_slots = ctx
        if not isinstance(payload, dict):
            return {"ok": False, "message": "Macro payload must be a JSON object."}
        macro_id = self._macro_id_or_error(payload.get("id"))
        if isinstance(macro_id, str):
            return {"ok": False, "message": macro_id}
        events = payload.get("events")
        if not isinstance(events, list):
            return {"ok": False, "message": "events must be a list of steps."}
        for index, event in enumerate(events):
            error = self._macro_event_error(event, f"macro {macro_id} event {index}")
            if error:
                return {"ok": False, "message": error}
        try:
            macro = store.validate_macro(
                {
                    "name": payload.get("name"),
                    "repeat": payload.get("repeat"),
                    "events": events,
                },
                f"macro {macro_id}",
            )
            macros_out = dict(macros)
            macros_out[str(macro_id)] = macro
            store.validate_macro_pair(macros_out, macro_slots)
            store.record(
                serial, profile, layer, settings={"macros": macros_out}
            )
        except (store.StoreError, TypeError, ValueError) as exc:
            return {"ok": False, "message": f"Macro save rejected: {exc}"}
        saved, slots = self._macro_store_view(profile, layer)
        return {
            "ok": True,
            "message": (
                f"Saved M{macro_id + 1} ({len(macro['events'])} step(s)) on "
                "this computer — press Apply to write it to the board."
            ),
            "macros": saved,
            "macro_slots": slots,
        }

    def macro_delete(self, payload: Any) -> dict[str, Any]:
        """POST /api/macro/delete {id} — removing a macro ALSO clears every
        cell that assigns it (plan: no dangling references, cells revert to
        their stored key on the next Apply). Store-only."""
        guard = self._target_write_error()
        if guard:
            return {"ok": False, "message": guard}
        ctx = self._macro_context()
        if ctx is None:
            return {"ok": False, "message": "No GMMK Pro detected in /sys/class/hidraw."}
        serial, profile, layer, macros, macro_slots = ctx
        macro_id = self._macro_id_or_error(
            payload.get("id") if isinstance(payload, dict) else None
        )
        if isinstance(macro_id, str):
            return {"ok": False, "message": macro_id}
        if str(macro_id) not in macros:
            return {"ok": False, "message": f"There is no stored macro M{macro_id + 1}."}
        macros_out = {key: value for key, value in macros.items() if key != str(macro_id)}
        slots_out = {
            slot: value
            for slot, value in macro_slots.items()
            if value != macro_id
        }
        cleared = len(macro_slots) - len(slots_out)
        try:
            store.record(
                serial,
                profile,
                layer,
                settings={"macros": macros_out, "macro_slots": slots_out},
            )
        except (store.StoreError, OSError) as exc:
            return {"ok": False, "message": f"Macro delete rejected: {exc}"}
        saved, slots = self._macro_store_view(profile, layer)
        note = (
            f" ({cleared} key assignment(s) cleared)"
            if cleared
            else ""
        )
        return {
            "ok": True,
            "message": f"Deleted M{macro_id + 1} from this computer{note}.",
            "macros": saved,
            "macro_slots": slots,
        }

    def macro_assign(self, payload: Any) -> dict[str, Any]:
        """POST /api/macro/assign {slot, id|null} — bind a key (slot 0..119)
        to a macro, or pass id=null to clear the assignment. The slot's own
        stored key code STAYS (unassigning reverts the cell through the
        existing default-table display logic); only the WIRE bytes change at
        Apply (type 0x05, code = MacroID). Store-only."""
        guard = self._target_write_error()
        if guard:
            return {"ok": False, "message": guard}
        ctx = self._macro_context()
        if ctx is None:
            return {"ok": False, "message": "No GMMK Pro detected in /sys/class/hidraw."}
        serial, profile, layer, macros, macro_slots = ctx
        if not isinstance(payload, dict):
            return {"ok": False, "message": "Macro assignment payload must be a JSON object."}
        slot = payload.get("slot")
        if not isinstance(slot, int) or isinstance(slot, bool) or not 0 <= slot < KEYMAP_SLOTS:
            return {"ok": False, "message": f"slot must be an integer 0..{KEYMAP_SLOTS - 1}."}
        macro_id = payload.get("id")
        slots_out = dict(macro_slots)
        if macro_id is None:
            slots_out.pop(str(slot), None)
            verb = f"slot {slot} no longer carries a macro"
        else:
            checked = self._macro_id_or_error(macro_id)
            if isinstance(checked, str):
                return {"ok": False, "message": checked}
            if str(checked) not in macros:
                return {
                    "ok": False,
                    "message": (
                        f"M{checked + 1} has no stored macro content — save it "
                        "in the Macro Editor first."
                    ),
                }
            slots_out[str(slot)] = checked
            verb = f"slot {slot} now carries M{checked + 1}"
        try:
            store.validate_macro_pair(macros, slots_out)
            store.record(serial, profile, layer, settings={"macro_slots": slots_out})
        except (store.StoreError, TypeError, ValueError) as exc:
            return {"ok": False, "message": f"Macro assignment rejected: {exc}"}
        saved, slots = self._macro_store_view(profile, layer)
        return {
            "ok": True,
            "message": f"{verb} on this computer — press Apply to write it to the board.",
            "macros": saved,
            "macro_slots": slots,
        }

    def macro_unassign_slots_of(self, payload: Any) -> dict[str, Any]:
        """POST /api/macro/unassign-slots-of {id} — clear EVERY cell that
        assigns this macro (the companion the UI calls before a delete;
        /api/macro/delete also does it inline). Store-only."""
        guard = self._target_write_error()
        if guard:
            return {"ok": False, "message": guard}
        ctx = self._macro_context()
        if ctx is None:
            return {"ok": False, "message": "No GMMK Pro detected in /sys/class/hidraw."}
        serial, profile, layer, macros, macro_slots = ctx
        macro_id = self._macro_id_or_error(
            payload.get("id") if isinstance(payload, dict) else None
        )
        if isinstance(macro_id, str):
            return {"ok": False, "message": macro_id}
        slots_out = {
            slot: value
            for slot, value in macro_slots.items()
            if value != macro_id
        }
        cleared = len(macro_slots) - len(slots_out)
        try:
            store.record(serial, profile, layer, settings={"macro_slots": slots_out})
        except (store.StoreError, OSError) as exc:
            return {"ok": False, "message": f"Macro unassign rejected: {exc}"}
        saved, slots = self._macro_store_view(profile, layer)
        return {
            "ok": True,
            "message": (
                f"Cleared {cleared} key assignment(s) of M{macro_id + 1} — "
                "press Apply to write the reverted cells to the board."
            ),
            "macros": saved,
            "macro_slots": slots,
        }


    def export_profile(self, profile: Any = None, layer: Any = None) -> dict[str, Any]:
        """The stored profile/layer as an export document (local file only)."""
        try:
            profile_i = (
                int(profile) if profile is not None
                else int(getattr(self.backend, "profile", 1))
            )
            layer_i = (
                int(layer) if layer is not None
                else int(getattr(self.backend, "layer", 1))
            )
        except (TypeError, ValueError):
            return {"ok": False, "message": "profile and layer must be integers."}
        if profile_i not in KEYMAP_PROFILES or layer_i not in KEYMAP_LAYERS:
            return {"ok": False, "message": "profile and layer must be between 1 and 3."}
        serial = self._device_serial()
        if not serial:
            return {"ok": False, "message": "No GMMK Pro detected in /sys/class/hidraw."}
        document = store.export_layer(serial, profile_i, layer_i)
        if document is None:
            return {
                "ok": False,
                "message": f"Nothing saved yet for profile {profile_i} layer {layer_i}.",
            }
        return {
            "ok": True,
            "filename": f"open-glorious-core-p{profile_i}-l{layer_i}.json",
            "document": document,
        }

    def import_profile(self, payload: Any) -> dict[str, Any]:
        """Validate an imported profile block into the STORE — staging only.

        Import NEVER writes the device: the operator still presses Apply,
        which runs the existing gated bind-first path. Accepted shapes: the
        export document / bare block (``keymap`` and/or ``settings`` with
        optional profile/layer) or a FULL store document (``devices``; this
        device's entry, or its only entry, is taken).
        """
        guard = self._target_write_error()
        if guard:
            return {"ok": False, "message": guard}
        if not isinstance(payload, dict):
            return {"ok": False, "message": "Import payload must be a JSON object."}
        serial = self._device_serial()
        if not serial:
            return {"ok": False, "message": "No GMMK Pro detected in /sys/class/hidraw."}
        active_profile = int(getattr(self.backend, "profile", 1))
        active_layer = int(getattr(self.backend, "layer", 1))
        wanted_profile = payload.get("profile")
        wanted_layer = payload.get("layer")
        keymap_in: Any = None
        settings_in: Any = None
        profile = active_profile
        layer = active_layer
        try:
            if "keymap" in payload or "settings" in payload:
                profile = int(wanted_profile if wanted_profile is not None else active_profile)
                layer = int(wanted_layer if wanted_layer is not None else active_layer)
                keymap_in = payload.get("keymap")
                settings_in = payload.get("settings")
                if keymap_in is None and settings_in is None:
                    return {
                        "ok": False,
                        "message": "Import rejected: block carries neither keymap nor settings.",
                    }
            elif isinstance(payload.get("devices"), dict):
                document = store._validated_document(payload)
                devices = document["devices"]
                if serial in devices:
                    source_serial = serial
                elif len(devices) == 1:
                    source_serial = next(iter(devices))
                else:
                    return {
                        "ok": False,
                        "message": "Import document does not match the connected device.",
                    }
                if wanted_profile is not None and wanted_layer is not None:
                    profile = int(wanted_profile)
                    layer = int(wanted_layer)
                    block = store.get_layer(document, source_serial, profile, layer)
                    if block is None:
                        return {
                            "ok": False,
                            "message": f"Import document has no profile {profile} layer {layer}.",
                        }
                else:
                    pairs = sorted(
                        (int(p), int(l))
                        for p, prof in devices[source_serial]["profiles"].items()
                        for l in prof["layers"]
                    )
                    if not pairs:
                        return {"ok": False, "message": "Import document stores no layers."}
                    profile, layer = pairs[0]
                    block = store.get_layer(document, source_serial, profile, layer)
                keymap_in = block.get("keymap")
                settings_in = block.get("settings")
                if keymap_in is None and settings_in is None:
                    return {
                        "ok": False,
                        "message": f"Import document's profile {profile} layer {layer} is empty.",
                    }
            else:
                return {
                    "ok": False,
                    "message": "Import rejected: no keymap/settings block and no devices document.",
                }
            catalog = set(all_assignable_codes())
            keymap_valid = store.validate_keymap(keymap_in) if keymap_in is not None else None
            if keymap_valid is not None:
                for slot_key, code in keymap_valid.items():
                    if code not in catalog:
                        return {
                            "ok": False,
                            "message": (
                                f"Import rejected: code 0x{code:02X} at slot {slot_key} "
                                "is not an assignable key."
                            ),
                        }
            settings_valid = (
                store.validate_settings(settings_in) if settings_in is not None else None
            )
            if settings_valid is not None:
                # G19B: macros ride the settings validation (shape, 1..82
                # steps, delay 1..65535, repeat 0..2, name, the slot/library
                # pair guard). The catalog membership check — a MACRO EVENT
                # code must be a key this board can carry — is API-side, the
                # same split as /api/macro/save. Bad import => 400 answer and
                # the store stays UNTOUCHED (nothing is recorded until every
                # check below has passed).
                for macro_key, macro in (settings_valid.get("macros") or {}).items():
                    for index, event in enumerate(macro["events"]):
                        if event["code"] not in catalog:
                            return {
                                "ok": False,
                                "message": (
                                    f"Import rejected: macro {macro_key} (M{int(macro_key) + 1}) "
                                    f"event {index} code 0x{event['code']:02X} is not an "
                                    "assignable key."
                                ),
                            }
            if keymap_valid is None and settings_valid is None:
                return {"ok": False, "message": "Import rejected: nothing to import."}
            block = store.record(serial, profile, layer, keymap=keymap_valid, settings=settings_valid)
        except (store.StoreError, TypeError, ValueError) as exc:
            return {"ok": False, "message": f"Import rejected: {exc}"}
        count = len(keymap_valid or {})
        if keymap_valid:
            message = (
                f"Imported {count} key{'s' if count != 1 else ''} into profile {profile} "
                f"layer {layer} — staged only, nothing written to the device."
            )
        else:
            message = (
                f"Imported settings into profile {profile} layer {layer} — saved "
                "locally, nothing written to the device."
            )
        return {
            "ok": True,
            "message": message,
            "profile": profile,
            "layer": layer,
            "keymap": dict(keymap_valid or {}),
            "settings": dict(block.get("settings", {})),
        }

    def split_macro_delays(self, payload: Any) -> dict[str, Any]:
        """POST /api/macro/split {events} — pure expansion, no store/device IO.

        Explicit operator action: converts waits > 32767 ms into firmware-safe
        <=30000 ms redundant-keyup steps plus a 1 ms trailing terminator.
        """
        events = payload.get("events") if isinstance(payload, dict) else None
        if not isinstance(events, list):
            return {"ok": False, "message": "events must be a list of steps."}
        for index, event in enumerate(events):
            error = self._macro_event_error(event, f"macro step {index}")
            if error and "delay" not in error:
                return {"ok": False, "message": error}
        try:
            expanded = split_long_macro_delays(events)
            for index, event in enumerate(expanded):
                error = self._macro_event_error(event, f"expanded step {index}")
                if error:
                    return {"ok": False, "message": error}
        except (BackendError, KeyError, TypeError, ValueError) as exc:
            return {"ok": False, "message": f"Split rejected: {exc}"}
        return {
            "ok": True,
            "events": expanded,
            "message": (
                f"Expanded {len(events)} step(s) into {len(expanded)} "
                "firmware-safe step(s) (delays <= 32767 ms) — review, then Save."
            ),
        }

    def run_action(self, action: str, value: Any = None) -> dict[str, Any]:
        bind_write_banner: str | None = None
        try:
            if action == "select-device":
                return self.select_device(value)
            if action == "refresh":
                return self.get_state()
            guard = self._target_write_error()
            if guard:
                return {"ok": False, "message": guard}
            if action == MATRIX_SELF_TEST_ACTION:
                # G10: opt-in read-only scan; never fired on page load.
                return self.matrix_self_test()
            if action == "set_brightness":
                message = self._backend_io(self.backend.set_brightness, int(value), True)
            elif action == "set_effect":
                message = self._backend_io(self.backend.set_effect, int(value), True)
            elif action == "set_speed":
                message = self._backend_io(self.backend.set_speed, int(value), True)
            elif action == "set_hue":
                message = self._backend_io(self.backend.set_hue, int(value), True)
            elif action == "set_saturation":
                message = self._backend_io(self.backend.set_saturation, int(value), True)
            elif action == "set_color":
                message = self._backend_io(self.backend.set_color_name, str(value), True)
            elif action == "set_custom_color":
                if not isinstance(value, dict):
                    return {"ok": False, "message": "Custom color payload must be an object."}
                message = self._backend_io(
                    self.backend.set_rgb_color,
                    int(value.get("red", 0)),
                    int(value.get("green", 0)),
                    int(value.get("blue", 0)),
                    True,
                    str(value.get("group")) if value.get("group") is not None else None,
                )
            elif action == "set_polling_rate":
                message = self._backend_io(self.backend.set_polling_rate, value, True)
            elif action == "set_input_latency":
                message = self._backend_io(self.backend.set_input_latency, value, True)
            elif action == "set_side_lights":
                message = self._backend_io(self.backend.set_side_lights, value, True)
            elif action == "set_win_lock":
                # G19A: flag only — reaches the keyboard with the next
                # Apply (properties byte [5]); no device write here.
                message = self._backend_io(self.backend.set_win_lock, value)
            elif action == "set_per_key_enable":
                message = self._backend_io(self.backend.set_per_key_enabled, value)
            elif action == "set_per_key_brightness":
                message = self._backend_io(self.backend.set_per_key_brightness, value)
            elif action == "set_per_key_color":
                if not isinstance(value, dict):
                    return {
                        "ok": False,
                        "message": "Per-key color payload must be an object with 'slot' and 'rgb'.",
                    }
                message = self._backend_io(
                    self.backend.set_per_key_color,
                    value.get("slot"),
                    value.get("rgb"),
                    value.get("vis"),
                )
            elif action == "set_per_key_clear":
                message = self._backend_io(self.backend.clear_per_key_slot, value)
            elif action == "save":
                message = self._backend_io(self.backend.save)
            elif action == "device_indication":
                message = self._backend_io(self.backend.device_indication)
            elif action == "apply-keymap":
                raw = value.get("codes") if isinstance(value, dict) else None
                if (
                    not isinstance(raw, list)
                    or len(raw) != KEYMAP_SLOTS
                    or not all(
                        isinstance(code, int)
                        and not isinstance(code, bool)
                        and 0 <= code <= 0xFF
                        for code in raw
                    )
                ):
                    return {
                        "ok": False,
                        "message": f"Keymap payload must carry {KEYMAP_SLOTS} integer codes (0-255).",
                    }
                profile = int(getattr(self.backend, "profile", 1))
                layer = int(getattr(self.backend, "layer", 1))
                raw_bytes = bytes(raw)
                # G19B: WIRE-time macro overlay. The store and last-good keep
                # the RAW user codes (hard rule 2 territory); the cmd-0x03
                # payload carries code=MacroID + type 0x05 at assigned slots.
                # With no macro assignments wire_bytes == raw_bytes and the
                # types call behaves exactly as before (hard rule 3).
                _, macro_slots = self._macro_store_view(profile, layer)
                wire_bytes = build_macro_wire_codes(raw_bytes, macro_slots)
                # G15: the GUI payload carries CODES only; pairing them with
                # the packaged vendor types verbatim leaves every assigned
                # 0xFF-type slot INACTIVE — the firmware honors the type byte
                # as cell activation. Send the effective types overlay
                # explicitly.
                default_types = self._default_types()
                effective_types = (
                    build_effective_types(wire_bytes, default_types, macro_slots)
                    if default_types is not None
                    else None
                )
                # G16: bind (cmd 0x01) immediately before the matrix write
                # (cmd 0x03) — a profile-drifted GUI counter otherwise sends
                # the matrix to a profile the operator is not typing on (the
                # 13:07 NO CHANGE). One lock: bind+write are atomic.
                # G19B: the macro stage (0x04/0x05 + re-assert, plan order)
                # rides the same lock right after the matrix write.
                # G20 FIX: the GET mirror echoes the PHYSICAL key code (0x45
                # F12) at macro-assigned slots, while cmd 0x03 carries
                # code=MacroID (0x00) + type 0x05. Strict compare against
                # wire_bytes alone always false-errors ("mirror 0x45, payload
                # 0x00"), aborting BEFORE _macro_stage ever runs — so GUI
                # macro assignment to F12 never reached the board. Accept
                # either mirror representation (still strict on all other
                # slots) and let the macro stage proceed.
                # Either representation is accepted (still strict on all
                # other slots); pass the kwarg ONLY for macro writes so
                # backend mocks/other callers keep their exact signature.
                verify_kwargs = (
                    {"verify_codes": (raw_bytes, wire_bytes)} if macro_slots else {}
                )
                message = self._backend_io(
                    self._bind_first_matrix_write,
                    "apply-keymap",
                    profile,
                    layer,
                    lambda: self.backend.set_keymap_codes(
                        profile, layer, wire_bytes, effective_types, **verify_kwargs
                    ),
                    self._macro_stage,
                )
                # G12 item 1: persist every applied matrix as last-good
                # insurance. Runs OUTSIDE the io lock's backend call; the
                # applied codes ride in `pending` and only become the
                # revertable state on an operator-confirmed press (item 4).
                self._record_last_good_apply(profile, layer, bytes(raw))
                # G18 commit 3: the applied matrix is also the device's
                # truth for the blank-mirror fallback — persist it.
                self._store_record_keymap(profile, layer, bytes(raw))
                bind_write_banner = KEYMAP_BIND_WRITE_BANNER.format(
                    profile=profile, layer=layer
                )
            elif action == "reset-keymap":
                profile = int(getattr(self.backend, "profile", 1))
                layer = int(getattr(self.backend, "layer", 1))
                # G19B docstring-level contract (plan): clearing the keymap
                # ALSO clears every macro ASSIGNMENT for the pair — the
                # cells revert to the factory table. The macro LIBRARY
                # stays: macros are content on this computer and are deleted
                # only explicitly (/api/macro/delete). Cleared BEFORE the
                # write so the stage below cannot send a stale 0x04.
                self._store_clear_macro_slots(profile, layer)
                # G16: same bind-first rule for the factory-reset write.
                # G19B: the stored library still rides out (one 0x05 per
                # macro) — there are no assignments anymore, so no 0x04.
                message = self._backend_io(
                    self._bind_first_matrix_write,
                    "reset-keymap",
                    profile,
                    layer,
                    lambda: self.backend.reset_keymap(profile, layer),
                    self._macro_stage,
                )
                # The device now holds the factory table — the store must
                # agree, or the blank-mirror fallback would resurrect old
                # remaps after a factory reset.
                self._store_record_keymap(
                    profile, layer, self.backend.default_keymap_table()
                )
                bind_write_banner = KEYMAP_BIND_WRITE_BANNER.format(
                    profile=profile, layer=layer
                )
            elif action == "switch-profile":
                if not isinstance(value, dict):
                    return {"ok": False, "message": "Profile payload must be an object with profile and layer."}
                try:
                    profile = int(value.get("profile", 0))
                    layer = int(value.get("layer", 0))
                except (TypeError, ValueError):
                    return {"ok": False, "message": "profile and layer must be integers."}
                if profile not in KEYMAP_PROFILES or layer not in KEYMAP_LAYERS:
                    return {"ok": False, "message": "profile and layer must be between 1 and 3."}
                message = self._backend_io(self.backend.change_profile, profile, layer)
            else:
                return {"ok": False, "message": f"Unknown action: {action}"}
        except BackendError as exc:
            return {"ok": False, "message": str(exc)}

        # G18 commit 3: every SUCCESSFUL settings write updates the local
        # store for the active (device, profile, layer) triple.
        if action in SETTINGS_PERSIST_ACTIONS:
            self._store_record_settings()

        state = self.get_state()
        state["message"] = message
        if bind_write_banner is not None:
            # G16 item 3: the drawer banner names the exact profile/layer the
            # bind-first write targeted (the UI only paints this sentence).
            state["keymap_write_banner"] = bind_write_banner
        return state


class AppRequestHandler(SimpleHTTPRequestHandler):
    controller: OpenGloriousCoreWebController

    def __init__(self, *args, directory: str | None = None, controller: OpenGloriousCoreWebController | None = None, **kwargs) -> None:
        self.controller = controller or OpenGloriousCoreWebController()
        super().__init__(*args, directory=directory, **kwargs)

    def do_GET(self) -> None:
        if self.path == "/api/state":
            self._send_json(self.controller.get_state())
            return
        if self.path == "/api/keystate":
            self._send_json(self.controller.get_keystate())
            return
        if urlparse(self.path).path == "/api/export":
            self._send_export()
            return
        if self.path == "/":
            self.path = "/index.html"
        super().do_GET()

    def do_POST(self) -> None:
        if self.path not in (
            "/api/action",
            "/api/verify-remap",
            "/api/keyevent",
            "/api/import",
            "/api/device/select",
            "/api/macro/split",
        ) \
                and self.path not in SETTINGS_POST_ROUTES \
                and self.path not in MACRO_POST_ROUTES:
            self.send_error(HTTPStatus.NOT_FOUND, "Unknown endpoint")
            return

        length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(length)
        try:
            payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except json.JSONDecodeError:
            self._send_json({"ok": False, "message": "Invalid JSON payload."}, status=HTTPStatus.BAD_REQUEST)
            return
        if not isinstance(payload, dict):
            payload = {}

        if self.path == "/api/device/select":
            result = self.controller.select_device(payload)
            self._send_json(result, status=HTTPStatus.OK if result.get("ok", False) else HTTPStatus.BAD_REQUEST)
            return
        if self.path == "/api/macro/split":
            result = self.controller.split_macro_delays(payload)
            self._send_json(result, status=HTTPStatus.OK if result.get("ok", False) else HTTPStatus.BAD_REQUEST)
            return

        if self.path == "/api/verify-remap":
            # G12: arm the matcher for a just-written slot (60 s auto-revert).
            result = self.controller.arm_verify(payload.get("slot"), payload.get("expect"))
            self._send_json(result, status=HTTPStatus.OK if result.get("ok", False) else HTTPStatus.BAD_REQUEST)
            return
        if self.path == "/api/keyevent":
            # G12: one keydown observed by the page logger. Matched against
            # the armed expectation only — no storage beyond that.
            result = self.controller.record_key_event(payload.get("code"), payload.get("key"))
            self._send_json(result, status=HTTPStatus.OK if result.get("ok", False) else HTTPStatus.BAD_REQUEST)
            return

        if self.path == "/api/import":
            # G18 commit 3: import validates + stages in the LOCAL store.
            # It physically cannot write the device (no backend call).
            result = self.controller.import_profile(payload)
            self._send_json(result, status=HTTPStatus.OK if result.get("ok", False) else HTTPStatus.BAD_REQUEST)
            return

        if self.path in MACRO_POST_ROUTES:
            # G19B: macro library/assignment routes — local store writes
            # only, validation errors answer 400, the device is never
            # touched (macros reach the board with the next Apply).
            handler = {
                "/api/macro/save": self.controller.macro_save,
                "/api/macro/delete": self.controller.macro_delete,
                "/api/macro/assign": self.controller.macro_assign,
                "/api/macro/unassign-slots-of": self.controller.macro_unassign_slots_of,
            }[self.path]
            result = handler(payload)
            self._send_json(result, status=HTTPStatus.OK if result.get("ok", False) else HTTPStatus.BAD_REQUEST)
            return

        if self.path in SETTINGS_POST_ROUTES:
            # G19A: dedicated settings routes (win-lock + per-key). Same
            # payload contract as /api/action; validation errors answer 400.
            # No device writes here — the store is the source of truth and
            # the board gets the values on the next lighting Apply.
            result = self.controller.run_action(
                SETTINGS_POST_ROUTES[self.path], payload.get("value")
            )
            self._send_json(result, status=HTTPStatus.OK if result.get("ok", False) else HTTPStatus.BAD_REQUEST)
            return

        result = self.controller.run_action(payload.get("action", ""), payload.get("value"))
        self._send_json(result, status=HTTPStatus.OK if result.get("ok", False) else HTTPStatus.BAD_REQUEST)

    def _send_export(self) -> None:
        """G18 commit 3: /api/export — the stored profile/layer as a JSON
        attachment (local store read only; never touches the device)."""
        query = parse_qs(urlparse(self.path).query)
        profile = query.get("profile", [None])[0]
        layer = query.get("layer", [None])[0]
        result = self.controller.export_profile(profile, layer)
        if not result.get("ok"):
            self._send_json(
                {"ok": False, "message": result.get("message", "Export failed.")},
                status=HTTPStatus.NOT_FOUND,
            )
            return
        body = json.dumps(result["document"], indent=2, sort_keys=True).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header(
            "Content-Disposition", f'attachment; filename="{result["filename"]}"'
        )
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args) -> None:
        return

    def _send_json(self, payload: dict[str, Any], status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def run_matrix_self_test_cli() -> int:
    """G10 FIX 5 CLI form: print the read-only matrix audit and exit — no
    server, no Qt window. Opt-in only (``--self-test-matrix``); performs no
    writes (same read-only path as the GUI button)."""
    controller = OpenGloriousCoreWebController()
    result = controller.matrix_self_test()
    report = result.get("self_test")
    if report:
        for line in report:
            print(line)
        print(result.get("message", ""))
        return 0
    print(f"Matrix self-test unavailable: {result.get('message', 'unknown error')}")
    return 1


def main() -> None:
    if MATRIX_SELF_TEST_FLAG in sys.argv[1:]:
        sys.exit(run_matrix_self_test_cli())

    controller = OpenGloriousCoreWebController()

    def handler(*args, **kwargs):
        return AppRequestHandler(*args, directory=str(STATIC_DIR), controller=controller, **kwargs)

    server = ThreadingHTTPServer((HOST, 0), handler)
    host, port = server.server_address
    url = f"http://{host}:{port}"
    server_thread = threading.Thread(target=server.serve_forever, name="open-glorious-core-ui-server", daemon=True)

    print(f"Open Glorious Core desktop app serving UI at {url}")
    print(f"Edit UI files in: {STATIC_DIR}")
    server_thread.start()

    qt_app = QApplication.instance() or QApplication(sys.argv)
    if ICON_PATH.exists():
        qt_app.setWindowIcon(QIcon(str(ICON_PATH)))

    view = QWebEngineView()
    view.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
    if ICON_PATH.exists():
        view.setWindowIcon(QIcon(str(ICON_PATH)))
    view.setWindowTitle("Open Glorious Core")
    view.resize(1240, 900)
    view.setMinimumSize(960, 720)
    view.load(QUrl(url))
    view.show()

    try:
        qt_app.exec()
    except KeyboardInterrupt:
        print()
        print("Shutting down Open Glorious Core desktop UI...")
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
