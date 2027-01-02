"""Gemini CLI 0.74 的原项目历史续聊。已打开的终端必须由原窗驱动接管。"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

from . import terminal_bg

_INVALID = (OSError, ValueError, TypeError, RuntimeError, OverflowError)


def _check_id(session_id: str) -> None:
    try:
        if isinstance(session_id, str):
            value = uuid.UUID(session_id)
            if value.int and str(value) == session_id:
                return
    except ValueError:
        pass
    raise ValueError("gemini_invalid_session_id")


def _object(pairs: list) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _invalid_number(_: str) -> None:
    raise ValueError


def _json(text: str) -> dict:
    obj = json.loads(text, object_pairs_hook=_object, parse_constant=_invalid_number)
    if not isinstance(obj, dict):
        raise ValueError
    return obj


def _probe(cmd: list[str]) -> str:
    result = terminal_bg._run_cmd(cmd, timeout=4)
    if result.returncode or not result.stdout.strip():
        raise ValueError
    return result.stdout.decode("utf-8")


def _terminal_open(project: Path) -> bool:
    """同一项目中的 TUI 可以随时切换 UUID，启动参数不能证明当前会话。"""
    if sys.platform != "darwin":
        raise ValueError
    processes = _probe(["/bin/ps", "-ww", "-x", "-U", str(os.getuid()), "-o", "pid=,tty=,comm="])
    for line in processes.splitlines():
        pid, tty, command = line.split(None, 2)
        if not pid.isdecimal() or int(pid) <= 0:
            raise ValueError
        if tty in ("?", "??", "-") or Path(command).name.lower() not in (
            "gemini", "node", "bun", "deno"
        ):
            continue
        argv = terminal_bg._read_proc_argv_macos(int(pid))
        if not argv:
            raise ValueError
        if Path(command).name.lower() != "gemini" and not terminal_bg._is_agent_process_entry(command, argv, "gemini"):
            continue
        # NUL 分隔避免把含空格或换行的目录误拆成另一个项目。
        data = _probe(["/usr/sbin/lsof", "-a", "-p", pid, "-d", "cwd", "-F0pfn"])
        match = re.fullmatch(rf"p{pid}\0\nfcwd\0n(/[^\0]*)\0\n?", data)
        if not match:
            raise ValueError
        if project.samefile(match.group(1)):
            return True
    return False


def _checked(path: Path) -> Path:
    if path.is_symlink():
        raise ValueError
    return path


def _chat_dir(project: Path) -> Path:
    home = Path(os.environ.get("GEMINI_CLI_HOME") or Path.home())
    if not home.is_absolute():
        raise ValueError
    if os.environ.get("SANDBOX") == "sandbox-exec":
        home /= ".cache"
    root = _checked(home / ".gemini")
    registry = _checked(root / "projects.json")
    if not registry.is_file():
        raise ValueError
    projects = _json(registry.read_text(encoding="utf-8")).get("projects")
    if not isinstance(projects, dict) or any(
        not isinstance(slug, str) or not re.fullmatch("[a-z0-9-]+", slug)
        for slug in projects.values()
    ):
        raise ValueError
    slug = projects.get(str(project))
    if not slug or list(projects.values()).count(slug) != 1:
        raise ValueError
    for base in ("tmp", "history"):
        folder = _checked(_checked(root / base) / slug)
        marker = _checked(folder / ".project_root")
        if marker.exists() and (not marker.is_file() or marker.read_text(encoding="utf-8").strip() != str(project)):
            raise ValueError
    return _checked(root / "tmp" / slug / "chats")


def _records(path: Path):
    with path.open(encoding="utf-8") as stream:
        if path.suffix == ".json":
            yield _json(stream.read())
        else:
            for line in stream:
                if line.strip():
                    yield _json(line)


def _matches(path: Path, session_id: str, project_hash: str) -> bool:
    # CLI 会读取元数据更新。任何一次改绑都不能当作原会话。
    ids, hashes, kinds = set(), set(), set()
    has_messages = False
    for record in _records(path):
        if "id" in record:
            has_messages |= record.get("type") in ("user", "gemini")
            continue
        if "$rewindTo" in record or "$patch" in record:
            continue
        metadata = record.get("$set", record)
        if not isinstance(metadata, dict):
            raise ValueError
        if "sessionId" in metadata:
            ids.add(metadata["sessionId"])
        if "projectHash" in metadata:
            hashes.add(metadata["projectHash"])
        if "kind" in metadata:
            kinds.add(metadata["kind"])
        if "messages" in metadata:
            messages = metadata["messages"]
            if not isinstance(messages, list):
                raise ValueError
            has_messages = any(isinstance(msg, dict) and msg.get("type") in ("user", "gemini")
                               for msg in messages)
    if session_id not in ids:
        return False
    if ids != {session_id} or hashes != {project_hash} or "subagent" in kinds or not has_messages:
        raise ValueError
    # 旧 JSON 恢复时会向同名 JSONL 追加内容。
    if path.suffix == ".json" and _checked(path.with_suffix(".jsonl")).exists():
        raise ValueError
    return True


def _unique_history(project: Path, session_id: str) -> bool:
    project_hash = hashlib.sha256(str(project).encode()).hexdigest()
    chats = _chat_dir(project)
    found = False
    # CLI 先按完整 ID 归并同项目所有存档，再按时间挑选。此处拒绝歧义。
    for path in chats.iterdir():
        if not path.name.startswith("session-") or path.suffix not in (".jsonl", ".json"):
            continue
        if not _checked(path).is_file():
            raise ValueError
        if _matches(path, session_id, project_hash):
            if found:
                return False
            found = True
    return found


def prepare(exe: str, session_id: str, prompt: str, cwd: str) -> list[str]:
    """仅在未发现活动终端且原项目中历史唯一时生成一次性命令。"""
    _check_id(session_id)
    if not isinstance(exe, str) or not exe.strip() or "\0" in exe:
        raise ValueError("missing_gemini")
    # Gemini 将斜杠命令和 @ 引用解释为本地操作，不作为普通消息处理。
    if (not isinstance(prompt, str) or not prompt.strip() or "\0" in prompt
            or re.search(r"[\ud800-\udfff]|(?<!\\)@(?=\S)|^\s*/(?![/*])", prompt)):
        raise ValueError("gemini_invalid_prompt")
    try:
        if not cwd or not Path(cwd).is_absolute():
            raise ValueError
        project = Path(cwd).resolve(strict=True)
        if not project.is_dir():
            raise ValueError
    except _INVALID:
        raise ValueError("gemini_invalid_cwd") from None
    try:
        active = os.environ.get("GEMINI_SESSION_ID") == session_id or _terminal_open(project)
    except (*_INVALID, subprocess.SubprocessError):
        raise ValueError("gemini_terminal_unverified") from None
    if active:
        raise ValueError("gemini_terminal_required")
    try:
        if not _unique_history(project, session_id):
            raise ValueError
    except _INVALID:
        raise ValueError("gemini_history_unverified") from None
    return [exe, "--resume", session_id, "--output-format", "json", "--prompt=" + prompt]


def parse(stdout: str, session_id: str) -> str:
    """调用方先确认退出码为零。只接受本轮单个完整 JSON 终答。"""
    _check_id(session_id)
    try:
        if not isinstance(stdout, str):
            raise ValueError
        result = _json(stdout)
        response = result.get("response")
        if (set(result) - {"session_id", "response", "stats", "warnings"}
                or result.get("session_id") != session_id or result.get("warnings", []) != []
                or not isinstance(result.get("stats", {}), dict)
                or not isinstance(response, str) or not response.strip() or "\0" in response):
            raise ValueError
        response.encode("utf-8")
        return response.strip()
    except _INVALID:
        raise ValueError("gemini_invalid_response") from None
