"""R16-live 独立并发回执核验与关键安全不变量黑盒回归套件。

验证分层边界声明（严禁将隔离模拟充当真机 App 实收）：
- 并发回执与唯一归属测试（test_01–test_05）：直接运行生产 `synapse/receipt.py`、
  `synapse/adapters.py`、`synapse/bus.py`、CLI/MCP 入口与真实多进程 OS 锁，
  检验所有权威存储（AGY / Codex / ZCode / Claude）的物理唯一归属与零双签不变量。
- 安全不变量端到端测试（test_06）：属于 `isolated_mcp_simulation` 层——驱动真实生产
  `python3 -B -m synapse.cli mcp` 子进程与隔离可控 mock 桌面宿主脚本及真实权威存储，
  覆盖前台错会话零切零写、后台可恢复临时切回、用户转前台/改选第三会话/草稿立停、
  其他前台应用持续键鼠操作绝不误拦后台投递，以及 1007 字脱敏同构长文唯一 SHA-256 核验；
  它不能替代真实 macOS WindowServer / ChatGPT.app 跨进程受控验收。
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import random
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from synapse import adapters, bus, receipt as receipt_mod  # noqa: E402
from tests.test_e2e_regressions import _add_zcode_msg, _append_jsonl, _init_zcode_db, _run_cli, _run_mcp  # noqa: E402

# 与 R15fix step 7479 真机 1007 字长文结构严格同构的脱敏夹具（零用户原文、零本机路径）
ISOMORPHIC_1007_TEXT = (
    "合成脱敏基线回执：本轮并行回归已完成，核心产物已落盘，状态为 synthetic_ok，版本基线 main@0000000，构建号 build-1501，共 26 项通过。验证结束测试测。\n"
    "\n"
    "1. 脱敏产物路径：sandbox/r15fix/reports/summary_v1.md 与 sandbox/r15fix/logs/trace_01.json，用于核对前 128 字符边。\n"
    "验证项 A：单向长文多段空行回读收敛与原文哈希一致性，校验指标 pass_rate=100%，状态码 status=ok。测测测测\n"
    "验证项 B：相对路径 fixtures/demo_case/sub_04.json 与模块 synapse/adapters.py 核验无截断残留。验验\n"
    "基线快照：archive/baseline/commit_0000000.tar\n"
    "聚焦与剪贴板不变量：零焦点切换、零剪贴板读写、零草稿触碰，全程静默后台执行完成。完完完完完完完\n"
    "样例索引：cases/rich_text/boundary_128_check.txt000\n"
    "2. 富文本编辑器分段与回读滞后对照：在 ProseMirror/Lexical 同构窗口中验证 127/128/129 字符边界、空段落双换行、异步回显延迟与真实覆写拦截，路径 artifacts/richtext/suite_08.json，标识 id=rt_check_08_alpha_beta_gamma，核对 sha256_prefix=0123456789abcdef，确认 chunk_overwrite_detected 与正常多段换行严格区分，不误标待\n"
    "3. 前台禁切与后台可恢复临时切换对照：前台目标宿主严格进入 waiting_target 且零切会话；后台唯一可信且可恢复时临时切至目标会话投递并自动恢复原会话，每步前复核焦点/草稿/附件/第三会话，路径 artifacts/session/switch_09.json，key=sess_sw_09_verify_restore_ok。核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核核\n"
    "4. 取消超时与强杀防重发：校验 artifacts/crash/recover_10.json，确认重启只读复核且宿主实收严格为 1，绝不盲重发。证证证"
)
ISOMORPHIC_1007_SHA256 = "dfdaa1e872b34dcda18808afca44e52054cb2bf3be876761084b229ce4901f4a"
ISOMORPHIC_1007_LINE_LENGTHS = [94, 0, 97, 65, 76, 40, 47, 46, 236, 219, 77]
ISOMORPHIC_1007_PREFIX_128_LINE_LENGTHS = [94, 0, 32]


def _prosemirror_escape(text: str) -> str:
    return re.sub(r"([*_`\[\]~])", r"\\\1", text) + "\n"


class _MCPStdioClient:
    """驱动真实 `python3 -B -m synapse.cli mcp` 子进程的轻量 JSON-RPC 2.0 客户端。"""

    def __init__(self, env: dict[str, str], cwd: Path) -> None:
        self._next_id = 1
        self._lock = threading.Lock()
        self.proc = subprocess.Popen(
            [sys.executable, "-B", "-m", "synapse.cli", "mcp"],
            env=dict(env),
            cwd=str(cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.request(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "r16live-verifier", "version": "1.0"},
            },
        )
        self.notify("notifications/initialized", {})

    def request(self, method: str, params: Optional[dict[str, Any]] = None, timeout: float = 20.0) -> dict[str, Any]:
        with self._lock:
            req_id = self._next_id
            self._next_id += 1
            payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
            if params is not None:
                payload["params"] = params
            assert self.proc.stdin is not None and self.proc.stdout is not None
            self.proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            self.proc.stdin.flush()

            box: dict[str, Any] = {}

            def _read_line() -> None:
                try:
                    assert self.proc.stdout is not None
                    raw = self.proc.stdout.readline()
                    if not raw:
                        box["err"] = RuntimeError("mcp_eof")
                    else:
                        box["resp"] = json.loads(raw.decode("utf-8"))
                except Exception as exc:
                    box["err"] = exc

            th = threading.Thread(target=_read_line, daemon=True)
            th.start()
            th.join(timeout=timeout)
            if th.is_alive():
                raise TimeoutError(f"mcp_timeout:{method}")
            if "err" in box:
                raise box["err"]
            return box["resp"]

    def notify(self, method: str, params: Optional[dict[str, Any]] = None) -> None:
        with self._lock:
            payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                payload["params"] = params
            assert self.proc.stdin is not None
            self.proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            self.proc.stdin.flush()

    def call_tool(self, name: str, arguments: dict[str, Any], timeout: float = 20.0) -> tuple[bool, Any]:
        resp = self.request("tools/call", {"name": name, "arguments": arguments}, timeout=timeout)
        res = resp.get("result") or {}
        is_err = bool(res.get("isError", False))
        content = res.get("content") or []
        parsed: Any = None
        if content and isinstance(content[0], dict) and "text" in content[0]:
            try:
                parsed = json.loads(content[0]["text"])
            except json.JSONDecodeError:
                parsed = content[0]["text"]
        return is_err, parsed

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=3)
        except Exception:
            try:
                self.proc.kill()
                self.proc.wait(timeout=2)
            except Exception:
                pass
        for stream in (self.proc.stdout, self.proc.stderr):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass


MOCK_GUI_SCRIPT = textwrap.dedent(r'''
#!/usr/bin/env python3
"""Isolated controllable mock desktop host for R16-live safety invariant verification."""
from __future__ import annotations

import fcntl
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

STATE_FILE = Path(os.environ["R16L_STATE_FILE"])
LOCK_FILE = Path(os.environ["R16L_LOCK_FILE"])
AUDIT_FILE = Path(os.environ["R16L_AUDIT_FILE"])


def _arg(args: list[str], flag: str, default: str = "") -> str:
    if flag in args:
        i = args.index(flag)
        if i + 1 < len(args):
            return args[i + 1]
    return default


def _audit(entry: dict[str, Any]) -> None:
    entry["ts"] = round(time.time(), 3)
    with AUDIT_FILE.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        fh.flush()


def _prosemirror_escape(text: str) -> str:
    return re.sub(r"([*_`\[\]~])", r"\\\1", text) + "\n"


def _write_authoritative(sess_cfg: dict[str, Any], text: str) -> dict[str, Any]:
    agent = sess_cfg["agent"]
    if agent == "agy":
        tpath = Path(sess_cfg["transcriptPath"])
        max_step = 0
        if tpath.is_file():
            for ln in tpath.read_text(encoding="utf-8").splitlines():
                if ln.strip():
                    try:
                        s = json.loads(ln).get("step_index")
                        if isinstance(s, int) and s > max_step:
                            max_step = s
                    except Exception:
                        pass
        nxt = max_step + 1
        row = {
            "step_index": nxt,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
        }
        with tpath.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            fh.flush()
        return {"agent": "agy", "anchor": nxt}

    if agent == "codex":
        rpath = Path(sess_cfg["rolloutPath"])
        stored = _prosemirror_escape(text) if sess_cfg.get("escapeComposer", True) else text
        ev1 = {"type": "event_msg", "payload": {"type": "task_started", "turn_attribution": {"turn_trigger": "composer"}}}
        ev2 = {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": stored}]}}
        with rpath.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(ev1, ensure_ascii=False) + "\n")
            fh.write(json.dumps(ev2, ensure_ascii=False) + "\n")
            fh.flush()
        line_no = len([ln for ln in rpath.read_text(encoding="utf-8").splitlines() if ln.strip()])
        return {"agent": "codex", "anchor": line_no}

    raise ValueError(f"unsupported_agent:{agent}")


def main() -> int:
    args = sys.argv[1:]
    verb = args[0] if args else ""
    with LOCK_FILE.open("a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))

        if verb in ("focus", "click", "paste", "key") or "--allow-flash" in args:
            state["focusSwitches"] = int(state.get("focusSwitches", 0)) + 1
            STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            _audit({"verb": verb, "violation": "forbidden_focus_or_flash"})
            print(json.dumps({"ok": False, "action": verb, "detail": "forbidden_focus_or_flash"}))
            return 1

        if verb in ("notify", "dismiss-notify"):
            _audit({"verb": verb})
            print(json.dumps({"ok": True, "action": verb, "detail": "ok"}))
            return 0

        if verb != "bg-send":
            print(json.dumps({"ok": False, "action": verb, "detail": "unsupported"}))
            return 1

        app = _arg(args, "--app")
        text = _arg(args, "--text")
        req_session = _arg(args, "--session")
        req_window = _arg(args, "--window")
        min_idle = float(_arg(args, "--min-idle", "0") or "0")
        app_cfg = (state.get("apps") or {}).get(app)
        if not app_cfg or not app_cfg.get("running", True):
            print(json.dumps({"ok": False, "action": "bg-send", "app": app, "detail": "app_not_running"}))
            return 1

        frontmost = str(state.get("frontmostApp") or "")
        target_is_frontmost = (frontmost == app)
        hid_idle = float(state.get("hidIdleSeconds", 99.0))

        # 仅目标 App 在前台时检查键鼠空闲门槛；用户在其他应用持续键鼠操作绝不阻断后台投递
        if min_idle > 0 and target_is_frontmost and hid_idle < min_idle:
            _audit({"verb": "bg-send", "app": app, "frontmost": frontmost, "hidIdle": hid_idle, "outcome": "deferred_busy"})
            print(json.dumps({"ok": False, "action": "bg-send", "app": app, "detail": "deferred_busy"}))
            return 1

        expected = req_session or req_window
        active = str(app_cfg.get("activeSessionTitle") or "")
        sessions = app_cfg.get("sessions") or {}
        switched = False
        origin = active

        if expected and active != expected:
            if target_is_frontmost:
                _audit({"verb": "bg-send", "app": app, "active": active, "expected": expected, "outcome": "blocked_foreground"})
                print(json.dumps({
                    "ok": False,
                    "action": "bg-send",
                    "app": app,
                    "detail": "preflight_session_not_matched",
                    "sessionSwitched": False,
                    "originalSessionRestored": False,
                    "restoreVerified": False,
                    "originalSessionLabel": origin,
                    "switchDecision": "blocked_foreground",
                }))
                return 1
            if not app_cfg.get("originRestorable", True) or app_cfg.get("originDraftPresent", False):
                _audit({"verb": "bg-send", "app": app, "outcome": "blocked_origin_unrestorable"})
                print(json.dumps({
                    "ok": False,
                    "action": "bg-send",
                    "app": app,
                    "detail": "preflight_session_not_matched",
                    "sessionSwitched": False,
                    "originalSessionRestored": False,
                    "restoreVerified": False,
                    "switchDecision": "blocked_original_unidentifiable",
                }))
                return 1
            if expected not in sessions:
                print(json.dumps({"ok": False, "action": "bg-send", "app": app, "detail": "preflight_session_not_matched"}))
                return 1
            switched = True
            active = expected
            app_cfg["activeSessionTitle"] = active
            app_cfg.setdefault("switchLog", []).append(f"switch:{origin}->{active}")

        # 模拟写前/写后切回前的用户接手动作
        takeover = app_cfg.get("takeoverEvent")
        if takeover == "pre_write_foreground":
            state["frontmostApp"] = app
            STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            _audit({"verb": "bg-send", "app": app, "outcome": "takeover_pre_write_foreground"})
            print(json.dumps({
                "ok": False,
                "action": "bg-send",
                "app": app,
                "detail": "deferred_busy",
                "sessionSwitched": switched,
                "originalSessionRestored": False,
                "restoreVerified": False,
                "originalSessionLabel": origin if switched else None,
                "switchDecision": "aborted_target_frontmost",
                "restoreDetail": "restore_aborted_target_frontmost",
            }))
            return 1

        if takeover == "pre_write_third_session_c":
            app_cfg["activeSessionTitle"] = "ThirdSessionC"
            app_cfg.setdefault("switchLog", []).append("user:->ThirdSessionC")
            STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            _audit({"verb": "bg-send", "app": app, "outcome": "takeover_third_session_c"})
            print(json.dumps({
                "ok": False,
                "action": "bg-send",
                "app": app,
                "detail": "preflight_session_not_matched",
                "sessionSwitched": switched,
                "originalSessionRestored": False,
                "restoreVerified": False,
                "originalSessionLabel": origin if switched else None,
                "switchDecision": "aborted_third_session_selected",
                "restoreDetail": "restore_aborted_third_session_selected",
            }))
            return 1

        sess_cfg = sessions.get(active)
        if not sess_cfg:
            print(json.dumps({"ok": False, "action": "bg-send", "app": app, "detail": "no_composer_found"}))
            return 1

        wrote = _write_authoritative(sess_cfg, text)
        app_cfg.setdefault("writesBySession", {})[active] = int(app_cfg.get("writesBySession", {}).get(active, 0)) + 1

        restored = False
        restore_verified = False
        switch_decision = "not_needed"
        restore_detail = None
        if switched:
            if takeover == "pre_restore_foreground":
                state["frontmostApp"] = app
                switch_decision = "switched_restore_aborted:target_frontmost"
                restore_detail = "restore_aborted_target_frontmost"
            elif takeover == "pre_restore_third_session_c":
                app_cfg["activeSessionTitle"] = "ThirdSessionC"
                app_cfg.setdefault("switchLog", []).append("user:->ThirdSessionC")
                switch_decision = "switched_restore_aborted:third_session_selected"
                restore_detail = "restore_aborted_third_session_selected"
            elif takeover == "pre_restore_new_draft":
                app_cfg["draftInB"] = "user new draft"
                switch_decision = "switched_restore_aborted:draft_present"
                restore_detail = "restore_aborted_draft_or_attachment_present"
            else:
                app_cfg["activeSessionTitle"] = origin
                app_cfg.setdefault("switchLog", []).append(f"restore:{active}->{origin}")
                restored = True
                restore_verified = True
                switch_decision = "switched_and_restored_verified"
                restore_detail = "restored_verified"

        STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        _audit({
            "verb": "bg-send",
            "app": app,
            "frontmost": frontmost,
            "hidIdle": hid_idle,
            "deliveredTo": active,
            "activeAfter": app_cfg["activeSessionTitle"],
            "switched": switched,
            "restored": restored,
            "restoreDetail": restore_detail,
            "wrote": wrote,
        })
        print(json.dumps({
            "ok": True,
            "action": "bg-send",
            "app": app,
            "detail": "skylight_zero_raise_verified",
            "pid": 52525,
            "sessionSwitched": switched,
            "originalSessionRestored": restored,
            "restoreVerified": restore_verified,
            "originalSessionLabel": origin if switched else None,
            "switchDecision": switch_decision,
            "restoreDetail": restore_detail,
        }))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
''').lstrip()


class TestR16LiveConcurrentReceiptAndSafetyInvariants(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="synapse-r16live-")
        self.root = Path(self.tmp.name)
        self.synapse_home = self.root / "synapse-home"
        self.agy_brain = self.root / "agy-brain"
        self.zcode_db = self.root / "zcode.sqlite"
        self.codex_home = self.root / "codex-home"
        self.claude_projects = self.root / "claude-projects"
        self.notify_sink = self.root / "notify-sink.jsonl"
        for d in (self.agy_brain, self.codex_home, self.claude_projects):
            d.mkdir(parents=True, exist_ok=True)
        _init_zcode_db(self.zcode_db, "zc-r16l", "ZCode R16L")

        self.fake_gui = self.root / "mock-synapse-gui"
        self.fake_gui.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.fake_gui.chmod(0o755)

        self.base_env = {
            "HOME": str(self.root / "fake-home"),
            "SYNAPSE_HOME": str(self.synapse_home),
            "SYNAPSE_DISABLE_LAUNCHCTL": "1",
            "SYNAPSE_GUI_BIN": str(self.fake_gui),
            "SYNAPSE_NOTIFICATION_SINK": str(self.notify_sink),
            "SYNAPSE_RECEIPT_TIMEOUT": "0.18",
            "AGY_BRAIN_DIR": str(self.agy_brain),
            "ZCODE_DB_PATH": str(self.zcode_db),
            "CODEX_HOME": str(self.codex_home),
            "CLAUDE_PROJECTS_DIR": str(self.claude_projects),
        }
        self.env_patch = mock.patch.dict(os.environ, self.base_env, clear=False)
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.tmp.cleanup()

    def _create_agy_session(self, conv_id: str) -> Path:
        tpath = self.agy_brain / conv_id / ".system_generated/logs/transcript_full.jsonl"
        tpath.parent.mkdir(parents=True, exist_ok=True)
        _append_jsonl(
            tpath,
            {
                "step_index": 10,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "status": "DONE",
                "content": "<USER_REQUEST>\ninit\n</USER_REQUEST>",
            },
        )
        return tpath

    def _create_codex_session(self, thread_id: str, title: str = "CodexSess") -> Path:
        rpath = self.codex_home / "sessions" / f"rollout-{thread_id}.jsonl"
        rpath.parent.mkdir(parents=True, exist_ok=True)
        _append_jsonl(rpath, {"type": "session_meta", "payload": {"id": thread_id}})
        with sqlite3.connect(self.codex_home / "state_5.sqlite") as db:
            db.execute("CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, rollout_path TEXT)")
            db.execute("INSERT OR REPLACE INTO threads VALUES (?, ?)", (thread_id, str(rpath)))
            db.commit()
        with (self.codex_home / "session_index.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"id": thread_id, "thread_name": title}, ensure_ascii=False) + "\n")
        return rpath

    def _create_claude_session(self, sess_id: str) -> Path:
        jpath = self.claude_projects / "demo-proj" / f"{sess_id}.jsonl"
        jpath.parent.mkdir(parents=True, exist_ok=True)
        _append_jsonl(jpath, {"type": "user", "sessionId": sess_id, "message": {"role": "user", "content": "init"}})
        return jpath

    # ------------------------------------------------------------------
    # 1. 稳定复现 stage1-python-full.log test_r4_full_bg.py:398 失败机制 + 现行干净并发校验
    # ------------------------------------------------------------------
    def test_01_counterexample_outer_app_lock_vs_barrier_and_clean_concurrent_same_text(self) -> None:
        # Part A: 复现外层 _desktop_app_delivery_lock 撞死 Barrier(2) 的精确报错形态
        tpath_a = self._create_agy_session("agy-ce-lock")

        @contextlib.contextmanager
        def _simulated_outer_app_lock(app_name: str):
            lock_dir = self.synapse_home / "locks"
            lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            fh = (lock_dir / f"app-{app_name.lower()}.lock").open("a+", encoding="utf-8")
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                yield
            finally:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                finally:
                    fh.close()

        barrier_dead = threading.Barrier(2)

        def deadlocking_bg_send(cmd, **kw):
            with _simulated_outer_app_lock("Antigravity"):
                barrier_dead.wait(timeout=0.25)
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True, "detail": "skylight_zero_raise_verified"}), "")

        dead_out: list[dict[str, Any]] = []
        with mock.patch.object(adapters, "_run", side_effect=deadlocking_bg_send):
            t1 = threading.Thread(
                target=lambda: dead_out.append(
                    _run_cli(["send", "--to", "agy:agy-ce-lock", "--mode", "app", "--window", "R4", "--no-flash", "--text", "same-lock-ce"])["data"]
                )
            )
            t2 = threading.Thread(
                target=lambda: dead_out.append(
                    _run_mcp("synapse_send", {"to": "agy:agy-ce-lock", "mode": "app", "window": "R4", "noFlash": True, "text": "same-lock-ce"})["data"]
                )
            )
            t1.start(); t2.start(); t1.join(); t2.join()

        self.assertEqual(len(dead_out), 2)
        # 复现 stage1-python-full.log：line 397 (verified_cnt == 0) 巧合通过，line 398 因 BrokenBarrierError 被吞而失败
        self.assertEqual(sum(1 for r in dead_out if r.get("receiptVerified") is True), 0)
        self.assertFalse(all(r.get("receiptDetail") == "ambiguous_concurrent_or_serial_receipt" for r in dead_out))
        self.assertTrue(all("error" in r for r in dead_out))

        # Part B: 现行无外层 Python 锁路径下，10 轮带随机调度抖动的并发 CLI+MCP 同文发送稳定 10/10 精确命中歧义
        orig_reg = receipt_mod.register_inflight
        orig_find = receipt_mod.find_authoritative_matches
        orig_claim = receipt_mod.claim_unique_anchor
        for idx in range(10):
            cid = f"agy-ce-clean-{idx}"
            tpath = self._create_agy_session(cid)
            rng = random.Random(2027 + idx)
            barrier = threading.Barrier(2)
            appended = {"done": False}
            alock = threading.Lock()

            def _j_reg(*a, **kw):
                time.sleep(rng.uniform(0, 0.004))
                return orig_reg(*a, **kw)

            def _j_find(*a, **kw):
                time.sleep(rng.uniform(0, 0.004))
                return orig_find(*a, **kw)

            def _j_claim(*a, **kw):
                time.sleep(rng.uniform(0, 0.004))
                return orig_claim(*a, **kw)

            def _bg(cmd, **kw):
                barrier.wait(timeout=5)
                time.sleep(rng.uniform(0, 0.003))
                with alock:
                    if not appended["done"]:
                        appended["done"] = True
                        _append_jsonl(
                            tpath,
                            {
                                "step_index": 15,
                                "type": "USER_INPUT",
                                "source": "USER_EXPLICIT",
                                "status": "DONE",
                                "content": f"<USER_REQUEST>\nconcurrent clean {idx}\n</USER_REQUEST>",
                            },
                        )
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True, "detail": "skylight_zero_raise_verified"}), "")

            pair: list[dict[str, Any]] = []
            with mock.patch.object(adapters, "_run", side_effect=_bg), \
                 mock.patch.object(receipt_mod, "register_inflight", side_effect=_j_reg), \
                 mock.patch.object(receipt_mod, "find_authoritative_matches", side_effect=_j_find), \
                 mock.patch.object(receipt_mod, "claim_unique_anchor", side_effect=_j_claim):
                t1 = threading.Thread(
                    target=lambda: pair.append(
                        _run_cli(["send", "--to", f"agy:{cid}", "--mode", "app", "--window", "R4", "--no-flash", "--text", f"concurrent clean {idx}"])["data"]
                    )
                )
                t2 = threading.Thread(
                    target=lambda: pair.append(
                        _run_mcp("synapse_send", {"to": f"agy:{cid}", "mode": "app", "window": "R4", "noFlash": True, "text": f"concurrent clean {idx}"})["data"]
                    )
                )
                t1.start(); t2.start(); t1.join(); t2.join()
            self.assertEqual(len(pair), 2, pair)
            self.assertTrue(all("error" not in r for r in pair), pair)
            self.assertEqual(sum(1 for r in pair if r.get("receiptVerified") is True), 0, pair)
            self.assertTrue(all(r.get("receiptDetail") == "ambiguous_concurrent_or_serial_receipt" for r in pair), pair)

    # ------------------------------------------------------------------
    # 2. 稳定反例：同 claim_id 多尝试叠加注册与预检撤回绝不擦除先前未知态在途守卫
    # ------------------------------------------------------------------
    def test_02_counterexample_same_claim_multi_attempt_preserves_unknown_inflight_guard(self) -> None:
        tpath = self._create_agy_session("agy-multi-tok")
        base = receipt_mod.capture_session_baseline("agy", "agy-multi-tok", adapters)
        body = "same-claim-unknown-attempt-body"

        # 尝试 1 登记在途并落入未知态（未撤回）
        receipt_mod.register_inflight("task-dup-claim", "agy", "agy-multi-tok", body, base, attempt_token="tok-unknown-1")
        # 尝试 2 复用同 claim_id 登记在途
        receipt_mod.register_inflight("task-dup-claim", "agy", "agy-multi-tok", body, base, attempt_token="tok-preflight-2")

        # 1 条事件落地时，同 claim_id 存在 2 个活跃尝试 -> 必须保守判歧义（0 签发）
        _append_jsonl(
            tpath,
            {"step_index": 15, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": f"<USER_REQUEST>\n{body}\n</USER_REQUEST>"},
        )
        mid_ver = receipt_mod.verify_session_receipt("agy", "agy-multi-tok", base, body, adapters, claim_id="task-dup-claim", timeout=0.05)
        self.assertFalse(mid_ver["receiptVerified"])
        self.assertEqual(mid_ver["receiptDetail"], "ambiguous_concurrent_or_serial_receipt")

        # 错误 token 不可撤回
        self.assertFalse(receipt_mod.unregister_inflight("task-dup-claim", attempt_token="tok-wrong"))

        # 尝试 2 写前退避撤回：仅移除 tok-preflight-2，绝不抹掉 tok-unknown-1！
        self.assertTrue(receipt_mod.unregister_inflight("task-dup-claim", attempt_token="tok-preflight-2"))
        inflight_disk = json.loads((self.synapse_home / "receipt_inflight.json").read_text(encoding="utf-8"))
        self.assertIn("task-dup-claim", inflight_disk)
        self.assertEqual(inflight_disk["task-dup-claim"].get("attemptToken"), "tok-unknown-1")

        # 另一个独立同文请求绝不能窃取尝试 1 的延迟事件
        other_base = receipt_mod.capture_session_baseline("agy", "agy-multi-tok", adapters)
        other_base["baseline"]["step"] = 10
        receipt_mod.register_inflight("send-intruder", "agy", "agy-multi-tok", body, other_base, attempt_token="tok-intruder")
        intruder_ver = receipt_mod.verify_session_receipt("agy", "agy-multi-tok", other_base, body, adapters, claim_id="send-intruder", timeout=0.05)
        self.assertFalse(intruder_ver["receiptVerified"])
        self.assertEqual(intruder_ver["receiptDetail"], "ambiguous_concurrent_or_serial_receipt")

        # 撤回 send-intruder（模拟其写前退避）后，原 task-dup-claim 仅剩唯一 tok-unknown-1，只读核验可唯一认领
        self.assertTrue(receipt_mod.unregister_inflight("send-intruder", attempt_token="tok-intruder"))
        own_ver = receipt_mod.verify_session_receipt("agy", "agy-multi-tok", base, body, adapters, claim_id="task-dup-claim", timeout=0.05)
        self.assertTrue(own_ver["receiptVerified"])
        self.assertEqual(own_ver["receiptAnchor"], 15)

        # 对照：旧版无 token 在途记录叠加新版带 token 尝试并撤回 -> 仍保留旧无 token 未知态守卫
        tpath_leg = self._create_agy_session("agy-leg-tok")
        base_leg = receipt_mod.capture_session_baseline("agy", "agy-leg-tok", adapters)
        receipt_mod.register_inflight("legacy-claim", "agy", "agy-leg-tok", "leg-body", base_leg)
        receipt_mod.register_inflight("legacy-claim", "agy", "agy-leg-tok", "leg-body", base_leg, attempt_token="tok-new-preflight")
        self.assertTrue(receipt_mod.unregister_inflight("legacy-claim", attempt_token="tok-new-preflight"))
        _append_jsonl(
            tpath_leg,
            {"step_index": 12, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": "<USER_REQUEST>\nleg-body\n</USER_REQUEST>"},
        )
        steal_ver = receipt_mod.verify_session_receipt("agy", "agy-leg-tok", base_leg, "leg-body", adapters, claim_id="other-stealer", timeout=0.05)
        self.assertFalse(steal_ver["receiptVerified"])
        self.assertEqual(steal_ver["receiptDetail"], "ambiguous_concurrent_or_serial_receipt")

    # ------------------------------------------------------------------
    # 3. 确定性交错时序矩阵（4 权威适配器 × 场景 1/2a/2b/2c/2d/3/4）
    # ------------------------------------------------------------------
    def test_03_receipt_deterministic_interleaving_matrix_and_four_adapters(self) -> None:
        # 场景 1：4 个权威适配器（AGY / Codex / ZCode / Claude）双在途 + 1 事件 -> 0 签发 + 全歧义
        # 1a) AGY
        tp = self._create_agy_session("agy-m1")
        b1 = receipt_mod.capture_session_baseline("agy", "agy-m1", adapters)
        b2 = receipt_mod.capture_session_baseline("agy", "agy-m1", adapters)
        receipt_mod.register_inflight("m1-a", "agy", "agy-m1", "body-m1", b1, attempt_token="ta")
        receipt_mod.register_inflight("m1-b", "agy", "agy-m1", "body-m1", b2, attempt_token="tb")
        _append_jsonl(tp, {"step_index": 15, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": "<USER_REQUEST>\nbody-m1\n</USER_REQUEST>"})
        for cid, base in (("m1-a", b1), ("m1-b", b2)):
            r = receipt_mod.verify_session_receipt("agy", "agy-m1", base, "body-m1", adapters, claim_id=cid, timeout=0.05)
            self.assertFalse(r["receiptVerified"])
            self.assertEqual(r["receiptDetail"], "ambiguous_concurrent_or_serial_receipt")

        # 1b) ZCode
        bz1 = receipt_mod.capture_session_baseline("zcode", "zc-r16l", adapters)
        bz2 = receipt_mod.capture_session_baseline("zcode", "zc-r16l", adapters)
        receipt_mod.register_inflight("zc-a", "zcode", "zc-r16l", "zc-same", bz1, attempt_token="tza")
        receipt_mod.register_inflight("zc-b", "zcode", "zc-r16l", "zc-same", bz2, attempt_token="tzb")
        _add_zcode_msg(self.zcode_db, "zc-r16l", 1, "user", "zc-same")
        for cid, base in (("zc-a", bz1), ("zc-b", bz2)):
            r = receipt_mod.verify_session_receipt("zcode", "zc-r16l", base, "zc-same", adapters, claim_id=cid, timeout=0.05)
            self.assertFalse(r["receiptVerified"])
            self.assertEqual(r["receiptDetail"], "ambiguous_concurrent_or_serial_receipt")

        # 1c) Claude
        clp = self._create_claude_session("cl-m1")
        bl1 = receipt_mod.capture_session_baseline("claude", "cl-m1", adapters)
        bl2 = receipt_mod.capture_session_baseline("claude", "cl-m1", adapters)
        receipt_mod.register_inflight("cl-a", "claude", "cl-m1", "cl-same", bl1, attempt_token="tla")
        receipt_mod.register_inflight("cl-b", "claude", "cl-m1", "cl-same", bl2, attempt_token="tlb")
        _append_jsonl(clp, {"type": "user", "sessionId": "cl-m1", "message": {"role": "user", "content": "cl-same"}})
        for cid, base in (("cl-a", bl1), ("cl-b", bl2)):
            r = receipt_mod.verify_session_receipt("claude", "cl-m1", base, "cl-same", adapters, claim_id=cid, timeout=0.05)
            self.assertFalse(r["receiptVerified"])
            self.assertEqual(r["receiptDetail"], "ambiguous_concurrent_or_serial_receipt")

        # 1d) Codex
        cx_id = "00000000-aaaa-7000-8000-000000000001"
        cxp = self._create_codex_session(cx_id)
        bc1 = receipt_mod.capture_session_baseline("codex", cx_id, adapters)
        bc2 = receipt_mod.capture_session_baseline("codex", cx_id, adapters)
        receipt_mod.register_inflight("cx-a", "codex", cx_id, "cx_same", bc1, attempt_token="tca")
        receipt_mod.register_inflight("cx-b", "codex", cx_id, "cx_same", bc2, attempt_token="tcb")
        _append_jsonl(cxp, {"type": "event_msg", "payload": {"type": "task_started", "turn_attribution": {"turn_trigger": "composer"}}})
        _append_jsonl(cxp, {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": _prosemirror_escape("cx_same")}]}})
        for cid, base in (("cx-a", bc1), ("cx-b", bc2)):
            r = receipt_mod.verify_session_receipt("codex", cx_id, base, "cx_same", adapters, claim_id=cid, timeout=0.05, composer_channel=True)
            self.assertFalse(r["receiptVerified"])
            self.assertEqual(r["receiptDetail"], "ambiguous_concurrent_or_serial_receipt")

        # 场景 2a：A 注册并写 1 条 -> B 在 A verify 前注册 -> 两者均歧义 0 签发
        tp2a = self._create_agy_session("agy-s2a")
        ba1 = receipt_mod.capture_session_baseline("agy", "agy-s2a", adapters)
        ba2 = receipt_mod.capture_session_baseline("agy", "agy-s2a", adapters)
        receipt_mod.register_inflight("s2a-A", "agy", "agy-s2a", "s2a-msg", ba1, attempt_token="ta")
        _append_jsonl(tp2a, {"step_index": 15, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": "<USER_REQUEST>\ns2a-msg\n</USER_REQUEST>"})
        receipt_mod.register_inflight("s2a-B", "agy", "agy-s2a", "s2a-msg", ba2, attempt_token="tb")
        ra = receipt_mod.verify_session_receipt("agy", "agy-s2a", ba1, "s2a-msg", adapters, claim_id="s2a-A", timeout=0.05)
        rb = receipt_mod.verify_session_receipt("agy", "agy-s2a", ba2, "s2a-msg", adapters, claim_id="s2a-B", timeout=0.05)
        self.assertFalse(ra["receiptVerified"])
        self.assertFalse(rb["receiptVerified"])
        self.assertEqual(ra["receiptDetail"], "ambiguous_concurrent_or_serial_receipt")
        self.assertEqual(rb["receiptDetail"], "ambiguous_concurrent_or_serial_receipt")

        # 场景 2b：A 注册、写并 verify 完成后，持有旧 baseline 的 B 才注册且未写入 -> 绝不双签
        tp2b = self._create_agy_session("agy-s2b")
        bb1 = receipt_mod.capture_session_baseline("agy", "agy-s2b", adapters)
        bb2 = receipt_mod.capture_session_baseline("agy", "agy-s2b", adapters)
        receipt_mod.register_inflight("s2b-A", "agy", "agy-s2b", "s2b-msg", bb1, attempt_token="ta")
        _append_jsonl(tp2b, {"step_index": 15, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": "<USER_REQUEST>\ns2b-msg\n</USER_REQUEST>"})
        ra2 = receipt_mod.verify_session_receipt("agy", "agy-s2b", bb1, "s2b-msg", adapters, claim_id="s2b-A", timeout=0.05)
        receipt_mod.register_inflight("s2b-B", "agy", "agy-s2b", "s2b-msg", bb2, attempt_token="tb")
        rb2 = receipt_mod.verify_session_receipt("agy", "agy-s2b", bb2, "s2b-msg", adapters, claim_id="s2b-B", timeout=0.05)
        self.assertTrue(ra2["receiptVerified"])
        self.assertEqual(ra2["receiptAnchor"], 15)
        self.assertFalse(rb2["receiptVerified"])
        self.assertEqual(rb2["receiptDetail"], "receipt_timeout_unconfirmed")

        # 场景 2c/2d：双注册 -> A 写 15 -> A 首验歧义 -> B 写前退避撤回 -> A 只读复核唯一收敛
        tp2d = self._create_agy_session("agy-s2d")
        bd1 = receipt_mod.capture_session_baseline("agy", "agy-s2d", adapters)
        bd2 = receipt_mod.capture_session_baseline("agy", "agy-s2d", adapters)
        receipt_mod.register_inflight("s2d-A", "agy", "agy-s2d", "s2d-msg", bd1, attempt_token="ta")
        receipt_mod.register_inflight("s2d-B", "agy", "agy-s2d", "s2d-msg", bd2, attempt_token="tb")
        _append_jsonl(tp2d, {"step_index": 15, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": "<USER_REQUEST>\ns2d-msg\n</USER_REQUEST>"})
        r_amb = receipt_mod.verify_session_receipt("agy", "agy-s2d", bd1, "s2d-msg", adapters, claim_id="s2d-A", timeout=0.05)
        self.assertFalse(r_amb["receiptVerified"])
        self.assertEqual(r_amb["receiptDetail"], "ambiguous_concurrent_or_serial_receipt")
        self.assertTrue(receipt_mod.unregister_inflight("s2d-B", attempt_token="tb"))
        r_ok = receipt_mod.verify_session_receipt("agy", "agy-s2d", bd1, "s2d-msg", adapters, claim_id="s2d-A", timeout=0.05)
        self.assertTrue(r_ok["receiptVerified"])
        self.assertEqual(r_ok["receiptAnchor"], 15)

        # 场景 3：A/B 并发写入两条相同正文但不同 step_index (15, 16) -> 绝不误互相认领或双签
        # 3a: 两者均在写入 15/16 后 verify -> duplicate_receipt_detected, 0 verified
        tp3a = self._create_agy_session("agy-s3a")
        b3a1 = receipt_mod.capture_session_baseline("agy", "agy-s3a", adapters)
        b3a2 = receipt_mod.capture_session_baseline("agy", "agy-s3a", adapters)
        receipt_mod.register_inflight("s3a-A", "agy", "agy-s3a", "same-2ev", b3a1, attempt_token="ta")
        receipt_mod.register_inflight("s3a-B", "agy", "agy-s3a", "same-2ev", b3a2, attempt_token="tb")
        _append_jsonl(tp3a, {"step_index": 15, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": "<USER_REQUEST>\nsame-2ev\n</USER_REQUEST>"})
        _append_jsonl(tp3a, {"step_index": 16, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": "<USER_REQUEST>\nsame-2ev\n</USER_REQUEST>"})
        r3a1 = receipt_mod.verify_session_receipt("agy", "agy-s3a", b3a1, "same-2ev", adapters, claim_id="s3a-A", timeout=0.05)
        r3a2 = receipt_mod.verify_session_receipt("agy", "agy-s3a", b3a2, "same-2ev", adapters, claim_id="s3a-B", timeout=0.05)
        self.assertFalse(r3a1["receiptVerified"])
        self.assertFalse(r3a2["receiptVerified"])
        self.assertEqual(r3a1["receiptDetail"], "duplicate_receipt_detected")
        self.assertEqual(r3a2["receiptDetail"], "duplicate_receipt_detected")

        # 3b: A 在 15 落地后、16 落地前 verify；B 在 16 落地后 verify -> 0 签发、零误认领
        tp3b = self._create_agy_session("agy-s3b")
        b3b1 = receipt_mod.capture_session_baseline("agy", "agy-s3b", adapters)
        b3b2 = receipt_mod.capture_session_baseline("agy", "agy-s3b", adapters)
        receipt_mod.register_inflight("s3b-A", "agy", "agy-s3b", "same-2ev-b", b3b1, attempt_token="ta")
        receipt_mod.register_inflight("s3b-B", "agy", "agy-s3b", "same-2ev-b", b3b2, attempt_token="tb")
        _append_jsonl(tp3b, {"step_index": 15, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": "<USER_REQUEST>\nsame-2ev-b\n</USER_REQUEST>"})
        r3b1 = receipt_mod.verify_session_receipt("agy", "agy-s3b", b3b1, "same-2ev-b", adapters, claim_id="s3b-A", timeout=0.05)
        _append_jsonl(tp3b, {"step_index": 16, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": "<USER_REQUEST>\nsame-2ev-b\n</USER_REQUEST>"})
        r3b2 = receipt_mod.verify_session_receipt("agy", "agy-s3b", b3b2, "same-2ev-b", adapters, claim_id="s3b-B", timeout=0.05)
        self.assertFalse(r3b1["receiptVerified"])
        self.assertFalse(r3b2["receiptVerified"])
        self.assertEqual(r3b1["receiptDetail"], "ambiguous_concurrent_or_serial_receipt")
        self.assertEqual(r3b2["receiptDetail"], "duplicate_receipt_detected")

        # 3c: 同会话并发不同正文 C 不受同文歧义阻塞，正常唯一签发
        bc_diff = receipt_mod.capture_session_baseline("agy", "agy-s3b", adapters)
        receipt_mod.register_inflight("s3b-C", "agy", "agy-s3b", "distinct-body-C", bc_diff, attempt_token="tc")
        _append_jsonl(tp3b, {"step_index": 17, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": "<USER_REQUEST>\ndistinct-body-C\n</USER_REQUEST>"})
        r3c = receipt_mod.verify_session_receipt("agy", "agy-s3b", bc_diff, "distinct-body-C", adapters, claim_id="s3b-C", timeout=0.05)
        self.assertTrue(r3c["receiptVerified"])
        self.assertEqual(r3c["receiptAnchor"], 17)

    # ------------------------------------------------------------------
    # 4. 真实 4 进程并发竞争 receipt 账本：零双签、全歧义、0o600 权限与零临时文件残留
    # ------------------------------------------------------------------
    def test_04_real_multiprocess_concurrent_receipt_atomicity_and_permissions(self) -> None:
        tpath = self._create_agy_session("agy-mp")
        wscript = self.root / "mp_receipt_worker.py"
        wscript.write_text(
            textwrap.dedent(
                """
                import json, os, sys, time
                from pathlib import Path
                sys.path.insert(0, os.environ["REPO_ROOT"])
                from synapse import adapters, receipt as receipt_mod

                claim_id, msg, gate_path, ready_path = sys.argv[1:5]
                base = receipt_mod.capture_session_baseline("agy", "agy-mp", adapters)
                receipt_mod.register_inflight(claim_id, "agy", "agy-mp", msg, base, attempt_token=f"tok-{claim_id}")
                Path(ready_path).write_text("1", encoding="utf-8")
                while not Path(gate_path).exists():
                    time.sleep(0.002)
                ver = receipt_mod.verify_session_receipt("agy", "agy-mp", base, msg, adapters, claim_id=claim_id, timeout=0.2)
                print(json.dumps({"claim": claim_id, "verified": ver["receiptVerified"], "detail": ver["receiptDetail"]}))
                """
            ).lstrip(),
            encoding="utf-8",
        )
        gate = self.root / "mp.go"
        env = {**os.environ, **self.base_env, "REPO_ROOT": str(ROOT)}
        procs: list[subprocess.Popen[str]] = []
        readies: list[Path] = []
        try:
            for idx in range(4):
                rf = self.root / f"mp.ready.{idx}"
                readies.append(rf)
                procs.append(
                    subprocess.Popen(
                        [sys.executable, "-B", str(wscript), f"mp-claim-{idx}", "mp-same-body", str(gate), str(rf)],
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                )
            dl = time.monotonic() + 30.0
            while not all(rf.exists() for rf in readies) and time.monotonic() < dl:
                if any(p.poll() is not None for p in procs):
                    break
                time.sleep(0.01)
            self.assertTrue(all(rf.exists() for rf in readies), f"workers not ready in time: {[rf.exists() for rf in readies]}")

            _append_jsonl(
                tpath,
                {"step_index": 20, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": "<USER_REQUEST>\nmp-same-body\n</USER_REQUEST>"},
            )
            gate.write_text("go", encoding="utf-8")

            outs = []
            for p in procs:
                so, se = p.communicate(timeout=15)
                self.assertEqual(p.returncode, 0, se)
                outs.append(json.loads(so.strip()))
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
                    try:
                        p.wait(timeout=3)
                    except Exception:
                        pass
                for stream in (p.stdout, p.stderr):
                    try:
                        if stream:
                            stream.close()
                    except Exception:
                        pass

        self.assertEqual(len(outs), 4)
        self.assertEqual(sum(1 for o in outs if o["verified"]), 0, outs)
        self.assertTrue(all(o["detail"] == "ambiguous_concurrent_or_serial_receipt" for o in outs), outs)

        # 核验账本与锁权限为 0o600、JSON 完整、无残留 .tmp.* 文件
        ipath = self.synapse_home / "receipt_inflight.json"
        lpath = self.synapse_home / ".receipt.lock"
        self.assertEqual(stat.S_IMODE(ipath.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(lpath.stat().st_mode), 0o600)
        self.assertEqual(len(json.loads(ipath.read_text(encoding="utf-8"))), 4)
        leftover_tmps = [p.name for p in self.synapse_home.iterdir() if ".tmp." in p.name]
        self.assertEqual(leftover_tmps, [])

    # ------------------------------------------------------------------
    # 5. 1007 字脱敏同构长文唯一 SHA-256 核验与正反对照（AGY + Codex CommonMark）
    # ------------------------------------------------------------------
    def test_05_sanitized_1007_long_text_unique_sha256_and_prosemirror_controls(self) -> None:
        # 5a) 结构不变量校验
        self.assertEqual(len(ISOMORPHIC_1007_TEXT), 1007)
        lines = ISOMORPHIC_1007_TEXT.split("\n")
        self.assertEqual(len(lines), 11)
        self.assertEqual([len(x) for x in lines], ISOMORPHIC_1007_LINE_LENGTHS)
        self.assertEqual([len(x) for x in ISOMORPHIC_1007_TEXT[:128].split("\n")], ISOMORPHIC_1007_PREFIX_128_LINE_LENGTHS)
        self.assertEqual(hashlib.sha256(ISOMORPHIC_1007_TEXT.encode("utf-8")).hexdigest(), ISOMORPHIC_1007_SHA256)

        # 5b) AGY 正常单次 1007 字唯一实收
        tp = self._create_agy_session("agy-1007")
        b_agy = receipt_mod.capture_session_baseline("agy", "agy-1007", adapters)
        receipt_mod.register_inflight("agy-1007-c1", "agy", "agy-1007", ISOMORPHIC_1007_TEXT, b_agy, attempt_token="t1")
        _append_jsonl(
            tp,
            {"step_index": 21, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": f"<USER_REQUEST>\n{ISOMORPHIC_1007_TEXT}\n</USER_REQUEST>"},
        )
        v_agy = receipt_mod.verify_session_receipt("agy", "agy-1007", b_agy, ISOMORPHIC_1007_TEXT, adapters, claim_id="agy-1007-c1", timeout=0.05)
        self.assertTrue(v_agy["receiptVerified"])
        self.assertEqual(v_agy["deliveryState"], "delivered_verified")
        self.assertEqual(v_agy["receiptMatchMode"], "exact_sha256")
        self.assertEqual(v_agy["expectedSha256"], ISOMORPHIC_1007_SHA256)

        # 5c) Codex Desktop ProseMirror CommonMark 转义 + 尾换行 -> 唯一实收
        cx_ok = "00000000-1007-7000-8000-000000000001"
        rpath_ok = self._create_codex_session(cx_ok, "Codex1007OK")
        b_cx = receipt_mod.capture_session_baseline("codex", cx_ok, adapters)
        receipt_mod.register_inflight("cx-1007-c1", "codex", cx_ok, ISOMORPHIC_1007_TEXT, b_cx, attempt_token="tc1")
        _append_jsonl(rpath_ok, {"type": "event_msg", "payload": {"type": "task_started", "turn_attribution": {"turn_trigger": "composer"}}})
        _append_jsonl(
            rpath_ok,
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": _prosemirror_escape(ISOMORPHIC_1007_TEXT)}]}},
        )
        v_cx = receipt_mod.verify_session_receipt(
            "codex", cx_ok, b_cx, ISOMORPHIC_1007_TEXT, adapters, claim_id="cx-1007-c1", timeout=0.05, composer_channel=True,
        )
        self.assertTrue(v_cx["receiptVerified"])
        self.assertEqual(v_cx["deliveryState"], "delivered_verified")
        self.assertEqual(v_cx["receiptMatchMode"], "composer_prosemirror_normalized")
        self.assertEqual(v_cx["expectedSha256"], ISOMORPHIC_1007_SHA256)

        # 5d) 反例：128 字残文、空行折叠 (\n\n -> \n)、非 composer turn_trigger 均绝不误签
        cx_neg = "00000000-9999-7000-8000-000000000001"
        rpath_neg = self._create_codex_session(cx_neg, "Codex1007Neg")
        b_neg = receipt_mod.capture_session_baseline("codex", cx_neg, adapters)
        # 写入 128 字残文
        _append_jsonl(rpath_neg, {"type": "event_msg", "payload": {"type": "task_started", "turn_attribution": {"turn_trigger": "composer"}}})
        _append_jsonl(
            rpath_neg,
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": _prosemirror_escape(ISOMORPHIC_1007_TEXT[:128])}]}},
        )
        # 写入空行折叠版 (\n\n -> \n)
        _append_jsonl(rpath_neg, {"type": "event_msg", "payload": {"type": "task_started", "turn_attribution": {"turn_trigger": "composer"}}})
        _append_jsonl(
            rpath_neg,
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": _prosemirror_escape(ISOMORPHIC_1007_TEXT.replace("\n\n", "\n"))}]}},
        )
        # 写入非 composer 触发的转义文本
        _append_jsonl(rpath_neg, {"type": "event_msg", "payload": {"type": "task_started", "turn_attribution": {"turn_trigger": "cli"}}})
        _append_jsonl(
            rpath_neg,
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": _prosemirror_escape(ISOMORPHIC_1007_TEXT)}]}},
        )
        v_neg = receipt_mod.verify_session_receipt(
            "codex", cx_neg, b_neg, ISOMORPHIC_1007_TEXT, adapters, claim_id="cx-1007-neg", timeout=0.05, composer_channel=True,
        )
        self.assertFalse(v_neg["receiptVerified"])
        self.assertEqual(v_neg["receiptDetail"], "receipt_timeout_unconfirmed")

    # ------------------------------------------------------------------
    # 6. 隔离 MCP 端到端核验：前台零切、后台切回恢复、用户接手立停、他应用键鼠不误拦、1007 字实收
    #    （层级：isolated_mcp_simulation — 严禁与真实 macOS ChatGPT.app 实收混为一谈）
    # ------------------------------------------------------------------
    def test_06_isolated_mcp_safety_invariants_fg_bg_takeover_other_app_busy_and_1007(self) -> None:
        state_file = self.root / "r16l_host_state.json"
        lock_file = self.root / "r16l_host.lock"
        audit_file = self.root / "r16l_host_audit.jsonl"
        mock_gui = self.root / "r16l_mock_gui.py"
        mock_gui.write_text(MOCK_GUI_SCRIPT, encoding="utf-8")
        mock_gui.chmod(0o700)

        agy_a_id = "aaaaaaaa-1111-4111-8111-111111111111"
        agy_b_id = "bbbbbbbb-2222-4222-8222-222222222222"
        cx_b_id = "00000000-3333-7000-8000-000000000001"
        tpath_a = self._create_agy_session(agy_a_id)
        tpath_b = self._create_agy_session(agy_b_id)
        rpath_cx = self._create_codex_session(cx_b_id, "CodexTargetB")

        agy_db = self.agy_brain.parent / "conversation_summaries.db"
        with sqlite3.connect(agy_db) as db:
            db.execute("CREATE TABLE IF NOT EXISTS conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT)")
            db.execute("INSERT OR REPLACE INTO conversation_summaries VALUES (?, ?)", (agy_a_id, "OrigA"))
            db.execute("INSERT OR REPLACE INTO conversation_summaries VALUES (?, ?)", (agy_b_id, "TargetB"))
            db.commit()

        self.synapse_home.mkdir(mode=0o700, parents=True, exist_ok=True)
        (self.synapse_home / "config.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "agentWakeModes": {"agy": "app", "codex": "app"},
                    "agentApps": {"agy": "Antigravity", "codex": "ChatGPT"},
                    "minIdleSeconds": 2.0,
                    "idleTimeoutSeconds": 5.0,
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        def write_state(obj: dict[str, Any]) -> None:
            state_file.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")

        def read_state() -> dict[str, Any]:
            return json.loads(state_file.read_text(encoding="utf-8"))

        base_state: dict[str, Any] = {
            "focusSwitches": 0,
            "frontmostApp": "Antigravity",
            "hidIdleSeconds": 10.0,
            "apps": {
                "Antigravity": {
                    "running": True,
                    "activeSessionTitle": "OrigA",
                    "originRestorable": True,
                    "originDraftPresent": False,
                    "takeoverEvent": None,
                    "writesBySession": {"OrigA": 0, "TargetB": 0},
                    "switchLog": [],
                    "sessions": {
                        "OrigA": {"agent": "agy", "transcriptPath": str(tpath_a)},
                        "TargetB": {"agent": "agy", "transcriptPath": str(tpath_b)},
                    },
                },
                "ChatGPT": {
                    "running": True,
                    "activeSessionTitle": "OrigChatA",
                    "originRestorable": True,
                    "originDraftPresent": False,
                    "takeoverEvent": None,
                    "writesBySession": {"OrigChatA": 0, "CodexTargetB": 0},
                    "switchLog": [],
                    "sessions": {
                        "OrigChatA": {"agent": "codex", "rolloutPath": str(self._create_codex_session("00000000-4444-7000-8000-000000000001", "OrigChatA"))},
                        "CodexTargetB": {"agent": "codex", "rolloutPath": str(rpath_cx), "escapeComposer": True},
                    },
                },
            },
        }
        write_state(base_state)

        mcp_env = {
            **os.environ,
            **self.base_env,
            "SYNAPSE_GUI_BIN": str(mock_gui),
            "R16L_STATE_FILE": str(state_file),
            "R16L_LOCK_FILE": str(lock_file),
            "R16L_AUDIT_FILE": str(audit_file),
        }
        client = _MCPStdioClient(mcp_env, ROOT)
        try:
            # 6.1 前台错会话：零切会话、零写入、进入 waiting_target
            is_err, r_fg = client.call_tool(
                "synapse_send",
                {
                    "from": f"codex:{cx_b_id}",
                    "to": f"agy:{agy_b_id}",
                    "text": "r16l-fg-wrong-session",
                    "mode": "app",
                    "app": "Antigravity",
                    "noFlash": True,
                    "waitTimeoutSeconds": 0,
                },
            )
            self.assertFalse(is_err, r_fg)
            self.assertFalse(r_fg["receiptVerified"])
            self.assertEqual(r_fg["receiptDetail"], "preflight_session_not_matched")
            st = read_state()
            self.assertEqual(st["apps"]["Antigravity"]["activeSessionTitle"], "OrigA")
            self.assertEqual(st["apps"]["Antigravity"]["writesBySession"]["OrigA"], 0)
            self.assertEqual(st["apps"]["Antigravity"]["writesBySession"]["TargetB"], 0)
            self.assertEqual(st["apps"]["Antigravity"]["switchLog"], [])

            # 6.2 其他前台应用持续键入/点击（hidIdleSeconds=0.0 < minIdleSeconds=2.0）绝不阻断后台目标投递，
            #     且后台唯一可信可恢复时临时切 B -> 投递 -> 自动恢复原会话 A 并核实恢复
            st["frontmostApp"] = "OtherForegroundEditor"
            st["hidIdleSeconds"] = 0.0
            write_state(st)
            is_err, r_bg = client.call_tool(
                "synapse_send",
                {
                    "from": f"codex:{cx_b_id}",
                    "to": f"agy:{agy_b_id}",
                    "text": "r16l-bg-other-app-active-ok",
                    "mode": "app",
                    "app": "Antigravity",
                    "minIdleSeconds": 2.0,
                    "noFlash": True,
                },
            )
            self.assertFalse(is_err, r_bg)
            self.assertTrue(r_bg["receiptVerified"], r_bg)
            self.assertEqual(r_bg["deliveryState"], "delivered_verified")
            self.assertTrue(r_bg.get("sessionSwitched"))
            self.assertTrue(r_bg.get("originalSessionRestored"))
            self.assertTrue(r_bg.get("restoreVerified"))
            self.assertEqual(r_bg.get("originalSessionLabel"), "OrigA")
            st = read_state()
            self.assertEqual(st["focusSwitches"], 0)
            self.assertEqual(st["apps"]["Antigravity"]["activeSessionTitle"], "OrigA")
            self.assertEqual(st["apps"]["Antigravity"]["writesBySession"]["TargetB"], 1)
            self.assertEqual(st["apps"]["Antigravity"]["writesBySession"]["OrigA"], 0)

            # 6.3 对照：目标 App 自身在前台且用户正在键入（hidIdleSeconds=0.0 < minIdleSeconds=2.0）-> deferred_busy 零写入
            st["frontmostApp"] = "Antigravity"
            st["hidIdleSeconds"] = 0.0
            st["apps"]["Antigravity"]["activeSessionTitle"] = "TargetB"
            write_state(st)
            is_err, r_fg_busy = client.call_tool(
                "synapse_send",
                {
                    "from": f"codex:{cx_b_id}",
                    "to": f"agy:{agy_b_id}",
                    "text": "r16l-target-fg-busy-defer",
                    "mode": "app",
                    "app": "Antigravity",
                    "minIdleSeconds": 2.0,
                    "noFlash": True,
                    "waitTimeoutSeconds": 0,
                },
            )
            self.assertFalse(is_err, r_fg_busy)
            self.assertFalse(r_fg_busy["receiptVerified"])
            self.assertEqual(r_fg_busy["receiptDetail"], "deferred_busy")
            self.assertEqual(read_state()["apps"]["Antigravity"]["writesBySession"]["TargetB"], 1)

            # 6.4 用户中途接手（写前改选第三会话 C / 转前台 -> 立即止步 0 写不抢回；写后切回前选 C/转前台/新草稿 -> 不抢回、如实上报）
            for ev_name, exp_active, exp_detail, exp_restore_detail in (
                ("pre_write_third_session_c", "ThirdSessionC", "preflight_session_not_matched", None),
                ("pre_write_foreground", "TargetB", "deferred_busy", "restore_aborted_target_frontmost"),
            ):
                st = read_state()
                st["frontmostApp"] = "OtherForegroundEditor"
                st["hidIdleSeconds"] = 0.0
                st["apps"]["Antigravity"]["activeSessionTitle"] = "OrigA"
                st["apps"]["Antigravity"]["takeoverEvent"] = ev_name
                writes_before = st["apps"]["Antigravity"]["writesBySession"]["TargetB"]
                write_state(st)
                is_err, r_tk = client.call_tool(
                    "synapse_send",
                    {
                        "from": f"codex:{cx_b_id}",
                        "to": f"agy:{agy_b_id}",
                        "text": f"r16l-{ev_name}",
                        "mode": "app",
                        "app": "Antigravity",
                        "noFlash": True,
                        "waitTimeoutSeconds": 0,
                    },
                )
                self.assertFalse(is_err, r_tk)
                self.assertFalse(r_tk["receiptVerified"])
                self.assertEqual(r_tk["receiptDetail"], exp_detail)
                if exp_restore_detail is not None:
                    self.assertEqual(r_tk.get("restoreDetail"), exp_restore_detail)
                    self.assertFalse(r_tk.get("originalSessionRestored"))
                after = read_state()
                self.assertEqual(after["apps"]["Antigravity"]["writesBySession"]["TargetB"], writes_before)
                self.assertEqual(after["apps"]["Antigravity"]["activeSessionTitle"], exp_active)

            # 切回 A 前用户接手（选第三会话 C / 目标转前台 / B 出现新草稿）：不隐瞒已实收、绝不把用户会话抢回 A
            for pr_ev, pr_exp_active, pr_exp_detail in (
                ("pre_restore_third_session_c", "ThirdSessionC", "restore_aborted_third_session_selected"),
                ("pre_restore_foreground", "TargetB", "restore_aborted_target_frontmost"),
                ("pre_restore_new_draft", "TargetB", "restore_aborted_draft_or_attachment_present"),
            ):
                st = read_state()
                st["frontmostApp"] = "OtherForegroundEditor"
                st["hidIdleSeconds"] = 0.0
                st["apps"]["Antigravity"]["activeSessionTitle"] = "OrigA"
                st["apps"]["Antigravity"]["takeoverEvent"] = pr_ev
                write_state(st)
                is_err, r_pr = client.call_tool(
                    "synapse_send",
                    {
                        "from": f"codex:{cx_b_id}",
                        "to": f"agy:{agy_b_id}",
                        "text": f"r16l-{pr_ev}",
                        "mode": "app",
                        "app": "Antigravity",
                        "noFlash": True,
                    },
                )
                self.assertFalse(is_err, r_pr)
                self.assertTrue(r_pr["receiptVerified"], r_pr)
                self.assertFalse(r_pr.get("originalSessionRestored"))
                self.assertEqual(r_pr.get("restoreDetail"), pr_exp_detail)
                self.assertEqual(read_state()["apps"]["Antigravity"]["activeSessionTitle"], pr_exp_active)

            # 6.5 1007 字脱敏同构长文经真实生产 MCP synapse_send（AGY -> ChatGPT/Codex 后台可恢复切回 + ProseMirror 反转义 SHA-256 唯一实收）
            st = read_state()
            st["frontmostApp"] = "OtherForegroundEditor"
            st["hidIdleSeconds"] = 0.0
            st["apps"]["ChatGPT"]["activeSessionTitle"] = "OrigChatA"
            st["apps"]["ChatGPT"]["takeoverEvent"] = None
            write_state(st)
            is_err, r_1007 = client.call_tool(
                "synapse_send",
                {
                    "from": f"agy:{agy_b_id}",
                    "to": f"codex:{cx_b_id}",
                    "text": ISOMORPHIC_1007_TEXT,
                    "mode": "app",
                    "app": "ChatGPT",
                    "minIdleSeconds": 2.0,
                    "noFlash": True,
                },
            )
            self.assertFalse(is_err, r_1007)
            self.assertTrue(r_1007["receiptVerified"], r_1007)
            self.assertEqual(r_1007["deliveryState"], "delivered_verified")
            self.assertEqual(r_1007.get("receiptMatchMode"), "composer_prosemirror_normalized")
            self.assertEqual(r_1007.get("expectedSha256"), ISOMORPHIC_1007_SHA256)
            self.assertTrue(r_1007.get("sessionSwitched"))
            self.assertTrue(r_1007.get("originalSessionRestored"))
            self.assertTrue(r_1007.get("restoreVerified"))
            self.assertEqual(r_1007.get("originalSessionLabel"), "OrigChatA")
            st_final = read_state()
            self.assertEqual(st_final["focusSwitches"], 0)
            self.assertEqual(st_final["apps"]["ChatGPT"]["activeSessionTitle"], "OrigChatA")
            self.assertEqual(st_final["apps"]["ChatGPT"]["writesBySession"]["CodexTargetB"], 1)
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main()
