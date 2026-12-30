#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
BACKUP_DIR="$ROOT_DIR/backups"

PORT="${1:-$(ls /dev/cu.usbmodem* 2>/dev/null | head -n 1 || true)}"
BACKUP="${2:-}"

if [[ -z "$BACKUP" ]]; then
  if [[ -f "$BACKUP_DIR/factory-4mb.bin" ]]; then
    BACKUP="$BACKUP_DIR/factory-4mb.bin"
  else
    BACKUP="$(ls "$BACKUP_DIR"/*factory*.bin 2>/dev/null | head -n 1 || true)"
  fi
fi

if [[ -z "$BACKUP" || ! -f "$BACKUP" ]]; then
  echo "ERROR: No 4MB factory backup found in $BACKUP_DIR." >&2
  echo "       Run scripts/backup-factory.sh before flashing custom firmware, or pass backup .bin as arg 2." >&2
  exit 1
fi

if [[ -z "$PORT" ]]; then
  echo "ERROR: No /dev/cu.usbmodem* device found. Connect your ESP32-C3 display and pass port as arg 1." >&2
  exit 1
fi

echo "==> Stopping glance-diy LaunchAgent to release USB port..."
launchctl bootout "gui/$(id -u)/com.glance-diy.hub" 2>/dev/null || true
sleep 1

SHAFILE="${BACKUP%.bin}.sha256"
if [[ -f "$SHAFILE" ]]; then
  echo "==> Verifying backup checksum ($SHAFILE)..."
  (cd "$(dirname "$BACKUP")" && shasum -a 256 -c "$(basename "$SHAFILE")")
fi

echo "==> Writing 4MB factory image ($BACKUP) back to $PORT..."
uvx --from esptool esptool --port "$PORT" --baud 921600 write-flash 0x0 "$BACKUP"

echo "==> Done! Factory firmware restored."
echo "    (To permanently remove the DIY LaunchAgent, run: rm -f ~/Library/LaunchAgents/com.glance-diy.hub.plist)"
