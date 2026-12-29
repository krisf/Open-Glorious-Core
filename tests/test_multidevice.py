"""G20 — multi-device isolation, 15-bit macro delay cap, vendor double commit.

Device-free: conftest blocks real IO, FakeHIDDevice captures the exact wire
reports. Two identical boards share name/VID/PID and differ ONLY by USB port
``physical_id`` and their config hidraw node.
"""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from open_glorious_core import app as app_module
from open_glorious_core import store
from open_glorious_core.backend import (
    BackendError,
    StockGmmkProBackend,
    build_macro_events_bytes,
    create_targeted_backend,
    split_long_macro_delays,
)
from open_glorious_core.device import HidDevice, enumerate_boards

ORIG = HidDevice("/dev/hidraw5", "USB HID GMMKPRO-WB", "320f", "5092", "5-1.2", "1.2")
ORIG_CFG = HidDevice("/dev/hidraw7", "USB HID GMMKPRO-WB", "320f", "5092", "5-1.2", "2")
NEW = HidDevice("/dev/hidraw9", "USB HID GMMKPRO-WB", "320f", "5092", "5-1.3.3", "1.2")
NEW_CFG = HidDevice("/dev/hidraw11", "USB HID GMMKPRO-WB", "320f", "5092", "5-1.3.3", "2")
CONFIG_NODES = {"hidraw7", "hidraw11"}


def _wire_fakes(monkeypatch: pytest.MonkeyPatch, nodes=None) -> None:
    monkeypatch.setattr(
        app_module,
        "_has_config_signature",
        lambda name: Path(name).name in (nodes if nodes is not None else CONFIG_NODES),
    )
    monkeypatch.setattr(
        app_module, "detect_gmmk_pro", lambda: [ORIG, ORIG_CFG, NEW, NEW_CFG]
    )
    # Legacy startup auto-detect is blocked by the device-free guard: supply a
    # fake-wired backend, exactly as the other controller test suites do.
    monkeypatch.setattr(
        app_module, "create_backend", lambda: StockGmmkProBackend(hidraw=None)
    )
    monkeypatch.setattr(app_module, "MACRO_FRAME_PAUSE", 0.0)
    monkeypatch.setattr(app_module, "MACRO_COMMIT_PAUSE", 0.0)


def _serve(ctrl):
    Handler = app_module.AppRequestHandler

    def handler(*args, **kwargs):
        return Handler(*args, directory=str(app_module.STATIC_DIR), controller=ctrl, **kwargs)

    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def _post_json(base: str, path: str, payload) -> tuple[int, dict]:
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        base + path, data=body,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(request) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def test_enumerate_boards_groups_by_usb_port(monkeypatch):
    monkeypatch.setattr(
        "open_glorious_core.device._has_config_signature",
        lambda name: Path(name).name in CONFIG_NODES,
    )
    boards = enumerate_boards([ORIG, ORIG_CFG, NEW, NEW_CFG])
    assert len(boards) == 2
    assert [b.device_id for b in boards] == ["5-1.2", "5-1.3.3"]
    assert boards[0].config_hidraw == "hidraw7"
    assert boards[1].config_hidraw == "hidraw11"
    assert tuple(Path(p).name for p in boards[0].hidraws) == ("hidraw5", "hidraw7")
    assert tuple(Path(p).name for p in boards[1].hidraws) == ("hidraw11", "hidraw9")


def test_create_targeted_backend_binds_explicit_node(fake_hid):
    backend = create_targeted_backend("/dev/hidraw11", "5-1.3.3")
    assert backend.hidraw == Path("/dev/hidraw11")
    assert backend.device_id == "5-1.3.3"
    assert backend.is_available()


def test_multi_device_writes_require_explicit_selection(fake_hid, monkeypatch):
    _wire_fakes(monkeypatch)
    ctrl = app_module.OpenGloriousCoreWebController()
    state = ctrl.get_state()
    assert state["ok"] is False
    assert state["selected_device"] is None
    assert len(state["devices"]) == 2
    assert "select" in state["message"].lower()
    assert ctrl._target_write_error() is not None
    assert ctrl.macro_save(
        {"id": 0, "name": "unsaved", "repeat": 2,
         "events": [{"down": True, "code": 0x2C, "delay": 20}]}
    )["ok"] is False
    assert store.load()["devices"] == {}


