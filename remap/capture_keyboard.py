#!/usr/bin/env python3
"""Capture raw 6KRO HID keyboard reports from a specific hidraw node.

Usage: python3 remap/capture_keyboard.py /dev/hidraw9 <seconds> <out.jsonl>
Logs timestamped hex + decoded HID usage codes (0x00 = no key).
"""
import json
import os
import select
import sys
import time
from datetime import datetime, timezone

node, seconds, out_path = sys.argv[1], float(sys.argv[2]), sys.argv[3]
fd = os.open(node, os.O_RDONLY | os.O_NONBLOCK)
end = time.monotonic() + seconds
count = 0
with open(out_path, "w", encoding="utf-8") as fh:
    while time.monotonic() < end:
        r, _, _ = select.select([fd], [], [], 0.1)
        if not r:
            continue
        try:
            data = os.read(fd, 64)
        except OSError:
            continue
        if not data:
            continue
        codes = [b for b in data[2:8] if b]
        rec = {
            "t": datetime.now(timezone.utc).isoformat(),
            "hex": data.hex(" "),
            "codes": [f"0x{b:02x}" for b in codes],
        }
        fh.write(json.dumps(rec) + "\n")
        fh.flush()
        count += 1
os.close(fd)
print(f"captured {count} reports from {node} -> {out_path}")
