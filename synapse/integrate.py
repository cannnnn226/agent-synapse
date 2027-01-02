"""Agent Synapse 零门槛宿主一键接入器（仅 MCP，支持归属校验、无损注释保留与安全预览撤销）。

仅基于纯本地文件系统检测本机已安装且 Synapse 支持的宿主（Antigravity / Codex / Claude Code / ZCode / OpenCode / Gemini CLI / Cursor / Windsurf 的 .app 包或可执行 CLI），
绝不靠残留配置文件推断已安装，绝不为探测启动任何真实宿主或外部 Agent CLI；
未安装宿主彻底不展示、不占位、不写入、不触碰残留配置；
以 MCP 配置作为唯一桥接真源：绝不检测、读取、写入、补齐或删除任何宿主 Skill 目录或文件，旧 Skill 目录损坏/不可读/断链均不影响 MCP 接入、状态或撤销；
对已安装宿主非破坏性合并写入或移除 MCP（保留原有字段、其他 MCP、JSONC/TOML 注释与文件权限，改前自动 .synapse-bak 备份，绝不整体删除宿主配置文件），
严格核验由 Synapse 安装且未被用户修改的托管归属（拒绝误删历史无归属、同名自定义或共享启用中的配置，且不抹去旧归属账本历史记录），
准确区分磁盘配置态、实际加载运行态（须宿主重载或新会话生效）、路由禁用态（disabledAgents 独立）与损坏冲突态。
"""
from __future__ import annotations

import copy
import fcntl
import hashlib
import hmac
import json
import os
import pwd
import re
import shutil
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Optional

from . import acp_client, config as cfg_mod

TOML_BEGIN = "# --- agent-synapse (managed by synapse integrate) ---"
TOML_END = "# --- end agent-synapse ---"
LEGACY_CONFIRM_TOKEN_RE = re.compile(r"^legacy-rm-[0-9a-f]{32}$")
LEGACY_BRIDGE_CONFIRM_TOKEN_RE = re.compile(r"^legacy-rm-bridge-[0-9a-f]{32}$")

# 仅用于隔离测试确定性注入并发修改或落盘故障，生产态恒为 None
_TEST_PRE_REPLACE_HOOK: Optional[Callable[[Path], None]] = None
_SNAPSHOT_TLS = threading.local()


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _synapse_command() -> str:
    home_bin = Path.home() / ".local/bin/synapse"
    if home_bin.exists():
        return str(home_bin)
    found = shutil.which("synapse")
    if found:
        return found
    return str(_repo_root() / "bin/synapse")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_json_sha256(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return _sha256_bytes(raw)


def _canonical_toml_block_sha256(block_text: str) -> str:
    normalized = "\n".join(line.rstrip() for line in block_text.strip().splitlines())
    return _sha256_bytes(normalized.encode("utf-8"))


def _ledger_path(home: Optional[Path] = None) -> Path:
    return cfg_mod.home_root_for_user_home(home) / "integrations.json"


@contextmanager
def _integrate_lock(home: Optional[Path] = None):
    syn_dir = cfg_mod.home_root_for_user_home(home)
    syn_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = syn_dir / ".integrate.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _load_ledger_checked(home: Optional[Path] = None) -> tuple[dict[str, Any], bool]:
    """读取归属账本并区分『尚未创建』与『已存在但破损』：破损账本绝不允许被空表静默覆盖。"""
    path = _ledger_path(home)
    if not path.exists():
        return {"version": 1, "managed": {}}, False
    if not path.is_file():
        return {"version": 1, "managed": {}}, True
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("managed"), dict):
            return raw, False
    except Exception:
        pass
    return {"version": 1, "managed": {}}, True


def _load_ledger(home: Optional[Path] = None) -> dict[str, Any]:
    ledger, _ = _load_ledger_checked(home)
    return ledger


@contextmanager
def _pinned_file_snapshot(path: Path, raw_bytes: Optional[bytes]):
    store: dict[str, Optional[bytes]] = getattr(_SNAPSHOT_TLS, "pinned", None) or {}
    _SNAPSHOT_TLS.pinned = store
    key = str(path)
    had_prev = key in store
    prev_val = store.get(key)
    store[key] = raw_bytes
    try:
        yield
    finally:
        if had_prev:
            store[key] = prev_val
        else:
            store.pop(key, None)


def _read_mcp_bytes_with_pin(path: Path) -> Optional[bytes]:
    store: Optional[dict[str, Optional[bytes]]] = getattr(_SNAPSHOT_TLS, "pinned", None)
    key = str(path)
    if store is not None and key in store:
        return store[key]
    if path.is_symlink() and not path.exists():
        raise OSError("dangling_symlink")
    if not path.exists():
        return None
    if not path.is_file():
        raise OSError("not_regular_file")
    return path.read_bytes()


def _require_strict_bool_arg(value: Any, name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"invalid_boolean_param:{name}")
    return value


def _save_ledger(ledger: dict[str, Any], home: Optional[Path] = None) -> Optional[str]:
    path = _ledger_path(home)
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        payload = (json.dumps(ledger, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            tmp_path = Path(tmp.name)
            try:
                tmp.write(payload)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.chmod(tmp_path, 0o600)
                os.replace(tmp_path, path)
            finally:
                tmp_path.unlink(missing_ok=True)
        return None
    except OSError as exc:
        return f"ledger_write_failed:{type(exc).__name__}"


# MARK: - 无损 JSONC（支持 // 与 /* */ 注释及尾随逗号）精确语法树与区间手术器

class _JSONCNode:
    __slots__ = ("kind", "value", "start", "end", "members")

    def __init__(
        self,
        kind: str,
        value: Any,
        start: int,
        end: int,
        members: Optional[list[tuple[str, int, int, "_JSONCNode"]]] = None,
    ) -> None:
        self.kind = kind
        self.value = value
        self.start = start
        self.end = end
        # members for object: list of (key, member_start, key_end, value_node)
        self.members = members or []


class _JSONCParser:
    def __init__(self, text: str) -> None:
        self.text = text
        self.n = len(text)
        self.pos = 0

    def skip_ws_and_comments(self) -> None:
        s = self.text
        n = self.n
        while self.pos < n:
            ch = s[self.pos]
            if ch in " \t\r\n":
                self.pos += 1
                continue
            if ch == "/" and self.pos + 1 < n:
                nxt = s[self.pos + 1]
                if nxt == "/":
                    self.pos += 2
                    while self.pos < n and s[self.pos] not in "\r\n":
                        self.pos += 1
                    continue
                if nxt == "*":
                    end_idx = s.find("*/", self.pos + 2)
                    if end_idx < 0:
                        raise ValueError("corrupted_config:unterminated_block_comment")
                    self.pos = end_idx + 2
                    continue
            break

    def parse_root_object(self) -> _JSONCNode:
        if "\x00" in self.text:
            raise ValueError("corrupted_config:nul_byte")
        self.skip_ws_and_comments()
        if self.pos >= self.n:
            raise ValueError("corrupted_config:empty_file")
        node = self.parse_value()
        self.skip_ws_and_comments()
        if self.pos != self.n:
            raise ValueError("corrupted_config:trailing_garbage")
        if node.kind != "object":
            raise ValueError("corrupted_config:root_not_object")
        return node

    def parse_value(self) -> _JSONCNode:
        self.skip_ws_and_comments()
        if self.pos >= self.n:
            raise ValueError("corrupted_config:unexpected_eof")
        ch = self.text[self.pos]
        if ch == "{":
            return self.parse_object()
        if ch == "[":
            return self.parse_array()
        if ch == '"':
            start = self.pos
            val = self.parse_string_raw()
            return _JSONCNode("scalar", val, start, self.pos)
        if ch in "-0123456789":
            return self.parse_number()
        for lit, val in (("true", True), ("false", False), ("null", None)):
            if self.text.startswith(lit, self.pos):
                after = self.pos + len(lit)
                if after == self.n or not (self.text[after].isalnum() or self.text[after] == "_"):
                    start = self.pos
                    self.pos = after
                    return _JSONCNode("scalar", val, start, self.pos)
        raise ValueError("corrupted_config:invalid_token")

    def parse_string_raw(self) -> str:
        s = self.text
        n = self.n
        start = self.pos
        if start >= n or s[start] != '"':
            raise ValueError("corrupted_config:expected_string")
        i = start + 1
        while i < n:
            c = s[i]
            if c == "\\":
                if i + 1 >= n:
                    raise ValueError("corrupted_config:unterminated_escape")
                i += 2
                continue
            if c == '"':
                raw_token = s[start : i + 1]
                try:
                    val = json.loads(raw_token)
                except Exception as exc:
                    raise ValueError("corrupted_config:invalid_string") from exc
                self.pos = i + 1
                return val
            if ord(c) < 0x20:
                raise ValueError("corrupted_config:control_char_in_string")
            i += 1
        raise ValueError("corrupted_config:unterminated_string")

    def parse_number(self) -> _JSONCNode:
        m = re.match(r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?", self.text[self.pos :])
        if not m:
            raise ValueError("corrupted_config:invalid_number")
        token = m.group(0)
        start = self.pos
        end = start + len(token)
        if end < self.n and (self.text[end].isalpha() or self.text[end] in "._"):
            raise ValueError("corrupted_config:invalid_number_suffix")
        try:
            val = json.loads(token)
        except Exception as exc:
            raise ValueError("corrupted_config:invalid_number") from exc
        self.pos = end
        return _JSONCNode("scalar", val, start, end)

    def parse_array(self) -> _JSONCNode:
        start = self.pos
        self.pos += 1
        items: list[Any] = []
        while True:
            self.skip_ws_and_comments()
            if self.pos >= self.n:
                raise ValueError("corrupted_config:unterminated_array")
            if self.text[self.pos] == "]":
                self.pos += 1
                return _JSONCNode("array", items, start, self.pos)
            elem = self.parse_value()
            items.append(elem.value)
            self.skip_ws_and_comments()
            if self.pos >= self.n:
                raise ValueError("corrupted_config:unterminated_array")
            if self.text[self.pos] == ",":
                self.pos += 1
                self.skip_ws_and_comments()
                if self.pos < self.n and self.text[self.pos] == "]":
                    self.pos += 1
                    return _JSONCNode("array", items, start, self.pos)
                continue
            if self.text[self.pos] == "]":
                self.pos += 1
                return _JSONCNode("array", items, start, self.pos)
            raise ValueError("corrupted_config:expected_comma_or_array_end")

    def parse_object(self) -> _JSONCNode:
        start = self.pos
        self.pos += 1
        obj: dict[str, Any] = {}
        members: list[tuple[str, int, int, _JSONCNode]] = []
        while True:
            self.skip_ws_and_comments()
            if self.pos >= self.n:
                raise ValueError("corrupted_config:unterminated_object")
            if self.text[self.pos] == "}":
                self.pos += 1
                return _JSONCNode("object", obj, start, self.pos, members=members)
            if self.text[self.pos] != '"':
                raise ValueError("corrupted_config:expected_property_key")
            m_start = self.pos
            key = self.parse_string_raw()
            k_end = self.pos
            self.skip_ws_and_comments()
            if self.pos >= self.n or self.text[self.pos] != ":":
                raise ValueError("corrupted_config:expected_colon")
            self.pos += 1
            v_node = self.parse_value()
            obj[key] = v_node.value
            members.append((key, m_start, k_end, v_node))
            self.skip_ws_and_comments()
            if self.pos >= self.n:
                raise ValueError("corrupted_config:unterminated_object")
            if self.text[self.pos] == ",":
                self.pos += 1
                self.skip_ws_and_comments()
                if self.pos < self.n and self.text[self.pos] == "}":
                    self.pos += 1
                    return _JSONCNode("object", obj, start, self.pos, members=members)
                continue
            if self.text[self.pos] == "}":
                self.pos += 1
                return _JSONCNode("object", obj, start, self.pos, members=members)
            raise ValueError("corrupted_config:expected_comma_or_object_end")


def _parse_jsonc_root(text: str) -> _JSONCNode:
    return _JSONCParser(text).parse_root_object()


def _indent_json(value: Any, base_indent: str) -> str:
    dumped = json.dumps(value, indent=2, ensure_ascii=False)
    lines = dumped.splitlines()
    if len(lines) <= 1:
        return dumped
    return lines[0] + "\n" + "\n".join(base_indent + line for line in lines[1:])


def _detect_line_indent(text: str, pos: int, fallback: str = "  ") -> str:
    line_start = text.rfind("\n", 0, pos) + 1
    prefix = text[line_start:pos]
    m = re.match(r"[ \t]*", prefix)
    return m.group(0) if (m and m.group(0)) else fallback


def _find_child_member(node: _JSONCNode, key: str) -> Optional[tuple[int, tuple[str, int, int, _JSONCNode]]]:
    for idx, m in enumerate(node.members):
        if m[0] == key:
            return idx, m
    return None


def _jsonc_insert_into_object(text: str, obj_node: _JSONCNode, key: str, value: Any, depth: int) -> str:
    prop_indent = "  " * depth
    close_indent = "  " * max(0, depth - 1)
    if obj_node.members:
        last_key, last_m_start, _, last_val = obj_node.members[-1]
        _ = last_key
        prop_indent = _detect_line_indent(text, last_m_start, fallback=prop_indent)
        rendered_val = _indent_json(value, prop_indent)
        prop_text = f"{json.dumps(key, ensure_ascii=False)}: {rendered_val}"
        # 检查最后一个成员后面到 '}' 之间是否已经有尾随逗号
        tail_between = text[last_val.end : obj_node.end - 1]
        comma_pos = None
        i = 0
        while i < len(tail_between):
            c = tail_between[i]
            if c in " \t\r\n":
                i += 1
                continue
            if c == ",":
                comma_pos = last_val.end + i + 1
                break
            break
        if comma_pos is not None:
            return text[:comma_pos] + f"\n{prop_indent}{prop_text}" + text[comma_pos:]
        return text[: last_val.end] + f",\n{prop_indent}{prop_text}" + text[last_val.end :]

    # 空对象 {}（内部可能带有注释）
    rendered_val = _indent_json(value, prop_indent)
    prop_text = f"{json.dumps(key, ensure_ascii=False)}: {rendered_val}"
    inner = text[obj_node.start + 1 : obj_node.end - 1]
    if inner.strip():
        return text[: obj_node.end - 1].rstrip(" \t") + f"\n{prop_indent}{prop_text}\n{close_indent}" + text[obj_node.end - 1 :]
    return text[: obj_node.start + 1] + f"\n{prop_indent}{prop_text}\n{close_indent}" + text[obj_node.end - 1 :]


def _jsonc_upsert_path(text: str, container_keys: list[str], server_key: str, entry: dict[str, Any]) -> str:
    if not text.strip():
        root_obj: dict[str, Any] = {}
        cur = root_obj
        for ck in container_keys:
            cur[ck] = {}
            cur = cur[ck]
        cur[server_key] = entry
        return json.dumps(root_obj, indent=2, ensure_ascii=False) + "\n"

    root = _parse_jsonc_root(text)
    cur_node = root
    for depth_idx, ck in enumerate(container_keys, start=1):
        hit = _find_child_member(cur_node, ck)
        if hit is None:
            sub_payload: Any = entry
            for rem_ck in reversed(container_keys[depth_idx:]):
                sub_payload = {rem_ck: sub_payload}
            sub_payload = {server_key: entry} if depth_idx == len(container_keys) else {container_keys[depth_idx]: {server_key: entry}}
            # 构造剩余完整子树一次性插入
            nested: Any = {server_key: entry}
            for rem_ck in reversed(container_keys[depth_idx:]):
                nested = {rem_ck: nested}
            updated = _jsonc_insert_into_object(text, cur_node, ck, nested, depth=depth_idx)
            _parse_jsonc_root(updated)
            return updated if updated.endswith("\n") else updated + "\n"
        _, (_, _, _, child_node) = hit
        if child_node.kind != "object":
            raise ValueError(f"invalid_mcp_container:{ck}")
        cur_node = child_node

    server_depth = len(container_keys) + 1
    existing_hit = _find_child_member(cur_node, server_key)
    if existing_hit is not None:
        _, (_, m_start, _, val_node) = existing_hit
        indent = _detect_line_indent(text, m_start, fallback="  " * server_depth)
        rendered = _indent_json(entry, indent)
        updated = text[: val_node.start] + rendered + text[val_node.end :]
    else:
        updated = _jsonc_insert_into_object(text, cur_node, server_key, entry, depth=server_depth)
    _parse_jsonc_root(updated)
    return updated if updated.endswith("\n") else updated + "\n"


def _jsonc_remove_path(text: str, container_keys: list[str], server_key: str) -> tuple[str, bool]:
    root = _parse_jsonc_root(text)
    cur_node = root
    for ck in container_keys:
        hit = _find_child_member(cur_node, ck)
        if hit is None:
            return text, False
        _, (_, _, _, child_node) = hit
        if child_node.kind != "object":
            raise ValueError(f"invalid_mcp_container:{ck}")
        cur_node = child_node

    target_hit = _find_child_member(cur_node, server_key)
    if target_hit is None:
        return text, False

    idx, (_, m_start, _, val_node) = target_hit
    members = cur_node.members
    del_start = m_start
    del_end = val_node.end

    # 若后续有紧邻逗号，一并移除该逗号与行尾空白；若为末尾元素且前一个元素后有逗号，移除前一个元素后的逗号（不动中间注释）
    after_pos = del_end
    while after_pos < cur_node.end - 1 and text[after_pos] in " \t":
        after_pos += 1
    if after_pos < cur_node.end - 1 and text[after_pos] == ",":
        del_end = after_pos + 1
        # 若该行在 m_start 前只有缩进且逗号后是换行，连整行缩进与换行干净删掉
        line_start = text.rfind("\n", cur_node.start, del_start)
        if line_start >= cur_node.start and text[line_start + 1 : del_start].strip() == "":
            if del_end < len(text) and text[del_end : del_end + 2] == "\r\n":
                del_start = line_start + 1
                del_end += 2
            elif del_end < len(text) and text[del_end] == "\n":
                del_start = line_start + 1
                del_end += 1
    else:
        if idx > 0:
            prev_end = members[idx - 1][3].end
            between = text[prev_end:del_start]
            c_idx = between.find(",")
            if c_idx >= 0:
                comma_abs = prev_end + c_idx
                # 仅删除前一个逗号本身，保留两者之间可能存在的注释！
                line_start = text.rfind("\n", comma_abs + 1, del_start)
                if line_start >= comma_abs + 1 and text[line_start + 1 : del_start].strip() == "":
                    del_start = line_start + 1
                    if del_end < len(text) and text[del_end : del_end + 2] == "\r\n":
                        del_end += 2
                    elif del_end < len(text) and text[del_end] == "\n":
                        del_end += 1
                updated = text[:comma_abs] + text[comma_abs + 1 : del_start] + text[del_end:]
                _parse_jsonc_root(updated)
                return (updated if updated.endswith("\n") else updated + "\n"), True
        # 唯一元素：不动容器外的任何内容，若独占一行则删该行
        line_start = text.rfind("\n", cur_node.start, del_start)
        if line_start >= cur_node.start and text[line_start + 1 : del_start].strip() == "":
            if del_end < len(text) and text[del_end : del_end + 2] == "\r\n":
                del_start = line_start + 1
                del_end += 2
            elif del_end < len(text) and text[del_end] == "\n":
                del_start = line_start + 1
                del_end += 1

    updated = text[:del_start] + text[del_end:]
    _parse_jsonc_root(updated)
    return (updated if updated.endswith("\n") else updated + "\n"), True


# MARK: - TOML 1.0 纯标准库解析、完整性校验与 Codex 托管块结构核验（兼容 Python 3.9+）

_TOML_SYNAPSE_HEADER_RE = re.compile(
    r"(?m)^\s*\[{1,2}\s*mcp_servers\.(?:\"agent-synapse\"|'agent-synapse'|agent-synapse)(?:\.[^\]]+)?\s*\]{1,2}\s*(?:#.*)?$"
)
_TOML_BARE_KEY_RE = re.compile(r"[A-Za-z0-9_-]+")
_TOML_DEC_INT_RE = re.compile(r"^[+-]?(?:0|[1-9](?:_?[0-9])*)$")
_TOML_HEX_INT_RE = re.compile(r"^0x[0-9A-Fa-f](?:_?[0-9A-Fa-f])*$")
_TOML_OCT_INT_RE = re.compile(r"^0o[0-7](?:_?[0-7])*$")
_TOML_BIN_INT_RE = re.compile(r"^0b[01](?:_?[01])*$")
_TOML_FLOAT_RE = re.compile(
    r"^[+-]?(?:0|[1-9](?:_?[0-9])*)(?:\.[0-9](?:_?[0-9])*(?:[eE][+-]?[0-9](?:_?[0-9])*)?|[eE][+-]?[0-9](?:_?[0-9])*)$"
)
_TOML_DATETIME_RE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}(?:[Tt ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})?)?|\d{2}:\d{2}:\d{2}(?:\.\d+)?)$"
)


