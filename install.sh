#!/usr/bin/env bash
# One-line local-compile installer for Agent Decisions HUD (macOS 13+).
# Builds AgentDecisionsHUD.app natively on your Mac so there is zero Gatekeeper quarantine prompt.
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/YangJL2003/agent-decisions-hud/main/install.sh | bash
# or from a local clone:
#   ./install.sh
set -euo pipefail

REPO_SLUG="YangJL2003/agent-decisions-hud"
BRANCH="main"
APP_NAME="AgentDecisionsHUD.app"

bold() { printf "\033[1m%s\033[0m\n" "$*"; }
info() { printf "==> %s\n" "$*"; }
err()  { printf "\033[31mError:\033[0m %s\n" "$*" >&2; exit 1; }

if [[ "$(uname -s)" != "Darwin" ]]; then
  err "Agent Decisions HUD currently supports macOS (13.0+) only."
fi

if ! command -v swiftc >/dev/null 2>&1; then
  err "Xcode Command Line Tools (swiftc) not found. Install them first with:\n  xcode-select --install\nThen re-run this installer."
fi

if ! command -v python3 >/dev/null 2>&1; then
  err "python3 not found on PATH."
fi

# Determine source directory: local clone or fresh tarball download
TMP_DIR=""
cleanup() { [[ -n "$TMP_DIR" && -d "$TMP_DIR" ]] && rm -rf "$TMP_DIR"; }
trap cleanup EXIT

SCRIPT_DIR=""
if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi

if [[ -n "$SCRIPT_DIR" && -f "$SCRIPT_DIR/src/AgentDecisionsHUD.swift" ]]; then
  SRC_ROOT="$SCRIPT_DIR"
  info "Using local repository at $SRC_ROOT"
else
  TMP_DIR="$(mktemp -d -t agent-decisions-hud-XXXXXX)"
  info "Downloading $REPO_SLUG ($BRANCH)..."
  curl -fsSL "https://codeload.github.com/${REPO_SLUG}/tar.gz/refs/heads/${BRANCH}" | tar -xz -C "$TMP_DIR"
  SRC_ROOT="$TMP_DIR/agent-decisions-hud-${BRANCH}"
  [[ -f "$SRC_ROOT/src/AgentDecisionsHUD.swift" ]] || err "Failed to unpack repository sources."
fi

# Choose install destination (/Applications if writable, otherwise ~/Applications)
if [[ -n "${INSTALL_DIR:-}" ]]; then
  TARGET_DIR="$INSTALL_DIR"
elif [[ -w "/Applications" ]]; then
  TARGET_DIR="/Applications"
else
  TARGET_DIR="$HOME/Applications"
fi
mkdir -p "$TARGET_DIR"
TARGET_APP="$TARGET_DIR/$APP_NAME"

# Build app bundle in a clean temp staging directory first
STAGE_DIR="$(mktemp -d -t agent-decisions-stage-XXXXXX)"
STAGE_APP="$STAGE_DIR/$APP_NAME"
mkdir -p "$STAGE_APP/Contents/MacOS" "$STAGE_APP/Contents/Resources"

info "Compiling native macOS Floating HUD ($(uname -m))..."
(
  cd "$SRC_ROOT/src"
  swiftc -O AgentDecisionsHUD.swift -framework Cocoa -framework WebKit \
    -o "$STAGE_APP/Contents/MacOS/AgentDecisionsHUD"
)
chmod +x "$STAGE_APP/Contents/MacOS/AgentDecisionsHUD"

info "Bundling local dashboard backend & app icon..."
cp "$SRC_ROOT/src/server.py" "$STAGE_APP/Contents/Resources/server.py"
cp "$SRC_ROOT/src/collector.py" "$STAGE_APP/Contents/Resources/collector.py"
chmod +x "$STAGE_APP/Contents/Resources/server.py" "$STAGE_APP/Contents/Resources/collector.py"
if [[ -f "$SRC_ROOT/assets/AppIcon.icns" ]]; then
  cp "$SRC_ROOT/assets/AppIcon.icns" "$STAGE_APP/Contents/Resources/AppIcon.icns"
