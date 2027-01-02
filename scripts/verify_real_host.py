#!/usr/bin/env python3
"""真实宿主生产投递只读验收命令行入口（零写盘、零发信、零触碰用户桌面）。

用法：
  python3 scripts/verify_real_host.py --bundle <evidence-bundle.json> [--report <out.json>] [--verify-live-store]

退出码：
  0 = passed
  1 = failed
  2 = blocked
  3 = not_run
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from synapse.host_verifier import (
    VERDICT_BLOCKED,
    VERDICT_NOT_RUN,
    VERDICT_PASSED,
    verify_real_host_bundle,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="只读核验真实宿主生产投递证据包（不操作桌面、不发消息）")
    parser.add_argument("--bundle", required=True, help="真实宿主验收证据包 JSON 路径")
    parser.add_argument("--report", default=None, help="可选：写入结构化验收报告 JSON 路径")
    parser.add_argument("--verify-live-store", action="store_true", help="对本机目标会话权威存储执行实时只读复核")
    args = parser.parse_args(argv)

    bundle_path = Path(args.bundle).expanduser().resolve()
    if not bundle_path.is_file():
        out = {
            "ok": False,
            "readOnly": True,
            "verdict": "failed",
            "failures": [f"missing_bundle_file:{bundle_path}"],
            "warnings": [],
            "checks": {},
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 1

    try:
        bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    except Exception as exc:
        out = {
            "ok": False,
            "readOnly": True,
            "verdict": "failed",
            "failures": [f"invalid_bundle_json:{type(exc).__name__}"],
            "warnings": [],
            "checks": {},
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 1

    result = verify_real_host_bundle(bundle, verify_live_store=args.verify_live_store)
    rendered = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.report:
        rep_path = Path(args.report).expanduser().resolve()
        rep_path.parent.mkdir(parents=True, exist_ok=True)
        rep_path.write_text(rendered, encoding="utf-8")
    print(rendered, end="")

    verdict = result.get("verdict")
    if verdict == VERDICT_PASSED:
        return 0
    if verdict == VERDICT_BLOCKED:
        return 2
    if verdict == VERDICT_NOT_RUN:
        return 3
    return 1


if __name__ == "__main__":
    sys.exit(main())