class _TomlCompatParser:
    """面向 Codex config.toml 的纯标准库 TOML 1.0 解析器（Python 3.9+，严格检测重复键与表冲突）。"""

    def __init__(self, text: str) -> None:
        self.text = text
        self.n = len(text)
        self.pos = 0
        self.root: dict[str, Any] = {}
        self.current: dict[str, Any] = self.root
        self.explicit_tables: set[int] = set()
        self.dotted_tables: set[int] = set()
        self.inline_tables: set[int] = set()
        self.array_tables: set[int] = set()
        self._keepalive: list[Any] = [self.root]
        self.comment_lines: list[tuple[int, int, str]] = []

    def _err(self, code: str) -> ValueError:
        return ValueError(f"corrupted_config:{code}")

    def _skip_ws(self) -> None:
        while self.pos < self.n and self.text[self.pos] in (" ", "\t"):
            self.pos += 1

    def _skip_comment(self, *, full_line_start: Optional[int] = None) -> None:
        if self.pos < self.n and self.text[self.pos] == "#":
            c_start = self.pos
            while self.pos < self.n and self.text[self.pos] not in ("\n", "\r"):
                ch = self.text[self.pos]
                if ord(ch) < 0x20 and ch != "\t" or ord(ch) == 0x7F:
                    raise self._err("invalid_toml_control_char")
                self.pos += 1
            if full_line_start is not None:
                line_end = self.pos
                if line_end < self.n and self.text[line_end : line_end + 2] == "\r\n":
                    line_end += 2
                elif line_end < self.n and self.text[line_end] == "\n":
                    line_end += 1
                self.comment_lines.append((full_line_start, line_end, self.text[c_start : self.pos].strip()))

    def _skip_ws_nl_comments(self, *, record_full_lines: bool = False) -> None:
        while self.pos < self.n:
            line_start = self.pos
            self._skip_ws()
            if self.pos >= self.n:
                break
            ch = self.text[self.pos]
            if ch == "#":
                is_full = record_full_lines and (line_start == 0 or self.text[line_start - 1] in ("\n", "\r"))
                self._skip_comment(full_line_start=line_start if is_full else None)
                continue
            if ch == "\n":
                self.pos += 1
                continue
            if ch == "\r":
                if self.pos + 1 < self.n and self.text[self.pos + 1] == "\n":
                    self.pos += 2
                    continue
                raise self._err("invalid_toml_cr")
            break

    def _expect_line_end(self) -> None:
        self._skip_ws()
        if self.pos < self.n and self.text[self.pos] == "#":
            self._skip_comment()
        if self.pos >= self.n:
            return
        if self.text[self.pos] == "\n":
            self.pos += 1
            return
        if self.text[self.pos : self.pos + 2] == "\r\n":
            self.pos += 2
            return
        raise self._err("unexpected_toml_trailing_token")

    def _parse_basic_escape(self) -> str:
        if self.pos >= self.n:
            raise self._err("unterminated_toml_string")
        esc = self.text[self.pos]
        self.pos += 1
        simple = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", '"': '"', "\\": "\\"}
        if esc in simple:
            return simple[esc]
        if esc in ("u", "U"):
            width = 4 if esc == "u" else 8
            hex_part = self.text[self.pos : self.pos + width]
            if len(hex_part) != width or not re.fullmatch(r"[0-9A-Fa-f]+", hex_part):
                raise self._err("invalid_toml_unicode_escape")
            self.pos += width
            cp = int(hex_part, 16)
            if cp > 0x10FFFF or 0xD800 <= cp <= 0xDFFF:
                raise self._err("invalid_toml_unicode_escape")
            return chr(cp)
        raise self._err("invalid_toml_escape")

    def _parse_basic_string(self) -> str:
        assert self.text[self.pos] == '"'
        if self.text[self.pos : self.pos + 3] == '"""':
            self.pos += 3
            if self.text[self.pos : self.pos + 2] == "\r\n":
                self.pos += 2
            elif self.pos < self.n and self.text[self.pos] == "\n":
                self.pos += 1
            out: list[str] = []
            while self.pos < self.n:
                if self.text[self.pos : self.pos + 3] == '"""':
                    q = 0
                    while self.pos + q < self.n and self.text[self.pos + q] == '"':
                        q += 1
                    if q <= 5:
                        out.append('"' * (q - 3))
                        self.pos += q
                        return "".join(out)
                    raise self._err("invalid_toml_multiline_quotes")
                ch = self.text[self.pos]
                if ch == "\\":
                    self.pos += 1
                    ws_pos = self.pos
                    while ws_pos < self.n and self.text[ws_pos] in (" ", "\t"):
                        ws_pos += 1
                    if ws_pos < self.n and (self.text[ws_pos] == "\n" or self.text[ws_pos : ws_pos + 2] == "\r\n"):
                        self.pos = ws_pos
                        while self.pos < self.n and self.text[self.pos] in (" ", "\t", "\r", "\n"):
                            self.pos += 1
                        continue
                    out.append(self._parse_basic_escape())
                    continue
                if ord(ch) < 0x20 and ch not in ("\t", "\n", "\r") or ord(ch) == 0x7F:
                    raise self._err("invalid_toml_control_char")
                out.append(ch)
                self.pos += 1
            raise self._err("unterminated_toml_multiline_string")
        self.pos += 1
        out_s: list[str] = []
        while self.pos < self.n:
            ch = self.text[self.pos]
            if ch == '"':
                self.pos += 1
                return "".join(out_s)
            if ch in ("\n", "\r"):
                raise self._err("unterminated_toml_string")
            if ch == "\\":
                self.pos += 1
                out_s.append(self._parse_basic_escape())
                continue
            if ord(ch) < 0x20 and ch != "\t" or ord(ch) == 0x7F:
                raise self._err("invalid_toml_control_char")
            out_s.append(ch)
            self.pos += 1
        raise self._err("unterminated_toml_string")

    def _parse_literal_string(self) -> str:
        assert self.text[self.pos] == "'"
        if self.text[self.pos : self.pos + 3] == "'''":
            self.pos += 3
            if self.text[self.pos : self.pos + 2] == "\r\n":
                self.pos += 2
            elif self.pos < self.n and self.text[self.pos] == "\n":
                self.pos += 1
            out: list[str] = []
            while self.pos < self.n:
                if self.text[self.pos : self.pos + 3] == "'''":
                    q = 0
                    while self.pos + q < self.n and self.text[self.pos + q] == "'":
                        q += 1
                    if q <= 5:
                        out.append("'" * (q - 3))
                        self.pos += q
                        return "".join(out)
                    raise self._err("invalid_toml_multiline_quotes")
                ch = self.text[self.pos]
                if ord(ch) < 0x20 and ch not in ("\t", "\n", "\r") or ord(ch) == 0x7F:
                    raise self._err("invalid_toml_control_char")
                out.append(ch)
                self.pos += 1
            raise self._err("unterminated_toml_multiline_string")
        self.pos += 1
        start = self.pos
        while self.pos < self.n:
            ch = self.text[self.pos]
            if ch == "'":
                val = self.text[start : self.pos]
                self.pos += 1
                return val
            if ch in ("\n", "\r"):
                raise self._err("unterminated_toml_string")
            if ord(ch) < 0x20 and ch != "\t" or ord(ch) == 0x7F:
                raise self._err("invalid_toml_control_char")
            self.pos += 1
        raise self._err("unterminated_toml_string")

    def _parse_single_key(self) -> str:
        self._skip_ws()
        if self.pos >= self.n:
            raise self._err("empty_toml_key")
        ch = self.text[self.pos]
        if ch == '"':
            if self.text[self.pos : self.pos + 3] == '"""':
                raise self._err("multiline_toml_key")
            return self._parse_basic_string()
        if ch == "'":
            if self.text[self.pos : self.pos + 3] == "'''":
                raise self._err("multiline_toml_key")
            return self._parse_literal_string()
        m = _TOML_BARE_KEY_RE.match(self.text, self.pos)
        if not m:
            raise self._err("invalid_toml_key")
        self.pos = m.end()
        return m.group(0)

    def _parse_key_path(self) -> list[str]:
        parts = [self._parse_single_key()]
        while True:
            self._skip_ws()
            if self.pos < self.n and self.text[self.pos] == ".":
                self.pos += 1
                parts.append(self._parse_single_key())
                continue
            break
        return parts

    def _parse_array(self) -> list[Any]:
        assert self.text[self.pos] == "["
        self.pos += 1
        items: list[Any] = []
        while True:
            self._skip_ws_nl_comments()
            if self.pos >= self.n:
                raise self._err("unterminated_toml_array")
            if self.text[self.pos] == "]":
                self.pos += 1
                return items
            items.append(self._parse_value())
            self._skip_ws_nl_comments()
            if self.pos >= self.n:
                raise self._err("unterminated_toml_array")
            if self.text[self.pos] == ",":
                self.pos += 1
                continue
            if self.text[self.pos] == "]":
                self.pos += 1
                return items
            raise self._err("invalid_toml_array_separator")

    def _parse_inline_table(self) -> dict[str, Any]:
        assert self.text[self.pos] == "{"
        self.pos += 1
        tbl: dict[str, Any] = {}
        self._keepalive.append(tbl)
        local_dotted: list[dict[str, Any]] = []
        self._skip_ws()
        if self.pos < self.n and self.text[self.pos] == "}":
            self.pos += 1
            self.inline_tables.add(id(tbl))
            return tbl
        while True:
            self._skip_ws()
            if self.pos >= self.n or self.text[self.pos] in ("\n", "\r"):
                raise self._err("unterminated_toml_inline_table")
            path = self._parse_key_path()
            self._skip_ws()
            if self.pos >= self.n or self.text[self.pos] != "=":
                raise self._err("missing_toml_equals")
            self.pos += 1
            self._skip_ws()
            val = self._parse_value()
            self._assign_dotted(tbl, path, val, created_dotted=local_dotted)
            self._skip_ws()
            if self.pos >= self.n:
                raise self._err("unterminated_toml_inline_table")
            if self.text[self.pos] == ",":
                self.pos += 1
                self._skip_ws()
                if self.pos < self.n and self.text[self.pos] == "}":
                    raise self._err("trailing_comma_toml_inline_table")
                continue
            if self.text[self.pos] == "}":
                self.pos += 1
                self.inline_tables.add(id(tbl))
                for d in local_dotted:
                    self.inline_tables.add(id(d))
                return tbl
            raise self._err("invalid_toml_inline_table_separator")

    def _parse_value(self) -> Any:
        self._skip_ws()
        if self.pos >= self.n:
            raise self._err("missing_toml_value")
        ch = self.text[self.pos]
        if ch == '"':
            return self._parse_basic_string()
        if ch == "'":
            return self._parse_literal_string()
        if ch == "[":
            return self._parse_array()
        if ch == "{":
            return self._parse_inline_table()
        start = self.pos
        while self.pos < self.n and self.text[self.pos] not in (" ", "\t", "\n", "\r", ",", "]", "}", "#"):
            self.pos += 1
        # 允许日期与时间之间以单个空格分隔（TOML 1.0 local/offset date-time）
        tok = self.text[start : self.pos]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", tok) and self.pos < self.n and self.text[self.pos] == " ":
            save_pos = self.pos
            self.pos += 1
            t_start = self.pos
            while self.pos < self.n and self.text[self.pos] not in (" ", "\t", "\n", "\r", ",", "]", "}", "#"):
                self.pos += 1
            candidate = tok + " " + self.text[t_start : self.pos]
            if _TOML_DATETIME_RE.fullmatch(candidate):
                return ("__toml_dt__", candidate)
            self.pos = save_pos
        if not tok:
            raise self._err("missing_toml_value")
        if tok == "true":
            return True
        if tok == "false":
            return False
        if tok in ("inf", "+inf", "-inf"):
            return float(tok)
        if tok in ("nan", "+nan", "-nan"):
            return ("__toml_nan__", tok)
        if _TOML_DEC_INT_RE.fullmatch(tok):
            return int(tok.replace("_", ""), 10)
        if _TOML_HEX_INT_RE.fullmatch(tok):
            return int(tok.replace("_", ""), 16)
        if _TOML_OCT_INT_RE.fullmatch(tok):
            return int(tok.replace("_", ""), 8)
        if _TOML_BIN_INT_RE.fullmatch(tok):
            return int(tok.replace("_", ""), 2)
        if _TOML_FLOAT_RE.fullmatch(tok):
            return float(tok.replace("_", ""))
        if _TOML_DATETIME_RE.fullmatch(tok):
            return ("__toml_dt__", tok)
        raise self._err("invalid_toml_value")

    def _assign_dotted(
        self,
        target: dict[str, Any],
        path: list[str],
        val: Any,
        *,
        created_dotted: Optional[list[dict[str, Any]]] = None,
    ) -> None:
        node = target
        for seg in path[:-1]:
            if seg not in node:
                nxt: dict[str, Any] = {}
                self._keepalive.append(nxt)
                self.dotted_tables.add(id(nxt))
                if created_dotted is not None:
                    created_dotted.append(nxt)
                node[seg] = nxt
                node = nxt
            else:
                existing = node[seg]
                if not isinstance(existing, dict):
                    raise self._err("toml_key_conflict")
                if id(existing) in self.inline_tables or id(existing) in self.explicit_tables:
                    raise self._err("toml_table_redefine")
                node = existing
        leaf = path[-1]
        if leaf in node:
            raise self._err("duplicate_toml_key")
        node[leaf] = val

    def _descend_header_parents(self, parents: list[str]) -> dict[str, Any]:
        node = self.root
        for seg in parents:
            if seg not in node:
                nxt: dict[str, Any] = {}
                self._keepalive.append(nxt)
                node[seg] = nxt
                node = nxt
            else:
                existing = node[seg]
                if isinstance(existing, list):
                    if id(existing) not in self.array_tables or not existing:
                        raise self._err("toml_array_table_conflict")
                    node = existing[-1]
                elif isinstance(existing, dict):
                    if id(existing) in self.inline_tables:
                        raise self._err("toml_inline_table_immutable")
                    node = existing
                else:
                    raise self._err("toml_table_conflict")
        return node

    def _parse_header(self) -> None:
        assert self.text[self.pos] == "["
        is_array = self.text[self.pos : self.pos + 2] == "[["
        self.pos += 2 if is_array else 1
        self._skip_ws()
        if self.pos >= self.n or self.text[self.pos] == "]":
            raise self._err("empty_toml_table_header")
        path = self._parse_key_path()
        self._skip_ws()
        closing = "]]" if is_array else "]"
        if self.text[self.pos : self.pos + len(closing)] != closing:
            raise self._err("unterminated_toml_table_header")
        self.pos += len(closing)
        self._expect_line_end()

        parent = self._descend_header_parents(path[:-1])
        leaf = path[-1]
        if is_array:
            if leaf not in parent:
                elem: dict[str, Any] = {}
                arr: list[dict[str, Any]] = [elem]
                self._keepalive.append(arr)
                self._keepalive.append(elem)
                self.array_tables.add(id(arr))
                parent[leaf] = arr
                self.current = elem
            else:
                existing = parent[leaf]
                if not isinstance(existing, list) or id(existing) not in self.array_tables:
                    raise self._err("toml_array_table_conflict")
                elem2: dict[str, Any] = {}
                self._keepalive.append(elem2)
                existing.append(elem2)
                self.current = elem2
            return

        if leaf not in parent:
            tbl: dict[str, Any] = {}
            self._keepalive.append(tbl)
            self.explicit_tables.add(id(tbl))
            parent[leaf] = tbl
            self.current = tbl
            return
        existing_t = parent[leaf]
        if (
            not isinstance(existing_t, dict)
            or id(existing_t) in self.explicit_tables
            or id(existing_t) in self.dotted_tables
            or id(existing_t) in self.inline_tables
        ):
            raise self._err("duplicate_toml_table")
        self.explicit_tables.add(id(existing_t))
        self.current = existing_t

    def parse(self) -> dict[str, Any]:
        while self.pos < self.n:
            self._skip_ws_nl_comments(record_full_lines=True)
            if self.pos >= self.n:
                break
            if self.text[self.pos] == "[":
                self._parse_header()
                continue
            path = self._parse_key_path()
            self._skip_ws()
            if self.pos >= self.n or self.text[self.pos] != "=":
                raise self._err("missing_toml_equals")
            self.pos += 1
            self._skip_ws()
            val = self._parse_value()
            self._expect_line_end()
            self._assign_dotted(self.current, path, val)
        return self.root


