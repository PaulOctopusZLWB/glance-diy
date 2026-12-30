#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
PLIST="$HOME/Library/LaunchAgents/com.glance-diy.hub.plist"
LOG_DIR="$HOME/Library/Logs/glance-diy"
BIN="$ROOT/host/.venv/bin/glance-hub"

if [[ ! -x "$BIN" ]]; then
  echo "==> Host virtualenv not found; running 'uv sync' in $ROOT/host..."
  (cd "$ROOT/host" && uv sync)
fi

mkdir -p "$LOG_DIR"

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.glance-diy.hub</string>
  <key>LimitLoadToSessionType</key>
  <string>Aqua</string>
  <key>ProgramArguments</key>
  <array>
    <string>$BIN</string>
    <string>run</string>
    <string>--fps</string>
    <string>4</string>
    <string>--brightness</string>
    <string>195</string>
    <string>--standby-brightness</string>
    <string>58</string>
  </array>
  <key>WorkingDirectory</key>
  <string>$ROOT/host</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>3</integer>
  <key>StandardOutPath</key>
  <string>$LOG_DIR/hub.out.log</string>
  <key>StandardErrorPath</key>
  <string>$LOG_DIR/hub.err.log</string>
</dict>
</plist>
EOF

launchctl bootout "gui/$(id -u)/com.glance-diy.hub" 2>/dev/null || true
sleep 1
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "Installed and started LaunchAgent: com.glance-diy.hub ($BIN)"