def test_select_device_isolates_stores_and_backend(fake_hid, monkeypatch):
    _wire_fakes(monkeypatch)
    ctrl = app_module.OpenGloriousCoreWebController()
    event = [{"down": True, "code": 0x2C, "delay": 20}]

    selected = ctrl.select_device({"device_id": "5-1.3.3"})
    assert selected["ok"] is True
    assert selected["selected_device"] == "5-1.3.3"
    assert ctrl.backend.device_id == "5-1.3.3"
    assert ctrl.backend.hidraw == Path("/dev/hidraw11")
    assert ctrl._device_serial() == "5-1.3.3"
    assert ctrl._target_write_error() is None

    assert ctrl.macro_save({"id": 0, "name": "new", "repeat": 2, "events": event})["ok"]
    assert ctrl.run_action("set_brightness", 0)["ok"]

    # Switch to original board: its store/settings are clean and separate.
    selected = ctrl.select_device({"device_id": "5-1.2"})
    assert selected["ok"] is True
    assert ctrl._device_serial() == "5-1.2"
    assert ctrl.backend.hidraw == Path("/dev/hidraw7")
    assert selected["macros"] == {}
    assert selected["state"]["brightness"] == 100
    assert ctrl.macro_save({"id": 1, "name": "orig", "repeat": 0, "events": event})["ok"]

    doc = store.load()
    assert set(doc["devices"]) == {"5-1.2", "5-1.3.3"}
    assert "0" in doc["devices"]["5-1.3.3"]["profiles"]["1"]["layers"]["1"]["settings"]["macros"]
    assert "1" in doc["devices"]["5-1.2"]["profiles"]["1"]["layers"]["1"]["settings"]["macros"]
    assert "0" not in doc["devices"]["5-1.2"]["profiles"]["1"]["layers"]["1"]["settings"]["macros"]
    assert doc["devices"]["5-1.2"]["profiles"]["1"]["layers"]["1"]["settings"].get("brightness", 100) == 100
    assert doc["devices"]["5-1.3.3"]["profiles"]["1"]["layers"]["1"]["settings"]["brightness"] == 0

    # Back to the new board: its own brightness + macro library are restored.
    back = ctrl.select_device({"device_id": "5-1.3.3"})
    assert back["state"]["brightness"] == 0
    assert "0" in back["macros"]
    assert "1" not in back["macros"]


def test_select_device_rejects_unknown_and_missing_config(monkeypatch, fake_hid):
    _wire_fakes(monkeypatch, nodes=set())  # no config interface on either board
    ctrl = app_module.OpenGloriousCoreWebController()
    assert ctrl.select_device({"device_id": "9-9.9"})["ok"] is False
    assert "not connected" in ctrl.select_device({"device_id": "9-9.9"})["message"]
    assert "no CORE feature-report" in ctrl.select_device({"device_id": "5-1.3.3"})["message"]


def test_target_consistent_guard_blocks_disconnect_and_renumber(fake_hid, monkeypatch):
    _wire_fakes(monkeypatch)
    ctrl = app_module.OpenGloriousCoreWebController()
    assert ctrl.select_device({"device_id": "5-1.3.3"})["ok"] is True

    # Board unplugged: only original remains.
    monkeypatch.setattr(app_module, "detect_gmmk_pro", lambda: [ORIG, ORIG_CFG])
    with pytest.raises(BackendError, match="no longer connected"):
        ctrl._backend_io(ctrl.backend.read_state)

    # Board replugged onto a different hidraw node while target still bound.
    moved = HidDevice("/dev/hidraw21", NEW.name, "320f", "5092", NEW.physical_id, "2")
    monkeypatch.setattr(app_module, "detect_gmmk_pro", lambda: [ORIG, ORIG_CFG, moved])
    monkeypatch.setattr(app_module, "_has_config_signature", lambda name: True)
    with pytest.raises(BackendError, match="USB renumber"):
        ctrl._backend_io(ctrl.backend.read_state)


