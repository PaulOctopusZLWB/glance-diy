#!/usr/bin/env bash
set -euo pipefail

PLIST="$HOME/Library/LaunchAgents/com.agent-speed.keepalive.plist"
LOG_DIR="$HOME/Library/Logs/agent-speed"
mkdir -p "$LOG_DIR"

# Stop any existing launchd instance or manually opened Agent Speed so only one instance runs
launchctl bootout "gui/$(id -u)/com.agent-speed.keepalive" 2>/dev/null || true
osascript -e 'tell application "Agent Speed" to quit' 2>/dev/null || true
sleep 1
pkill -x AgentSpeed 2>/dev/null || true
sleep 1

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.agent-speed.keepalive</string>
  <key>LimitLoadToSessionType</key>
  <string>Aqua</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Applications/Agent Speed.app/Contents/MacOS/AgentSpeed</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>3</integer>
  <key>StandardOutPath</key>
  <string>$LOG_DIR/agent-speed.out.log</string>
  <key>StandardErrorPath</key>
  <string>$LOG_DIR/agent-speed.err.log</string>
</dict>
</plist>
EOF

launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "Installed and started LaunchAgent: com.agent-speed.keepalive"
