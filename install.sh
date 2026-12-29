#!/bin/bash
# 一键构建并安装 AgentSynapse.app 到 /Applications，并链接 ~/.local/bin/synapse
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DST="/Applications/AgentSynapse.app"
LINK_DIR="$HOME/.local/bin"

bash "$DIR/build.sh"

rm -rf "$APP_DST"
ditto "$DIR/dist/AgentSynapse.app" "$APP_DST"
rm -rf "$DIR/dist/AgentSynapse.app"

mkdir -p "$LINK_DIR"
ln -sf "$DIR/bin/synapse" "$LINK_DIR/synapse"
ln -sf "$APP_DST/Contents/MacOS/synapse-gui" "$LINK_DIR/synapse-gui"

echo "已安装：$APP_DST"
echo "已链接：$LINK_DIR/synapse"
echo "已链接：$LINK_DIR/synapse-gui"
if [ "${1:-}" = "--integrate" ]; then
  echo ""
  echo "正在自动接入本机已安装的 Agent 宿主（MCP + Skill）..."
  "$LINK_DIR/synapse" integrate apply
fi
echo ""
echo "推荐下一步（零手工桥接，一键让 Codex / Antigravity / Claude / ZCode 自动认识 Agent Synapse）："
echo "  synapse integrate apply"
echo "如需使用桌面 App 控窗模式，请授予辅助功能与屏幕录制权限："
echo "  synapse gui check-permissions --prompt"
