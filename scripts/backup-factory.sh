#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
BACKUP_DIR="$ROOT_DIR/backups"
mkdir -p "$BACKUP_DIR"

echo "==> Stopping glance-diy LaunchAgent (if running) to release USB port..."
launchctl bootout "gui/$(id -u)/com.glance-diy.hub" 2>/dev/null || true
sleep 1

PORT="${1:-$(ls /dev/cu.usbmodem* 2>/dev/null | head -n 1 || true)}"
if [[ -z "$PORT" ]]; then
  echo "ERROR: No /dev/cu.usbmodem* device found. Connect your ESP32-C3 display and pass port as arg 1." >&2
  exit 1
fi

OUT_BIN="${2:-$BACKUP_DIR/factory-4mb.bin}"
OUT_SHA="${OUT_BIN%.bin}.sha256"

echo "==> Reading 4MB flash image from $PORT to $OUT_BIN..."
uvx --from esptool esptool --port "$PORT" --baud 921600 read-flash 0x0 0x400000 "$OUT_BIN"

echo "==> Writing SHA-256 checksum to $OUT_SHA..."
(cd "$(dirname "$OUT_BIN")" && shasum -a 256 "$(basename "$OUT_BIN")" > "$(basename "$OUT_SHA")")

echo "==> Done! Keep $OUT_BIN private and local (gitignored; contains device NVS/config)."
