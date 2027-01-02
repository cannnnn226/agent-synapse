"""可插拔 Agent 适配器注册表：支持四家原生只读监听（6 态感知）与温和可见回传唤醒。"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from . import bound_session as bound_session_mod, config as cfg_mod, receipt as receipt_mod, terminal_bg
from .protocol import Observation, digest

CODEX_QUEUE_RE = re.compile(r"Queued message ([0-9a-f-]{36}) for thread ([0-9a-f-]{36})\b", re.I)
ZCODE_ERRORS = {"failed", "error", "cancelled", "canceled", "aborted", "interrupted"}

DEFAULT_APPS = cfg_mod.BUILTIN_AGENT_APPS

# 与原生 Swift DesktopActor/Inspector.knownBundleIds 保持一致，避免仅凭响应内自洽字段放行错宿主或空宿主
_BUILTIN_KNOWN_BUNDLE_IDS: dict[str, str] = {
    "antigravity": "com.google.antigravity",
    "chatgpt": "com.openai.codex",
    "codex": "com.openai.codex",
    "zcode": "dev.zcode.app",
    "claude": "com.anthropic.claudefordesktop",
    "grok build": "com.todesktop.230313mzl4w4u92",
    "cursor": "com.todesktop.230313mzl4w4u92",
    "devin": "com.exafunction.windsurf",
    "windsurf": "com.exafunction.windsurf",
}


def _expected_builtin_bundle_id(app_name: str) -> str:
    clean = (app_name or "").strip().lower()
    if clean.endswith(".app"):
        clean = clean[:-4].strip()
    return _BUILTIN_KNOWN_BUNDLE_IDS.get(clean, "")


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

    def storage_ready(self, task: dict[str, Any]) -> tuple[bool, str]:
        return True, "ready"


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
        conn: Optional[sqlite3.Connection] = None
        last_err: Optional[Exception] = None
        for uri in (db_file.as_uri() + "?mode=ro", db_file.as_uri()):
            try:
                conn = sqlite3.connect(uri, uri=True, timeout=3)
                conn.execute("pragma query_only=on")
                conn.execute("begin")
                break
            except sqlite3.OperationalError as exc:
                if conn is not None:
                    conn.close()
                    conn = None
                last_err = exc
                if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                    raise
        if conn is None:
            raise last_err or ValueError("zcode_db_unavailable")
        with closing(conn) as db:
            yield db

    def storage_ready(self, task: dict[str, Any]) -> tuple[bool, str]:
        db_file = self.db_path()
        if not db_file.is_file():
            return False, "zcode_db_missing"
        try:
            with self._reader() as db:
                db.execute("select 1").fetchone()
            return True, "ready"
        except (ValueError, sqlite3.OperationalError):
            return False, "zcode_db_busy"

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
        if not self.db_path().is_file():
            return Observation("waiting_target", anchor, "zcode_db_missing")
        try:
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
                                err_val = data.get("error")
                                err_txt = str(err_val.get("message") if isinstance(err_val, dict) else (err_val or finish or "")).strip()
                                return Observation("error", seq, err_txt)
                            text = "\n".join(p["text"] for p in items if p["type"] == "text" and isinstance(p.get("text"), str)).strip()
                            if finish in {"completed", "stop"} and text:
                                return Observation("stop", seq, text)
                    if next_prompt:
                        return Observation("interrupted", anchor)
                    return Observation("working", seq)
                if next_prompt:
                    return Observation("interrupted", anchor)
                return Observation("pending", anchor)
        except (ValueError, sqlite3.OperationalError):
            return Observation("waiting_target", anchor, "zcode_db_busy")

    def watch_paths(self, task: dict[str, Any]) -> list[Path]:
        db = self.db_path()
        return [db.parent, db, Path(str(db) + "-wal")]


# MARK: - 2. Antigravity (AGY) 适配器（只读 transcript_full.jsonl）

class AGYTargetAdapter(TargetAdapter):
    name = "agy"
    description = "Antigravity 桌面 App / CLI（只读 transcript_full.jsonl 监听）"

    _BG_TASK_START_RE = re.compile(r"Tool is running as a background task with task id:\s*([^\s\"'<>]+)")
    _SUBAGENT_CREATE_RE = re.compile(
        r'\A(?:(?:Created At|Completed At):[^\n]*\n)*Created the following subagent:\s*\{.*?"conversationId"\s*:\s*"([^"]+)"',
        re.S,
    )
    _BG_TASK_CANCELLED_RE = re.compile(r'Task "([^"]+)" (?:cancelled|canceled|killed|stopped|terminated)\b', re.I)
    _BG_TASK_STATUS_DONE_RE = re.compile(
        r"^Task:\s*([^\s]+)\s*$.*?^Status:\s*(DONE|KILLED|CANCELLED|CANCELED|FAILED|ERROR|STOPPED)\b",
        re.M | re.S,
    )
    _BG_TASK_FINISH_RE = re.compile(
        r'Task id "([^"]+)" (?:finished|completed|failed|cancelled|canceled|killed|terminated)\b',
        re.I,
    )
    _SYS_SENDER_RE = re.compile(r"\[Message\][^\n]*?\bsender=([^\s]+)")
    _STILL_RUNNING_RE = re.compile(r"\b(?:background command is still running|still running after)\b", re.I)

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
        text = body[len("<USER_REQUEST>"):].split("</USER_REQUEST>", 1)[0]
        # AGY 同时存在行内和分行两种包装。只剥一对协议换行，不吞掉正文尾部空白。
        for newline in ("\r\n", "\n"):
            if text.startswith(newline) and text.endswith(newline):
                return text[len(newline):-len(newline)]
        return text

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

    def storage_ready(self, task: dict[str, Any]) -> tuple[bool, str]:
        try:
            path = self._transcript_path(task["targetSession"])
        except ValueError as exc:
            return False, str(exc)
        if not path.is_file():
            return False, "target_transcript_missing"
        try:
            if path.stat().st_size == 0 or not self._read_rows(path):
                return False, "target_transcript_empty"
            return True, "ready"
        except OSError:
            return False, "target_transcript_unreadable"

    def observe(self, task: dict[str, Any]) -> Observation:
        path = self._transcript_path(task["targetSession"])
        anchor = task["binding"]["anchor"]
        marker = task["marker"].strip()
        expected = task["sha256"]
        if not path.is_file():
            return Observation("waiting_target", anchor, "target_transcript_missing")
        try:
            if path.stat().st_size == 0:
                return Observation("waiting_target", anchor, "target_transcript_empty")
            rows = self._read_rows(path)
        except OSError:
            return Observation("waiting_target", anchor, "target_transcript_unreadable")
        if not rows:
            return Observation("waiting_target", anchor, "target_transcript_empty")

        found_anchor = False
        saw_activity = False
        last_step = anchor
        final_step: Optional[int] = None
        final_text = ""
        error_step: Optional[int] = None
        canceled_step: Optional[int] = None
        pending_bg_tasks: set[str] = set()
        pending_bg_steps: set[int] = set()
        pending_tool_calls: list[dict[str, Any]] = []
        conditional_timers: dict[str, str] = {}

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
            rtype = row.get("type")
            source = row.get("source")
            status = row.get("status")
            content = str(row.get("content") or "")
            if rtype == "USER_INPUT" and source == "USER_EXPLICIT":
                if final_step is not None and not pending_bg_tasks and not pending_bg_steps:
                    return Observation("stop", final_step, final_text)
                if error_step is not None and not pending_bg_tasks and not pending_bg_steps:
                    return Observation("error", error_step)
                return Observation("interrupted", anchor)
            saw_activity = True
            last_step = step
            if rtype == "GENERIC":
                final_step = None
                final_text = ""
                error_step = None
                canceled_step = None
                matched_call = pending_tool_calls.pop(0) if pending_tool_calls else None
                matched_name = str(matched_call.get("name") or "") if isinstance(matched_call, dict) else ""
                matched_args = matched_call.get("args") if isinstance(matched_call, dict) and isinstance(matched_call.get("args"), dict) else {}
                if status == "RUNNING":
                    m_bg = self._BG_TASK_START_RE.search(content)
                    if m_bg:
                        tid = m_bg.group(1)
                        pending_bg_tasks.add(tid)
                        if matched_name == "schedule":
                            cond = str(matched_args.get("TimerCondition") or "").strip()
                            if cond and cond.lower() != "never":
                                conditional_timers[tid] = cond
                    else:
                        pending_bg_steps.add(step)
                else:
                    pending_bg_steps.discard(step)
                    if matched_call is None or matched_name == "invoke_subagent":
                        m_sub = self._SUBAGENT_CREATE_RE.match(content)
                        if m_sub:
                            pending_bg_tasks.add(m_sub.group(1))
                    for tid in self._BG_TASK_CANCELLED_RE.findall(content):
                        pending_bg_tasks.discard(tid)
                        conditional_timers.pop(tid, None)
                    m_done = self._BG_TASK_STATUS_DONE_RE.search(content)
                    if m_done:
                        pending_bg_tasks.discard(m_done.group(1))
                        conditional_timers.pop(m_done.group(1), None)
            elif rtype == "SYSTEM_MESSAGE":
                final_step = None
                final_text = ""
                error_step = None
                canceled_step = None
                if "stopped due to server restart" in content:
                    pending_bg_tasks.clear()
                    pending_bg_steps.clear()
                    conditional_timers.clear()
                finished_ids = set(self._BG_TASK_FINISH_RE.findall(content))
                for tid in finished_ids:
                    pending_bg_tasks.discard(tid)
                    conditional_timers.pop(tid, None)
                if not self._STILL_RUNNING_RE.search(content):
                    senders = set(self._SYS_SENDER_RE.findall(content))
                    for sender in senders:
                        if sender in pending_bg_tasks:
                            pending_bg_tasks.discard(sender)
                            conditional_timers.pop(sender, None)
                    matched_triggers = senders | finished_ids
                    for timer_id, cond in list(conditional_timers.items()):
                        if cond.lower() == "any" or cond in matched_triggers:
                            pending_bg_tasks.discard(timer_id)
                            conditional_timers.pop(timer_id, None)
            elif rtype == "ERROR_MESSAGE":
                final_step = None
                final_text = ""
                if error_step is None:
                    error_step = step
            elif (rtype, source) == ("PLANNER_RESPONSE", "MODEL"):
                tcs = row.get("tool_calls")
                if isinstance(tcs, list) and tcs:
                    pending_tool_calls = [tc for tc in tcs if isinstance(tc, dict)]
                else:
                    pending_tool_calls = []
                if row.get("error") or status == "ERROR":
                    error_step = step
                    final_step = None
                    final_text = ""
                    canceled_step = None
                elif status in {"CANCELED", "CANCELLED"}:
                    canceled_step = step
                    final_step = None
                    final_text = ""
                    error_step = None
                elif status == "DONE" and not tcs:
                    error_step = None
                    canceled_step = None
                    body = content.strip()
                    if body and not pending_bg_tasks and not pending_bg_steps:
                        final_step = step
                        final_text = body
                    else:
                        final_step = None
                        final_text = ""
                else:
                    final_step = None
                    final_text = ""
                    error_step = None
                    canceled_step = None

        if not found_anchor:
            return Observation("interrupted", anchor)
        if final_step is not None and not pending_bg_tasks and not pending_bg_steps:
            return Observation("stop", final_step, final_text)
        if canceled_step is not None:
            return Observation("interrupted", canceled_step)
        if error_step is not None and not pending_bg_tasks and not pending_bg_steps:
            return Observation("error", error_step)
        return Observation("working" if (saw_activity or pending_bg_tasks or pending_bg_steps) else "pending", last_step)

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
        text = "\n".join(p for p in parts if isinstance(p, str))
        if expected_role != "user":
            text = text.strip()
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
        target_session = str(task.get("targetSession") or "").strip()
        if target_session and (self.codex_home() / "state_5.sqlite").is_file():
            expected_rollout = self._rollout_path(target_session)
            if expected_rollout.resolve() != rollout.resolve():
                raise ValueError("codex_rollout_session_mismatch")
        rows = self._read_lines(rollout)
        for _, obj in rows:
            if obj.get("type") == "session_meta":
                payload = obj.get("payload")
                if isinstance(payload, dict):
                    meta_id = str(payload.get("id") or "").strip()
                    if meta_id and target_session and meta_id != target_session:
                        raise ValueError("codex_session_meta_mismatch")
        composer_dispatch = bool((task.get("dispatchDelivery") or {}).get("composerChannel"))
        matches: list[int] = []
        current_turn_trigger: Optional[str] = None
        for line_no, obj in rows:
            if obj.get("type") == "event_msg":
                ev_p = obj.get("payload")
                if isinstance(ev_p, dict):
                    et = ev_p.get("type")
                    if et == "task_started":
                        attr = ev_p.get("turn_attribution")
                        current_turn_trigger = str(attr.get("turn_trigger") or "") if isinstance(attr, dict) else ""
                    elif et in ("task_complete", "turn_aborted"):
                        current_turn_trigger = None
            if line_no <= after or obj.get("type") != "response_item":
                continue
            payload = obj.get("payload")
            if not isinstance(payload, dict):
                continue
            text = self._extract_message_text(payload, "user")
            if not text:
                continue
            trig = current_turn_trigger
            current_turn_trigger = None
            if text.startswith(marker) and digest(text) == expected:
                matches.append(line_no)
            elif composer_dispatch and trig == "composer":
                unesc = receipt_mod.codex_composer_unescape(text)
                if unesc.startswith(marker) and digest(unesc) == expected:
                    matches.append(line_no)
        if len(matches) != 1:
            raise ValueError("missing_or_ambiguous_dispatch")
        return {"anchor": matches[0], "rollout": str(rollout)}

    def storage_ready(self, task: dict[str, Any]) -> tuple[bool, str]:
        rollout_str = str((task.get("binding") or {}).get("rollout") or "")
        if not rollout_str:
            return False, "target_rollout_missing"
        rollout = Path(rollout_str)
        if not rollout.is_file():
            return False, "target_rollout_missing"
        try:
            if rollout.stat().st_size == 0 or not self._read_lines(rollout):
                return False, "target_rollout_empty"
            return True, "ready"
        except OSError:
            return False, "target_rollout_unreadable"

    def observe(self, task: dict[str, Any]) -> Observation:
        rollout = Path(task["binding"]["rollout"])
        anchor = task["binding"]["anchor"]
        marker = task["marker"].strip()
        expected = task["sha256"]
        if not rollout.is_file():
            return Observation("waiting_target", anchor, "target_rollout_missing")
        try:
            if rollout.stat().st_size == 0:
                return Observation("waiting_target", anchor, "target_rollout_empty")
            rows = self._read_lines(rollout)
        except OSError:
            return Observation("waiting_target", anchor, "target_rollout_unreadable")
        if not rows:
            return Observation("waiting_target", anchor, "target_rollout_empty")

        composer_dispatch = bool((task.get("dispatchDelivery") or {}).get("composerChannel"))
        found_anchor = False
        saw_activity = False
        last_line = anchor
        last_assistant_text = ""

        for line_no, obj in rows:
            if line_no == anchor:
                payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                text = self._extract_message_text(payload, "user")
                exact_ok = bool(text and text.startswith(marker) and digest(text) == expected)
                comp_ok = False
                if not exact_ok and composer_dispatch and text:
                    unesc = receipt_mod.codex_composer_unescape(text)
                    comp_ok = unesc.startswith(marker) and digest(unesc) == expected
                if not (exact_ok or comp_ok):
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
                        err_val = payload.get("error")
                        err_txt = str(err_val.get("message") if isinstance(err_val, dict) else err_val).strip()
                        return Observation("error", line_no, err_txt)
                    final = (payload.get("last_agent_message") or last_assistant_text or "").strip()
                    return Observation("stop", line_no, final) if final else Observation("error", line_no, "empty_codex_reply")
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
            text = content if expected_role == "user" else content.strip()
            return (text, False) if text else None
        if isinstance(content, list):
            has_tool = any(isinstance(b, dict) and b.get("type") == "tool_use" for b in content)
            texts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
            text = "\n".join(t for t in texts if isinstance(t, str))
            if expected_role != "user":
                text = text.strip()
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
        target_session = str(task.get("targetSession") or "").strip()
        if target_session and path.name != f"{target_session}.jsonl":
            raise ValueError("claude_session_path_mismatch")
        matches: list[int] = []
        for line_no, obj in self._read_lines(path):
            if line_no <= after:
                continue
            extracted = self._extract_text(obj, "user")
            if extracted and not extracted[1]:
                text = extracted[0]
                if text.startswith(marker) and digest(text) == expected:
                    row_sid = str(obj.get("sessionId") or obj.get("session_id") or "").strip()
                    if row_sid and target_session and row_sid != target_session:
                        raise ValueError("claude_session_id_mismatch")
                    matches.append(line_no)
        if len(matches) != 1:
            raise ValueError("missing_or_ambiguous_dispatch")
        return {"anchor": matches[0], "jsonl": str(path)}

    def storage_ready(self, task: dict[str, Any]) -> tuple[bool, str]:
        jsonl_str = str((task.get("binding") or {}).get("jsonl") or "")
        if not jsonl_str:
            return False, "target_jsonl_missing"
        path = Path(jsonl_str)
        if not path.is_file():
            return False, "target_jsonl_missing"
        try:
            if path.stat().st_size == 0 or not self._read_lines(path):
                return False, "target_jsonl_empty"
            return True, "ready"
        except OSError:
            return False, "target_jsonl_unreadable"

    def observe(self, task: dict[str, Any]) -> Observation:
        path = Path(task["binding"]["jsonl"])
        anchor = task["binding"]["anchor"]
        marker = task["marker"].strip()
        expected = task["sha256"]
        if not path.is_file():
            return Observation("waiting_target", anchor, "target_jsonl_missing")
        try:
            if path.stat().st_size == 0:
                return Observation("waiting_target", anchor, "target_jsonl_empty")
            rows = self._read_lines(path)
        except OSError:
            return Observation("waiting_target", anchor, "target_jsonl_unreadable")
        if not rows:
            return Observation("waiting_target", anchor, "target_jsonl_empty")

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

_NOTIFY_PRESEND_FALLBACK_DETAILS = {
    "not_app_bundle",
    "not_authorized",
    "unauthorized",
    "permission_denied",
    "daemon_unavailable",
    "connect_failed",
    "not_running",
    "socket_missing",
    "missing_gui_bin",
}


_FALLBACK_NOTIFY_PREFIX = "synapse-fallback-"


def _notification_sink_path() -> str:
    return (os.environ.get("SYNAPSE_NOTIFICATION_SINK") or "").strip()


def _is_notification_isolated() -> bool:
    if _notification_sink_path():
        return True
    raw = (os.environ.get("SYNAPSE_DISABLE_NOTIFICATIONS") or "").strip().lower()
    return raw in ("1", "true", "yes")


def _record_isolated_notification(payload: dict[str, Any]) -> None:
    sink = _notification_sink_path()
    if not sink:
        return
    try:
        p = Path(sink)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
    except OSError:
        return


def _send_macos_notification_detailed(
    title: str,
    subtitle: str,
    body: str,
    task_id: Optional[str] = None,
    notification_id: Optional[str] = None,
) -> tuple[str, str]:
    """发送系统通知并明确区分成功、执行后回执未确认与明确写前失败。

    返回值：(outcome, detail)
    - ("sent", "notify_only"): 明确发出成功
    - ("uncertain", "notification_receipt_unconfirmed"): 原生执行器已调用但回执为空/无效/超时/未知，严禁降级 osascript 或反复补发
    - ("failed_pre_send", "notification_failed"): 明确未发出（无 gui_bin 或原生明确写前拒绝，且兜底 osascript 也失败）
    """
    if _is_notification_isolated():
        rec: dict[str, Any] = {
            "action": "notify",
            "title": title,
            "subtitle": subtitle,
            "body": body,
            "ts": int(time.time()),
        }
        if task_id:
            rec["taskId"] = task_id
        if notification_id:
            rec["notificationId"] = notification_id
        _record_isolated_notification(rec)
        return "sent", "notify_only"

    gui_bin = find_gui_bin()
    if gui_bin:
        cmd = [gui_bin, "notify", "--title", title, "--subtitle", subtitle, "--body", body]
        if task_id:
            cmd += ["--task", task_id]
        if notification_id:
            cmd += ["--id", notification_id]
        try:
            res = _run(cmd, timeout=6)
        except subprocess.TimeoutExpired:
            return "uncertain", "notification_receipt_unconfirmed"
        except OSError:
            res = None
        if res is not None:
            raw = (res.stdout or "").strip()
            info: Optional[dict[str, Any]] = None
            if raw.startswith("{"):
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        info = parsed
                except json.JSONDecodeError:
                    info = None
            if res.returncode == 0:
                if info and info.get("ok") is True:
                    return "sent", "notify_only"
                # 原生执行器已返回 0 但空回执或格式无效：严禁推定未发送或降级 osascript 重复发送
                return "uncertain", "notification_receipt_unconfirmed"
            det = str((info or {}).get("detail") or "").strip()
            if info is not None and info.get("ok") is False and det != "rpc_response_lost":
                pass
            elif det in _NOTIFY_PRESEND_FALLBACK_DETAILS:
                pass
            else:
                return "uncertain", "notification_receipt_unconfirmed"
    # 兜底：未安装/未运行 App 或原生明确返回写前不可用时使用系统原生 osascript（零权限 CLI 模式可用）
    script = (
        "on run argv\n"
        "display notification (item 3 of argv) with title (item 1 of argv) subtitle (item 2 of argv)\n"
        "end run"
    )
    try:
        osa = _run(["/usr/bin/osascript", "-e", script, title, subtitle, body], timeout=10)
    except subprocess.TimeoutExpired:
        return "uncertain", "notification_receipt_unconfirmed"
    except OSError:
        return "failed_pre_send", "notification_failed"
    return ("sent", "notify_only") if osa.returncode == 0 else ("failed_pre_send", "notification_failed")


def send_macos_notification(
    title: str,
    subtitle: str,
    body: str,
    task_id: Optional[str] = None,
    notification_id: Optional[str] = None,
) -> bool:
    outcome, _ = _send_macos_notification_detailed(
        title, subtitle, body, task_id=task_id, notification_id=notification_id
    )
    return outcome == "sent"


def dismiss_macos_notification(notification_id: str) -> bool:
    """仅按精确唯一 ID 撤回该次临时兜底通知（严格限定 synapse-fallback-* 前缀，绝不误撤显式 notify 或其他投递）。"""
    nid = str(notification_id or "").strip()
    if not nid.startswith(_FALLBACK_NOTIFY_PREFIX) or len(nid) <= len(_FALLBACK_NOTIFY_PREFIX):
        return False
    if _is_notification_isolated():
        _record_isolated_notification({
            "action": "dismiss",
            "notificationId": nid,
            "ts": int(time.time()),
        })
        return True
    gui_bin = find_gui_bin()
    if not gui_bin:
        return False
    try:
        res = _run([gui_bin, "dismiss-notify", "--id", nid], timeout=5)
    except (subprocess.TimeoutExpired, OSError):
        return False
    if res.returncode != 0:
        return False
    raw = (res.stdout or "").strip()
    if raw.startswith("{"):
        try:
            info = json.loads(raw)
            return isinstance(info, dict) and info.get("ok") is True
        except json.JSONDecodeError:
            return False
    return False


_ORIGINAL_SEND_MACOS_NOTIFICATION = send_macos_notification


def resolve_wake_mode(caller_agent: str, requested_mode: str, caller_app: Optional[str],
                      cfg: Optional[dict[str, Any]] = None) -> str:
    """按用户配置与显式参数解析实际唤醒渠道（app / codex_queue / cli / notify）。"""
    return cfg_mod.effective_wake_mode(caller_agent, requested_mode=requested_mode, caller_app=caller_app, cfg=cfg)


_ISO_TS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|z|[+-]\d{2}:?\d{2})?$"
)


def _parse_iso8601_ns(ts: str) -> Optional[tuple[int, int]]:
    """解析 ISO-8601 时间戳为 (utc_seconds, nanos)，避免字符串排序把 '04Z' 误判为晚于 '04.100Z'。"""
    s = (ts or "").strip()
    if not s:
        return None
    m = _ISO_TS_RE.match(s)
    if not m:
        return None
    date_part, time_part, frac_part, tz_part = m.groups()
    nanos = int((frac_part[:9]).ljust(9, "0")) if frac_part else 0
    if not tz_part or tz_part in ("Z", "z"):
        tz_str = "+00:00"
    elif ":" in tz_part:
        tz_str = tz_part
    else:
        tz_str = f"{tz_part[:3]}:{tz_part[3:]}"
    try:
        dt = datetime.fromisoformat(f"{date_part}T{time_part}{tz_str}")
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (int(dt.timestamp()), nanos)
    except ValueError:
        return None


def _load_codex_session_index_title(codex_home: Path, session_id: str) -> str:
    """只读解析 Codex session_index.jsonl，取该会话最新有效非空 thread_name（绝不退回 threads.title 原始首条提问）。"""
    idx_path = codex_home / "session_index.jsonl"
    if not idx_path.is_file():
        return ""
    best_name = ""
    best_ts = ""
    best_parsed: Optional[tuple[int, int]] = None
    try:
        with idx_path.open("r", encoding="utf-8", errors="replace") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or session_id not in line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict) or str(obj.get("id") or "").strip() != session_id:
                    continue
                name = str(obj.get("thread_name") or "").strip()
                if not name:
                    continue
                ts = str(obj.get("updated_at") or "").strip()
                parsed = _parse_iso8601_ns(ts)
                if not best_name:
                    take = True
                elif parsed is not None and best_parsed is not None:
                    take = parsed >= best_parsed
                elif parsed is not None and best_parsed is None:
                    take = True
                elif parsed is None and best_parsed is not None:
                    take = False
                else:
                    take = (not best_ts) or (not ts) or (ts >= best_ts)
                if take:
                    best_name = name
                    best_ts = ts
                    best_parsed = parsed
    except OSError:
        return ""
    return best_name


def _sqlite_read_one(db_path: Path, sql: str, params: tuple[Any, ...], timeout: float = 0.4) -> Optional[tuple[Any, ...]]:
    """WAL 安全的只读 SQLite 单行查询：mode=ro 遇到 WAL -shm 触发 OperationalError 时切到 query_only=ON，绝不写库。"""
    attempts = [
        (db_path.as_uri() + "?mode=ro", False),
        (db_path.as_uri(), True),
        (db_path.as_uri() + "?mode=ro&immutable=1", False),
    ]
    for uri, query_only in attempts:
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=timeout)) as conn:
                conn.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
                if query_only:
                    conn.execute("PRAGMA query_only=ON")
                return conn.execute(sql, params).fetchone()
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if "locked" in msg or "busy" in msg:
                return None
            continue
        except Exception:
            return None
    return None


def _resolve_caller_session_title(agent: str, session_id: str) -> str:
    """只读反查会话真实标题，供桌面回传精确校验与通知展示，绝不把原始提问/指令当会话名。"""
    if not session_id:
        return ""
    try:
        if agent == "agy":
            brain = Path(os.environ.get("AGY_BRAIN_DIR") or Path.home() / ".gemini/antigravity/brain").expanduser()
            db_path = brain.parent / "conversation_summaries.db"
            if db_path.is_file():
                row = _sqlite_read_one(
                    db_path,
                    "SELECT title FROM conversation_summaries WHERE conversation_id = ? LIMIT 1",
                    (session_id,),
                )
                if row and isinstance(row[0], str) and row[0].strip():
                    return row[0].strip()
        elif agent == "zcode":
            db_path = ZCodeTargetAdapter.db_path()
            if db_path.is_file():
                row = _sqlite_read_one(
                    db_path,
                    "SELECT title FROM session WHERE id = ? LIMIT 1",
                    (session_id,),
                )
                if row and isinstance(row[0], str) and row[0].strip():
                    return row[0].strip()
        elif agent == "codex":
            codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
            return _load_codex_session_index_title(codex_home, session_id)
        elif agent == "opencode":
            custom = os.environ.get("OPENCODE_DB_PATH")
            if custom:
                db_path = Path(custom).expanduser()
            else:
                xdg = os.environ.get("XDG_DATA_HOME")
                base = Path(xdg).expanduser() if xdg else (Path.home() / ".local/share")
                db_path = base / "opencode/opencode.db"
            if db_path.is_file():
                for table in ("session_v2", "session"):
                    row = _sqlite_read_one(
                        db_path,
                        f"SELECT title FROM {table} WHERE id = ? LIMIT 1",
                        (session_id,),
                    )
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
    """生成带会话名称的通知副标题：
    - 单向发送优先使用显式 notifyFromAgent/notifyFromSession -> notifyToAgent/notifyToSession（避免出现收件人 → 收件人）；
    - 派单回传沿用 targetAgent/targetSession -> callerAgent/callerSession。
    """
    has_explicit_dir = bool(
        str(task.get("notifyFromAgent") or "").strip()
        or str(task.get("notifyToAgent") or "").strip()
    )
    if has_explicit_dir:
        src_agent = str(task.get("notifyFromAgent") or "").strip()
        src_session = str(task.get("notifyFromSession") or "").strip()
        dst_agent = str(task.get("notifyToAgent") or task.get("callerAgent") or "").strip()
        dst_session = str(task.get("notifyToSession") or task.get("callerSession") or "").strip()
        src_title = _sanitize_notify_title(
            str(task.get("notifyFromTitle") or "")
            or (_resolve_caller_session_title(src_agent, src_session) if src_agent not in ("cli", "mcp") else "")
        )
        dst_title = _sanitize_notify_title(
            str(task.get("notifyToTitle") or task.get("callerTitle") or "")
            or _resolve_caller_session_title(dst_agent, dst_session)
            or str(task.get("callerWindow") or "")
        )
    else:
        src_agent = str(task.get("targetAgent") or "").strip()
        src_session = str(task.get("targetSession") or "").strip()
        dst_agent = str(task.get("callerAgent") or "").strip()
        dst_session = str(task.get("callerSession") or "").strip()
        src_title = _sanitize_notify_title(
            str(task.get("sessionTitle") or "")
            or _resolve_caller_session_title(src_agent, src_session)
        )
        dst_title = _sanitize_notify_title(
            str(task.get("callerTitle") or "")
            or _resolve_caller_session_title(dst_agent, dst_session)
            or str(task.get("callerWindow") or "")
        )
    src = f"{src_agent}（{src_title}）" if src_title else src_agent
    dst = f"{dst_agent}（{dst_title}）" if dst_title else dst_agent
    return f"{src} → {dst}" if (src and dst) else (src or dst)


def wake_caller(task: dict[str, Any], message: str) -> dict[str, Any]:
    caller_agent = task["callerAgent"]
    caller_session = task["callerSession"]
    task_id = task.get("task")
    claim_id = str(task_id or f"wake-{uuid.uuid4().hex[:12]}")
    requested_mode = str(task.get("wakeMode") or "auto").strip().lower()
    pinned_mode = str(task.get("resolvedWakeMode") or "").strip().lower()
    user_cfg = cfg_mod.load_config()
    policy_check_mode = requested_mode
    if requested_mode == "auto" and pinned_mode in ("app", "desktop", "tui", "cli", "codex_queue", "notify", "acp"):
        policy_check_mode = pinned_mode
    policy = cfg_mod.evaluate_route_policy(
        caller_agent,
        requested_mode=policy_check_mode,
        requested_app=task.get("callerApp"),
        entry_kind="wake",
        cfg=user_cfg,
    )
    if not policy["allowed"]:
        return {
            "status": "route_blocked",
            "wakeChannel": "route_policy",
            "issue": policy["blockedReason"],
            "deliveryState": "rejected",
            "receiptVerified": False,
            "receiptDetail": policy["blockedReason"],
            "receiptAnchor": None,
            "autoResendAllowed": False,
            "routePolicy": policy,
        }
    mode = policy["effectiveMode"]
    # 可信绑定的原 Agent 会话纯后台通道（独立于 Ghostty / Wave / Warp 等外层终端）
    if mode != "notify" and bound_session_mod.get_binding(caller_agent, caller_session, include_revoked=True) is not None:
        res_bound = bound_session_mod.deliver_to_bound_session(task, message)
        res_bound["routePolicy"] = policy
        return res_bound
    if caller_agent == "opencode" and mode in ("auto", "app", "desktop", "tui"):
        return {
            "status": "not_queued",
            "wakeChannel": "bound_original_session",
            "deliveryState": "rejected",
            "receiptVerified": False,
            "receiptDetail": "binding_not_found",
            "autoResendAllowed": False,
            "routePolicy": policy,
        }
    mod_self = sys.modules[__name__]
    baseline_info = receipt_mod.capture_session_baseline(caller_agent, caller_session, mod_self)
    is_group_wake = bool(task.get("groupId") or task.get("_isGroupWake"))

    def _is_cancelled() -> bool:
        # 组通知由末位成员（可能自身已取消）触发时，组回执核验独立于末位成员取消态
        if is_group_wake:
            return False
        if not task_id or str(task_id).startswith("send-"):
            return False
        tfile = cfg_mod.home_root() / "dispatches" / str(task_id) / "task.json"
        if not tfile.is_file():
            return False
        try:
            cur = json.loads(tfile.read_text(encoding="utf-8"))
            return cur.get("status") == "cancelled" or cur.get("event") == "cancelled"
        except Exception:
            return False

    attempt_token: Optional[str] = None
    delivery_attempt_id = str(task.get("deliveryAttemptId") or uuid.uuid4().hex[:12])
    fallback_notify_id = f"{_FALLBACK_NOTIFY_PREFIX}{claim_id}-{delivery_attempt_id}"
    explicit_notify_id = f"synapse-explicit-{claim_id}-{delivery_attempt_id}"
    fallback_notify_posted = False

    def _notify_fallback(n_title: str, n_subtitle: str, n_body: str) -> bool:
        nonlocal fallback_notify_posted
        if send_macos_notification is _ORIGINAL_SEND_MACOS_NOTIFICATION:
            outcome, _ = _send_macos_notification_detailed(
                n_title, n_subtitle, n_body, task_id=task_id, notification_id=fallback_notify_id
            )
            if outcome in ("sent", "uncertain"):
                fallback_notify_posted = True
            return outcome == "sent"
        try:
            ok = bool(send_macos_notification(
                n_title, n_subtitle, n_body, task_id=task_id, notification_id=fallback_notify_id
            ))
        except TypeError:
            ok = bool(send_macos_notification(n_title, n_subtitle, n_body, task_id=task_id))
        if ok:
            fallback_notify_posted = True
        return ok

    def _mark_sending() -> None:
        nonlocal attempt_token
        # 外部执行器抛异常或进程在发送中途崩溃时，恢复扫描也需要磁盘上的原始水位才能只读复核，不能重采发送后的水位。
        attempt_token = uuid.uuid4().hex
        if baseline_info.get("available"):
            task["receiptBaseline"] = baseline_info
        task["sendAttemptedAt"] = int(time.time())
        task["deliveryPhase"] = "send_attempted"
        if task_id and re.fullmatch(r"[a-f0-9]{32}", str(task_id)):
            tfile = cfg_mod.home_root() / "dispatches" / str(task_id) / "task.json"
            if tfile.is_file():
                try:
                    tmp = tfile.with_suffix(f".json.tmp.{os.getpid()}")
                    tmp.write_text(json.dumps(task, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    os.chmod(tmp, 0o600)
                    os.replace(tmp, tfile)
                except OSError:
                    pass
        receipt_mod.register_inflight(
            claim_id,
            caller_agent,
            caller_session,
            message,
            baseline_info=baseline_info,
            attempt_token=attempt_token,
        )

    def _finalize(
        out: dict[str, Any],
        *,
        check_authoritative: bool = False,
        queued: bool = False,
        delivery_state: Optional[str] = None,
        receipt_detail: Optional[str] = None,
        auto_resend: bool = True,
        confirmed_not_sent: bool = False,
        verify_timeout: Optional[float] = None,
        attach_baseline: bool = True,
        submit_observed: Optional[bool] = None,
    ) -> dict[str, Any]:
        nonlocal attempt_token
        if check_authoritative:
            ch_str = str(out.get("wakeChannel") or "")
            ver = receipt_mod.verify_session_receipt(
                caller_agent,
                caller_session,
                baseline_info,
                message,
                mod_self,
                claim_id=claim_id,
                timeout=verify_timeout,
                cancel_check=_is_cancelled,
                queued=queued,
                composer_channel=ch_str.startswith("app"),
            )
            out.update(ver)
            out["routePolicy"] = policy
            out["submitObserved"] = True if submit_observed is None else bool(submit_observed)
            task.pop("fallbackNotificationId", None)
            # 无论是否已确认，均保留 baseline，便于后续只读复核检出 late_duplicate
            if baseline_info.get("available"):
                out["receiptBaseline"] = baseline_info
            return out
        st = delivery_state or ("notified" if out.get("status") == "notified" else "deferred")
        # 确凿未写入（从未进入 _mark_sending 或执行器明确返回写前退避）必须清除本次拥有的在途记录与基线，
        # 无论是否允许自动重试，防止外部同文误认领及污染后续合法原生实收；未知/可能已写状态严禁清理。
        is_confirmed_not_sent = st in ("deferred", "notified") and (confirmed_not_sent or attempt_token is None)
        if is_confirmed_not_sent:
            if attempt_token is not None:
                receipt_mod.unregister_inflight(claim_id, attempt_token=attempt_token)
                attempt_token = None
            task.pop("receiptBaseline", None)
            task.pop("sendAttemptedAt", None)
            if st == "deferred":
                task["deliveryPhase"] = "deferred_pre_send"
            elif task.get("deliveryPhase") == "send_attempted":
                task.pop("deliveryPhase", None)
        out.update(
            {
                "deliveryState": st,
                "receiptVerified": False,
                "receiptDetail": receipt_detail or out.get("detail") or out.get("issue") or st,
                "receiptAnchor": None,
                "autoResendAllowed": bool(auto_resend),
                "submitObserved": bool(submit_observed) if submit_observed is not None else False,
                "routePolicy": policy,
            }
        )
        if fallback_notify_posted:
            out["fallbackNotificationId"] = fallback_notify_id
        else:
            task.pop("fallbackNotificationId", None)
        if attach_baseline and st == "submitted_unconfirmed" and baseline_info.get("available"):
            out["receiptBaseline"] = baseline_info
        return out

    if mode == "notify":
        if send_macos_notification is _ORIGINAL_SEND_MACOS_NOTIFICATION:
            outcome, n_detail = _send_macos_notification_detailed(
                "Agent Synapse 任务提醒",
                _format_notify_subtitle(task),
                message[:420],
                task_id=task_id,
                notification_id=explicit_notify_id,
            )
        else:
            try:
                ok = send_macos_notification(
                    "Agent Synapse 任务提醒",
                    _format_notify_subtitle(task),
                    message[:420],
                    task_id=task_id,
                    notification_id=explicit_notify_id,
                )
            except TypeError:
                ok = send_macos_notification(
                    "Agent Synapse 任务提醒",
                    _format_notify_subtitle(task),
                    message[:420],
                    task_id=task_id,
                )
            outcome = "sent" if ok else "failed_pre_send"
            n_detail = "notify_only" if ok else "notification_failed"
        if outcome == "sent":
            return _finalize(
                {"status": "notified", "wakeChannel": "notify"},
                delivery_state="notified",
                receipt_detail="notify_only",
                auto_resend=False,
                attach_baseline=False,
            )
        if outcome == "uncertain":
            return _finalize(
                {"status": "not_queued", "wakeChannel": "notify", "issue": n_detail},
                delivery_state="submitted_unconfirmed",
                receipt_detail=n_detail,
                auto_resend=False,
                attach_baseline=False,
            )
        return _finalize(
            {"status": "not_queued", "wakeChannel": "notify", "issue": "notification_failed"},
            delivery_state="deferred",
            receipt_detail="notification_failed",
            auto_resend=True,
            attach_baseline=False,
        )

    if mode == "codex_queue":
        exe = shutil.which("codex")
        if not exe:
            return _finalize(
                {"status": "not_queued", "wakeChannel": "codex_queue", "issue": "missing_codex"},
                delivery_state="deferred",
                receipt_detail="missing_codex",
                auto_resend=True,
            )
        try:
            if _run([exe, "app-server", "daemon", "start"], timeout=20).returncode != 0:
                return _finalize(
                    {"status": "not_queued", "wakeChannel": "codex_queue", "issue": "daemon_unavailable"},
                    delivery_state="deferred",
                    receipt_detail="daemon_unavailable",
                    auto_resend=True,
                )
            _mark_sending()
            res = _run([exe, "queue", "--thread", caller_session, "--message", message, "--resume"], timeout=30)
        except subprocess.TimeoutExpired:
            return _finalize(
                {"status": "unknown", "wakeChannel": "codex_queue", "issue": "codex_queue_timeout"},
                delivery_state="submitted_unconfirmed",
                receipt_detail="codex_queue_timeout",
                auto_resend=False,
            )
        output = res.stdout + "\n" + res.stderr
        matches = CODEX_QUEUE_RE.findall(output)
        if len(matches) != 1 or matches[0][1] != caller_session:
            return _finalize(
                {"status": "unknown", "wakeChannel": "codex_queue", "issue": "ambiguous_receipt"},
                delivery_state="submitted_unconfirmed",
                receipt_detail="ambiguous_receipt",
                auto_resend=False,
            )
        queue_id = str(uuid.UUID(matches[0][0]))
        resume = (
            "active_writer" if "active writer" in output.lower()
            else "unconfirmed" if (res.returncode or res.stderr.strip() or "could not resume" in output.lower())
            else "requested"
        )
        return _finalize(
            {"status": "queued", "wakeChannel": "codex_queue", "queueId": queue_id, "resume": resume},
            check_authoritative=True,
            queued=True,
        )

    if mode == "cli":
        if caller_agent == "agy":
            exe = shutil.which("agy") or str(Path.home() / ".local/bin/agy")
            if not Path(exe).is_file():
                return _finalize(
                    {"status": "not_queued", "wakeChannel": "agy_cli", "issue": "missing_agy"},
                    delivery_state="deferred",
                    receipt_detail="missing_agy",
                    auto_resend=True,
                )
            _mark_sending()
            try:
                res = _run([exe, "--conversation", caller_session, "--print", message], timeout=60)
            except subprocess.TimeoutExpired:
                return _finalize(
                    {"status": "unknown", "wakeChannel": "agy_cli", "issue": "cli_timeout"},
                    delivery_state="submitted_unconfirmed",
                    receipt_detail="cli_timeout",
                    auto_resend=False,
                )
            if res.returncode == 0:
                return _finalize(
                    {"status": "woken", "wakeChannel": "agy_cli", "returncode": res.returncode},
                    check_authoritative=True,
                    queued=False,
                )
            return _finalize(
                {"status": "not_queued", "wakeChannel": "agy_cli", "returncode": res.returncode},
                delivery_state="submitted_unconfirmed",
                receipt_detail="cli_nonzero_exit",
                auto_resend=False,
            )
        if caller_agent == "claude":
            exe = shutil.which("claude")
            if not exe:
                return _finalize(
                    {"status": "not_queued", "wakeChannel": "claude_cli", "issue": "missing_claude"},
                    delivery_state="deferred",
                    receipt_detail="missing_claude",
                    auto_resend=True,
                )
            _mark_sending()
            try:
                res = _run([exe, "--resume", caller_session, "-p", message], timeout=60)
            except subprocess.TimeoutExpired:
                return _finalize(
                    {"status": "unknown", "wakeChannel": "claude_cli", "issue": "cli_timeout"},
                    delivery_state="submitted_unconfirmed",
                    receipt_detail="cli_timeout",
                    auto_resend=False,
                )
            if res.returncode == 0:
                return _finalize(
                    {"status": "woken", "wakeChannel": "claude_cli", "returncode": res.returncode},
                    check_authoritative=True,
                    queued=False,
                )
            return _finalize(
                {"status": "not_queued", "wakeChannel": "claude_cli", "returncode": res.returncode},
                delivery_state="submitted_unconfirmed",
                receipt_detail="cli_nonzero_exit",
                auto_resend=False,
            )
        if caller_agent == "gemini":
            # Gemini CLI 仅支持按项目序号或 latest 恢复，缺乏可校验的跨会话唯一 ID 绑定，绝不允许用 `gemini -p` 新开会话冒充原会话回传
            return _finalize(
                {
                    "status": "not_queued",
                    "wakeChannel": "gemini_cli",
                    "issue": "cli_session_binding_unsupported",
                    "detail": "cli_session_binding_unsupported",
                },
                delivery_state="deferred",
                receipt_detail="cli_session_binding_unsupported",
                auto_resend=False,
            )
        return _finalize(
            {"status": "not_queued", "wakeChannel": "cli", "issue": "cli_unsupported_for_caller"},
            delivery_state="deferred",
            receipt_detail="cli_unsupported_for_caller",
            auto_resend=True,
        )

    if mode in ("app", "desktop", "tui"):
        gui_bin = find_gui_bin()
        is_tui = (mode == "tui")
        app_name = (
            cfg_mod.effective_terminal_name(caller_agent, task.get("callerApp"))
            if is_tui
            else cfg_mod.effective_app_name(caller_agent, task.get("callerApp"))
        )
        title_filter = task.get("callerWindow") or ""
        channel_name = "tui_terminal" if is_tui else "app"

        if not app_name:
            ok_n = _notify_fallback(
                "Agent Synapse 回传",
                _format_notify_subtitle(task),
                message[:420],
            )
            return _finalize(
                {
                    "status": "notified" if ok_n else "not_queued",
                    "wakeChannel": f"{channel_name}_fallback_notify",
                    "issue": "missing_gui_bin_or_app" if ok_n else "notification_failed",
                },
                delivery_state="notified" if ok_n else "deferred",
                receipt_detail="missing_gui_bin_or_app" if ok_n else "notification_failed",
                auto_resend=True,
                confirmed_not_sent=True,
            )

        # 0. 非终端桌面 App 仅走零抢焦点后台通道，绝不降级到前台切窗/微闪/粘贴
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
        caller_session_title = ""
        if not is_tui and caller_session:
            caller_session_title = _resolve_caller_session_title(caller_agent, caller_session)
        session_tag = _sanitize_notify_title(caller_session_title or title_filter)
        if session_tag:
            retry_hint = f"[{session_tag}] {retry_hint}"
            draft_hint = f"[{session_tag}] {draft_hint}"

        # 多会话桌面 App（agy / zcode / codex）必须具备精确窗口标题或反查出的会话标题，缺失定位条件时绝不盲目投递到 windows[0]
        multi_session_desktop_agents = {"agy", "zcode", "codex"}
        if not is_tui and caller_agent in multi_session_desktop_agents and not title_filter and not caller_session_title:
            _notify_fallback(
                "Synapse 回传已就绪（缺少会话定位条件）",
                retry_hint,
                message[:160],
            )
            return _finalize(
                {
                    "status": "deferred_window_mismatch",
                    "wakeChannel": "app",
                    "app": app_name,
                    "detail": "missing_session_locator",
                },
                delivery_state="deferred",
                receipt_detail="missing_session_locator",
                auto_resend=True,
            )

        if is_tui:
            # 终端 TUI 全宿主统一前置门禁：若目标 Agent 拥有权威会话存储，必须先核实目标会话真实存在（含 Wave / Warp 默认路径）
            if caller_agent in REGISTRY.names() and not baseline_info.get("available"):
                ok_n = _notify_fallback("Synapse 终端回传已拦截（未知目标会话）", retry_hint, message[:420])
                return _finalize(
                    {
                        "status": "deferred_no_flash" if no_flash else "deferred_window_mismatch",
                        "wakeChannel": channel_name,
                        "app": app_name,
                        "detail": "unknown_target_session" if ok_n else "unknown_target_session_notify_failed",
                    },
                    delivery_state="deferred",
                    receipt_detail=str(baseline_info.get("reason") or "unknown_target_session"),
                    auto_resend=True,
                    confirmed_not_sent=True,
                )
            # 终端 TUI 优先走统一无切窗/无剪贴板后台窗格定向投递（不依赖 synapse-gui）
            has_term_locator = bool(
                title_filter
                or str(task.get("callerPane") or "").strip()
                or str(task.get("callerTab") or "").strip()
                or str(task.get("callerTty") or "").strip()
            )
            term_driver = terminal_bg.normalize_terminal_driver(app_name)
            if has_term_locator and term_driver in ("wezterm", "iterm2", "ghostty", "terminal"):
                _mark_sending()
                bg_term = terminal_bg.background_send_terminal(app_name, task, message)
                if bg_term.get("ok") is True:
                    driver = str(bg_term.get("driver") or "terminal")
                    out_term: dict[str, Any] = {
                        "status": "woken",
                        "wakeChannel": f"tui_bg_{driver}",
                        "app": app_name,
                        "detail": str(bg_term.get("detail") or "terminal_bg_sent"),
                    }
                    if bg_term.get("paneId"):
                        out_term["paneId"] = bg_term["paneId"]
                    return _finalize(out_term, check_authoritative=True, queued=False)
                if bg_term.get("safetyBlock") is True or bg_term.get("detail") not in (
                    "terminal_bg_unavailable", "terminal_bg_unsupported_host",
                ):
                    det_t = str(bg_term.get("detail") or "terminal_unknown_response")
                    known_term_pre_send = {
                        "terminal_draft_not_empty",
                        "stale_pane_id",
                        "stale_tab_id",
                        "pane_not_found",
                        "window_title_not_matched",
                        "ambiguous_terminal_pane",
                        "missing_terminal_locator",
                        "plain_shell_not_agent",
                        "target_process_exited",
                        "agent_process_mismatch",
                        "session_mismatch",
                        "session_binding_unverifiable",
                        "terminal_state_unverifiable",
                        "unknown_target_session",
                    }
                    if det_t == "terminal_draft_not_empty":
                        _notify_fallback("Synapse 回传已就绪（终端输入框有草稿）", draft_hint, message[:420])
                        return _finalize(
                            {"status": "deferred_draft", "wakeChannel": channel_name, "app": app_name, "detail": det_t},
                            delivery_state="deferred",
                            receipt_detail=det_t,
                            auto_resend=True,
                            confirmed_not_sent=True,
                        )
                    if det_t not in known_term_pre_send:
                        ok_n = _notify_fallback("Synapse 终端回传状态未知（禁止自动重发）", retry_hint, message[:420])
                        return _finalize(
                            {
                                "status": "deferred_no_flash" if no_flash else "not_queued",
                                "wakeChannel": channel_name,
                                "app": app_name,
                                "detail": det_t if ok_n else f"{det_t}_notify_failed",
                            },
                            delivery_state="submitted_unconfirmed",
                            receipt_detail=det_t,
                            auto_resend=False,
                            submit_observed=(det_t == "submit_unconfirmed"),
                        )
                    ok_n = _notify_fallback("Synapse 终端回传已拦截（防误投）", retry_hint, message[:420])
                    return _finalize(
                        {
                            "status": "deferred_window_mismatch",
                            "wakeChannel": channel_name,
                            "app": app_name,
                            "detail": det_t if ok_n else f"{det_t}_notify_failed",
                        },
                        delivery_state="deferred",
                        receipt_detail=det_t,
                        auto_resend=True,
                        confirmed_not_sent=True,
                    )
                # 支持原生后台的终端在枚举失败（terminal_bg_unavailable）时，绝不静默降级到前台无归属粘贴
                ok_n = _notify_fallback("Synapse 终端后台通道不可用（未盲目切窗）", retry_hint, message[:420])
                return _finalize(
                    {
                        "status": "deferred_no_flash" if no_flash else "deferred_window_mismatch",
                        "wakeChannel": channel_name,
                        "app": app_name,
                        "detail": str(bg_term.get("detail") or "terminal_bg_unavailable"),
                    },
                    delivery_state="deferred",
                    receipt_detail=str(bg_term.get("detail") or "terminal_bg_unavailable"),
                    auto_resend=True,
                    confirmed_not_sent=True,
                )
            if has_term_locator:
                # Wave / Warp 及其他未接入可验证后台窗格驱动的终端缺乏归属与草稿门禁，默认模式亦写前退避，绝不回落前台粘贴
                ok_n = _notify_fallback("Synapse 终端回传已拦截（缺少窗格归属证明）", retry_hint, message[:420])
                return _finalize(
                    {
                        "status": "deferred_no_flash" if no_flash else "deferred_window_mismatch",
                        "wakeChannel": channel_name,
                        "app": app_name,
                        "detail": "terminal_bg_unsupported_host" if ok_n else "terminal_bg_unsupported_host_notify_failed",
                    },
                    delivery_state="deferred",
                    receipt_detail="terminal_bg_unsupported_host",
                    auto_resend=True,
                    confirmed_not_sent=True,
                )
            # 未指定精确窗格/窗口定位时，绝不往用户当前活跃终端盲目粘贴，改为安全系统通知
            ok_n = _notify_fallback(
                "Synapse 回传已就绪（终端 TUI）",
                _format_notify_subtitle(task),
                message[:160],
            )
            return _finalize(
                {
                    "status": "notified" if ok_n else "not_queued",
                    "wakeChannel": "tui_terminal_safe_notify",
                    "app": app_name,
                    "detail": "tui_requires_window_filter_for_paste" if ok_n else "notification_failed",
                },
                delivery_state="notified" if ok_n else "deferred",
                receipt_detail="tui_requires_window_filter_for_paste" if ok_n else "notification_failed",
                auto_resend=True,
                confirmed_not_sent=True,
            )

        if not gui_bin:
            ok_n = _notify_fallback(
                "Agent Synapse 回传",
                _format_notify_subtitle(task),
                message[:420],
            )
            return _finalize(
                {
                    "status": "notified" if ok_n else "not_queued",
                    "wakeChannel": f"{channel_name}_fallback_notify",
                    "issue": "missing_gui_bin_or_app" if ok_n else "notification_failed",
                },
                delivery_state="notified" if ok_n else "deferred",
                receipt_detail="missing_gui_bin_or_app" if ok_n else "notification_failed",
                auto_resend=True,
            )

        def _native_submit_result(detail: str, *, flash: bool) -> Optional[dict[str, Any]]:
            # 只有原生引擎出具带具体通道的已提交并清空证明（submit_unconfirmed_<transport>_cleared）才可视为驱动已证实提交；
            # 裸 submit_unconfirmed 与 rpc_response_lost 无可信通道提交证据，一律保留 submitObserved=False，绝不误签外部同文。
            proven_cleared = {
                "submit_unconfirmed_flash_cleared": "app_gentle_flash",
                "submit_unconfirmed_skylight_cleared": "app_bg_skylight",
                "submit_unconfirmed_ax_press_cleared": "app_bg_zero_focus",
                "submit_unconfirmed_pid_cleared": "app_bg_zero_focus",
            }
            if detail in proven_cleared:
                channel = "app_gentle_flash" if flash else proven_cleared[detail]
                out = _finalize(
                    {"status": "deferred_no_flash" if no_flash else "not_queued",
                     "wakeChannel": channel, "app": app_name, "detail": detail},
                    check_authoritative=True,
                    submit_observed=True,
                )
                if out["receiptVerified"]:
                    out.update(status="woken", detail=f"{detail}_recovered_by_receipt")
                else:
                    _notify_fallback("Agent Synapse", _format_notify_subtitle(task), message[:420])
                    if fallback_notify_posted:
                        out["fallbackNotificationId"] = fallback_notify_id
                return out
            if detail in {"rpc_response_lost", "rpc_write_partial", "submit_unconfirmed"}:
                _notify_fallback("Agent Synapse", _format_notify_subtitle(task), message[:420])
                return _finalize(
                    {"status": "deferred_no_flash" if no_flash else "not_queued",
                     "wakeChannel": "app_gentle_flash" if flash else "app", "app": app_name, "detail": detail},
                    delivery_state="submitted_unconfirmed",
                    receipt_detail=detail,
                    auto_resend=False,
                    submit_observed=False,
                )
            return None

        if not is_tui:
            cold_start_info: Optional[dict[str, Any]] = None
            cold_start_focus_stolen: Optional[bool] = None
            effective_strict_atomic = bool(
                task.get("strictAtomic")
                or (
                    not is_one_way_send
                    and task.get("defaultNonAtomicSafe") is True
                )
            )

            def _build_bg_cmd(pid_override: Optional[int] = None) -> list[str]:
                cmd = [gui_bin, "bg-send", "--app", app_name, "--text", message]
                if pid_override:
                    cmd += ["--pid", str(pid_override)]
                if title_filter:
                    cmd += ["--window", title_filter]
                if caller_session_title:
                    cmd += ["--session", caller_session_title]
                if no_flash:
                    cmd += ["--no-flash"]
                if effective_strict_atomic:
                    cmd += ["--strict-atomic"]
                min_idle_val = task.get("minIdleSeconds")
                if isinstance(min_idle_val, (int, float)) and min_idle_val > 0:
                    cmd += ["--min-idle", str(min_idle_val)]
                return cmd

            bg_cmd = _build_bg_cmd()
            _mark_sending()
            try:
                bg_res = _run(bg_cmd, timeout=45)
            except subprocess.TimeoutExpired:
                ok_n = _notify_fallback(
                    "Synapse 回传超时（未切窗重发）",
                    retry_hint,
                    message[:420],
                )
                return _finalize(
                    {
                        "status": "deferred_no_flash" if no_flash else "not_queued",
                        "wakeChannel": "app",
                        "app": app_name,
                        "issue": "bg_send_timeout" if ok_n else "bg_send_timeout_notify_failed",
                    },
                    delivery_state="submitted_unconfirmed",
                    receipt_detail="bg_send_timeout",
                    auto_resend=False,
                )

            def _parse_bg(proc: subprocess.CompletedProcess[str]) -> Optional[dict[str, Any]]:
                raw_o = (proc.stdout or "").strip()
                if raw_o.startswith("{"):
                    try:
                        parsed = json.loads(raw_o)
                        if isinstance(parsed, dict):
                            return parsed
                    except json.JSONDecodeError:
                        return None
                return None

            bg_info = _parse_bg(bg_res)

            # 若目标 App 未运行（确凿未写入），先撤销本次空在途，再按用户授权执行冷启动并等待窗口就绪后重试一次 bg-send
            if bg_info and bg_info.get("ok") is False and str(bg_info.get("detail") or "") == "app_not_running":
                if attempt_token is not None:
                    receipt_mod.unregister_inflight(claim_id, attempt_token=attempt_token)
                    attempt_token = None
                task.pop("receiptBaseline", None)
                task.pop("sendAttemptedAt", None)
                allow_cold = bool(task.get("launchIfClosed", True))
                if not allow_cold:
                    return _finalize(
                        {
                            "status": "deferred_no_flash" if no_flash else "not_queued",
                            "wakeChannel": "app",
                            "app": app_name,
                            "detail": "app_not_running",
                        },
                        delivery_state="deferred",
                        receipt_detail="app_not_running",
                        auto_resend=True,
                        confirmed_not_sent=True,
                    )
                launch_cmd = [
                    gui_bin, "launch-app", "--app", app_name,
                    "--wait-window", str(int(task.get("coldStartTimeout", 25))),
                    "--wait-composer",
                    "--no-activate",
                ]
                if no_flash:
                    launch_cmd.append("--no-flash")
                else:
                    launch_cmd.append("--allow-self-activate")
                if title_filter:
                    launch_cmd += ["--window", title_filter]
                if caller_session_title:
                    launch_cmd += ["--session", caller_session_title]
                if task.get("launchAppPath"):
                    launch_cmd += ["--app-path", str(task["launchAppPath"])]
                if task.get("launchArgs"):
                    launch_cmd += ["--args-json", json.dumps(task["launchArgs"], ensure_ascii=False)]
                l_rc = 1
                try:
                    l_res = _run(launch_cmd, timeout=max(30, int(task.get("coldStartTimeout", 25)) + 10))
                    l_rc = l_res.returncode
                    cold_start_info = _parse_bg(l_res) or {"ok": False, "detail": "launch_parse_failed"}
                except subprocess.TimeoutExpired:
                    cold_start_info = {"ok": False, "detail": "launch_timeout"}

                def _strict_bool(val: Any) -> Optional[bool]:
                    return val if type(val) is bool else None

                raw_det_val = cold_start_info.get("detail")
                detail_malformed = bool(
                    "detail" in cold_start_info
                    and raw_det_val is not None
                    and not isinstance(raw_det_val, str)
                )
                raw_det = raw_det_val.strip() if isinstance(raw_det_val, str) else ""
                raw_det_lower = raw_det.lower()

                raw_action = cold_start_info.get("action")
                action_mismatch = bool(raw_action is not None and raw_action != "launch-app")

                req_expected_bid = _expected_builtin_bundle_id(app_name)
                exp_bid_val = cold_start_info.get("expectedBundleId")
                obs_bid_val = cold_start_info.get("observedBundleId")
                exp_bid = exp_bid_val.strip() if isinstance(exp_bid_val, str) else ""
                obs_bid = obs_bid_val.strip() if isinstance(obs_bid_val, str) else ""
                claims_cold_success = bool(
                    cold_start_info.get("ok") is True
                    or cold_start_info.get("composerReady") is True
                )
                # 已知内置宿主必须对照请求宿主本身的权威 BundleId：不可仅因响应内 expected==observed 自洽或双缺而放行
                builtin_bundle_mismatch = bool(
                    req_expected_bid
                    and (
                        (exp_bid and exp_bid.lower() != req_expected_bid.lower())
                        or (obs_bid and obs_bid.lower() != req_expected_bid.lower())
                        or (
                            no_flash
                            and claims_cold_success
                            and (
                                exp_bid.lower() != req_expected_bid.lower()
                                or obs_bid.lower() != req_expected_bid.lower()
                            )
                        )
                    )
                )
                bundle_mismatch = bool(
                    (exp_bid and obs_bid.lower() != exp_bid.lower())
                    or ("expectedBundleId" in cold_start_info and not isinstance(exp_bid_val, str))
                    or ("observedBundleId" in cold_start_info and not isinstance(obs_bid_val, str))
                    or builtin_bundle_mismatch
                    or raw_det == "bundle_mismatch"
                )

                obs_app_val = cold_start_info.get("app")
                obs_app = obs_app_val.strip() if isinstance(obs_app_val, str) else ""
                app_mismatch = bool(not obs_app or obs_app.lower() != app_name.strip().lower())

                raw_pid = cold_start_info.get("pid")
                # 严格区分 bool 与 int（Python 中 bool 是 int 子类，避免 pid=True 被误当合法 PID）
                launched_pid = raw_pid if (type(raw_pid) is int and raw_pid > 0) else None

                launched_bool = _strict_bool(cold_start_info.get("launched"))
                already_running_bool = _strict_bool(cold_start_info.get("alreadyRunning"))
                has_launch_proof = bool(launched_bool is True or already_running_bool is True)
                contradictory_launch_state = bool(
                    (launched_bool is True and already_running_bool is True)
                    or ("launched" in cold_start_info and launched_bool is None)
                    or ("alreadyRunning" in cold_start_info and already_running_bool is None)
                )

                window_count_val = cold_start_info.get("windowCount")
                window_count_malformed = bool(
                    "windowCount" in cold_start_info and type(window_count_val) is not int
                )
                window_count_contradiction = bool(
                    window_count_malformed
                    or (
                        "windowCount" in cold_start_info
                        and type(window_count_val) is int
                        and window_count_val <= 0
                        and (cold_start_info.get("ok") is True or cold_start_info.get("composerReady") is True)
                    )
                )

                focus_stolen_bool = _strict_bool(cold_start_info.get("focusStolen"))
                activation_bool = _strict_bool(cold_start_info.get("activationObserved"))

                fb_present = "frontmostBefore" in cold_start_info
                fa_present = "frontmostAfter" in cold_start_info
                fb_raw = cold_start_info.get("frontmostBefore")
                fa_raw = cold_start_info.get("frontmostAfter")
                fb_malformed = bool(fb_present and not isinstance(fb_raw, str))
                fa_malformed = bool(fa_present and not isinstance(fa_raw, str))
                frontmost_asymmetric = bool(fb_present != fa_present)
                fb = fb_raw.strip() if isinstance(fb_raw, str) else ""
                fa = fa_raw.strip() if isinstance(fa_raw, str) else ""
                app_name_base = app_name.strip()
                if app_name_base.lower().endswith(".app"):
                    app_name_base = app_name_base[:-4].strip()
                target_names = {
                    s.strip().lower()
                    for s in (app_name, app_name_base, obs_app, req_expected_bid, exp_bid, obs_bid)
                    if isinstance(s, str) and s.strip()
                }
                frontmost_target_before = bool(fb and fb.lower() in target_names)
                frontmost_target_after = bool(fa and fa.lower() in target_names)
                # 目标先前并非前台、冷启后成为前台：即使布尔字段谎报 False，前后前台证据已证实抢焦
                frontmost_stole_focus = bool(frontmost_target_after and not frontmost_target_before)
                # 非隔离新进程冷启动（前一步 bg-send 已确认 app_not_running）却声称启动前即在前台，证据自相矛盾
                frontmost_contradiction_on_new_launch = bool(
                    launched_bool is True
                    and already_running_bool is not True
                    and frontmost_target_before
                    and not task.get("launchAppPath")
                )

                focus_stolen_observed = bool(
                    focus_stolen_bool is True
                    or activation_bool is True
                    or "focus_stolen" in raw_det_lower
                    or frontmost_stole_focus
                )
                focus_field_malformed = bool(
                    ("focusStolen" in cold_start_info and focus_stolen_bool is None)
                    or ("activationObserved" in cold_start_info and activation_bool is None)
                    or fb_malformed
                    or fa_malformed
                    or frontmost_asymmetric
                    or frontmost_contradiction_on_new_launch
                )
                focus_evidence_verified = bool(
                    focus_stolen_bool is False
                    and activation_bool is False
                    and not focus_field_malformed
                    and not frontmost_stole_focus
                )
                # 1) 拉起前已知自激活风险退避（0 进程拉起、0 夺焦、0 写入，明确区分于抢焦后报错与冷启成功，禁止自动盲重发或切其他通道）
                if (
                    raw_det in {"preflight_cold_start_focus_risk_no_flash", "preflight_windowless_reopen_focus_risk_no_flash"}
                    and launched_bool is not True
                    and not (no_flash and focus_stolen_observed)
                ):
                    guidance_text = str(cold_start_info.get("guidance") or "").strip() or (
                        f"{app_name} 未运行或无打开窗口：打包版建窗会自激活抢占前台，严格禁切窗模式已在拉起前安全退避（0 启动、0 夺焦、0 写入）。"
                        f"请先手动打开 {app_name} 窗口并置于后台后重发，或取消 --no-flash 允许前台冷启动。"
                    )
                    preflight_focus_stolen: Optional[bool] = (
                        False
                        if focus_evidence_verified
                        else (True if focus_stolen_observed else None)
                    )
                    return _finalize(
                        {
                            "status": "deferred_no_flash" if no_flash else "not_queued",
                            "wakeChannel": "app",
                            "app": app_name,
                            "detail": raw_det,
                            "guidance": guidance_text,
                            "coldStart": cold_start_info,
                            "focusStolen": preflight_focus_stolen,
                        },
                        delivery_state="deferred",
                        receipt_detail=raw_det,
                        auto_resend=False,
                        confirmed_not_sent=True,
                    )
                # 2) 严格禁切窗模式下，只要冷启动阶段出现过抢前台、激活事件或前后前台证据证实夺焦（无论 ok 真假），立即停止且禁止自动重发
                if no_flash and focus_stolen_observed:
                    return _finalize(
                        {
                            "status": "deferred_no_flash",
                            "wakeChannel": "app",
                            "app": app_name,
                            "detail": "cold_start_focus_stolen_no_flash",
                            "coldStart": cold_start_info,
                            "focusStolen": True,
                        },
                        delivery_state="deferred",
                        receipt_detail="cold_start_focus_stolen_no_flash",
                        auto_resend=False,
                        confirmed_not_sent=True,
                    )
                # 3) 启动 RPC 超时 / 丢回执 / 解析失败：启动结果与焦点状态未知（但尚未进入 bg-send 写文本），严禁自动重发
                if raw_det in {"launch_timeout", "rpc_response_lost", "rpc_write_partial", "launch_parse_failed"}:
                    return _finalize(
                        {
                            "status": "deferred_no_flash" if no_flash else "not_queued",
                            "wakeChannel": "app",
                            "app": app_name,
                            "detail": f"cold_start_failed:{raw_det}",
                            "coldStart": cold_start_info,
                            "focusStolen": True if focus_stolen_observed else None,
                        },
                        delivery_state="submitted_unconfirmed",
                        receipt_detail=f"cold_start_failed:{raw_det}",
                        auto_resend=False,
                        submit_observed=False,
                    )
                contradictory_exit_ok = bool(
                    (l_rc != 0 and cold_start_info.get("ok") is True)
                    or (l_rc == 0 and cold_start_info.get("ok") is not True)
                )
                failure_detail_contradiction = bool(
                    raw_det in {
                        "bundle_mismatch",
                        "app_bundle_not_found",
                        "launched_process_exited",
                        "launch_window_timeout",
                        "preflight_cold_start_focus_risk_no_flash",
                        "preflight_windowless_reopen_focus_risk_no_flash",
                    }
                    or raw_det.startswith(("launch_failed", "launch_composer_timeout", "already_running_composer_not_ready"))
                    or "focus_risk" in raw_det_lower
                )
                if (
                    l_rc != 0
                    or cold_start_info.get("ok") is not True
                    or cold_start_info.get("composerReady") is not True
                    or launched_pid is None
                    or not has_launch_proof
                    or contradictory_launch_state
                    or window_count_contradiction
                    or action_mismatch
                    or detail_malformed
                    or bundle_mismatch
                    or app_mismatch
                    or failure_detail_contradiction
                ):
                    non_retryable_identity_or_proof = cold_start_info.get("ok") is True
                    if bundle_mismatch or raw_det == "bundle_mismatch":
                        cdet = "bundle_mismatch"
                        non_retryable_identity_or_proof = True
                    elif raw_det == "app_bundle_not_found":
                        cdet = "app_bundle_not_found"
                        non_retryable_identity_or_proof = True
                    elif app_mismatch:
                        cdet = "app_mismatch"
                        non_retryable_identity_or_proof = True
                    elif action_mismatch:
                        cdet = "invalid_action"
                        non_retryable_identity_or_proof = True
                    elif detail_malformed:
                        cdet = "invalid_detail"
                        non_retryable_identity_or_proof = True
                    elif launched_pid is None:
                        cdet = "missing_pid"
                        non_retryable_identity_or_proof = True
                    elif contradictory_launch_state:
                        cdet = "contradictory_launch_state"
                        non_retryable_identity_or_proof = True
                    elif not has_launch_proof:
                        cdet = "missing_launch_proof"
                        non_retryable_identity_or_proof = True
                    elif window_count_contradiction:
                        cdet = "invalid_window_count"
                        non_retryable_identity_or_proof = True
                    elif contradictory_exit_ok:
                        cdet = raw_det if raw_det and raw_det != "launched_composer_ready" else "contradictory_exit_code"
                        non_retryable_identity_or_proof = True
                    elif "focus_risk" in raw_det_lower:
                        cdet = raw_det
                        non_retryable_identity_or_proof = True
                    elif failure_detail_contradiction and (
                        cold_start_info.get("ok") is True or cold_start_info.get("composerReady") is True
                    ):
                        cdet = raw_det
                        non_retryable_identity_or_proof = True
                    elif cold_start_info.get("composerReady") is not True:
                        cdet = raw_det if raw_det and raw_det != "launched_composer_ready" else "launch_composer_not_ready"
                    else:
                        cdet = raw_det if raw_det and raw_det != "launched_composer_ready" else "launch_failed"
                    # 严格模式失败回执同样必须同时持有完整布尔焦点证据，焦点不明时禁自动重发且绝不谎报未夺焦
                    allow_retry_after_cold = (
                        not non_retryable_identity_or_proof
                        and not focus_stolen_observed
                        and not focus_field_malformed
                        and (not no_flash or focus_evidence_verified)
                    )
                    if (
                        no_flash
                        and not non_retryable_identity_or_proof
                        and not focus_stolen_observed
                        and not focus_evidence_verified
                        and "focus_evidence_unverified" not in cdet
                    ):
                        cdet = f"{cdet}:focus_evidence_unverified" if cdet else "focus_evidence_unverified"
                    reported_focus_stolen: Optional[bool]
                    if focus_stolen_observed:
                        reported_focus_stolen = True
                    elif focus_evidence_verified:
                        reported_focus_stolen = False
                    else:
                        reported_focus_stolen = None
                    return _finalize(
                        {
                            "status": "deferred_no_flash" if no_flash else "not_queued",
                            "wakeChannel": "app",
                            "app": app_name,
                            "detail": f"cold_start_failed:{cdet}",
                            "coldStart": cold_start_info,
                            "focusStolen": reported_focus_stolen,
                        },
                        delivery_state="deferred",
                        receipt_detail=f"cold_start_failed:{cdet}",
                        auto_resend=allow_retry_after_cold,
                        confirmed_not_sent=True,
                    )
                # 4) 严格禁切窗模式下，冷启动放行前必须同时持有严格布尔 focusStolen=False 与 activationObserved=False，
                #    且前后前台证据无缺失/非字符串/矛盾；未能核实焦点状态时明确区分于“确实抢焦”，零写入、零自动重发、不误标 focusStolen=True。
                if no_flash and not focus_evidence_verified:
                    return _finalize(
                        {
                            "status": "deferred_no_flash",
                            "wakeChannel": "app",
                            "app": app_name,
                            "detail": "cold_start_failed:focus_evidence_unverified",
                            "coldStart": cold_start_info,
                            "focusStolen": None,
                        },
                        delivery_state="deferred",
                        receipt_detail="cold_start_failed:focus_evidence_unverified",
                        auto_resend=False,
                        confirmed_not_sent=True,
                    )
                if focus_stolen_observed:
                    cold_start_focus_stolen = True
                elif focus_evidence_verified:
                    cold_start_focus_stolen = False
                else:
                    cold_start_focus_stolen = None
                # 冷启动就绪后执行真正的 bg-send
                bg_cmd = _build_bg_cmd(pid_override=launched_pid)
                _mark_sending()
                try:
                    bg_res = _run(bg_cmd, timeout=45)
                except subprocess.TimeoutExpired:
                    return _finalize(
                        {
                            "status": "deferred_no_flash" if no_flash else "not_queued",
                            "wakeChannel": "app",
                            "app": app_name,
                            "issue": "bg_send_timeout",
                            "coldStart": cold_start_info,
                        },
                        delivery_state="submitted_unconfirmed",
                        receipt_detail="bg_send_timeout",
                        auto_resend=False,
                    )
                bg_info = _parse_bg(bg_res)

            def _attach_cold(d: dict[str, Any]) -> dict[str, Any]:
                if cold_start_info is not None:
                    d["coldStart"] = cold_start_info
                    d["focusStolen"] = cold_start_focus_stolen
                return d

            valid_bg_details = {
                "ax_press_zero_focus",
                "ax_press_zero_focus_verified",
                "post_to_pid_zero_focus_verified",
                "skylight_zero_raise_verified",
                "ax_value_and_press",
            }
            if bg_res.returncode == 0 and bg_info and bg_info.get("ok") is True:
                det = str(bg_info.get("detail") or "")
                # 若当前任务处于严格防残文（共享编辑器非原子保护）模式，即便桩忽略了 --strict-atomic 也绝不向非原子共享输入框认领写入
                if effective_strict_atomic:
                    ok_n = _notify_fallback(
                        "Synapse 回传已安全退避（共享输入框无法原子提交）",
                        retry_hint,
                        message[:420],
                    )
                    return _attach_cold(_finalize(
                        {
                            "status": "deferred_no_flash" if no_flash else "not_queued",
                            "wakeChannel": "app",
                            "app": app_name,
                            "detail": "preflight_shared_editor_non_atomic_submit" if ok_n else "preflight_shared_editor_non_atomic_submit_notify_failed",
                        },
                        delivery_state="deferred",
                        receipt_detail="preflight_shared_editor_non_atomic_submit",
                        auto_resend=False,
                        confirmed_not_sent=True,
                    ))
                # 仅接受经验证的后台成功回执；空 detail、错误 detail、微闪/dry-run/no-submit 一律拒收
                if det not in valid_bg_details:
                    ok_n = _notify_fallback(
                        "Synapse 回传回执异常（未切窗重发）",
                        retry_hint,
                        message[:420],
                    )
                    return _attach_cold(_finalize(
                        {
                            "status": "deferred_no_flash" if no_flash else "not_queued",
                            "wakeChannel": "app",
                            "app": app_name,
                            "issue": "bg_send_invalid_receipt" if ok_n else "bg_send_invalid_receipt_notify_failed",
                            "detail": det,
                        },
                        delivery_state="submitted_unconfirmed",
                        receipt_detail="bg_send_invalid_receipt",
                        auto_resend=False,
                    ))
                ch = "app_bg_skylight" if "skylight" in det else "app_bg_zero_focus"
                return _attach_cold(_finalize(
                    {"status": "woken", "wakeChannel": ch, "app": app_name, "detail": det},
                    check_authoritative=True,
                    queued=False,
                ))

            # 后台回执为空、格式无效、缺少布尔 ok 或退出码与 ok 矛盾（含 rc!=0 且 ok=True）：结果不确定，绝不继续切窗或重发
            if (
                bg_info is None
                or not isinstance(bg_info.get("ok"), bool)
                or (bg_res.returncode == 0 and bg_info.get("ok") is not True)
                or (bg_res.returncode != 0 and bg_info.get("ok") is True)
            ):
                ok_n = _notify_fallback(
                    "Synapse 回传状态不确定（未切窗重发）",
                    retry_hint,
                    message[:420],
                )
                return _attach_cold(_finalize(
                    {
                        "status": "deferred_no_flash" if no_flash else "not_queued",
                        "wakeChannel": "app",
                        "app": app_name,
                        "issue": "bg_send_uncertain" if ok_n else "bg_send_uncertain_notify_failed",
                    },
                    delivery_state="submitted_unconfirmed",
                    receipt_detail="bg_send_uncertain",
                    auto_resend=False,
                ))

            bg_detail = str(bg_info.get("detail") or "")
            recovered = _native_submit_result(bg_detail, flash=False)
            if recovered is not None:
                return _attach_cold(recovered)
            if bg_detail == "deferred_busy":
                _notify_fallback("Synapse 回传已暂缓（键鼠活跃中）", retry_hint, message[:420])
                return _attach_cold(_finalize(
                    {"status": "deferred_busy", "wakeChannel": "app", "app": app_name, "detail": bg_detail},
                    delivery_state="deferred",
                    receipt_detail=bg_detail,
                    auto_resend=True,
                    confirmed_not_sent=True,
                ))
            if bg_detail in ("preflight_window_hidden_no_flash", "app_not_running"):
                return _attach_cold(_finalize(
                    {"status": "deferred_no_flash" if no_flash else "not_queued", "wakeChannel": "app", "app": app_name, "detail": bg_detail},
                    delivery_state="deferred",
                    receipt_detail=bg_detail,
                    auto_resend=True,
                    confirmed_not_sent=True,
                ))
            # 旧版在写入前后共用同一错误。只有明确的写前标志可授权重试或微闪。
            if bg_detail in ("draft_not_empty", "draft_has_attachments", "session_not_matched"):
                _notify_fallback("Agent Synapse", _format_notify_subtitle(task), message[:420])
                status = "deferred_window_mismatch" if bg_detail == "session_not_matched" else "deferred_draft"
                return _finalize(
                    {"status": status, "wakeChannel": "app", "app": app_name, "detail": bg_detail},
                    delivery_state="submitted_unconfirmed", receipt_detail=bg_detail, auto_resend=False,
                )
            if bg_detail == "preflight_shared_editor_non_atomic_submit":
                ok_n = _notify_fallback(
                    "Synapse 回传已安全退避（共享输入框无法原子提交）",
                    retry_hint,
                    message[:420],
                )
                return _finalize(
                    {
                        "status": "deferred_no_flash" if no_flash else "not_queued",
                        "wakeChannel": "app",
                        "app": app_name,
                        "detail": bg_detail if ok_n else f"{bg_detail}_notify_failed",
                    },
                    delivery_state="deferred",
                    receipt_detail=bg_detail,
                    auto_resend=False,
                    confirmed_not_sent=True,
                )
            if bg_detail in ("preflight_draft_has_attachments", "preflight_draft_not_empty"):
                _notify_fallback(
                    "Synapse 回传已就绪（输入框有草稿或附件）",
                    draft_hint,
                    message[:420],
                )
                return _finalize(
                    {"status": "deferred_draft", "wakeChannel": "app", "app": app_name, "detail": bg_detail},
                    delivery_state="deferred",
                    receipt_detail=bg_detail,
                    auto_resend=True,
                    confirmed_not_sent=True,
                )
            if bg_detail in ("window_title_not_matched", "preflight_session_not_matched"):
                _notify_fallback(
                    "Synapse 回传已就绪（未定位到原会话）",
                    retry_hint,
                    message[:420],
                )
                return _finalize(
                    {"status": "deferred_window_mismatch", "wakeChannel": "app", "app": app_name, "detail": bg_detail},
                    delivery_state="deferred",
                    receipt_detail=bg_detail,
                    auto_resend=True,
                    confirmed_not_sent=True,
                )
            if bg_detail == "preflight_react_requires_active_window":
                # 共享 GUI 编辑器不具备原子提交保证，无论是否传 --no-flash 均在写前安全退避，禁止二次微闪或前台切窗粘贴
                ok_n = _notify_fallback(
                    "Synapse 回传已安全退避（不切窗激活共享编辑器）",
                    retry_hint,
                    message[:420],
                )
                return _finalize(
                    {
                        "status": "deferred_no_flash" if no_flash else "not_queued",
                        "wakeChannel": "app",
                        "app": app_name,
                        "detail": bg_detail if ok_n else f"{bg_detail}_notify_failed",
                    },
                    delivery_state="deferred",
                    receipt_detail=bg_detail,
                    auto_resend=True,
                    confirmed_not_sent=True,
                )
            if bg_detail in ("no_composer_found", "no_ax_windows"):
                # 无论是否传 --no-flash、有无会话标题或窗口过滤，均在写前安全退避，绝不跌入 wait-idle / draft-check / focus / paste / key
                ok_n = _notify_fallback(
                    "Synapse 回传已安全退避（未定位到目标输入框）",
                    retry_hint,
                    message[:420],
                )
                return _finalize(
                    {
                        "status": "deferred_no_flash" if no_flash else "deferred_window_mismatch",
                        "wakeChannel": "app",
                        "app": app_name,
                        "detail": bg_detail if ok_n else f"{bg_detail}_notify_failed",
                    },
                    delivery_state="deferred",
                    receipt_detail=str(bg_detail),
                    auto_resend=True,
                    confirmed_not_sent=True,
                )
            if bg_detail in ("ambiguous_window_title", "preflight_draft_check_unreadable"):
                ok_n = _notify_fallback(
                    "Synapse 回传已暂停（防重复或误投）",
                    retry_hint,
                    message[:420],
                )
                return _finalize(
                    {
                        "status": "deferred_no_flash" if no_flash else "not_queued",
                        "wakeChannel": "app",
                        "app": app_name,
                        "detail": bg_detail if ok_n else f"{bg_detail}_notify_failed",
                    },
                    delivery_state="deferred",
                    receipt_detail=bg_detail,
                    auto_resend=True,
                    confirmed_not_sent=True,
                )
            if no_flash:
                # 未知错误名（如未来新增的 transport_uncertain）默认按未知态禁止自动补发
                ok_n = _notify_fallback(
                    "Synapse 回传已就绪（已禁止切窗）",
                    retry_hint,
                    message[:420],
                )
                return _finalize(
                    {
                        "status": "deferred_no_flash",
                        "wakeChannel": "app",
                        "app": app_name,
                        "detail": (bg_detail or "bg_send_failed") if ok_n else f"{bg_detail or 'no_flash'}_notify_failed",
                    },
                    delivery_state="submitted_unconfirmed",
                    receipt_detail=str(bg_detail or "bg_send_failed"),
                    auto_resend=False,
                )
            # 未开 no_flash 但 bg-send 返回了未知错误：禁止盲目降级且默认按未知态禁止自动补发
            ok_n = _notify_fallback(
                "Synapse 回传未完成（未盲目切窗）",
                retry_hint,
                message[:420],
            )
            return _finalize(
                {
                    "status": "not_queued",
                    "wakeChannel": "app",
                    "app": app_name,
                    "issue": str(bg_detail or "bg_send_failed") if ok_n else "bg_send_failed_notify_failed",
                },
                delivery_state="submitted_unconfirmed",
                receipt_detail=str(bg_detail or "bg_send_failed"),
                auto_resend=False,
            )

        # 防御性收口：任何未命中的 GUI 路径一律写前安全退避，绝不跌入非原子前台切窗/粘贴/发键
        return _finalize(
            {
                "status": "deferred_no_flash" if no_flash else "not_queued",
                "wakeChannel": channel_name,
                "app": app_name,
                "detail": "preflight_shared_editor_non_atomic_submit",
            },
            delivery_state="deferred",
            receipt_detail="preflight_shared_editor_non_atomic_submit",
            auto_resend=False,
            confirmed_not_sent=True,
        )

    return _finalize(
        {"status": "not_queued", "wakeChannel": mode, "issue": "unknown_wake_mode"},
        delivery_state="deferred",
        receipt_detail="unknown_wake_mode",
        auto_resend=True,
    )