def _parse_toml_with_comments(text: str) -> tuple[dict[str, Any], list[tuple[int, int, str]]]:
    if "\x00" in text:
        raise ValueError("corrupted_config:nul_byte")
    parser = _TomlCompatParser(text)
    doc = parser.parse()
    return doc, parser.comment_lines


def _find_toml_managed_block_span(text: str, comment_lines: Optional[list[tuple[int, int, str]]] = None) -> Optional[tuple[int, int]]:
    """仅基于顶层注释行定位托管块起止字节区间，防止字符串内假标记或重复/倒置标记。"""
    if comment_lines is None:
        _, comment_lines = _parse_toml_with_comments(text)
    begins = [(s, e) for s, e, c in comment_lines if c == TOML_BEGIN]
    ends = [(s, e) for s, e, c in comment_lines if c == TOML_END]
    if not begins and not ends:
        return None
    if len(begins) != len(ends):
        raise ValueError("corrupted_config:unbalanced_managed_toml_markers")
    if len(begins) > 1:
        raise ValueError("corrupted_config:duplicate_managed_toml_markers")
    b_start, _ = begins[0]
    e_start, e_end = ends[0]
    if b_start > e_start:
        raise ValueError("corrupted_config:inverted_managed_toml_markers")
    return b_start, e_end


def _validate_toml_basic(text: str) -> None:
    _, comment_lines = _parse_toml_with_comments(text)
    _find_toml_managed_block_span(text, comment_lines)


def _extract_toml_managed_block(text: str) -> Optional[str]:
    try:
        span = _find_toml_managed_block_span(text)
    except ValueError:
        return None
    if span is None:
        return None
    return text[span[0] : span[1]].rstrip("\r\n")


def _strip_synapse_from_toml_doc(doc: dict[str, Any]) -> dict[str, Any]:
    cloned = copy.deepcopy(doc)
    ms = cloned.get("mcp_servers")
    if isinstance(ms, dict):
        ms.pop("agent-synapse", None)
        if not ms:
            cloned.pop("mcp_servers", None)
    return cloned


def _remove_codex_toml_block_text(text: str, span: tuple[int, int]) -> str:
    before_part = text[: span[0]].rstrip()
    after_part = text[span[1] :].lstrip("\r\n")
    after_trimmed = after_part.rstrip()
    if before_part and after_trimmed:
        return before_part + "\n\n" + after_trimmed + "\n"
    if before_part:
        return before_part + "\n"
    if after_trimmed:
        return after_trimmed + "\n"
    return ""


def _analyze_codex_toml_managed(text: str) -> dict[str, Any]:
    """完整解析并核验 Codex TOML 托管块归属与移除安全性：
    TOML 结束注释不会结束当前表；若注释后紧跟裸键值（即使不带表头），它会归属到 agent-synapse.env，
    直接删块会导致自定义键被重归属给前一张表，甚至因同名键破坏整个 TOML。"""
    full_doc, comment_lines = _parse_toml_with_comments(text)
    span = _find_toml_managed_block_span(text, comment_lines)
    ms_val = full_doc.get("mcp_servers")
    if ms_val is not None and not isinstance(ms_val, dict):
        raise ValueError("corrupted_config:mcp_servers_not_table")
    has_parsed_entry = isinstance(ms_val, dict) and ("agent-synapse" in ms_val)
    parsed_entry = ms_val.get("agent-synapse") if has_parsed_entry else None
    if span is None:
        return {
            "hasEntry": has_parsed_entry,
            "managedBlock": None,
            "blockSha256": None,
            "blockExclusive": False,
            "safeRemovedText": None,
        }
    managed_block = text[span[0] : span[1]].rstrip("\r\n")
    block_sha = _canonical_toml_block_sha256(managed_block)
    block_exclusive = False
    try:
        block_doc, _ = _parse_toml_with_comments(managed_block)
        b_ms = block_doc.get("mcp_servers")
        if (
            set(block_doc.keys()) == {"mcp_servers"}
            and isinstance(b_ms, dict)
            and set(b_ms.keys()) == {"agent-synapse"}
            and has_parsed_entry
            and parsed_entry == b_ms["agent-synapse"]
        ):
            block_exclusive = True
    except ValueError:
        block_exclusive = False

    safe_removed_text: Optional[str] = None
    if block_exclusive:
        candidate = _remove_codex_toml_block_text(text, span)
        try:
            after_doc, after_comments = _parse_toml_with_comments(candidate)
            if _find_toml_managed_block_span(candidate, after_comments) is None:
                after_ms = after_doc.get("mcp_servers")
                still_has_entry = isinstance(after_ms, dict) and ("agent-synapse" in after_ms)
                if not still_has_entry and _strip_synapse_from_toml_doc(after_doc) == _strip_synapse_from_toml_doc(full_doc):
                    safe_removed_text = candidate
        except ValueError:
            safe_removed_text = None

    return {
        "hasEntry": has_parsed_entry,
        "managedBlock": managed_block,
        "blockSha256": block_sha,
        "blockExclusive": block_exclusive,
        "safeRemovedText": safe_removed_text,
    }