def test_http_device_select_and_macro_split_routes(fake_hid, monkeypatch):
    _wire_fakes(monkeypatch)
    ctrl = app_module.OpenGloriousCoreWebController()
    server, base = _serve(ctrl)
    try:
        status, result = _post_json(base, "/api/device/select", {"device_id": "5-1.3.3"})
        assert status == 200 and result["selected_device"] == "5-1.3.3"
        status, result = _post_json(base, "/api/device/select", {"device_id": "nope"})
        assert status == 400 and result["ok"] is False

        # 2-minute Space loop authored as a single 120000 ms wait.
        steps = [
            {"down": True, "code": 0x2C, "delay": 20},
            {"down": False, "code": 0x2C, "delay": 120000},
        ]
        status, result = _post_json(base, "/api/macro/split", {"events": steps})
        assert status == 200 and result["ok"] is True
        expanded = result["events"]
        assert all(1 <= e["delay"] <= 32767 for e in expanded)
        assert sum(e["delay"] for e in expanded[:-1]) == 120020
        assert expanded[-1]["delay"] == 1  # trailing terminator (last delay ignored)
        assert all(e["code"] == 0x2C for e in expanded)
        build_macro_events_bytes(expanded)  # encoder accepts the expanded stream
        assert store.load()["devices"] == {}  # /api/macro/split wrote NOTHING
    finally:
        server.shutdown()
        server.server_close()


def test_split_long_macro_delays_2min_space_loop():
    expanded = split_long_macro_delays(
        [
            {"down": True, "code": 0x2C, "delay": 20},
            {"down": False, "code": 0x2C, "delay": 119980},
        ]
    )
    # Exact device-proven 120000 ms cycle (last event's 1 ms delay ignored).
    assert sum(e["delay"] for e in expanded[:-1]) == 120000
    assert expanded[-1] == {"down": False, "code": 0x2C, "delay": 1}
    assert all(1 <= e["delay"] <= 32767 for e in expanded)
    assert len(expanded) == 6
    assert build_macro_events_bytes(expanded) == bytes.fromhex(
        "80142c75302c75302c75302c751c2c00012c"
    )

    with pytest.raises(BackendError, match="cap is 82"):
        split_long_macro_delays([{"down": True, "code": 0x2C, "delay": 32767 * 10}] * 9)


def test_gui_macro_assign_write_passes_static_mirror_verification(fake_hid, monkeypatch):
    """G20 FIX: macro assignment to F12 must survive the static GET mirror.

    The WB mirror echoes physical F12 (0x45) at slot 12 while cmd 0x03 carries
    MacroID 0x00 + type 0x05. Strict compare against wire_bytes aborted the
    write before _macro_stage, so F12 never received the Toggle macro.
    """
    _wire_fakes(monkeypatch)
    ctrl = app_module.OpenGloriousCoreWebController()
    assert ctrl.select_device({"device_id": "5-1.2"})["ok"] is True

    macro = {"id": 0, "name": "M1", "repeat": 2, "events": [
        {"down": True, "code": 0x2C, "delay": 66},
        {"down": False, "code": 0x2C, "delay": 3760},
    ]}
    assert ctrl.macro_save(macro)["ok"] is True
    assert ctrl.macro_assign({"slot": 12, "id": 0})["ok"] is True

    raw = bytes(ctrl.backend.default_keymap_table())
    # Static boot-shadow GET mirror: profile/layer 1/1, physical F12 (0x45)
    # at slot 12 in the codes table at offset 0x80 — never updated by writes.
    mirror = bytearray(256)
    mirror[0], mirror[1], mirror[2], mirror[3] = 0x07, 0x07, 0x01, 0x01
    mirror[128:248] = raw
    monkeypatch.setattr(StockGmmkProBackend, "_get_config_mirror", lambda self, p, l: mirror)

    result = ctrl.run_action("apply-keymap", {"codes": list(raw)})
    assert result["ok"] is True, result["message"]
    cmds = [r[1] for r in fake_hid.capture if r[0] == 0x07]
    assert cmds == [0x01, 0x03, 0x04, 0x05, 0x01, 0x01]
    type_reports = [r for r in fake_hid.capture if r[0] == 0x07 and r[1] == 0x04]
    assert type_reports[0][8 + 12 * 2: 8 + 12 * 2 + 2] == bytes([0xFF, 0xFF])  # Toggle (device-proven 0xFFFF)
    matrix = [r for r in fake_hid.capture if r[0] == 0x07 and r[1] == 0x03][0]
    assert matrix[8 + 12] == 0x05  # macro type at slot 12
    assert matrix[128 + 12] == 0x00  # MacroID 0 at slot 12
