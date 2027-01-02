"""通过 Claude Code 登记的本机同伴通道投给原进程。只支持可核验的交互会话。"""
from __future__ import annotations

import json
import os
import socket
import stat
import struct
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, NamedTuple, Optional

from . import terminal_session as sessions
from .protocol import digest

CHANNEL = "tui_claude_peer"


class Peer(NamedTuple):
    pid: int
    started: str
    registered: int
    tty: str
    path: Path
    inode: int


def _registration(path: Path) -> dict[str, Any]:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o022 or info.st_size > 131072):
        raise ValueError("claude_registration_invalid")
    row = json.loads(path.read_bytes())
    if not isinstance(row, dict) or type(row.get("pid")) is not int or row["pid"] != int(path.stem):
        raise ValueError("claude_registration_invalid")
    return row


def _locate(session: str, driver: str) -> Optional[Peer]:
    root = sessions._claude_dir().resolve()
    folder = root / "sessions"
    if sys.platform != "darwin" or not folder.exists():
        return None
    try:
        if str(uuid.UUID(session)) != session:
            return None
    except ValueError:
        return None
    if folder.is_symlink() or folder.stat().st_uid != os.getuid() or folder.stat().st_mode & 0o022:
        raise ValueError("claude_registration_invalid")
    rows = sessions._processes()
    found = []
    for path in folder.glob("*.json"):
        if not path.stem.isdecimal() or int(path.stem) not in rows:
            continue
        record = _registration(path)
        if record.get("sessionId") == session:
            found.append(record)
    if not found:
        return None
    if len(found) != 1:
        raise ValueError("claude_session_ambiguous")
    record = found[0]
    pid = record["pid"]
    proc = rows[pid]
    registered = record.get("startedAt")
    if (record.get("kind") != "interactive" or record.get("entrypoint") != "cli"
            or record.get("pidDomain") != "darwin" or type(registered) is not int
            or "+" not in proc.state or proc.state.startswith(("T", "Z")) or proc.tty in {"?", "??", "-"}):
        raise ValueError("claude_terminal_unverified")
    exe = Path(sessions._executable(pid))
    if not (exe.name in {"claude", "claude.exe", "claude-code"} or "/claude/versions/" in str(exe)):
        raise ValueError("claude_process_mismatch")
    if not driver or sessions._host(pid, rows) != driver:
        raise ValueError("claude_terminal_mismatch")
    if not record.get("messagingSocketPath"):
        return None
    if type(record.get("peerProtocol")) is not int or record["peerProtocol"] != 1:
        raise ValueError("claude_peer_unverified")
    if not proc.started:
        raise ValueError("claude_peer_unverified")
    path = root / "cc-socks" / f"{pid}.sock"
    if record["messagingSocketPath"] != str(path):
        raise ValueError("claude_peer_path_mismatch")
    directory = path.parent.lstat()
    sock = path.lstat()
    if (not stat.S_ISDIR(directory.st_mode) or directory.st_mode & 0o077
            or directory.st_uid != os.getuid() or not stat.S_ISSOCK(sock.st_mode)
            or sock.st_uid != os.getuid() or sock.st_mode & 0o077):
        raise ValueError("claude_peer_unverified")
    return Peer(pid, proc.started, registered, proc.tty, path, sock.st_ino)


def locate(session: str, driver: str) -> Optional[Peer]:
    """无登记通道可继续核实窗格，归属冲突和不可信登记必须终止。"""
    try:
        return _locate(session, driver)
    except ValueError as exc:
        if str(exc) in {
            "claude_registration_invalid", "claude_session_ambiguous", "claude_terminal_unverified",
            "claude_process_mismatch", "claude_terminal_mismatch", "claude_peer_path_mismatch",
        }:
            raise
        raise ValueError("claude_peer_unverified") from None
    except (OSError, subprocess.SubprocessError, OverflowError, RuntimeError):
        raise ValueError("claude_peer_unverified") from None


def connect(peer: Peer, session: str, driver: str) -> socket.socket:
    """Darwin 的 SOL_LOCAL / LOCAL_PEERPID 由内核提供。连接后再比对进程代次和会话登记。"""
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        conn.settimeout(2)
        conn.connect(str(peer.path))
        raw = conn.getsockopt(0, 2, 4)
        if len(raw) != 4:
            raise ValueError("claude_peer_changed")
        pid = struct.unpack("i", raw)[0]
        if pid != peer.pid or locate(session, driver) != peer:
            raise ValueError("claude_peer_changed")
        return conn
    except BaseException:
        conn.close()
        raise


def write(conn: socket.socket, text: str) -> None:
    """只发送一帧。不给消息附加身份、授权或回复地址，保留宿主原生同伴提示。"""
    frame = {"type": "user", "message": {"role": "user", "content": text}}
    conn.sendall((json.dumps(frame, ensure_ascii=False) + "\n").encode())
    conn.shutdown(socket.SHUT_WR)
    # 对端核对发送 PID 时连接必须仍在。只等待限时 EOF，实收另查原会话。
    if conn.recv(1):
        raise OSError("claude_peer_unexpected_reply")


def matches(rows: list, session: str, after: int, expected: str, sender: int) -> list[int]:
    """发送水位之后的入队正文和带内核发送端 PID 的同伴事件必须一致。普通用户同文永不认领。"""
    if type(sender) is not int or sender <= 0:
        return []
    result = []
    body = None
    for line, row in rows:
        if line <= after or row.get("sessionId") != session:
            continue
        if row.get("type") == "queue-operation" and row.get("operation") == "enqueue":
            text = row.get("content")
            if isinstance(text, str) and digest(text) == expected:
                body = text
            continue
        if body is None or row.get("type") != "user":
            continue
        origin, msg = row.get("origin"), row.get("message")
        if (row.get("turnOrigin") != "peer" or row.get("isMeta") is not True
                or row.get("isSidechain") is not False or not row.get("uuid")
                or not isinstance(origin, dict) or origin.get("kind") != "peer"
                or type(origin.get("verifiedPeerPid")) is not int or origin["verifiedPeerPid"] != sender
                or not isinstance(msg, dict) or msg.get("role") != "user"):
            continue
        content = msg.get("content")
        if not isinstance(content, str):
            continue
        # 向后寻找宿主的权限提示，避免把正文中相同的分隔符当成消息结束。
        text, sep, _ = content.rpartition("\n\nThis came from another Claude session — ")
        if sep and text == "Another Claude session sent a message:\n" + body:
            result.append(line)
    return result