# MARK: - 8 家支持宿主规格定义与纯本地安装检测（绝不靠配置文件残留推断，绝不启动外部进程）

def _host_specs(home: Optional[Path] = None) -> list[dict[str, Any]]:
    h = (home or Path.home()).expanduser().resolve()
    return [
        {
            "id": "agy",
            "title": "Antigravity",
            "appBundles": ["Antigravity.app"],
            "cliBinaries": ["agy"],
            "mcpType": "json_mcpServers",
            "containerKeys": ["mcpServers"],
            "mcpFile": h / ".gemini/config/mcp_config.json",
        },
        {
            "id": "codex",
            "title": "Codex",
            "appBundles": ["Codex.app", "ChatGPT.app"],
            "cliBinaries": ["codex"],
            "mcpType": "codex_toml",
            "containerKeys": ["mcp_servers"],
            "mcpFile": h / ".codex/config.toml",
        },
        {
            "id": "claude",
            "title": "Claude Code",
            "appBundles": ["Claude.app"],
            "cliBinaries": ["claude"],
            "mcpType": "json_mcpServers",
            "containerKeys": ["mcpServers"],
            "mcpFile": h / ".claude.json",
        },
        {
            "id": "zcode",
            "title": "ZCode",
            "appBundles": ["ZCode.app"],
            "cliBinaries": ["zcode"],
            "mcpType": "zcode_json",
            "containerKeys": ["mcp", "servers"],
            "mcpFile": h / ".zcode/cli/config.json",
        },
        {
            "id": "opencode",
            "title": "OpenCode",
            "appBundles": ["OpenCode.app"],
            "cliBinaries": ["opencode"],
            "mcpType": "opencode_json",
            "containerKeys": ["mcp"],
            "mcpFile": (
                Path(os.environ["OPENCODE_CONFIG"]).expanduser()
                if (home is None and os.environ.get("OPENCODE_CONFIG", "").strip())
                else (h / ".config/opencode/opencode.json")
            ),
        },
        {
            "id": "gemini",
            "title": "Gemini CLI",
            "appBundles": [],
            "cliBinaries": ["gemini"],
            "mcpType": "json_mcpServers",
            "containerKeys": ["mcpServers"],
            "mcpFile": h / ".gemini/settings.json",
        },
        {
            "id": "cursor",
            "title": "Cursor",
            "appBundles": ["Cursor.app", "Grok Build.app"],
            "cliBinaries": ["cursor"],
            "mcpType": "json_mcpServers",
            "containerKeys": ["mcpServers"],
            "mcpFile": h / ".cursor/mcp.json",
        },
        {
            "id": "windsurf",
            "title": "Windsurf",
            "appBundles": ["Windsurf.app", "Devin.app"],
            "cliBinaries": ["windsurf"],
            "mcpType": "json_mcpServers",
            "containerKeys": ["mcpServers"],
            "mcpFile": h / ".codeium/windsurf/mcp_config.json",
        },
    ]


def _is_isolated_home(home: Optional[Path] = None) -> bool:
    """判断当前是否运行在显式/隔离临时 HOME 下，避免将宿主机 /Applications/*.app 或全局 PATH 污染到隔离环境。"""
    if home is not None:
        return True
    flag = os.environ.get("SYNAPSE_ISOLATED_HOME_ONLY", "").strip().lower()
    if flag in {"1", "true", "yes"}:
        return True
    if flag in {"0", "false", "no"}:
        return False
    env_home = os.environ.get("HOME", "").strip()
    if not env_home:
        return False
    try:
        pw_dir = pwd.getpwuid(os.getuid()).pw_dir
        return Path(env_home).expanduser().resolve() != Path(pw_dir).expanduser().resolve()
    except Exception:
        return False


def _natural_version_key(name: str) -> list[Any]:
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", name)]


def _nvm_bin_dirs(base_home: Path) -> list[Path]:
    nvm_node = base_home / ".nvm" / "versions" / "node"
    try:
        if not nvm_node.is_dir():
            return []
        versions = sorted(os.listdir(nvm_node), key=_natural_version_key, reverse=True)
    except OSError:
        return []
    return [nvm_node / v / "bin" for v in versions if v and not v.startswith(".")]


def _app_search_dirs(home: Optional[Path] = None) -> list[Path]:
    h = (home or Path.home()).expanduser().resolve()
    if "SYNAPSE_APP_DIRS" in os.environ:
        raw = os.environ.get("SYNAPSE_APP_DIRS", "")
        return [Path(p).expanduser() for p in raw.split(os.pathsep) if p.strip()]
    if _is_isolated_home(home):
        return [h / "Applications"]
    return [Path("/Applications"), h / "Applications"]


def _bin_search_dirs(home: Optional[Path] = None) -> list[Path]:
    h = (home or Path.home()).expanduser().resolve()
    if "SYNAPSE_HOST_BIN_DIRS" in os.environ:
        raw = os.environ.get("SYNAPSE_HOST_BIN_DIRS", "")
        return [Path(p).expanduser() for p in raw.split(os.pathsep) if p.strip()]
    only_home = _is_isolated_home(home)
    candidates: list[Path] = []
    if only_home:
        env_path = os.environ.get("PATH", "")
        for seg in env_path.split(os.pathsep):
            if not seg.strip():
                continue
            p = Path(seg).expanduser()
            if _is_path_within(p, h):
                candidates.append(p)
        candidates.extend([
            h / ".local/bin",
            h / "bin",
            h / ".npm-global/bin",
            h / ".volta/bin",
            h / ".bun/bin",
            h / ".cargo/bin",
            h / ".asdf/shims",
            h / ".mise/shims",
            *_nvm_bin_dirs(h),
        ])
    else:
        env_path = os.environ.get("PATH", "")
        for seg in env_path.split(os.pathsep):
            if seg.strip():
                candidates.append(Path(seg).expanduser())
        candidates.extend([
            h / ".local/bin",
            Path("/opt/homebrew/bin"),
            Path("/usr/local/bin"),
            h / ".npm-global/bin",
            h / ".volta/bin",
            h / ".bun/bin",
            h / ".cargo/bin",
            h / ".asdf/shims",
            h / ".mise/shims",
            h / "bin",
            *_nvm_bin_dirs(h),
            Path("/usr/bin"),
            Path("/bin"),
        ])
    deduped: list[Path] = []
    seen: set[str] = set()
    for d in candidates:
        key = os.path.normpath(str(d))
        if key not in seen:
            seen.add(key)
            deduped.append(d)
    return deduped


