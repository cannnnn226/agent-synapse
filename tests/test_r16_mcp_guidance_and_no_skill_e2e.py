#!/usr/bin/env python3
"""R16 专项回归：现有 17 个 MCP 工具引导精炼、完全无 Skill 生产 MCP 闭环防回退与新旧 MCP 重载边界。

边界声明（严格遵守事实）：
- 本测试通过脚本显式调用真实生产 `python3 -B -m synapse.cli mcp`（stdio JSON-RPC 2.0）的 `tools/list` 与 `tools/call`，
  证明在完全零 Skill 的干净隔离 HOME 下，协议闭环、描述约束、路由/残文/在途取消护栏与重载边界全部成立；
- 脚本化显式选工具**不宣称**已覆盖各家真实大模型面对自由自然语言提示词时的自发选工具概率分布。

全部用例严格隔离 HOME / SYNAPSE_HOME / SYNAPSE_GUI_BIN / SYNAPSE_DISABLE_LAUNCHCTL=1 / SYNAPSE_NOTIFICATION_SINK，
零触碰真实宿主、零修改真实配置/Skill、零切窗、零抢焦点。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Optional

from synapse import bus
from tests.test_r15_wrong_session_wait import _check_fixture_ready

REPO_ROOT = Path(__file__).resolve().parent.parent

EXPECTED_17_TOOLS = {
    "synapse_agents",
    "synapse_config",
    "synapse_run",
    "synapse_send",
    "synapse_reply",
    "synapse_conversations",
    "synapse_prepare",
    "synapse_confirm",
    "synapse_status",
    "synapse_result",
    "synapse_list",
    "synapse_cancel",
    "synapse_wake_retry",
    "synapse_bind_session",
    "synapse_unbind_session",
    "synapse_bound_sessions",
    "synapse_bound_recheck",
}


def _find_synapse_skills(home: Path) -> list[str]:
    found: list[str] = []
    if not home.is_dir():
        return found
    for path in home.rglob("SKILL.md"):
        if "agent-synapse" in path.parts or "agent-orchestrator" in path.parts:
            found.append(str(path.relative_to(home)))
    return sorted(found)


def _init_codex_state_db(codex_home: Path, threads: list[tuple[str, Path, str]]) -> None:
    db_path = codex_home / "state_5.sqlite"
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, rollout_path TEXT, title TEXT)")
        for tid, rpath, title in threads:
            db.execute("INSERT OR REPLACE INTO threads (id, rollout_path, title) VALUES (?, ?, ?)", (tid, str(rpath), title))
        db.commit()


def _append_agy_user(tfile: Path, step: int, text: str) -> None:
    with tfile.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": step,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "status": "DONE",
            "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
        }, ensure_ascii=False) + "\n")


def _append_agy_reply(tfile: Path, step: int, text: str) -> None:
    with tfile.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "step_index": step,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "content": text,
        }, ensure_ascii=False) + "\n")


class _ProductionMcpClient:
    """真实生产 `python3 -B -m synapse.cli mcp`（stdio JSON-RPC 2.0）客户端。"""

    def __init__(self, env: dict[str, str], *, cwd: Optional[Path] = None) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-B", "-m", "synapse.cli", "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=str(cwd) if cwd is not None else None,
        )
        self._lock = threading.Lock()
        self._req_id = 0
        self.init_resp = self.request("initialize", {"protocolVersion": "2025-03-26"})

    def request(self, method: str, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        with self._lock:
            self._req_id += 1
            msg = {"jsonrpc": "2.0", "id": self._req_id, "method": method, "params": params or {}}
            assert self.proc.stdin is not None and self.proc.stdout is not None
            self.proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
            self.proc.stdin.flush()
            line = self.proc.stdout.readline()
            if not line:
                stderr_text = self.proc.stderr.read().decode("utf-8", "replace") if self.proc.stderr else ""
                raise RuntimeError(f"mcp_eof:{stderr_text}")
            return json.loads(line.decode("utf-8"))

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        resp = self.request("tools/call", {"name": name, "arguments": arguments})
        res = resp["result"]
        return {"isError": bool(res.get("isError")), "data": json.loads(res["content"][0]["text"])}

    def close(self) -> tuple[int, str]:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        stderr_text = ""
        try:
            rc = self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()
            rc = self.proc.wait(timeout=2)
        try:
            if self.proc.stderr:
                stderr_text = self.proc.stderr.read().decode("utf-8", "replace")
        except Exception:
            pass
        for stream in (self.proc.stdout, self.proc.stderr):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass
        return rc, stderr_text


class _IsolatedNoSkillAppFixture:
    """完全无 Skill 的干净隔离 HOME + 可控桌面 App 通道夹具。"""

    def __init__(self, root: Path, *, backoff: str = "0.08,0.12,0.2,0.3") -> None:
        self.root = root
        self.home = root / "home"
        self.syn_home = self.home / ".agent-synapse"
        self.codex_home = self.home / ".codex"
        self.agy_brain = self.home / ".gemini" / "antigravity" / "brain"
        self.zcode_db = self.home / ".zcode" / "cli" / "db" / "db.sqlite"
        self.claude_dir = self.home / ".claude" / "projects" / "demo-proj"
        self.notify_sink = root / "notifications.jsonl"
        self.state_file = root / "host_state.json"
        self.events_file = root / "host_events.jsonl"
        self.gui_bin = root / "fake-synapse-gui"

        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.syn_home.mkdir(mode=0o700, parents=True, exist_ok=True)
        (self.codex_home / "sessions").mkdir(parents=True, exist_ok=True)
        self.zcode_db.parent.mkdir(parents=True, exist_ok=True)
        self.claude_dir.mkdir(parents=True, exist_ok=True)

        self.codex_caller = "019f0001-0000-7000-8000-000000000d53"
        self.codex_stranger = "ee000006-0000-4000-8000-000000000456"
        self.agy_target = "ee000002-0000-4000-8000-000000000336"

        # Codex caller & stranger sessions
        codex_threads: list[tuple[str, Path, str]] = []
        for cid, title in ((self.codex_caller, "CodexCallerWin"), (self.codex_stranger, "CodexStrangerWin")):
            rp = self.codex_home / "sessions" / f"rollout-{cid}.jsonl"
            rp.write_text(json.dumps({"type": "session_meta", "payload": {"id": cid}}) + "\n", encoding="utf-8")
            codex_threads.append((cid, rp, title))
        _init_codex_state_db(self.codex_home, codex_threads)
        self.codex_caller_rollout = self.codex_home / "sessions" / f"rollout-{self.codex_caller}.jsonl"

        # Antigravity target session transcript
        tdir = self.agy_brain / self.agy_target / ".system_generated" / "logs"
        tdir.mkdir(parents=True, exist_ok=True)
        self.agy_transcript = tdir / "transcript_full.jsonl"
        _append_agy_user(self.agy_transcript, 10, "init-r16-target")

        # User config: explicit App routes for agy and codex
        (self.syn_home / "config.json").write_text(json.dumps({
            "agentWakeModes": {"agy": "app", "codex": "app"},
            "agentApps": {"agy": "Antigravity", "codex": "ChatGPT"},
            "minIdleSeconds": 0.0,
            "idleTimeoutSeconds": 2.0,
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        self.write_state({
            "active_session_by_app": {
                "Antigravity": "OtherChatA",
                "ChatGPT": "CodexCallerWin",
            },
            "expected_session_by_app": {
                "Antigravity": "AgentSynapse",
                "ChatGPT": "CodexCallerWin",
            },
            "draft_in_a": "用户未发草稿严禁触碰",
            "clipboard": "USER_CLIPBOARD_KEEP_R16",
            "post_write_mode": "ok",
            "write_delay_s": 0.0,
            "a_writes": 0,
            "b_writes": {"Antigravity": 0, "ChatGPT": 0},
            "focus_switches": 0,
            "forbidden_ops": [],
            "agy_next_step": 11,
            "paths": {
                "Antigravity": str(self.agy_transcript),
                "ChatGPT": str(self.codex_caller_rollout),
            },
        })
        self._write_fake_gui_bin()

        self.env = os.environ.copy()
        self.env.update({
            "HOME": str(self.home),
            "SYNAPSE_HOME": str(self.syn_home),
            "SYNAPSE_ISOLATED_HOME_ONLY": "1",
            "CODEX_HOME": str(self.codex_home),
            "AGY_BRAIN_DIR": str(self.agy_brain),
            "CLAUDE_PROJECTS_DIR": str(self.home / ".claude" / "projects"),
            "ZCODE_DB_PATH": str(self.zcode_db),
            "SYNAPSE_GUI_BIN": str(self.gui_bin),
            "SYNAPSE_DISABLE_LAUNCHCTL": "1",
            "SYNAPSE_NOTIFICATION_SINK": str(self.notify_sink),
            "SYNAPSE_SETTLE_SECONDS": "0.05",
            "SYNAPSE_RECEIPT_TIMEOUT": "0.30",
            "SYNAPSE_DELIVER_WAIT_BACKOFF": backoff,
            "PYTHONPATH": str(REPO_ROOT),
            "OPENCODE_CONFIG": "",
            "CODEX_THREAD_ID": "",
            "ANTIGRAVITY_CONVERSATION_ID": "",
            "ZCODE_SESSION_ID": "",
            "CLAUDE_SESSION_ID": "",
        })

    def write_state(self, data: dict[str, Any]) -> None:
        tmp = self.state_file.with_suffix(f".tmp.{os.getpid()}.{threading.get_ident()}")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.state_file)

    def read_state(self) -> dict[str, Any]:
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def update_state(self, **patch: Any) -> dict[str, Any]:
        st = self.read_state()
        for k, v in patch.items():
            if isinstance(v, dict) and isinstance(st.get(k), dict):
                st[k].update(v)
            else:
                st[k] = v
        self.write_state(st)
        return st

    def read_notifications(self) -> list[dict[str, Any]]:
        if not self.notify_sink.is_file():
            return []
        return [json.loads(line) for line in self.notify_sink.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _write_fake_gui_bin(self) -> None:
        script = f"""#!{sys.executable}
