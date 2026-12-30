#!/usr/bin/env bash
set -euo pipefail

echo "==> Stopping Agent Decisions HUD..."
pkill -f "AgentDecisionsHUD.app/Contents/MacOS/AgentDecisionsHUD" 2>/dev/null || true
pkill -f "AgentDecisionsHUD.app/Contents/Resources/server.py" 2>/dev/null || true

for PLIST in \
  "$HOME/Library/LaunchAgents/io.agentdecisions.hud.server.plist" \
  "$HOME/Library/LaunchAgents/io.agentdecisions.hud.plist"; do
  if [[ -f "$PLIST" ]]; then
    launchctl bootout "gui/$(id -u)" "$PLIST" 2>/dev/null || true
    rm -f "$PLIST"
  fi
done

rm -rf "/Applications/AgentDecisionsHUD.app" "$HOME/Applications/AgentDecisionsHUD.app"

if [[ "${1:-}" == "--purge-data" ]]; then
  rm -rf "$HOME/Library/Application Support/AgentDecisionsHUD"
  echo "==> Removed app and local cache."
else
  echo "==> Removed app (kept local cache in ~/Library/Application Support/AgentDecisionsHUD; pass --purge-data to remove it too)."
fi