def _is_valid_app_bundle(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _is_executable_binary(path: Path) -> bool:
    try:
        return path.is_file() and os.access(path, os.X_OK)
    except OSError:
        return False


def _is_host_installed(spec: dict[str, Any], home: Optional[Path] = None) -> bool:
    """纯本地文件系统检测宿主是否已安装（.app 目录或可执行 CLI），绝不靠配置文件残留推断，绝不启动外部进程。"""
    app_bundles = spec.get("appBundles") or []
    if app_bundles:
        for app_dir in _app_search_dirs(home):
            for bundle_name in app_bundles:
                if _is_valid_app_bundle(app_dir / str(bundle_name)):
                    return True
    cli_bins = spec.get("cliBinaries") or []
    if cli_bins:
        for bin_dir in _bin_search_dirs(home):
            for bin_name in cli_bins:
                if _is_executable_binary(bin_dir / str(bin_name)):
                    return True
    return False


def _installed_host_specs(
    home: Optional[Path] = None,
    all_specs: Optional[list[dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    """单一真源：返回本机已安装且 Synapse 支持的宿主集合（供 status / apply / remove 及 UI 共同复用）。"""
    specs = all_specs if all_specs is not None else _host_specs(home)
    return [spec for spec in specs if _is_host_installed(spec, home=home)]


def _mcp_server_entry(spec: dict[str, Any], command: str) -> dict[str, Any]:
    if spec["mcpType"] == "opencode_json":
        return {
            "type": "local",
            "command": [command, "mcp"],
            "enabled": True,
            "environment": {
                "PATH": acp_client._expanded_path(),
            },
        }
    return {
        "command": command,
        "args": ["mcp"],
        "env": {
            "PATH": acp_client._expanded_path(),
        },
    }


def _build_toml_block(command: str) -> str:
    escaped_cmd = command.replace("\\", "\\\\").replace('"', '\\"')
    escaped_path = acp_client._expanded_path().replace("\\", "\\\\").replace('"', '\\"')
    return (
        f"{TOML_BEGIN}\n"
        f"[mcp_servers.agent-synapse]\n"
        f'command = "{escaped_cmd}"\n'
        f'args = ["mcp"]\n'
        f"\n"
        f"[mcp_servers.agent-synapse.env]\n"
        f'PATH = "{escaped_path}"\n'
        f"{TOML_END}\n"
    )


def _is_trusted_synapse_command(cmd_raw: Any, home: Optional[Path] = None) -> bool:
    """严格校验历史接入命令是否为本机受信任的 synapse 可执行文件路径（拒绝裸命令名、包装脚本与未知程序）。"""
    if type(cmd_raw) is not str:
        return False
    cmd_str = cmd_raw.strip()
    if not cmd_str or cmd_str != cmd_raw or any(ch.isspace() for ch in cmd_str):
        return False
    cmd_path = Path(cmd_str)
    if not cmd_path.is_absolute():
        return False
    eff_home = (home or Path.home()).expanduser().resolve()
    repo_bin = (_repo_root() / "bin" / "synapse")
    trusted_literals = {
        os.path.normpath(str(eff_home / ".local" / "bin" / "synapse")),
        os.path.normpath(str(Path.home().expanduser() / ".local" / "bin" / "synapse")),
        os.path.normpath(str(repo_bin)),
        os.path.normpath(str(repo_bin.resolve())),
    }
    norm_cmd = os.path.normpath(cmd_str)
    if norm_cmd in trusted_literals:
        return True
    try:
        if cmd_path.exists() and cmd_path.resolve() == repo_bin.resolve():
            return True
    except OSError:
        return False
    return False


def _unescape_toml_basic_string(raw_quoted: str) -> Optional[str]:
    s = raw_quoted.strip()
    if len(s) < 2 or not (s.startswith('"') and s.endswith('"')):
        return None
    try:
        val = json.loads(s)
        return val if type(val) is str else None
    except Exception:
        return None


def _compute_legacy_confirm_token(
    host_id: str,
    mcp_file: Path,
    file_sha256: str,
    entry_sha256: str,
    *,
    scope: str = "mcp_only",
) -> str:
    try:
        resolved_path = str(mcp_file.resolve())
    except OSError:
        resolved_path = str(mcp_file)
    material = f"legacy-v1|{host_id}|{resolved_path}|{scope}|{file_sha256}|{entry_sha256}".encode("utf-8")
    digest = hashlib.sha256(material).hexdigest()[:32]
    if scope == "bridge":
        return "legacy-rm-bridge-" + digest
    return "legacy-rm-" + digest


def _match_trusted_legacy_snapshot(
    spec: dict[str, Any],
    snapshot_bytes: bytes,
    *,
    home: Optional[Path] = None,
    scope: str = "mcp_only",
) -> Optional[dict[str, Any]]:
    """校验无新版账本记录的历史条目是否严格匹配单一可信旧格式（不自动收编、不泄露任何环境变量值）。"""
    try:
        text = snapshot_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None
    file_sha = _sha256_bytes(snapshot_bytes)
    mcp_file: Path = spec["mcpFile"]
    mtype = spec["mcpType"]
    cmd_str: Optional[str] = None
    entry_sha: Optional[str] = None

    if mtype == "codex_toml":
        try:
            analysis = _analyze_codex_toml_managed(text)
        except ValueError:
            return None
        managed_block = analysis["managedBlock"]
        if managed_block is None or not analysis["blockExclusive"] or analysis["safeRemovedText"] is None:
            return None
        non_empty = [ln.strip() for ln in managed_block.strip().splitlines() if ln.strip()]
        # 严格单一旧版托管块结构：7 行固定顺序，不允许任何额外节、额外键或注释注入
        if len(non_empty) != 7:
            return None
        if (
            non_empty[0] != TOML_BEGIN
            or non_empty[1] != "[mcp_servers.agent-synapse]"
            or non_empty[3] != 'args = ["mcp"]'
            or non_empty[4] != "[mcp_servers.agent-synapse.env]"
            or non_empty[6] != TOML_END
        ):
            return None
        m_cmd = re.fullmatch(r'command\s*=\s*("(?:[^"\\]|\\.)*")', non_empty[2])
        m_path = re.fullmatch(r'PATH\s*=\s*("(?:[^"\\]|\\.)*")', non_empty[5])
        if not m_cmd or not m_path:
            return None
        parsed_cmd = _unescape_toml_basic_string(m_cmd.group(1))
        parsed_path = _unescape_toml_basic_string(m_path.group(1))
        if not parsed_cmd or not _is_trusted_synapse_command(parsed_cmd, home=home):
            return None
        if type(parsed_path) is not str or not parsed_path.strip():
            return None
        cmd_str = parsed_cmd
        entry_sha = _canonical_toml_block_sha256(managed_block)
    else:
        if not text.strip():
            return None
        try:
            root = _parse_jsonc_root(text)
        except ValueError:
            return None
        cur_obj: Any = root.value
        for ck in spec["containerKeys"]:
            if not isinstance(cur_obj, dict) or ck not in cur_obj:
                return None
            cur_obj = cur_obj[ck]
        if not isinstance(cur_obj, dict) or "agent-synapse" not in cur_obj:
            return None
        entry = cur_obj["agent-synapse"]
        if type(entry) is not dict:
            return None
        if mtype == "opencode_json":
            if set(entry.keys()) != {"type", "command", "enabled", "environment"}:
                return None
            if entry.get("type") != "local":
                return None
            if type(entry.get("enabled")) is not bool or entry.get("enabled") is not True:
                return None
            cmd_arr = entry.get("command")
            if (
                type(cmd_arr) is not list
                or len(cmd_arr) != 2
                or type(cmd_arr[0]) is not str
                or cmd_arr[1] != "mcp"
                or not _is_trusted_synapse_command(cmd_arr[0], home=home)
            ):
                return None
            env_obj = entry.get("environment")
            if type(env_obj) is not dict or set(env_obj.keys()) != {"PATH"}:
                return None
            if type(env_obj.get("PATH")) is not str or not env_obj["PATH"].strip():
                return None
            cmd_str = cmd_arr[0]
            entry_sha = _canonical_json_sha256(entry)
        else:
            if set(entry.keys()) != {"command", "args", "env"}:
                return None
            c_val = entry.get("command")
            a_val = entry.get("args")
            e_val = entry.get("env")
            if not _is_trusted_synapse_command(c_val, home=home):
                return None
            if type(a_val) is not list or len(a_val) != 1 or type(a_val[0]) is not str or a_val[0] != "mcp":
                return None
            if type(e_val) is not dict or set(e_val.keys()) != {"PATH"}:
                return None
            if type(e_val.get("PATH")) is not str or not e_val["PATH"].strip():
                return None
            cmd_str = c_val
            entry_sha = _canonical_json_sha256(entry)

    assert cmd_str is not None and entry_sha is not None
    try:
        resolved_mcp_file = str(mcp_file.resolve())
    except OSError:
        resolved_mcp_file = str(mcp_file)
    token = _compute_legacy_confirm_token(spec["id"], mcp_file, file_sha, entry_sha, scope=scope)
    return {
        "host": spec["id"],
        "title": spec["title"],
        "mcpFile": resolved_mcp_file,
        "path": resolved_mcp_file,
        "executable": cmd_str,
        "command": cmd_str,
        "args": ["mcp"],
        "commandSummary": f"{cmd_str} mcp",
        "envKeys": ["PATH"],
        "impact": f"仅从 {spec['title']} 配置文件移除历史 agent-synapse MCP 条目；保留注释、其他所有 MCP、路由设置及登录态与会话历史。",
        "reloadRequired": True,
        "reloadNotice": f"配置移除后，已打开的 {spec['title']} 会话需重载 MCP 或重启宿主后才停止加载。",
        "fileSha256": file_sha,
        "versionSha256": file_sha,
        "entrySha256": entry_sha,
        "confirmToken": token,
    }


def _inspect_mcp_state(spec: dict[str, Any], ledger: dict[str, Any]) -> tuple[str, Optional[str]]:
    """检查目标宿主当前 agent-synapse MCP 的状态与归属（支持基于同一次读取快照核验）："""
    mcp_file: Path = spec["mcpFile"]
    try:
        raw_bytes = _read_mcp_bytes_with_pin(mcp_file)
    except OSError:
        return "corrupted", None
    if raw_bytes is None:
        return "absent", None
    try:
        text = raw_bytes.decode("utf-8")
    except Exception:
        return "corrupted", None

    mtype = spec["mcpType"]
    rec = (ledger.get("managed") or {}).get(spec["id"])
    rec_sha: Optional[str] = None
    if isinstance(rec, dict):
        try:
            if Path(str(rec.get("mcpFile") or "")).resolve() == mcp_file.resolve():
                raw_sha = rec.get("entrySha256")
                if isinstance(raw_sha, str) and len(raw_sha) == 64:
                    rec_sha = raw_sha
        except Exception:
            rec_sha = None

    if mtype == "codex_toml":
        try:
            analysis = _analyze_codex_toml_managed(text)
        except ValueError:
            return "corrupted", None
        managed_block = analysis["managedBlock"]
        if managed_block is None:
            return ("unverified_provenance" if analysis["hasEntry"] else "absent"), None
        if not analysis["blockExclusive"] or analysis["safeRemovedText"] is None:
            return "modified_by_user", None
        cur_sha = analysis["blockSha256"]
        if rec_sha is None:
            return "unverified_provenance", cur_sha
        if cur_sha != rec_sha:
            return "modified_by_user", cur_sha
        return "managed_unmodified", cur_sha

    if not text.strip():
        return "corrupted", None
    try:
        root = _parse_jsonc_root(text)
    except ValueError:
        return "corrupted", None

    cur_obj: Any = root.value
    for ck in spec["containerKeys"]:
        if ck not in cur_obj:
            return "absent", None
        if not isinstance(cur_obj[ck], dict):
            return "corrupted", None
        cur_obj = cur_obj[ck]

    if "agent-synapse" not in cur_obj:
        return "absent", None
    entry_val = cur_obj["agent-synapse"]
    if not isinstance(entry_val, dict):
        return "modified_by_user" if rec_sha else "unverified_provenance", None
    cur_sha = _canonical_json_sha256(entry_val)
    if rec_sha is None:
        return "unverified_provenance", cur_sha
    if cur_sha != rec_sha:
        return "modified_by_user", cur_sha
    return "managed_unmodified", cur_sha


def _has_mcp(spec: dict[str, Any], ledger: Optional[dict[str, Any]] = None) -> bool:
    eff_ledger = ledger if ledger is not None else {"managed": {}}
    st, _ = _inspect_mcp_state(spec, eff_ledger)
    return st in {"managed_unmodified", "modified_by_user", "unverified_provenance"}


def _is_path_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except (OSError, ValueError):
        return False


def _shared_active_hosts(
    spec: dict[str, Any],
    all_specs: list[dict[str, Any]],
    disabled_agents: set[str],
    removing_ids: set[str],
    home: Optional[Path],
) -> list[str]:
    """检查是否有其他仍启用且不在本次一并移除集合中的已安装宿主共享同一个配置文件路径（含软链解析）。"""
    try:
        target_resolved = spec["mcpFile"].resolve()
    except Exception:
        return []
    shared: list[str] = []
    for other in all_specs:
        oid = other["id"]
        if oid == spec["id"] or oid in removing_ids or oid in disabled_agents:
            continue
        try:
            if other["mcpFile"].resolve() == target_resolved:
                if _is_host_installed(other, home=home):
                    shared.append(oid)
        except Exception:
            continue
    return shared


def _safe_atomic_write_with_backup(
    path: Path,
    new_text: str,
    *,
    expected_before_bytes: Optional[bytes],
    validator: Callable[[str], None],
    update_backup: bool = True,
) -> tuple[bool, str, Optional[str], Optional[Callable[[], None]]]:
    """带语法预检、写前 .synapse-bak 备份、并发变更检测与事务回滚闭包的原子写入。"""
    validator(new_text)
    new_bytes = new_text.encode("utf-8")
    bak_path = path.with_name(path.name + ".synapse-bak")
    orig_mode: Optional[int] = None
    prev_bak_bytes: Optional[bytes] = bak_path.read_bytes() if bak_path.is_file() else None
    prev_bak_mode: Optional[int] = (bak_path.stat().st_mode & 0o777) if bak_path.is_file() else None

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if _TEST_PRE_REPLACE_HOOK is not None:
            _TEST_PRE_REPLACE_HOOK(path)

        # 替换前二次核对磁盘原文件，拦截并发修改
        if expected_before_bytes is None:
            if path.exists():
                return False, "refused_concurrent_modification", None, None
        else:
            if not path.is_file():
                return False, "refused_concurrent_modification", None, None
            now_bytes = path.read_bytes()
            if _sha256_bytes(now_bytes) != _sha256_bytes(expected_before_bytes):
                return False, "refused_concurrent_modification", None, None
            orig_mode = path.stat().st_mode & 0o777
            if update_backup:
                # 仅在原文件已通过校验的前提下刷新备份，确保备份永远可恢复
                with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as btmp:
                    btmp_path = Path(btmp.name)
                    try:
                        btmp.write(expected_before_bytes)
                        btmp.flush()
                        os.fsync(btmp.fileno())
                        if orig_mode is not None:
                            os.chmod(btmp_path, orig_mode)
                        os.replace(btmp_path, bak_path)
                    finally:
                        btmp_path.unlink(missing_ok=True)

        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            tmp_path = Path(tmp.name)
            try:
                tmp.write(new_bytes)
                tmp.flush()
                os.fsync(tmp.fileno())
                if orig_mode is not None:
                    os.chmod(tmp_path, orig_mode)
                os.replace(tmp_path, path)
            finally:
                tmp_path.unlink(missing_ok=True)

        def _undo() -> None:
            try:
                if expected_before_bytes is None:
                    path.unlink(missing_ok=True)
                else:
                    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as rtmp:
                        rtmp_path = Path(rtmp.name)
                        try:
                            rtmp.write(expected_before_bytes)
                            rtmp.flush()
                            os.fsync(rtmp.fileno())
                            if orig_mode is not None:
                                os.chmod(rtmp_path, orig_mode)
                            os.replace(rtmp_path, path)
                        finally:
                            rtmp_path.unlink(missing_ok=True)
                if update_backup:
                    if prev_bak_bytes is None:
                        bak_path.unlink(missing_ok=True)
                    else:
                        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as rbtmp:
                            rbtmp_path = Path(rbtmp.name)
                            try:
                                rbtmp.write(prev_bak_bytes)
                                rbtmp.flush()
                                os.fsync(rbtmp.fileno())
                                if prev_bak_mode is not None:
                                    os.chmod(rbtmp_path, prev_bak_mode)
                                os.replace(rbtmp_path, bak_path)
                            finally:
                                rbtmp_path.unlink(missing_ok=True)
            except OSError:
                pass

        return True, "ok", (str(bak_path) if (expected_before_bytes is not None and update_backup) else None), _undo
    except OSError as exc:
        if expected_before_bytes is not None:
            try:
                if (not path.is_file()) or path.read_bytes() not in (expected_before_bytes, new_bytes):
                    if bak_path.is_file():
                        shutil.copy2(bak_path, path)
            except OSError:
                pass
        return False, f"write_failed:{type(exc).__name__}", (str(bak_path) if bak_path.is_file() else None), None


def status(home: Optional[Path] = None, host: str = "all") -> dict[str, Any]:
    target = (host or "all").strip().lower()
    cfg = cfg_mod.load_config(home=home)
    disabled_agents = set(cfg.get("disabledAgents") or [])
    all_specs = _host_specs(home)
    installed_specs = _installed_host_specs(home=home, all_specs=all_specs)
    installed_ids = {s["id"] for s in installed_specs}
    ledger, ledger_corrupted = _load_ledger_checked(home=home)
    target_specs = (
        installed_specs
        if target == "all"
        else [s for s in all_specs if s["id"] == target]
    )
    hosts: list[dict[str, Any]] = []
    for spec in target_specs:
        installed = spec["id"] in installed_ids
        is_disabled = spec["id"] in disabled_agents
        mcp_file: Path = spec["mcpFile"]

        # 未安装宿主绝不触碰或读取其残留/外部配置文件，也不计入桥接或冲突统计
        if not installed:
            hosts.append({
                "id": spec["id"],
                "title": spec["title"],
                "installed": False,
                "disabled": is_disabled,
                "mcpConfigured": False,
                "mcpOwnership": "absent",
                "mcpSharedWith": [],
                "legacyConfirmable": False,
                "bridgeState": "disconnected",
                "configState": "not_installed",
                "runtimeState": "not_installed",
                "runtimeLoadedVerified": False,
                "requiresHostReload": False,
                "hasManagedMcp": False,
                "hasAnyManaged": False,
                "canCancelManaged": False,
                "statusDetail": "not_installed",
                "mcpFile": str(mcp_file),
                "ready": False,
            })
            continue

        snap_bytes: Optional[bytes] = None
        if (mcp_file.is_symlink() and not mcp_file.exists()) or (mcp_file.exists() and not mcp_file.is_file()):
            mcp_state = "corrupted"
        elif mcp_file.is_file():
            try:
                snap_bytes = mcp_file.read_bytes()
            except OSError:
                mcp_state = "corrupted"
            else:
                with _pinned_file_snapshot(mcp_file, snap_bytes):
                    mcp_state, _ = _inspect_mcp_state(spec, ledger)
        else:
            mcp_state = "absent"
        mcp_ok = mcp_state in {"managed_unmodified", "modified_by_user", "unverified_provenance"}
        mcp_shared_with = _shared_active_hosts(spec, all_specs, disabled_agents, {spec["id"]}, home)

        legacy_confirmable = False
        if (
            not ledger_corrupted
            and mcp_state == "unverified_provenance"
            and snap_bytes is not None
            and not mcp_shared_with
        ):
            legacy_confirmable = _match_trusted_legacy_snapshot(spec, snap_bytes, home=home) is not None

        has_managed_mcp = (not ledger_corrupted) and (mcp_state == "managed_unmodified")
        has_any_managed = has_managed_mcp

        # 唯一桥接真源为 MCP：绝不检测、读取或依赖任何宿主 Skill
        if ledger_corrupted or mcp_state == "corrupted":
            bridge_state = "conflict"
        elif mcp_ok:
            bridge_state = "connected" if has_managed_mcp else "connected_external"
        else:
            bridge_state = "disconnected"

        if ledger_corrupted:
            config_state = "corrupted_ledger"
            runtime_state = "blocked_corrupted"
        elif mcp_state == "corrupted":
            config_state = "corrupted"
            runtime_state = "blocked_corrupted"
        elif has_managed_mcp:
            config_state = "configured_managed"
            runtime_state = "requires_host_reload"
        elif mcp_ok:
            config_state = "configured_external"
            runtime_state = "requires_host_reload"
        else:
            config_state = "unconfigured"
            runtime_state = "not_configured"

        can_cancel_managed = bool(
            (not ledger_corrupted)
            and ((has_managed_mcp and not mcp_shared_with) or legacy_confirmable)
        )

        if ledger_corrupted:
            status_detail = "corrupted_ledger"
        elif mcp_state == "corrupted":
            status_detail = "corrupted_config"
        elif is_disabled:
            status_detail = "disabled_route"
        elif mcp_shared_with and mcp_ok:
            status_detail = "shared_config"
        elif bridge_state == "connected_external":
            status_detail = "external_unmanaged"
        elif bridge_state == "connected":
            status_detail = "ok"
        else:
            status_detail = "disconnected"

        hosts.append({
            "id": spec["id"],
            "title": spec["title"],
            "installed": True,
            "disabled": is_disabled,
            "mcpConfigured": mcp_ok,
            "mcpOwnership": mcp_state,
            "mcpSharedWith": mcp_shared_with,
            "legacyConfirmable": legacy_confirmable,
            "bridgeState": bridge_state,
            "configState": config_state,
            "runtimeState": runtime_state,
            "runtimeLoadedVerified": False,
            "requiresHostReload": bool((not ledger_corrupted) and mcp_ok),
            "hasManagedMcp": has_managed_mcp,
            "hasAnyManaged": has_any_managed,
            "canCancelManaged": can_cancel_managed,
            "statusDetail": status_detail,
            "mcpFile": str(mcp_file),
            "ready": bool((not is_disabled) and (not ledger_corrupted) and mcp_ok),
        })
    installed_hosts = [h for h in hosts if h["installed"]]
    enabled_installed = [h for h in installed_hosts if not h["disabled"]]
    bridged_hosts_count = sum(1 for h in installed_hosts if h["bridgeState"] in {"connected", "connected_external"})
    managed_connected_count = sum(1 for h in installed_hosts if h["bridgeState"] == "connected")
    external_connected_count = sum(1 for h in installed_hosts if h["bridgeState"] == "connected_external")
    conflict_count = sum(1 for h in installed_hosts if h["bridgeState"] == "conflict")
    return {
        "bridgeMode": "mcp_only",
        "runtimeVerificationNote": "config_only_requires_host_reload_or_new_process",
        "synapseCommand": _synapse_command(),
        "hostFilter": target,
        "ledgerCorrupted": ledger_corrupted,
        "supportedHostsCount": len(all_specs),
        "availableHostsCount": len(installed_hosts),
        "totalHostsCount": len(installed_hosts),
        "installedCount": len(installed_hosts),
        "enabledInstalledCount": len(enabled_installed),
        "disabledCount": sum(1 for h in installed_hosts if h["disabled"]),
        "readyCount": sum(1 for h in enabled_installed if h["ready"]),
        "bridgedHostsCount": bridged_hosts_count,
        "managedConnectedCount": managed_connected_count,
        "externalConnectedCount": external_connected_count,
        "partialCount": 0,
        "conflictCount": conflict_count,
        "hosts": hosts,
    }


def preview_remove(host: str, home: Optional[Path] = None) -> dict[str, Any]:
    """纯只读预览单个宿主取消 MCP 桥接的精确影响（零磁盘写入、零环境变量值泄露、零收编、零 Skill 触碰）。"""
    target = (host or "").strip().lower()
    if not target or target == "all":
        raise ValueError("preview_remove_requires_single_host")
    all_specs = _host_specs(home)
    matched = [s for s in all_specs if s["id"] == target]
    if not matched:
        raise ValueError("unsupported_host")
    spec = matched[0]
    cfg = cfg_mod.load_config(home=home)
    disabled_agents = set(cfg.get("disabledAgents") or [])
    installed = _is_host_installed(spec, home=home)
    is_disabled = spec["id"] in disabled_agents
    ledger, ledger_corrupted = _load_ledger_checked(home=home)
    mcp_file: Path = spec["mcpFile"]

    will_remove_paths: list[str] = []
    will_preserve_items: list[str] = [
        "用户自定义 MCP",
        "其他宿主配置",
        "路由设置",
        "登录态与会话历史",
    ]
    refused_reasons: list[str] = []

    if not installed:
        return {
            "action": "preview-remove",
            "bridgeMode": "mcp_only",
            "ok": True,
            "id": spec["id"],
            "title": spec["title"],
            "installed": False,
            "disabled": is_disabled,
            "mcpFile": str(mcp_file),
            "mcpAction": "not_installed",
            "willRemovePaths": [],
            "willPreserveItems": will_preserve_items,
            "refusedReasons": ["host_not_installed"],
            "canProceed": False,
            "reloadRequired": False,
            "legacyPreview": None,
        }

    if ledger_corrupted:
        return {
            "action": "preview-remove",
            "bridgeMode": "mcp_only",
            "ok": False,
            "id": spec["id"],
            "title": spec["title"],
            "installed": installed,
            "disabled": is_disabled,
            "mcpFile": str(mcp_file),
            "mcpAction": "keep_corrupted",
            "willRemovePaths": [],
            "willPreserveItems": will_preserve_items,
            "refusedReasons": ["refused_corrupted_ledger"],
            "canProceed": False,
            "reloadRequired": False,
            "legacyPreview": None,
        }

    snap_bytes: Optional[bytes] = None
    if (mcp_file.is_symlink() and not mcp_file.exists()) or (mcp_file.exists() and not mcp_file.is_file()):
        mcp_state = "corrupted"
    elif mcp_file.is_file():
        try:
            snap_bytes = mcp_file.read_bytes()
        except OSError:
            mcp_state = "corrupted"
        else:
            with _pinned_file_snapshot(mcp_file, snap_bytes):
                mcp_state, _ = _inspect_mcp_state(spec, ledger)
    else:
        mcp_state = "absent"

    mcp_shared_with = _shared_active_hosts(spec, all_specs, disabled_agents, {spec["id"]}, home)
    legacy_preview: Optional[dict[str, Any]] = None

    if mcp_state == "absent":
        mcp_action = "absent"
    elif mcp_state == "corrupted":
        mcp_action = "keep_corrupted"
        refused_reasons.append("refused_corrupted_config")
    elif mcp_shared_with:
        mcp_action = "keep_shared"
        refused_reasons.append("refused_shared_config_in_use")
        will_preserve_items.append(f"共享 MCP 配置（{', '.join(mcp_shared_with)}）")
    elif mcp_state == "managed_unmodified":
        mcp_action = "will_remove_managed"
        will_remove_paths.append(str(mcp_file))
    elif mcp_state == "modified_by_user":
        mcp_action = "keep_modified_by_user"
        refused_reasons.append("refused_modified_by_user")
        will_preserve_items.append("用户修改的 agent-synapse MCP 条目")
    else:
        lp = (
            _match_trusted_legacy_snapshot(spec, snap_bytes, home=home, scope="bridge")
            if snap_bytes is not None
            else None
        )
        if lp is not None:
            mcp_action = "needs_legacy_confirm"
            legacy_preview = lp
            will_remove_paths.append(str(mcp_file))
        else:
            mcp_action = "keep_unverified"
            refused_reasons.append("refused_unverified_provenance")
            will_preserve_items.append("来源不明/自定义 agent-synapse MCP 条目")

    mcp_will_act = mcp_action in {"will_remove_managed", "needs_legacy_confirm"}
    can_proceed = bool(mcp_will_act and mcp_state != "corrupted")
    reload_required = bool(can_proceed)
    if not can_proceed and not refused_reasons:
        refused_reasons.append("nothing_to_remove")

    if legacy_preview is not None:
        legacy_preview["impact"] = (
            f"仅从 {spec['title']} 配置文件移除经确认的历史 agent-synapse MCP 条目；"
            "保留注释、其他所有 MCP、路由设置及登录态与会话历史。"
        )

    out_prev: dict[str, Any] = {
        "action": "preview-remove",
        "bridgeMode": "mcp_only",
        "ok": True,
        "id": spec["id"],
        "title": spec["title"],
        "installed": installed,
        "disabled": is_disabled,
        "mcpFile": str(mcp_file),
        "mcpAction": mcp_action,
        "willRemovePaths": will_remove_paths,
        "willPreserveItems": will_preserve_items,
        "refusedReasons": refused_reasons,
        "canProceed": can_proceed,
        "reloadRequired": reload_required,
        "legacyPreview": legacy_preview,
    }
    if reload_required:
        out_prev["reloadNotice"] = f"配置移除后，已打开的 {spec['title']} 会话需重载 MCP 或重启宿主后才停止加载。"
    return out_prev


def preview_legacy_mcp_removal(host: str, home: Optional[Path] = None) -> dict[str, Any]:
    """纯只读生成单个已安装宿主历史可信格式 agent-synapse MCP 的二次确认预览（零写入、零收编、零环境变量值泄露、零 Skill 触碰）。"""
    target = (host or "").strip().lower()
    if not target or target == "all":
        raise ValueError("legacy_preview_requires_single_host")
    all_specs = _host_specs(home)
    matched = [s for s in all_specs if s["id"] == target]
    if not matched:
        raise ValueError("unsupported_host")
    spec = matched[0]
    if not _is_host_installed(spec, home=home):
        return {
            "action": "preview-legacy",
            "bridgeMode": "mcp_only",
            "ok": False,
            "id": spec["id"],
            "title": spec["title"],
            "installed": False,
            "legacyConfirmable": False,
            "reason": "host_not_installed",
        }
    ledger, ledger_corrupted = _load_ledger_checked(home=home)
    if ledger_corrupted:
        return {
            "action": "preview-legacy",
            "bridgeMode": "mcp_only",
            "ok": False,
            "id": spec["id"],
            "title": spec["title"],
            "installed": True,
            "legacyConfirmable": False,
            "reason": "refused_corrupted_ledger",
        }
    mcp_file: Path = spec["mcpFile"]
    if (mcp_file.is_symlink() and not mcp_file.exists()) or (mcp_file.exists() and not mcp_file.is_file()):
        return {
            "action": "preview-legacy",
            "bridgeMode": "mcp_only",
            "ok": False,
            "id": spec["id"],
            "title": spec["title"],
            "installed": True,
            "legacyConfirmable": False,
            "reason": "refused_corrupted_config",
        }
    if not mcp_file.exists():
        return {
            "action": "preview-legacy",
            "bridgeMode": "mcp_only",
            "ok": False,
            "id": spec["id"],
            "title": spec["title"],
            "installed": True,
            "legacyConfirmable": False,
            "reason": "absent",
        }
    try:
        snap_bytes = mcp_file.read_bytes()
    except OSError:
        return {
            "action": "preview-legacy",
            "bridgeMode": "mcp_only",
            "ok": False,
            "id": spec["id"],
            "title": spec["title"],
            "installed": True,
            "legacyConfirmable": False,
            "reason": "refused_corrupted_config",
        }
    with _pinned_file_snapshot(mcp_file, snap_bytes):
        mcp_state, _ = _inspect_mcp_state(spec, ledger)
    cfg = cfg_mod.load_config(home=home)
    disabled_agents = set(cfg.get("disabledAgents") or [])
    shared_with = _shared_active_hosts(spec, all_specs, disabled_agents, {spec["id"]}, home)
    if shared_with:
        return {
            "action": "preview-legacy",
            "bridgeMode": "mcp_only",
            "ok": False,
            "id": spec["id"],
            "title": spec["title"],
            "installed": True,
            "legacyConfirmable": False,
            "reason": "refused_shared_config_in_use",
            "sharedWith": shared_with,
        }
    if mcp_state != "unverified_provenance":
        reason = "already_managed" if mcp_state == "managed_unmodified" else (
            "refused_modified_by_user" if mcp_state == "modified_by_user" else (
                "refused_corrupted_config" if mcp_state == "corrupted" else mcp_state
            )
        )
        return {
            "action": "preview-legacy",
            "bridgeMode": "mcp_only",
            "ok": False,
            "id": spec["id"],
            "title": spec["title"],
            "installed": True,
            "legacyConfirmable": False,
            "reason": reason,
        }
    preview = _match_trusted_legacy_snapshot(spec, snap_bytes, home=home)
    if preview is None:
        return {
            "action": "preview-legacy",
            "bridgeMode": "mcp_only",
            "ok": False,
            "id": spec["id"],
            "title": spec["title"],
            "installed": True,
            "legacyConfirmable": False,
            "reason": "refused_untrusted_legacy_format",
        }
    return {
        "action": "preview-legacy",
        "bridgeMode": "mcp_only",
        "ok": True,
        "id": spec["id"],
        "title": spec["title"],
        "installed": True,
        "legacyConfirmable": True,
        "reason": "legacy_trusted_format_ready_for_confirmation",
        "legacyPreview": preview,
    }


def _install_mcp_locked(
    spec: dict[str, Any],
    command: str,
    ledger: dict[str, Any],
    *,
    force_mcp: bool = False,
) -> tuple[str, Optional[str], Optional[Callable[[], None]]]:
    mcp_file: Path = spec["mcpFile"]
    mtype = spec["mcpType"]
    if (mcp_file.is_symlink() and not mcp_file.exists()) or (mcp_file.exists() and not mcp_file.is_file()):
        return "refused_corrupted_config", None, None
    try:
        snapshot_bytes = mcp_file.read_bytes() if mcp_file.is_file() else None
    except OSError as exc:
        return f"write_failed:{type(exc).__name__}", None, None

    with _pinned_file_snapshot(mcp_file, snapshot_bytes):
        mcp_state, prev_cur_sha = _inspect_mcp_state(spec, ledger)
    if mcp_state == "corrupted":
        return "refused_corrupted_config", None, None
    if mcp_state in {"modified_by_user", "unverified_provenance"} and not force_mcp:
        return ("already_present_custom" if mtype == "codex_toml" else "refused_custom_entry"), None, None

    try:
        before_text = snapshot_bytes.decode("utf-8") if snapshot_bytes is not None else ""
    except UnicodeDecodeError:
        return "refused_corrupted_config", None, None

    if mtype == "codex_toml":
        block = _build_toml_block(command)
        try:
            before_analysis = _analyze_codex_toml_managed(before_text)
        except ValueError:
            return "refused_corrupted_config", None, None
        if before_analysis["managedBlock"] is not None:
            if before_analysis["safeRemovedText"] is None:
                return "already_present_custom", None, None
            cleaned = before_analysis["safeRemovedText"].rstrip()
        else:
            if before_analysis["hasEntry"] and not force_mcp:
                return "already_present_custom", None, None
            cleaned = before_text.rstrip()
        new_text = (cleaned + "\n\n" + block) if cleaned else block
        entry_sha = _canonical_toml_block_sha256(block)
        if snapshot_bytes is not None and new_text == before_text and mcp_state == "managed_unmodified":
            return "unchanged", None, None
        ok_w, reason, bak, undo_fn = _safe_atomic_write_with_backup(
            mcp_file,
            new_text,
            expected_before_bytes=snapshot_bytes,
            validator=_validate_toml_basic,
        )
        if not ok_w:
            return reason, bak, None
    else:
        entry = _mcp_server_entry(spec, command)
        entry_sha = _canonical_json_sha256(entry)
        try:
            new_text = _jsonc_upsert_path(before_text, spec["containerKeys"], "agent-synapse", entry)
        except ValueError:
            return "refused_corrupted_config", None, None
        if snapshot_bytes is not None and new_text == before_text and mcp_state == "managed_unmodified":
            return "unchanged", None, None
        ok_w, reason, bak, undo_fn = _safe_atomic_write_with_backup(
            mcp_file,
            new_text,
            expected_before_bytes=snapshot_bytes,
            validator=lambda s: _parse_jsonc_root(s),
        )
        if not ok_w:
            return reason, bak, None

    managed = ledger.setdefault("managed", {})
    rec = dict(managed.get(spec["id"])) if isinstance(managed.get(spec["id"]), dict) else {}
    if snapshot_bytes is not None:
        rec["backupFileSha256"] = _sha256_bytes(snapshot_bytes)
        if mcp_state == "managed_unmodified" and prev_cur_sha:
            rec["backupEntrySha256"] = prev_cur_sha
        else:
            rec.pop("backupEntrySha256", None)
    rec.update({
        "mcpFile": str(mcp_file.resolve()),
        "mcpType": mtype,
        "entrySha256": entry_sha,
        "postOpFileSha256": _sha256_bytes(new_text.encode("utf-8")),
        "command": command,
        "updatedAt": int(time.time()),
    })
    managed[spec["id"]] = rec
    return "updated", bak, undo_fn


def _remove_mcp_locked(
    spec: dict[str, Any],
    ledger: dict[str, Any],
    *,
    all_specs: list[dict[str, Any]],
    disabled_agents: set[str],
    removing_ids: set[str],
    home: Optional[Path],
    confirm_legacy_token: Optional[str] = None,
    legacy_scope: str = "mcp_only",
) -> tuple[str, Optional[str], list[str], Optional[dict[str, Any]], Optional[Callable[[], None]]]:
    mcp_file: Path = spec["mcpFile"]
    if mcp_file.is_symlink() and not mcp_file.exists():
        return "refused_corrupted_config", None, [], None, None
    if not mcp_file.exists():
        if confirm_legacy_token is not None:
            return "refused_confirmation_mismatch", None, [], None, None
        managed = ledger.get("managed")
        if isinstance(managed, dict) and isinstance(managed.get(spec["id"]), dict):
            managed[spec["id"]].pop("entrySha256", None)
        return "absent", None, [], None, None

    if not mcp_file.is_file():
        return "refused_corrupted_config", None, [], None, None
    try:
        snapshot_bytes = mcp_file.read_bytes()
    except OSError as exc:
        return f"write_failed:{type(exc).__name__}", None, [], None, None

    with _pinned_file_snapshot(mcp_file, snapshot_bytes):
        mcp_state, cur_entry_sha = _inspect_mcp_state(spec, ledger)

    if mcp_state == "absent":
        if confirm_legacy_token is not None:
            return "refused_confirmation_mismatch", None, [], None, None
        return "absent", None, [], None, None
    if mcp_state == "corrupted":
        return "refused_corrupted_config", None, [], None, None

    shared_with = _shared_active_hosts(spec, all_specs, disabled_agents, removing_ids, home)
    if shared_with:
        return "refused_shared_config_in_use", None, shared_with, None, None

    if mcp_state == "modified_by_user":
        return "refused_modified_by_user", None, [], None, None

    verified_removed_sha: Optional[str] = cur_entry_sha
    if mcp_state == "unverified_provenance":
        legacy_preview = _match_trusted_legacy_snapshot(spec, snapshot_bytes, home=home, scope=legacy_scope)
        if confirm_legacy_token is None:
            return "refused_unverified_provenance", None, [], legacy_preview, None
        if legacy_preview is None:
            return "refused_unverified_provenance", None, [], None, None
        if not hmac.compare_digest(confirm_legacy_token, str(legacy_preview["confirmToken"])):
            return "refused_confirmation_mismatch", None, [], legacy_preview, None
        verified_removed_sha = str(legacy_preview["entrySha256"])
    elif confirm_legacy_token is not None:
        return "refused_confirmation_mismatch", None, [], None, None

    before_text = snapshot_bytes.decode("utf-8")
    mtype = spec["mcpType"]

    if mtype == "codex_toml":
        try:
            rem_analysis = _analyze_codex_toml_managed(before_text)
        except ValueError:
            return "refused_corrupted_config", None, [], None, None
        if rem_analysis["managedBlock"] is None:
            return ("refused_unverified_provenance" if rem_analysis["hasEntry"] else "absent"), None, [], None, None
        if not rem_analysis["blockExclusive"] or rem_analysis["safeRemovedText"] is None:
            return "refused_modified_by_user", None, [], None, None
        new_text = rem_analysis["safeRemovedText"]
        ok_w, reason, bak, undo_fn = _safe_atomic_write_with_backup(
            mcp_file,
            new_text,
            expected_before_bytes=snapshot_bytes,
            validator=_validate_toml_basic,
        )
        if not ok_w:
            return reason, bak, [], None, None
    else:
        try:
            new_text, removed = _jsonc_remove_path(before_text, spec["containerKeys"], "agent-synapse")
        except ValueError:
            return "refused_corrupted_config", None, [], None, None
        if not removed:
            return "absent", None, [], None, None
        ok_w, reason, bak, undo_fn = _safe_atomic_write_with_backup(
            mcp_file,
            new_text,
            expected_before_bytes=snapshot_bytes,
            validator=lambda s: _parse_jsonc_root(s),
        )
        if not ok_w:
            return reason, bak, [], None, None

    managed = ledger.setdefault("managed", {})
    rec = dict(managed.get(spec["id"])) if isinstance(managed.get(spec["id"]), dict) else {}
    rec.pop("entrySha256", None)
    rec["mcpFile"] = str(mcp_file.resolve())
    rec["mcpType"] = mtype
    rec["backupFileSha256"] = _sha256_bytes(snapshot_bytes)
    if verified_removed_sha:
        rec["backupEntrySha256"] = verified_removed_sha
    rec["postOpFileSha256"] = _sha256_bytes(new_text.encode("utf-8"))
    rec["removedAt"] = int(time.time())
    managed[spec["id"]] = rec
    return "removed", bak, [], None, undo_fn


def _describe_remove_outcome(
    title: str,
    mcp_res: str,
    shared_with: list[str],
    *,
    legacy_confirmable: bool = False,
) -> str:
    if mcp_res == "removed":
        msg = f"已从 {title} 配置文件移除 agent-synapse MCP（已打开的 {title} 会话需重载 MCP 或重启宿主后生效）"
    elif mcp_res == "absent":
        msg = f"{title} 配置文件中未发现 agent-synapse MCP，无需移除"
    elif mcp_res == "refused_modified_by_user":
        msg = f"已保护保留：{title} 中的 agent-synapse MCP 已被用户修改，未自动删除"
    elif mcp_res == "refused_unverified_provenance":
        if legacy_confirmable:
            msg = f"待二次确认：{title} 中的 agent-synapse 符合历史可信旧格式但无新版账本，需用户在预览核对后显式二次确认方可移除"
        else:
            msg = f"已保护保留：{title} 中的 agent-synapse MCP 无 Synapse 安装归属记录（可能为手写或自定义配置），未自动删除"
    elif mcp_res == "refused_confirmation_mismatch":
        msg = f"操作已中止：{title} 的二次确认令牌与当前配置文件内容不匹配或已过期，未触碰原文件"
    elif mcp_res == "refused_shared_config_in_use":
        others = ", ".join(shared_with)
        msg = f"已保护保留：{title} 的 MCP 配置文件正与仍启用的宿主（{others}）共享，未自动删除"
    elif mcp_res == "refused_corrupted_config":
        msg = f"操作已中止：{title} 的配置文件存在语法损坏，未触碰原文件"
    elif mcp_res == "refused_corrupted_ledger":
        msg = "操作已中止：Synapse 归属账本 integrations.json 已损坏，未覆盖账本且未改动任何宿主配置"
    elif mcp_res == "refused_concurrent_modification":
        msg = f"操作已中止：{title} 的配置文件在写入前发生并发变更，已完整保留最新内容"
    elif mcp_res.startswith("write_failed") or mcp_res.startswith("rolled_back_"):
        msg = f"写入失败：{title} 配置文件无法完成事务提交（{mcp_res}），原配置已完整回滚保护"
    else:
        msg = f"{title}: {mcp_res}"
    return msg + "。"


def apply(
    host: str = "all",
    mcp_only: bool = False,
    force_skill: bool = False,
    force_mcp: bool = False,
    reenable: bool = False,
    force_uninstalled: bool = False,
    home: Optional[Path] = None,
    command: Optional[str] = None,
) -> dict[str, Any]:
    _require_strict_bool_arg(mcp_only, "mcp_only")
    _require_strict_bool_arg(force_skill, "force_skill")
    _require_strict_bool_arg(force_mcp, "force_mcp")
    _require_strict_bool_arg(reenable, "reenable")
    _require_strict_bool_arg(force_uninstalled, "force_uninstalled")
    if force_skill:
        raise ValueError("deprecated_skill_option_unsupported")
    if type(host) is not str or not host.strip():
        raise ValueError("invalid_host")
    target = host.strip().lower()
    cmd = command or _synapse_command()
    results: list[dict[str, Any]] = []
    any_error = False
    ledger_err: Optional[str] = None

    with _integrate_lock(home=home):
        ledger, ledger_corrupted = _load_ledger_checked(home=home)
        all_specs = _host_specs(home)
        installed_specs = _installed_host_specs(home=home, all_specs=all_specs)
        installed_ids = {s["id"] for s in installed_specs}
        if target != "all" and not any(s["id"] == target for s in all_specs):
            raise ValueError("unsupported_host")
        selected_specs = (
            installed_specs
            if target == "all"
            else [s for s in all_specs if s["id"] == target]
        )
        if ledger_corrupted:
            for spec in selected_specs:
                results.append({
                    "id": spec["id"],
                    "title": spec["title"],
                    "ok": False,
                    "mcp": "refused_corrupted_ledger",
                    "reloadRequired": False,
                })
            return {
                "action": "apply",
                "bridgeMode": "mcp_only",
                "mcpOnly": True,
                "ok": False,
                "ledgerError": "corrupted_integration_ledger",
                "results": results,
                "status": status(home=home),
            }

        initial_ledger = copy.deepcopy(ledger)
        undo_stack: list[Callable[[], None]] = []
        prev_cfg_bytes = cfg_mod.config_path(home=home).read_bytes() if cfg_mod.config_path(home=home).is_file() else None
        cfg_mutated = False
        cfg = cfg_mod.load_config(home=home)
        disabled_agents = set(cfg.get("disabledAgents") or [])

        for spec in selected_specs:
            if spec["id"] not in installed_ids and not (force_uninstalled and target == spec["id"]):
                any_error = True
                results.append({
                    "id": spec["id"],
                    "title": spec["title"],
                    "ok": False,
                    "skipped": "host_not_installed",
                    "mcp": "skipped_not_installed",
                    "reloadRequired": False,
                    "message": f"{spec['title']} 未检测到本机安装（应用或 CLI），未触碰或创建配置文件。",
                })
                continue
            if spec["id"] in disabled_agents:
                if reenable and target == spec["id"]:
                    cfg = cfg_mod.set_agent_disabled(spec["id"], False, home=home)
                    cfg_mutated = True
                    disabled_agents = set(cfg.get("disabledAgents") or [])
                else:
                    skip_code = "agent_disabled" if target == "all" else "agent_disabled_requires_reenable"
                    if target != "all":
                        any_error = True
                    results.append({
                        "id": spec["id"],
                        "title": spec["title"],
                        "ok": (target == "all"),
                        "skipped": skip_code,
                        "mcp": "skipped_disabled",
                        "reloadRequired": False,
                        "message": f"{spec['title']} 当前处于已禁用状态，未自动写入 MCP（恢复接入请先启用该 Agent 或显式确认恢复接入）。",
                    })
                    continue

            mcp_res, bak_path, undo_mcp = _install_mcp_locked(spec, cmd, ledger, force_mcp=force_mcp)
            if undo_mcp is not None:
                undo_stack.append(undo_mcp)
            is_hard_err = (
                mcp_res.startswith("refused_corrupted")
                or mcp_res.startswith("write_failed")
                or mcp_res == "refused_concurrent_modification"
            )
            if is_hard_err:
                any_error = True

            reload_req = mcp_res == "updated"
            item: dict[str, Any] = {
                "id": spec["id"],
                "title": spec["title"],
                "ok": not is_hard_err,
                "mcp": mcp_res,
                "reloadRequired": reload_req,
            }
            if reload_req:
                item["reloadNotice"] = f"已写入 {spec['title']} 的 MCP 配置；已打开的 {spec['title']} 会话需重载 MCP 或重启宿主后生效。"
            if bak_path:
                item["backupFile"] = bak_path
            results.append(item)

        if ledger != initial_ledger:
            ledger_err = _save_ledger(ledger, home=home)
            if ledger_err:
                any_error = True
                for undo in reversed(undo_stack):
                    undo()
                if cfg_mutated:
                    cpath = cfg_mod.config_path(home=home)
                    try:
                        if prev_cfg_bytes is None:
                            cpath.unlink(missing_ok=True)
                        else:
                            cpath.write_bytes(prev_cfg_bytes)
                    except OSError:
                        pass
                for it in results:
                    if it.get("mcp") == "updated":
                        it["mcp"] = f"rolled_back_{ledger_err}"
                        it["ok"] = False
                        it["reloadRequired"] = False
                        it.pop("reloadNotice", None)
                        it.pop("backupFile", None)

    out_apply: dict[str, Any] = {
        "action": "apply",
        "bridgeMode": "mcp_only",
        "mcpOnly": True,
        "ok": not any_error,
        "results": results,
        "status": status(home=home),
    }
    if ledger_err:
        out_apply["ledgerError"] = ledger_err
    return out_apply


def remove(
    host: str = "all",
    home: Optional[Path] = None,
    *,
    mcp_only: bool = False,
    confirm_legacy_token: Optional[str] = None,
) -> dict[str, Any]:
    _require_strict_bool_arg(mcp_only, "mcp_only")
    if type(host) is not str or not host.strip():
        raise ValueError("invalid_host")
    target = host.strip().lower()
    if confirm_legacy_token is not None:
        if type(confirm_legacy_token) is not str:
            raise ValueError("invalid_legacy_confirm_token")
        confirm_legacy_token = confirm_legacy_token.strip()
        is_mcp_only_tok = bool(LEGACY_CONFIRM_TOKEN_RE.fullmatch(confirm_legacy_token))
        is_bridge_tok = bool(LEGACY_BRIDGE_CONFIRM_TOKEN_RE.fullmatch(confirm_legacy_token))
        if not (is_mcp_only_tok or is_bridge_tok):
            raise ValueError("invalid_legacy_confirm_token")
        if is_mcp_only_tok:
            if target == "all" or not mcp_only:
                raise ValueError("legacy_confirm_requires_single_host_mcp_only")
        else:
            if target == "all":
                raise ValueError("legacy_confirm_requires_single_host")
            if mcp_only:
                raise ValueError("invalid_legacy_confirm_token")

    results: list[dict[str, Any]] = []
    any_error = False
    ledger_err: Optional[str] = None

    with _integrate_lock(home=home):
        all_specs = _host_specs(home)
        installed_specs = _installed_host_specs(home=home, all_specs=all_specs)
        installed_ids = {s["id"] for s in installed_specs}
        if target != "all" and not any(s["id"] == target for s in all_specs):
            raise ValueError("unsupported_host")
        selected_specs = (
            installed_specs
            if target == "all"
            else [s for s in all_specs if s["id"] == target]
        )
        ledger, ledger_corrupted = _load_ledger_checked(home=home)
        if ledger_corrupted:
            for spec in selected_specs:
                results.append({
                    "id": spec["id"],
                    "title": spec["title"],
                    "ok": False,
                    "mcp": "refused_corrupted_ledger",
                    "configRemoved": False,
                    "reloadRequired": False,
                    "message": _describe_remove_outcome(spec["title"], "refused_corrupted_ledger", []),
                })
            return {
                "action": "remove",
                "bridgeMode": "mcp_only",
                "mcpOnly": True,
                "ok": False,
                "ledgerError": "corrupted_integration_ledger",
                "results": results,
                "status": status(home=home),
            }

        initial_ledger = copy.deepcopy(ledger)
        undo_stack: list[Callable[[], None]] = []
        cfg = cfg_mod.load_config(home=home)
        disabled_agents = set(cfg.get("disabledAgents") or [])
        removing_ids = {s["id"] for s in selected_specs if s["id"] in installed_ids}
        legacy_scope = "mcp_only" if mcp_only else "bridge"

        for spec in selected_specs:
            if spec["id"] not in installed_ids:
                any_error = True
                results.append({
                    "id": spec["id"],
                    "title": spec["title"],
                    "ok": False,
                    "skipped": "host_not_installed",
                    "mcp": "skipped_not_installed",
                    "configRemoved": False,
                    "reloadRequired": False,
                    "legacyConfirmable": False,
                    "message": f"{spec['title']} 未检测到本机安装，未触碰任何残留或外部配置。",
                })
                continue
            mcp_res, bak_path, shared_with, legacy_preview, undo_mcp = _remove_mcp_locked(
                spec,
                ledger,
                all_specs=all_specs,
                disabled_agents=disabled_agents,
                removing_ids=removing_ids,
                home=home,
                confirm_legacy_token=confirm_legacy_token,
                legacy_scope=legacy_scope,
            )
            if undo_mcp is not None:
                undo_stack.append(undo_mcp)

            is_hard_err = (
                mcp_res in {"refused_corrupted_config", "refused_concurrent_modification", "refused_confirmation_mismatch"}
                or mcp_res.startswith("write_failed")
            )
            if is_hard_err:
                any_error = True

            legacy_confirmable = legacy_preview is not None and mcp_res == "refused_unverified_provenance"
            reload_req = mcp_res == "removed"
            item: dict[str, Any] = {
                "id": spec["id"],
                "title": spec["title"],
                "ok": not is_hard_err,
                "mcp": mcp_res,
                "configRemoved": reload_req,
                "reloadRequired": reload_req,
                "legacyConfirmable": legacy_confirmable,
                "message": _describe_remove_outcome(
                    spec["title"],
                    mcp_res,
                    shared_with,
                    legacy_confirmable=legacy_confirmable,
                ),
            }
            if reload_req:
                item["reloadNotice"] = f"已从 {spec['title']} 配置文件移除 agent-synapse MCP；已打开的 {spec['title']} 会话需重载 MCP 或重启宿主后生效。"
            if legacy_preview is not None:
                item["legacyPreview"] = legacy_preview
            if shared_with:
                item["sharedWith"] = shared_with
            if bak_path:
                item["backupFile"] = bak_path
            results.append(item)

        if ledger != initial_ledger:
            ledger_err = _save_ledger(ledger, home=home)
            if ledger_err:
                any_error = True
                for undo in reversed(undo_stack):
                    undo()
                for it in results:
                    if it.get("mcp") == "removed":
                        it["mcp"] = f"rolled_back_{ledger_err}"
                        it["ok"] = False
                        it["configRemoved"] = False
                        it["reloadRequired"] = False
                        it.pop("reloadNotice", None)
                        it.pop("backupFile", None)

    out_remove: dict[str, Any] = {
        "action": "remove",
        "bridgeMode": "mcp_only",
        "mcpOnly": True,
        "ok": not any_error,
        "results": results,
        "status": status(home=home),
    }
    if ledger_err:
        out_remove["ledgerError"] = ledger_err
    return out_remove


def _extract_entry_from_valid_text(spec: dict[str, Any], text: str) -> tuple[bool, Any, Optional[str]]:
    """从已通过语法校验的文本中提取 agent-synapse 条目：(present, entry_or_toml_block, canonical_sha256)。"""
    if spec["mcpType"] == "codex_toml":
        analysis = _analyze_codex_toml_managed(text)
        blk = analysis["managedBlock"]
        if blk is None:
            if analysis["hasEntry"]:
                return True, None, None
            return False, None, None
        if not analysis["blockExclusive"] or analysis["safeRemovedText"] is None:
            return True, None, None
        return True, blk, analysis["blockSha256"]

    root = _parse_jsonc_root(text)
    cur_obj: Any = root.value
    for ck in spec["containerKeys"]:
        if not isinstance(cur_obj, dict) or ck not in cur_obj:
            return False, None, None
        cur_obj = cur_obj[ck]
    if not isinstance(cur_obj, dict) or "agent-synapse" not in cur_obj:
        return False, None, None
    val = cur_obj["agent-synapse"]
    if not isinstance(val, dict):
        return True, val, None
    return True, val, _canonical_json_sha256(val)


def restore_backup(host: str, home: Optional[Path] = None) -> dict[str, Any]:
    if type(host) is not str or not host.strip():
        raise ValueError("restore_requires_single_host")
    target = host.strip().lower()
    if target == "all":
        raise ValueError("restore_requires_single_host")
    with _integrate_lock(home=home):
        specs = [s for s in _host_specs(home) if s["id"] == target]
        if not specs:
            raise ValueError("unsupported_host")
        spec = specs[0]
        ledger, ledger_corrupted = _load_ledger_checked(home=home)
        if ledger_corrupted:
            raise ValueError("corrupted_integration_ledger")

        mcp_file: Path = spec["mcpFile"]
        bak_path = mcp_file.with_name(mcp_file.name + ".synapse-bak")
        if not bak_path.is_file():
            raise ValueError("backup_not_found")
        try:
            bak_bytes = bak_path.read_bytes()
            bak_text = bak_bytes.decode("utf-8")
        except Exception as exc:
            raise ValueError("corrupted_backup") from exc

        is_toml = (spec["mcpType"] == "codex_toml")
        validator: Callable[[str], None] = (
            _validate_toml_basic if is_toml else (lambda s: _parse_jsonc_root(s))
        )
        try:
            validator(bak_text)
        except ValueError as exc:
            raise ValueError("corrupted_backup") from exc

        bak_present, bak_payload, bak_entry_sha = _extract_entry_from_valid_text(spec, bak_text)
        managed = ledger.setdefault("managed", {})
        rec = dict(managed.get(spec["id"])) if isinstance(managed.get(spec["id"]), dict) else {}
        known_managed_shas = {
            s for s in (rec.get("backupEntrySha256"), rec.get("entrySha256"))
            if isinstance(s, str) and len(s) == 64
        }
        bak_is_managed = bool(bak_present and bak_entry_sha is not None and bak_entry_sha in known_managed_shas)

        cur_exists = mcp_file.exists()
        if cur_exists and not mcp_file.is_file():
            raise ValueError("corrupted_current_target_not_file")
        cur_bytes: Optional[bytes] = mcp_file.read_bytes() if cur_exists else None
        cur_valid = False
        cur_text = ""
        if cur_bytes is not None:
            try:
                cur_text = cur_bytes.decode("utf-8")
                if is_toml or cur_text.strip():
                    validator(cur_text)
                    cur_valid = True
            except Exception:
                cur_valid = False

        restore_mode = "full_backup_restore"
        if not cur_valid:
            # 损坏或缺失配置文件恢复路径：直接恢复已校验完好的 .synapse-bak
            target_text = bak_text
        else:
            assert cur_bytes is not None
            cur_file_sha = _sha256_bytes(cur_bytes)
            unchanged_since_last_op = (
                cur_bytes == bak_bytes
                or (isinstance(rec.get("postOpFileSha256"), str) and cur_file_sha == rec.get("postOpFileSha256"))
            )
            if unchanged_since_last_op:
                target_text = bak_text
            else:
                # 备份之后用户新增或修改了其他设置：严禁整文件覆盖丢数据，仅对托管 agent-synapse 做无冲突定向合并
                restore_mode = "scoped_merge_preserving_newer_settings"
                cur_present, _, cur_entry_sha = _extract_entry_from_valid_text(spec, cur_text)
                if bak_present:
                    if not bak_is_managed or bak_payload is None:
                        raise ValueError("restore_conflict_unverified_backup_entry")
                    if cur_present and cur_entry_sha != bak_entry_sha:
                        raise ValueError("restore_conflict_post_backup_changes")
                    if cur_present and cur_entry_sha == bak_entry_sha:
                        target_text = cur_text
                    elif is_toml:
                        cleaned = cur_text.rstrip()
                        blk_str = str(bak_payload).strip() + "\n"
                        target_text = (cleaned + "\n\n" + blk_str) if cleaned else blk_str
                    else:
                        target_text = _jsonc_upsert_path(cur_text, spec["containerKeys"], "agent-synapse", bak_payload)
                else:
                    if not cur_present:
                        target_text = cur_text
                    else:
                        if cur_entry_sha is None or cur_entry_sha not in known_managed_shas:
                            raise ValueError("restore_conflict_post_backup_changes")
                        if is_toml:
                            cur_analysis = _analyze_codex_toml_managed(cur_text)
                            if not cur_analysis["blockExclusive"] or cur_analysis["safeRemovedText"] is None:
                                raise ValueError("restore_conflict_post_backup_changes")
                            target_text = cur_analysis["safeRemovedText"]
                        else:
                            target_text, _ = _jsonc_remove_path(cur_text, spec["containerKeys"], "agent-synapse")

        ok_w, reason, _, undo_fn = _safe_atomic_write_with_backup(
            mcp_file,
            target_text,
            expected_before_bytes=cur_bytes,
            validator=validator,
            update_backup=False,
        )
        if not ok_w:
            raise ValueError(reason)

        initial_ledger = copy.deepcopy(ledger)
        if bak_present and bak_is_managed and bak_entry_sha:
            rec["mcpFile"] = str(mcp_file.resolve())
            rec["mcpType"] = spec["mcpType"]
            rec["entrySha256"] = bak_entry_sha
            rec["postOpFileSha256"] = _sha256_bytes(target_text.encode("utf-8"))
            rec["restoredAt"] = int(time.time())
            managed[spec["id"]] = rec
        elif not bak_present and spec["id"] in managed and isinstance(managed.get(spec["id"]), dict):
            rec.pop("entrySha256", None)
            rec["postOpFileSha256"] = _sha256_bytes(target_text.encode("utf-8"))
            rec["restoredAt"] = int(time.time())
            managed[spec["id"]] = rec

        if ledger != initial_ledger:
            ledger_err = _save_ledger(ledger, home=home)
            if ledger_err:
                if undo_fn is not None:
                    undo_fn()
                raise ValueError(ledger_err)

        return {
            "action": "restore",
            "ok": True,
            "id": spec["id"],
            "title": spec["title"],
            "restoreMode": restore_mode,
            "restoredFrom": str(bak_path),
            "mcpFile": str(mcp_file),
            "reloadRequired": True,
            "status": status(home=home, host=target),
        }
