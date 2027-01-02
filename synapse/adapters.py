"""可插拔 Agent 适配器注册表：支持原生只读监听（6 态感知）与温和可见回传唤醒。"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from . import bound_session as bound_session_mod, config as cfg_mod, receipt as receipt_mod, terminal_bg, terminal_session
from . import claude_peer, opencode_watch
from .protocol import Observation, digest

_DELIVERY_HOOKS_TLS = threading.local()
AGY_SIDECAR = "antigravity_sidecar"
_PERSIST_RECORD_ID_RE = re.compile(r"^(?:[a-f0-9]{32}|send-[a-f0-9]{12})$")
_UNSUBMITTED_RESIDUE_DETAILS = {
    "chunk_overwrite_detected",
    "text_truncated_or_mismatch",
    "cleanup_aborted_content_changed",
}
_AFTER_SUBMIT_CAUSES = {
    "clear_timeout", "clear_unstable", "clear_unreadable", "content_changed_after_submit",
    "write_unverified_cancelled", "write_unverified_timeout", "write_unverified_user_input_detected",
    "write_unverified_session_changed", "write_unverified_attachments_changed", "write_unverified_focus_changed",
}
_PROJECTION_CONTRADICTION = re.compile(
    r"(?:(?:leading|trailing)_blank_line_contradiction|internal_gap_contradiction_at_[0-9]{1,7})"
    r":top=[0-9]{1,7},tree=[0-9]{1,7}"
)


def readback_failure_fields(receipt: dict[str, Any]) -> dict[str, Any]:
    """只投影 AXTreeReader.ReadbackFailure 的诊断字段，绝不把诊断当成提交证明。"""
    raw = receipt.get("readbackFailure")
    if not isinstance(raw, dict):
        return {}
    phase, cause = raw.get("phase"), raw.get("cause")
    if not isinstance(cause, str):
        return {}
    if phase == "afterSubmit":
        if cause not in _AFTER_SUBMIT_CAUSES:
            return {}
    elif phase in ("prefix", "settle", "authorize"):
        if not (cause in ("ax_unreadable", "projection_blocks_mismatch")
                or (phase == "authorize" and cause == "top_projection_changed")
                or _PROJECTION_CONTRADICTION.fullmatch(cause)):
            return {}
    else:
        return {}
    # Swift 可省略 topUTF16。拒绝布尔值、负数、浮点数和超大计数，不接受正文或额外字段。
    clean: dict[str, Any] = {"phase": phase, "cause": cause}
    for key in ("postedUTF16", "paragraphCount", "topUTF16"):
        value = raw.get(key)
        if key == "topUTF16" and value is None:
            continue
        if type(value) is not int or not 0 <= value < 10_000_000:
            return {}
        clean[key] = value
    return {"readbackFailure": clean}


def is_unsubmitted_residue_detail(detail: Optional[str]) -> bool:
    d = str(detail or "").strip()
    return d in _UNSUBMITTED_RESIDUE_DETAILS or d.startswith("write_unverified_")


@contextmanager
def delivery_attempt_hooks(
    *,
    write_gate: Optional[Callable[[dict[str, Any]], tuple[bool, Optional[str]]]] = None,
    on_submit_observed: Optional[Callable[[dict[str, Any]], None]] = None,
    on_pre_send_abort: Optional[Callable[[dict[str, Any]], None]] = None,
    can_continue: Optional[Callable[[], tuple[bool, Optional[str]]]] = None,
):
    """线程局部投递两阶段写边界回调：在不改变 wake_caller(task, message) 签名的前提下，
    让 bus 层在目录锁下原子校验取消/截止时间并持久化在途证明。"""
    prev = getattr(_DELIVERY_HOOKS_TLS, "current", None)
    _DELIVERY_HOOKS_TLS.current = {
        "write_gate": write_gate,
        "on_submit_observed": on_submit_observed,
        "on_pre_send_abort": on_pre_send_abort,
        "can_continue": can_continue,
    }
    try:
        yield
    finally:
        _DELIVERY_HOOKS_TLS.current = prev


def _atomic_write_json_private(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_suffix(f".json.tmp.{os.getpid()}.{threading.get_ident()}")
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        try:
            os.write(fd, raw)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise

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


def _run(cmd: list[str], timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)


def find_wake_cli(agent: str) -> Optional[str]:
    """原会话唤醒使用当前进程 PATH，与协议执行扩充后的搜索目录分开。"""
    if agent not in cfg_mod.CLI_CAPABLE_AGENTS:
        return None
    path = shutil.which(agent)
    if agent == "agy" and not path:
        path = shutil.which(str(Path.home() / ".local/bin/agy"))
    return path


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
    # 新监听器须独立声明实收依据。仅实现 observe 不能证明发往原会话的消息已到达。
    receipt_backend: Optional[str] = None
    requires_binding = False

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
    receipt_backend = "zcode_sqlite"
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

# AGY 瞬时/重试型错误宽限窗口：
# - 单步静默宽限默认 900s（15 分钟），覆盖真实 5m 流空闲超时 + 退避重试 + 模型思考落盘间隔（如实证 8m41s）；
# - 连续瞬时错误总窗口默认上限 1800s（30 分钟），覆盖多轮 attempt 恢复（如实证 13m17s）同时杜绝无限等待。
DEFAULT_AGY_TRANSIENT_ERROR_GRACE_SECONDS = 900.0
DEFAULT_AGY_TRANSIENT_ERROR_MAX_WINDOW_SECONDS = 1800.0

_AGY_TERMINAL_ERROR_RE = re.compile(
    r"\bfatal\b"
    r"|\b(?:permanent|non[-_ ]?retryable|unrecoverable)\b"
    r"|\b(?:max\s+retries\s+exceeded|retries\s+exhausted|retry\s+limit\s+(?:reached|exceeded)|all\s+retry\s+attempts\s+failed|gave\s+up\s+after)\b"
    r"|\b(?:invalid[-_ ]?api[-_ ]?key|api\s+key\s+not\s+valid|permission[-_ ]?denied|forbidden|unauthenticated|account\s+suspended|billing\s+disabled|insufficient[-_ ]?quota)\b"
    r"|\b(?:401\s+unauthorized|403\s+forbidden|400\s+bad\s+request)\b"
    r"|\b(?:context[-_ ]?(?:length|window)[-_ ]?exceeded|prompt\s+too\s+long|token\s+limit\s+exceeded|invalid[-_ ]?request|invalid[-_ ]?argument|unsupported[-_ ]?model|model[-_ ]?not[-_ ]?found|content[-_ ]?policy|safety[-_ ]?block|blocked\s+by\s+safety)\b"
    r"|\bmodel_failed\b",
    re.I,
)
_AGY_RETRY_ATTEMPT_RE = re.compile(
    r"\bapi\s+error\s*\(\s*attempt\s+(\d+)\s*\)"
    r"|\bretrying\b[^\n]{0,40}?\battempt\s+(\d+)\b"
    r"|\(\s*attempt\s+(\d+)\s*\)",
    re.I,
)
_AGY_TRANSIENT_NETWORK_RE = re.compile(
    r"tls\s+handshake\s+timeout|handshake\s+timeout|tls\s+timeout"
    r"|net/http:"
    r"|\bunexpected\s+eof\b|\beof\b"
    r"|broken\s+pipe"
    r"|connection\s+(?:reset|refused|closed|aborted|timed?\s*out)"
    r"|(?:read|write|dial)\s+tcp\b"
    r"|i/o\s+timeout|client\.timeout|context\s+deadline\s+exceeded|deadline\s+exceeded"
    r"|socket\s+hang\s+up"
    r"|\b(?:econnreset|etimedout|econnrefused|epipe|ehostunreach|enetunreach)\b"
    r"|http2:|\bgoaway\b|proxyconnect"
    r"|network\s+(?:is\s+unreachable|error|timeout|jitter|reset)"
    r"|temporary\s+failure\s+in\s+name\s+resolution",
    re.I,
)
_AGY_TRANSIENT_STREAM_RE = re.compile(
    r"stream\s+idle\s+timeout|stream\s+reading\s+error|unspecified\s+provider\s+reason"
    r"|temporarily\s+unavailable|service\s+unavailable|bad\s+gateway|gateway\s+timeout"
    r"|upstream\s+(?:timeout|error|reset|unavailable)"
    r"|overloaded|server\s+busy|please\s+try\s+again|try\s+again\s+later",
    re.I,
)
_AGY_TRANSIENT_RATE_LIMIT_RE = re.compile(
    r"(?:status|http|code|error)\s*[:=]?\s*(?:408|429|500|502|503|504|520|522|524)\b"
    r"|\b(?:rate[-_ ]?limit(?:ed)?|too\s+many\s+requests|resource[-_ ]?exhausted)\b",
    re.I,
)
_AGY_TRANSIENT_MODEL_OUTPUT_RE = re.compile(
    r"model\s+output\s+error.*?(?:try\s+again|cannot\s+both\s+be\s+empty)",
    re.I | re.S,
)
_AGY_TERMINAL_GRPC_CODES = {3, 5, 7, 9, 12, 16}
_AGY_TRANSIENT_GRPC_CODES = {4, 8, 14}


def _agy_transient_error_windows(
    grace_override: Optional[float] = None,
    max_window_override: Optional[float] = None,
) -> tuple[float, float]:
    grace = DEFAULT_AGY_TRANSIENT_ERROR_GRACE_SECONDS
    max_win = DEFAULT_AGY_TRANSIENT_ERROR_MAX_WINDOW_SECONDS
    raw_grace = (os.environ.get("SYNAPSE_AGY_TRANSIENT_ERROR_GRACE_SECONDS") or "").strip()
    if raw_grace:
        try:
            grace = max(0.0, float(raw_grace))
        except ValueError:
            pass
    raw_max = (os.environ.get("SYNAPSE_AGY_TRANSIENT_ERROR_MAX_WINDOW_SECONDS") or "").strip()
    if raw_max:
        try:
            max_win = max(0.0, float(raw_max))
        except ValueError:
            pass
    if grace_override is not None:
        grace = max(0.0, float(grace_override))
    if max_window_override is not None:
        max_win = max(0.0, float(max_window_override))
    return grace, max_win


def _parse_iso_timestamp(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if value >= 0 else None
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _sanitize_agy_error_detail(raw: str, max_len: int = 240) -> str:
    compact = re.sub(r"\s+", " ", (raw or "").strip())
    if len(compact) > max_len:
        return compact[: max_len - 3] + "..."
    return compact


def classify_agy_error(row: dict[str, Any]) -> dict[str, Any]:
    """区分 AGY 瞬时/可重试错误（TLS 握手超时、EOF、broken pipe、stream idle timeout、attempt N、429/5xx 等）与终态不可恢复错误。"""
    raw_error = str(row.get("error") or "").strip()
    raw_content = str(row.get("content") or "").strip()
    combined = "\n".join(part for part in (raw_error, raw_content) if part)
    lower = combined.lower()
    error_code = row.get("error_code")
    int_code = error_code if isinstance(error_code, int) and not isinstance(error_code, bool) else None
    detail = _sanitize_agy_error_detail(raw_error or raw_content)

    m_att = _AGY_RETRY_ATTEMPT_RE.search(combined)
    attempt: Optional[int] = None
    if m_att:
        for grp in m_att.groups():
            if grp:
                try:
                    attempt = int(grp)
                except ValueError:
                    attempt = None
                break

    if _AGY_TERMINAL_ERROR_RE.search(lower):
        return {
            "isError": True,
            "transient": False,
            "category": "terminal_fatal",
            "attempt": attempt,
            "errorCode": error_code,
            "detail": detail,
        }

    is_net = bool(_AGY_TRANSIENT_NETWORK_RE.search(lower))
    if int_code in _AGY_TERMINAL_GRPC_CODES and not is_net and attempt is None:
        return {
            "isError": True,
            "transient": False,
            "category": "terminal_error_code",
            "attempt": attempt,
            "errorCode": error_code,
            "detail": detail,
        }

    if attempt is not None:
        return {
            "isError": True,
            "transient": True,
            "category": "transient_retry_attempt",
            "attempt": attempt,
            "errorCode": error_code,
            "detail": detail,
        }
    if is_net:
        return {
            "isError": True,
            "transient": True,
            "category": "transient_network",
            "attempt": None,
            "errorCode": error_code,
            "detail": detail,
        }
    if _AGY_TRANSIENT_STREAM_RE.search(lower):
        return {
            "isError": True,
            "transient": True,
            "category": "transient_stream",
            "attempt": None,
            "errorCode": error_code,
            "detail": detail,
        }
    if _AGY_TRANSIENT_RATE_LIMIT_RE.search(lower):
        return {
            "isError": True,
            "transient": True,
            "category": "transient_rate_limit",
            "attempt": None,
            "errorCode": error_code,
            "detail": detail,
        }
    if _AGY_TRANSIENT_MODEL_OUTPUT_RE.search(lower):
        return {
            "isError": True,
            "transient": True,
            "category": "transient_model_output",
            "attempt": None,
            "errorCode": error_code,
            "detail": detail,
        }
    if int_code in _AGY_TRANSIENT_GRPC_CODES:
        return {
            "isError": True,
            "transient": True,
            "category": "transient_grpc_code",
            "attempt": None,
            "errorCode": error_code,
            "detail": detail,
        }
    return {
        "isError": True,
        "transient": False,
        "category": "terminal_error",
        "attempt": None,
        "errorCode": error_code,
        "detail": detail,
    }


def classify_agy_event(row: dict[str, Any]) -> dict[str, Any]:
    """将单条 AGY 转录行分类为结构化事件，供实时观察、诊断和复核复用。"""
    rtype = row.get("type")
    source = row.get("source")
    status = row.get("status")
    step = row.get("step_index")
    if rtype == "USER_INPUT" and source == "USER_EXPLICIT":
        return {"kind": "user_input", "step": step, "isProgress": False, "isError": False}
    if rtype == "ERROR_MESSAGE":
        err_info = classify_agy_error(row)
        return {
            "kind": "transient_error" if err_info["transient"] else "terminal_error",
            "step": step,
            "isProgress": False,
            "isError": True,
            "errorInfo": err_info,
        }
    if (rtype, source) == ("PLANNER_RESPONSE", "MODEL"):
        if row.get("error") or status == "ERROR":
            err_info = classify_agy_error(row)
            return {
                "kind": "transient_error" if err_info["transient"] else "terminal_error",
                "step": step,
                "isProgress": False,
                "isError": True,
                "errorInfo": err_info,
            }
        if status in {"CANCELED", "CANCELLED"}:
            return {"kind": "planner_canceled", "step": step, "isProgress": False, "isError": False}
        tcs = row.get("tool_calls")
        if isinstance(tcs, list) and tcs:
            return {"kind": "planner_tool_call", "step": step, "isProgress": True, "isError": False}
        if status == "DONE" and str(row.get("content") or "").strip():
            return {"kind": "planner_reply", "step": step, "isProgress": True, "isError": False}
        return {"kind": "planner_progress", "step": step, "isProgress": True, "isError": False}
    if rtype == "GENERIC":
        return {
            "kind": "bg_task_start" if status == "RUNNING" else "tool_result",
            "step": step,
            "isProgress": True,
            "isError": False,
        }
    if rtype in {"TOOL_CALL", "TOOL_RESULT"}:
        return {"kind": "tool_progress", "step": step, "isProgress": True, "isError": False}
    if rtype == "SYSTEM_MESSAGE":
        return {"kind": "system_message", "step": step, "isProgress": True, "isError": False}
    if rtype == "CHECKPOINT":
        return {"kind": "checkpoint", "step": step, "isProgress": True, "isError": False}
    return {"kind": "other", "step": step, "isProgress": False, "isError": False}


_AGY_MESSAGE_HEADER = re.compile(
    r"(?:The following is a <SYSTEM_MESSAGE>[^\r\n]*\s+)?"
    r"(?:<SYSTEM_MESSAGE>\s+)?"
    r"\[Message\] (?:timestamp=\S+ )?sender=(\S+) priority=(\S+) content="
)
_AGY_TASK_FINISH = re.compile(
    r'Task id "([^"]+)" (?:was )?(?:finished|completed|failed|cancelled|canceled|killed|terminated)\b',
    re.I,
)
_AGY_RESTART_NOTICE = re.compile(
    r"\[Notice\] All your (?:subagents and )?background tasks have been stopped due to server restart\."
)


def _agy_system_callback(row: dict[str, Any], known: set[str]) -> Optional[tuple[str, str]]:
    """只认本轮派生的任务回调和宿主重启通知。正文中引用的任务、发件人不能改变其他任务的状态。"""
    if row.get("source") not in (None, "SYSTEM") or row.get("status") not in (None, "DONE"):
        return None
    content = str(row.get("content") or "").strip()
    header = _AGY_MESSAGE_HEADER.match(content)
    if header:
        sender, priority = header.groups()
        payload = content[header.end():]
        if sender == "system":
            if priority in {"MESSAGE_PRIORITY_LOW", "MESSAGE_PRIORITY_NORMAL"} and _AGY_RESTART_NOTICE.match(payload):
                return "restart", ""
            return None
        if sender not in known:
            return None
        if AGYTargetAdapter._STILL_RUNNING_RE.match(payload):
            return "progress", sender
        # 子任务、计时器可直接返回任意正文。只结算信封上的一个发送者。
        return "finish", sender

    # 旧转录没有信封，只接受从首字符开始的、带有本轮确切任务 ID 的完成记录。
    finish = _AGY_TASK_FINISH.match(content)
    if finish and finish.group(1) in known:
        return "finish", finish.group(1)
    return None


def _agy_killed_subagents(args: dict[str, Any], output: str) -> set[str]:
    """跨轮终止子任务时，只有明确指定 ID 且全部成功的回执足以识别迟到消息。"""
    ids = args.get("ConversationIds")
    if args.get("Action") != "kill" or not isinstance(ids, list) or not ids:
        return set()
    if not all(isinstance(item, str) and item for item in ids):
        return set()
    killed = re.match(
        r"(?:(?:Created At|Completed At):[^\n]*\n)*Successfully killed (\d+) subagent\(s\) and their descendants\.",
        output,
    )
    if killed and killed.group(1) == str(len(ids)) and len(set(ids)) == len(ids):
        return set(ids)
    return set()


def _analyze_agy_turn(
    rows: list[dict[str, Any]],
    *,
    anchor: int,
    marker: Optional[str] = None,
    expected_sha256: Optional[str] = None,
    file_mtime: Optional[float] = None,
    now: Optional[float] = None,
    transient_grace_seconds: Optional[float] = None,
    transient_max_window_seconds: Optional[float] = None,
) -> dict[str, Any]:
    """只读分析单个 AGY 轮次。观察、终答复查与错误恢复共享同一条请求边界。"""
    found_anchor = False
    anchor_error: Optional[str] = None
    saw_activity = False
    last_step = anchor
    final_step: Optional[int] = None
    final_text = ""
    canceled_step: Optional[int] = None
    boundary_step: Optional[int] = None
    boundary_reason: Optional[str] = None

    # 状态查询或取消可能先完成，系统回调后到。已知 ID 只在本轮有效。
    known_bg_tasks: set[str] = set()
    # 控制台只读核验请求和终答之间的系统回调，归属判断统一留在监听器。
    callbacks: list[tuple[int, str]] = []
    pending_bg_tasks: set[str] = set()
    pending_bg_steps: set[int] = set()
    pending_tool_calls: list[dict[str, Any]] = []
    conditional_timers: dict[str, str] = {}

    error_step: Optional[int] = None
    error_detail = ""
    error_is_transient = False
    error_category = ""
    error_attempt: Optional[int] = None
    error_streak_first_ts: Optional[float] = None
    error_last_ts: Optional[float] = None
    error_streak_count = 0
    total_transient_errors = 0
    total_errors = 0
    non_error_progress_steps: list[int] = []
    error_records: list[dict[str, Any]] = []

    def _clear_active_error() -> None:
        nonlocal error_step, error_detail, error_is_transient, error_category, error_attempt
        nonlocal error_streak_first_ts, error_last_ts, error_streak_count
        error_step = None
        error_detail = ""
        error_is_transient = False
        error_category = ""
        error_attempt = None
        error_streak_first_ts = None
        error_last_ts = None
        error_streak_count = 0

    def _record_error_row(step_idx: int, row_obj: dict[str, Any], *, companion_empty_ok: bool) -> None:
        nonlocal error_step, error_detail, error_is_transient, error_category, error_attempt
        nonlocal error_streak_first_ts, error_last_ts, error_streak_count
        nonlocal total_transient_errors, total_errors, final_step, final_text, canceled_step
        final_step = None
        final_text = ""
        canceled_step = None
        row_ts = _parse_iso_timestamp(row_obj.get("created_at") or row_obj.get("timestamp"))
        raw_err = str(row_obj.get("error") or "").strip()
        raw_cnt = str(row_obj.get("content") or "").strip()
        is_empty_companion = (
            companion_empty_ok
            and not raw_err
            and not raw_cnt
            and row_obj.get("error_code") is None
            and error_step is not None
            and error_is_transient
        )
        if is_empty_companion:
            err_info = {
                "isError": True,
                "transient": True,
                "category": error_category or "transient_stream",
                "attempt": error_attempt,
                "errorCode": None,
                "detail": error_detail,
            }
        else:
            err_info = classify_agy_error(row_obj)

        if error_step is None:
            error_streak_first_ts = row_ts
            error_streak_count = 1
        else:
            if error_streak_first_ts is None:
                error_streak_first_ts = row_ts
            error_streak_count += 1
        if row_ts is not None:
            error_last_ts = row_ts
        error_step = step_idx
        error_detail = err_info["detail"]
        error_is_transient = bool(err_info["transient"])
        error_category = str(err_info["category"])
        error_attempt = err_info["attempt"]
        total_errors += 1
        if error_is_transient:
            total_transient_errors += 1
        error_records.append({
            "step": step_idx,
            "transient": error_is_transient,
            "category": error_category,
            "attempt": error_attempt,
            "detail": error_detail,
            "ts": row_ts,
        })

    clean_marker = marker.strip() if isinstance(marker, str) and marker.strip() else None
    clean_sha = expected_sha256.strip() if isinstance(expected_sha256, str) and expected_sha256.strip() else None

    for row in rows:
        step = row.get("step_index")
        if not isinstance(step, int) or isinstance(step, bool):
            continue
        if step == anchor:
            if found_anchor:
                anchor_error = "anchor_duplicate"
                break
            text = AGYTargetAdapter._extract_user_request(row)
            if not text:
                anchor_error = "anchor_not_user_input"
                break
            if clean_marker is not None and not text.startswith(clean_marker):
                anchor_error = "anchor_marker_mismatch"
                break
            if clean_sha is not None and digest(text) != clean_sha:
                anchor_error = "anchor_sha256_mismatch"
                break
            found_anchor = True
            continue
        if not found_anchor or step < anchor:
            continue

        rtype = row.get("type")
        source = row.get("source")
        status = row.get("status")
        content = str(row.get("content") or "")

        if rtype == "USER_INPUT" and source == "USER_EXPLICIT":
            boundary_step, boundary_reason = step, "crossed_new_user_input"
            break
        if rtype == "SYSTEM_MESSAGE":
            callback = _agy_system_callback(row, known_bg_tasks)
            if callback is None:
                # 独立请求也会经 SYSTEM_MESSAGE 到达。必须在清空原终答、错误或任务之前截断。
                boundary_step, boundary_reason = step, "unrelated_system_message"
                break
            callbacks.append((step, digest(content)))
            event, sender = callback
            if event == "restart":
                if not pending_bg_tasks and not pending_bg_steps:
                    continue
                pending_bg_tasks.clear()
                pending_bg_steps.clear()
                conditional_timers.clear()
            elif sender not in pending_bg_tasks:
                continue
            elif event == "finish":
                pending_bg_tasks.discard(sender)
                conditional_timers.pop(sender, None)
                for timer_id, cond in list(conditional_timers.items()):
                    if cond.lower() == "any" or cond == sender:
                        pending_bg_tasks.discard(timer_id)
                        conditional_timers.pop(timer_id, None)

        saw_activity = True
        if step > last_step:
            last_step = step

        if rtype == "GENERIC":
            final_step = None
            final_text = ""
            _clear_active_error()
            canceled_step = None
            non_error_progress_steps.append(step)
            matched_call = pending_tool_calls.pop(0) if pending_tool_calls else None
            matched_name = str(matched_call.get("name") or "") if isinstance(matched_call, dict) else ""
            matched_args = matched_call.get("args") if isinstance(matched_call, dict) and isinstance(matched_call.get("args"), dict) else {}
            if status == "RUNNING":
                m_bg = AGYTargetAdapter._BG_TASK_START_RE.search(content)
                if m_bg:
                    tid = m_bg.group(1)
                    known_bg_tasks.add(tid)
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
                    m_sub = AGYTargetAdapter._SUBAGENT_CREATE_RE.match(content)
                    if m_sub:
                        known_bg_tasks.add(m_sub.group(1))
                        pending_bg_tasks.add(m_sub.group(1))
                if matched_name == "manage_subagents" and status == "DONE" and not row.get("error"):
                    killed = _agy_killed_subagents(matched_args, content)
                    known_bg_tasks.update(killed)
                    pending_bg_tasks.difference_update(killed)
                for tid in AGYTargetAdapter._BG_TASK_CANCELLED_RE.findall(content):
                    pending_bg_tasks.discard(tid)
                    conditional_timers.pop(tid, None)
                m_done = AGYTargetAdapter._BG_TASK_STATUS_DONE_RE.search(content)
                if m_done:
                    pending_bg_tasks.discard(m_done.group(1))
                    conditional_timers.pop(m_done.group(1), None)
        elif rtype in {"TOOL_CALL", "TOOL_RESULT"}:
            final_step = None
            final_text = ""
            _clear_active_error()
            canceled_step = None
            non_error_progress_steps.append(step)
            if status == "RUNNING":
                pending_bg_steps.add(step)
            else:
                pending_bg_steps.discard(step)
        elif rtype in {"CHECKPOINT", "SYSTEM_MESSAGE"}:
            final_step = None
            final_text = ""
            _clear_active_error()
            canceled_step = None
            non_error_progress_steps.append(step)
        elif rtype == "ERROR_MESSAGE":
            _record_error_row(step, row, companion_empty_ok=True)
        elif (rtype, source) == ("PLANNER_RESPONSE", "MODEL"):
            tcs = row.get("tool_calls")
            if row.get("error") or status == "ERROR":
                pending_tool_calls = []
                _record_error_row(step, row, companion_empty_ok=False)
            elif status in {"CANCELED", "CANCELLED"}:
                pending_tool_calls = []
                canceled_step = step
                final_step = None
                final_text = ""
                _clear_active_error()
            else:
                if isinstance(tcs, list) and tcs:
                    pending_tool_calls = [tc for tc in tcs if isinstance(tc, dict)]
                else:
                    pending_tool_calls = []
                _clear_active_error()
                canceled_step = None
                non_error_progress_steps.append(step)
                if status == "DONE" and not tcs:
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

    grace_sec, max_window_sec = _agy_transient_error_windows(
        grace_override=transient_grace_seconds,
        max_window_override=transient_max_window_seconds,
    )
    transient_grace_active = False
    transient_grace_remaining: Optional[float] = None
    transient_idle_elapsed: Optional[float] = None
    transient_total_elapsed: Optional[float] = None

    if error_step is not None and error_is_transient:
        internal_span = (
            max(0.0, error_last_ts - error_streak_first_ts)
            if (error_last_ts is not None and error_streak_first_ts is not None)
            else 0.0
        )
        if now is not None:
            effective_last_ts = error_last_ts if error_last_ts is not None else file_mtime
            idle_elapsed = max(0.0, float(now) - effective_last_ts) if effective_last_ts is not None else 0.0
        else:
            wall_now = time.time()
            if file_mtime is not None:
                if error_last_ts is not None and abs(file_mtime - error_last_ts) <= 60.0 and error_last_ts <= wall_now + 60.0:
                    effective_last_ts = max(error_last_ts, file_mtime)
                else:
                    effective_last_ts = file_mtime
            else:
                effective_last_ts = error_last_ts if (error_last_ts is not None and error_last_ts <= wall_now + 60.0) else None
            idle_elapsed = max(0.0, wall_now - effective_last_ts) if effective_last_ts is not None else 0.0

        total_elapsed = internal_span + idle_elapsed
        transient_idle_elapsed = round(idle_elapsed, 3)
        transient_total_elapsed = round(total_elapsed, 3)
        within_step_grace = grace_sec > 0.0 and idle_elapsed < grace_sec
        within_total_cap = max_window_sec <= 0.0 or total_elapsed < max_window_sec
        transient_grace_active = within_step_grace and within_total_cap
        if transient_grace_active:
            rem_step = max(0.0, grace_sec - idle_elapsed)
            rem_cap = max(0.0, max_window_sec - total_elapsed) if max_window_sec > 0.0 else rem_step
            transient_grace_remaining = round(min(rem_step, rem_cap), 3)
        else:
            transient_grace_remaining = 0.0

    has_pending_bg = bool(pending_bg_tasks or pending_bg_steps)
    proof = "".join(f"{step}:{sha}\n" for step, sha in callbacks if final_step and step < final_step)
    return {
        "foundAnchor": found_anchor,
        "anchorError": anchor_error,
        "sawActivity": saw_activity,
        "lastStep": last_step,
        "finalStep": final_step,
        "finalText": final_text,
        "callbackSha256": digest(proof) if proof else "",
        "canceledStep": canceled_step,
        "boundaryStep": boundary_step,
        "boundaryReason": boundary_reason,
        "crossedUserInputStep": boundary_step if boundary_reason == "crossed_new_user_input" else None,
        "hasPendingBackground": has_pending_bg,
        "pendingBgTasks": sorted(pending_bg_tasks),
        "pendingBgSteps": sorted(pending_bg_steps),
        "errorStep": error_step,
        "errorDetail": error_detail,
        "errorIsTransient": error_is_transient,
        "errorCategory": error_category,
        "errorAttempt": error_attempt,
        "errorStreakCount": error_streak_count,
        "totalTransientErrors": total_transient_errors,
        "totalErrors": total_errors,
        "transientGraceActive": transient_grace_active,
        "transientGraceRemainingSeconds": transient_grace_remaining,
        "transientIdleElapsedSeconds": transient_idle_elapsed,
        "transientTotalElapsedSeconds": transient_total_elapsed,
        "nonErrorProgressSteps": non_error_progress_steps,
        "errorRecords": error_records,
    }


def _resolve_agy_binding_inputs(
    binding: dict[str, Any],
    *,
    settled_sequence: Optional[int] = None,
    marker: Optional[str] = None,
    expected_sha256: Optional[str] = None,
    target_session: Optional[str] = None,
    reject_settled_statuses: bool = True,
) -> tuple[Optional[dict[str, Any]], Optional[tuple[str, bool]]]:
    """解析并校验 AGY 复核入参（同时兼容传入 binding 字典或完整 task 字典）。"""
    if not isinstance(binding, dict):
        return None, ("invalid_binding", False)

    task_status = str(binding.get("status") or "").strip().lower()
    task_event = str(binding.get("event") or "").strip().lower()
    target_agent = str(binding.get("targetAgent") or "").strip().lower()
    if target_agent and target_agent != "agy":
        return None, ("unsupported_target_agent", False)
    if reject_settled_statuses:
        if task_status == "cancelled" or task_event == "cancelled":
            return None, ("task_cancelled", True)
        if task_status == "interrupted" or task_event == "interrupted":
            return None, ("task_interrupted", True)
        if task_status in {"done", "notified", "woken", "queued"} or task_event == "stop":
            return None, ("already_settled_stop", True)

    if "binding" in binding and isinstance(binding.get("binding"), dict) and "anchor" not in binding:
        inner = binding["binding"]
        eff_marker = marker if marker is not None else binding.get("marker")
        eff_sha = expected_sha256 if expected_sha256 is not None else binding.get("sha256")
        eff_session = target_session if target_session is not None else binding.get("targetSession")
        eff_settled = settled_sequence
        if eff_settled is None and isinstance(binding.get("replySequence"), int) and not isinstance(binding.get("replySequence"), bool):
            eff_settled = int(binding["replySequence"])
    else:
        inner = binding
        eff_marker = marker if marker is not None else inner.get("marker")
        eff_sha = expected_sha256 if expected_sha256 is not None else inner.get("sha256")
        eff_session = target_session if target_session is not None else (inner.get("targetSession") or inner.get("session"))
        eff_settled = settled_sequence

    anchor = inner.get("anchor")
    if not isinstance(anchor, int) or isinstance(anchor, bool) or anchor < 0:
        return None, ("invalid_anchor", False)

    if eff_settled is not None:
        if not isinstance(eff_settled, int) or isinstance(eff_settled, bool) or eff_settled < anchor:
            return None, ("invalid_settled_sequence", False)

    raw_transcript = inner.get("transcript")
    adapter = AGYTargetAdapter()
    session_str = str(eff_session or "").strip()
    path: Optional[Path] = None

    if session_str:
        try:
            expected_path = adapter._transcript_path(session_str)
        except ValueError:
            return None, ("invalid_agy_path", False)
        if raw_transcript is not None and str(raw_transcript).strip():
            raw_str = str(raw_transcript).strip()
            if ".." in Path(raw_str).parts:
                return None, ("invalid_agy_path", False)
            resolved = Path(raw_str).expanduser().resolve()
            if resolved != expected_path:
                return None, ("transcript_path_mismatch", False)
        path = expected_path
    else:
        if not isinstance(raw_transcript, str) or not raw_transcript.strip():
            return None, ("transcript_missing", False)
        raw_str = raw_transcript.strip()
        if ".." in Path(raw_str).parts:
            return None, ("invalid_agy_path", False)
        path = Path(raw_str).expanduser().resolve()

    return {
        "anchor": anchor,
        "path": path,
        "marker": str(eff_marker) if isinstance(eff_marker, str) and eff_marker.strip() else None,
        "expectedSha256": str(eff_sha) if isinstance(eff_sha, str) and eff_sha.strip() else None,
        "targetSession": session_str or None,
        "settledSequence": eff_settled,
    }, None


def summarize_agy_turn(
    binding: dict[str, Any],
    *,
    marker: Optional[str] = None,
    expected_sha256: Optional[str] = None,
    target_session: Optional[str] = None,
    now: Optional[float] = None,
) -> dict[str, Any]:
    """纯只读导出同锚点 AGY 轮次结构化摘要（含 transientError 实时元数据），供状态诊断与观察复用。"""
    resolved, err = _resolve_agy_binding_inputs(
        binding,
        marker=marker,
        expected_sha256=expected_sha256,
        target_session=target_session,
        reject_settled_statuses=False,
    )
    if err is not None or resolved is None:
        reason, terminal_confirmed = err or ("invalid_binding", False)
        return {
            "state": "unverifiable",
            "reason": reason,
            "anchor": None,
            "lastSequence": None,
            "replySequence": None,
            "replySha256": None,
            "transientErrorCount": 0,
            "transientError": None,
            "pendingBackgroundCount": 0,
            "crossedNewUserInput": False,
            "terminalConfirmed": terminal_confirmed,
        }

    path: Path = resolved["path"]
    anchor: int = resolved["anchor"]
    if not path.is_file():
        return {
            "state": "unverifiable",
            "reason": "transcript_missing",
            "anchor": anchor,
            "lastSequence": None,
            "replySequence": None,
            "replySha256": None,
            "transientErrorCount": 0,
            "transientError": None,
            "pendingBackgroundCount": 0,
            "crossedNewUserInput": False,
            "terminalConfirmed": False,
        }
    try:
        st = path.stat()
        if st.st_size == 0:
            return {
                "state": "unverifiable",
                "reason": "transcript_empty",
                "anchor": anchor,
                "lastSequence": None,
                "replySequence": None,
                "replySha256": None,
                "transientErrorCount": 0,
                "transientError": None,
                "pendingBackgroundCount": 0,
                "crossedNewUserInput": False,
                "terminalConfirmed": False,
            }
        rows = AGYTargetAdapter._read_rows(path)
    except OSError:
        return {
            "state": "unverifiable",
            "reason": "transcript_unreadable",
            "anchor": anchor,
            "lastSequence": None,
            "replySequence": None,
            "replySha256": None,
            "transientErrorCount": 0,
            "transientError": None,
            "pendingBackgroundCount": 0,
            "crossedNewUserInput": False,
            "terminalConfirmed": False,
        }
    if not rows:
        return {
            "state": "unverifiable",
            "reason": "transcript_empty",
            "anchor": anchor,
            "lastSequence": None,
            "replySequence": None,
            "replySha256": None,
            "transientErrorCount": 0,
            "transientError": None,
            "pendingBackgroundCount": 0,
            "crossedNewUserInput": False,
            "terminalConfirmed": False,
        }

    analysis = _analyze_agy_turn(
        rows,
        anchor=anchor,
        marker=resolved["marker"],
        expected_sha256=resolved["expectedSha256"],
        file_mtime=st.st_mtime,
        now=now,
    )
    if analysis["anchorError"]:
        return {
            "state": "unverifiable",
            "reason": analysis["anchorError"],
            "anchor": anchor,
            "lastSequence": None,
            "replySequence": None,
            "replySha256": None,
            "transientErrorCount": 0,
            "transientError": None,
            "pendingBackgroundCount": 0,
            "crossedNewUserInput": False,
            "terminalConfirmed": False,
        }
    if not analysis["foundAnchor"]:
        return {
            "state": "unverifiable",
            "reason": "anchor_missing",
            "anchor": anchor,
            "lastSequence": None,
            "replySequence": None,
            "replySha256": None,
            "transientErrorCount": 0,
            "transientError": None,
            "pendingBackgroundCount": 0,
            "crossedNewUserInput": False,
            "terminalConfirmed": False,
        }

    transient_meta: Optional[dict[str, Any]] = None
    if analysis["errorStep"] is not None and analysis["errorIsTransient"]:
        transient_meta = {
            "active": bool(analysis["transientGraceActive"]),
            "sequence": analysis["errorStep"],
            "attempt": analysis["errorAttempt"],
            "category": analysis["errorCategory"],
            "detail": analysis["errorDetail"],
            "streakCount": analysis["errorStreakCount"],
            "totalCount": analysis["totalTransientErrors"],
            "graceRemainingSeconds": analysis["transientGraceRemainingSeconds"],
        }

    if analysis["finalStep"] is not None and not analysis["hasPendingBackground"]:
        state = "stop"
        reason = "verified_final_reply"
        terminal = True
    elif analysis["canceledStep"] is not None:
        state = "interrupted"
        reason = "turn_canceled"
        terminal = True
    elif analysis["boundaryStep"] is not None:
        reason = analysis["boundaryReason"]
        if analysis["errorStep"] is not None and not analysis["errorIsTransient"] and not analysis["hasPendingBackground"]:
            state = "error"
        else:
            state = "interrupted"
        terminal = True
    elif analysis["hasPendingBackground"]:
        state = "working"
        reason = "pending_subagent_or_bg_task"
        terminal = False
    elif analysis["errorStep"] is not None:
        if analysis["transientGraceActive"]:
            state = "working"
            reason = "transient_retry_in_progress"
            terminal = False
        else:
            state = "error"
            reason = "transient_retry_grace_expired" if analysis["errorIsTransient"] else "terminal_error_confirmed"
            terminal = True
    else:
        state = "working" if analysis["sawActivity"] else "pending"
        reason = "activity_in_progress" if analysis["sawActivity"] else "awaiting_activity"
        terminal = False

    return {
        "state": state,
        "reason": reason,
        "anchor": anchor,
        "lastSequence": analysis["lastStep"],
        "replySequence": analysis["finalStep"] if state == "stop" else None,
        "replySha256": digest(analysis["finalText"]) if state == "stop" else None,
        "transientErrorCount": analysis["totalTransientErrors"],
        "transientError": transient_meta,
        "pendingBackgroundCount": len(analysis["pendingBgTasks"]) + len(analysis["pendingBgSteps"]),
        "crossedNewUserInput": analysis["crossedUserInputStep"] is not None,
        "nextUserInputSequence": analysis["crossedUserInputStep"],
        "terminalConfirmed": terminal,
    }


def recheck_agy_error_settlement(
    binding: dict[str, Any],
    *,
    settled_sequence: Optional[int] = None,
    allow_live_grace: bool = False,
    marker: Optional[str] = None,
    expected_sha256: Optional[str] = None,
    target_session: Optional[str] = None,
    now: Optional[float] = None,
) -> dict[str, Any]:
    """
    严格在 binding['anchor'] 之后且绝不跨越新请求（或取消）的范围内只读核验已落盘 error 终态：
    - 同锚点后续出现非错误进展或合法终答时，返回 superseded=True 与 state="working" / "stop"（附校验通过的 replyText/replySequence/replySha256）；
    - 无后续进展的真实失败保持 superseded=False, state="error", terminalConfirmed=True；
    - 遇取消、新请求截断、路径/锚点/内容篡改、转录缺失时严格拦停并给出明确原因，纯只读零落盘。
    """
    def _result(
        *,
        superseded: bool,
        state: str,
        reason: str,
        terminal_confirmed: bool,
        reply_text: Optional[str] = None,
        reply_seq: Optional[int] = None,
        reply_sha: Optional[str] = None,
        callback_sha: str = "",
        last_seq: Optional[int] = None,
        transient_count: int = 0,
        anchor_val: Optional[int] = None,
        settled_val: Optional[int] = None,
        crossed_user_input: bool = False,
        next_user_seq: Optional[int] = None,
        pending_bg_count: int = 0,
        latest_err_seq: Optional[int] = None,
        latest_err_detail: Optional[str] = None,
        latest_err_transient: Optional[bool] = None,
    ) -> dict[str, Any]:
        return {
            "superseded": superseded,
            "state": state,
            "reason": reason,
            "replyText": reply_text,
            "replySequence": reply_seq,
            "replySha256": reply_sha,
            **({"callbackSha256": callback_sha} if callback_sha else {}),
            "lastSequence": last_seq,
            "transientErrorCount": transient_count,
            "terminalConfirmed": terminal_confirmed,
            "anchor": anchor_val,
            "settledSequence": settled_val,
            "crossedNewUserInput": crossed_user_input,
            "nextUserInputSequence": next_user_seq,
            "pendingBackgroundCount": pending_bg_count,
            "latestErrorSequence": latest_err_seq,
            "latestErrorDetail": latest_err_detail,
            "latestErrorTransient": latest_err_transient,
        }

    resolved, err = _resolve_agy_binding_inputs(
        binding,
        settled_sequence=settled_sequence,
        marker=marker,
        expected_sha256=expected_sha256,
        target_session=target_session,
    )
    if err is not None or resolved is None:
        reason, terminal_confirmed = err or ("invalid_binding", False)
        return _result(
            superseded=False,
            state="unverifiable",
            reason=reason,
            terminal_confirmed=terminal_confirmed,
            settled_val=settled_sequence if isinstance(settled_sequence, int) and not isinstance(settled_sequence, bool) else None,
        )

    anchor: int = resolved["anchor"]
    path: Path = resolved["path"]
    eff_settled: Optional[int] = resolved["settledSequence"]

    if not path.is_file():
        return _result(
            superseded=False,
            state="unverifiable",
            reason="transcript_missing",
            terminal_confirmed=False,
            anchor_val=anchor,
            settled_val=eff_settled,
        )
    try:
        st = path.stat()
        if st.st_size == 0:
            return _result(
                superseded=False,
                state="unverifiable",
                reason="transcript_empty",
                terminal_confirmed=False,
                anchor_val=anchor,
                settled_val=eff_settled,
            )
        rows = AGYTargetAdapter._read_rows(path)
    except OSError:
        return _result(
            superseded=False,
            state="unverifiable",
            reason="transcript_unreadable",
            terminal_confirmed=False,
            anchor_val=anchor,
            settled_val=eff_settled,
        )
    if not rows:
        return _result(
            superseded=False,
            state="unverifiable",
            reason="transcript_empty",
            terminal_confirmed=False,
            anchor_val=anchor,
            settled_val=eff_settled,
        )

    analysis = _analyze_agy_turn(
        rows,
        anchor=anchor,
        marker=resolved["marker"],
        expected_sha256=resolved["expectedSha256"],
        file_mtime=st.st_mtime,
        now=now,
    )

    if analysis["anchorError"]:
        return _result(
            superseded=False,
            state="unverifiable",
            reason=str(analysis["anchorError"]),
            terminal_confirmed=False,
            anchor_val=anchor,
            settled_val=eff_settled,
        )
    if not analysis["foundAnchor"]:
        return _result(
            superseded=False,
            state="unverifiable",
            reason="anchor_missing",
            terminal_confirmed=False,
            anchor_val=anchor,
            settled_val=eff_settled,
        )

    last_step: int = analysis["lastStep"]
    transient_count: int = analysis["totalTransientErrors"]
    crossed_step: Optional[int] = analysis["boundaryStep"]
    user_step: Optional[int] = analysis["crossedUserInputStep"]
    crossed_flag = user_step is not None
    pending_bg_count = len(analysis["pendingBgTasks"]) + len(analysis["pendingBgSteps"])
    err_step: Optional[int] = analysis["errorStep"]
    err_detail: Optional[str] = analysis["errorDetail"] or None
    err_transient: Optional[bool] = analysis["errorIsTransient"] if err_step is not None else None
    progress_steps: list[int] = analysis["nonErrorProgressSteps"]
    had_progress_after_settled = (
        any(s > eff_settled for s in progress_steps) if eff_settled is not None else bool(progress_steps)
    )

    # 新请求在已结算步号之前或同位，说明该步号已越界。
    if eff_settled is not None and crossed_step is not None and crossed_step <= eff_settled:
        return _result(
            superseded=False,
            state="unverifiable",
            reason=analysis["boundaryReason"],
            terminal_confirmed=True,
            last_seq=last_step,
            transient_count=transient_count,
            anchor_val=anchor,
            settled_val=eff_settled,
            crossed_user_input=crossed_flag,
            next_user_seq=user_step,
            pending_bg_count=pending_bg_count,
            latest_err_seq=err_step,
            latest_err_detail=err_detail,
            latest_err_transient=err_transient,
        )

    # 1. 同锚点且未越界、无未完成后台任务/子 Agent 时已收敛出合法最终回复
    final_step: Optional[int] = analysis["finalStep"]
    final_text: str = analysis["finalText"]
    if (
        final_step is not None
        and not analysis["hasPendingBackground"]
        and (eff_settled is None or final_step > eff_settled)
    ):
        return _result(
            superseded=True,
            state="stop",
            reason="verified_final_reply",
            terminal_confirmed=True,
            reply_text=final_text,
            reply_seq=final_step,
            reply_sha=digest(final_text),
            callback_sha=analysis["callbackSha256"],
            last_seq=last_step,
            transient_count=transient_count,
            anchor_val=anchor,
            settled_val=eff_settled,
            crossed_user_input=crossed_flag,
            next_user_seq=user_step,
            pending_bg_count=0,
            latest_err_seq=None,
            latest_err_detail=None,
            latest_err_transient=None,
        )

    # 2. 本轮被模型/用户取消 -> 严禁推翻或恢复
    if analysis["canceledStep"] is not None:
        return _result(
            superseded=False,
            state="unverifiable",
            reason="turn_canceled",
            terminal_confirmed=True,
            last_seq=last_step,
            transient_count=transient_count,
            anchor_val=anchor,
            settled_val=eff_settled,
            crossed_user_input=crossed_flag,
            next_user_seq=user_step,
            pending_bg_count=pending_bg_count,
            latest_err_seq=err_step,
            latest_err_detail=err_detail,
            latest_err_transient=err_transient,
        )

    # 3. 尚未产出合法终答即遇新请求，禁止取走下一轮回复。
    if crossed_step is not None:
        if err_step is not None and not had_progress_after_settled and not analysis["hasPendingBackground"]:
            return _result(
                superseded=False,
                state="error",
                reason=analysis["boundaryReason"],
                terminal_confirmed=True,
                last_seq=last_step,
                transient_count=transient_count,
                anchor_val=anchor,
                settled_val=eff_settled,
                crossed_user_input=crossed_flag,
                next_user_seq=user_step,
                pending_bg_count=pending_bg_count,
                latest_err_seq=err_step,
                latest_err_detail=err_detail,
                latest_err_transient=err_transient,
            )
        return _result(
            superseded=False,
            state="unverifiable",
            reason=analysis["boundaryReason"],
            terminal_confirmed=True,
            last_seq=last_step,
            transient_count=transient_count,
            anchor_val=anchor,
            settled_val=eff_settled,
            crossed_user_input=crossed_flag,
            next_user_seq=user_step,
            pending_bg_count=pending_bg_count,
            latest_err_seq=err_step,
            latest_err_detail=err_detail,
            latest_err_transient=err_transient,
        )

    # 4. settled_sequence 越过当前转录末尾（文件截断或错文件）
    if eff_settled is not None and last_step < eff_settled:
        return _result(
            superseded=False,
            state="unverifiable",
            reason="settled_sequence_not_found",
            terminal_confirmed=False,
            last_seq=last_step,
            transient_count=transient_count,
            anchor_val=anchor,
            settled_val=eff_settled,
            crossed_user_input=False,
            next_user_seq=None,
            pending_bg_count=pending_bg_count,
            latest_err_seq=err_step,
            latest_err_detail=err_detail,
            latest_err_transient=err_transient,
        )

    # 5. 同锚点且未越界：仍有未完成的后台任务/子 Agent -> 原 error 未终结，保持 working
    if analysis["hasPendingBackground"]:
        return _result(
            superseded=True,
            state="working",
            reason="pending_subagent_or_bg_task",
            terminal_confirmed=False,
            last_seq=last_step,
            transient_count=transient_count,
            anchor_val=anchor,
            settled_val=eff_settled,
            crossed_user_input=False,
            next_user_seq=None,
            pending_bg_count=pending_bg_count,
            latest_err_seq=err_step,
            latest_err_detail=err_detail,
            latest_err_transient=err_transient,
        )

    # 6. 同锚点当前存在未覆盖的活跃错误
    if err_step is not None:
        if allow_live_grace and analysis["errorIsTransient"]:
            if analysis["transientGraceActive"]:
                return _result(
                    superseded=True,
                    state="working",
                    reason="transient_retry_in_progress",
                    terminal_confirmed=False,
                    last_seq=last_step,
                    transient_count=transient_count,
                    anchor_val=anchor,
                    settled_val=eff_settled,
                    crossed_user_input=False,
                    next_user_seq=None,
                    pending_bg_count=0,
                    latest_err_seq=err_step,
                    latest_err_detail=err_detail,
                    latest_err_transient=True,
                )
            return _result(
                superseded=False,
                state="error",
                reason="transient_retry_grace_expired",
                terminal_confirmed=True,
                last_seq=last_step,
                transient_count=transient_count,
                anchor_val=anchor,
                settled_val=eff_settled,
                crossed_user_input=False,
                next_user_seq=None,
                pending_bg_count=0,
                latest_err_seq=err_step,
                latest_err_detail=err_detail,
                latest_err_transient=True,
            )
        reason_str = (
            "later_terminal_error_confirmed"
            if (eff_settled is not None and err_step > eff_settled and had_progress_after_settled)
            else "terminal_error_confirmed"
        )
        return _result(
            superseded=False,
            state="error",
            reason=reason_str,
            terminal_confirmed=True,
            last_seq=last_step,
            transient_count=transient_count,
            anchor_val=anchor,
            settled_val=eff_settled,
            crossed_user_input=False,
            next_user_seq=None,
            pending_bg_count=0,
            latest_err_seq=err_step,
            latest_err_detail=err_detail,
            latest_err_transient=err_transient,
        )

    # 7. 同锚点且无活跃错误、已有后续非错误进展 -> 已恢复执行，等待最终合法回复
    if had_progress_after_settled:
        return _result(
            superseded=True,
            state="working",
            reason="subsequent_activity_resumed",
            terminal_confirmed=False,
            last_seq=last_step,
            transient_count=transient_count,
            anchor_val=anchor,
            settled_val=eff_settled,
            crossed_user_input=False,
            next_user_seq=None,
            pending_bg_count=0,
            latest_err_seq=None,
            latest_err_detail=None,
            latest_err_transient=None,
        )

    return _result(
        superseded=False,
        state="unverifiable",
        reason="no_post_anchor_activity",
        terminal_confirmed=False,
        last_seq=last_step,
        transient_count=transient_count,
        anchor_val=anchor,
        settled_val=eff_settled,
        crossed_user_input=False,
        next_user_seq=None,
        pending_bg_count=0,
        latest_err_seq=None,
        latest_err_detail=None,
        latest_err_transient=None,
    )


class AGYTargetAdapter(TargetAdapter):
    name = "agy"
    receipt_backend = "agy_transcript"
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
    _STILL_RUNNING_RE = re.compile(r"\b(?:background command is still running|still running after)\b", re.I)

    classify_event = staticmethod(classify_agy_event)
    classify_error = staticmethod(classify_agy_error)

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
        delivery = task.get("dispatchDelivery")
        if isinstance(delivery, dict) and delivery.get("via") == AGY_SIDECAR:
            from . import agy_sidecar
            home = cfg_mod.home_root()
            folder = home / "dispatches" / task["task"]
            proof = agy_sidecar.verified_record_submission(folder, task, dispatch=True)
            if not proof or delivery.get("receiptVerified") is not True or delivery.get("deliveryState") != "delivered_verified":
                raise ValueError("sidecar_dispatch_unproven")
            # 保留 prepare 之后、真正写入之前的外部同标记重复检测。存储指纹仍取写前快照。
            baseline = delivery["receiptBaseline"]
            scan = receipt_mod.find_authoritative_matches(
                "agy", task["targetSession"], {**baseline, "baseline": {**baseline["baseline"], "step": after}},
                "", sys.modules[__name__],
                expected_sha=expected, composer_channel=False,
            )
            if (not agy_sidecar.verified_anchor(home, proof, delivery, scan)
                    or delivery["receiptAnchor"] <= after or marker != f"[synapse:{task['task']}]"):
                raise ValueError("sidecar_dispatch_anchor_unverified")
            return {"anchor": delivery["receiptAnchor"], "transcript": str(path)}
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

    def summarize_turn(self, task_or_binding: dict[str, Any], *, now: Optional[float] = None) -> dict[str, Any]:
        return summarize_agy_turn(task_or_binding, now=now)

    def recheck_error_settlement(
        self,
        task_or_binding: dict[str, Any],
        *,
        settled_sequence: Optional[int] = None,
        allow_live_grace: bool = False,
        now: Optional[float] = None,
    ) -> dict[str, Any]:
        return recheck_agy_error_settlement(
            task_or_binding,
            settled_sequence=settled_sequence,
            allow_live_grace=allow_live_grace,
            now=now,
        )

    def observe(self, task: dict[str, Any]) -> Observation:
        path = self._transcript_path(task["targetSession"])
        anchor = task["binding"]["anchor"]
        marker = task["marker"].strip()
        expected = task["sha256"]
        if not path.is_file():
            return Observation("waiting_target", anchor, "target_transcript_missing")
        try:
            st = path.stat()
            if st.st_size == 0:
                return Observation("waiting_target", anchor, "target_transcript_empty")
            rows = self._read_rows(path)
        except OSError:
            return Observation("waiting_target", anchor, "target_transcript_unreadable")
        if not rows:
            return Observation("waiting_target", anchor, "target_transcript_empty")

        analysis = _analyze_agy_turn(
            rows,
            anchor=anchor,
            marker=marker,
            expected_sha256=expected,
            file_mtime=st.st_mtime,
        )
        if not analysis["foundAnchor"] or analysis["anchorError"]:
            return Observation("interrupted", anchor)
        if analysis["finalStep"] is not None and not analysis["hasPendingBackground"]:
            return Observation("stop", analysis["finalStep"], analysis["finalText"],
                               callback_sha256=analysis["callbackSha256"])
        if analysis["canceledStep"] is not None:
            return Observation("interrupted", analysis["canceledStep"])
        if analysis["boundaryStep"] is not None:
            if analysis["errorStep"] is not None and not analysis["errorIsTransient"] and not analysis["hasPendingBackground"]:
                return Observation("error", analysis["errorStep"], analysis["errorDetail"])
            return Observation("interrupted", anchor, interruption_reason=(
                "unrelated_system_message" if analysis["boundaryReason"] == "unrelated_system_message" else ""
            ))
        if analysis["errorStep"] is not None and not analysis["hasPendingBackground"]:
            if analysis["transientGraceActive"]:
                return Observation("working", analysis["errorStep"])
            return Observation("error", analysis["errorStep"], analysis["errorDetail"])
        return Observation(
            "working" if (analysis["sawActivity"] or analysis["hasPendingBackground"]) else "pending",
            analysis["lastStep"],
        )

    def watch_paths(self, task: dict[str, Any]) -> list[Path]:
        path = self._transcript_path(task["targetSession"])
        return [path.parent, path]


# MARK: - 3. Codex 适配器（只读 state_5.sqlite + rollout.jsonl）

class CodexTargetAdapter(TargetAdapter):
    name = "codex"
    receipt_backend = "codex_rollout"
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

    @staticmethod
    def _verified_anchor(delivery: dict[str, Any], line: int, sha: str, mode: str) -> bool:
        return (delivery.get("submitObserved") is True and delivery.get("receiptVerified") is True
                and delivery.get("deliveryState") == "delivered_verified"
                and delivery.get("receiptAnchor") == line and delivery.get("expectedSha256") == sha
                and delivery.get("receiptMatchMode") == mode)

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
        delivery = task.get("dispatchDelivery") or {}
        modes = receipt_mod.codex_message_matches(
            rows, target_session, after, expected, composer_channel=delivery.get("composerChannel") is True,
        )
        matches: list[int] = []
        for line_no, obj in rows:
            mode = modes.get(line_no)
            if not mode:
                continue
            text = self._extract_message_text(obj["payload"], "user")
            if not text:
                continue
            body = text if mode == "exact_sha256" else receipt_mod.codex_composer_unescape(text)
            if not body.startswith(marker):
                continue
            # 不能让 confirm 绕过提交证明检查，或把未认领的同文当成已验证的派单。
            if mode in receipt_mod.CODEX_PROOF_REQUIRED_MODES and not self._verified_anchor(delivery, line_no, expected, mode):
                raise ValueError("missing_or_ambiguous_dispatch")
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
                    delivery = task["dispatchDelivery"]
                    mode = delivery.get("receiptMatchMode")
                    if mode in receipt_mod.CODEX_PROOF_REQUIRED_MODES:
                        if not self._verified_anchor(delivery, anchor, expected, mode):
                            return Observation("interrupted", anchor)
                        unesc = receipt_mod.codex_composer_unescape(text)
                    else:
                        unesc = receipt_mod.codex_classic_unescape(text)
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
    receipt_backend = "claude_jsonl"
    description = "Claude Code CLI / 终端会话（只读 projects JSONL 监听）"

    @staticmethod
    def projects_dir() -> Path:
        return Path(os.environ.get("CLAUDE_PROJECTS_DIR") or terminal_session._claude_dir() / "projects").expanduser().resolve()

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
        if row.get("type") == "api-request-blob":
            return None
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

    def bind(self, task: dict[str, Any], *, _snapshot: Optional[list] = None) -> dict[str, Any]:
        path = Path(task["baseline"]["jsonl"])
        after = task["baseline"]["line"]
        marker = task["marker"].strip()
        expected = task["sha256"]
        target_session = str(task.get("targetSession") or "").strip()
        if target_session and path.name != f"{target_session}.jsonl":
            raise ValueError("claude_session_path_mismatch")
        delivery = task.get("dispatchDelivery") or {}
        if delivery.get("via") == claude_peer.CHANNEL:
            baseline = delivery.get("receiptBaseline") or {}
            proof = baseline.get("baseline") or {}
            if (not baseline.get("claudePeerSender") or baseline.get("session") != target_session
                    or not baseline.get("storeFingerprint") or delivery.get("receiptVerified") is not True
                    or baseline.get("claudePeerClaim") != delivery.get("receiptId")
                    or proof.get("jsonl") != str(path) or proof.get("line", -1) < after
                    or delivery.get("expectedSha256") != expected or delivery.get("submitObserved") is not True):
                raise ValueError("claude_peer_proof_missing")
            scan = receipt_mod.find_authoritative_matches(
                "claude", target_session, baseline, "", sys.modules[__name__], expected_sha=expected,
                _claude_snapshot=_snapshot,
            )
            anchors = scan.get("anchors") or []
            if (len(anchors) != 1 or delivery.get("receiptAnchor") != anchors[0]
                    or not receipt_mod.anchor_uncontested(
                        cfg_mod.home_root(), "claude", delivery["receiptId"], target_session, expected,
                        baseline, scan, require_owner=True,
                    )):
                raise ValueError("missing_or_ambiguous_dispatch")
            return {"anchor": anchors[0], "jsonl": str(path), "via": claude_peer.CHANNEL}
        matches: list[int] = []
        for line_no, obj in self._read_lines(path):
            if line_no <= after or obj.get("turnOrigin") == "peer":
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

        if task["binding"].get("via") == claude_peer.CHANNEL:
            return self._observe_peer(task, rows)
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

    def _observe_peer(self, task: dict[str, Any], rows: list) -> Observation:
        """仅沿本轮消息的父链跟踪。工具调用和中间文字不算终答。"""
        anchor = task["binding"]["anchor"]
        try:
            if self.bind(task, _snapshot=rows) != task["binding"]:
                return Observation("interrupted", anchor)
        except (OSError, ValueError):
            return Observation("interrupted", anchor)
        if task["binding"]["jsonl"] != task["baseline"]["jsonl"]:
            return Observation("interrupted", anchor)
        parent = None
        last = anchor
        for line, row in rows:
            if line < anchor or row.get("sessionId") != task["targetSession"] or row.get("isSidechain"):
                continue
            if line == anchor:
                parent = row.get("uuid")
                continue
            kind = row.get("type")
            if kind == "user":
                msg = row.get("message") or {}
                blocks = msg.get("content") if isinstance(msg, dict) else None
                if not (isinstance(blocks, list) and blocks and all(
                        isinstance(b, dict) and b.get("type") == "tool_result" for b in blocks)):
                    return Observation("interrupted", anchor)
            if not parent or row.get("parentUuid") != parent or not row.get("uuid"):
                continue
            parent = row["uuid"]
            last = line
            if kind == "assistant":
                msg = row.get("message") or {}
                extracted = self._extract_text(row, "assistant")
                if (extracted and extracted[0] and not extracted[1] and isinstance(msg, dict)
                        and msg.get("stop_reason") in ("end_turn", "stop_sequence")):
                    return Observation("stop", line, extracted[0])
        return Observation("working" if last > anchor else "pending", last)

    def watch_paths(self, task: dict[str, Any]) -> list[Path]:
        path = Path(task["binding"]["jsonl"])
        return [path.parent, path]


class OpenCodeTargetAdapter(TargetAdapter):
    name = "opencode"
    description = "OpenCode 原会话（显式 HTTP 回环绑定，只读核验本轮终答）"
    requires_binding = True
    receipt_backend = "opencode_http"
    baseline = staticmethod(opencode_watch.baseline)
    bind = staticmethod(opencode_watch.bind)
    observe = staticmethod(opencode_watch.observe)
    storage_ready = staticmethod(opencode_watch.storage_ready)
    request_id = staticmethod(opencode_watch.request_id)
    pending_attempt = staticmethod(opencode_watch.pending_attempt)
    delivery_record = staticmethod(opencode_watch.delivery_record)

    def watch_paths(self, task: dict[str, Any]) -> list[Path]:
        # 服务没有本地可观察文件。空列表使 await_terminal 使用有界定时等待。
        return []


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

    def caller_agents(self) -> set[str]:
        return self.names() | set(cfg_mod.BUILTIN_AGENT_WAKE_MODES)

    def prepare_blocked_reason(self, name: str, policy: dict[str, Any], session: Optional[str] = None) -> str:
        """清单中不假设会话存在。实际登记时才检查指定会话，之后还须由监听器核实基线。"""
        if not policy["allowed"]:
            return policy["blockedReason"]
        if name not in self.names():
            return "prepare_watch_unsupported"
        if name in bound_session_mod.BOUND_PROTOCOLS or self.get(name).requires_binding:
            if policy["effectiveMode"] == "cli":
                return "cli_session_binding_unsupported"
            if policy["effectiveMode"] == "notify":
                return "notify_only"
            if session is not None:
                binding = bound_session_mod.get_binding(name, session, include_revoked=True)
                if not binding:
                    return "binding_not_found"
                if binding.get("revokedAt"):
                    return "binding_revoked"
        return ""

    def describe(self, cfg: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
        user_cfg = cfg if cfg is not None else cfg_mod.load_config()
        out: list[dict[str, Any]] = []
        for name in sorted(self._targets):
            a = self._targets[name]
            out.append({
                "agent": name,
                "description": a.description,
                "requiresBinding": a.requires_binding,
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
REGISTRY.register(OpenCodeTargetAdapter())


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


_PROTOCOL_MARKER_PREFIX_RE = re.compile(r"^\[synapse:[0-9a-f]{32}\]\s*")
_PROVEN_CLEARED_BG_DETAILS: dict[str, str] = {
    "submit_unconfirmed_flash_cleared": "app_gentle_flash",
    "submit_unconfirmed_skylight_cleared": "app_bg_skylight",
    "submit_unconfirmed_ax_press_cleared": "app_bg_zero_focus",
    "submit_unconfirmed_pid_cleared": "app_bg_zero_focus",
}
_VALID_VERIFIED_BG_DETAILS: set[str] = {
    "ax_press_zero_focus",
    "ax_press_zero_focus_verified",
    "post_to_pid_zero_focus_verified",
    "skylight_zero_raise_verified",
    "ax_value_and_press",
}
_WAITABLE_SILENT_PREFLIGHT_DETAILS: set[str] = {
    "preflight_session_not_matched",
    "target_session_not_active",
    "preflight_draft_not_empty",
    "preflight_draft_present",
    "preflight_draft_has_attachments",
    "preflight_attachments_present",
}

# 只有明确的写前证据才可转入被动等窗。不能把 launch-app 的风险拒绝、
# 错误或未知回执加入可重试集合，旧任务仍按原有规则禁止重发。
_AGY_WINDOW_WAIT_REASONS = {
    "app_not_running": "preflight_agy_not_running",
    "no_ax_windows": "preflight_agy_no_window",
    "preflight_window_hidden_no_flash": "preflight_agy_window_hidden",
    "no_composer_found": "preflight_agy_composer_loading",
}
AGY_WINDOW_WAIT_DETAILS = frozenset(_AGY_WINDOW_WAIT_REASONS.values())


def _agy_window_evidence(response: dict[str, Any]) -> bool:
    return (
        response.get("action") == "bg-send"
        and _expected_builtin_bundle_id(str(response.get("app") or "")) == "com.google.antigravity"
        and all(response.get(key, False) is False for key in (
            "submitObserved", "receiptVerified", "sessionSwitched", "focusStolen", "activationObserved",
        ))
        and response.get("receiptBaseline") is None
        and response.get("readbackFailure") is None
        and response.get("coldStart") is None
    )


def _agy_window_preflight(
    response: Optional[dict[str, Any]], returncode: int, *, probe: bool, pinned_pid: Optional[int] = None,
) -> Optional[str]:
    """返回可等候的写前原因。探测阶段不携带正文，允许等待输入框加载。"""
    if not response or returncode != 1 or response.get("ok") is not False or not _agy_window_evidence(response):
        return None
    detail = str(response.get("detail") or "")
    pid = response.get("pid")
    if detail == "app_not_running":
        # 进程在探测后、写前退出时，执行器可能回显 --pid，也可能未返回 PID。
        if pid is None or (type(pid) is int and pid == pinned_pid):
            return _AGY_WINDOW_WAIT_REASONS[detail]
        return None
    if type(pid) is not int or pid <= 0 or response.get("sessionSwitched") is not False:
        return None
    if pinned_pid is not None and pid != pinned_pid:
        return None
    if detail in {"no_ax_windows", "preflight_window_hidden_no_flash"} or probe:
        if detail in _WAITABLE_SILENT_PREFLIGHT_DETAILS or detail == "deferred_busy":
            return detail
        return _AGY_WINDOW_WAIT_REASONS.get(detail)
    return None


def _strip_protocol_marker(text: str) -> str:
    """剥离正文开头原始协议 marker（[synapse:<32hex>]），避免任何用户通知外泄协议头。"""
    return _PROTOCOL_MARKER_PREFIX_RE.sub("", text or "", count=1).strip()


def _resolve_delivery_kind(task: dict[str, Any], message: str) -> str:
    explicit = str(task.get("deliveryKind") or "").strip().lower()
    if explicit in ("dispatch", "reply", "message", "result"):
        return explicit
    if task.get("lastWakeMessage") or task.get("groupId") or task.get("_isGroupWake"):
        return "result"
    if _PROTOCOL_MARKER_PREFIX_RE.match((message or "").lstrip()):
        return "dispatch"
    if task.get("replyToMessageId"):
        return "reply"
    if str(task.get("task") or "").startswith("send-"):
        return "message"
    return "result"


def _delivery_kind_label(kind: str) -> str:
    return {
        "dispatch": "派单",
        "reply": "回复",
        "message": "消息",
        "result": "回传",
    }.get(kind, "消息")


_CONFIRMED_PRE_WRITE_FALLBACK_REASONS: set[str] = {
    "deferred_busy",
    "preflight_draft_not_empty",
    "preflight_draft_has_attachments",
    "terminal_draft_not_empty",
    "preflight_session_not_matched",
    "window_title_not_matched",
    "ambiguous_window_title",
    "preflight_draft_check_unreadable",
    "no_composer_found",
    "no_ax_windows",
    "missing_session_locator",
    "preflight_shared_editor_non_atomic_submit",
    "preflight_react_requires_active_window",
    "wait_timeout",
    "missing_gui_bin_or_app",
    "unknown_target_session",
    "terminal_bg_unavailable",
    "terminal_bg_unsupported_host",
    "tui_requires_window_filter_for_paste",
    "no_flash_blocked",
    "stale_pane_id",
    "stale_tab_id",
    "pane_not_found",
    "ambiguous_terminal_pane",
    "missing_terminal_locator",
    "plain_shell_not_agent",
    "target_process_exited",
    "agent_process_mismatch",
    "session_mismatch",
    "session_binding_unverifiable",
    "terminal_state_unverifiable",
}
_UNCERTAIN_POST_WRITE_FALLBACK_REASONS: set[str] = {
    "bg_send_timeout",
    "bg_send_uncertain",
    "bg_send_invalid_receipt",
    "bg_send_failed",
    "rpc_response_lost",
    "rpc_write_partial",
    "submit_unconfirmed",
    "draft_not_empty",
    "draft_has_attachments",
    "session_not_matched",
}


def _load_group_summary_for_notification(task: dict[str, Any]) -> Optional[dict[str, int]]:
    """从真实业务汇总结构（task.groupSummary 或落盘 group.json）读取完成数/异常数/取消数，不暴露内部 ID 或命令。"""
    gs = task.get("groupSummary")
    if isinstance(gs, dict) and type(gs.get("total")) is int and gs["total"] > 0:
        return {
            "total": int(gs["total"]),
            "done": int(gs.get("done") or 0),
            "error": int(gs.get("error") or 0),
            "cancelled": int(gs.get("cancelled") or 0),
            "other": int(gs.get("other") or 0),
        }
    gid = task.get("groupId")
    if isinstance(gid, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", gid) and gid not in (".", ".."):
        gfile = cfg_mod.home_root() / "groups" / gid / "group.json"
        if os.path.isfile(gfile):
            try:
                gdata = json.loads(gfile.read_text(encoding="utf-8"))
                tasks_map = gdata.get("tasks") if isinstance(gdata, dict) else None
                if isinstance(tasks_map, dict) and tasks_map:
                    done_c = err_c = can_c = oth_c = 0
                    for info in tasks_map.values():
                        if not isinstance(info, dict):
                            oth_c += 1
                            continue
                        ev = str(info.get("event") or info.get("status") or "").strip().lower()
                        if ev in ("stop", "done", "completed", "ok"):
                            done_c += 1
                        elif ev in ("cancelled", "canceled"):
                            can_c += 1
                        elif ev in ("error", "failed", "interrupted", "timeout"):
                            err_c += 1
                        else:
                            oth_c += 1
                    total_c = int(gdata.get("groupSize") or len(tasks_map))
                    return {
                        "total": total_c,
                        "done": done_c,
                        "error": err_c,
                        "cancelled": can_c,
                        "other": oth_c,
                    }
            except Exception:
                pass
    gsize = task.get("groupSize")
    if type(gsize) is int and gsize > 0:
        return {"total": gsize, "done": 0, "error": 0, "cancelled": 0, "other": gsize}
    return None


def _format_group_counts_clause(summary: Optional[dict[str, int]]) -> str:
    if not summary:
        return "本组汇总结果已就绪"
    total = summary.get("total", 0)
    done = summary.get("done", 0)
    err = summary.get("error", 0)
    can = summary.get("cancelled", 0)
    parts: list[str] = []
    if done > 0:
        parts.append(f"已完成 {done} 项")
    if err > 0:
        parts.append(f"异常 {err} 项")
    if can > 0:
        parts.append(f"已取消 {can} 项")
    if not parts:
        return f"共 {total} 项任务已结束"
    return f"共 {total} 项任务（{'，'.join(parts)}）"


def _build_fallback_notification_payload(
    task: dict[str, Any],
    kind: str,
    app_name: str,
    reason_code: str,
    *,
    session_tag: str = "",
) -> tuple[str, str, str]:
    """构造精简、去重、无协议 marker/内部 ID/原文/命令外泄的兜底通知：
    严格区分“写后投递待确认”“写入中断待核查”“确知写前未送达/回传已就绪”三类语义。"""
    is_group = bool(kind == "result" and (task.get("groupId") or task.get("_isGroupWake")))
    label = "汇总回传" if is_group else _delivery_kind_label(kind)
    subtitle = _format_notify_subtitle(task)
    target_app = (app_name or "目标应用").strip()
    sess_prefix = f"[{session_tag}] " if session_tag else ""
    reason_short_map = {
        "deferred_busy": "键鼠活跃中",
        "preflight_draft_not_empty": "输入框有草稿",
        "preflight_draft_has_attachments": "输入框有附件",
        "terminal_draft_not_empty": "终端有草稿",
        "preflight_session_not_matched": "未定位到原会话",
        "window_title_not_matched": "未定位到目标窗口",
        "ambiguous_window_title": "窗口存在同名歧义",
        "preflight_draft_check_unreadable": "草稿状态不可读",
        "no_composer_found": "未定位到输入框",
        "no_ax_windows": "未找到目标窗口",
        "missing_session_locator": "缺少会话定位条件",
        "preflight_shared_editor_non_atomic_submit": "共享输入框安全退避",
        "preflight_react_requires_active_window": "不切窗安全退避",
        "unsubmitted_residue": "输入框存在未提交残文",
        "bg_send_timeout": "等待回执超时",
        "bg_send_uncertain": "投递状态未知",
        "bg_send_invalid_receipt": "回执异常",
        "bg_send_failed": "投递状态未知",
        "rpc_response_lost": "回执丢失",
        "rpc_write_partial": "传输中断",
        "submit_unconfirmed": "待核查是否已送达",
        "wait_timeout": "候投超时未送达",
        "missing_gui_bin_or_app": "桌面引擎不可用",
        "unknown_target_session": "未知目标会话",
        "terminal_bg_unavailable": "终端后台通道不可用",
        "terminal_bg_unsupported_host": "缺少窗格归属证明",
        "tui_requires_window_filter_for_paste": "需指定终端窗口",
        "no_flash_blocked": "已禁止切窗",
    }
    is_residue = (reason_code == "unsubmitted_residue") or is_unsubmitted_residue_detail(reason_code)
    is_uncertain_post_write = (
        not is_residue
        and (
            reason_code in _UNCERTAIN_POST_WRITE_FALLBACK_REASONS
            or reason_code.startswith("submit_unconfirmed")
            or reason_code not in _CONFIRMED_PRE_WRITE_FALLBACK_REASONS
        )
    )

    if is_residue:
        short_reason = "输入框存在未提交残文"
    elif reason_code.startswith("submit_unconfirmed"):
        short_reason = "待核查是否已送达"
    else:
        short_reason = reason_short_map.get(reason_code, "请先核查目标会话")

    if is_residue:
        title = f"Synapse {label}写入中断待核查（{short_reason}）"
    elif is_uncertain_post_write:
        title = f"Synapse {label}投递待确认（{short_reason}）"
    elif kind == "result":
        title = f"Synapse {label}已就绪（{short_reason}）"
    else:
        title = f"Synapse {label}未送达（{short_reason}）"

    group_clause = _format_group_counts_clause(_load_group_summary_for_notification(task)) if is_group else ""

    if is_residue:
        if is_group:
            body = f"{sess_prefix}{group_clause}；向 {target_app} 写入中断，输入框可能留有未提交残文，已禁止自动重发。请打开目标会话或任务监控台核查，切勿重复发送。"
        else:
            body = f"{sess_prefix}向 {target_app} 写入中断，输入框可能留有未提交残文，已禁止自动重发。请先打开目标会话核查，切勿重复发送。"
    elif is_uncertain_post_write:
        if is_group:
            body = f"{sess_prefix}{group_clause}；已向 {target_app} 发起投递但未收到确认回执，目标会话可能已收到。请先打开目标会话或任务监控台核查，切勿盲目重复发送。"
        else:
            body = f"{sess_prefix}已向 {target_app} 发起{label}投递但未收到确认回执，目标会话可能已收到。请先打开目标会话核查，切勿盲目重复发送。"
    elif is_group:
        body = f"{sess_prefix}{group_clause}，因 {target_app} 暂未就绪未自动写入，请打开目标会话或任务监控台查看汇总结果。"
    elif reason_code in {"preflight_draft_not_empty", "preflight_draft_has_attachments", "terminal_draft_not_empty"}:
        body = f"{sess_prefix}已保留 {target_app} 原有草稿或附件，本次{label}未写入。"
    elif reason_code == "wait_timeout":
        body = f"{sess_prefix}目标会话在等待期限内未就绪，本次{label}未写入，已停止等待。"
    elif kind == "result":
        body = f"{sess_prefix}任务已完成，因 {target_app} 暂未就绪未自动写入，请直接到目标会话或任务监控台查看结果。"
    else:
        body = f"{sess_prefix}目标窗口 {target_app} 暂未就绪，已安全暂停写入，未修改原有草稿。"

    return title, subtitle, body


def post_terminal_wait_timeout_notification(
    task: dict[str, Any],
    *,
    kind: str,
    app_name: str,
    record_id: str,
    session_tag: str = "",
) -> Optional[str]:
    """候投最终超时失败时发出 1 条去重、无协议 marker/正文外泄的终态提示，返回唯一 fallbackNotificationId。"""
    nid = f"{_FALLBACK_NOTIFY_PREFIX}{record_id}-wait-timeout"
    title, subtitle, body = _build_fallback_notification_payload(
        task, kind, app_name, "wait_timeout", session_tag=session_tag
    )
    if send_macos_notification is _ORIGINAL_SEND_MACOS_NOTIFICATION:
        outcome, _ = _send_macos_notification_detailed(
            title, subtitle, body, task_id=record_id, notification_id=nid
        )
        return nid if outcome in ("sent", "uncertain") else None
    try:
        ok = bool(send_macos_notification(title, subtitle, body, task_id=record_id, notification_id=nid))
    except TypeError:
        ok = bool(send_macos_notification(title, subtitle, body, task_id=record_id))
    return nid if ok else None


def read_verified_native_submit_proof(
    proof_path: Optional[str],
    *,
    expected_attempt_id: Optional[str] = None,
    expected_sha256: Optional[str] = None,
    expected_app: Optional[str] = None,
) -> tuple[bool, Optional[dict[str, Any]]]:
    """严格只读核验由原生引擎原子落盘的本方提交归属证明（0o600 + O_NOFOLLOW + UID + attemptId + SHA-256 + 有效提交 detail）。
    绝不以目标会话实收替代本方提交证明；任何校验不通过一律返回 (False, None)。"""
    if not proof_path or not isinstance(proof_path, str):
        return False, None
    p = Path(proof_path)
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(p), flags)
    except OSError:
        return False, None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False, None
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            return False, None
        if (st.st_mode & 0o077) != 0:
            return False, None
        raw = os.read(fd, 131072)
    except OSError:
        return False, None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False, None
    if not isinstance(data, dict):
        return False, None
    if data.get("version") != 1:
        return False, None
    if data.get("submitObserved") is not True:
        return False, None
    det = str(data.get("submitDetail") or "").strip()
    if det not in _PROVEN_CLEARED_BG_DETAILS and det not in _VALID_VERIFIED_BG_DETAILS:
        return False, None
    if expected_attempt_id:
        if str(data.get("attemptId") or "").strip() != str(expected_attempt_id).strip():
            return False, None
    if expected_sha256:
        exp = str(expected_sha256).strip().lower()
        got_raw = str(data.get("expectedSha256") or "").strip().lower()
        got_norm = str(data.get("normalizedSha256") or "").strip().lower()
        if exp not in (got_raw, got_norm):
            return False, None
    if expected_app:
        got_app = str(data.get("app") or "").strip().lower()
        exp_app = str(expected_app).strip().lower()
        if got_app and exp_app and got_app != exp_app and exp_app not in got_app and got_app not in exp_app:
            return False, None
    return True, data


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
    active_hooks = getattr(_DELIVERY_HOOKS_TLS, "current", None) or {}
    expected_sha = digest(receipt_mod.normalize_message_body(message))
    persist_record_id = str(task.get("_recordId") or task_id or "").strip()
    is_group_wake = bool(task.get("groupId") or task.get("_isGroupWake"))
    is_result_wake = bool(task.get("lastWakeMessage"))

    def _parse_deadline_epoch(raw_val: Any) -> Optional[float]:
        if isinstance(raw_val, bool) or raw_val is None:
            return None
        if isinstance(raw_val, (int, float)):
            fval = float(raw_val)
            if fval > 0.0 and math.isfinite(fval):
                return fval
        return None

    delivery_deadline_epoch: Optional[float] = _parse_deadline_epoch(task.get("deliveryDeadlineEpoch"))
    if delivery_deadline_epoch is None and not is_result_wake:
        delivery_deadline_epoch = _parse_deadline_epoch(task.get("waitDeadlineAt"))

    raw_cancel_flag = task.get("cancelFlagPath")
    cancel_flag_path: Optional[str] = (
        str(raw_cancel_flag).strip()
        if isinstance(raw_cancel_flag, str) and raw_cancel_flag.strip()
        else None
    )
    if cancel_flag_path is None and not is_group_wake and persist_record_id and _PERSIST_RECORD_ID_RE.fullmatch(persist_record_id):
        cand_dir = cfg_mod.home_root() / "dispatches" / persist_record_id
        if cand_dir.is_dir():
            cancel_flag_path = str(cand_dir / "cancel.flag")

    raw_caller_pid = task.get("callerWorkerPid")
    caller_worker_pid: int = (
        raw_caller_pid
        if type(raw_caller_pid) is int and raw_caller_pid > 0
        else os.getpid()
    )

    def _pre_write_abort_payload(reason: str, wake_channel: str) -> dict[str, Any]:
        if reason == "cancelled":
            return {
                "status": "cancelled",
                "wakeChannel": wake_channel or mode,
                "detail": "cancelled_before_write",
                "deliveryState": "cancelled",
                "receiptVerified": False,
                "receiptDetail": "cancelled_before_write",
                "receiptAnchor": None,
                "expectedSha256": expected_sha,
                "autoResendAllowed": False,
                "submitObserved": False,
                "routePolicy": policy,
            }
        if reason == "wait_timeout":
            return {
                "status": "deferred_window_mismatch",
                "wakeChannel": wake_channel or mode,
                "detail": "wait_timeout_before_write",
                "deliveryState": "deferred",
                "receiptVerified": False,
                "receiptDetail": "wait_timeout_before_write",
                "receiptAnchor": None,
                "expectedSha256": expected_sha,
                "autoResendAllowed": False,
                "submitObserved": False,
                "routePolicy": policy,
            }
        return {
            "status": "deferred_no_flash" if task.get("noFlash") else "not_queued",
            "wakeChannel": wake_channel or mode,
            "detail": str(reason or "write_gate_blocked"),
            "deliveryState": "deferred",
            "receiptVerified": False,
            "receiptDetail": str(reason or "write_gate_blocked"),
            "receiptAnchor": None,
            "expectedSha256": expected_sha,
            "autoResendAllowed": False,
            "submitObserved": False,
            "routePolicy": policy,
        }

    def _check_can_continue_before_action(wake_channel: str) -> Optional[dict[str, Any]]:
        if not is_group_wake and cancel_flag_path and os.path.exists(cancel_flag_path):
            return _pre_write_abort_payload("cancelled", wake_channel)
        fn = active_hooks.get("can_continue")
        if callable(fn):
            ok, why = fn()
            if not ok:
                return _pre_write_abort_payload(str(why or "write_gate_blocked"), wake_channel)
            return None
        if delivery_deadline_epoch is not None and time.time() >= delivery_deadline_epoch:
            return _pre_write_abort_payload("wait_timeout", wake_channel)
        if not is_group_wake and persist_record_id and _PERSIST_RECORD_ID_RE.fullmatch(persist_record_id):
            tfile_c = cfg_mod.home_root() / "dispatches" / persist_record_id / "task.json"
            if os.path.isfile(tfile_c):
                try:
                    cur_c = json.loads(tfile_c.read_text(encoding="utf-8"))
                    if (
                        cur_c.get("status") == "cancelled"
                        or cur_c.get("event") == "cancelled"
                        or cur_c.get("cancelRequestedAt") is not None
                        or cur_c.get("archivedAt") is not None
                    ):
                        return _pre_write_abort_payload("cancelled", wake_channel)
                    if not is_result_wake:
                        disk_dl = _parse_deadline_epoch(cur_c.get("waitDeadlineAt"))
                        if disk_dl is not None and time.time() >= disk_dl:
                            return _pre_write_abort_payload("wait_timeout", wake_channel)
                except Exception:
                    pass
        return None

    # 协议执行能力与原会话投递分开。OpenCode 的 CLI 只执行新任务，不能借用登记的 HTTP 绑定。
    if (mode == "acp" and caller_agent != "opencode") or (mode == "cli" and caller_agent == "opencode"):
        reason = f"{mode}_session_binding_unsupported"
        return {
            "status": "not_queued",
            "wakeChannel": "acp" if mode == "acp" else "opencode_cli",
            "issue": reason,
            "deliveryState": "rejected",
            "receiptVerified": False,
            "receiptDetail": reason,
            "autoResendAllowed": False,
            "submitObserved": False,
            "routePolicy": policy,
        }
    if mode == "acp" or (
        mode != "notify" and bound_session_mod.get_binding(caller_agent, caller_session, include_revoked=True) is not None
    ):
        aborted_b = _check_can_continue_before_action("bound_original_session")
        if aborted_b is not None:
            return aborted_b
        if "_boundBaseline" in task:
            # 预检 GET 期间可能撤销、取消或超时。在会话锁内、POST 前再核对一次。
            res_bound = bound_session_mod.deliver_to_bound_session(
                task, message,
                can_post=lambda: _check_can_continue_before_action("bound_original_session") is None,
            )
        else:
            res_bound = bound_session_mod.deliver_to_bound_session(task, message)
        res_bound["routePolicy"] = policy
        if mode == "acp" and res_bound["status"] in {"not_queued", "deferred_window_mismatch"}:
            res_bound["issue"] = res_bound["receiptDetail"]
            if res_bound["deliveryState"] in {"rejected", "binding_revoked", "unavailable"}:
                res_bound["submitObserved"] = False
            if res_bound["issue"] == "binding_not_found":
                res_bound["guidance"] = "synapse bind-session --help"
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

    def _is_cancelled() -> bool:
        # 组通知由末位成员（可能自身已取消）触发时，组回执核验独立于末位成员取消态；
        # 仅在确凿写前已取消（status/event == cancelled）时中止核验，已越过写边界后的在途取消必须完成实收核验，绝不吞掉已发送事实。
        if is_group_wake:
            return False
        if not persist_record_id or not _PERSIST_RECORD_ID_RE.fullmatch(persist_record_id):
            return False
        tfile = cfg_mod.home_root() / "dispatches" / persist_record_id / "task.json"
        if not os.path.isfile(tfile):
            return False
        try:
            cur = json.loads(tfile.read_text(encoding="utf-8"))
            return cur.get("status") == "cancelled" or cur.get("event") == "cancelled"
        except Exception:
            return False

    attempt_token: Optional[str] = None
    current_attempt_id: Optional[str] = None
    current_submit_proof_file: Optional[str] = None
    delivery_kind = _resolve_delivery_kind(task, message)
    waitable_silent_preflight = bool(task.get("waitableSilentPreflight", False))
    waitable_silent_busy = bool(task.get("waitableSilentBusy", waitable_silent_preflight))
    delivery_attempt_id = str(task.get("deliveryAttemptId") or uuid.uuid4().hex[:12])
    fallback_notify_id = f"{_FALLBACK_NOTIFY_PREFIX}{claim_id}-{delivery_attempt_id}"
    explicit_notify_id = f"synapse-explicit-{claim_id}-{delivery_attempt_id}"
    fallback_notify_posted = False

    def _is_waitable_silent_detail(detail_code: str) -> bool:
        if not waitable_silent_preflight:
            return False
        if detail_code == "deferred_busy":
            return waitable_silent_busy
        return detail_code in _WAITABLE_SILENT_PREFLIGHT_DETAILS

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

    def _notify_fallback_clean(reason_code: str, target_app: str = "", *, sess_tag: str = "") -> bool:
        if _is_waitable_silent_detail(reason_code):
            return False
        ft, fs, fb = _build_fallback_notification_payload(
            task, delivery_kind, target_app, reason_code, session_tag=sess_tag
        )
        return _notify_fallback(ft, fs, fb)

    def _persist_inflight_fallback(attempt_meta: dict[str, Any]) -> tuple[bool, Optional[str]]:
        if not is_group_wake and cancel_flag_path and os.path.exists(cancel_flag_path):
            return False, "cancelled"
        if delivery_deadline_epoch is not None and time.time() >= delivery_deadline_epoch:
            return False, "wait_timeout"
        if persist_record_id and _PERSIST_RECORD_ID_RE.fullmatch(persist_record_id):
            tfile = cfg_mod.home_root() / "dispatches" / persist_record_id / "task.json"
            if os.path.isfile(tfile):
                try:
                    disk_rec = json.loads(tfile.read_text(encoding="utf-8"))
                    if not isinstance(disk_rec, dict):
                        disk_rec = {}
                    if not is_group_wake and (
                        disk_rec.get("status") == "cancelled"
                        or disk_rec.get("event") == "cancelled"
                        or disk_rec.get("cancelRequestedAt") is not None
                        or disk_rec.get("archivedAt") is not None
                    ):
                        return False, "cancelled"
                    if not is_result_wake:
                        disk_dl = _parse_deadline_epoch(disk_rec.get("waitDeadlineAt"))
                        if disk_dl is not None and time.time() >= disk_dl:
                            return False, "wait_timeout"
                    # 仅安全合并在途证明字段，绝不用精简 desc 覆盖已有完整 task.json
                    disk_rec["inFlightAttempt"] = dict(attempt_meta)
                    disk_rec["sendAttemptedAt"] = int(attempt_meta["startedAt"])
                    disk_rec["deliveryPhase"] = "send_attempted"
                    disk_rec["expectedSha256"] = expected_sha
                    if baseline_info.get("available"):
                        disk_rec["receiptBaseline"] = baseline_info
                    if isinstance(task.get("lastWakeMessage"), str) and task.get("lastWakeMessage"):
                        disk_rec["lastWakeMessage"] = task["lastWakeMessage"]
                    disk_rec["updatedAt"] = int(time.time())
                    _atomic_write_json_private(tfile, disk_rec)
                except OSError:
                    if attempt_meta.get("wakeChannel") == AGY_SIDECAR:
                        return False, "sidecar_record_unavailable"
            elif attempt_meta.get("wakeChannel") == AGY_SIDECAR:
                return False, "sidecar_record_unavailable"
        return True, None

    def _clear_inflight_disk(att_id: Optional[str], reason: str) -> None:
        if not att_id or is_unsubmitted_residue_detail(reason):
            return
        fn = active_hooks.get("on_pre_send_abort")
        if callable(fn):
            fn({"attemptId": att_id, "reason": reason})
            return
        if persist_record_id and _PERSIST_RECORD_ID_RE.fullmatch(persist_record_id):
            tfile = cfg_mod.home_root() / "dispatches" / persist_record_id / "task.json"
            if os.path.isfile(tfile):
                try:
                    disk_rec = json.loads(tfile.read_text(encoding="utf-8"))
                    if isinstance(disk_rec, dict) and isinstance(disk_rec.get("inFlightAttempt"), dict):
                        if disk_rec["inFlightAttempt"].get("attemptId") == att_id:
                            disk_rec.pop("inFlightAttempt", None)
                            disk_rec.pop("receiptBaseline", None)
                            disk_rec.pop("sendAttemptedAt", None)
                            disk_rec["deliveryPhase"] = "deferred_pre_send"
                            disk_rec["updatedAt"] = int(time.time())
                            _atomic_write_json_private(tfile, disk_rec)
                except OSError:
                    pass

    def _mark_submit_observed_disk(att_id: Optional[str], ch_str: str) -> None:
        if not att_id:
            return
        obs_meta = {
            "attemptId": att_id,
            "stage": "submit_observed",
            "submitObserved": True,
            "wakeChannel": ch_str,
            "composerChannel": ch_str.startswith("app"),
            "observedAt": round(time.time(), 3),
        }
        fn = active_hooks.get("on_submit_observed")
        if callable(fn):
            fn(obs_meta)
            return
        if persist_record_id and _PERSIST_RECORD_ID_RE.fullmatch(persist_record_id):
            tfile = cfg_mod.home_root() / "dispatches" / persist_record_id / "task.json"
            if os.path.isfile(tfile):
                try:
                    disk_rec = json.loads(tfile.read_text(encoding="utf-8"))
                    if isinstance(disk_rec, dict) and isinstance(disk_rec.get("inFlightAttempt"), dict):
                        if disk_rec["inFlightAttempt"].get("attemptId") == att_id:
                            disk_rec["inFlightAttempt"].update(obs_meta)
                            disk_rec["submitObserved"] = True
                            disk_rec["updatedAt"] = int(time.time())
                            _atomic_write_json_private(tfile, disk_rec)
                except OSError:
                    pass

    def _mark_sending(wake_channel: str = "", *, composer_channel: bool = False) -> Optional[dict[str, Any]]:
        nonlocal attempt_token, current_attempt_id, current_submit_proof_file
        # 两阶段写边界：在任何可能改变宿主状态的写/提交调用前，原子校验取消与截止时间并持久化在途证明（同时覆盖 32-hex 派单与 send-* 单向消息）。
        cand_token = uuid.uuid4().hex
        cand_attempt_id = f"att-{uuid.uuid4().hex[:12]}"
        if wake_channel == claude_peer.CHANNEL:
            baseline_info["claudePeerAttempt"] = cand_attempt_id
            baseline_info["claudePeerClaim"] = claim_id
        cand_proof_file: Optional[str] = None
        if (composer_channel or wake_channel == AGY_SIDECAR) and _PERSIST_RECORD_ID_RE.fullmatch(persist_record_id):
            cand_dir_p = cfg_mod.home_root() / "dispatches" / persist_record_id
            if cand_dir_p.is_dir():
                cand_proof_file = str(cand_dir_p / f"submit-proof-{cand_attempt_id}.json")
        now_f = round(time.time(), 3)
        attempt_meta: dict[str, Any] = {
            "attemptId": cand_attempt_id,
            "attemptToken": cand_token,
            "claimId": claim_id,
            "stage": "write_in_flight",
            "startedAt": now_f,
            "pid": os.getpid(),
            "wakeChannel": wake_channel or mode,
            "composerChannel": bool(composer_channel),
            "expectedSha256": expected_sha,
            "receiptBaseline": baseline_info if baseline_info.get("available") else None,
            "targetAgent": caller_agent,
            "targetSession": caller_session,
        }
        if cand_proof_file:
            attempt_meta["submitProofFile"] = cand_proof_file
        if wake_channel == AGY_SIDECAR:
            attempt_meta["sidecarRequest"] = f"{delivery_kind}:{persist_record_id}"
            attempt_meta["sidecarId"] = binding["sidecarId"]
        gate_fn = active_hooks.get("write_gate")
        if callable(gate_fn):
            allowed, abort_reason = gate_fn(attempt_meta)
        else:
            allowed, abort_reason = _persist_inflight_fallback(attempt_meta)
        if not allowed:
            return _pre_write_abort_payload(str(abort_reason or "write_gate_blocked"), wake_channel)
        attempt_token = cand_token
        current_attempt_id = cand_attempt_id
        current_submit_proof_file = cand_proof_file
        if baseline_info.get("available"):
            task["receiptBaseline"] = baseline_info
        task["sendAttemptedAt"] = int(now_f)
        task["deliveryPhase"] = "send_attempted"
        task["inFlightAttempt"] = dict(attempt_meta)
        task["expectedSha256"] = expected_sha
        if cand_proof_file:
            task["submitProofFile"] = cand_proof_file
            task["lastInFlightAttemptId"] = cand_attempt_id
        receipt_mod.register_inflight(
            claim_id,
            caller_agent,
            caller_session,
            message,
            baseline_info=baseline_info,
            attempt_token=attempt_token,
        )
        return None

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
        nonlocal attempt_token, current_attempt_id
        if check_authoritative:
            ch_str = str(out.get("wakeChannel") or "")
            eff_submit_obs = True if submit_observed is None else bool(submit_observed)
            if eff_submit_obs and current_attempt_id is not None:
                _mark_submit_observed_disk(current_attempt_id, ch_str)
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
                submit_proof_file=current_submit_proof_file if eff_submit_obs else None,
                attempt_id=current_attempt_id if eff_submit_obs else None,
                proof_record_id=persist_record_id,
            )
            out.update(ver)
            out["routePolicy"] = policy
            out["submitObserved"] = eff_submit_obs
            out["expectedSha256"] = ver.get("expectedSha256") or expected_sha
            task.pop("fallbackNotificationId", None)
            # 无论是否已确认，均保留 baseline，便于后续只读复核检出 late_duplicate
            if baseline_info.get("available"):
                out["receiptBaseline"] = baseline_info
            return out
        st = delivery_state or ("notified" if out.get("status") == "notified" else "deferred")
        # 确凿未写入（从未进入 _mark_sending 或执行器明确返回写前退避）必须清除本次拥有的在途记录与基线，
        # 无论是否允许自动重试，防止外部同文误认领及污染后续合法原生实收；未知/可能已写状态严禁清理。
        is_confirmed_not_sent = st in ("deferred", "notified", "cancelled") and (confirmed_not_sent or attempt_token is None)
        if is_confirmed_not_sent:
            if attempt_token is not None:
                receipt_mod.unregister_inflight(claim_id, attempt_token=attempt_token)
                attempt_token = None
            if current_attempt_id is not None:
                _clear_inflight_disk(current_attempt_id, str(receipt_detail or out.get("detail") or st))
                current_attempt_id = None
            task.pop("inFlightAttempt", None)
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
                "expectedSha256": expected_sha,
                "autoResendAllowed": bool(auto_resend),
                "submitObserved": bool(submit_observed) if submit_observed is not None else False,
                "routePolicy": policy,
            }
        )
        if fallback_notify_posted:
            out["fallbackNotificationId"] = fallback_notify_id
        else:
            task.pop("fallbackNotificationId", None)
        if attach_baseline and st in ("submitted_unconfirmed", "unsubmitted_residue") and baseline_info.get("available"):
            out["receiptBaseline"] = baseline_info
        if out.get("wakeChannel") == claude_peer.CHANNEL and st == "submitted_unconfirmed":
            out["lastInFlightAttemptId"] = current_attempt_id
        if st == "submitted_unconfirmed" and current_submit_proof_file:
            out["submitProofFile"] = current_submit_proof_file
            if current_attempt_id:
                out["lastInFlightAttemptId"] = current_attempt_id
        elif st != "submitted_unconfirmed":
            task.pop("submitProofFile", None)
        return out

    if mode == "app" and caller_agent == "agy":
        from . import agy_sidecar, agy_sidecar_config

        binding = agy_sidecar_config.status()
        # 未登记才沿用现有桌面路径。登记失效、App 未启动、目标不符都不得退回共享输入框。
        if binding["selected"]:
            def defer(reason: str) -> dict[str, Any]:
                return _finalize(
                    {"status": "not_queued", "wakeChannel": AGY_SIDECAR, "detail": reason},
                    delivery_state="deferred", auto_resend=False, confirmed_not_sent=True,
                )

            if not binding["enabled"]:
                return defer("sidecar_" + binding["reason"])
            if not agy_sidecar.route_allowed():
                return defer("sidecar_route_unconfirmed")
            if binding.get("scope") != "all" and caller_session != binding["sessionId"]:
                return defer("sidecar_session_mismatch")
            if policy["effectiveApp"].casefold() != "antigravity" or any(
                task.get(k) for k in ("callerWindow", "callerPane", "callerTab", "callerTty", "launchAppPath", "launchArgs")
            ):
                return defer("sidecar_target_constraint")
            if task.get("_fromDesktopWait") or not _PERSIST_RECORD_ID_RE.fullmatch(persist_record_id):
                return defer("sidecar_new_request_required")
            if (not agy_sidecar.existing_session(caller_session) or not baseline_info.get("storeFingerprint")
                    or baseline_info["baseline"].get("step", -1) < 0):
                return defer("sidecar_baseline_unavailable")
            aborted = _check_can_continue_before_action(AGY_SIDECAR)
            if aborted is not None:
                return aborted
            deadline = time.monotonic() + (20.0 if delivery_deadline_epoch is None
                                           else max(0.0, delivery_deadline_epoch - time.time()))

            def before_send() -> Optional[dict[str, Any]]:
                nonlocal aborted
                # 与宿主交换元数据期间，路由、授权、用户输入或任务状态都可能已改变。
                live = cfg_mod.evaluate_route_policy(caller_agent, requested_mode=policy_check_mode,
                                                     requested_app=task.get("callerApp"), entry_kind="wake")
                if live != policy or agy_sidecar_config.status() != binding:
                    aborted = defer("sidecar_route_changed")
                elif receipt_mod.capture_session_baseline(caller_agent, caller_session, mod_self) != baseline_info:
                    aborted = defer("sidecar_conversation_changed")
                else:
                    aborted = _check_can_continue_before_action(AGY_SIDECAR)
                    if aborted is None:
                        aborted = _mark_sending(AGY_SIDECAR)
                return aborted

            response = agy_sidecar.send(
                caller_session, message, request_id=f"{delivery_kind}:{persist_record_id}",
                deadline=deadline, before_send=before_send, require_proof=True,
            )
            if aborted is not None:
                return aborted
            if response["attempted"] is False:
                return defer("sidecar_" + response["reason"])
            # 本次应答须与独立证明、托管进程的消费摘要相符，才记录已提交或认领实收。
            exchange = response.get("exchangeSha256")
            if not (response["attempted"] is True and response["ok"] is True
                    and response["reason"] == "accepted" and current_attempt_id
                    and isinstance(exchange, str) and agy_sidecar.verified_submission(
                        cfg_mod.home_root() / "dispatches" / persist_record_id, task,
                        kind=delivery_kind, claim=claim_id, sid=caller_session, sha=expected_sha,
                        baseline=baseline_info, exchange=exchange,
                    )):
                return _finalize(
                    {"status": "unknown", "wakeChannel": AGY_SIDECAR},
                    delivery_state="submitted_unconfirmed", receipt_detail="sidecar_unconfirmed",
                    auto_resend=False, submit_observed=False,
                )
            result = _finalize(
                {"status": "woken", "wakeChannel": AGY_SIDECAR, "composerChannel": False, "receiptId": claim_id,
                 "submitProofFile": current_submit_proof_file, "lastInFlightAttemptId": current_attempt_id},
                check_authoritative=True, submit_observed=True,
            )
            if not result.get("receiptVerified"):
                result["status"] = "unknown"
            return result

    if mode == "notify":
        aborted_n = _check_can_continue_before_action("notify")
        if aborted_n is not None:
            return aborted_n
        notify_title_map = {
            "dispatch": "Agent Synapse 派单提醒",
            "reply": "Agent Synapse 回复提醒",
            "message": "Agent Synapse 消息提醒",
            "result": "Agent Synapse 任务提醒",
        }
        explicit_title = notify_title_map.get(delivery_kind, "Agent Synapse 任务提醒")
        explicit_body = _strip_protocol_marker(message)[:420]
        if send_macos_notification is _ORIGINAL_SEND_MACOS_NOTIFICATION:
            outcome, n_detail = _send_macos_notification_detailed(
                explicit_title,
                _format_notify_subtitle(task),
                explicit_body,
                task_id=task_id,
                notification_id=explicit_notify_id,
            )
        else:
            try:
                ok = send_macos_notification(
                    explicit_title,
                    _format_notify_subtitle(task),
                    explicit_body,
                    task_id=task_id,
                    notification_id=explicit_notify_id,
                )
            except TypeError:
                ok = send_macos_notification(
                    explicit_title,
                    _format_notify_subtitle(task),
                    explicit_body,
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

    def _codex_queue(*, app: str = "", driver: str = "") -> Optional[dict[str, Any]]:
        """TUI 只给已核实为所选终端的原进程入队。只有 CLI 可在无活动写者时恢复历史。"""
        channel = "tui_codex_queue" if driver else "codex_queue"

        def blocked(reason: str) -> dict[str, Any]:
            return _finalize(
                {"status": "not_queued", "wakeChannel": channel, "issue": reason, "detail": reason},
                delivery_state="deferred", receipt_detail=reason, confirmed_not_sent=True,
            )

        def inspect_writer() -> tuple[str, Optional[terminal_session.CodexWriter]]:
            return terminal_session.codex_writer(
                CodexTargetAdapter.codex_home(), caller_session,
                str((baseline_info.get("baseline") or {}).get("rollout") or ""),
            )

        state, writer = inspect_writer()
        if driver and writer and writer.driver != driver:
            return blocked("codex_terminal_mismatch")
        if driver and not writer:
            return blocked("codex_writer_unverified") if state == "active" else None
        exe = find_wake_cli("codex")
        if not exe:
            return None if driver else blocked("missing_codex")
        if state == "unknown":
            return blocked("codex_writer_unknown")
        restore = not driver and state == "inactive"
        if restore:
            try:
                if _run([exe, "app-server", "daemon", "start"], timeout=20).returncode != 0:
                    return blocked("daemon_unavailable")
            except (OSError, subprocess.TimeoutExpired):
                return blocked("daemon_unavailable")
        aborted = _mark_sending(channel, composer_channel=False)
        if aborted is not None:
            return aborted
        if inspect_writer() != (state, writer):
            return blocked("codex_writer_changed")
        stopped = _check_can_continue_before_action(channel)
        if stopped is not None:
            return _finalize(stopped, delivery_state=stopped["deliveryState"], auto_resend=False,
                             confirmed_not_sent=True)
        cmd = [exe, "queue", "--thread", caller_session, "--message", message]
        if restore:
            cmd.append("--resume")
        try:
            res = _run(cmd, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as exc:
            reason = "codex_queue_timeout" if isinstance(exc, subprocess.TimeoutExpired) else "codex_queue_failed"
            return _finalize(
                {"status": "unknown", "wakeChannel": channel, "issue": reason},
                delivery_state="submitted_unconfirmed", receipt_detail=reason, auto_resend=False,
            )
        output = res.stdout + "\n" + res.stderr
        matches = CODEX_QUEUE_RE.findall(output)
        try:
            if len(matches) != 1 or matches[0][1] != caller_session or res.returncode:
                raise ValueError
            queue_id = str(uuid.UUID(matches[0][0]))
        except ValueError:
            return _finalize(
                {"status": "unknown", "wakeChannel": channel, "issue": "ambiguous_receipt"},
                delivery_state="submitted_unconfirmed", receipt_detail="ambiguous_receipt", auto_resend=False,
            )
        resume = (
            "not_requested" if not restore else
            "active_writer" if "active writer" in output.lower()
            else "unconfirmed" if (res.stderr.strip() or "could not resume" in output.lower())
            else "requested"
        )
        result = {
            "status": "queued", "wakeChannel": channel, "queueId": queue_id,
            "resume": resume, "terminalVisibilityVerified": False,
        }
        if driver:
            result["app"] = app
        return _finalize(result, check_authoritative=True, queued=True)

    if mode == "codex_queue":
        return _codex_queue()

    if mode == "cli":
        if caller_agent == "agy":
            exe = find_wake_cli("agy")
            if not exe:
                return _finalize(
                    {"status": "not_queued", "wakeChannel": "agy_cli", "issue": "missing_agy"},
                    delivery_state="deferred",
                    receipt_detail="missing_agy",
                    auto_resend=True,
                )
            aborted_ac = _mark_sending("agy_cli", composer_channel=False)
            if aborted_ac is not None:
                return aborted_ac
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
            exe = find_wake_cli("claude")
            if not exe:
                return _finalize(
                    {"status": "not_queued", "wakeChannel": "claude_cli", "issue": "missing_claude"},
                    delivery_state="deferred",
                    receipt_detail="missing_claude",
                    auto_resend=True,
                )
            reason = terminal_session.claude_resume_guard(caller_session)
            if reason:
                return _finalize(
                    {"status": "not_queued", "wakeChannel": "claude_cli", "issue": reason, "detail": reason},
                    delivery_state="deferred", receipt_detail=reason, auto_resend=False, confirmed_not_sent=True,
                )
            aborted_cc = _mark_sending("claude_cli", composer_channel=False)
            if aborted_cc is not None:
                return aborted_cc
            reason = terminal_session.claude_resume_guard(caller_session)
            if reason:
                return _finalize(
                    {"status": "not_queued", "wakeChannel": "claude_cli", "issue": reason, "detail": reason},
                    delivery_state="deferred", receipt_detail=reason, auto_resend=False, confirmed_not_sent=True,
                )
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
            # Gemini CLI 可按 UUID 恢复历史，但无法据此确认运行中的原会话收件。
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
            ok_n = _notify_fallback_clean("missing_gui_bin_or_app", "")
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
        is_one_way_send = delivery_kind in ("message", "reply")
        no_flash = bool(task.get("noFlash", False))
        caller_session_title = ""
        if not is_tui and caller_session:
            caller_session_title = _resolve_caller_session_title(caller_agent, caller_session)
        session_tag = _sanitize_notify_title(caller_session_title or title_filter)

        # 多会话桌面 App（agy / zcode / codex）必须具备精确窗口标题或反查出的会话标题，缺失定位条件时绝不盲目投递到 windows[0]
        multi_session_desktop_agents = {"agy", "zcode", "codex"}
        if not is_tui and caller_agent in multi_session_desktop_agents and not title_filter and not caller_session_title:
            _notify_fallback_clean("missing_session_locator", app_name, sess_tag=session_tag)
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
                confirmed_not_sent=True,
            )

        if is_tui:
            # 终端 TUI 全宿主统一前置门禁：若目标 Agent 拥有权威会话存储，必须先核实目标会话真实存在（含 Wave / Warp 默认路径）
            if caller_agent in REGISTRY.names() and not baseline_info.get("available"):
                ok_n = _notify_fallback_clean("unknown_target_session", app_name, sess_tag=session_tag)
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
            if not has_term_locator and caller_agent == "claude" and term_driver != "unknown":
                def peer_blocked(reason: str) -> dict[str, Any]:
                    return _finalize(
                        {"status": "not_queued", "wakeChannel": claude_peer.CHANNEL, "detail": reason, "issue": reason},
                        delivery_state="deferred", receipt_detail=reason, confirmed_not_sent=True, auto_resend=False,
                    )
                try:
                    peer = claude_peer.locate(caller_session, term_driver)
                except ValueError as exc:
                    return peer_blocked(str(exc))
                if peer is not None:
                    if not baseline_info.get("storeFingerprint"):
                        return peer_blocked("claude_store_unverified")
                    baseline_info["claudePeerSender"] = os.getpid()
                    aborted = _mark_sending(claude_peer.CHANNEL)
                    if aborted is not None:
                        return aborted
                    try:
                        conn = claude_peer.connect(peer, caller_session, term_driver)
                    except (ValueError, OSError):
                        return peer_blocked("claude_peer_changed")
                    with conn:
                        stopped = _check_can_continue_before_action(claude_peer.CHANNEL)
                        if stopped is not None:
                            return _finalize(stopped, delivery_state=stopped["deliveryState"],
                                             auto_resend=False, confirmed_not_sent=True)
                        try:
                            claude_peer.write(conn, message)
                        except (OSError, UnicodeError):
                            return _finalize(
                                {"status": "unknown", "wakeChannel": claude_peer.CHANNEL,
                                 "issue": "claude_peer_write_uncertain"},
                                delivery_state="submitted_unconfirmed", receipt_detail="claude_peer_write_uncertain",
                                auto_resend=False,
                            )
                    return _finalize(
                        {"status": "queued", "wakeChannel": claude_peer.CHANNEL, "app": app_name,
                         "matchReason": "matched_session", "terminalVisibilityVerified": False},
                        check_authoritative=True, queued=True,
                    )
            if not has_term_locator and caller_agent == "codex" and term_driver != "unknown":
                native = _codex_queue(app=app_name, driver=term_driver)
                if native is not None:
                    return native
            discover = caller_agent in {"codex", "claude"} and term_driver in ("wezterm", "iterm2", "terminal")
            if discover or (has_term_locator and term_driver in ("wezterm", "iterm2", "ghostty", "terminal")):
                aborted_tb = _mark_sending(f"tui_bg_{term_driver}", composer_channel=False)
                if aborted_tb is not None:
                    return aborted_tb
                bg_term = terminal_bg.background_send_terminal(app_name, task, message)
                if bg_term.get("ok") is True:
                    driver = str(bg_term.get("driver") or "terminal")
                    out_term: dict[str, Any] = {
                        "status": "woken",
                        "wakeChannel": f"tui_bg_{driver}",
                        "app": app_name,
                        "detail": str(bg_term.get("detail") or "terminal_bg_sent"),
                    }
                    if bg_term.get("matchReason") == "matched_session":
                        out_term["matchReason"] = "matched_session"
                    out_term["terminalVisibilityVerified"] = False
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
                        _notify_fallback_clean("terminal_draft_not_empty", app_name, sess_tag=session_tag)
                        return _finalize(
                            {"status": "deferred_draft", "wakeChannel": channel_name, "app": app_name, "detail": det_t},
                            delivery_state="deferred",
                            receipt_detail=det_t,
                            auto_resend=True,
                            confirmed_not_sent=True,
                        )
                    if det_t not in known_term_pre_send:
                        ok_n = _notify_fallback_clean("submit_unconfirmed", app_name, sess_tag=session_tag)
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
                    ok_n = _notify_fallback_clean(det_t, app_name, sess_tag=session_tag)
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
                ok_n = _notify_fallback_clean("terminal_bg_unavailable", app_name, sess_tag=session_tag)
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
                ok_n = _notify_fallback_clean("terminal_bg_unsupported_host", app_name, sess_tag=session_tag)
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
            reason = ("terminal_bg_unsupported_host" if term_driver in {"wave", "warp"}
                      else "terminal_state_unverifiable" if term_driver == "ghostty"
                      else "tui_requires_window_filter_for_paste")
            ok_n = _notify_fallback_clean(reason, app_name, sess_tag=session_tag)
            return _finalize(
                {
                    "status": "notified" if ok_n else "not_queued",
                    "wakeChannel": "tui_terminal_safe_notify",
                    "app": app_name,
                    "detail": reason if ok_n else "notification_failed",
                },
                delivery_state="notified" if ok_n else "deferred",
                receipt_detail=reason if ok_n else "notification_failed",
                auto_resend=True,
                confirmed_not_sent=True,
            )

        if not gui_bin:
            ok_n = _notify_fallback_clean("missing_gui_bin_or_app", app_name, sess_tag=session_tag)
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

        def _try_recover_from_native_submit_proof(
            lost_detail: str,
            *,
            include_cold_fn: Optional[Callable[[dict[str, Any]], dict[str, Any]]] = None,
        ) -> Optional[dict[str, Any]]:
            proof_ok, proof_obj = read_verified_native_submit_proof(
                current_submit_proof_file,
                expected_attempt_id=current_attempt_id,
                expected_sha256=expected_sha,
                expected_app=app_name,
            )
            if not proof_ok or not isinstance(proof_obj, dict):
                return None
            p_det = str(proof_obj.get("submitDetail") or "").strip()
            p_ch = _PROVEN_CLEARED_BG_DETAILS.get(p_det) or (
                "app_bg_skylight" if "skylight" in p_det else "app_bg_zero_focus"
            )
            base_out: dict[str, Any] = {
                "status": "deferred_no_flash" if no_flash else "not_queued",
                "wakeChannel": p_ch,
                "app": app_name,
                "detail": f"{lost_detail}_proven_by_native_submit",
                "nativeSubmitProofVerified": True,
                "submitProofFile": current_submit_proof_file,
            }
            for k in (
                "sessionSwitched",
                "originalSessionRestored",
                "restoreVerified",
                "originalSessionLabel",
                "switchDecision",
                "restoreDetail",
            ):
                if proof_obj.get(k) is not None:
                    base_out[k] = proof_obj[k]
            out = _finalize(base_out, check_authoritative=True, submit_observed=True)
            if out.get("receiptVerified"):
                out["status"] = "woken"
                out["detail"] = f"{lost_detail}_recovered_by_native_proof"
            else:
                _notify_fallback_clean(lost_detail, app_name, sess_tag=session_tag)
                if fallback_notify_posted:
                    out["fallbackNotificationId"] = fallback_notify_id
            return include_cold_fn(out) if callable(include_cold_fn) else out

        def _native_submit_result(detail: str, *, flash: bool) -> Optional[dict[str, Any]]:
            # 只有原生引擎出具带具体通道的已提交并清空证明（submit_unconfirmed_<transport>_cleared）才可视为驱动已证实提交；
            # 裸 submit_unconfirmed 与 rpc_response_lost 无可信通道提交证据，一律保留 submitObserved=False，绝不误签外部同文；
            # 若答复在 socket 传输中丢失但原生侧已原子落盘本方提交证明，则仅凭本方绑定证明进入只读权威实收核验。
            if detail in _PROVEN_CLEARED_BG_DETAILS:
                channel = "app_gentle_flash" if flash else _PROVEN_CLEARED_BG_DETAILS[detail]
                out = _finalize(
                    {"status": "deferred_no_flash" if no_flash else "not_queued",
                     "wakeChannel": channel, "app": app_name, "detail": detail},
                    check_authoritative=True,
                    submit_observed=True,
                )
                if out["receiptVerified"]:
                    out.update(status="woken", detail=f"{detail}_recovered_by_receipt")
                else:
                    _notify_fallback_clean(detail, app_name, sess_tag=session_tag)
                    if fallback_notify_posted:
                        out["fallbackNotificationId"] = fallback_notify_id
                return out
            if detail in {"rpc_response_lost", "rpc_write_partial"}:
                recovered_proof = _try_recover_from_native_submit_proof(detail)
                if recovered_proof is not None:
                    return recovered_proof
            if detail in {"rpc_response_lost", "rpc_write_partial", "submit_unconfirmed"}:
                _notify_fallback_clean(detail, app_name, sess_tag=session_tag)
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
            bg_info: Optional[dict[str, Any]] = None
            effective_strict_atomic = bool(
                task.get("strictAtomic")
                or (
                    not is_one_way_send
                    and task.get("defaultNonAtomicSafe") is True
                )
            )

            def _attach_cold(d: dict[str, Any]) -> dict[str, Any]:
                if cold_start_info is not None:
                    d["coldStart"] = cold_start_info
                    d["focusStolen"] = cold_start_focus_stolen
                if isinstance(bg_info, dict):
                    for key in (
                        "sessionSwitched",
                        "originalSessionRestored",
                        "restoreVerified",
                        "originalSessionLabel",
                        "switchDecision",
                        "restoreDetail",
                    ):
                        if key in bg_info and bg_info[key] is not None:
                            d[key] = bg_info[key]
                    if d.get("deliveryState") in ("submitted_unconfirmed", "unsubmitted_residue"):
                        d.update(readback_failure_fields(bg_info))
                return d

            def _pre_run_bridge_guard(
                default_timeout: float,
                *,
                include_cold: bool = False,
                check_cancel_flag: bool = True,
            ) -> tuple[Optional[dict[str, Any]], float]:
                # 写前零进程拦断：进入 _run 前先检查 cancel.flag 与 deliveryDeadlineEpoch，
                # 命中时通过 on_pre_send_abort 清理空 inFlightAttempt 并返回 preflight_*，确保 0 进程启动、0 写入。
                if check_cancel_flag and not is_group_wake and cancel_flag_path and os.path.exists(cancel_flag_path):
                    if current_attempt_id is None:
                        fn_abort = active_hooks.get("on_pre_send_abort")
                        if callable(fn_abort):
                            fn_abort({"attemptId": None, "reason": "preflight_cancelled"})
                    res_c = _finalize(
                        {
                            "status": "deferred_no_flash" if no_flash else "not_queued",
                            "wakeChannel": "app",
                            "app": app_name,
                            "detail": "preflight_cancelled",
                        },
                        delivery_state="deferred",
                        receipt_detail="preflight_cancelled",
                        auto_resend=False,
                        confirmed_not_sent=True,
                    )
                    return (_attach_cold(res_c) if include_cold else res_c), 0.0
                if delivery_deadline_epoch is not None:
                    now_chk = time.time()
                    if now_chk >= delivery_deadline_epoch:
                        if current_attempt_id is None:
                            fn_abort = active_hooks.get("on_pre_send_abort")
                            if callable(fn_abort):
                                fn_abort({"attemptId": None, "reason": "preflight_timeout"})
                        res_t = _finalize(
                            {
                                "status": "deferred_no_flash" if no_flash else "not_queued",
                                "wakeChannel": "app",
                                "app": app_name,
                                "detail": "preflight_timeout",
                            },
                            delivery_state="deferred",
                            receipt_detail="preflight_timeout",
                            auto_resend=False,
                            confirmed_not_sent=True,
                        )
                        return (_attach_cold(res_t) if include_cold else res_t), 0.0
                    eff_to = max(0.5, min(float(default_timeout), delivery_deadline_epoch - now_chk + 1.5))
                    return None, eff_to
                return None, float(default_timeout)

            def _build_bg_cmd(pid_override: Optional[int] = None, *, probe: bool = False) -> list[str]:
                cmd = [gui_bin, "bg-send", "--app", app_name]
                cmd += ["--dry-run"] if probe else ["--text", message]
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
                if delivery_deadline_epoch is not None:
                    cmd += ["--deadline-epoch", f"{delivery_deadline_epoch:.6f}"]
                if cancel_flag_path:
                    cmd += ["--cancel-file", cancel_flag_path]
                cmd += ["--caller-pid", str(caller_worker_pid)]
                if not probe and current_attempt_id and current_submit_proof_file:
                    cmd += ["--attempt-id", current_attempt_id, "--submit-proof-file", current_submit_proof_file]
                return cmd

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

            def _window_deferred(detail: str, *, wait: bool = False) -> dict[str, Any]:
                return _finalize(
                    {"status": "deferred_no_flash", "wakeChannel": "app", "app": app_name, "detail": detail},
                    delivery_state="deferred",
                    receipt_detail=detail,
                    auto_resend=wait,
                    confirmed_not_sent=True,
                )

            # 仅总线具备可执行的后台等待进程、可取消且有界时才接管。
            # 自定义启动参数指定了独立实例，不能将其投给自然出现的同名窗口。
            wait_for_window = bool(
                task.get("waitableAppWindow") is True and waitable_silent_preflight
                and no_flash and caller_agent == "agy"
                and _expected_builtin_bundle_id(app_name) == "com.google.antigravity"
                and task.get("launchIfClosed", True) is True
                and not task.get("launchAppPath") and not task.get("launchArgs")
                and delivery_deadline_epoch is not None
            )
            ready_pid: Optional[int] = None
            if task.get("passiveAppWait") is True:
                # 冷态轮询绝不带正文、不建在途证明、不调用 launch-app。等原会话
                # 自然就绪后仅允许同一 PID 上重新通过带取消、截止和路由检查的正常写门。
                if not wait_for_window:
                    return _window_deferred("preflight_app_wait_policy_changed")
                if not caller_session_title:
                    return _window_deferred("preflight_session_not_matched", wait=True)
                aborted_probe, probe_timeout = _pre_run_bridge_guard(10.0)
                if aborted_probe is not None:
                    return aborted_probe
                try:
                    probe_proc = _run(_build_bg_cmd(probe=True), timeout=probe_timeout)
                except subprocess.TimeoutExpired:
                    return _window_deferred("preflight_window_probe_timeout")
                probe_info = _parse_bg(probe_proc) or {}
                wait_reason = _agy_window_preflight(probe_info, probe_proc.returncode, probe=True)
                if wait_reason:
                    return _window_deferred(wait_reason, wait=True)
                probe_detail = str(probe_info.get("detail") or "")
                if probe_detail in {"preflight_cancelled", "preflight_timeout", "preflight_caller_gone"}:
                    return _window_deferred(probe_detail)
                ready_pid = probe_info.get("pid")
                if not (
                    probe_proc.returncode == 0 and probe_info.get("ok") is True
                    and _agy_window_evidence(probe_info) and probe_detail.startswith("dry_run_ready:composer=")
                    and type(ready_pid) is int and ready_pid > 0
                    and probe_info.get("sessionSwitched") is False
                ):
                    return _window_deferred("preflight_window_probe_unverified")
                if _resolve_caller_session_title(caller_agent, caller_session) != caller_session_title:
                    return _window_deferred("preflight_session_not_matched", wait=True)
                # 探测可能耗时，外部同文不能算作接下来这一次投递的实收。
                baseline_info = receipt_mod.capture_session_baseline(caller_agent, caller_session, mod_self)
                if not baseline_info.get("available"):
                    return _window_deferred("unknown_target_session")

            pre_aborted, _ = _pre_run_bridge_guard(45.0)
            if pre_aborted is not None:
                return pre_aborted
            aborted_bg = _mark_sending("app", composer_channel=True)
            if aborted_bg is not None:
                return aborted_bg
            bg_cmd = _build_bg_cmd(pid_override=ready_pid)
            # _mark_sending 已在目录锁下完成取消检查；此处复核截止时间并计算精确 subprocess 超时，
            # 取消哨兵文件由 --cancel-file 交原生执行器在写前即时感知。
            pre_run_aborted, bg_timeout = _pre_run_bridge_guard(45.0, check_cancel_flag=False)
            if pre_run_aborted is not None:
                return pre_run_aborted
            try:
                bg_res = _run(bg_cmd, timeout=bg_timeout)
            except subprocess.TimeoutExpired:
                recovered_to = _try_recover_from_native_submit_proof("bg_send_timeout", include_cold_fn=_attach_cold)
                if recovered_to is not None:
                    return recovered_to
                ok_n = _notify_fallback_clean("bg_send_timeout", app_name, sess_tag=session_tag)
                return _attach_cold(_finalize(
                    {
                        "status": "deferred_no_flash" if no_flash else "not_queued",
                        "wakeChannel": "app",
                        "app": app_name,
                        "issue": "bg_send_timeout" if ok_n else "bg_send_timeout_notify_failed",
                    },
                    delivery_state="submitted_unconfirmed",
                    receipt_detail="bg_send_timeout",
                    auto_resend=False,
                ))

            bg_info = _parse_bg(bg_res)
            if wait_for_window:
                wait_reason = _agy_window_preflight(bg_info, bg_res.returncode, probe=False, pinned_pid=ready_pid)
                if wait_reason:
                    return _window_deferred(wait_reason, wait=True)
                if (
                    bg_info and (ready_pid or "app" in bg_info)
                    and bg_info.get("detail") in ("app_not_running", "no_ax_windows", "preflight_window_hidden_no_flash")
                ):
                    # 已携带正文的请求若和写前证据矛盾，按未知处理，绝不转入启动或重试。
                    return _finalize(
                        {"status": "deferred_no_flash", "wakeChannel": "app", "app": app_name,
                         "detail": "bg_send_invalid_receipt"},
                        delivery_state="submitted_unconfirmed", auto_resend=False,
                    )

            # 若目标 App 未运行（确凿未写入），先撤销本次空在途，再按用户授权执行冷启动并等待窗口就绪后重试一次 bg-send
            if bg_info and bg_info.get("ok") is False and str(bg_info.get("detail") or "") == "app_not_running":
                if attempt_token is not None:
                    receipt_mod.unregister_inflight(claim_id, attempt_token=attempt_token)
                    attempt_token = None
                if current_attempt_id is not None:
                    _clear_inflight_disk(current_attempt_id, "app_not_running")
                    current_attempt_id = None
                task.pop("inFlightAttempt", None)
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
                aborted_cold_pre, launch_timeout = _pre_run_bridge_guard(
                    max(30.0, float(int(task.get("coldStartTimeout", 25)) + 10))
                )
                if aborted_cold_pre is not None:
                    return aborted_cold_pre
                aborted_cold = _check_can_continue_before_action("app")
                if aborted_cold is not None:
                    return aborted_cold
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
                if delivery_deadline_epoch is not None:
                    launch_cmd += ["--deadline-epoch", f"{delivery_deadline_epoch:.6f}"]
                if cancel_flag_path:
                    launch_cmd += ["--cancel-file", cancel_flag_path]
                launch_cmd += ["--caller-pid", str(caller_worker_pid)]
                l_rc = 1
                try:
                    l_res = _run(launch_cmd, timeout=launch_timeout)
                    l_rc = l_res.returncode
                    cold_start_info = _parse_bg(l_res) or {"ok": False, "detail": "launch_parse_failed"}
                    cold_start_info.pop("readbackFailure", None)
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
                # 0) 冷启动写前取消/超时/调用方退出/锁失败（尚未进入 bg-send 写文本，确凿 0 写入，绝不当成已写出）
                if (
                    raw_det in {"preflight_cancelled", "preflight_timeout", "preflight_caller_gone", "preflight_lock_failed"}
                    and not (no_flash and focus_stolen_observed)
                ):
                    return _finalize(
                        {
                            "status": "deferred_no_flash" if no_flash else "not_queued",
                            "wakeChannel": "app",
                            "app": app_name,
                            "detail": raw_det,
                            "coldStart": cold_start_info,
                            "focusStolen": False if focus_evidence_verified else (True if focus_stolen_observed else None),
                        },
                        delivery_state="deferred",
                        receipt_detail=raw_det,
                        auto_resend=False,
                        confirmed_not_sent=True,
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
                if not baseline_info.get("available"):
                    baseline_info = receipt_mod.capture_session_baseline(caller_agent, caller_session, mod_self)
                pre_aborted2, _ = _pre_run_bridge_guard(45.0, include_cold=True)
                if pre_aborted2 is not None:
                    return pre_aborted2
                aborted_bg2 = _mark_sending("app", composer_channel=True)
                if aborted_bg2 is not None:
                    return aborted_bg2
                bg_cmd = _build_bg_cmd(pid_override=launched_pid)
                pre_run_aborted2, bg_timeout2 = _pre_run_bridge_guard(45.0, include_cold=True, check_cancel_flag=False)
                if pre_run_aborted2 is not None:
                    return pre_run_aborted2
                try:
                    bg_res = _run(bg_cmd, timeout=bg_timeout2)
                except subprocess.TimeoutExpired:
                    recovered_to2 = _try_recover_from_native_submit_proof("bg_send_timeout", include_cold_fn=_attach_cold)
                    if recovered_to2 is not None:
                        return recovered_to2
                    _notify_fallback_clean("bg_send_timeout", app_name, sess_tag=session_tag)
                    return _attach_cold(_finalize(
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
                    ))
                bg_info = _parse_bg(bg_res)

            if bg_res.returncode == 0 and bg_info and bg_info.get("ok") is True:
                det = str(bg_info.get("detail") or "")
                # 若当前任务处于严格防残文（共享编辑器非原子保护）模式，即便桩忽略了 --strict-atomic 也绝不向非原子共享输入框认领写入
                if effective_strict_atomic:
                    ok_n = _notify_fallback_clean("preflight_shared_editor_non_atomic_submit", app_name, sess_tag=session_tag)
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
                if det not in _VALID_VERIFIED_BG_DETAILS:
                    ok_n = _notify_fallback_clean("bg_send_invalid_receipt", app_name, sess_tag=session_tag)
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
                recovered_unc = _try_recover_from_native_submit_proof("bg_send_uncertain", include_cold_fn=_attach_cold)
                if recovered_unc is not None:
                    return recovered_unc
                ok_n = _notify_fallback_clean("bg_send_uncertain", app_name, sess_tag=session_tag)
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
                _notify_fallback_clean("deferred_busy", app_name, sess_tag=session_tag)
                return _attach_cold(_finalize(
                    {"status": "deferred_busy", "wakeChannel": "app", "app": app_name, "detail": bg_detail},
                    delivery_state="deferred",
                    receipt_detail=bg_detail,
                    auto_resend=True,
                    confirmed_not_sent=True,
                ))
            if bg_detail in (
                "preflight_cancelled",
                "preflight_timeout",
                "preflight_caller_gone",
                "preflight_lock_failed",
            ):
                return _attach_cold(_finalize(
                    {"status": "deferred_no_flash" if no_flash else "not_queued", "wakeChannel": "app", "app": app_name, "detail": bg_detail},
                    delivery_state="deferred",
                    receipt_detail=bg_detail,
                    auto_resend=False,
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
                _notify_fallback_clean(bg_detail, app_name, sess_tag=session_tag)
                status = "deferred_window_mismatch" if bg_detail == "session_not_matched" else "deferred_draft"
                return _attach_cold(_finalize(
                    {"status": status, "wakeChannel": "app", "app": app_name, "detail": bg_detail},
                    delivery_state="submitted_unconfirmed", receipt_detail=bg_detail, auto_resend=False,
                ))
            if bg_detail == "preflight_shared_editor_non_atomic_submit":
                ok_n = _notify_fallback_clean(bg_detail, app_name, sess_tag=session_tag)
                return _attach_cold(_finalize(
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
                ))
            if bg_detail in ("preflight_draft_has_attachments", "preflight_draft_not_empty"):
                _notify_fallback_clean(bg_detail, app_name, sess_tag=session_tag)
                return _attach_cold(_finalize(
                    {"status": "deferred_draft", "wakeChannel": "app", "app": app_name, "detail": bg_detail},
                    delivery_state="deferred",
                    receipt_detail=bg_detail,
                    auto_resend=True,
                    confirmed_not_sent=True,
                ))
            if bg_detail in ("window_title_not_matched", "preflight_session_not_matched"):
                _notify_fallback_clean(bg_detail, app_name, sess_tag=session_tag)
                return _attach_cold(_finalize(
                    {"status": "deferred_window_mismatch", "wakeChannel": "app", "app": app_name, "detail": bg_detail},
                    delivery_state="deferred",
                    receipt_detail=bg_detail,
                    auto_resend=True,
                    confirmed_not_sent=True,
                ))
            if bg_detail == "preflight_react_requires_active_window":
                # 共享 GUI 编辑器不具备原子提交保证，无论是否传 --no-flash 均在写前安全退避，禁止二次微闪或前台切窗粘贴
                ok_n = _notify_fallback_clean(bg_detail, app_name, sess_tag=session_tag)
                return _attach_cold(_finalize(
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
                ))
            if bg_detail in ("no_composer_found", "no_ax_windows"):
                # 无论是否传 --no-flash、有无会话标题或窗口过滤，均在写前安全退避，绝不跌入 wait-idle / draft-check / focus / paste / key
                ok_n = _notify_fallback_clean(bg_detail, app_name, sess_tag=session_tag)
                return _attach_cold(_finalize(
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
                ))
            if bg_detail in ("ambiguous_window_title", "preflight_draft_check_unreadable"):
                ok_n = _notify_fallback_clean(bg_detail, app_name, sess_tag=session_tag)
                return _attach_cold(_finalize(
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
                ))
            if is_unsubmitted_residue_detail(bg_detail):
                ok_n = _notify_fallback_clean("unsubmitted_residue", app_name, sess_tag=session_tag)
                return _attach_cold(_finalize(
                    {
                        "status": "unsubmitted_residue",
                        "wakeChannel": "app",
                        "app": app_name,
                        "detail": bg_detail if ok_n else f"{bg_detail}_notify_failed",
                        "failureCategory": "unsubmitted_residue_readonly",
                        "residueObserved": True,
                        "submitObserved": False,
                    },
                    delivery_state="unsubmitted_residue",
                    receipt_detail=str(bg_detail),
                    auto_resend=False,
                ))
            if no_flash:
                # 未知错误名（如未来新增的 transport_uncertain）默认按未知态禁止自动补发
                ok_n = _notify_fallback_clean(bg_detail or "no_flash_blocked", app_name, sess_tag=session_tag)
                return _attach_cold(_finalize(
                    {
                        "status": "deferred_no_flash",
                        "wakeChannel": "app",
                        "app": app_name,
                        "detail": (bg_detail or "bg_send_failed") if ok_n else f"{bg_detail or 'no_flash'}_notify_failed",
                    },
                    delivery_state="submitted_unconfirmed",
                    receipt_detail=str(bg_detail or "bg_send_failed"),
                    auto_resend=False,
                ))
            # 未开 no_flash 但 bg-send 返回了未知错误：禁止盲目降级且默认按未知态禁止自动补发
            ok_n = _notify_fallback_clean(bg_detail or "bg_send_uncertain", app_name, sess_tag=session_tag)
            return _attach_cold(_finalize(
                {
                    "status": "not_queued",
                    "wakeChannel": "app",
                    "app": app_name,
                    "issue": str(bg_detail or "bg_send_failed") if ok_n else "bg_send_failed_notify_failed",
                },
                delivery_state="submitted_unconfirmed",
                receipt_detail=str(bg_detail or "bg_send_failed"),
                auto_resend=False,
            ))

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
