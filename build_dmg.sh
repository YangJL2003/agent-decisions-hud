#!/usr/bin/env bash
# Optional helper to build a Universal (arm64 + x86_64) macOS .dmg locally.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
BUILD_DIR="$ROOT_DIR/build"
APP_DIR="$BUILD_DIR/AgentDecisionsHUD.app"
DMG_STAGE="$BUILD_DIR/dmg-stage"
OUT_DMG="$ROOT_DIR/AgentDecisionsHUD-macOS.dmg"

rm -rf "$BUILD_DIR" "$OUT_DMG"
mkdir -p "$APP_DIR/Contents/MacOS" "$APP_DIR/Contents/Resources" "$DMG_STAGE"

echo "==> Compiling Universal macOS binary (arm64 + x86_64)..."
(
  cd "$ROOT_DIR/src"
  swiftc -O -target arm64-apple-macosx13.0 AgentDecisionsHUD.swift -framework Cocoa -framework WebKit -o "$BUILD_DIR/bin_arm64"
  if swiftc -O -target x86_64-apple-macosx13.0 AgentDecisionsHUD.swift -framework Cocoa -framework WebKit -o "$BUILD_DIR/bin_x86_64" 2>/dev/null; then
    lipo -create "$BUILD_DIR/bin_arm64" "$BUILD_DIR/bin_x86_64" -output "$APP_DIR/Contents/MacOS/AgentDecisionsHUD"
  else
    cp "$BUILD_DIR/bin_arm64" "$APP_DIR/Contents/MacOS/AgentDecisionsHUD"
  fi
)
chmod +x "$APP_DIR/Contents/MacOS/AgentDecisionsHUD"

cp "$ROOT_DIR/src/server.py" "$APP_DIR/Contents/Resources/server.py"
cp "$ROOT_DIR/src/collector.py" "$APP_DIR/Contents/Resources/collector.py"
cp "$ROOT_DIR/assets/AppIcon.icns" "$APP_DIR/Contents/Resources/AppIcon.icns"
chmod +x "$APP_DIR/Contents/Resources/server.py" "$APP_DIR/Contents/Resources/collector.py"

cat > "$APP_DIR/Contents/Info.plist" <<'PLIST'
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
    <string>1.1.0</string>
    <key>CFBundleShortVersionString</key>
    <string>1.1.0</string>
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

codesign --force --deep --sign - "$APP_DIR"
cp -R "$APP_DIR" "$DMG_STAGE/AgentDecisionsHUD.app"
ln -s /Applications "$DMG_STAGE/Applications"

hdiutil create -volname "Agent Decisions HUD" \
  -srcfolder "$DMG_STAGE" \
  -ov -format UDZO -imagekey zlib-level=9 \
  "$OUT_DMG" >/dev/null

echo "==> Built: $OUT_DMG"
