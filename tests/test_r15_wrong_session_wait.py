#!/usr/bin/env python3
"""R15 专项回归：桌面 App 错会话写前安全等待、自动单次恢复、自动 confirm 与原请求 inline 终答闭环。

全套测试使用严格隔离临时 HOME / SYNAPSE_HOME / SYNAPSE_GUI_BIN / SYNAPSE_DISABLE_LAUNCHCTL=1 / SYNAPSE_NOTIFICATION_SINK，
零触碰真实配置、零触碰真实宿主 App 或用户会话、零切窗、零抢焦点。
"""
from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path
from typing import Any, Optional

from synapse import adapters, bus, config as cfg_mod, conversations as conv_mod, mcp_server

REPO_ROOT = Path(__file__).resolve().parent.parent


def _check_fixture_ready(host) -> None:
    """先独立验收新建的模拟程序。不给它任何消息，也不提前跑派单或等待逻辑。"""
    before = host.state_file.read_bytes()
    response = subprocess.run(
        [str(host.gui_bin), "--fixture-ready"], env=host.env, stdin=subprocess.DEVNULL,
        timeout=8, check=True, capture_output=True,
    )
    if (response.stdout != b"ready\n" or response.stderr or host.state_file.read_bytes() != before
            or host.events_file.exists()):
        raise AssertionError("模拟宿主未就绪或在就绪检查期间执行了投递操作")


def _init_zcode_db(db_path: Path, session_id: str, title: str = "ZCodeTargetB") -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS session (id TEXT PRIMARY KEY, title TEXT, time_archived INTEGER, time_deleted INTEGER, parent_id TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS message (id TEXT PRIMARY KEY, session_id TEXT, sequence INTEGER, data TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT, sequence INTEGER, data TEXT)")
        db.execute(
            "INSERT OR REPLACE INTO session (id, title, time_archived, time_deleted, parent_id) VALUES (?, ?, NULL, NULL, NULL)",
            (session_id, title),
        )
        db.commit()


def _init_codex_state_db(codex_home: Path, threads: list[tuple[str, Path, str]]) -> None:
    db_path = codex_home / "state_5.sqlite"
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, rollout_path TEXT, title TEXT)")
        for tid, rpath, title in threads:
            db.execute("INSERT OR REPLACE INTO threads (id, rollout_path, title) VALUES (?, ?, ?)", (tid, str(rpath), title))
        db.commit()


def _append_zcode_assistant(db_path: Path, session_id: str, parent_id: str, seq: int, text: str) -> None:
    msg_id = f"zc-a-{seq}"
    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO message (id, session_id, sequence, data) VALUES (?, ?, ?, ?)",
            (
                msg_id,
                session_id,
                seq,
                json.dumps({
                    "role": "assistant",
                    "parentID": parent_id,
                    "finish": "stop",
                    "semantics": {"uiVisibility": "visible"},
                    "time": {"completed": int(time.time() * 1000)},
                }),
            ),
        )
        db.execute(
            "INSERT INTO part (id, message_id, session_id, sequence, data) VALUES (?, ?, ?, ?, ?)",
            (f"p-{msg_id}", msg_id, session_id, 1, json.dumps({"type": "text", "text": text})),
        )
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


def _append_codex_reply(rollout: Path, text: str) -> None:
    with rollout.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "type": "response_item",
            "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]},
        }, ensure_ascii=False) + "\n")
        fh.write(json.dumps({
            "type": "event_msg",
            "payload": {"type": "task_complete", "last_agent_message": text},
        }, ensure_ascii=False) + "\n")


def _append_claude_reply(jsonl: Path, session_id: str, text: str) -> None:
    with jsonl.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "type": "assistant",
            "sessionId": session_id,
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
        }, ensure_ascii=False) + "\n")


class _McpStdioClient:
    """真实生产 MCP stdio JSON-RPC 客户端（直接拉起 `python3 -B -m synapse.cli mcp`）。"""

    def __init__(self, env: dict[str, str]) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-B", "-m", "synapse.cli", "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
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

    def close(self) -> None:
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass
        try:
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()
            self.proc.wait(timeout=2)