fi

cat > "$STAGE_APP/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleExecutable</key>
    <string>AgentDecisionsHUD</string>
    <key>CFBundleIdentifier</key>
    <string>io.agentdecisions.hud</string>
    <key>CFBundleName</key>
    <string>AgentDecisionsHUD</string>
    <key>CFBundleDisplayName</key>
    <string>Agent Decisions HUD</string>
    <key>CFBundleIconFile</key>
    <string>AppIcon</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleVersion</key>
    <string>1.2.2</string>
    <key>CFBundleShortVersionString</key>
    <string>1.2.2</string>
    <key>LSMinimumSystemVersion</key>
    <string>13.0</string>
    <key>LSUIElement</key>
    <true/>
    <key>NSHighResolutionCapable</key>
    <true/>
    <key>NSAppTransportSecurity</key>
    <dict>
        <key>NSAllowsLocalNetworking</key>
        <true/>
    </dict>
</dict>
</plist>
PLIST

xattr -cr "$STAGE_APP" 2>/dev/null || true
codesign --force --deep --sign - "$STAGE_APP" >/dev/null 2>&1 || true

# Stop any previously running instance cleanly before replacing
pkill -f "AgentDecisionsHUD.app/Contents/MacOS/AgentDecisionsHUD" 2>/dev/null || true
sleep 0.3

rm -rf "$TARGET_APP"
mv "$STAGE_APP" "$TARGET_APP"
rm -rf "$STAGE_DIR"

# Install persistent localhost LaunchAgent so http://127.0.0.1:8790 stays up across reboots & even when HUD is closed
if [[ "${NO_DAEMON:-0}" != "1" ]]; then
  PYTHON_BIN="$(command -v python3)"
  LA_DIR="$HOME/Library/LaunchAgents"
  DATA_DIR="$HOME/Library/Application Support/AgentDecisionsHUD"
  SERVER_PLIST="$LA_DIR/io.agentdecisions.hud.server.plist"
  mkdir -p "$LA_DIR" "$DATA_DIR"
  launchctl bootout "gui/$(id -u)" "$SERVER_PLIST" 2>/dev/null || true
  pkill -f "AgentDecisionsHUD.app/Contents/Resources/server.py" 2>/dev/null || true
  cat > "$SERVER_PLIST" <<DAEMON_PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>io.agentdecisions.hud.server</string>
    <key>ProgramArguments</key>
    <array>
        <string>${PYTHON_BIN}</string>
        <string>${TARGET_APP}/Contents/Resources/server.py</string>
    </array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>AGENT_HUD_PORT</key>
        <string>8790</string>
        <key>PYTHONUNBUFFERED</key>
        <string>1</string>
    </dict>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>ThrottleInterval</key>
    <integer>5</integer>
    <key>StandardOutPath</key>
    <string>${DATA_DIR}/server.log</string>
    <key>StandardErrorPath</key>
    <string>${DATA_DIR}/server.err.log</string>
</dict>
</plist>
DAEMON_PLIST
  info "Registering persistent background service (launchd: io.agentdecisions.hud.server)..."
  launchctl bootstrap "gui/$(id -u)" "$SERVER_PLIST" 2>/dev/null || launchctl load -w "$SERVER_PLIST" 2>/dev/null || true
fi

bold ""
bold "✓ Installed: $TARGET_APP"
echo "  • Dashboard URL : http://127.0.0.1:8790 (persistent launchd service: auto-starts on login & auto-restarts)"
echo "  • Menu Bar      : Look for '◆ <today> · <tokens>' at the top-right menu bar"
echo "  • Launch at Login: Toggle the Floating HUD auto-launch inside the menu bar dropdown"
echo "  • 100% Local    : Zero uploads, zero API keys; cache lives in ~/Library/Application Support/AgentDecisionsHUD/"
echo ""

if [[ "${NO_OPEN:-0}" != "1" ]]; then
  info "Launching AgentDecisionsHUD..."
  open "$TARGET_APP"
fi
