#!/usr/bin/env python3
"""Program a SECOND, freshly plugged GMMK Pro WB (320f:5092) without touching the first.

Uses the proven Open-Glorious-Core feature-report protocol (cmd 0x01 bind ->
0x03 matrix -> 0x04 macro type table -> 0x05 macro data -> 0x01 re-assert).
The target hidraw node is resolved by USB physical_id (port path) difference
from a pre-plugin snapshot, and passed EXPLICITLY to StockGmmkProBackend —
never auto-detect, never the shared GUI store, never a blind multi-device write.

Usage:
  python3 remap/program_second_gmmk.py --snapshot   # BEFORE plugging in board 2
  python3 remap/program_second_gmmk.py --plan        # dry-run: print wire bytes
  python3 remap/program_second_gmmk.py --program     # AFTER plugging in board 2

Target configuration (profile/layer = the new board's active pair):
  * F12 (slot 12) -> Macro M1 (type 0x05, code 0), Toggle repeat (0x0000):
      tap Space every 120000 ms (2 minutes) on a loop.
      Events: space down +20ms, space up +30000ms x3, +29980ms,
      trailing 1 ms terminator (all delays <= 0x7FFF = 32767 ms).
  * Rightmost 4 keys below the volume knob (nav column, top to bottom):
      slot 34 -> Delete (0x4C, factory)
      slot 54 -> Insert (0x49, was PageUp 0x4B)
      slot 74 -> Home   (0x4A, was PageDown 0x4E)
      slot 94 -> End    (0x4D, factory)
  * All lighting OFF: effect 0 (LED Off), brightness 0, side lights off
    (properties cmd 0x07 + effect cmd 0x02 + profile-update cmd 0x01).
  * All other 116 matrix slots stay at factory default_keymap.bin /
    default_types.bin. No polling changes or other RGB effect reports are sent.
  * Config persists in the keyboard's own flash — no host software needed
    when the keyboard is moved to another computer.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from open_glorious_core import backend as be  # noqa: E402
from open_glorious_core.device import HidDevice, detect_gmmk_pro  # noqa: E402

HERE = Path(__file__).resolve().parent
SNAPSHOT_PATH = HERE / "second-board-snapshot.json"
ARTIFACT_DIR = HERE / "second-board-programmed"
STORE_FILE = Path.home() / ".local/share/open-glorious-core/store.json"
DESCRIPTOR_SIG = bytes.fromhex("06 01 ff 09 01 a1 01 85 07")

SPACE = 0x2C
NO_KEY = 0x00
F12_SLOT = 12
MACRO_ID = 0
NAV_MAP = {34: 0x4C, 54: 0x49, 74: 0x4A, 94: 0x4D}  # Del, Ins, Home, End


def two_minute_space_events() -> list[dict]:
    """Space tap at t=0, then next tap at t=120000 ms (loop cadence = 2 min).

    Event delay is the wait AFTER emitting that event. Hard firmware limit is
    15 bits (1..32767 ms / 0x7FFF) — bit 7 of byte 0 is the keydown flag, so
    delays >= 32768 ms corrupt the macro timer (research:
    remap/GITHUB-MACRO-RESEARCH.md, wheelguard/hw/gmmk.py + OpenMouse TS).
    Calibrated on WB5092: the LAST event's delay is ignored when Toggle mode
    wraps, so a 1 ms trailing terminator is appended. All events use keycode
    0x2C (44, valid 4..231); a redundant keyup is a harmless empty report.
    Honored cycle = 20 + 30000*3 + 29980 = 120000 ms.
    """
    events = [
        {"down": True, "code": SPACE, "delay": 20},
        {"down": False, "code": SPACE, "delay": 30000},
        {"down": False, "code": SPACE, "delay": 30000},
        {"down": False, "code": SPACE, "delay": 30000},
        {"down": False, "code": SPACE, "delay": 29980},
        {"down": False, "code": SPACE, "delay": 1},  # last delay ignored on loop
    ]
    assert all(1 <= e["delay"] <= 0x7FFF for e in events), "delay exceeds 15-bit 0x7FFF cap"
    assert all(4 <= e["code"] <= 231 for e in events), "code outside valid macro range"
    return events


def probe_space_events() -> list[dict]:
    """Fast 9 s probe cycle (same event shape, 3 s steps) for repeat-mode tests."""
    return [
        {"down": True, "code": SPACE, "delay": 20},
        {"down": False, "code": SPACE, "delay": 3000},
        {"down": False, "code": SPACE, "delay": 3000},
        {"down": False, "code": SPACE, "delay": 3000},
        {"down": False, "code": SPACE, "delay": 2980},
        {"down": False, "code": SPACE, "delay": 1},
    ]


def macro_slot_map(off_slot: int | None = None) -> dict[int, int]:
    """Slots bound to MacroID 0: F12 (ON), plus optional dedicated OFF key.

    G23: pressing the SAME Toggle key to stop leaves a firmware trigger latch,
    so the next F12 press does not restart playback until power-cycled. Binding
    the same 0xFFFF Toggle macro to a second key (e.g. slot 11 = F11) lets you
    STOP on the OFF key and START on F12 — no same-key latch.
    """
    slots = {F12_SLOT: MACRO_ID}
    if off_slot is not None:
        if not 0 <= off_slot < 120 or off_slot == F12_SLOT or off_slot in NAV_MAP:
            raise SystemExit(f"ABORT: invalid --off-slot {off_slot} (use a free live key, e.g. 11=F11).")
        slots[off_slot] = MACRO_ID
    return slots


def build_target_matrix(off_slot: int | None = None) -> tuple[bytes, bytes]:
    codes = bytearray(be.StockGmmkProBackend.default_keymap_table())
    types = bytearray(be.StockGmmkProBackend._default_types())
    assert len(codes) == 120 and len(types) == 120
    for slot, code in NAV_MAP.items():
        assert types[slot] in (0x01, 0x02), f"slot {slot} has non-live type {types[slot]:#x}"
        codes[slot] = code
    # Macro cells: type 0x05 (Macro), code = MacroID.
    for slot in macro_slot_map(off_slot):
        assert types[slot] in (0x01, 0x02, 0x05), f"slot {slot} has non-live type {types[slot]:#x}"
        codes[slot] = MACRO_ID
        types[slot] = 0x05
    return bytes(codes), bytes(types)


def _uevent(hidraw_name: str) -> dict[str, str]:
    path = Path("/sys/class/hidraw") / hidraw_name / "device" / "uevent"
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k] = v
    return out


def _descriptor(hidraw_name: str) -> bytes:
    return (Path("/sys/class/hidraw") / hidraw_name / "device" / "report_descriptor").read_bytes()


def _is_vendor_config_node(hidraw_name: str) -> bool:
    try:
        uev = _uevent(hidraw_name)
        hid_id = uev.get("HID_ID", "")
        return (
            "0000320F" in hid_id
            and any(pid in hid_id for pid in ("00005044", "00005092"))
            and _descriptor(hidraw_name).startswith(DESCRIPTOR_SIG)
        )
    except OSError:
        return False


def _find_config_nodes(physical_ids: set[str] | None = None) -> list[str]:
    nodes: list[str] = []
    for dev in detect_gmmk_pro():
        if physical_ids is not None and dev.physical_id not in physical_ids:
            continue
        if _is_vendor_config_node(dev.hidraw):
            nodes.append(dev.hidraw)
    return sorted(nodes)


def _mirror(mirror_backend: be.StockGmmkProBackend) -> str | None:
    """Read-only GET config mirror fingerprint (sha256 of the 256-byte reply)."""
    try:
        reply = mirror_backend._get_config_mirror(1, 1)
        return hashlib.sha256(bytes(reply)).hexdigest()
    except (OSError, be.BackendError):
        return None


def _board_state() -> dict:
    devices = detect_gmmk_pro()
    by_phys: dict[str, dict] = {}
    for dev in devices:
        entry = by_phys.setdefault(
            dev.physical_id,
            {
                "name": dev.name,
                "vendor_id": dev.vendor_id,
                "product_id": dev.product_id,
                "hidraws": [],
                "config_nodes": [],
                "sysfs": str((Path("/sys/class/hidraw") / dev.hidraw / "device").resolve()),
            },
        )
        entry["hidraws"].append(dev.hidraw)
        if _is_vendor_config_node(dev.hidraw):
            entry["config_nodes"].append(dev.hidraw)
    for entry in by_phys.values():
        entry["hidraws"].sort()
        entry["config_nodes"].sort()
        mirrors = {}
        for node in entry["config_nodes"]:
            try:
                b = be.StockGmmkProBackend(hidraw=Path("/dev") / node)
                mirrors[node] = _mirror(b)
            except (OSError, be.BackendError):
                mirrors[node] = None
        entry["mirror_sha256"] = mirrors
    return by_phys


def _store_sha() -> str | None:
    return hashlib.sha256(STORE_FILE.read_bytes()).hexdigest() if STORE_FILE.exists() else None


def do_snapshot() -> None:
    boards = _board_state()
    snap = {
        "taken_utc": datetime.now(timezone.utc).isoformat(),
        "store_sha256": _store_sha(),
        "boards": boards,
    }
    SNAPSHOT_PATH.write_text(json.dumps(snap, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"SNAPSHOT saved: {SNAPSHOT_PATH}")
    print(json.dumps(snap, indent=2, sort_keys=True))


def _load_snapshot() -> dict:
    if not SNAPSHOT_PATH.exists():
        raise SystemExit(f"NO SNAPSHOT: run --snapshot before plugging in the second keyboard.")
    return json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))


def do_plan(repeat: int, lights_off: bool = True, off_slot: int | None = None) -> None:
    codes, types = build_target_matrix(off_slot)
    events = two_minute_space_events()
    slot_map = macro_slot_map(off_slot)
    planner = be.StockGmmkProBackend(hidraw=None)  # no device IO
    data_report = planner._build_macro_data_report(MACRO_ID, events)
    type_report = planner._build_macro_type_table_report(1, 1, {s: repeat for s in slot_map})
    matrix_report = planner._build_key_matrix_report(1, 1, codes, types)
    print("TARGET MATRIX DIFFS vs factory:")
    base_codes = be.StockGmmkProBackend.default_keymap_table()
    base_types = be.StockGmmkProBackend._default_types()
    for slot in range(120):
        if codes[slot] != base_codes[slot] or types[slot] != base_types[slot]:
            print(f"  slot {slot:3d}: code {base_codes[slot]:#04x}->{codes[slot]:#04x}  "
                  f"type {base_types[slot]:#04x}->{types[slot]:#04x}")
    print("\nMACRO M1 ('F12 Space 2min', repeat=%d):" % repeat)
    for i, e in enumerate(events):
        b0 = (e["delay"] >> 8) | (0x80 if e["down"] else 0)
        print(f"  event {i}: down={e['down']} code={e['code']:#04x} delay={e['delay']}ms "
              f"-> {b0:02x} {e['delay'] & 0xff:02x} {e['code']:02x}")
    print(f"  cycle = {sum(e['delay'] for e in events[:-1])} ms (2 minutes; last event delay ignored)")
    print(f"\nWIRE LENGTHS (256 for cmd 0x04/0x05 G19 rule): "
          f"matrix={len(matrix_report)}, type={len(type_report)}, data={len(data_report)}")
    for slot in slot_map:
        print(f"  cmd 0x04 slot-{slot} bytes:",
              type_report[8 + slot * 2 : 8 + slot * 2 + 2].hex())
    print("  cmd 0x05 payload:", bytes(data_report[8 : 8 + 9]).hex())
    if lights_off:
        props = bytearray(planner.REPORT_LENGTH)
        eff = bytearray(planner.REPORT_LENGTH)
        planner.state.effect = 0
        planner.state.brightness = 0
        planner.side_lights = False
        planner._prepare_properties_buffer(props)
        planner._prepare_effect_buffer(eff)
        print("  lighting OFF: properties[4]=%d [7]=%d [8]=%d  effect[2]=%d [9]=%d"
              % (props[4], props[7], props[8], eff[2], eff[9]))
    print("  NO DEVICE IO performed (--plan).")


def flash_wire_reports(
    backend: be.StockGmmkProBackend,
    cfg_path: Path,
    target_id: str,
    profile: int,
    layer: int,
    repeat: int,
    lights_off: bool,
    profiles: list[int] | None = None,
    events: list[dict] | None = None,
    off_slot: int | None = None,
) -> None:
    """Device-proven onboard-flash sequence (WB5092 2026-12-28).

    Sends 256-byte feature reports in CORE 2.1.23 / wheelguard order with
    150 ms frame spacing and two 550 ms commits. Everything lands in the
    keyboard's OWN flash: no host software, store.json, or app needed on
    any other PC. Direct single sends avoid the static GET mirror's strict
    read-back false-error. Macro playback emits on the composite interface
    (1.1), feature reports go to the vendor config interface (1.2).

    profiles: optional list of profile indices to receive the same config
    (G21: pass [1, 2, 3] so a profile switch on another PC can never lose
    the macro / nav map / lighting-off). Default: only ``profile``.
    Each profile block is byte-identical to the proven single-profile
    sequence; the final block re-asserts the active profile/layer.
    """
    codes, types = build_target_matrix(off_slot)
    events = events or two_minute_space_events()
    slot_map = macro_slot_map(off_slot)
    backend.macros = {MACRO_ID: {"name": "F12 Space 2min", "repeat": repeat, "events": events}}
    backend.macro_slots = slot_map
    profile_list = list(dict.fromkeys(profiles or [profile]))

    def send(name: str, rep: bytearray, wire_length: int = 256, pause: float = 0.15) -> None:
        backend._send_feature_report(rep, wire_length=wire_length)
        time.sleep(pause)

    polling = bytearray(256)
    polling[0], polling[1] = backend.REPORT_ID, be.CMD_SET_POLLING
    polling[8], polling[9], polling[10] = 0, 1, 0  # 1000 Hz, EP2Enable=1, LEDNoChange=0

    send("polling/EP2", polling)
    for idx, prof in enumerate(profile_list):
        send(
            f"macro type table p{prof}",
            backend._build_macro_type_table_report(prof, layer, {s: repeat for s in slot_map}),
        )
        if idx == 0:
            send("macro data", backend._build_macro_data_report(MACRO_ID, events))
        send(f"matrix p{prof}", backend._build_key_matrix_report(prof, layer, codes, types))
        altgr = bytearray(256)
        altgr[0], altgr[1] = backend.REPORT_ID, 0x09
        altgr[2], altgr[3] = prof, layer
        send(f"AltGr p{prof}", altgr)
        if lights_off:
            backend.profile, backend.layer = prof, layer
            backend.state.effect = 0
            backend.state.brightness = 0
            backend.side_lights = False
            props = bytearray(256)
            eff = bytearray(256)
            upd = bytearray(256)
            backend._prepare_properties_buffer(props)
            backend._prepare_effect_buffer(eff)
            backend._prepare_change_profile_buffer(upd)
            send(f"properties(LEDOFF) p{prof}", props)
            send(f"effect(LEDOFF) p{prof}", eff)
            for page in range(3):
                rp = bytearray(264)
                backend._prepare_per_key_layout_buffer(rp, page, layout=bytes(600))
                send(f"per-key erase page {page} p{prof}", rp)
            send(f"profile commit #1 p{prof}", upd, pause=0.55)
            send(f"profile commit #2 p{prof}", upd, pause=0.55)
        else:
            upd = backend._build_change_profile_report(prof, layer)
            send(f"profile commit #1 p{prof}", upd, pause=0.55)
            send(f"profile commit #2 p{prof}", upd, pause=0.55)
    backend.profile, backend.layer = profile, layer


def do_program(repeat: int, yes: bool = False, lights_off: bool = True,
               off_slot: int | None = None) -> None:
    snap = _load_snapshot()
    old = snap["boards"]
    now = _board_state()
    old_ids = set(old)
    new_ids = set(now) - old_ids

    for pid in old_ids:
        if pid not in now:
            raise SystemExit(f"ABORT: original board {pid} disappeared — cannot verify isolation.")
        if now[pid]["hidraws"] != old[pid]["hidraws"]:
            raise SystemExit(f"ABORT: original board {pid} hidraw nodes changed — re-snapshot first.")
        if now[pid]["mirror_sha256"] != old[pid]["mirror_sha256"]:
            raise SystemExit(f"ABORT: original board {pid} state changed since snapshot.")
    if _store_sha() != snap["store_sha256"]:
        raise SystemExit("ABORT: shared store.json changed since snapshot — re-snapshot first.")
    if len(new_ids) != 1:
        raise SystemExit(f"ABORT: expected exactly 1 new GMMK board, found {sorted(new_ids)}.")

    target_id = next(iter(new_ids))
    target = now[target_id]
    old_hidraws = {n for pid in old_ids for n in old[pid]["hidraws"]}
    if set(target["hidraws"]) & old_hidraws:
        raise SystemExit("ABORT: target hidraw overlaps original board — refusing.")
    cfg_nodes = target["config_nodes"]
    if len(cfg_nodes) != 1:
        raise SystemExit(f"ABORT: expected 1 vendor config hidraw on new board {target_id}, got {cfg_nodes}.")
    cfg_node = cfg_nodes[0]
    cfg_path = Path("/dev") / cfg_node

    print(f"TARGET isolated: physical_id={target_id}  config={cfg_path}")
    print(f"UNTOUCHED original board(s): {sorted(old_ids)} ({sorted(old_hidraws)})")

    backend = be.StockGmmkProBackend(hidraw=cfg_path)  # EXPLICIT path — no auto-detect
    # Determine the new board's active profile/layer (read-only GET mirror).
    probe = backend._get_config_mirror(1, 1)
    active = backend._parse_profile_layer_response(probe)
    profile, layer = active if active else (1, 1)
    print(f"Active profile/layer on new board: {profile}/{layer}"
          + (" (mirror blank; using 1/1)" if not active else ""))

    codes, types = build_target_matrix(off_slot)
    events = two_minute_space_events()
    slot_map = macro_slot_map(off_slot)
    macro_name = "F12 Space 2min"
    backend.macros = {MACRO_ID: {"name": macro_name, "repeat": repeat, "events": events}}
    backend.macro_slots = slot_map

    if not yes:
        print("\nDRY-RUN complete. Pass --yes to write these reports to", cfg_path)
        return

    flash_wire_reports(backend, cfg_path, target_id, profile, layer, repeat, lights_off,
                       off_slot=off_slot)

    # Verify original board(s) + shared store remained byte-identical.
    after = _board_state()
    for pid in old_ids:
        if after.get(pid, {}).get("mirror_sha256") != old[pid]["mirror_sha256"]:
            raise SystemExit(f"POST-WRITE FAILURE: original board {pid} changed!")
    if _store_sha() != snap["store_sha256"]:
        raise SystemExit("POST-WRITE FAILURE: shared store.json changed!")

    artifact = {
        "programmed_utc": datetime.now(timezone.utc).isoformat(),
        "target_physical_id": target_id,
        "target_config_hidraw": cfg_node,
        "profile": profile,
        "layer": layer,
        "macro": {"id": MACRO_ID, "name": macro_name, "repeat": repeat,
                  "repeat_label": {0: "No Repeat", 1: "Repeat While Holding", 2: "Toggle"}[repeat],
                  "events": events, "cycle_ms": sum(e["delay"] for e in events[:-1])},
        "macro_slots": {str(s): mid for s, mid in slot_map.items()},
        "off_slot": off_slot,
        "nav_map": {str(k): v for k, v in NAV_MAP.items()},
        "codes": list(codes),
        "types": list(types),
        "lights_off": lights_off,
        "untouched_boards": sorted(old_ids),
        "store_sha256": snap["store_sha256"],
    }
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    out = ARTIFACT_DIR / (
        f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-"
        + hashlib.sha256(cfg_node.encode()).hexdigest()[:8] + ".json"
    )
    out.write_text(json.dumps(artifact, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"\nPROGRAMMED {cfg_path} (profile {profile}/{layer}); artifact: {out}")
    print("ISOLATION VERIFIED: original board mirror(s) + store.json unchanged.")


def do_flash_resident(
    repeat: int, yes: bool = False, lights_off: bool = True, device_id: str | None = None,
    all_profiles: bool = False, probe_cycle: bool = False, off_slot: int | None = None,
) -> None:
    """Flash the 2-minute F12 Toggle Space macro onto the connected board's
    OWN flash — no snapshot, no host software/store needed afterwards.

    Requires exactly one connected GMMK board (or an explicit --device-id when
    several are attached) and resolves its config hidraw explicitly.
    """
    now = _board_state()
    if device_id:
        if device_id not in now:
            raise SystemExit(f"ABORT: board {device_id} not connected; found {sorted(now)}.")
        target_id = device_id
    else:
        if len(now) != 1:
            raise SystemExit(
                f"ABORT: expected exactly 1 GMMK board for resident flash, found {sorted(now)}; "
                "pass --device-id <physical_id> to target one explicitly."
            )
        target_id = next(iter(now))
    target = now[target_id]
    cfg_nodes = target["config_nodes"]
    if len(cfg_nodes) != 1:
        raise SystemExit(f"ABORT: expected 1 vendor config hidraw on {target_id}, got {cfg_nodes}.")
    cfg_node = cfg_nodes[0]
    cfg_path = Path("/dev") / cfg_node
    backend = be.StockGmmkProBackend(hidraw=cfg_path)
    probe = backend._get_config_mirror(1, 1)
    active = backend._parse_profile_layer_response(probe)
    profile, layer = active if active else (1, 1)
    profiles = [1, 2, 3] if all_profiles else [profile]
    slot_map = macro_slot_map(off_slot)
    print(f"RESIDENT TARGET: physical_id={target_id} config={cfg_path} profile/layer={profile}/{layer}")
    print(f"F12 = M1 Toggle Space every 120000 ms; off_slot={off_slot}; "
          f"nav={NAV_MAP}; lights_off={lights_off}; profiles={profiles}")
    if not yes:
        print("DRY-RUN complete. Pass --yes to write to onboard flash.")
        return

    # NOTE: local name `probe` below holds the config-mirror bytes — the flag
    # must NOT share that name (it silently truthy-switched to probe events).
    events = probe_space_events() if probe_cycle else two_minute_space_events()
    flash_wire_reports(
        backend, cfg_path, target_id, profile, layer, repeat, lights_off,
        profiles=profiles, events=events, off_slot=off_slot,
    )
    codes, types = build_target_matrix(off_slot)
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    out = ARTIFACT_DIR / (
        f"resident-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-"
        + hashlib.sha256(cfg_node.encode()).hexdigest()[:8] + ".json"
    )
    artifact = {
        "programmed_utc": datetime.now(timezone.utc).isoformat(),
        "mode": "resident-onboard-flash (no host software required)",
        "target_physical_id": target_id,
        "target_config_hidraw": cfg_node,
        "profile": profile,
        "layer": layer,
        "profiles_written": profiles,
        "macro": {"id": MACRO_ID, "name": "F12 Space 2min", "repeat": repeat,
                  "repeat_label": {0: "No Repeat", 1: "Repeat While Holding", 2: "Toggle"}[repeat],
                  "events": events, "cycle_ms": sum(e["delay"] for e in events[:-1]),
                  "wire_bytes": bytes(
                      byte
                      for e in events
                      for byte in (
                          (e["delay"] >> 8) | (0x80 if e["down"] else 0),
                          e["delay"] & 0xFF,
                          e["code"],
                      )
                  ).hex()},
        "macro_slots": {str(s): mid for s, mid in slot_map.items()},
        "off_slot": off_slot,
        "nav_map": {str(k): v for k, v in NAV_MAP.items()},
        "codes": list(codes),
        "types": list(types),
        "lights_off": lights_off,
        "store_sha256": _store_sha(),
    }
    out.write_text(json.dumps(artifact, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"RESIDENT FLASH COMPLETE -> {out}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--snapshot", action="store_true", help="capture pre-plugin baseline")
    p.add_argument("--plan", action="store_true", help="print target bytes, no device IO")
    p.add_argument("--program", action="store_true", help="program the single newly added board")
    p.add_argument("--flash-resident", action="store_true",
                   help="flash onboard macro onto the connected board (no host software needed)")
    p.add_argument("--device-id", help="physical_id to target with --flash-resident")
    p.add_argument("--all-profiles", action="store_true",
                   help="with --flash-resident: write the same config to profiles 1, 2 and 3")
    p.add_argument("--probe", action="store_true",
                   help="with --flash-resident: 9 s probe cycle instead of the 2-minute macro")
    p.add_argument("--off-slot", type=int, default=None,
                   help="bind the same Toggle macro to a second key used only to STOP "
                        "(e.g. 11=F11); avoids the same-key stop->start latch")
    p.add_argument("--repeat", type=int, choices=(0, 1, 2), default=2,
                   help="macro repeat mode: 0=No Repeat, 1=Repeat While Holding, 2=Toggle (default)")
    p.add_argument("--yes", action="store_true", help="actually send feature reports in --program")
    p.add_argument("--keep-lights", action="store_true",
                   help="do not turn all lighting off (default: LED Off, brightness 0, side lights off)")
    args = p.parse_args()
    lights_off = not args.keep_lights
    if args.snapshot:
        do_snapshot()
    elif args.plan:
        do_plan(args.repeat, lights_off, args.off_slot)
    elif args.program:
        do_program(args.repeat, args.yes, lights_off, args.off_slot)
    elif args.flash_resident:
        do_flash_resident(args.repeat, args.yes, lights_off, args.device_id,
                          args.all_profiles, args.probe, args.off_slot)
    else:
        p.print_help()


if __name__ == "__main__":
    main()
