"""终端窗格后台定向投递与归属/输入态校验（WezTerm / iTerm2 / Ghostty / Terminal / Wave / Warp）。

核心安全红线：
1. 所有显式定位条件（pane / tab / tty / window）必须同时满足且唯一命中；window 仅匹配标题，不拿 cwd 充当标题；
   指定 tty 但枚举缺失 tty 时直接拒绝。
2. 前台进程组（ps stat 含 `+`）与精确会话归属：
   - 仅后台进程（无 `+`）一律拒绝，绝不兜底伪造前台标记；
   - 仅认精确 Agent 可执行名（排除仅名称含子串的其他程序与 shell）；
   - 命令行解析在 `--` 处终止，只信内核 argv，参数边界缺失、互相冲突或同 TTY 多前台会话时一律拒绝；
3. 草稿与屏幕状态核验：
   - 必须找到可辨识的最后一行输入提示符；找不到提示符（如 37 行长草稿滚出屏顶）或空屏/读取异常一律判 terminal_state_unverifiable；
   - 最后一行提示符后存在任何非空文字，或提示符之后出现任何非空续行（含空首行多行草稿），均判 terminal_draft_not_empty。
4. 写正文前复核窗格列表、标题、TTY、前台进程与草稿；发回车前再核对目标和输入内容；不满足则中止不发回车。
5. Ghostty.sdef 虽具备 tty 与 pid，但缺乏屏幕缓冲与草稿查询依据，继续安全拒绝（terminal_state_unverifiable）；
   Wave / Warp 普通窗格没有可核验的后台驱动，原进程通道由适配器单独判断。
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

from . import terminal_session

SHELL_PROCESS_NAMES = {
    "sh", "bash", "zsh", "fish", "dash", "ksh", "csh", "tcsh", "login", "-zsh", "-bash", "-sh", "-fish",
}

AGENT_EXACT_NAMES: dict[str, set[str]] = {
    "claude": {"claude", "claude.exe", "claude-code", "claude_mock_reader.py"},
    "codex": {"codex"},
    "opencode": {"opencode"},
    "gemini": {"gemini"},
    "agy": {"agy", "antigravity"},
    "zcode": {"zcode"},
}

# 匹配输入提示符行（捕获提示符后的全部文本，支持空提示符行与非空草稿行）
_PROMPT_LINE_RE = re.compile(r"^\s*(?:>>>|[❯›>]|claude>|codex>)(.*)$")

_SESSION_FLAG_NAMES = {
    "--resume",
    "-r",
    "--session",
    "--session-id",
    "--conversation",
    "--conversation-id",
    "--thread",
    "--thread-id",
}


def _run_cmd(
    cmd: list[str],
    *,
    input_bytes: Optional[bytes] = None,
    timeout: int = 8,
    env: Optional[dict[str, str]] = None,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        cmd,
        input=input_bytes,
        capture_output=True,
        timeout=timeout,
        env=env,
    )


def normalize_terminal_driver(app_name: str) -> str:
    low = (app_name or "").strip().lower()
    if "wezterm" in low:
        return "wezterm"
    if "iterm" in low:
        return "iterm2"
    if "ghostty" in low:
        return "ghostty"
    if low in ("terminal", "terminal.app", "apple terminal"):
        return "terminal"
    if "wave" in low:
        return "wave"
    if "warp" in low:
        return "warp"
    return "unknown"


def _find_wezterm_bin() -> Optional[str]:
    for cand in (
        os.environ.get("SYNAPSE_WEZTERM_BIN"),
        shutil.which("wezterm"),
        "/Applications/WezTerm.app/Contents/MacOS/wezterm",
        "/opt/homebrew/bin/wezterm",
    ):
        if cand and Path(cand).is_file():
            return cand
    return None


def _base_proc_name(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    first = s.split()[0]
    return Path(first).name.lower().lstrip("-")


def _read_proc_argv_macos(pid: int) -> Optional[list[str]]:
    """通过 macOS sysctl KERN_PROCARGS2 读取内核保留精确边界的真实 argv，避免 ps 展平参数串丢失引号边界。"""
    if sys.platform != "darwin" or pid <= 0:
        return None
    try:
        libc = ctypes.CDLL("/usr/lib/libc.dylib")
        mib = (ctypes.c_int * 3)(1, 49, int(pid))  # CTL_KERN=1, KERN_PROCARGS2=49
        size = ctypes.c_size_t(0)
        if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0 or size.value < 8:
            return None
        buf = ctypes.create_string_buffer(size.value)
        if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
            return None
        raw = buf.raw[: size.value]
        argc = int.from_bytes(raw[:4], "little")
        if argc <= 0 or argc > 4096:
            return None
        pos = 4
        end_exec = raw.find(b"\x00", pos)
        if end_exec == -1:
            return None
        pos = end_exec
        while pos < len(raw) and raw[pos] == 0:
            pos += 1
        argv: list[str] = []
        for _ in range(argc):
            if pos >= len(raw):
                return None
            z = raw.find(b"\x00", pos)
            if z == -1:
                return None
            argv.append(raw[pos:z].decode("utf-8"))
            pos = z + 1
        return argv if argv else None
    except Exception:
        return None


def _list_tty_processes_detailed(tty_name: str) -> list[dict[str, Any]]:
    """ps 只用于找前台 PID。进程参数可能含空格、引号甚至完整的其他会话选项。"""
    tty = (tty_name or "").strip()
    if not tty:
        return []
    short_tty = tty[5:] if tty.startswith("/dev/") else tty
    try:
        res = _run_cmd(["/bin/ps", "-t", short_tty, "-o", "pid=,stat=,ucomm=,lstart="], timeout=4)
        if res.returncode != 0:
            return []
        rows = res.stdout.decode("utf-8").split("\n")
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for raw in rows:
        if not raw.strip():
            continue
        parts = raw.split(None, 3)
        if len(parts) < 3 or not parts[0].isdecimal():
            return []
        pid, stat, comm = int(parts[0]), parts[1], parts[2]
        foreground = "+" in stat
        out.append({
            "pid": pid, "started": parts[3] if len(parts) > 3 else "", "stat": stat, "foreground": foreground, "comm": comm,
            "argv": _read_proc_argv_macos(pid) if foreground else None,
        })
    return out


def _extract_session_ids_from_argv(argv: list[str]) -> tuple[list[str], bool]:
    """从保留精确参数边界的内核 argv 解析显式会话参数（仅在独立 `--` 元素处停止）。"""
    if argv and Path(argv[0]).name == "codex":
        interactive, sid = terminal_session.codex_tui_args(argv)
        return ([sid] if sid else []), not interactive
    found: list[str] = []
    i = 1  # 跳过 argv[0]
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            break
        flag, eq, value = tok.partition("=")
        if flag in _SESSION_FLAG_NAMES:
            if not eq:
                i += 1
                if i >= len(argv):
                    return [], True
                value = argv[i]
            # 畸形选项不能吞掉紧随其后的其他选项，再用剩下的 ID 证明归属。
            if not value or value.startswith("-") or value != value.strip():
                return [], True
            found.append(value)
        i += 1
    uniq = list(dict.fromkeys(found))
    return uniq, (len(uniq) > 1)


def _extract_session_ids_from_args(args_str: str) -> tuple[list[str], bool]:
    """仅诊断展平串歧义，单个命中也不能证明归属。保留所有疑似选项，包括 -- 后的。"""
    tokens = (args_str or "").split()
    found = []
    for i, token in enumerate(tokens):
        flag, eq, value = token.partition("=")
        if flag in _SESSION_FLAG_NAMES:
            if not eq and i + 1 < len(tokens):
                value = tokens[i + 1]
            if value and not value.startswith("-"):
                found.append(value)
    uniq = list(dict.fromkeys(found))
    return uniq, len(uniq) > 1


def _is_agent_process_entry(entry_comm: str, argv: list[str], caller_agent: str) -> bool:
    """解释器路径也按完整词元核验，不能把脚本路径中的空格识别为参数边界。"""
    if _base_proc_name(entry_comm) in SHELL_PROCESS_NAMES:
        return False
    names = AGENT_EXACT_NAMES.get((caller_agent or "").strip().lower(), set())
    prog = Path(argv[0]).name.lower()
    if prog in names:
        return True
    if not re.fullmatch(r"python[0-9.]*|node|bun|deno|ruby", prog):
        return False
    for token in argv[1:]:
        if token in ("--", "-c", "-e", "-m", "--eval"):
            return False
        if token.startswith("-"):
            continue
        script = Path(token)
        return script.name.lower() in names or script.stem.lower() in names
    return False


def verify_pane_process_state(
    *,
    caller_agent: str,
    caller_session: str = "",
    foreground_process: str = "",
    processes: Optional[list[str]] = None,
    tty_name: str = "",
    is_at_shell_prompt: Optional[bool] = None,
    allowed_processes: Optional[list[str]] = None,
    owner: Optional[list[tuple[int, str]]] = None,
) -> tuple[bool, str]:
    """校验窗格当前前台进程组（`+`）归属与唯一会话绑定。"""
    if is_at_shell_prompt is True:
        return False, "plain_shell_not_agent"
    # 若终端宿主自身已报告当前前台进程退回 shell，即使 ps 尚未刷新也立即拒绝
    if foreground_process and _base_proc_name(foreground_process) in SHELL_PROCESS_NAMES:
        return False, "plain_shell_not_agent"

    detailed: list[dict[str, Any]] = []
    if tty_name:
        detailed = _list_tty_processes_detailed(tty_name)

    if not detailed:
        return False, "target_process_exited"

    # 严格要求存在前台进程标记（`+`），仅有后台进程一律拒绝
    fg_rows = [r for r in detailed if r.get("foreground")]
    if not fg_rows:
        return False, "plain_shell_not_agent"

    active_bases = {_base_proc_name(r["comm"]) for r in fg_rows if _base_proc_name(r["comm"])}
    if active_bases and active_bases.issubset(SHELL_PROCESS_NAMES):
        return False, "plain_shell_not_agent"

    if any(str(row.get("stat", "")).startswith(("Z", "T")) for row in fg_rows):
        return False, "target_process_exited"
    matched_agent_rows: list[dict[str, Any]] = []
    for row in fg_rows:
        if not row.get("argv"):
            return False, "session_binding_unverifiable"
        if _is_agent_process_entry(row["comm"], row["argv"], caller_agent):
            matched_agent_rows.append(row)
        elif allowed_processes and caller_agent not in {"claude", "codex"}:
            base_c = _base_proc_name(row["comm"])
            if base_c not in SHELL_PROCESS_NAMES:
                allowed_low = {a.strip().lower() for a in allowed_processes if str(a).strip()}
                if base_c in allowed_low:
                    matched_agent_rows.append(row)

    if not matched_agent_rows:
        return False, "agent_process_mismatch"

    wanted_session = (caller_session or "").strip()
    if wanted_session:
        if caller_agent in {"claude", "codex"} and len(matched_agent_rows) != 1:
            return False, "session_binding_unverifiable"
        observed_sessions: set[str] = set()
        for row in matched_agent_rows:
            argv = row["argv"]
            ids, conflict = _extract_session_ids_from_argv(argv)
            pid = int(row.get("pid") or 0)
            if caller_agent == "claude":
                flags = {a.partition("=")[0] for a in argv[1:argv.index("--") if "--" in argv else None]}
                if flags.intersection({"--fork-session", "-p", "--print", "--bg", "--background",
                                       "--continue", "-c", "--remote-control", "--resume-session-at",
                                       "--thread", "--thread-id", "--conversation", "--conversation-id", "--session"}):
                    return False, "session_binding_unverifiable"
                if pid and Path(argv[0]).name in {"claude", "claude-code", "claude.exe"}:
                    try:
                        current, kind = terminal_session.claude_registration(pid)
                    except (ValueError, OSError):
                        return False, "session_binding_unverifiable"
                    if current:
                        if kind != "interactive" or (ids and ids != [current]):
                            return False, "session_binding_unverifiable"
                        ids = [current]
            if owner is not None:
                owner.append((pid, str(row.get("started") or "")))
            if conflict or not ids:
                return False, "session_binding_unverifiable"
            observed_sessions.update(ids)
        if len(observed_sessions) != 1:
            return False, "session_binding_unverifiable"
        if wanted_session not in observed_sessions:
            return False, "session_mismatch"

    return True, "agent_session_verified"


def _visible_screen(text: str) -> str:
    """终端视口末尾的空行有时会用整行空格填充。保留有内容行的每个字符。"""
    lines = text.replace("\r\n", "\n").split("\n")
    while lines and not lines[-1].strip(" "):
        lines.pop()
    return "\n".join(lines)


def has_terminal_draft(screen_text: Optional[str]) -> tuple[bool, str]:
    """严格检查终端屏幕输入状态：
    - 屏幕为 None 或全空 -> (True, "terminal_state_unverifiable")
    - 屏幕中找不到任何可辨识的输入提示符（如 37 行长草稿把提示符顶出视口）-> (True, "terminal_state_unverifiable")
    - 最后一个提示符后存在任何非空文本，或提示符之后存在任何非空续行（含空首行多行草稿）-> (True, "terminal_draft_not_empty")
    - 仅当最后一个提示符为空且其后无非空行 -> (False, "ok")
    """
    if screen_text is None:
        return True, "terminal_state_unverifiable"
    lines = _visible_screen(screen_text).split("\n")
    for idx in reversed(range(len(lines))):
        prompt = _PROMPT_LINE_RE.match(lines[idx])
        if prompt:
            if prompt.group(1).strip(" ") or idx != len(lines) - 1:
                return True, "terminal_draft_not_empty"
            return False, "ok"
    return True, "terminal_state_unverifiable"


def _verify_post_payload_screen(
    screen_text: Optional[str], message: str, *, before: Optional[str] = None, allow_unchanged: bool = False,
) -> tuple[bool, str]:
    """只接受完整正文。无回显的 mux 必须和刚核验过的空提示符整屏逐字相同。"""
    if not screen_text or not message:
        return False, "terminal_state_unverifiable"
    if before is not None:
        if has_terminal_draft(before)[0]:
            return False, "terminal_state_unverifiable"
        if allow_unchanged and screen_text == before:
            return True, "unchanged_prompt"
        prefix = _visible_screen(before)
    else:
        # 仅有写后屏幕时无法区分无回显和输入被清空，仍须完整匹配。
        lines = screen_text.replace("\r\n", "\n").split("\n")
        for idx in reversed(range(len(lines))):
            prompt = _PROMPT_LINE_RE.match(lines[idx])
            if prompt:
                prefix = "\n".join(lines[:idx] + [lines[idx][:prompt.start(1)]])
                break
        else:
            return False, "terminal_state_unverifiable"
    visible = _visible_screen(screen_text)
    expected = message.replace("\r\n", "\n")
    # 清屏后 WezTerm 会把提示符行补齐到整行宽。只按写前实测的宽度补空格，
    # 不裁剪任意正文或任意长度的尾部空白。
    if prefix.endswith("  "):
        width = len(prefix.rsplit("\n", 1)[-1])
        prefix = prefix.rstrip(" ") + " "
        rendered = prefix + expected
        rendered += " " * max(0, width - len(rendered.rsplit("\n", 1)[-1]))
        if visible == rendered:
            return True, "payload_echoed"
    if visible == prefix + expected or (not prefix.endswith(" ") and visible == prefix + " " + expected):
        return True, "payload_echoed"
    return False, "draft_changed_before_enter"


def _extract_locators(task: dict[str, Any]) -> dict[str, Any]:
    return {
        "agent": str(task.get("callerAgent") or "").strip(),
        "pane_id": str(task.get("callerPane") or "").strip(),
        "tab_id": str(task.get("callerTab") or "").strip(),
        "tty": str(task.get("callerTty") or "").strip(),
        "window": str(task.get("callerWindow") or "").strip(),
        "session": str(task.get("callerSession") or "").strip(),
        "allowed_processes": task.get("allowedTerminalProcesses"),
        "wezterm_socket": str(task.get("weztermSocket") or os.environ.get("WEZTERM_UNIX_SOCKET") or "").strip(),
        "wezterm_config": str(task.get("weztermConfig") or os.environ.get("SYNAPSE_WEZTERM_CONFIG") or "").strip(),
    }


def _can_discover(loc: dict[str, Any]) -> bool:
    return loc.get("agent") in {"claude", "codex"} and bool(loc.get("session"))


def _select_unique_pane(
    panes: list[dict[str, Any]],
    loc: dict[str, Any],
    *,
    id_key: str,
    tty_key: str = "tty_name",
    title_keys: tuple[str, ...] = ("title",),
) -> tuple[Optional[dict[str, Any]], str]:
    """所有显式定位约束（pane_id / tab_id / tty / window）必须同时满足且唯一命中。"""
    pane_id = loc["pane_id"]
    tty = loc["tty"]
    window = loc["window"]
    tab_id = loc["tab_id"]

    by_session = not (pane_id or tty or window)
    if by_session and not _can_discover(loc):
        return None, "missing_terminal_locator"

    candidates = list(panes)

    if tab_id:
        candidates = [p for p in candidates if str(p.get("tab_id", "")) == tab_id]
        if not candidates:
            return None, "stale_tab_id"

    if pane_id:
        candidates = [p for p in candidates if str(p.get(id_key, "")) == pane_id]
        if not candidates:
            return None, "stale_pane_id"

    if tty:
        candidates = [p for p in candidates if str(p.get(tty_key, "")).strip() == tty]
        if not candidates:
            return None, "stale_pane_id"

    if window:
        wanted = window.lower()
        candidates = [
            p for p in candidates
            if any(wanted in str(p.get(k, "")).lower() for k in title_keys)
        ]
        if not candidates:
            return None, "window_title_not_matched"

    if not by_session and len(candidates) > 1:
        return None, "ambiguous_terminal_pane"
    matched = []
    reason = "pane_not_found"
    for row in candidates:
        owner: list[tuple[int, str]] = []
        ok, reason = verify_pane_process_state(
            caller_agent=loc["agent"], caller_session=loc["session"],
            tty_name=str(row.get(tty_key) or "").strip(),
            foreground_process=str(row.get("foreground_process_name") or ""),
            is_at_shell_prompt=row.get("is_at_shell_prompt"),
            allowed_processes=loc["allowed_processes"], owner=owner,
        )
        if ok:
            if by_session and (len(owner) != 1 or not owner[0][0]):
                return None, "session_binding_unverifiable"
            matched.append(dict(row, _owner=owner))
        elif by_session and reason in {"session_binding_unverifiable", "target_process_exited"}:
            # 未能枚举前台身份的窗格可能也是目标。不能据其余窗格断言唯一。
            return None, reason
    if not matched:
        return None, reason
    if len(matched) != 1:
        return None, "ambiguous_terminal_pane"
    return matched[0], "matched_session" if by_session else "matched_unique_pane"


def _list_wezterm_panes(base_cmd: list[str], env: dict[str, str]) -> tuple[Optional[list[dict[str, Any]]], str]:
    try:
        list_res = _run_cmd([*base_cmd, "list", "--format", "json"], timeout=6, env=env)
    except Exception:
        return None, "terminal_bg_unavailable"
    if list_res.returncode != 0:
        return None, "terminal_bg_unavailable"
    try:
        panes = json.loads(list_res.stdout.decode("utf-8"))
        if not isinstance(panes, list) or not all(isinstance(p, dict) for p in panes):
            return None, "terminal_state_unverifiable"
        return panes, "ok"
    except (UnicodeError, json.JSONDecodeError):
        return None, "terminal_state_unverifiable"


def _unconfirmed(driver: str, pane_id: str, reason: str) -> dict[str, Any]:
    """写操作一旦可能生效，后续失败只能只读复核，不能按写前拒绝重投。"""
    return {
        "ok": False, "driver": driver, "paneId": pane_id, "safetyBlock": True,
        "detail": "submit_unconfirmed", "autoResendAllowed": False, "reason": reason,
    }


def _send_wezterm(task: dict[str, Any], message: str) -> dict[str, Any]:
    wbin = _find_wezterm_bin()
    if not wbin:
        return {"ok": False, "driver": "wezterm", "detail": "terminal_bg_unavailable", "safetyBlock": False}

    loc = _extract_locators(task)
    env = dict(os.environ)
    if loc["wezterm_socket"]:
        env["WEZTERM_UNIX_SOCKET"] = loc["wezterm_socket"]

    base_cmd = [wbin]
    if loc["wezterm_config"]:
        base_cmd += ["--config-file", loc["wezterm_config"]]
    base_cmd += ["cli", "--prefer-mux", "--no-auto-start"]

    def _resolve_and_verify_pane(expected: Optional[dict[str, Any]] = None) -> tuple[Optional[dict[str, Any]], str]:
        panes, list_err = _list_wezterm_panes(base_cmd, env)
        if panes is None:
            return None, list_err
        pane, m_reason = _select_unique_pane(panes, loc, id_key="pane_id", tty_key="tty_name", title_keys=("title",))
        if pane is None:
            return None, m_reason
        tty_s = str(pane.get("tty_name") or "").strip()
        if pane.get("pane_id") is None or not tty_s:
            return None, "terminal_state_unverifiable"
        if expected is not None:
            identity = ("pane_id", "tty_name", "tab_id", "window_id", "_owner")
            if any(pane.get(k) != expected.get(k) for k in identity):
                return None, "stale_pane_id"
            if pane.get("title") != expected.get("title"):
                return None, "window_title_not_matched"
        return pane, m_reason

    pane, err1 = _resolve_and_verify_pane()
    if pane is None:
        return {"ok": False, "driver": "wezterm", "detail": err1, "safetyBlock": err1 != "terminal_bg_unavailable"}

    target_pane_id = str(pane["pane_id"])

    def _read_screen() -> Optional[str]:
        try:
            res = _run_cmd([*base_cmd, "get-text", "--pane-id", target_pane_id], timeout=5, env=env)
            return res.stdout.decode("utf-8") if res.returncode == 0 else None
        except Exception:
            return None

    draft_blocked, draft_reason = has_terminal_draft(_read_screen())
    if draft_blocked:
        return {"ok": False, "driver": "wezterm", "detail": draft_reason, "paneId": target_pane_id, "safetyBlock": True}

    # 写正文前再次复核窗格列表、标题、TTY、前台进程与草稿（防止并发切标题/输入草稿）
    pane2, err2 = _resolve_and_verify_pane(pane)
    if pane2 is None:
        return {"ok": False, "driver": "wezterm", "detail": err2, "paneId": target_pane_id, "safetyBlock": True}
    before = _read_screen()
    draft_blocked2, draft_reason2 = has_terminal_draft(before)
    if draft_blocked2:
        return {"ok": False, "driver": "wezterm", "detail": draft_reason2, "paneId": target_pane_id, "safetyBlock": True}

    payload = message.encode("utf-8")
    try:
        send_res = _run_cmd([*base_cmd, "send-text", "--pane-id", target_pane_id], input_bytes=payload, timeout=8, env=env)
        if send_res.returncode != 0:
            return _unconfirmed("wezterm", target_pane_id, "terminal_write_failed")
        # 回车前再次复核窗格列表、标题、TTY、前台进程归属与输入屏草稿状态（不满足则绝不发回车）
        pane3, err3 = _resolve_and_verify_pane(pane)
        if pane3 is None:
            return _unconfirmed("wezterm", target_pane_id, err3)
        ok_post_screen, post_screen_reason = _verify_post_payload_screen(
            _read_screen(), message, before=before, allow_unchanged=True,
        )
        if not ok_post_screen:
            return _unconfirmed("wezterm", target_pane_id, post_screen_reason)
        ret_res = _run_cmd([*base_cmd, "send-text", "--pane-id", target_pane_id, "--no-paste"], input_bytes=b"\r", timeout=8, env=env)
        if ret_res.returncode != 0:
            return _unconfirmed("wezterm", target_pane_id, "terminal_write_failed")
    except Exception:
        return _unconfirmed("wezterm", target_pane_id, "terminal_write_failed")

    return {
        "ok": True,
        "driver": "wezterm",
        "detail": "wezterm_mux_pane_sent",
        "paneId": target_pane_id,
        "matchReason": err1,
    }


def _send_iterm2(task: dict[str, Any], message: str) -> dict[str, Any]:
    loc = _extract_locators(task)
    if not _can_discover(loc) and not loc["pane_id"] and not loc["tty"] and not loc["window"]:
        return {"ok": False, "driver": "iterm2", "detail": "missing_terminal_locator", "safetyBlock": True}

    jxa_list = r'''
    function run() {
      var app = Application("iTerm2");
      if (!app.running()) return JSON.stringify([]);
      var out = [];
      var wins = app.windows();
      for (var i = 0; i < wins.length; i++) {
        var w = wins[i];
        var wid = String(w.id());
        var tabs = w.tabs();
        for (var j = 0; j < tabs.length; j++) {
          var sessions = tabs[j].sessions();
          for (var k = 0; k < sessions.length; k++) {
            var s = sessions[k];
            var txt = null;
            try { txt = String(s.text()); } catch (e) { txt = null; }
            out.push({
              window_id: wid,
              tab_id: String(j + 1),
              session_id: String(s.id()),
              title: String(s.name() || ""),
              tty_name: String(s.tty() || ""),
              is_processing: Boolean(s.isProcessing()),
              is_at_shell_prompt: Boolean(s.isAtShellPrompt()),
              tail: (txt === null ? null : txt.slice(-1500))
            });
          }
        }
      }
      return JSON.stringify(out);
    }
    '''
    def inspect_pane(expected: Optional[dict[str, Any]] = None) -> tuple[Optional[dict[str, Any]], str]:
        try:
            res = _run_cmd(["/usr/bin/osascript", "-l", "JavaScript", "-e", jxa_list], timeout=6)
            if res.returncode != 0:
                return None, "terminal_bg_unavailable"
            panes = json.loads(res.stdout.decode("utf-8"))
            if not isinstance(panes, list) or not all(isinstance(p, dict) for p in panes):
                return None, "terminal_state_unverifiable"
        except (UnicodeError, json.JSONDecodeError):
            return None, "terminal_state_unverifiable"
        except Exception:
            return None, "terminal_bg_unavailable"

        pane, reason = _select_unique_pane(panes, loc, id_key="session_id")
        if pane is None:
            return None, reason
        identity = ("session_id", "tty_name", "window_id", "tab_id")
        if (not all(pane.get(k) for k in identity)
                or not isinstance(pane.get("tail"), str)
                or not isinstance(pane.get("title"), str)
                or not isinstance(pane.get("is_at_shell_prompt"), bool)):
            return None, "terminal_state_unverifiable"
        if expected is not None:
            if any(pane[k] != expected[k] for k in (*identity, "_owner")):
                return None, "stale_pane_id"
            if pane.get("title") != expected.get("title"):
                return None, "window_title_not_matched"
        return pane, reason

    # 分开写正文和回车，才能在两次写之间再次核验内核 argv。每次 JXA 写前还要
    # 就地复核对象和输入行，捕获枚举与实际写入之间用户编辑、切窗或退出的情形。
    jxa_write = r"""
    function run(argv) {
      var targetId = argv[0], payload = argv[1], expected = JSON.parse(argv[2]);
      var app = Application("iTerm2");
      if (!app.running()) return "PRE_STALE";
      var wins = app.windows();
      for (var i = 0; i < wins.length; i++) {
        if (String(wins[i].id()) !== expected.window_id) continue;
        var tabs = wins[i].tabs();
        for (var j = 0; j < tabs.length; j++) {
          if (String(j + 1) !== expected.tab_id) continue;
          var sessions = tabs[j].sessions();
          for (var k = 0; k < sessions.length; k++) {
            var s = sessions[k];
            if (String(s.id()) !== targetId) continue;
            if (String(s.tty()) !== expected.tty_name) return "PRE_STALE";
            if (String(s.name() || "") !== expected.title) return "PRE_TITLE_CHANGED";
            if (Boolean(s.isAtShellPrompt())) return "PRE_SHELL";
            var lines = String(s.text() || "").replace(/\r\n/g, "\n").split("\n");
            while (lines.length && /^ *$/.test(lines[lines.length - 1])) lines.pop();
            var input = lines.slice(-expected.input.split("\n").length).join("\n");
            if (input !== expected.input) return "PRE_DRAFT_CHANGED";
            if (expected.enter) {
              s.write({text: "", newline: true});
            } else {
              s.write({text: "\x1b[200~" + payload + "\x1b[201~", newline: false});
            }
            return "OK";
          }
        }
      }
      return "PRE_STALE";
    }
    """

    def write(pane: dict[str, Any], input_text: str, *, enter: bool) -> str:
        # 只传已核对的提示符和待发正文，不把屏幕历史放进进程参数。
        expected = {k: pane[k] for k in ("window_id", "tab_id", "tty_name", "title")}
        expected.update(input=input_text, enter=enter)
        res = _run_cmd([
            "/usr/bin/osascript", "-l", "JavaScript", "-e", jxa_write,
            sid, "" if enter else message, json.dumps(expected),
        ], timeout=8)
        return res.stdout.decode("utf-8").strip() if res.returncode == 0 else "WRITE_FAILED"

    pane, match_reason = inspect_pane()
    if pane is None:
        return {"ok": False, "driver": "iterm2", "detail": match_reason, "safetyBlock": match_reason != "terminal_bg_unavailable"}
    sid = str(pane["session_id"])
    blocked, reason = has_terminal_draft(pane["tail"])
    if blocked:
        return {"ok": False, "driver": "iterm2", "detail": reason, "paneId": sid, "safetyBlock": True}
    before, reason = inspect_pane(pane)
    if before is None:
        return {"ok": False, "driver": "iterm2", "detail": reason, "paneId": sid, "safetyBlock": True}
    blocked, reason = has_terminal_draft(before["tail"])
    if blocked:
        return {"ok": False, "driver": "iterm2", "detail": reason, "paneId": sid, "safetyBlock": True}

    try:
        prompt = _visible_screen(before["tail"]).rsplit("\n", 1)[-1]
        outcome = write(before, prompt, enter=False)
        # 仅正文脚本明示写前中止可判定尚未发送。旧状态码也可能在写后返回。
        pre_write = {
            "PRE_STALE": "stale_pane_id", "PRE_TITLE_CHANGED": "window_title_not_matched",
            "PRE_SHELL": "plain_shell_not_agent", "PRE_DRAFT_CHANGED": "terminal_draft_not_empty",
        }
        if outcome in pre_write:
            return {"ok": False, "driver": "iterm2", "detail": pre_write[outcome], "paneId": sid, "safetyBlock": True}
        if outcome != "OK":
            return _unconfirmed("iterm2", sid, "terminal_write_failed")

        after, reason = inspect_pane(before)
        if after is None:
            return _unconfirmed("iterm2", sid, reason)
        echoed, reason = _verify_post_payload_screen(after["tail"], message, before=before["tail"])
        if not echoed:
            return _unconfirmed("iterm2", sid, reason)
        body_lines = message.replace("\r\n", "\n").count("\n") + 1
        current_input = "\n".join(_visible_screen(after["tail"]).split("\n")[-body_lines:])
        if write(after, current_input, enter=True) != "OK":
            return _unconfirmed("iterm2", sid, "terminal_submit_failed")
    except Exception:
        return _unconfirmed("iterm2", sid, "terminal_write_failed")

    return {"ok": True, "driver": "iterm2", "detail": "iterm2_session_bg_sent", "paneId": sid, "matchReason": match_reason}


def _send_ghostty(task: dict[str, Any], message: str) -> dict[str, Any]:
    """Ghostty.sdef 虽具备 tty 与 pid 属性，但仍缺少屏幕缓冲与草稿核验接口，
    当前无法证明输入态无草稿，一律安全拦截（terminal_state_unverifiable）。"""
    loc = _extract_locators(task)
    if not loc["pane_id"] and not loc["window"]:
        return {"ok": False, "driver": "ghostty", "detail": "missing_terminal_locator", "safetyBlock": True}
    return {
        "ok": False,
        "driver": "ghostty",
        "detail": "terminal_state_unverifiable",
        "reason": "ghostty_sdef_lacks_screen_buffer_and_draft_check",
        "safetyBlock": True,
    }


def _send_apple_terminal(task: dict[str, Any], message: str) -> dict[str, Any]:
    loc = _extract_locators(task)
    if not _can_discover(loc) and not loc["pane_id"] and not loc["tty"] and not loc["window"]:
        return {"ok": False, "driver": "terminal", "detail": "missing_terminal_locator", "safetyBlock": True}

    jxa_list = r'''
    function run() {
      var app = Application("Terminal");
      if (!app.running()) return JSON.stringify([]);
      var out = [];
      var wins = app.windows();
      for (var i = 0; i < wins.length; i++) {
        var w = wins[i];
        var wid = String(w.id());
        var tabs = w.tabs();
        for (var j = 0; j < tabs.length; j++) {
          var tb = tabs[j];
          var txt = null;
          try { txt = String(tb.contents()); } catch (e) { txt = null; }
          var procs = [];
          try { procs = tb.processes().map(String); } catch (e) {}
          out.push({
            window_id: wid,
            tab_id: String(j + 1),
            tty_name: String(tb.tty() || ""),
            title: String(tb.customTitle() || w.name() || ""),
            busy: Boolean(tb.busy()),
            processes: procs,
            tail: (txt === null ? null : txt.slice(-1500))
          });
        }
      }
      return JSON.stringify(out);
    }
    '''
    try:
        res = _run_cmd(["/usr/bin/osascript", "-l", "JavaScript", "-e", jxa_list], timeout=6)
    except Exception:
        return {"ok": False, "driver": "terminal", "detail": "terminal_bg_unavailable", "safetyBlock": False}
    if res.returncode != 0:
        return {"ok": False, "driver": "terminal", "detail": "terminal_bg_unavailable", "safetyBlock": False}

    try:
        panes = json.loads(res.stdout.decode("utf-8", "ignore") or "[]")
        if not isinstance(panes, list) or not all(isinstance(x, dict) for x in panes):
            return {"ok": False, "driver": "terminal", "detail": "terminal_state_unverifiable", "safetyBlock": True}
    except json.JSONDecodeError:
        return {"ok": False, "driver": "terminal", "detail": "terminal_state_unverifiable", "safetyBlock": True}

    pane, match_reason = _select_unique_pane(panes, loc, id_key="tty_name", tty_key="tty_name", title_keys=("title",))
    if pane is None:
        return {"ok": False, "driver": "terminal", "detail": match_reason, "safetyBlock": True}

    target_tty = str(pane["tty_name"])
    if not pane.get("busy"):
        return {"ok": False, "driver": "terminal", "detail": "plain_shell_not_agent", "paneId": target_tty, "safetyBlock": True}

    tail_val = pane.get("tail")
    draft_blocked, draft_reason = has_terminal_draft(tail_val if isinstance(tail_val, str) else None)
    if draft_blocked:
        return {"ok": False, "driver": "terminal", "detail": draft_reason, "paneId": target_tty, "safetyBlock": True}

    # 写入前实时二次枚举，绝不复用旧快照中的草稿/busy/进程状态
    try:
        res2 = _run_cmd(["/usr/bin/osascript", "-l", "JavaScript", "-e", jxa_list], timeout=6)
    except Exception:
        return {"ok": False, "driver": "terminal", "detail": "terminal_state_unverifiable", "paneId": target_tty, "safetyBlock": True}
    if res2.returncode != 0:
        return {"ok": False, "driver": "terminal", "detail": "terminal_state_unverifiable", "paneId": target_tty, "safetyBlock": True}
    try:
        panes2 = json.loads(res2.stdout.decode("utf-8", "ignore") or "[]")
        if not isinstance(panes2, list) or not all(isinstance(x, dict) for x in panes2):
            return {"ok": False, "driver": "terminal", "detail": "terminal_state_unverifiable", "paneId": target_tty, "safetyBlock": True}
    except json.JSONDecodeError:
        return {"ok": False, "driver": "terminal", "detail": "terminal_state_unverifiable", "paneId": target_tty, "safetyBlock": True}
    pane2, match_reason2 = _select_unique_pane(panes2, loc, id_key="tty_name", tty_key="tty_name", title_keys=("title",))
    if pane2 is None or any(pane2.get(k) != pane.get(k) for k in ("tty_name", "tab_id", "window_id", "title", "_owner")):
        return {"ok": False, "driver": "terminal", "detail": match_reason2 if pane2 is None else "stale_pane_id", "paneId": target_tty, "safetyBlock": True}
    if not pane2.get("busy"):
        return {"ok": False, "driver": "terminal", "detail": "plain_shell_not_agent", "paneId": target_tty, "safetyBlock": True}
    tail_val2 = pane2.get("tail")
    draft_blocked2, draft_reason2 = has_terminal_draft(tail_val2 if isinstance(tail_val2, str) else None)
    if draft_blocked2:
        return {"ok": False, "driver": "terminal", "detail": draft_reason2, "paneId": target_tty, "safetyBlock": True}
    as_write = '''
    on run argv
      set targetTty to item 1 of argv
      set payload to item 2 of argv
      tell application "Terminal"
        repeat with w in windows
          repeat with tb in tabs of w
            if (tty of tb as text) is targetTty then
              if not (busy of tb) then return "SHELL"
              do script payload in tb
              return "OK"
            end if
          end repeat
        end repeat
      end tell
      return "STALE"
    end run
    '''
    try:
        wres = _run_cmd(["/usr/bin/osascript", "-e", as_write, target_tty, message], timeout=8)
    except Exception:
        return _unconfirmed("terminal", target_tty, "terminal_write_failed")
    out_s = wres.stdout.strip()
    if wres.returncode != 0 or out_s != b"OK":
        err_map = {b"STALE": "stale_pane_id", b"SHELL": "plain_shell_not_agent"}
        if wres.returncode != 0 or out_s not in err_map:
            return _unconfirmed("terminal", target_tty, "terminal_write_failed")
        return {"ok": False, "driver": "terminal", "detail": err_map[out_s], "paneId": target_tty, "safetyBlock": True}

    return {"ok": True, "driver": "terminal", "detail": "terminal_tab_bg_sent", "paneId": target_tty, "matchReason": match_reason}


_PANE_SENDERS = {"wezterm": _send_wezterm, "iterm2": _send_iterm2, "terminal": _send_apple_terminal}
_UNSUPPORTED_PANES = {"wave", "warp"}


def terminal_capabilities() -> dict[str, dict[str, Any]]:
    """只看后台驱动和所需程序，不启动终端，也不推断具体窗格和会话可写。"""
    drivers = {}
    for name in sorted(_PANE_SENDERS.keys() | _UNSUPPORTED_PANES | {"ghostty"}):
        if name in _PANE_SENDERS:
            program = _find_wezterm_bin() if name == "wezterm" else "/usr/bin/osascript"
            reason = "" if program and os.access(program, os.X_OK) else "terminal_bg_unavailable"
        elif name == "ghostty":
            reason = "terminal_state_unverifiable"
        else:
            reason = "terminal_bg_unsupported_host"
        drivers[name] = {"supportsBackgroundSend": name in _PANE_SENDERS, "blockedReason": reason}
    return drivers


def background_send_terminal(app_name: str, task: dict[str, Any], message: str) -> dict[str, Any]:
    """统一终端后台定向投递入口（不切窗、不抢焦点、不碰剪贴板）。"""
    driver = normalize_terminal_driver(app_name)
    if driver in _PANE_SENDERS:
        return _PANE_SENDERS[driver](task, message)
    if driver == "ghostty":
        return _send_ghostty(task, message)
    if driver in _UNSUPPORTED_PANES:
        return {"ok": False, "driver": driver, "detail": "terminal_bg_unsupported_host",
                "reason": f"{driver}_no_verifiable_pane_api", "safetyBlock": False}
    return {"ok": False, "driver": driver, "detail": "terminal_bg_unsupported_host", "safetyBlock": False}
