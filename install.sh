#!/bin/bash
# 一键构建并安装 AgentSynapse.app 到 /Applications，并链接 ~/.local/bin/synapse
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DST="${SYNAPSE_APP_DST:-/Applications/AgentSynapse.app}"
LINK_DIR="${SYNAPSE_LINK_DIR:-$HOME/.local/bin}"

bash "$DIR/build.sh"

mkdir -p "$(dirname "$APP_DST")"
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
  echo "正在自动接入本机已安装的 Agent 宿主（仅 MCP，不写入或改动既有 Skill）..."
  "$LINK_DIR/synapse" integrate apply --mcp-only
fi
echo ""
echo "推荐下一步（零手工 MCP 桥接，一键让本机已安装的 Agent 宿主接入 Agent Synapse MCP；不写入或改动任何既有 Skill）："
echo "  synapse integrate apply"
echo "接入或升级后，请在已打开的宿主会话内重载 MCP 或重启宿主会话以生效。"
echo "如需使用桌面 App 控窗模式，请授予辅助功能与屏幕录制权限："
echo "  synapse gui check-permissions --prompt"