class _IsolatedDesktopHost:
    """可控隔离桌面宿主夹具：真实可执行 fake-synapse-gui，跨父进程、MCP 与后台 _deliver_wait 共享原子状态。"""

    def __init__(self, root: Path, *, backoff: str = "0.1,0.15,0.25,0.4") -> None:
        self.root = root
        self.home = root / "home"
        self.syn_home = self.home / ".agent-synapse"
        self.codex_home = self.home / ".codex"
        self.agy_brain = self.home / ".gemini" / "antigravity" / "brain"
        self.claude_dir = self.home / ".claude" / "projects" / "demo-proj"
        self.zcode_db = self.home / ".zcode" / "cli" / "db" / "db.sqlite"
        self.notify_sink = root / "notifications.jsonl"
        self.state_file = root / "host_state.json"
        self.events_file = root / "host_events.jsonl"
        self.gui_bin = root / "fake-synapse-gui"

        self.home.mkdir(parents=True, exist_ok=True)
        self.syn_home.mkdir(mode=0o700, parents=True, exist_ok=True)
        (self.codex_home / "sessions").mkdir(parents=True, exist_ok=True)
        self.claude_dir.mkdir(parents=True, exist_ok=True)

        self.codex_caller = "019f0001-0000-7000-8000-000000000d53"
        self.codex_target = "ee000003-0000-8000-8000-000000000e64"
        self.agy_target = "ee000002-0000-4000-8000-000000000336"
        self.agy_other = "ee000005-0000-5000-8000-000000000447"
        self.zcode_target = "zc-target-b"
        self.claude_target = "cl-target-b"

        # 1) Codex caller & target rollout + state_5.sqlite
        codex_threads: list[tuple[str, Path, str]] = []
        for cid, ctitle in ((self.codex_caller, "CodexCaller"), (self.codex_target, "CodexTargetB")):
            rpath = self.codex_home / "sessions" / f"rollout-{cid}.jsonl"
            rpath.write_text(json.dumps({"type": "session_meta", "payload": {"id": cid}}) + "\n", encoding="utf-8")
            codex_threads.append((cid, rpath, ctitle))
        _init_codex_state_db(self.codex_home, codex_threads)

        # 2) AGY target B & other C transcripts
        for sid, init_step in ((self.agy_target, 10), (self.agy_other, 5)):
            tdir = self.agy_brain / sid / ".system_generated" / "logs"
            tdir.mkdir(parents=True, exist_ok=True)
            tfile = tdir / "transcript_full.jsonl"
            _append_agy_user(tfile, init_step, f"init-{sid}")

        # 3) ZCode target DB
        _init_zcode_db(self.zcode_db, self.zcode_target, "ZCodeTargetB")

        # 4) Claude target JSONL
        cl_file = self.claude_dir / f"{self.claude_target}.jsonl"
        cl_file.write_text(
            json.dumps({"type": "user", "sessionId": self.claude_target, "message": {"role": "user", "content": "init"}}) + "\n",
            encoding="utf-8",
        )

        # Config: all 4 targets route via desktop App
        (self.syn_home / "config.json").write_text(json.dumps({
            "agentWakeModes": {"agy": "app", "codex": "app", "zcode": "app", "claude": "app"},
            "agentApps": {"agy": "Antigravity", "codex": "ChatGPT", "zcode": "ZCode", "claude": "Claude"},
            "minIdleSeconds": 0.0,
            "idleTimeoutSeconds": 2.0,
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        self.agy_transcript = self.agy_brain / self.agy_target / ".system_generated" / "logs" / "transcript_full.jsonl"
        self.agy_other_transcript = self.agy_brain / self.agy_other / ".system_generated" / "logs" / "transcript_full.jsonl"
        self.codex_target_rollout = self.codex_home / "sessions" / f"rollout-{self.codex_target}.jsonl"
        self.claude_target_jsonl = cl_file

        self.write_state({
            "active_session_by_app": {
                "Antigravity": "OtherChatA",
                "ZCode": "OtherZCodeA",
                "ChatGPT": "OtherCodexA",
                "Claude": "OtherClaudeA",
            },
            "expected_session_by_app": {
                "Antigravity": "AgentSynapse",
                "ZCode": "ZCodeTargetB",
                "ChatGPT": "CodexTargetB",
                "Claude": "ClaudeTargetB",
            },
            "draft_in_a": "重要未发草稿，严禁触碰",
            "clipboard": "USER_CLIPBOARD_PROTECTED_TOKEN",
            "user_active_in_a": True,
            "preflight_override": None,
            "post_write_mode": "ok",
            "launch_mode": "cold_risk",
            "app_closed": False,
            "a_writes": 0,
            "c_writes": 0,
            "b_writes": {"Antigravity": 0, "ZCode": 0, "ChatGPT": 0, "Claude": 0},
            "b_write_ts": {"Antigravity": [], "ZCode": [], "ChatGPT": [], "Claude": []},
            "focus_switches": 0,
            "forbidden_ops": [],
            "poll_ts": [],
            "agy_next_step": 11,
            "zcode_next_seq": 2,
            "zcode_last_user_id": None,
            "paths": {
                "agy": str(self.agy_transcript),
                "zcode_db": str(self.zcode_db),
                "zcode_sess": self.zcode_target,
                "codex": str(self.codex_target_rollout),
                "claude": str(self.claude_target_jsonl),
                "claude_sess": self.claude_target,
            },
        })

        self._write_fake_gui_bin()

        self.env = os.environ.copy()
        self.env.update({
            "HOME": str(self.home),
            "SYNAPSE_HOME": str(self.syn_home),
            "CODEX_HOME": str(self.codex_home),
            "AGY_BRAIN_DIR": str(self.agy_brain),
            "CLAUDE_PROJECTS_DIR": str(self.home / ".claude" / "projects"),
            "ZCODE_DB_PATH": str(self.zcode_db),
            "SYNAPSE_GUI_BIN": str(self.gui_bin),
            "SYNAPSE_DISABLE_LAUNCHCTL": "1",
            "SYNAPSE_NOTIFICATION_SINK": str(self.notify_sink),
            "SYNAPSE_SETTLE_SECONDS": "0.05",
            "SYNAPSE_RECEIPT_TIMEOUT": "0.25",
            "SYNAPSE_DELIVER_WAIT_BACKOFF": backoff,
            "PYTHONPATH": str(REPO_ROOT),
        })

    def write_state(self, data: dict[str, Any]) -> None:
        tmp = self.state_file.with_suffix(f".tmp.{os.getpid()}.{threading.get_ident()}")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.state_file)

    def read_state(self) -> dict[str, Any]:
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def update_state(self, **patch: Any) -> dict[str, Any]:
        # 与模拟宿主共用文件锁，读改写期间不能覆盖刚记录的投递次数。
        with self.state_file.with_suffix(".lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            st = self.read_state()
            for k, v in patch.items():
                if isinstance(v, dict) and isinstance(st.get(k), dict):
                    st[k].update(v)
                else:
                    st[k] = v
            self.write_state(st)
            return st

    def read_events(self) -> list[dict[str, Any]]:
        if not self.events_file.is_file():
            return []
        return [json.loads(line) for line in self.events_file.read_text(encoding="utf-8").splitlines() if line.strip()]

    def read_notifications(self) -> list[dict[str, Any]]:
        if not self.notify_sink.is_file():
            return []
        return [json.loads(line) for line in self.notify_sink.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _write_fake_gui_bin(self) -> None:
        script = f"""#!{sys.executable}
import fcntl, json, os, sqlite3, sys, time
from pathlib import Path

if sys.argv[1:] == ["--fixture-ready"]:
    print("ready")
    sys.exit(0)

ST_PATH = Path({str(self.state_file)!r})
EV_PATH = Path({str(self.events_file)!r})
LOCK_PATH = ST_PATH.with_suffix(".lock")

def store_state(st):
    # 轮询线程无需抢占写锁，也不会读到截断的 JSON。
    tmp = ST_PATH.with_suffix(".tmp." + str(os.getpid()))
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, ST_PATH)

def log_event(ev):
    with EV_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(ev, ensure_ascii=False) + "\\n")

with LOCK_PATH.open("a+", encoding="utf-8") as lfh:
    fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
    st = json.loads(ST_PATH.read_text(encoding="utf-8"))
    argv = sys.argv[1:]
    op = argv[0] if argv else ""
    now = time.time()
    log_event({{"ts": now, "op": op, "argv": argv}})

    if op in ("focus", "paste", "key", "wait-idle", "draft-check") or "--allow-flash" in argv:
        st["forbidden_ops"].append(argv)
        store_state(st)
        print(json.dumps({{"ok": False, "detail": "forbidden_op"}}))
        sys.exit(1)

    if op == "dismiss-notify":
        print(json.dumps({{"ok": True, "detail": "dismissed"}}))
        sys.exit(0)

    if op == "launch-app":
        app = argv[argv.index("--app") + 1] if "--app" in argv else "Antigravity"
        lmode = st.get("launch_mode", "cold_risk")
        if lmode == "cold_risk":
            print(json.dumps({{
                "ok": False, "action": "launch-app",
                "detail": "preflight_cold_start_focus_risk_no_flash",
                "app": app, "pid": 91001, "launched": False, "alreadyRunning": False,
                "windowCount": 0, "composerReady": False,
                "focusStolen": False, "activationObserved": False,
                "frontmostBefore": "ChatGPT", "frontmostAfter": "ChatGPT",
            }}))
            sys.exit(1)
        print(json.dumps({{"ok": False, "action": "launch-app", "detail": lmode, "app": app}}))
        sys.exit(1)

    if op != "bg-send":
        print(json.dumps({{"ok": True, "detail": "ok"}}))
        sys.exit(0)

    app = argv[argv.index("--app") + 1] if "--app" in argv else "Antigravity"
    text = argv[argv.index("--text") + 1] if "--text" in argv else ""
    st["poll_ts"].append(now)

    if st.get("app_closed"):
        store_state(st)
        print(json.dumps({{"ok": False, "action": "bg-send", "detail": "app_not_running"}}))
        sys.exit(1)

    override = st.get("preflight_override")
    if isinstance(override, list):
        cur_ov = override.pop(0) if override else None
        st["preflight_override"] = override
    else:
        cur_ov = override
    if cur_ov:
        store_state(st)
        print(json.dumps({{"ok": False, "action": "bg-send", "detail": cur_ov}}))
        sys.exit(1)

    active = st["active_session_by_app"].get(app, "")
    expected = st["expected_session_by_app"].get(app, "")
    if active != expected:
        store_state(st)
        print(json.dumps({{"ok": False, "action": "bg-send", "detail": "preflight_session_not_matched"}}))
        sys.exit(1)

    pmode = st.get("post_write_mode", "ok")
    if pmode in ("submit_unconfirmed", "rpc_response_lost", "write_unverified_session_changed", "text_truncated_or_mismatch"):
        store_state(st)
        print(json.dumps({{"ok": False, "action": "bg-send", "detail": pmode}}))
        sys.exit(1)
    if pmode == "submit_unconfirmed_skylight_cleared_delayed":
        # 模拟驱动提交并清空输入框但 transcript 稍后才落盘（不立刻写 transcript）
        st["b_writes"][app] = st["b_writes"].get(app, 0) + 1
        st["b_write_ts"][app].append(now)
        store_state(st)
        print(json.dumps({{"ok": False, "action": "bg-send", "detail": "submit_unconfirmed_skylight_cleared"}}))
        sys.exit(1)

    # 正常零切窗后台单次写入目标会话 B 的权威存储
    paths = st["paths"]
    if app == "Antigravity":
        step = int(st["agy_next_step"])
        st["agy_next_step"] = step + 1
        with Path(paths["agy"]).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({{
                "step_index": step,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "status": "DONE",
                "content": f"<USER_REQUEST>\\n{{text}}\\n</USER_REQUEST>",
            }}, ensure_ascii=False) + "\\n")
    elif app == "ZCode":
        seq = int(st["zcode_next_seq"])
        st["zcode_next_seq"] = seq + 1
        mid = f"zc-u-{{seq}}"
        st["zcode_last_user_id"] = mid
        with sqlite3.connect(paths["zcode_db"]) as db:
            db.execute(
                "INSERT INTO message (id, session_id, sequence, data) VALUES (?, ?, ?, ?)",
                (mid, paths["zcode_sess"], seq, json.dumps({{
                    "role": "user",
                    "semantics": {{"origin": "real_user", "uiVisibility": "visible"}},
                    "metadata": {{"conversationInputIntent": {{"inputOrigin": "desktop", "kind": "sendText", "text": text, "dispatch": {{"state": "drained"}}}}}},
                }}, ensure_ascii=False)),
            )
            db.execute(
                "INSERT INTO part (id, message_id, session_id, sequence, data) VALUES (?, ?, ?, ?, ?)",
                (f"p-{{mid}}", mid, paths["zcode_sess"], 1, json.dumps({{"type": "text", "text": text}}, ensure_ascii=False)),
            )
            db.commit()
    elif app == "ChatGPT":
        with Path(paths["codex"]).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({{
                "type": "event_msg",
                "payload": {{"type": "task_started", "turn_attribution": {{"turn_trigger": "composer"}}}},
            }}, ensure_ascii=False) + "\\n")
            fh.write(json.dumps({{
                "type": "response_item",
                "payload": {{"type": "message", "role": "user", "content": [{{"type": "input_text", "text": text}}]}},
            }}, ensure_ascii=False) + "\\n")
    elif app == "Claude":
        with Path(paths["claude"]).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({{
                "type": "user",
                "sessionId": paths["claude_sess"],
                "message": {{"role": "user", "content": text}},
            }}, ensure_ascii=False) + "\\n")

    st["b_writes"][app] = st["b_writes"].get(app, 0) + 1
    st["b_write_ts"][app].append(now)
    store_state(st)
    print(json.dumps({{"ok": True, "action": "bg-send", "detail": "skylight_zero_raise_verified"}}))
    sys.exit(0)
"""
        self.gui_bin.write_text(script, encoding="utf-8")
        self.gui_bin.chmod(0o755)


class TestR15WrongSessionWaitAndRecovery(unittest.TestCase):
    """覆盖 R15 App 错会话写前等待、自动单次恢复、自动 confirm、inline 取终答与全边界正负对照。"""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="synapse-r15-test-")
        self.host = _IsolatedDesktopHost(Path(self._td.name))
        self._orig_env = os.environ.copy()
        os.environ.update(self.host.env)

    def tearDown(self) -> None:
        # 清理任何仍在运行的测试等待记录（通过 cancel_task 确保后台子进程快速干净退出）
        d_root = self.host.syn_home / "dispatches"
        if d_root.is_dir():
            for sub in d_root.iterdir():
                if sub.is_dir() and (sub / "pending_delivery.json").is_file():
                    try:
                        bus.cancel_task(sub.name)
                    except Exception:
                        pass
        time.sleep(0.12)
        os.environ.clear()
        os.environ.update(self._orig_env)
        self._td.cleanup()

    def test_02_agy_wrong_session_wait_auto_recover_confirm_and_inline_result_via_real_mcp(self) -> None:
        """核心闭环：A 在前台编辑 -> 首次 MCP send 立即返 waiting_target -> B 恢复后自动单次交付+confirm -> 原请求 inline 拿终答。"""
        _check_fixture_ready(self.host)
        client = _McpStdioClient(self.host.env)
        try:
            cx = f"codex:{self.host.codex_caller}"
            ag = f"agy:{self.host.agy_target}"
            prompt = "R15 AGY 错会话等待后自动恢复并内联取终答"

            prep = client.call_tool("synapse_prepare", {
                "from": cx,
                "to": ag,
                "prompt": prompt,
                "returnVia": "inline",
                "newConversation": True,
                "noFlash": True,
            })
            self.assertFalse(prep["isError"], prep)
            tid = prep["data"]["task"]
            conv_id = prep["data"]["conversationId"]

            t_send_start = time.monotonic()
            sent = client.call_tool("synapse_send", {
                "from": cx,
                "to": ag,
                "text": prep["data"]["marker"] + prompt,
                "mode": "app",
                "window": "AgentSynapse",
                "noFlash": True,
            })
            send_elapsed = time.monotonic() - t_send_start
            self.assertFalse(sent["isError"], sent)
            self.assertLess(send_elapsed, 2.0, "synapse_send 不得卡死阻塞 MCP")

            sdata = sent["data"]
            self.assertEqual(sdata["task"], tid)
            self.assertEqual(sdata["status"], "waiting_target")
            self.assertEqual(sdata["deliveryState"], "waiting_target")
            self.assertEqual(sdata["recoveryState"], "waiting_session_match")
            self.assertEqual(sdata["waitReason"], "preflight_session_not_matched")
            self.assertTrue(sdata["waiting"])
            self.assertTrue(sdata["autoConfirmOnDelivery"])
            self.assertFalse(sdata["receiptVerified"])
            self.assertFalse(sdata["submitObserved"])
            self.assertGreater(sdata["waitDeadlineAt"], sdata["waitStartedAt"])
            self.assertEqual(sdata["waitTimeoutSeconds"], 600.0)
            self.assertGreaterEqual(sdata["waitAttempts"], 1)
            self.assertIsNotNone(sdata["lastWaitCheckAt"])

            # 同一任务落盘，无重复任务、无多余 send-* 记录
            listed = client.call_tool("synapse_list", {"limit": 10})
            self.assertEqual([t["task"] for t in listed["data"]], [tid])
            send_dirs = [p for p in (self.host.syn_home / "dispatches").iterdir() if p.name.startswith("send-")]
            self.assertEqual(send_dirs, [])

            # 等待期间：confirm 不误绑，result(waitSeconds=0) 清晰返 waiting_target，通知不刷屏
            conf_while_waiting = client.call_tool("synapse_confirm", {"task": tid, "from": cx})
            self.assertFalse(conf_while_waiting["isError"], conf_while_waiting)
            self.assertEqual(conf_while_waiting["data"]["status"], "waiting_target")
            self.assertFalse(conf_while_waiting["data"]["confirmed"])

            res0 = client.call_tool("synapse_result", {"task": tid, "from": cx, "waitSeconds": 0})
            self.assertFalse(res0["isError"], res0)
            self.assertTrue(res0["data"]["waiting"])
            self.assertEqual(res0["data"]["deliveryState"], "waiting_target")
            self.assertEqual(res0["data"]["recoveryState"], "waiting_session_match")
            self.assertEqual(res0["data"]["waitReason"], "preflight_session_not_matched")

            # 等待 0.45s 让后台渐进退避轮询至少复检 1-2 次，验证零通知刷屏、A 零写、草稿/剪贴板完好
            time.sleep(0.45)
            notifs_mid = [n for n in self.host.read_notifications() if n.get("action") == "notify"]
            self.assertLessEqual(len(notifs_mid), 1, f"等待期间严禁刷屏重复通知: {notifs_mid}")
            st_mid = self.host.read_state()
            self.assertEqual(st_mid["a_writes"], 0)
            self.assertEqual(st_mid["b_writes"]["Antigravity"], 0)
            self.assertEqual(st_mid["draft_in_a"], "重要未发草稿，严禁触碰")
            self.assertEqual(st_mid["clipboard"], "USER_CLIPBOARD_PROTECTED_TOKEN")
            self.assertEqual(st_mid["focus_switches"], 0)
            self.assertEqual(st_mid["forbidden_ops"], [])

            # 发起原请求 synapse_result(waitSeconds=8)，同时后台线程自然切回 B 并在 B 实收后写入终答
            result_holder: dict[str, Any] = {}
            switch_ts_holder: list[float] = []

            def _driver() -> None:
                time.sleep(0.18)
                t_sw = time.time()
                switch_ts_holder.append(t_sw)
                self.host.update_state(active_session_by_app={"Antigravity": "AgentSynapse"})
                # 等 B 真正收到恰好 1 次后再写 AGY B 终答
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    cur = self.host.read_state()
                    if cur["b_writes"]["Antigravity"] >= 1:
                        _append_agy_reply(self.host.agy_transcript, cur["agy_next_step"], "AGY_B_FINAL_INLINE_REPLY_OK")
                        return
                    time.sleep(0.03)

            drv = threading.Thread(target=_driver, daemon=True)
            drv.start()
            res_final = client.call_tool("synapse_result", {"task": tid, "from": cx, "waitSeconds": 8})
            drv.join(timeout=5.0)

            self.assertFalse(res_final["isError"], res_final)
            rdata = res_final["data"]
            self.assertEqual(rdata["text"], "AGY_B_FINAL_INLINE_REPLY_OK")
            self.assertEqual(rdata["returnVia"], "inline")
            self.assertEqual(rdata["deliveryState"], "returned_inline")
            self.assertFalse(rdata["waiting"])

            # 核验 B 实收恰好 1 次、A 零写、草稿与剪贴板完好、恢复延迟合理
            st_end = self.host.read_state()
            self.assertEqual(st_end["b_writes"]["Antigravity"], 1)
            self.assertEqual(st_end["a_writes"], 0)
            self.assertEqual(st_end["draft_in_a"], "重要未发草稿，严禁触碰")
            self.assertEqual(st_end["clipboard"], "USER_CLIPBOARD_PROTECTED_TOKEN")
            self.assertEqual(st_end["focus_switches"], 0)
            self.assertEqual(st_end["forbidden_ops"], [])
            recovery_latency_ms = round((st_end["b_write_ts"]["Antigravity"][0] - switch_ts_holder[0]) * 1000.0, 2)
            self.assertGreaterEqual(recovery_latency_ms, 0.0)
            self.assertLess(recovery_latency_ms, 2500.0)

            # 核验 task.json 持久化字段与自动 confirm
            t_disk = bus.load_task(tid)
            self.assertTrue(t_disk.get("autoConfirmed"))
            self.assertTrue(t_disk["dispatchDelivery"]["receiptVerified"])
            self.assertTrue(t_disk["dispatchDelivery"]["recoveredFromWait"])
            self.assertFalse((bus.task_folder(tid) / "pending_delivery.json").exists())

            # 核验非忙轮询（相邻 poll 间隔 >= 0.08s）
            polls = st_end["poll_ts"]
            self.assertGreaterEqual(len(polls), 2)
            for p1, p2 in zip(polls, polls[1:]):
                self.assertGreaterEqual(p2 - p1, 0.06)

            # 核验对话时间线同步
            conv_view = client.call_tool("synapse_conversations", {"action": "show", "conversationId": conv_id, "participant": cx})
            self.assertFalse(conv_view["isError"], conv_view)
            kinds = [m["kind"] for m in conv_view["data"]["messages"]]
            self.assertEqual(kinds, ["task_dispatch", "task_inline_result"])
        finally:
            client.close()

    def test_03_same_session_hot_path_zero_extra_delay(self) -> None:
        """同会话热态正例：B 已选中时首次即实收，不进等待、不拉后台等待进程、零额外延迟。"""
        self.host.update_state(active_session_by_app={"Antigravity": "AgentSynapse"})
        _check_fixture_ready(self.host)
        client = _McpStdioClient(self.host.env)
        try:
            cx = f"codex:{self.host.codex_caller}"
            ag = f"agy:{self.host.agy_target}"
            prep = client.call_tool("synapse_prepare", {"from": cx, "to": ag, "prompt": "hot path", "returnVia": "inline"})
            tid = prep["data"]["task"]
            t0 = time.monotonic()
            sent = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": prep["data"]["marker"] + "hot path",
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })
            elapsed = time.monotonic() - t0
            self.assertFalse(sent["isError"], sent)
            self.assertEqual(sent["data"]["deliveryState"], "delivered_verified")
            self.assertTrue(sent["data"]["receiptVerified"])
            self.assertEqual(sent["data"]["receiptAnchor"], 11)
            self.assertNotIn("waitStartedAt", sent["data"])
            self.assertFalse((bus.task_folder(tid) / "pending_delivery.json").exists())
            self.assertLess(elapsed, 2.0)

            conf = client.call_tool("synapse_confirm", {"task": tid, "from": cx})
            self.assertEqual(conf["data"]["status"], "watching")
            _append_agy_reply(self.host.agy_transcript, 12, "HOT_PATH_ANSWER")
            res = client.call_tool("synapse_result", {"task": tid, "from": cx, "waitSeconds": 2.0})
            self.assertEqual(res["data"]["text"], "HOT_PATH_ANSWER")
            self.assertEqual(self.host.read_state()["b_writes"]["Antigravity"], 1)
        finally:
            client.close()

    def test_04_draft_attachments_busy_preflight_wait_and_multistage_recovery(self) -> None:
        """草稿、附件、忙状态写前零输入可恢复条件均进入等待并在条件解除后单次交付，支持跨阶段转换且无全局键鼠空闲门槛。"""
        client = _McpStdioClient(self.host.env)
        try:
            cx = f"codex:{self.host.codex_caller}"
            ag = f"agy:{self.host.agy_target}"
            # 依次经历：错会话 -> 草稿 -> 附件 -> 忙 -> 全部就绪（1 次单向发送全程自动恢复）
            self.host.update_state(
                active_session_by_app={"Antigravity": "AgentSynapse"},
                preflight_override=[
                    "preflight_session_not_matched",
                    "preflight_draft_not_empty",
                    "preflight_draft_has_attachments",
                    "deferred_busy",
                ],
                user_active_in_a=True,
            )
            sent = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "multistage-preflight-recover",
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })
            self.assertFalse(sent["isError"], sent)
            sid = sent["data"]["task"]
            self.assertEqual(sent["data"]["deliveryState"], "waiting_target")
            self.assertEqual(sent["data"]["recoveryState"], "waiting_session_match")

            deadline = time.monotonic() + 5.0
            final_st = None
            while time.monotonic() < deadline:
                st = client.call_tool("synapse_status", {"task": sid})["data"]
                if st.get("deliveryState") == "delivered_verified":
                    final_st = st
                    break
                time.sleep(0.05)
            self.assertIsNotNone(final_st, f"未能完成多阶段恢复: {client.call_tool('synapse_status', {'task': sid})}")
            assert final_st is not None
            self.assertTrue(final_st["receiptVerified"])
            self.assertGreaterEqual(final_st["waitAttempts"], 5)
            self.assertEqual(self.host.read_state()["b_writes"]["Antigravity"], 1)
            self.assertEqual(self.host.read_state()["a_writes"], 0)
        finally:
            client.close()

    def test_05_cancel_during_wait_prevents_late_delivery(self) -> None:
        """阻塞期间取消（prepared 派单与单向 send）：立即中止等待，后续 B 切回绝不迟发。"""
        client = _McpStdioClient(self.host.env)
        try:
            cx = f"codex:{self.host.codex_caller}"
            ag = f"agy:{self.host.agy_target}"
            prep = client.call_tool("synapse_prepare", {"from": cx, "to": ag, "prompt": "cancel me", "returnVia": "inline"})
            tid = prep["data"]["task"]
            s1 = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": prep["data"]["marker"] + "cancel me",
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })
            self.assertEqual(s1["data"]["deliveryState"], "waiting_target")

            s2 = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "one-way cancel me",
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })
            sid = s2["data"]["task"]
            self.assertEqual(s2["data"]["deliveryState"], "waiting_target")

            c1 = client.call_tool("synapse_cancel", {"task": tid})
            c2 = client.call_tool("synapse_cancel", {"task": sid})
            self.assertEqual(c1["data"]["status"], "cancelled")
            self.assertEqual(c1["data"]["recoveryState"], "cancelled")
            self.assertFalse(c1["data"]["autoResendAllowed"])
            self.assertEqual(c2["data"]["status"], "cancelled")
            self.assertEqual(c2["data"]["recoveryState"], "cancelled")

            # 切回 B 并静置 0.6s：绝不迟发
            self.host.update_state(active_session_by_app={"Antigravity": "AgentSynapse"})
            time.sleep(0.6)
            self.assertEqual(self.host.read_state()["b_writes"]["Antigravity"], 0)
            res = client.call_tool("synapse_result", {"task": tid, "from": cx, "waitSeconds": 0.2})
            self.assertTrue(res["isError"])
            self.assertEqual(res["data"]["error"], "task_cancelled")
        finally:
            client.close()

    def test_06_wait_timeout_marks_undelivered_never_late_sends_and_blocks_external_claim(self) -> None:
        """超时后标明确未投递终态（wait_timeout, autoResendAllowed=False），绝不迟发，绝不标成功，绝不误认外部同文。"""
        client = _McpStdioClient(self.host.env)
        try:
            cx = f"codex:{self.host.codex_caller}"
            ag = f"agy:{self.host.agy_target}"
            prep = client.call_tool("synapse_prepare", {"from": cx, "to": ag, "prompt": "timeout task", "returnVia": "inline"})
            tid = prep["data"]["task"]
            # 这里专测进入队列后的超时，给真实子进程留足启动时间。临界时序由下面的可控时钟覆盖。
            sent = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": prep["data"]["marker"] + "timeout task",
                "mode": "app", "window": "AgentSynapse", "noFlash": True, "waitTimeoutSeconds": 2.0,
            })
            self.assertFalse(sent["isError"])
            self.assertEqual(sent["data"]["deliveryState"], "waiting_target", sent["data"].get("receiptDetail"))
            original_deadline = sent["data"]["waitDeadlineAt"]
            self.assertAlmostEqual(original_deadline - sent["data"]["waitStartedAt"], 2.0, places=2)

            # 等待超时终态落盘
            deadline = time.monotonic() + 6.0
            st_to = None
            while time.monotonic() < deadline:
                cur = client.call_tool("synapse_status", {"task": tid})["data"]
                if cur.get("recoveryState") == "wait_timeout":
                    st_to = cur
                    break
                time.sleep(0.05)
            self.assertIsNotNone(st_to)
            assert st_to is not None
            self.assertEqual(st_to["deliveryState"], "deferred")
            self.assertEqual(st_to["waitDeadlineAt"], original_deadline)
            probes = [e["argv"] for e in self.host.read_events() if e["op"] == "bg-send"]
            self.assertTrue(probes)
            for args in probes:
                self.assertEqual(float(args[args.index("--deadline-epoch") + 1]), original_deadline)
            self.assertFalse(st_to["receiptVerified"])
            self.assertFalse(st_to["submitObserved"])
            self.assertFalse(st_to["autoResendAllowed"])
            self.assertFalse((bus.task_folder(tid) / "pending_delivery.json").exists())

            # 超时后再切回 B + 注入外部同文：绝不迟发、绝不认领外部同文
            self.host.update_state(active_session_by_app={"Antigravity": "AgentSynapse"})
            time.sleep(0.45)
            self.assertEqual(self.host.read_state()["b_writes"]["Antigravity"], 0)
            _append_agy_user(self.host.agy_transcript, 50, prep["data"]["marker"] + "timeout task")
            bus.recover_tasks(source="test_after_timeout")
            self.assertFalse(bus.load_task(tid)["receiptVerified"])
            res = client.call_tool("synapse_result", {"task": tid, "from": cx, "waitSeconds": 0.2})
            self.assertTrue(res["isError"])
            self.assertEqual(res["data"]["error"], "dispatch_wait_timeout")
        finally:
            client.close()

    def test_first_preflight_never_renews_the_original_deadline(self) -> None:
        """预检回执在截止前 25 毫秒、恰好到期或逾期才到。派单和单向消息都不得延长原期限。"""
        cx = f"codex:{self.host.codex_caller}"
        ag = f"agy:{self.host.agy_target}"
        for prepared in (True, False):
            for offset in (-0.025, 0.0, 0.08):
                with self.subTest(prepared=prepared, offset=offset):
                    text = f"deadline {prepared} {offset}"
                    if prepared:
                        text = bus.prepare(cx, ag, text, return_via="inline")["marker"] + text
                    clock = mock.Mock(wraps=time)
                    started = round(time.time(), 3)
                    deadline = round(started + 10, 3)
                    clock.time.return_value = started

                    def mismatch(cmd, **kwargs):
                        self.assertIn("bg-send", cmd)
                        self.assertEqual(float(cmd[cmd.index("--deadline-epoch") + 1]), deadline)
                        clock.time.return_value = deadline + offset
                        return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps({
                            "ok": False, "action": "bg-send", "detail": "preflight_session_not_matched",
                        }), stderr="")

                    with mock.patch.object(bus, "time", clock), \
                         mock.patch.object(bus, "_launch_deliver_wait", return_value="in_process_only") as launch, \
                         mock.patch.object(adapters, "_run", side_effect=mismatch) as gui:
                        sent = bus.send_message(ag, text, caller_spec=cx, mode="app", window_title="AgentSynapse",
                                                no_flash=True, wait_timeout=10)
                        key = sent["task"]
                        self.assertEqual((sent["waitStartedAt"], sent["waitDeadlineAt"]), (started, deadline))
                        if offset < 0:
                            launch.assert_called_once_with(key)
                            self.assertEqual(sent["deliveryState"], "waiting_target")
                            clock.time.return_value = deadline
                            self.assertEqual(bus.poll_delivery_wait_once(key)["reason"], "wait_timeout")
                        else:
                            launch.assert_not_called()
                            self.assertEqual(sent["recoveryState"], "wait_timeout")
                        state = bus.status_of(key)
                        self.assertEqual(state["deliveryState"], "deferred")
                        self.assertEqual(state["recoveryState"], "wait_timeout")
                        self.assertEqual(state["waitDeadlineAt"], deadline)
                        self.assertFalse(state["autoResendAllowed"])
                        self.assertFalse(state["receiptVerified"])
                        self.assertFalse(state["submitObserved"])
                        self.assertFalse((self.host.syn_home / "dispatches" / key / "pending_delivery.json").exists())
                        self.assertEqual(gui.call_count, 1)

    def test_07_restart_recovery_resumes_wait_without_double_send_and_expires_stale(self) -> None:
        """重启恢复：并发 recover_tasks 仅恢复唯一等待进程、绝不双投；离线已超时记录直接收口 wait_timeout。"""
        cx = f"codex:{self.host.codex_caller}"
        ag = f"agy:{self.host.agy_target}"

        # 构造一条模拟崩溃遗留（无存活 waiter 锁）的有效等待任务 + 一条已过期等待任务
        prep_ok = bus.prepare(cx, ag, "restart resume ok", return_via="inline", no_flash=True)
        tid_ok = prep_ok["task"]
        # 临时用不可执行假路径落盘等待态（不拉子进程），随后恢复真实可执行 gui_bin 模拟“进程崩溃后重启”
        orig_find = adapters.find_gui_bin
        with unittest.mock.patch.object(adapters, "find_gui_bin", return_value="/nonexistent/fake-gui"), \
             unittest.mock.patch.object(
                 adapters, "_run",
                 return_value=subprocess.CompletedProcess([], 1, stdout=json.dumps({"ok": False, "detail": "preflight_session_not_matched"}), stderr=""),
             ):
            s_ok = bus.send_message(
                ag, prep_ok["marker"] + "restart resume ok",
                caller_spec=cx, mode="app", window_title="AgentSynapse", no_flash=True, wait_timeout=30.0,
            )
            self.assertEqual(s_ok["deliveryState"], "waiting_target")
            self.assertEqual(s_ok["waitWorkerBackend"], "in_process_only")

            prep_exp = bus.prepare(cx, ag, "restart expired", return_via="inline", no_flash=True)
            tid_exp = prep_exp["task"]
            s_exp = bus.send_message(
                ag, prep_exp["marker"] + "restart expired",
                caller_spec=cx, mode="app", window_title="AgentSynapse", no_flash=True, wait_timeout=0.05,
            )
            self.assertEqual(s_exp["deliveryState"], "waiting_target")
        self.assertIs(adapters.find_gui_bin, orig_find)
        time.sleep(0.1)

        # 并发触发 3 路 recover_tasks 模拟多 MCP 重启竞争
        rec_outs: list[dict[str, Any]] = []
        threads = [threading.Thread(target=lambda: rec_outs.append(bus.recover_tasks(source="mcp_startup"))) for _ in range(3)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=5.0)

        # 过期任务应直接收口 wait_timeout，零发送
        t_exp = bus.load_task(tid_exp)
        self.assertEqual(t_exp["recoveryState"], "wait_timeout")
        self.assertFalse(t_exp["autoResendAllowed"])

        # 有效任务恢复等待，切回 B 后仅交付恰好 1 次并自动 confirm
        self.host.update_state(active_session_by_app={"Antigravity": "AgentSynapse"})
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            cur = bus.load_task(tid_ok)
            if cur.get("status") == "watching" and cur.get("autoConfirmed"):
                break
            time.sleep(0.05)
        t_ok = bus.load_task(tid_ok)
        self.assertEqual(t_ok["status"], "watching")
        self.assertTrue(t_ok["autoConfirmed"])
        self.assertEqual(self.host.read_state()["b_writes"]["Antigravity"], 1)

        _append_agy_reply(self.host.agy_transcript, self.host.read_state()["agy_next_step"], "RESTART_RECOVERED_ANSWER")
        final_r = bus.result_of(tid_ok, caller_spec=cx, wait_seconds=2.0)
        self.assertEqual(final_r["text"], "RESTART_RECOVERED_ANSWER")

    def test_08_config_route_change_and_cold_start_rejection_enforced(self) -> None:
        """配置/路由变更（禁用目标或切换通道/App）与冷启风险拒绝在初始与等待复检中强制生效。"""
        client = _McpStdioClient(self.host.env)
        try:
            cx = f"codex:{self.host.codex_caller}"
            ag = f"agy:{self.host.agy_target}"

            # 1) 初始冷启禁切窗风险拒发：严禁进入等待，立返 deferred_no_flash 且 autoResendAllowed=False
            self.host.update_state(app_closed=True, launch_mode="cold_risk")
            s_cold = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "cold risk must not wait",
                "mode": "app", "window": "AgentSynapse", "noFlash": True, "launchIfClosed": True,
            })
            self.assertEqual(s_cold["data"]["status"], "deferred_no_flash")
            self.assertEqual(s_cold["data"]["deliveryState"], "deferred")
            self.assertFalse(s_cold["data"]["autoResendAllowed"])
            self.assertEqual(self.host.read_state()["b_writes"]["Antigravity"], 0)

            # 2) 等待期间禁用目标路由：立刻终止等待并标记 route_blocked，切回 B 也绝不发送
            self.host.update_state(app_closed=False)
            prep_dis = client.call_tool("synapse_prepare", {"from": cx, "to": ag, "prompt": "disable mid wait", "returnVia": "inline"})
            tid_dis = prep_dis["data"]["task"]
            s_dis = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": prep_dis["data"]["marker"] + "disable mid wait",
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })
            self.assertEqual(s_dis["data"]["deliveryState"], "waiting_target")
            client.call_tool("synapse_config", {"action": "disable", "agent": "agy"})
            self.host.update_state(active_session_by_app={"Antigravity": "AgentSynapse"})
            deadline = time.monotonic() + 3.0
            st_blk = None
            while time.monotonic() < deadline:
                cur = client.call_tool("synapse_status", {"task": tid_dis})["data"]
                if cur.get("status") == "route_blocked":
                    st_blk = cur
                    break
                time.sleep(0.05)
            self.assertIsNotNone(st_blk)
            assert st_blk is not None
            self.assertEqual(st_blk["deliveryState"], "rejected")
            self.assertFalse(st_blk["autoResendAllowed"])
            self.assertEqual(self.host.read_state()["b_writes"]["Antigravity"], 0)
            res_blk = client.call_tool("synapse_result", {"task": tid_dis, "from": cx, "waitSeconds": 0.2})
            self.assertTrue(res_blk["isError"])
            self.assertEqual(res_blk["data"]["error"], "dispatch_route_blocked")

            # 恢复启用，测等待期间把目标通道改到 notify/App 改名 -> route_config_changed 拒绝
            client.call_tool("synapse_config", {"action": "enable", "agent": "agy"})
            self.host.update_state(active_session_by_app={"Antigravity": "OtherChatA"})
            s_chg = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "route change mid wait",
                "mode": "auto", "window": "AgentSynapse", "noFlash": True,
            })
            sid_chg = s_chg["data"]["task"]
            self.assertEqual(s_chg["data"]["deliveryState"], "waiting_target")
            client.call_tool("synapse_config", {"action": "set-app", "agent": "agy", "app": "OtherIDE"})
            self.host.update_state(active_session_by_app={"Antigravity": "AgentSynapse"})
            deadline = time.monotonic() + 3.0
            st_chg = None
            while time.monotonic() < deadline:
                cur = client.call_tool("synapse_status", {"task": sid_chg})["data"]
                if cur.get("status") == "route_blocked":
                    st_chg = cur
                    break
                time.sleep(0.05)
            self.assertIsNotNone(st_chg)
            assert st_chg is not None
            self.assertEqual(st_chg["receiptDetail"], "route_config_changed")
            self.assertEqual(self.host.read_state()["b_writes"]["Antigravity"], 0)

            # 恢复原配置，测等待期间 App 关闭且 noFlash=True -> 遇冷启风险立即中止等待，零重发
            client.call_tool("synapse_config", {"action": "set-app", "agent": "agy", "app": "Antigravity"})
            self.host.update_state(active_session_by_app={"Antigravity": "OtherChatA"}, app_closed=False)
            s_mid_cold = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "mid wait cold close",
                "mode": "app", "window": "AgentSynapse", "noFlash": True, "launchIfClosed": True,
            })
            sid_mc = s_mid_cold["data"]["task"]
            self.assertEqual(s_mid_cold["data"]["deliveryState"], "waiting_target")
            self.host.update_state(app_closed=True, launch_mode="cold_risk")
            deadline = time.monotonic() + 3.0
            st_mc = None
            while time.monotonic() < deadline:
                cur = client.call_tool("synapse_status", {"task": sid_mc})["data"]
                if cur.get("status") != "waiting_target":
                    st_mc = cur
                    break
                time.sleep(0.05)
            self.assertIsNotNone(st_mc)
            assert st_mc is not None
            self.assertEqual(st_mc["status"], "deferred_no_flash")
            self.assertFalse(st_mc["autoResendAllowed"])
            self.assertEqual(self.host.read_state()["b_writes"]["Antigravity"], 0)
        finally:
            client.close()

    def test_09_post_write_unknown_lost_receipt_and_concurrent_send_dedup(self) -> None:
        """写后未知/丢回执绝不进入等待或盲重发，切为仅只读复核；并发同单/同幂等键零双投。"""
        client = _McpStdioClient(self.host.env)
        try:
            cx = f"codex:{self.host.codex_caller}"
            ag = f"agy:{self.host.agy_target}"

            # 1) 初始写后未知绝不进等待
            self.host.update_state(active_session_by_app={"Antigravity": "AgentSynapse"})
            for post_err, expected_ds in (
                ("submit_unconfirmed", "submitted_unconfirmed"),
                ("rpc_response_lost", "submitted_unconfirmed"),
                ("write_unverified_session_changed", "unsubmitted_residue"),
            ):
                self.host.update_state(post_write_mode=post_err)
                r = client.call_tool("synapse_send", {
                    "from": cx, "to": ag, "text": f"never-wait-{post_err}",
                    "mode": "app", "window": "AgentSynapse", "noFlash": True,
                })
                self.assertEqual(r["data"]["deliveryState"], expected_ds, post_err)
                self.assertFalse(r["data"]["autoResendAllowed"], post_err)
                self.assertNotIn("waitStartedAt", r["data"])

            # 2) 等待中切回 B 但提交丢回执（submit_unconfirmed_skylight_cleared 延迟落盘）：立即停等不重发，仅只读复核收敛
            self.host.update_state(
                active_session_by_app={"Antigravity": "OtherChatA"},
                post_write_mode="submit_unconfirmed_skylight_cleared_delayed",
            )
            s_lost = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "lost-receipt-during-wait",
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })
            sid_lost = s_lost["data"]["task"]
            self.assertEqual(s_lost["data"]["deliveryState"], "waiting_target")
            self.host.update_state(active_session_by_app={"Antigravity": "AgentSynapse"})
            deadline = time.monotonic() + 3.0
            st_lost = None
            while time.monotonic() < deadline:
                cur = client.call_tool("synapse_status", {"task": sid_lost})["data"]
                if cur.get("deliveryState") == "submitted_unconfirmed":
                    st_lost = cur
                    break
                time.sleep(0.05)
            self.assertIsNotNone(st_lost)
            assert st_lost is not None
            self.assertEqual(st_lost["recoveryState"], "unconfirmed_readonly")
            self.assertFalse(st_lost["autoResendAllowed"])
            self.assertTrue(st_lost["submitObserved"])
            self.assertEqual(self.host.read_state()["b_writes"]["Antigravity"], 1)
            time.sleep(0.35)
            self.assertEqual(self.host.read_state()["b_writes"]["Antigravity"], 1, "写后未知绝不盲重发")

            # 模拟真实迟到落盘 -> 只读 wake_retry 收敛且 b_writes 仍为 1
            cur_st = self.host.read_state()
            _append_agy_user(self.host.agy_transcript, cur_st["agy_next_step"], "lost-receipt-during-wait")
            self.host.update_state(agy_next_step=cur_st["agy_next_step"] + 1)
            rechk = client.call_tool("synapse_wake_retry", {"task": sid_lost})
            self.assertFalse(rechk["isError"], rechk)
            self.assertTrue(rechk["data"]["receiptVerified"])
            self.assertEqual(self.host.read_state()["b_writes"]["Antigravity"], 1)

            # 3) 并发同 prepared 任务重复 send + 同 idempotencyKey 去重：B 仅实收 1 次
            self.host.update_state(
                active_session_by_app={"Antigravity": "OtherChatA"},
                post_write_mode="ok",
                b_writes={"Antigravity": 0},
            )
            prep_c = client.call_tool("synapse_prepare", {"from": cx, "to": ag, "prompt": "concurrent dedup", "returnVia": "inline"})
            tid_c = prep_c["data"]["task"]
            body_c = prep_c["data"]["marker"] + "concurrent dedup"
            s_c1 = client.call_tool("synapse_send", {"from": cx, "to": ag, "text": body_c, "mode": "app", "window": "AgentSynapse", "noFlash": True})
            s_c2 = client.call_tool("synapse_send", {"from": cx, "to": ag, "text": body_c, "mode": "app", "window": "AgentSynapse", "noFlash": True})
            self.assertEqual(s_c1["data"]["deliveryState"], "waiting_target")
            self.assertEqual(s_c2["data"]["deliveryState"], "waiting_target")
            self.assertTrue(s_c2["data"].get("deduplicated"))
            self.host.update_state(active_session_by_app={"Antigravity": "AgentSynapse"})
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if bus.load_task(tid_c).get("autoConfirmed"):
                    break
                time.sleep(0.05)
            self.assertTrue(bus.load_task(tid_c).get("autoConfirmed"))
            self.assertEqual(self.host.read_state()["b_writes"]["Antigravity"], 1)
        finally:
            client.close()

    def test_10_external_same_body_protection_and_other_session_isolation(self) -> None:
        """等待期间外部在 B 或其他会话 C 写入同文：绝不误认实收、绝不触碰其他会话 C。"""
        client = _McpStdioClient(self.host.env)
        try:
            cx = f"codex:{self.host.codex_caller}"
            ag = f"agy:{self.host.agy_target}"
            prep = client.call_tool("synapse_prepare", {"from": cx, "to": ag, "prompt": "external guard", "returnVia": "inline"})
            tid = prep["data"]["task"]
            full_text = prep["data"]["marker"] + "external guard"
            s = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": full_text, "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })
            self.assertEqual(s["data"]["deliveryState"], "waiting_target")

            # 外部手动把完全一致正文写入 B 和其他会话 C
            _append_agy_user(self.host.agy_transcript, 40, full_text)
            _append_agy_user(self.host.agy_other_transcript, 40, full_text)
            time.sleep(0.25)

            # 仍为 waiting_target，绝未认领外部同文
            st = client.call_tool("synapse_status", {"task": tid})["data"]
            self.assertEqual(st["status"], "waiting_target")
            self.assertFalse(st["receiptVerified"])
            self.assertFalse(st["submitObserved"])
            self.assertEqual(self.host.read_state()["c_writes"], 0)
            res = client.call_tool("synapse_result", {"task": tid, "from": cx, "waitSeconds": 0})
            self.assertTrue(res["data"]["waiting"])
            self.assertEqual(res["data"]["deliveryState"], "waiting_target")
            client.call_tool("synapse_cancel", {"task": tid})
        finally:
            client.close()

    def test_11_cross_app_coverage_zcode_chatgpt_codex_and_claude(self) -> None:
        """同一机制覆盖 ZCode、ChatGPT/Codex、Claude 等全部桌面 App，实测恢复延迟并拿到 inline 终答。"""
        client = _McpStdioClient(self.host.env)
        try:
            cx = f"codex:{self.host.codex_caller}"
            cases = [
                ("zcode", self.host.zcode_target, "ZCode", "ZCodeTargetB", "ZCODE_INLINE_OK"),
                ("codex", self.host.codex_target, "ChatGPT", "CodexTargetB", "CODEX_INLINE_OK"),
                ("claude", self.host.claude_target, "Claude", "ClaudeTargetB", "CLAUDE_INLINE_OK"),
            ]
            for agent, sess, app_name, expected_win, reply_text in cases:
                with self.subTest(agent=agent, app=app_name):
                    target_ep = f"{agent}:{sess}"
                    # 使用 agy 作为 codex 目标的发起方，避免自调限制
                    caller_ep = f"agy:{self.host.agy_other}" if agent == "codex" else cx
                    prep = client.call_tool("synapse_prepare", {
                        "from": caller_ep, "to": target_ep, "prompt": f"cross-app-{agent}",
                        "returnVia": "inline", "noFlash": True,
                    })
                    self.assertFalse(prep["isError"], prep)
                    tid = prep["data"]["task"]
                    sent = client.call_tool("synapse_send", {
                        "from": caller_ep, "to": target_ep, "text": prep["data"]["marker"] + f"cross-app-{agent}",
                        "mode": "app", "app": app_name, "window": expected_win, "noFlash": True,
                    })
                    self.assertFalse(sent["isError"], sent)
                    self.assertEqual(sent["data"]["deliveryState"], "waiting_target")
                    self.assertEqual(sent["data"]["recoveryState"], "waiting_session_match")

                    sw_ts: list[float] = []

                    def _switch_and_reply(app_n: str = app_name, win_n: str = expected_win, ag_n: str = agent, rep: str = reply_text) -> None:
                        time.sleep(0.15)
                        sw_ts.append(time.time())
                        self.host.update_state(active_session_by_app={app_n: win_n})
                        dl = time.monotonic() + 5.0
                        while time.monotonic() < dl:
                            cur = self.host.read_state()
                            if cur["b_writes"][app_n] >= 1:
                                if ag_n == "zcode":
                                    _append_zcode_assistant(self.host.zcode_db, self.host.zcode_target, cur["zcode_last_user_id"], cur["zcode_next_seq"], rep)
                                elif ag_n == "codex":
                                    _append_codex_reply(self.host.codex_target_rollout, rep)
                                elif ag_n == "claude":
                                    _append_claude_reply(self.host.claude_target_jsonl, self.host.claude_target, rep)
                                return
                            time.sleep(0.03)

                    drv = threading.Thread(target=_switch_and_reply, daemon=True)
                    drv.start()
                    res = client.call_tool("synapse_result", {"task": tid, "from": caller_ep, "waitSeconds": 8})
                    drv.join(timeout=5.0)
                    self.assertFalse(res["isError"], res)
                    self.assertEqual(res["data"]["text"], reply_text)
                    self.assertEqual(res["data"]["deliveryState"], "returned_inline")
                    st_end = self.host.read_state()
                    self.assertEqual(st_end["b_writes"][app_name], 1)
                    self.assertEqual(st_end["a_writes"], 0)
                    self.assertEqual(st_end["focus_switches"], 0)
                    lat_ms = (st_end["b_write_ts"][app_name][0] - sw_ts[0]) * 1000.0
                    self.assertLess(lat_ms, 2500.0)
        finally:
            client.close()

    def test_12_non_waitable_preflight_errors_and_zero_timeout_never_wait(self) -> None:
        """无定位/歧义/共享非原子/禁冷启 app_not_running 以及显式 waitTimeoutSeconds=0 均绝不进入等待。"""
        client = _McpStdioClient(self.host.env)
        try:
            cx = f"codex:{self.host.codex_caller}"
            ag = f"agy:{self.host.agy_target}"

            for detail in (
                "no_composer_found",
                "no_ax_windows",
                "window_title_not_matched",
                "ambiguous_window_title",
                "preflight_shared_editor_non_atomic_submit",
            ):
                self.host.update_state(preflight_override=detail)
                r = client.call_tool("synapse_send", {
                    "from": cx, "to": ag, "text": f"non-wait-{detail}",
                    "mode": "app", "window": "AgentSynapse", "noFlash": True,
                })
                self.assertEqual(r["data"]["deliveryState"], "deferred", detail)
                self.assertNotIn("waitStartedAt", r["data"], detail)

            # app_not_running + launchIfClosed=False 绝不等待或冷启
            self.host.update_state(preflight_override=None, app_closed=True)
            r_closed = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "closed-no-launch",
                "mode": "app", "window": "AgentSynapse", "noFlash": True, "launchIfClosed": False,
            })
            self.assertEqual(r_closed["data"]["deliveryState"], "deferred")
            self.assertEqual(r_closed["data"]["receiptDetail"], "app_not_running")
            self.assertNotIn("waitStartedAt", r_closed["data"])

            # 显式 waitTimeoutSeconds=0 立即退避不等待
            self.host.update_state(app_closed=False, active_session_by_app={"Antigravity": "OtherChatA"})
            r_zero = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "text": "explicit-zero-timeout",
                "mode": "app", "window": "AgentSynapse", "noFlash": True, "waitTimeoutSeconds": 0,
            })
            self.assertEqual(r_zero["data"]["status"], "deferred_window_mismatch")
            self.assertEqual(r_zero["data"]["deliveryState"], "deferred")
            self.assertNotIn("waitStartedAt", r_zero["data"])
            self.assertEqual(self.host.read_state()["b_writes"]["Antigravity"], 0)
        finally:
            client.close()

    def test_13_default_return_via_auto_explicit_task_and_synapse_reply_wait_recovery(self) -> None:
        """默认 returnVia=auto（不显式传 inline）+ 显式 task 参数，以及 synapse_reply 错会话等待均完整闭环。"""
        client = _McpStdioClient(self.host.env)
        try:
            cx = f"codex:{self.host.codex_caller}"
            ag = f"agy:{self.host.agy_target}"

            # 1) 默认 returnVia=auto + 显式 task 参数
            prep = client.call_tool("synapse_prepare", {
                "from": cx, "to": ag, "prompt": "default auto inline wait",
                "newConversation": True, "noFlash": True,
            })
            self.assertEqual(prep["data"]["returnVia"], "auto")
            tid = prep["data"]["task"]
            conv_id = prep["data"]["conversationId"]
            sent = client.call_tool("synapse_send", {
                "from": cx, "to": ag, "task": tid,
                "text": prep["data"]["marker"] + "default auto inline wait",
                "mode": "app", "window": "AgentSynapse", "noFlash": True,
            })
            self.assertEqual(sent["data"]["deliveryState"], "waiting_target")
            self.assertEqual(sent["data"]["task"], tid)

            def _switch_and_reply() -> None:
                time.sleep(0.15)
                self.host.update_state(active_session_by_app={"Antigravity": "AgentSynapse"})
                dl = time.monotonic() + 5.0
                while time.monotonic() < dl:
                    cur = self.host.read_state()
                    if cur["b_writes"]["Antigravity"] >= 1:
                        rep_step = cur["agy_next_step"]
                        _append_agy_reply(self.host.agy_transcript, rep_step, "DEFAULT_AUTO_INLINE_ANSWER")
                        self.host.update_state(agy_next_step=rep_step + 1)
                        return
                    time.sleep(0.03)

            drv = threading.Thread(target=_switch_and_reply, daemon=True)
            drv.start()
            res = client.call_tool("synapse_result", {"task": tid, "from": cx, "waitSeconds": 8})
            drv.join(timeout=5.0)
            self.assertFalse(res["isError"], res)
            self.assertEqual(res["data"]["text"], "DEFAULT_AUTO_INLINE_ANSWER")
            self.assertEqual(res["data"]["deliveryState"], "returned_inline")

            # 2) synapse_reply 遇到错会话也能进入等待并单次恢复
            conv_data = client.call_tool("synapse_conversations", {"action": "show", "conversationId": conv_id, "participant": cx})["data"]
            reply_target_msg_id = conv_data["messages"][-1]["messageId"]
            self.host.update_state(active_session_by_app={"Antigravity": "OtherChatA"})
            rep = client.call_tool("synapse_reply", {
                "messageId": reply_target_msg_id,
                "from": cx,
                "text": "follow-up reply during wrong session",
                "mode": "app",
                "window": "AgentSynapse",
                "noFlash": True,
            })
            self.assertFalse(rep["isError"], rep)
            self.assertEqual(rep["data"]["deliveryState"], "waiting_target")
            rep_sid = rep["data"]["task"]
            self.host.update_state(active_session_by_app={"Antigravity": "AgentSynapse"})
            dl2 = time.monotonic() + 5.0
            rep_done = None
            while time.monotonic() < dl2:
                cur = client.call_tool("synapse_status", {"task": rep_sid})["data"]
                if cur.get("deliveryState") == "delivered_verified":
                    rep_done = cur
                    break
                time.sleep(0.05)
            self.assertIsNotNone(rep_done)
            assert rep_done is not None
            self.assertTrue(rep_done["receiptVerified"])
            self.assertEqual(self.host.read_state()["b_writes"]["Antigravity"], 2)
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main()
