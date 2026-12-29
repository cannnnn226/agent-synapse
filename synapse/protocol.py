"""协议原语：端点解析、摘要校验、防死循环与 macOS kqueue 零轮询事件循环。"""
from __future__ import annotations

import hashlib
import os
import re
import select
import time
import uuid
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

SETTLE = {"stop": 3.0, "error": 15.0, "interrupted": 4.0}


@dataclass(frozen=True)
class Observation:
    """单次只读快照观察结果。

    kind:
      - "pending": 已绑定但尚未检测到本轮开工活动
      - "working": 检测到本轮工具调用或进行中活动（开工实证）
      - "stop": 正常完成终态，text 为可见最终回复
      - "error": 异常终态
      - "interrupted": 原消息失效或被新真实用户输入打断
    """
    kind: str
    sequence: int
    text: str = ""

    @property
    def is_terminal(self) -> bool:
        return self.kind in {"stop", "error", "interrupted"}


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_endpoint(spec: str, allowed_agents: set[str]) -> tuple[str, str]:
    """解析 '<agent>:<session>' 端点并做严格格式与路径穿越防护。"""
    if ":" not in spec:
        raise ValueError("invalid_endpoint")
    agent, session = spec.split(":", 1)
    agent = agent.strip().lower()
    session = session.strip()
    if agent not in allowed_agents or not session or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", session):
        raise ValueError("invalid_endpoint")
    if agent == "codex":
        if str(uuid.UUID(session)) != session:
            raise ValueError("invalid_codex_thread")
    return agent, session


def detect_caller_endpoint(allowed_agents: set[str]) -> Optional[tuple[str, str]]:
    """根据当前宿主环境自动识别发起方端点。"""
    env_pairs = (
        ("CODEX_THREAD_ID", "codex"),
        ("ANTIGRAVITY_CONVERSATION_ID", "agy"),
        ("ZCODE_SESSION_ID", "zcode"),
        ("CLAUDE_SESSION_ID", "claude"),
    )
    for env_key, agent in env_pairs:
        val = os.environ.get(env_key)
        if val and agent in allowed_agents:
            try:
                return parse_endpoint(f"{agent}:{val}", allowed_agents)
            except ValueError:
                pass
    return None


def _attach_vnode(kq: select.kqueue, handles: dict[Path, int], paths: list[Path]) -> None:
    flags = select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME
    for path in paths:
        try:
            inode = path.stat().st_ino
        except FileNotFoundError:
            inode = None
        if path in handles:
            if os.fstat(handles[path]).st_ino == inode:
                continue
            os.close(handles.pop(path))
        if inode is None:
            continue
        try:
            fd = os.open(path, getattr(os, "O_EVTONLY", os.O_RDONLY))
        except FileNotFoundError:
            continue
        handles[path] = fd
        ev = select.kevent(
            fd,
            filter=select.KQ_FILTER_VNODE,
            flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
            fflags=flags,
        )
        kq.control([ev], 0, 0)


def await_terminal(
    watch_paths_fn: Callable[[], list[Path]],
    observe_fn: Callable[[], Observation],
    on_ready: Optional[Callable[[], None]] = None,
    on_working: Optional[Callable[[], None]] = None,
    settle_map: Optional[dict[str, float]] = None,
    stall_timeout: Optional[float] = None,
) -> Observation:
    """用 macOS kqueue 零轮询监听目标文件变化，支持开工实证、终态稳定复核与卡住超时告警。"""
    settle = settle_map or SETTLE
    handles: dict[Path, int] = {}
    candidate: Optional[Observation] = None
    deadline: Optional[float] = None
    working_reported = False
    last_activity = time.monotonic()
    last_signature: Optional[tuple[str, int]] = None

    with closing(select.kqueue()) as kq:
        try:
            while True:
                _attach_vnode(kq, handles, watch_paths_fn())
                obs = observe_fn()
                sig = (obs.kind, obs.sequence)
                if sig != last_signature:
                    last_signature = sig
                    last_activity = time.monotonic()

                if on_ready is not None:
                    on_ready()
                    on_ready = None

                if obs.kind == "working" and not working_reported:
                    working_reported = True
                    if on_working is not None:
                        on_working()

                if obs.is_terminal:
                    if candidate is None or (candidate.kind, candidate.sequence) != (obs.kind, obs.sequence):
                        candidate = obs
                        deadline = time.monotonic() + settle.get(obs.kind, 3.0)
                    else:
                        candidate = obs
                else:
                    candidate = None
                    deadline = None

                now = time.monotonic()
                if candidate is not None and deadline is not None and now >= deadline:
                    return candidate

                if stall_timeout is not None and stall_timeout > 0 and candidate is None:
                    if now - last_activity >= stall_timeout:
                        return Observation(kind="needs_input", sequence=obs.sequence, text="")

                timeouts: list[float] = []
                if candidate is not None and deadline is not None:
                    timeouts.append(max(0.0, deadline - now))
                if stall_timeout is not None and stall_timeout > 0 and candidate is None:
                    timeouts.append(max(0.0, (last_activity + stall_timeout) - now))
                wait_timeout = min(timeouts) if timeouts else None

                if kq.control(None, 8, wait_timeout):
                    last_activity = time.monotonic()
                    time.sleep(0.15)
        finally:
            for fd in handles.values():
                os.close(fd)