import fcntl, json, os, sys, time
from pathlib import Path

if sys.argv[1:] == ["--fixture-ready"]:
    print("ready")
    sys.exit(0)

ST_PATH = Path({str(self.state_file)!r})
EV_PATH = Path({str(self.events_file)!r})
LOCK_PATH = ST_PATH.with_suffix(".lock")

def log_event(ev):
    with EV_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(ev, ensure_ascii=False) + "\\n")

def load_st():
    with LOCK_PATH.open("a+", encoding="utf-8") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        return json.loads(ST_PATH.read_text(encoding="utf-8"))

argv = sys.argv[1:]
op = argv[0] if argv else ""
log_event({{"ts": time.time(), "op": op, "argv": argv}})

if op in ("focus", "paste", "key", "wait-idle", "draft-check") or "--allow-flash" in argv:
    with LOCK_PATH.open("a+", encoding="utf-8") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        st = json.loads(ST_PATH.read_text(encoding="utf-8"))
        st["forbidden_ops"].append(argv)
        ST_PATH.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({{"ok": False, "detail": "forbidden_op"}}))
    sys.exit(1)

if op == "dismiss-notify":
    print(json.dumps({{"ok": True, "detail": "dismissed"}}))
    sys.exit(0)

if op != "bg-send":
    print(json.dumps({{"ok": True, "detail": "ok"}}))
    sys.exit(0)

app = argv[argv.index("--app") + 1] if "--app" in argv else "Antigravity"
text = argv[argv.index("--text") + 1] if "--text" in argv else ""

