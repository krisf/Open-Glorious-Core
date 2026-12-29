from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path


GLORIOUS_VENDOR_ID = "320f"
GMMK_PRO_PRODUCT_ID = "5044"
SUPPORTED_PRODUCT_IDS = {"5044", "5092"}


@dataclass(slots=True)
class HidDevice:
    hidraw: str
    name: str
    vendor_id: str
    product_id: str
    physical_id: str
    interface_id: str


# FEATURE report ID 7 vendor-page descriptor signature — the exact gate used
# by StockGmmkProBackend._detect_stock_interface. Only the itf2 node of a
# GMMK Pro WB answers to CORE's cfg protocol; keyboard/composite nodes do not.
CONFIG_DESCRIPTOR_SIGNATURE = bytes.fromhex("06 01 ff 09 01 a1 01 85 07")


@dataclass(frozen=True, slots=True)
class GmmkBoard:
    """One physical keyboard, identified by its stable USB port path.

    ``physical_id`` (e.g. ``5-1.2`` vs ``5-1.3.3``) stays the same across
    hidraw renumbering and is the local store's device key. Two identical
    boards have the same name/VID/PID but different port paths — never pick
    a target by name or by ``devices[0]`` when more than one board exists.
    """

    device_id: str
    name: str
    vendor_id: str
    product_id: str
    hidraws: tuple[str, ...]
    config_hidraw: str | None
    interfaces: tuple[str, ...] = ()


def _has_config_signature(name: str) -> bool:
    descriptor = Path("/sys/class/hidraw") / Path(name).name / "device" / "report_descriptor"
    if not descriptor.exists():
        return False
    try:
        return descriptor.read_bytes().startswith(CONFIG_DESCRIPTOR_SIGNATURE)
    except OSError:
        return False


def enumerate_boards(devices: list[HidDevice] | None = None) -> list[GmmkBoard]:
    """Group ``detect_gmmk_pro()`` nodes into physical boards.

    Pure function when ``devices`` is supplied (device-free tests); with
    ``None`` it reads live sysfs only for descriptor classification.
    """
    nodes = detect_gmmk_pro() if devices is None else devices
    grouped: dict[str, list[HidDevice]] = {}
    for dev in nodes:
        grouped.setdefault(dev.physical_id, []).append(dev)

    boards: list[GmmkBoard] = []
    for device_id in sorted(grouped):
        entries = sorted(grouped[device_id], key=lambda d: d.hidraw)
        config = next(
            (
                Path(d.hidraw).name
                for d in entries
                if _has_config_signature(d.hidraw)
            ),
            None,
        )
        boards.append(
            GmmkBoard(
                device_id=device_id,
                name=entries[0].name,
                vendor_id=entries[0].vendor_id,
                product_id=entries[0].product_id,
                hidraws=tuple(d.hidraw for d in entries),
                config_hidraw=config,
                interfaces=tuple(sorted({d.interface_id for d in entries})),
            )
        )
    return boards


def board_for_config_hidraw(config_hidraw: str | Path) -> GmmkBoard | None:
    """Resolve the physical board owning a config hidraw path."""
    name = Path(config_hidraw).name
    for board in enumerate_boards():
        if board.config_hidraw == name:
            return board
    return None


def _parse_interface_identifiers(uevent_path: Path) -> tuple[str, str]:
    parts = uevent_path.resolve().parts
    physical_id = "unknown-device"
    interface_id = "unknown-interface"

    for part in parts:
        if re.fullmatch(r"\d+-\d+(?:\.\d+)*", part):
            physical_id = part
        elif re.fullmatch(r"\d+-\d+(?:\.\d+)*:\d+\.\d+", part):
            physical_id, interface_id = part.split(":", 1)

    return physical_id, interface_id


def detect_gmmk_pro() -> list[HidDevice]:
    devices: list[HidDevice] = []
    for uevent_path in sorted(Path("/sys/class/hidraw").glob("hidraw*/device/uevent")):
        data = {}
        for line in uevent_path.read_text(encoding="utf-8").splitlines():
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            data[key] = value

        hid_id = data.get("HID_ID", "")
        hid_name = data.get("HID_NAME", "")
        if not hid_id or "GMMK" not in hid_name.upper().replace("-", " "):
            continue

        parts = hid_id.split(":")
        if len(parts) != 3:
            continue

        _, vendor_id, product_id = parts
        vendor_id = vendor_id[-4:].lower()
        product_id = product_id[-4:].lower()
        if vendor_id != GLORIOUS_VENDOR_ID or product_id not in SUPPORTED_PRODUCT_IDS:
            continue

        physical_id, interface_id = _parse_interface_identifiers(uevent_path)
        devices.append(
            HidDevice(
                hidraw=uevent_path.parts[-3],
                name=hid_name,
                vendor_id=vendor_id,
                product_id=product_id,
                physical_id=physical_id,
                interface_id=interface_id,
            )
        )
    return devices
