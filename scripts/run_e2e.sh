#!/bin/bash
# Agent Synapse 统一回归与 E2E 测试入口
# 默认运行隔离全量回归（零焦点打扰、不碰用户配置与真实会话）：
#   bash scripts/run_e2e.sh
# 可选附加模式（均可组合，默认全部关闭，绝不隐式操作用户桌面或真实发信）：
#   bash scripts/run_e2e.sh --live                                            # 本机只读真机探测（权限/运行态自省）
#   bash scripts/run_e2e.sh --electron-offline <Electron.app> [--report <p>]  # 独立隔离 Electron 离线真实收件与重挂回归
#   bash scripts/run_e2e.sh --real-host-verify <bundle.json> [--report <p>]   # 真实宿主生产投递证据只读验收
set -euo pipefail

DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$DIR"

LIVE=0
ELECTRON_APP=""
ELECTRON_REPORT=""
REAL_HOST_BUNDLE=""
REAL_HOST_REPORT=""
REAL_HOST_LIVE_STORE=0
SKIP_DEFAULT=0

while [ "$#" -gt 0 ]; do
  case "$1" in
    --live)
      LIVE=1
      shift
      ;;
    --electron-offline)
      ELECTRON_APP="${2:-}"
      SKIP_DEFAULT=1
      shift 2
      ;;
    --electron-report)
      ELECTRON_REPORT="${2:-}"
      shift 2
      ;;
    --real-host-verify)
      REAL_HOST_BUNDLE="${2:-}"
      SKIP_DEFAULT=1
      shift 2
      ;;
    --verify-live-store)
      REAL_HOST_LIVE_STORE=1
      shift
      ;;
    --report)
      if [ -n "$REAL_HOST_BUNDLE" ] && [ -z "$REAL_HOST_REPORT" ]; then
        REAL_HOST_REPORT="${2:-}"
      else
        ELECTRON_REPORT="${2:-}"
      fi
      shift 2
      ;;
    --with-default)
      SKIP_DEFAULT=0
      shift
      ;;
    *)
      echo "未知参数: $1" >&2
      exit 2
      ;;
  esac
done

# 隔离 HOME、LaunchAgents 与系统通知，杜绝测试触碰真实用户 ~/Library/LaunchAgents、~/.agent-synapse 或本机通知中心
ISO_HOME="$(mktemp -d "${TMPDIR:-/tmp}/synapse-e2e-home.XXXXXX")"
ISO_NOTIFY_SINK="$ISO_HOME/test-notifications.jsonl"
trap 'rm -rf "$ISO_HOME"' EXIT

if [ "$SKIP_DEFAULT" = "0" ]; then
  echo "=== [1/3] Python 全量单测与公开入口 E2E 套件（隔离 HOME 与通知 sink，零焦点打扰） ==="
  HOME="$ISO_HOME" SYNAPSE_HOME="$ISO_HOME/.agent-synapse" SYNAPSE_DISABLE_LAUNCHCTL=1 \
    SYNAPSE_NOTIFICATION_SINK="$ISO_NOTIFY_SINK" \
    python3 -B -W default -m unittest discover -s tests -v

  echo ""
  echo "=== [2/3] 原生 Swift 决策逻辑隔离回归（真实 AXTreeReader + 内存 AX/SkyLight 桩件） ==="
  python3 -B "$DIR/tests/run_native_decision_tests.py"

  echo ""
  echo "=== [3/3] Swift 原生引擎自测（selftest） ==="
  GUI_BIN="${SYNAPSE_GUI_BIN:-$DIR/dist/synapse-gui}"
  if [ -x "$GUI_BIN" ]; then
    HOME="$ISO_HOME" SYNAPSE_HOME="$ISO_HOME/.agent-synapse" \
      SYNAPSE_NOTIFICATION_SINK="$ISO_NOTIFY_SINK" "$GUI_BIN" --selftest
  else
    echo "ERROR: $GUI_BIN 不存在，请先运行 bash build.sh 构建原生二进制" >&2
    exit 1
  fi
fi

if [ -n "$ELECTRON_APP" ]; then
  echo ""
  echo "=== [ELECTRON-OFFLINE] 真实 Electron 离线隔离收件与重挂回归（零切窗、零 Dock、零真实发送） ==="
  if [ -n "$ELECTRON_REPORT" ]; then
    swift "$DIR/tests/electron_readback/run.swift" "$ELECTRON_APP" --report "$ELECTRON_REPORT"
  else
    swift "$DIR/tests/electron_readback/run.swift" "$ELECTRON_APP"
  fi
fi

if [ -n "$REAL_HOST_BUNDLE" ]; then
  echo ""
  echo "=== [REAL-HOST-VERIFY] 真实宿主生产投递只读证据验收（零桌面操作、零发信） ==="
  VERIFY_ARGS=(--bundle "$REAL_HOST_BUNDLE")
  if [ -n "$REAL_HOST_REPORT" ]; then
    VERIFY_ARGS+=(--report "$REAL_HOST_REPORT")
  fi
  if [ "$REAL_HOST_LIVE_STORE" = "1" ]; then
    VERIFY_ARGS+=(--verify-live-store)
  fi
  python3 -B "$DIR/scripts/verify_real_host.py" "${VERIFY_ARGS[@]}"
fi

if [ "$LIVE" = "1" ]; then
  echo ""
  echo "=== [LIVE] 本机只读真机探测（零切窗、零发消息） ==="
  synapse gui check-permissions
  synapse gui runtime-info
  synapse setup --doctor
fi