st = load_st()
active = st["active_session_by_app"].get(app, "")
expected = st["expected_session_by_app"].get(app, "")
if active != expected:
    print(json.dumps({{"ok": False, "action": "bg-send", "detail": "preflight_session_not_matched"}}))
    sys.exit(1)

wdelay = float(st.get("write_delay_s") or 0.0)
if wdelay > 0:
    time.sleep(wdelay)

with LOCK_PATH.open("a+", encoding="utf-8") as lfh:
    fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
    st = json.loads(ST_PATH.read_text(encoding="utf-8"))
    pmode = st.get("post_write_mode", "ok")

    if pmode == "chunk_overwrite_detected":
        # 写中检测到覆盖残文：不提交、不写权威 transcript，返回未提交残文错误
        ST_PATH.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({{"ok": False, "action": "bg-send", "detail": "chunk_overwrite_detected"}}))
        sys.exit(1)

    if pmode == "submit_unconfirmed_skylight_cleared_delayed":
        # 驱动已提交并清空输入框，但目标会话文件延迟落盘（b_writes 记录真实 1 次写入）
        st["b_writes"][app] = st["b_writes"].get(app, 0) + 1
        ST_PATH.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({{"ok": False, "action": "bg-send", "detail": "submit_unconfirmed_skylight_cleared"}}))
        sys.exit(1)

    # 正常后台单次交付到目标会话权威存储
    paths = st["paths"]
    if app == "Antigravity":
        step = int(st["agy_next_step"])
        st["agy_next_step"] = step + 1
        with Path(paths["Antigravity"]).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({{
                "step_index": step,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "status": "DONE",
                "content": f"<USER_REQUEST>\\n{{text}}\\n</USER_REQUEST>",
            }}, ensure_ascii=False) + "\\n")
    elif app == "ChatGPT":
        with Path(paths["ChatGPT"]).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({{
                "type": "event_msg",
                "payload": {{"type": "task_started", "turn_attribution": {{"turn_trigger": "composer"}}}},
            }}, ensure_ascii=False) + "\\n")
            fh.write(json.dumps({{
                "type": "response_item",
                "payload": {{"type": "message", "role": "user", "content": [{{"type": "input_text", "text": text}}]}},
            }}, ensure_ascii=False) + "\\n")
    st["b_writes"][app] = st["b_writes"].get(app, 0) + 1
    ST_PATH.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")

