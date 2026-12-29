#!/usr/bin/env bash
# Regression guard for desktop-launcher / Python toolchain drift.
# Run after any install or interpreter change: scripts/check-launcher.sh
set -euo pipefail

ROOT="${XDG_DATA_HOME:-$HOME/.local/share}/open-glorious-core"
VENV="$ROOT/venv"
VENV_PY="$VENV/bin/python"
CONSOLE="$VENV/bin/open-glorious-core"
DESKTOP="${XDG_DATA_HOME:-$HOME/.local/share}/applications/open-glorious-core.desktop"
REPO="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"

fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

[ -x "$VENV_PY" ] || fail "missing $VENV_PY"
REAL="$(readlink -f "$VENV_PY")"
case "$REAL" in
  /usr/bin/python3*) ;;
  *) fail "venv interpreter resolves to $REAL (expected the OS /usr/bin/python3, not a replaceable toolchain)" ;;
esac
grep -qx 'home = /usr/bin' "$VENV/pyvenv.cfg" || fail "pyvenv.cfg home is not /usr/bin"

[ -x "$CONSOLE" ] || fail "missing $CONSOLE"
SHEBANG="$(head -n 1 "$CONSOLE")"
[ "$SHEBANG" = "#!$VENV_PY" ] || fail "console script shebang '$SHEBANG' != '#!$VENV_PY'"

[ -f "$DESKTOP" ] || fail "missing $DESKTOP"
grep -qx "Exec=$CONSOLE" "$DESKTOP" || fail "desktop entry Exec is not $CONSOLE"

VER="$(sed -n 's/^version = "\(.*\)"/\1/p' "$REPO/pyproject.toml" | head -n 1)"
[ -n "$VER" ] || fail "cannot read version from $REPO/pyproject.toml"

"$VENV_PY" - "$VER" <<'PY'
import importlib.metadata as md
import sys
from PySide6.QtWebEngineWidgets import QWebEngineView  # noqa: F401
from open_glorious_core import backend as b

want = sys.argv[1]
got = md.version("open-glorious-core")
assert got == want, f"installed version {got} != repo version {want}"
assert b.MACRO_TYPE_BY_REPEAT == {0: 0x0001, 1: 0x0000, 2: 0xFFFF}, b.MACRO_TYPE_BY_REPEAT
assert b.MACRO_DELAY_MAX == 0x7FFF, b.MACRO_DELAY_MAX
print(f"LAUNCHER OK: {got}, interpreter {sys.executable}, Toggle=0xFFFF, delay_max=0x7FFF")
PY
