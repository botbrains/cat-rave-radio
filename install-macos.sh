#!/bin/bash
# Cat Rave Radio — install on a Mac that stays on your home network
# (e.g. your Mac Studio). Run from inside this folder:
#   ./install-macos.sh
# It installs ffmpeg + yt-dlp via Homebrew and registers a LaunchAgent
# so the station starts at login and restarts if it ever crashes.
set -euo pipefail
cd "$(dirname "$0")"
APP_DIR="$(pwd)"

echo "==> Cat Rave Radio install ($APP_DIR)"

if ! command -v brew >/dev/null 2>&1; then
  echo "Homebrew is required. Install it from https://brew.sh then re-run."
  exit 1
fi

echo "==> Installing ffmpeg and yt-dlp (skips anything already present)"
brew list ffmpeg >/dev/null 2>&1 || brew install ffmpeg
brew list yt-dlp >/dev/null 2>&1 || brew install yt-dlp

PYTHON="$(command -v python3)"
echo "==> Using $PYTHON ($($PYTHON --version))"

echo "==> Checking config"
"$PYTHON" catrave_sonos.py --check

echo "==> Fetching The Cat Rave catalogue and counting your filtered sets"
"$PYTHON" catrave_sonos.py --refresh-catalogue || \
  echo "    (catalogue fetch will retry automatically when the station runs)"

PLIST="$HOME/Library/LaunchAgents/com.catrave.sonos-radio.plist"
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
cat > "$PLIST" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.catrave.sonos-radio</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PYTHON</string>
    <string>$APP_DIR/catrave_sonos.py</string>
    <string>--config</string>
    <string>$APP_DIR/config.json</string>
  </array>
  <key>WorkingDirectory</key><string>$APP_DIR</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$HOME/Library/Logs/catrave-sonos.log</string>
  <key>StandardErrorPath</key><string>$HOME/Library/Logs/catrave-sonos.log</string>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string></dict>
</dict>
</plist>
PLISTEOF

echo "==> Starting the station (LaunchAgent: com.catrave.sonos-radio)"
launchctl bootout "gui/$(id -u)/com.catrave.sonos-radio" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
sleep 3

IP="$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || echo '<this-Mac-IP>')"
echo
echo "==> Station should now be live at:  http://$IP:8765/"
echo "    (macOS may ask to allow incoming connections for Python — click Allow.)"
echo "    Logs: ~/Library/Logs/catrave-sonos.log"
echo
"$PYTHON" catrave_sonos.py --sonos-values || true
cat <<'EOF'
Two things that make it truly 24/7:
  1. Stop this Mac sleeping: System Settings -> Energy -> turn ON
     "Prevent automatic sleeping when the display is off"
     (display sleep is fine).
  2. Reserve a fixed IP for this Mac in your router (DHCP reservation),
     so the Sonos endpoint URL never changes.

To stop/remove later:
  launchctl bootout gui/$(id -u)/com.catrave.sonos-radio
  rm ~/Library/LaunchAgents/com.catrave.sonos-radio.plist
EOF