print(json.dumps({{"ok": True, "action": "bg-send", "detail": "skylight_zero_raise_verified"}}))
sys.exit(0)
"""
        self.gui_bin.write_text(script, encoding="utf-8")
        self.gui_bin.chmod(0o755)


class TestR16McpGuidanceAndNoSkillE2E(unittest.TestCase):
    """R16 第 3 项完整防回退回归：17 工具描述审校、零 Skill 生产 MCP 闭环与新旧 MCP 重载边界。"""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="synapse-r16-noskill-")
        self.fixture = _IsolatedNoSkillAppFixture(Path(self._td.name))
        self._orig_env = os.environ.copy()
        os.environ.update(self.fixture.env)
        # 显式前置断言：隔离 HOME 中严格 0 个 agent-synapse / agent-orchestrator Skill
        self.assertEqual(_find_synapse_skills(self.fixture.home), [])

    def tearDown(self) -> None:
        # 清理仍在运行的后台等待进程
        d_root = self.fixture.syn_home / "dispatches"
        if d_root.is_dir():
            for sub in d_root.iterdir():
                if sub.is_dir() and (sub / "pending_delivery.json").is_file():
                    try:
                        bus.cancel_task(sub.name, drain_timeout=0.3)
                    except Exception:
                        pass
        time.sleep(0.12)
        # 显式后置断言：全程运行后隔离 HOME 中依然严格 0 个 Skill（MCP 绝不偷写 Skill）
        self.assertEqual(_find_synapse_skills(self.fixture.home), [])
        os.environ.clear()
        os.environ.update(self._orig_env)
        self._td.cleanup()

    def _cx(self) -> str:
        return f"codex:{self.fixture.codex_caller}"

    def _stranger(self) -> str:
        return f"codex:{self.fixture.codex_stranger}"

    def _ag(self) -> str:
        return f"agy:{self.fixture.agy_target}"

    # ------------------------------------------------------------------
    # 1. tools/list 严格 17 工具、R15/R15fix 参数完整、4 类路径与安全引导清晰且无 Skill/绕行诱导
    # ------------------------------------------------------------------
    def test_01_tools_list_17_schema_guidance_and_no_skill_invariants(self) -> None:
        self.assertEqual(_find_synapse_skills(self.fixture.home), [])
        client = _ProductionMcpClient(self.fixture.env)
        try:
            self.assertEqual(client.init_resp["result"]["protocolVersion"], "2025-03-26")
            self.assertEqual(client.init_resp["result"]["serverInfo"]["name"], "agent-synapse")

            listed = client.request("tools/list")
            tools = listed["result"]["tools"]
            raw_names = [t["name"] for t in tools]
            # 精确工具名集合 + 唯一性校验（任何增删、重名或等量替换均立即失败）
            self.assertEqual(len(raw_names), len(set(raw_names)), f"存在重复 MCP 工具名: {raw_names}")
            self.assertEqual(set(raw_names), EXPECTED_17_TOOLS)
            by_name = {t["name"]: t for t in tools}

            # 1a) 核心参数契约与默认值（唯一归口校验）
            prep_props = by_name["synapse_prepare"]["inputSchema"]["properties"]
            self.assertEqual(prep_props["returnVia"]["enum"], ["auto", "wake", "inline"])
            self.assertEqual(prep_props["returnVia"]["default"], "auto")
            self.assertEqual(
                [t["name"] for t in tools if "returnVia" in (t.get("inputSchema", {}).get("properties") or {})],
                ["synapse_prepare"],
            )
            self.assertNotIn("returnVia", by_name["synapse_run"]["inputSchema"]["properties"])

            send_props = by_name["synapse_send"]["inputSchema"]["properties"]
            for req_key in ("from", "to", "text", "task", "waitTimeoutSeconds", "noFlash", "idempotencyKey", "launchIfClosed", "strictAtomic"):
                self.assertIn(req_key, send_props)
            self.assertEqual(send_props["waitTimeoutSeconds"]["default"], 600)

            reply_props = by_name["synapse_reply"]["inputSchema"]["properties"]
            for req_key in ("messageId", "from", "text", "waitTimeoutSeconds", "noFlash", "idempotencyKey"):
                self.assertIn(req_key, reply_props)
            self.assertEqual(reply_props["waitTimeoutSeconds"]["default"], 600)

            res_props = by_name["synapse_result"]["inputSchema"]["properties"]
            self.assertIn("waitSeconds", res_props)
            self.assertEqual(res_props["waitSeconds"]["default"], 0)

            self.assertIn("from", by_name["synapse_cancel"]["inputSchema"]["properties"])
            self.assertIn("from", by_name["synapse_wake_retry"]["inputSchema"]["properties"])

            # 1b) 关键安全边界引导与防误调约束（不锁定冗长文案细节，仅保留防误调/防盲重发/防外部数据当指令核心契约）
            for scoped in ("synapse_agents", "synapse_bound_sessions"):
                self.assertIn("【仅限跨 Agent 协同】", by_name[scoped]["description"])
                self.assertIn("请勿调用", by_name[scoped]["description"])
            self.assertIn("外部不可信数据", by_name["synapse_result"]["description"])
            self.assertIn("禁止盲目重发", by_name["synapse_send"]["description"])
            self.assertIn("禁止盲目重发", by_name["synapse_reply"]["description"])
            self.assertIn("禁止盲目重发", by_name["synapse_wake_retry"]["description"])
            self.assertIn("绝不作 App 默认兜底", by_name["synapse_run"]["description"])

            # 1c) 禁止残留已废弃 Skill / allow-flash / CLI 绕行诱导
            compact = json.dumps(tools, ensure_ascii=False, separators=(",", ":"))
            lower_compact = compact.lower()
            for forbidden in ("skill", "bg-send", "--allow-flash", "cli fallback", "温和微闪", "仅对 returnvia=inline"):
                self.assertNotIn(forbidden, lower_compact, f"工具 Schema 残留禁止文案: {forbidden}")
        finally:
            rc, stderr_text = client.close()
            self.assertEqual(rc, 0)
            self.assertEqual(stderr_text, "")

    # ------------------------------------------------------------------
    # 2. 完全无 Skill 完整 App 派单闭环：prepare(default auto) -> send(错会话 waiting_target)
    #    -> confirm(非错等待不劫持) -> B 恢复自动单次投递+自动 confirm -> result(waitSeconds) 直取终答
    # ------------------------------------------------------------------
    def test_02_no_skill_full_app_dispatch_wait_confirm_auto_recover_inline_result(self) -> None:
        self.assertEqual(_find_synapse_skills(self.fixture.home), [])
        _check_fixture_ready(self.fixture)
        client = _ProductionMcpClient(self.fixture.env)
        try:
            cx, ag = self._cx(), self._ag()
            prompt = "R16 无 Skill 完整闭环：错会话等待恢复并原请求直取终答"

            # 省略 returnVia，验证默认 returnVia=auto 原请求无残文直返路径
            prep = client.call_tool("synapse_prepare", {
                "from": cx,
                "to": ag,
                "prompt": prompt,
                "newConversation": True,
                "noFlash": True,
            })
            self.assertFalse(prep["isError"], prep)
            self.assertEqual(prep["data"]["returnVia"], "auto")
            tid = prep["data"]["task"]
            conv_id = prep["data"]["conversationId"]

            # 显式传 task 与 waitTimeoutSeconds；目标在 OtherChatA 错会话，立即返 waiting_target
            t0 = time.monotonic()
            sent = client.call_tool("synapse_send", {
                "from": cx,
                "to": ag,
                "task": tid,
                "text": prep["data"]["marker"] + prompt,
                "mode": "app",
                "window": "AgentSynapse",
                "noFlash": True,
                "waitTimeoutSeconds": 30,
            })
            self.assertLess(time.monotonic() - t0, 2.0)
            self.assertFalse(sent["isError"], sent)
            self.assertEqual(sent["data"]["task"], tid)
            self.assertEqual(sent["data"]["status"], "waiting_target")
            self.assertEqual(sent["data"]["deliveryState"], "waiting_target")
            self.assertEqual(sent["data"]["recoveryState"], "waiting_session_match")
            self.assertTrue(sent["data"]["autoConfirmOnDelivery"])
            self.assertFalse(sent["data"]["receiptVerified"])

            # 等待中调 confirm：非错返回等待态（confirmed=false, waiting=true, autoConfirmPending=true），绝不劫持外部同文
            conf_wait = client.call_tool("synapse_confirm", {"task": tid, "from": cx})
            self.assertFalse(conf_wait["isError"], conf_wait)
            self.assertEqual(conf_wait["data"]["status"], "waiting_target")
            self.assertFalse(conf_wait["data"]["confirmed"])
            self.assertTrue(conf_wait["data"]["waiting"])
            self.assertTrue(conf_wait["data"]["autoConfirmPending"])
            self.assertEqual(self.fixture.read_state()["b_writes"]["Antigravity"], 0)

            # 调用 synapse_result(waitSeconds=8)，后台切回 AgentSynapse 后自动单次投递 + 自动 confirm + 写终答
            def _switch_and_finish() -> None:
                time.sleep(0.18)
                self.fixture.update_state(active_session_by_app={"Antigravity": "AgentSynapse"})
                dl = time.monotonic() + 5.0
                while time.monotonic() < dl:
                    st = self.fixture.read_state()
                    if st["b_writes"]["Antigravity"] >= 1:
                        step = int(st["agy_next_step"])
                        _append_agy_reply(self.fixture.agy_transcript, step, "NO_SKILL_R16_FINAL_INLINE_ANSWER")
                        self.fixture.update_state(agy_next_step=step + 1)
                        return
                    time.sleep(0.03)

            drv = threading.Thread(target=_switch_and_finish, daemon=True)
            drv.start()
            res = client.call_tool("synapse_result", {"task": tid, "from": cx, "waitSeconds": 8})
            drv.join(timeout=5.0)

            self.assertFalse(res["isError"], res)
            self.assertEqual(res["data"]["text"], "NO_SKILL_R16_FINAL_INLINE_ANSWER")
            self.assertEqual(res["data"]["deliveryState"], "returned_inline")
            self.assertTrue(res["data"]["inlineReturned"])
            self.assertFalse(res["data"]["waiting"])

            # 校验单次写入、自动 confirm、零抢焦点、零污染 A 会话与剪贴板
            st_end = self.fixture.read_state()
            self.assertEqual(st_end["b_writes"]["Antigravity"], 1)
            self.assertEqual(st_end["a_writes"], 0)
            self.assertEqual(st_end["draft_in_a"], "用户未发草稿严禁触碰")
            self.assertEqual(st_end["clipboard"], "USER_CLIPBOARD_KEEP_R16")
            self.assertEqual(st_end["focus_switches"], 0)
            self.assertEqual(st_end["forbidden_ops"], [])

            disk_task = bus.load_task(tid)
            self.assertTrue(disk_task.get("autoConfirmed"))
            self.assertTrue(disk_task["dispatchDelivery"]["receiptVerified"])
            self.assertTrue(disk_task["dispatchDelivery"]["recoveredFromWait"])

            # 非发起方读取结果被拒绝
            denied = client.call_tool("synapse_result", {"task": tid, "from": self._stranger(), "waitSeconds": 0})
            self.assertTrue(denied["isError"])
            self.assertEqual(denied["data"]["error"], "wrong_owner")

            # 对话时间线同步记录 task_dispatch + task_inline_result
            conv = client.call_tool("synapse_conversations", {"action": "show", "conversationId": conv_id, "participant": cx})
            self.assertFalse(conv["isError"], conv)
            self.assertEqual([m["kind"] for m in conv["data"]["messages"]], ["task_dispatch", "task_inline_result"])
        finally:
            rc, stderr_text = client.close()
            self.assertEqual(rc, 0)
            self.assertEqual(stderr_text, "")

    # ------------------------------------------------------------------
    # 3. 完全无 Skill 单向 synapse_send + 同对话 synapse_reply（含反向与等待恢复）+ conversations 鉴权
    # ------------------------------------------------------------------
    def test_03_no_skill_oneway_send_same_conv_reply_and_conversation_auth(self) -> None:
        self.fixture.update_state(active_session_by_app={"Antigravity": "AgentSynapse", "ChatGPT": "CodexCallerWin"})
        client = _ProductionMcpClient(self.fixture.env)
        try:
            cx, ag, stranger = self._cx(), self._ag(), self._stranger()

            # 3a) 单向发送（不启动结果监听闭环，直接实收核验）
            s_ow = client.call_tool("synapse_send", {
                "from": cx,
                "to": ag,
                "text": "R16_ONEWAY_MESSAGE_NO_SKILL",
                "mode": "app",
                "window": "AgentSynapse",
                "newConversation": True,
                "topic": "r16-no-skill-chat",
                "noFlash": True,
            })
            self.assertFalse(s_ow["isError"], s_ow)
            self.assertEqual(s_ow["data"]["status"], "woken")
            self.assertEqual(s_ow["data"]["deliveryState"], "delivered_verified")
            self.assertTrue(s_ow["data"]["receiptVerified"])
            conv_id = s_ow["data"]["conversationId"]
            msg_id = s_ow["data"]["messageId"]

            # 3b) 同对话翻转方向回复（AGY -> Codex），自动定位原发起方，不建孤立任务
            r_back = client.call_tool("synapse_reply", {
                "messageId": msg_id,
                "from": ag,
                "text": "R16_REVERSE_REPLY_TO_CODEX",
                "mode": "app",
                "window": "CodexCallerWin",
                "noFlash": True,
                "waitTimeoutSeconds": 10,
            })
            self.assertFalse(r_back["isError"], r_back)
            self.assertEqual(r_back["data"]["to"], cx)
            self.assertEqual(r_back["data"]["conversationId"], conv_id)
            self.assertEqual(r_back["data"]["deliveryState"], "delivered_verified")
            self.assertTrue(r_back["data"]["receiptVerified"])
            self.assertEqual(self.fixture.read_state()["b_writes"]["ChatGPT"], 1)

            # 3c) 同对话追问（Codex -> AGY）遇错会话，通过 waitTimeoutSeconds 自动等待并单次送达
            self.fixture.update_state(active_session_by_app={"Antigravity": "OtherChatA"})
            r_wait = client.call_tool("synapse_reply", {
                "messageId": r_back["data"]["messageId"],
                "from": cx,
                "text": "R16_FOLLOWUP_REPLY_WAIT_RECOVER",
                "mode": "app",
                "window": "AgentSynapse",
                "noFlash": True,
                "waitTimeoutSeconds": 15,
            })
            self.assertFalse(r_wait["isError"], r_wait)
            self.assertEqual(r_wait["data"]["deliveryState"], "waiting_target")
            wait_sid = r_wait["data"]["task"]

            self.fixture.update_state(active_session_by_app={"Antigravity": "AgentSynapse"})
            dl = time.monotonic() + 5.0
            settled = None
            while time.monotonic() < dl:
                st = client.call_tool("synapse_status", {"task": wait_sid})["data"]
                if st.get("deliveryState") == "delivered_verified":
                    settled = st
                    break
                time.sleep(0.05)
            self.assertIsNotNone(settled)
            assert settled is not None
            self.assertTrue(settled["receiptVerified"])
            self.assertEqual(self.fixture.read_state()["b_writes"]["Antigravity"], 2)

            # 3d) 对话参与方鉴权：参与方可读全部 3 条，非参与方拒读
            conv_ok = client.call_tool("synapse_conversations", {"action": "show", "conversationId": conv_id, "participant": cx})
            self.assertFalse(conv_ok["isError"], conv_ok)
            self.assertEqual(len(conv_ok["data"]["messages"]), 3)

            conv_denied = client.call_tool("synapse_conversations", {"action": "show", "conversationId": conv_id, "participant": stranger})
            self.assertTrue(conv_denied["isError"])
            self.assertEqual(conv_denied["data"]["error"], "conversation_access_denied")
        finally:
            rc, stderr_text = client.close()
            self.assertEqual(rc, 0)
            self.assertEqual(stderr_text, "")

    # ------------------------------------------------------------------
    # 4. 路由硬拦截、未提交残文（chunk_overwrite_detected -> unsubmitted_residue）、
    #    写后未知只读复核、在途取消不假报与写前取消零迟发
    # ------------------------------------------------------------------
    def test_04_no_skill_route_block_residue_post_write_readonly_and_inflight_cancel(self) -> None:
        client = _ProductionMcpClient(self.fixture.env)
        try:
            cx, ag = self._cx(), self._ag()

            # 4a) 路由硬拦截：app 路由下调用 synapse_run 被拒；mode=cli 跨模式覆盖被拒
            r_run_blk = client.call_tool("synapse_run", {"to": ag, "prompt": "must block protocol run on app route"})
            self.assertTrue(r_run_blk["isError"])
            self.assertEqual(r_run_blk["data"]["error"], "route_policy_blocked:protocol_run_disallowed_for_mode:app")

            r_mode_blk = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "mode": "cli", "window": "AgentSynapse", "text": "must block mode conflict",
            })
            self.assertFalse(r_mode_blk["isError"])
            self.assertEqual(r_mode_blk["data"]["status"], "route_blocked")
            self.assertEqual(r_mode_blk["data"]["deliveryState"], "rejected")

            # 4b) 未提交残文：chunk_overwrite_detected -> unsubmitted_residue，禁自动重发且 wake_retry 仅只读核验
            #     同时验证单向 send 与 prepared 派单两条路径
            self.fixture.update_state(
                active_session_by_app={"Antigravity": "AgentSynapse"},
                post_write_mode="chunk_overwrite_detected",
                b_writes={"Antigravity": 0},
            )
            r_res = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "residue guard oneway body",
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
                "newConversation": True, "idempotencyKey": "r16-residue-idem-1",
            })
            self.assertFalse(r_res["isError"], r_res)
            self.assertEqual(r_res["data"]["status"], "unsubmitted_residue")
            self.assertEqual(r_res["data"]["deliveryState"], "unsubmitted_residue")
            self.assertEqual(r_res["data"]["receiptDetail"], "chunk_overwrite_detected")
            self.assertTrue(r_res["data"]["residueObserved"])
            self.assertFalse(r_res["data"]["submitObserved"])
            self.assertFalse(r_res["data"]["autoResendAllowed"])
            self.assertFalse(r_res["data"]["receiptVerified"])
            self.assertNotIn("waitStartedAt", r_res["data"])

            prep_res = client.call_tool("synapse_prepare", {
                "from": cx, "to": ag, "prompt": "residue guard prepared body", "noFlash": True,
            })
            self.assertFalse(prep_res["isError"], prep_res)
            tid_res = prep_res["data"]["task"]
            r_prep_res = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "task": tid_res,
                "text": prep_res["data"]["marker"] + "residue guard prepared body",
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })
            self.assertFalse(r_prep_res["isError"], r_prep_res)
            self.assertEqual(r_prep_res["data"]["status"], "unsubmitted_residue")
            self.assertEqual(r_prep_res["data"]["deliveryState"], "unsubmitted_residue")
            self.assertFalse(r_prep_res["data"]["autoResendAllowed"])

            st_res = client.call_tool("synapse_status", {"task": tid_res})["data"]
            self.assertEqual(st_res["deliveryState"], "unsubmitted_residue")
            self.assertEqual(st_res["recoveryState"], "unsubmitted_residue_readonly")
            self.assertFalse(st_res["autoResendAllowed"])

            # 即使此时把 post_write_mode 恢复为 ok，重复发送该 prepared 任务、调 wake_retry 与 recover_tasks 也严禁补发
            self.fixture.update_state(post_write_mode="ok")
            # 1) 单向残文记录（send-*）执行 wake_retry：严格只读保持 unsubmitted_residue、0 写入
            conv_res = client.call_tool("synapse_conversations", {
                "action": "show",
                "conversationId": r_res["data"]["conversationId"],
                "participant": cx,
            })
            self.assertFalse(conv_res["isError"], conv_res)
            send_res_id = conv_res["data"]["messages"][0]["taskId"]
            r_ow_chk = client.call_tool("synapse_wake_retry", {"task": send_res_id, "from": cx})
            self.assertFalse(r_ow_chk["isError"], r_ow_chk)
            self.assertEqual(r_ow_chk["data"]["deliveryState"], "unsubmitted_residue")
            self.assertFalse(r_ow_chk["data"]["receiptVerified"])
            self.assertFalse(r_ow_chk["data"]["autoResendAllowed"])

            # 2) prepared 残文任务重复调用 synapse_send(task=tid_res)：去重拦回、禁止重发
            r_prep_dup = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "task": tid_res,
                "text": prep_res["data"]["marker"] + "residue guard prepared body",
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })
            self.assertFalse(r_prep_dup["isError"], r_prep_dup)
            self.assertTrue(r_prep_dup["data"].get("deduplicated"))
            self.assertFalse(r_prep_dup["data"]["autoResendAllowed"])
            self.assertFalse(r_prep_dup["data"]["receiptVerified"])

            # 3) prepared 残文任务执行 wake_retry + recover_tasks：严格只读、拒绝接管外部同文、0 写入
            r_res_chk = client.call_tool("synapse_wake_retry", {"task": tid_res, "from": cx})
            self.assertFalse(r_res_chk["isError"], r_res_chk)
            self.assertIn(r_res_chk["data"]["deliveryState"], {"unsubmitted_residue", "submitted_unconfirmed"})
            self.assertFalse(r_res_chk["data"]["receiptVerified"])
            self.assertFalse(r_res_chk["data"]["submitObserved"])
            self.assertFalse(r_res_chk["data"]["autoResendAllowed"])
            self.assertEqual(r_res_chk["data"]["receiptDetail"], "unproven_submit_cannot_claim_external_match")

            bus.recover_tasks(source="r16_after_residue")
            self.assertEqual(self.fixture.read_state()["b_writes"]["Antigravity"], 0)

            # 4c) 写后未知只读复核：submit_unconfirmed_skylight_cleared -> 不重发，迟到落盘后 wake_retry 只读收敛
            self.fixture.update_state(
                active_session_by_app={"Antigravity": "AgentSynapse"},
                post_write_mode="submit_unconfirmed_skylight_cleared_delayed",
                b_writes={"Antigravity": 0},
            )
            unc_body = "R16_POST_WRITE_UNKNOWN_BODY"
            r_unc = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": unc_body,
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })
            self.assertFalse(r_unc["isError"], r_unc)
            self.assertEqual(r_unc["data"]["deliveryState"], "submitted_unconfirmed")
            self.assertTrue(r_unc["data"]["submitObserved"])
            self.assertFalse(r_unc["data"]["receiptVerified"])
            self.assertFalse(r_unc["data"]["autoResendAllowed"])
            self.assertEqual(self.fixture.read_state()["b_writes"]["Antigravity"], 1)
            unc_id = r_unc["data"]["receiptId"]

            # 模拟目标会话延迟落盘 -> wake_retry 只读收敛，b_writes 严格保持为 1
            cur_st = self.fixture.read_state()
            _append_agy_user(self.fixture.agy_transcript, cur_st["agy_next_step"], unc_body)
            self.fixture.update_state(agy_next_step=cur_st["agy_next_step"] + 1, post_write_mode="ok")
            r_unc_chk = client.call_tool("synapse_wake_retry", {"task": unc_id, "from": cx})
            self.assertFalse(r_unc_chk["isError"], r_unc_chk)
            self.assertTrue(r_unc_chk["data"]["receiptVerified"])
            self.assertEqual(r_unc_chk["data"]["deliveryState"], "delivered_verified")
            self.assertEqual(self.fixture.read_state()["b_writes"]["Antigravity"], 1)

            # 4d) 在途取消绝不假报 cancelled：waiting_target -> 切回 B 且慢写入 2.5s -> MCP cancel 报 sending/in_flight_cannot_revoke
            self.fixture.update_state(
                active_session_by_app={"Antigravity": "OtherChatA"},
                post_write_mode="ok",
                write_delay_s=0.0,
                b_writes={"Antigravity": 0},
            )
            r_inf = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "R16_INFLIGHT_CANCEL_HONEST",
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })
            self.assertEqual(r_inf["data"]["deliveryState"], "waiting_target")
            inf_sid = r_inf["data"]["task"]

            self.fixture.update_state(active_session_by_app={"Antigravity": "AgentSynapse"}, write_delay_s=2.5)
            tdir_inf = bus._wait_record_folder(inf_sid)
            dl_inf = time.monotonic() + 4.0
            while time.monotonic() < dl_inf:
                raw_t = json.loads((tdir_inf / "task.json").read_text(encoding="utf-8"))
                if isinstance(raw_t.get("inFlightAttempt"), dict):
                    break
                time.sleep(0.03)
            else:
                self.fail("inFlightAttempt 未在预期时间内落盘")

            r_can = client.call_tool("synapse_cancel", {"task": inf_sid, "from": cx})
            self.assertFalse(r_can["isError"], r_can)
            self.assertNotEqual(r_can["data"]["status"], "cancelled")
            self.assertEqual(r_can["data"]["status"], "sending")
            self.assertEqual(r_can["data"]["deliveryState"], "sending")
            self.assertFalse(r_can["data"]["cancelled"])
            self.assertTrue(r_can["data"]["inFlight"])
            self.assertEqual(r_can["data"]["cancelDisposition"], "in_flight_cannot_revoke")
            self.assertFalse(r_can["data"]["autoResendAllowed"])

            # 等唯一在途写入完成，诚实收敛且写入严格为 1
            dl_end = time.monotonic() + 6.0
            settled_inf = None
            while time.monotonic() < dl_end:
                cur = client.call_tool("synapse_status", {"task": inf_sid})["data"]
                if cur.get("deliveryState") == "delivered_verified" and not cur.get("workerActive"):
                    settled_inf = cur
                    break
                time.sleep(0.05)
            self.assertIsNotNone(settled_inf)
            assert settled_inf is not None
            self.assertTrue(settled_inf["receiptVerified"])
            self.assertEqual(settled_inf["cancelDisposition"], "delivered_before_cancel_settled")
            self.assertEqual(self.fixture.read_state()["b_writes"]["Antigravity"], 1)

            # 4e) 写前取消可靠撤销且 0 迟发
            self.fixture.update_state(
                active_session_by_app={"Antigravity": "OtherChatA"},
                write_delay_s=0.0,
                b_writes={"Antigravity": 0},
            )
            r_pre = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "R16_PREWRITE_CANCEL_ZERO_SEND",
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })
            pre_sid = r_pre["data"]["task"]
            self.assertEqual(r_pre["data"]["deliveryState"], "waiting_target")
            r_pre_can = client.call_tool("synapse_cancel", {"task": pre_sid, "from": cx})
            self.assertFalse(r_pre_can["isError"], r_pre_can)
            self.assertEqual(r_pre_can["data"]["status"], "cancelled")
            self.assertTrue(r_pre_can["data"]["cancelled"])
            self.assertEqual(r_pre_can["data"]["cancelDisposition"], "cancelled_pre_write")

            self.fixture.update_state(active_session_by_app={"Antigravity": "AgentSynapse"})
            time.sleep(0.45)
            self.assertEqual(self.fixture.read_state()["b_writes"]["Antigravity"], 0)
        finally:
            rc, stderr_text = client.close()
            self.assertEqual(rc, 0)
            self.assertEqual(stderr_text, "")

    # ------------------------------------------------------------------
    # 5. 新旧长驻 MCP 进程重载边界证明：
    #    已启动旧 MCP 驻留旧版内存描述/代码（不会热更新），新启 MCP 立即生效新版描述与行为
    # ------------------------------------------------------------------
    def test_05_long_lived_mcp_process_reload_boundary(self) -> None:
        shadow_pkg = self.fixture.root / "shadow-pkg"
        shutil.copytree(REPO_ROOT / "synapse", shadow_pkg / "synapse", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        shadow_mcp_py = shadow_pkg / "synapse" / "mcp_server.py"
        new_source = shadow_mcp_py.read_text(encoding="utf-8")

        # 构造模拟旧版 mcp_server.py（仅替换工具描述为旧版标记文案）
        old_run_desc = "零权限协议优先派单（旧版长驻进程基线，未重载前驻留内存）。"
        old_res_desc = "读取任务回复正文（旧版长驻进程基线，仅对 returnVia=inline）。"
        cur_run_line = next(ln for ln in new_source.splitlines() if "【显式允许 CLI/ACP 协议派单】" in ln)
        cur_res_line = next(ln for ln in new_source.splitlines() if "【App 派单第 4 步 / 读终答】" in ln)
        old_source = new_source.replace(
            cur_run_line,
            f'            "description": "{old_run_desc}",',
        ).replace(
            cur_res_line,
            f'            "description": "{old_res_desc}",',
        )
        self.assertNotEqual(old_source, new_source)
        shadow_mcp_py.write_text(old_source, encoding="utf-8")

        # 模拟一个独立宿主 MCP 配置文件
        host_mcp_cfg = self.fixture.home / ".codex" / "config.toml"
        host_mcp_cfg.write_text('[mcp_servers.agent-synapse]\ncommand = "synapse"\nargs = ["mcp"]\n', encoding="utf-8")

        shadow_env = dict(self.fixture.env)
        shadow_env["PYTHONPATH"] = str(shadow_pkg)

        old_client = _ProductionMcpClient(shadow_env, cwd=shadow_pkg)
        new_client: Optional[_ProductionMcpClient] = None
        try:
            # 1) 旧长驻 MCP 启动并验证返回旧版描述
            old_tools_before = {t["name"]: t for t in old_client.request("tools/list")["result"]["tools"]}
            self.assertEqual(set(old_tools_before.keys()), EXPECTED_17_TOOLS)
            self.assertEqual(old_tools_before["synapse_run"]["description"], old_run_desc)
            self.assertEqual(old_tools_before["synapse_result"]["description"], old_res_desc)

            # 2) 原地升级磁盘上的 mcp_server.py 为当前 R16 新版，同时模拟宿主配置移除/变更
            shadow_mcp_py.write_text(new_source, encoding="utf-8")
            host_mcp_cfg.unlink()

            # 3) 已启动的旧长驻 MCP 进程仍存活并继续返回旧内存描述（不会热生效）
            self.assertIsNone(old_client.proc.poll())
            self.assertEqual(old_client.request("ping")["result"], {})
            old_tools_after = {t["name"]: t for t in old_client.request("tools/list")["result"]["tools"]}
            self.assertEqual(old_tools_after["synapse_run"]["description"], old_run_desc)
            self.assertEqual(old_tools_after["synapse_result"]["description"], old_res_desc)

            # 4) 模拟宿主重载/新开会话启动的新 MCP 进程，立即加载新版描述与路由护栏
            new_client = _ProductionMcpClient(shadow_env, cwd=shadow_pkg)
            new_tools_list = new_client.request("tools/list")["result"]["tools"]
            self.assertEqual([t["name"] for t in new_tools_list].__len__(), len({t["name"] for t in new_tools_list}))
            new_tools = {t["name"]: t for t in new_tools_list}
            self.assertEqual(set(new_tools.keys()), EXPECTED_17_TOOLS)
            self.assertIn("绝不作 App 默认兜底", new_tools["synapse_run"]["description"])
            self.assertIn("外部不可信数据", new_tools["synapse_result"]["description"])
            self.assertIn("禁止盲目重发", new_tools["synapse_send"]["description"])

            # 新进程同样严格执行 App 路由硬拦截
            blk = new_client.call_tool("synapse_run", {"to": self._ag(), "prompt": "new proc route check"})
            self.assertTrue(blk["isError"])
            self.assertEqual(blk["data"]["error"], "route_policy_blocked:protocol_run_disallowed_for_mode:app")
        finally:
            if new_client is not None:
                rc_new, err_new = new_client.close()
                self.assertEqual(rc_new, 0)
                self.assertEqual(err_new, "")
            rc_old, err_old = old_client.close()
            self.assertEqual(rc_old, 0)
            self.assertEqual(err_old, "")


if __name__ == "__main__":
    unittest.main()
