#!/bin/bash
# 构建零依赖原生 macOS 桌面操控引擎（dist/synapse-gui）与可授权包（dist/AgentSynapse.app）
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
DIST="$DIR/dist"
APP="$DIST/AgentSynapse.app"

mkdir -p "$DIST"
touch "$DIST/.metadata_never_index"

ARCH="$(uname -m)"
SOURCES=(
  "$DIR/native/Sources/Inspector.swift"
  "$DIR/native/Sources/SkyLightDriver.swift"
  "$DIR/native/Sources/AXTree.swift"
  "$DIR/native/Sources/DesktopActor.swift"
  "$DIR/native/Sources/GUIServer.swift"
  "$DIR/native/Sources/I18n.swift"
  "$DIR/native/Sources/SynapseStore.swift"
  "$DIR/native/Sources/SynapseCanvasView.swift"
  "$DIR/native/Sources/MenuBarApp.swift"
  "$DIR/native/Sources/main.swift"
)

swiftc -O -target "${ARCH}-apple-macos12.0" \
  -framework AppKit -framework ApplicationServices -framework CoreGraphics -framework Carbon -framework UserNotifications -lsqlite3 \
  -o "$DIST/synapse-gui" \
  "${SOURCES[@]}"

rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"

ICON_PNG="$DIST/icon-1024.png"
ICONSET="$DIST/AppIcon.iconset"
swift "$DIR/native/make_icon.swift" "$ICON_PNG"
rm -rf "$ICONSET"
mkdir -p "$ICONSET"
while read -r name pixels; do
  sips -z "$pixels" "$pixels" "$ICON_PNG" --out "$ICONSET/icon_${name}.png" >/dev/null
done <<'SPECS'
16x16 16
16x16@2x 32
32x32 32
32x32@2x 64
128x128 128
128x128@2x 256
256x256 256
256x256@2x 512
512x512 512
512x512@2x 1024
SPECS
iconutil -c icns "$ICONSET" -o "$APP/Contents/Resources/AppIcon.icns"
rm -rf "$ICONSET" "$ICON_PNG"

cp "$DIST/synapse-gui" "$APP/Contents/MacOS/synapse-gui"
cp "$DIR/native/Info.plist" "$APP/Contents/Info.plist"

# 免费开源签名策略：显式环境变量 > 本机钥匙串自签名代码证书（重编不掉权限） > ad-hoc 临时签名（-）
SIGN_ID="${SYNAPSE_SIGN_IDENTITY:-}"
if [ -z "$SIGN_ID" ]; then
  SIGN_ID="$(security find-identity -v -p codesigning 2>/dev/null | sed -n 's/^[[:space:]]*[0-9][0-9]*)[[:space:]]*[0-9A-Fa-f]*[[:space:]]*"\([^"]*\)".*/\1/p' | head -n 1 || true)"
fi
if [ -z "$SIGN_ID" ]; then
  SIGN_ID="-"
fi

codesign --force --sign "$SIGN_ID" "$APP" >/dev/null 2>&1 || true
codesign --force --sign "$SIGN_ID" "$DIST/synapse-gui" >/dev/null 2>&1 || true

chmod +x "$DIR/bin/synapse"

echo "已构建原生桌面引擎：$DIST/synapse-gui ($(du -h "$DIST/synapse-gui" | awk '{print $1}'))"
echo "已封装可授权应用包：$APP"
if [ "$SIGN_ID" = "-" ]; then
  echo "签名方式：ad-hoc 临时签名（重编译后需在 App 内点「清理旧授权记录」重授；建本机免费代码签名证书即可永久免重授）"
else
  echo "签名方式：固定代码签名证书「${SIGN_ID}」（后续重编译保留 macOS 系统授权）"
fi
