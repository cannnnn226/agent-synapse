"""可插拔 Agent 适配器注册表：支持四家原生只读监听（6 态感知）与温和可见回传唤醒。"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Optional

from . import config as cfg_mod
from .protocol import Observation, digest

CODEX_QUEUE_RE = re.compile(r"Queued message ([0-9a-f-]{36}) for thread ([0-9a-f-]{36})\b", re.I)
ZCODE_ERRORS = {"failed", "error", "cancelled", "canceled", "aborted", "interrupted"}

DEFAULT_APPS = cfg_mod.BUILTIN_AGENT_APPS


def _run(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)


def find_gui_bin() -> Optional[str]:
    """定位原生 Swift 桌面引擎 synapse-gui。"""
    custom = os.environ.get("SYNAPSE_GUI_BIN")
    if custom and Path(custom).is_file():
        return custom
    repo_dist = Path(__file__).resolve().parent.parent / "dist/synapse-gui"
    for candidate in (
        str(repo_dist),
        "/Applications/AgentSynapse.app/Contents/MacOS/synapse-gui",
        shutil.which("synapse-gui"),
    ):
        if candidate and Path(candidate).is_file():
            return candidate
    return None


# MARK: - 目标监听适配器基类与注册表

class TargetAdapter:
    name: str = ""
    description: str = ""

    def baseline(self, session: str) -> dict[str, Any]:
        raise NotImplementedError

    def bind(self, task: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def observe(self, task: dict[str, Any]) -> Observation:
        raise NotImplementedError

    def watch_paths(self, task: dict[str, Any]) -> list[Path]:
        raise NotImplementedError


# MARK: - 1. ZCode 适配器（完全自包含只读 SQLite + WAL）

class ZCodeTargetAdapter(TargetAdapter):
    name = "zcode"
    description = "ZCode 桌面 App（只读 SQLite WAL 监听，6 态感知）"

    @staticmethod
    def db_path() -> Path:
        return Path(os.environ.get("ZCODE_DB_PATH") or Path.home() / ".zcode/cli/db/db.sqlite").expanduser().resolve()

    @contextmanager
    def _reader(self):
        db_file = self.db_path()
        if not db_file.is_file():
            raise ValueError("zcode_db_missing")
        with closing(sqlite3.connect(db_file.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
            db.execute("pragma query_only=on")
            db.execute("begin")
            yield db

    @staticmethod
    def _visible(data: dict[str, Any]) -> bool:
        return (
            data.get("semantics", {}).get("uiVisibility") == "visible"
            and not data.get("synthetic")
            and not data.get("ignored")
            and data.get("visibility") != "hidden"
        )

    @staticmethod
    def _parts(db: sqlite3.Connection, session: str, mid: str) -> list[dict[str, Any]]:
        rows = db.execute(
            "select data from part where session_id=? and message_id=? "
            "and json_extract(data,'$.type') in ('text','tool') order by sequence,id",
            (session, mid),
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            part = json.loads(row[0])
            if (
                not part.get("synthetic")
                and not part.get("ignored")
                and part.get("visibility") != "hidden"
                and part.get("semantics", {}).get("uiVisibility", "visible") == "visible"
            ):
                out.append(part)
        return out

    @staticmethod
    def _inputs(db: sqlite3.Connection, session: str, after: int):
        return db.execute(
            """
            select id,sequence,data from message where session_id=? and sequence>?
            and json_extract(data,'$.role')='user'
            and json_extract(data,'$.semantics.origin')='real_user'
            and coalesce(json_extract(data,'$.synthetic'),0)=0
            order by sequence
            """,
            (session, after),
        )

    def _matches(self, db: sqlite3.Connection, task: dict[str, Any], mid: str, data: dict[str, Any]) -> bool:
        if not self._visible(data):
            return False
        intent = data.get("metadata", {}).get("conversationInputIntent") or {}
        if (
            intent.get("inputOrigin") != "desktop"
            or intent.get("kind") != "sendText"
            or intent.get("dispatch", {}).get("state") != "drained"
            or intent.get("attachments")
        ):
            return False
        items = self._parts(db, task["targetSession"], mid)
        if len(items) != 1 or items[0].get("type") != "text":
            return False
        text = items[0].get("text")
        return (
            isinstance(text, str)
            and text == intent.get("text")
            and text.startswith(task["marker"])
            and digest(text) == task["sha256"]
        )

    def baseline(self, session: str) -> dict[str, Any]:
        with self._reader() as db:
            row = db.execute(
                "select time_archived from session where id=? and time_deleted is null and parent_id is null",
                (session,),
            ).fetchone()
            if not row:
                raise ValueError("invalid_zcode_session")
            if row[0] is not None:
                raise ValueError("zcode_session_archived")
            seq = db.execute("select coalesce(max(sequence),0) from message where session_id=?", (session,)).fetchone()[0]
        return {"sequence": seq}

    def bind(self, task: dict[str, Any]) -> dict[str, Any]:
        with self._reader() as db:
            found = [
                (mid, seq)
                for mid, seq, raw in self._inputs(db, task["targetSession"], task["baseline"]["sequence"])
                if self._matches(db, task, mid, json.loads(raw))
            ]
        if len(found) != 1:
            raise ValueError("missing_or_ambiguous_dispatch")
        return {"message": found[0][0], "anchor": found[0][1]}

    def observe(self, task: dict[str, Any]) -> Observation:
        anchor = task["binding"]["anchor"]
        msg_id = task["binding"]["message"]
        session = task["targetSession"]
        with self._reader() as db:
            prompts = self._inputs(db, session, anchor - 1)
            first = prompts.fetchone()
            if not first or first[:2] != (msg_id, anchor) or not self._matches(db, task, first[0], json.loads(first[2])):
                return Observation("interrupted", anchor)
            next_prompt = prompts.fetchone()
            upper = next_prompt[1] if next_prompt else 2**62
            row = db.execute(
                """
                select id,sequence,data from message where session_id=? and sequence>? and sequence<?
                and json_extract(data,'$.role')='assistant' and json_extract(data,'$.parentID')=?
                and coalesce(json_extract(data,'$.synthetic'),0)=0
                and coalesce(json_extract(data,'$.ignored'),0)=0
                and json_extract(data,'$.semantics.uiVisibility')='visible'
                order by sequence desc limit 1
                """,
                (session, anchor, upper, msg_id),
            ).fetchone()
            if row:
                mid, seq, raw = row
                data = json.loads(raw)
                finish = data.get("finish")
                items = self._parts(db, session, mid)
                if self._visible(data) and data.get("time", {}).get("completed") and finish != "stream_recovery_discarded":
                    if all(p["type"] != "tool" for p in items):
                        if data.get("error") or finish in ZCODE_ERRORS:
                            return Observation("error", seq)
                        text = "\n".join(p["text"] for p in items if p["type"] == "text" and isinstance(p.get("text"), str)).strip()
                        if finish in {"completed", "stop"} and text:
                            return Observation("stop", seq, text)
                if next_prompt:
                    return Observation("interrupted", anchor)
                return Observation("working", seq)
            if next_prompt:
                return Observation("interrupted", anchor)
            return Observation("pending", anchor)

    def watch_paths(self, task: dict[str, Any]) -> list[Path]:
        db = self.db_path()
        return [db.parent, db, Path(str(db) + "-wal")]


# MARK: - 2. Antigravity (AGY) 适配器（只读 transcript_full.jsonl）

class AGYTargetAdapter(TargetAdapter):
    name = "agy"
    description = "Antigravity 桌面 App / CLI（只读 transcript_full.jsonl 监听）"

    @staticmethod
    def brain_dir() -> Path:
        return Path(os.environ.get("AGY_BRAIN_DIR") or Path.home() / ".gemini/antigravity/brain").expanduser().resolve()

    def _transcript_path(self, session: str) -> Path:
        root = self.brain_dir()
        path = (root / session / ".system_generated/logs/transcript_full.jsonl").resolve()
        if not str(path).startswith(str(root) + os.sep):
            raise ValueError("invalid_agy_path")
        return path

    @staticmethod
    def _extract_user_request(row: dict[str, Any]) -> Optional[str]:
        if (row.get("type"), row.get("source")) != ("USER_INPUT", "USER_EXPLICIT"):
            return None
        if row.get("status") != "DONE" or row.get("media") or row.get("error"):
            return None
        body = (row.get("content") or "").strip()
        if body.count("<USER_REQUEST>") != 1 or body.count("</USER_REQUEST>") != 1:
            return None
        if not body.startswith("<USER_REQUEST>"):
            return None
        return body[len("<USER_REQUEST>"):].split("</USER_REQUEST>", 1)[0].strip()

    @staticmethod
    def _read_rows(path: Path) -> list[dict[str, Any]]:
        if not path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        with path.open("r", encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue
                try:
                    rows.append(json.loads(s))
                except json.JSONDecodeError:
                    break
        return rows

    def baseline(self, session: str) -> dict[str, Any]:
        if not (self.brain_dir() / session).is_dir():
            raise ValueError("invalid_agy_session")
        path = self._transcript_path(session)
        rows = self._read_rows(path)
        max_step = max((r.get("step_index", -1) for r in rows if isinstance(r.get("step_index"), int)), default=-1)
        return {"step": max_step, "transcript": str(path)}

    def bind(self, task: dict[str, Any]) -> dict[str, Any]:
        path = self._transcript_path(task["targetSession"])
        after = task["baseline"]["step"]
        marker = task["marker"].strip()
        expected = task["sha256"]
        matches: list[int] = []
        for row in self._read_rows(path):
            step = row.get("step_index")
            if not isinstance(step, int) or step <= after:
                continue
            text = self._extract_user_request(row)
            if text and text.startswith(marker) and digest(text) == expected:
                matches.append(step)
        if len(matches) != 1:
            raise ValueError("missing_or_ambiguous_dispatch")
        return {"anchor": matches[0], "transcript": str(path)}

    def observe(self, task: dict[str, Any]) -> Observation:
        path = self._transcript_path(task["targetSession"])
        anchor = task["binding"]["anchor"]
        marker = task["marker"].strip()
        expected = task["sha256"]
        rows = self._read_rows(path)

        found_anchor = False
        saw_activity = False
        last_step = anchor
        final_step: Optional[int] = None
        final_text = ""
        error_step: Optional[int] = None

        for row in rows:
            step = row.get("step_index")
            if not isinstance(step, int):
                continue
            if step == anchor:
                text = self._extract_user_request(row)
                if not text or not text.startswith(marker) or digest(text) != expected:
                    return Observation("interrupted", anchor)
                found_anchor = True
                continue
            if not found_anchor or step < anchor:
                continue
            if row.get("type") == "USER_INPUT" and row.get("source") == "USER_EXPLICIT":
                if final_step is not None:
                    return Observation("stop", final_step, final_text)
                if error_step is not None:
                    return Observation("error", error_step)
                return Observation("interrupted", anchor)
            saw_activity = True
            last_step = step
            if (row.get("type"), row.get("source")) == ("PLANNER_RESPONSE", "MODEL"):
                if row.get("error"):
                    error_step = step
                    final_step = None
                    final_text = ""
                elif row.get("status") == "DONE" and not row.get("tool_calls"):
                    body = (row.get("content") or "").strip()
                    if body:
                        final_step = step
                        final_text = body
                else:
                    final_step = None
                    final_text = ""

        if not found_anchor:
            return Observation("interrupted", anchor)
        if final_step is not None:
            return Observation("stop", final_step, final_text)
        if error_step is not None:
            return Observation("error", error_step)
        return Observation("working" if saw_activity else "pending", last_step)

    def watch_paths(self, task: dict[str, Any]) -> list[Path]:
        path = self._transcript_path(task["targetSession"])
        return [path.parent, path]


# MARK: - 3. Codex 适配器（只读 state_5.sqlite + rollout.jsonl）

class CodexTargetAdapter(TargetAdapter):
    name = "codex"
    description = "Codex Desktop App / CLI（只读 state_5.sqlite + rollout.jsonl 监听）"

    @staticmethod
    def codex_home() -> Path:
        return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()

    def _rollout_path(self, thread_id: str) -> Path:
        db_path = self.codex_home() / "state_5.sqlite"
        if not db_path.is_file():
            raise ValueError("codex_state_missing")
        with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
            db.execute("pragma query_only=on")
            row = db.execute("select rollout_path from threads where id=?", (thread_id,)).fetchone()
        if not row or not row[0]:
            raise ValueError("invalid_codex_thread")
        return Path(row[0]).expanduser().resolve()

    @staticmethod
    def _read_lines(path: Path) -> list[tuple[int, dict[str, Any]]]:
        if not path.is_file():
            return []
        out: list[tuple[int, dict[str, Any]]] = []
        with path.open("r", encoding="utf-8") as f:
            for idx, line in enumerate(f, 1):
                s = line.strip()
                if not s:
                    continue
                try:
                    out.append((idx, json.loads(s)))
                except json.JSONDecodeError:
                    break
        return out

    @staticmethod
    def _extract_message_text(payload: dict[str, Any], expected_role: str) -> Optional[str]:
        if payload.get("type") != "message" or payload.get("role") != expected_role:
            return None
        content = payload.get("content")
        if not isinstance(content, list):
            return None
        wanted = "input_text" if expected_role == "user" else "output_text"
        parts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == wanted]
        text = "\n".join(p for p in parts if isinstance(p, str)).strip()
        return text or None

    def baseline(self, session: str) -> dict[str, Any]:
        rollout = self._rollout_path(session)
        rows = self._read_lines(rollout)
        return {"line": rows[-1][0] if rows else 0, "rollout": str(rollout)}

    def bind(self, task: dict[str, Any]) -> dict[str, Any]:
        rollout = Path(task["baseline"]["rollout"])
        after = task["baseline"]["line"]
        marker = task["marker"].strip()
        expected = task["sha256"]
        matches: list[int] = []
        for line_no, obj in self._read_lines(rollout):
            if line_no <= after or obj.get("type") != "response_item":
                continue
            payload = obj.get("payload")
            if not isinstance(payload, dict):
                continue
            text = self._extract_message_text(payload, "user")
            if text and text.startswith(marker) and digest(text) == expected:
                matches.append(line_no)
        if len(matches) != 1:
            raise ValueError("missing_or_ambiguous_dispatch")
        return {"anchor": matches[0], "rollout": str(rollout)}

    def observe(self, task: dict[str, Any]) -> Observation:
        rollout = Path(task["binding"]["rollout"])
        anchor = task["binding"]["anchor"]
        marker = task["marker"].strip()
        expected = task["sha256"]
        rows = self._read_lines(rollout)

        found_anchor = False
        saw_activity = False
        last_line = anchor
        last_assistant_text = ""

        for line_no, obj in rows:
            if line_no == anchor:
                payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                text = self._extract_message_text(payload, "user")
                if not text or not text.startswith(marker) or digest(text) != expected:
                    return Observation("interrupted", anchor)
                found_anchor = True
                continue
            if not found_anchor or line_no < anchor:
                continue
            ev_type = obj.get("type")
            payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            if ev_type == "response_item":
                if payload.get("role") == "user" and payload.get("type") == "message":
                    return Observation("interrupted", anchor)
                saw_activity = True
                last_line = line_no
                if payload.get("role") == "assistant":
                    t = self._extract_message_text(payload, "assistant")
                    if t:
                        last_assistant_text = t
            elif ev_type == "event_msg":
                ptype = payload.get("type")
                if ptype == "task_started":
                    saw_activity = True
                    last_line = line_no
                elif ptype == "task_complete":
                    if payload.get("error"):
                        return Observation("error", line_no)
                    final = (payload.get("last_agent_message") or last_assistant_text or "").strip()
                    return Observation("stop", line_no, final) if final else Observation("error", line_no)
                elif ptype == "turn_aborted":
                    return Observation("interrupted", line_no)

        if not found_anchor:
            return Observation("interrupted", anchor)
        return Observation("working" if saw_activity else "pending", last_line)

    def watch_paths(self, task: dict[str, Any]) -> list[Path]:
        rollout = Path(task["binding"]["rollout"])
        return [rollout.parent, rollout]


# MARK: - 4. Claude Code 适配器（只读 ~/.claude/projects/*/<session>.jsonl）

class ClaudeTargetAdapter(TargetAdapter):
    name = "claude"
    description = "Claude Code CLI / 终端会话（只读 projects JSONL 监听）"

    @staticmethod
    def projects_dir() -> Path:
        return Path(os.environ.get("CLAUDE_PROJECTS_DIR") or Path.home() / ".claude/projects").expanduser().resolve()

    def _session_path(self, session: str) -> Path:
        root = self.projects_dir()
        if not root.is_dir():
            raise ValueError("claude_projects_missing")
        matches = list(root.glob(f"*/{session}.jsonl"))
        if len(matches) != 1:
            raise ValueError("invalid_claude_session")
        return matches[0].resolve()

    @staticmethod
    def _read_lines(path: Path) -> list[tuple[int, dict[str, Any]]]:
        if not path.is_file():
            return []
        out: list[tuple[int, dict[str, Any]]] = []
        with path.open("r", encoding="utf-8") as f:
            for idx, line in enumerate(f, 1):
                s = line.strip()
                if not s:
                    continue
                try:
                    out.append((idx, json.loads(s)))
                except json.JSONDecodeError:
                    break
        return out

    @staticmethod
    def _extract_text(row: dict[str, Any], expected_role: str) -> Optional[tuple[str, bool]]:
        msg = row.get("message") if isinstance(row.get("message"), dict) else row
        role = msg.get("role") or row.get("type")
        if role != expected_role:
            return None
        content = msg.get("content")
        if isinstance(content, str):
            text = content.strip()
            return (text, False) if text else None
        if isinstance(content, list):
            has_tool = any(isinstance(b, dict) and b.get("type") == "tool_use" for b in content)
            texts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
            text = "\n".join(t for t in texts if isinstance(t, str)).strip()
            return (text, has_tool)
        return None

    def baseline(self, session: str) -> dict[str, Any]:
        path = self._session_path(session)
        rows = self._read_lines(path)
        return {"line": rows[-1][0] if rows else 0, "jsonl": str(path)}

    def bind(self, task: dict[str, Any]) -> dict[str, Any]:
        path = Path(task["baseline"]["jsonl"])
        after = task["baseline"]["line"]
        marker = task["marker"].strip()
        expected = task["sha256"]
        matches: list[int] = []
        for line_no, obj in self._read_lines(path):
            if line_no <= after:
                continue
            extracted = self._extract_text(obj, "user")
            if extracted and not extracted[1]:
                text = extracted[0]
                if text.startswith(marker) and digest(text) == expected:
                    matches.append(line_no)
        if len(matches) != 1:
            raise ValueError("missing_or_ambiguous_dispatch")
        return {"anchor": matches[0], "jsonl": str(path)}

    def observe(self, task: dict[str, Any]) -> Observation:
        path = Path(task["binding"]["jsonl"])
        anchor = task["binding"]["anchor"]
        marker = task["marker"].strip()
        expected = task["sha256"]
        rows = self._read_lines(path)

        found_anchor = False
        saw_activity = False
        last_line = anchor
        final_line: Optional[int] = None
        final_text = ""

        for line_no, obj in rows:
            if line_no == anchor:
                extracted = self._extract_text(obj, "user")
                if not extracted or not extracted[0].startswith(marker) or digest(extracted[0]) != expected:
                    return Observation("interrupted", anchor)
                found_anchor = True
                continue
            if not found_anchor or line_no < anchor:
                continue
            u = self._extract_text(obj, "user")
            if u is not None:
                if final_line is not None:
                    return Observation("stop", final_line, final_text)
                return Observation("interrupted", anchor)
            a = self._extract_text(obj, "assistant")
            if a is not None:
                saw_activity = True
                last_line = line_no
                text, has_tool = a
                msg = obj.get("message") if isinstance(obj.get("message"), dict) else obj
                stop_reason = msg.get("stop_reason")
                if has_tool:
                    final_line = None
                    final_text = ""
                elif text and stop_reason in (None, "end_turn", "stop_sequence"):
                    final_line = line_no
                    final_text = text

        if not found_anchor:
            return Observation("interrupted", anchor)
        if final_line is not None:
            return Observation("stop", final_line, final_text)
        return Observation("working" if saw_activity else "pending", last_line)

    def watch_paths(self, task: dict[str, Any]) -> list[Path]:
        path = Path(task["binding"]["jsonl"])
        return [path.parent, path]


# MARK: - 可插拔适配器注册中心

class AdapterRegistry:
    def __init__(self) -> None:
        self._targets: dict[str, TargetAdapter] = {}

    def register(self, adapter: TargetAdapter) -> None:
        self._targets[adapter.name] = adapter

    def names(self) -> set[str]:
        return set(self._targets.keys())

    def get(self, name: str) -> TargetAdapter:
        if name not in self._targets:
            raise ValueError("unsupported_target_agent")
        return self._targets[name]

    def describe(self) -> list[dict[str, Any]]:
        user_cfg = cfg_mod.load_config()
        out: list[dict[str, Any]] = []
        for name in sorted(self._targets):
            a = self._targets[name]
            out.append({
                "agent": name,
                "description": a.description,
                "configuredWakeMode": user_cfg["agentWakeModes"].get(name, "auto"),
                "defaultWakeMode": resolve_wake_mode(name, "auto", None, cfg=user_cfg),
                "supportsCliWake": name in cfg_mod.CLI_CAPABLE_AGENTS,
                "defaultApp": cfg_mod.effective_app_name(name, cfg=user_cfg),
            })
        return out


REGISTRY = AdapterRegistry()
REGISTRY.register(ZCodeTargetAdapter())
REGISTRY.register(AGYTargetAdapter())
REGISTRY.register(CodexTargetAdapter())
REGISTRY.register(ClaudeTargetAdapter())


# MARK: - 温和可见回传唤醒器（键鼠空闲避让 + 草稿防覆盖）

def send_macos_notification(title: str, subtitle: str, body: str, task_id: Optional[str] = None) -> bool:
    # 优先经运行中的 AgentSynapse.app 原生 UNUserNotificationCenter 发送（自带 App 图标且支持点击直达会话）
    gui_bin = find_gui_bin()
    if gui_bin:
        cmd = [gui_bin, "notify", "--title", title, "--subtitle", subtitle, "--body", body]
        if task_id:
            cmd += ["--task", task_id]
        res = _run(cmd, timeout=6)
        if res.returncode == 0:
            try:
                info = json.loads(res.stdout)
                if info.get("ok"):
                    return True
            except json.JSONDecodeError:
                pass
    # 兜底：未安装/未运行 App 时使用系统原生 osascript（零权限 CLI 模式可用）
    script = (
        "on run argv\n"
        "display notification (item 3 of argv) with title (item 1 of argv) subtitle (item 2 of argv)\n"
        "end run"
    )
    return _run(["/usr/bin/osascript", "-e", script, title, subtitle, body], timeout=10).returncode == 0


def resolve_wake_mode(caller_agent: str, requested_mode: str, caller_app: Optional[str],
                      cfg: Optional[dict[str, Any]] = None) -> str:
    """按用户配置与显式参数解析实际唤醒渠道（app / codex_queue / cli / notify）。"""
    return cfg_mod.effective_wake_mode(caller_agent, requested_mode=requested_mode, caller_app=caller_app, cfg=cfg)


def _resolve_caller_session_title(agent: str, session_id: str) -> str:
    """只读反查发起方会话标题，供桌面回传精确校验，防止切换会话后误投。"""
    if not session_id:
        return ""
    try:
        if agent == "agy":
            brain = Path(os.environ.get("AGY_BRAIN_DIR") or Path.home() / ".gemini/antigravity/brain").expanduser()
            db_path = brain.parent / "conversation_summaries.db"
            if db_path.is_file():
                with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
                    row = conn.execute(
                        "SELECT title FROM conversation_summaries WHERE conversation_id = ? LIMIT 1",
                        (session_id,),
                    ).fetchone()
                    if row and isinstance(row[0], str) and row[0].strip():
                        return row[0].strip()
        elif agent == "zcode":
            db_path = ZCodeTargetAdapter.db_path()
            if db_path.is_file():
                with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
                    row = conn.execute(
                        "SELECT title FROM session WHERE id = ? LIMIT 1",
                        (session_id,),
                    ).fetchone()
                    if row and isinstance(row[0], str) and row[0].strip():
                        return row[0].strip()
        elif agent == "codex":
            codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
            db_path = codex_home / "state_5.sqlite"
            if db_path.is_file():
                with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
                    row = conn.execute(
                        "SELECT title FROM threads WHERE id = ? LIMIT 1",
                        (session_id,),
                    ).fetchone()
                    if row and isinstance(row[0], str) and row[0].strip():
                        return row[0].strip()
    except Exception:
        return ""
    return ""


def _sanitize_notify_title(raw: str, max_len: int = 22) -> str:
    """将外部会话标题清洗为简短单行，适合 macOS 通知副标题展示。"""
    if not raw:
        return ""
    for line in str(raw).replace("\r\n", "\n").splitlines():
        s = line.strip().lstrip("#").strip()
        if not s or s.lower().startswith("files mentioned by the user"):
            continue
        if len(s) > max_len:
            return s[: max_len - 1] + "…"
        return s
    return ""


def _format_notify_subtitle(task: dict[str, Any]) -> str:
    """生成带会话名称的通知副标题，如 `codex（客观评价…）→ agy（AgentSynapse）`。"""
    target_agent = str(task.get("targetAgent") or "").strip()
    caller_agent = str(task.get("callerAgent") or "").strip()
    target_title = _sanitize_notify_title(
        str(task.get("sessionTitle") or "")
        or _resolve_caller_session_title(target_agent, str(task.get("targetSession") or ""))
    )
    caller_title = _sanitize_notify_title(
        str(task.get("callerTitle") or "")
        or _resolve_caller_session_title(caller_agent, str(task.get("callerSession") or ""))
        or str(task.get("callerWindow") or "")
    )
    src = f"{target_agent}（{target_title}）" if target_title else target_agent
    dst = f"{caller_agent}（{caller_title}）" if caller_title else caller_agent
    return f"{src} → {dst}" if (src and dst) else (src or dst)


def wake_caller(task: dict[str, Any], message: str) -> dict[str, Any]:
    caller_agent = task["callerAgent"]
    caller_session = task["callerSession"]
    task_id = task.get("task")
    mode = resolve_wake_mode(caller_agent, task.get("wakeMode", "auto"), task.get("callerApp"))

    if mode == "notify":
        ok = send_macos_notification(
            "Agent Synapse 任务提醒",
            _format_notify_subtitle(task),
            message[:180],
            task_id=task_id,
        )
        return {"status": "notified" if ok else "not_queued", "wakeChannel": "notify"}

    if mode == "codex_queue":
        exe = shutil.which("codex")
        if not exe:
            return {"status": "not_queued", "wakeChannel": "codex_queue", "issue": "missing_codex"}
        if _run([exe, "app-server", "daemon", "start"], timeout=20).returncode != 0:
            return {"status": "not_queued", "wakeChannel": "codex_queue", "issue": "daemon_unavailable"}
        res = _run([exe, "queue", "--thread", caller_session, "--message", message, "--resume"], timeout=30)
        output = res.stdout + "\n" + res.stderr
        matches = CODEX_QUEUE_RE.findall(output)
        if len(matches) != 1 or matches[0][1] != caller_session:
            return {"status": "unknown", "wakeChannel": "codex_queue", "issue": "ambiguous_receipt"}
        queue_id = str(uuid.UUID(matches[0][0]))
        resume = (
            "active_writer" if "active writer" in output.lower()
            else "unconfirmed" if (res.returncode or res.stderr.strip() or "could not resume" in output.lower())
            else "requested"
        )
        return {"status": "queued", "wakeChannel": "codex_queue", "queueId": queue_id, "resume": resume}

    if mode == "cli":
        if caller_agent == "agy":
            exe = shutil.which("agy") or str(Path.home() / ".local/bin/agy")
            if not Path(exe).is_file():
                return {"status": "not_queued", "wakeChannel": "agy_cli", "issue": "missing_agy"}
            res = _run([exe, "--conversation", caller_session, "--print", message], timeout=60)
            return {"status": "woken" if res.returncode == 0 else "not_queued", "wakeChannel": "agy_cli", "returncode": res.returncode}
        if caller_agent == "claude":
            exe = shutil.which("claude")
            if not exe:
                return {"status": "not_queued", "wakeChannel": "claude_cli", "issue": "missing_claude"}
            res = _run([exe, "--resume", caller_session, "-p", message], timeout=60)
            return {"status": "woken" if res.returncode == 0 else "not_queued", "wakeChannel": "claude_cli", "returncode": res.returncode}
        return {"status": "not_queued", "wakeChannel": "cli", "issue": "cli_unsupported_for_caller"}

    if mode in ("app", "desktop", "tui"):
        gui_bin = find_gui_bin()
        is_tui = (mode == "tui")
        app_name = (
            cfg_mod.effective_terminal_name(caller_agent, task.get("callerApp"))
            if is_tui
            else cfg_mod.effective_app_name(caller_agent, task.get("callerApp"))
        )
        title_filter = task.get("callerWindow") or ""
        send_key = task.get("callerSendKey") or "return"
        min_idle = float(task.get("minIdleSeconds", 2.0))
        idle_timeout = float(task.get("idleTimeoutSeconds", 12.0))
        channel_name = "tui_terminal" if is_tui else "app"

        if not gui_bin or not app_name:
            ok_n = send_macos_notification(
                "Agent Synapse 回传",
                _format_notify_subtitle(task),
                message[:180],
                task_id=task_id,
            )
            return {
                "status": "notified" if ok_n else "not_queued",
                "wakeChannel": f"{channel_name}_fallback_notify",
                "issue": "missing_gui_bin_or_app" if ok_n else "notification_failed",
            }

        # 0. 非终端桌面 App 首选零抢焦点后台发送（AXManualAccessibility + bg-send）
        is_one_way_send = str(task.get("task") or "").startswith("send-")
        no_flash = bool(task.get("noFlash", False))
        retry_hint = (
            f"单向消息未写入 {app_name}，请切回目标会话查看"
            if is_one_way_send
            else f"已安全中止向 {app_name} 写入，防止误投，请运行 synapse result {task['task']}"
        )
        draft_hint = (
            f"已保留 {app_name} 草稿，单向消息未写入"
            if is_one_way_send
            else f"已保留 {app_name} 草稿，请运行 synapse result {task['task']}"
        )
        busy_hint = (
            f"未抢占 {app_name} 焦点，单向消息未写入"
            if is_one_way_send
            else f"未抢占 {app_name} 焦点，可运行 synapse result {task['task']}"
        )
        caller_session_title = ""
        bg_needs_flash = False
        if not is_tui and caller_session:
            caller_session_title = _resolve_caller_session_title(caller_agent, caller_session)
        session_tag = _sanitize_notify_title(caller_session_title or title_filter)
        if session_tag:
            retry_hint = f"[{session_tag}] {retry_hint}"
            draft_hint = f"[{session_tag}] {draft_hint}"
            busy_hint = f"[{session_tag}] {busy_hint}"

        # 多会话桌面 App（agy / zcode / codex）必须具备精确窗口标题或反查出的会话标题，缺失定位条件时绝不盲目投递到 windows[0]
        multi_session_desktop_agents = {"agy", "zcode", "codex"}
        if not is_tui and caller_agent in multi_session_desktop_agents and not title_filter and not caller_session_title:
            send_macos_notification(
                "Synapse 回传已就绪（缺少会话定位条件）",
                retry_hint,
                message[:160],
                task_id=task_id,
            )
            return {
                "status": "deferred_window_mismatch",
                "wakeChannel": "app",
                "app": app_name,
                "detail": "missing_session_locator",
            }

        if not is_tui:
            bg_cmd = [gui_bin, "bg-send", "--app", app_name, "--text", message]
            if title_filter:
                bg_cmd += ["--window", title_filter]
            if caller_session_title:
                bg_cmd += ["--session", caller_session_title]
            bg_res = _run(bg_cmd, timeout=10)
            if bg_res.returncode == 0:
                try:
                    bg_info = json.loads(bg_res.stdout)
                    if bg_info.get("ok"):
                        return {"status": "woken", "wakeChannel": "app_bg_zero_focus", "app": app_name, "detail": bg_info.get("detail")}
                except json.JSONDecodeError:
                    pass
            elif bg_res.stdout.strip().startswith("{"):
                try:
                    bg_info = json.loads(bg_res.stdout)
                    bg_detail = bg_info.get("detail")
                    if bg_detail == "draft_not_empty":
                        send_macos_notification(
                            "Synapse 回传已就绪（输入框有草稿）",
                            draft_hint,
                            message[:160],
                            task_id=task_id,
                        )
                        return {"status": "deferred_draft", "wakeChannel": "app", "app": app_name}
                    if bg_detail in ("window_title_not_matched", "session_not_matched"):
                        send_macos_notification(
                            "Synapse 回传已就绪（未定位到原会话）",
                            retry_hint,
                            message[:160],
                            task_id=task_id,
                        )
                        return {"status": "deferred_window_mismatch", "wakeChannel": "app", "app": app_name, "detail": bg_detail}
                    if bg_detail == "react_requires_active_window":
                        if no_flash:
                            send_macos_notification(
                                "Synapse 回传已就绪（已禁止切窗）",
                                retry_hint,
                                message[:160],
                                task_id=task_id,
                            )
                            return {
                                "status": "deferred_no_flash",
                                "wakeChannel": "app",
                                "app": app_name,
                                "detail": "react_requires_active_window",
                            }
                        bg_needs_flash = True
                    elif caller_session_title and bg_detail in ("no_composer_found", "no_ax_windows"):
                        # 存在会话标题约束（无论是否同时传了 --window）且找不到输入框时，绝不降级到无会话校验的盲目 focus+paste
                        send_macos_notification(
                            "Synapse 回传已就绪（未定位到目标输入框）",
                            retry_hint,
                            message[:160],
                            task_id=task_id,
                        )
                        return {"status": "deferred_window_mismatch", "wakeChannel": "app", "app": app_name, "detail": bg_detail}
                except json.JSONDecodeError:
                    pass

        # 0.5 终端 TUI 安全防误写：未指定精确窗口/标签标题时，绝不往用户当前活跃终端窗格盲目粘贴，改为安全系统通知
        if is_tui and not title_filter:
            ok_n = send_macos_notification(
                "Synapse 回传已就绪（终端 TUI）",
                _format_notify_subtitle(task),
                message[:160],
                task_id=task_id,
            )
            return {
                "status": "notified" if ok_n else "not_queued",
                "wakeChannel": "tui_terminal_safe_notify",
                "app": app_name,
                "detail": "tui_requires_window_filter_for_paste" if ok_n else "notification_failed",
            }

        # 1. 终端 TUI 或需要活动窗口的 Electron App：先做键鼠空闲避让
        if min_idle > 0:
            idle_res = _run([gui_bin, "wait-idle", "--min-seconds", str(min_idle), "--timeout", str(idle_timeout)], timeout=int(idle_timeout) + 5)
            if idle_res.returncode != 0:
                send_macos_notification(
                    "Synapse 回传已就绪（检测到操作中）",
                    busy_hint,
                    message[:160],
                    task_id=task_id,
                )
                return {"status": "deferred_busy", "wakeChannel": channel_name, "app": app_name}

        # 1.5 Electron/React 应用等用户空闲后走温和微闪发送（~0.25s 发送并立刻还原用户原前台窗口，保持会话强校验）
        if bg_needs_flash and not is_tui:
            flash_cmd = [gui_bin, "bg-send", "--app", app_name, "--text", message, "--allow-flash"]
            if title_filter:
                flash_cmd += ["--window", title_filter]
            if caller_session_title:
                flash_cmd += ["--session", caller_session_title]
            flash_res = _run(flash_cmd, timeout=12)
            if flash_res.returncode == 0:
                try:
                    info = json.loads(flash_res.stdout)
                    if info.get("ok"):
                        return {"status": "woken", "wakeChannel": "app_gentle_flash", "app": app_name, "detail": info.get("detail")}
                except json.JSONDecodeError:
                    pass
            elif flash_res.stdout.strip().startswith("{"):
                try:
                    info = json.loads(flash_res.stdout)
                    det = info.get("detail")
                    if det == "draft_not_empty":
                        send_macos_notification(
                            "Synapse 回传已就绪（输入框有草稿）",
                            draft_hint,
                            message[:160],
                            task_id=task_id,
                        )
                        return {"status": "deferred_draft", "wakeChannel": "app", "app": app_name}
                    if det in ("window_title_not_matched", "session_not_matched", "no_composer_found", "no_ax_windows"):
                        send_macos_notification(
                            "Synapse 回传已就绪（未定位到原会话）",
                            retry_hint,
                            message[:160],
                            task_id=task_id,
                        )
                        return {"status": "deferred_window_mismatch", "wakeChannel": "app", "app": app_name, "detail": det}
                except json.JSONDecodeError:
                    pass

        # 2. 草稿防覆盖检查：目标输入框非空时绝不覆盖用户草稿
        draft_cmd = [gui_bin, "draft-check", "--app", app_name]
        if title_filter:
            draft_cmd += ["--window", title_filter]
        draft_res = _run(draft_cmd, timeout=10)
        if draft_res.returncode == 0:
            try:
                draft_info = json.loads(draft_res.stdout)
                if draft_info.get("ok") and not draft_info.get("allEmpty", True):
                    send_macos_notification(
                        "Synapse 回传已就绪（输入框有草稿）",
                        draft_hint,
                        message[:160],
                        task_id=task_id,
                    )
                    return {"status": "deferred_draft", "wakeChannel": channel_name, "app": app_name}
            except json.JSONDecodeError:
                pass

        # 3. 聚焦原可见窗口并温和注入简短固定回执
        focus_cmd = [gui_bin, "focus", "--app", app_name]
        if title_filter:
            focus_cmd += ["--title", title_filter]
        if _run(focus_cmd, timeout=10).returncode != 0:
            send_macos_notification("Agent Synapse 回传", _format_notify_subtitle(task), message[:180], task_id=task_id)
            return {"status": "not_queued", "wakeChannel": channel_name, "issue": "focus_failed"}

        click_xy = task.get("callerInputXY")
        if isinstance(click_xy, list) and len(click_xy) == 2:
            _run([gui_bin, "click", "--x", str(click_xy[0]), "--y", str(click_xy[1])], timeout=10)
            time.sleep(0.15)

        if _run([gui_bin, "paste", "--text", message], timeout=10).returncode != 0:
            return {"status": "not_queued", "wakeChannel": channel_name, "issue": "paste_failed"}
        time.sleep(0.12)
        if _run([gui_bin, "key", send_key], timeout=10).returncode != 0:
            return {"status": "unknown", "wakeChannel": channel_name, "issue": "send_key_failed"}
        return {"status": "woken", "wakeChannel": channel_name, "app": app_name}

    return {"status": "not_queued", "wakeChannel": mode, "issue": "unknown_wake_mode"}
