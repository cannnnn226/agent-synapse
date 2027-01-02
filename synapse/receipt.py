"""原会话权威实收确认：严格区分发送动作、已排队、仅通知、提交未确认与原会话实收。

核心原则：
1. 发送前抓取目标原会话的权威基线水位（step / sequence / line），避免历史同文消息误判为本次实收。
2. 物理文件级唯一归属：基于 os.stat(realpath) 的 dev:ino 规范键（兼容 macOS 大小写不敏感文件系统与多索引别名），
   通过 SYNAPSE_HOME 文件锁维护 receipt_claims.json（已认领锚点）与 receipt_inflight.json（未收敛在途投递，不设 300s 静默过期）。
   一条原会话事件最多归属一次；多个同文在途投递共享同一未认领锚点时保持未确认（ambiguous_concurrent_or_serial_receipt）。
3. 晚到重复检测（late_duplicate）：首次确认后若再出现未被其他独立发送认领的同文第二条事件，只读复核可检出并降级为未确认，
   同时与“后续独立新请求已各自认领锚点”的场景清晰区分。
4. 来源一致性：ZCode 要求 dispatch.state == "drained" 且 intent.text == part 正文；
   Claude 拦截显式不同 sessionId；Codex 核对 rollout 内 session_meta.id 归属。
"""
from __future__ import annotations

import ctypes
import fcntl
import hashlib
import json
import os
import re
import stat
import struct
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Optional

from . import config as cfg_mod
from .protocol import digest

# 未收敛在途记录保留 7 天（避免 300s 过期导致串行迟到事件误签给后续同文请求）
INFLIGHT_RETENTION_SECONDS = 7 * 86400.0
_LEGACY_INFLIGHT_TOKEN = "__legacy__"
_RECEIPT_THREAD_LOCKS_GUARD = threading.Lock()
_RECEIPT_THREAD_LOCKS: dict[str, threading.Lock] = {}


def normalize_message_body(text: str) -> str:
    # 只有宿主协议的包装可由适配器移除，正文中的空格、制表符和换行均属于消息。
    return text or ""


# 新格式必须同时出示本次提交证明，单独的扫描结果只能证明目标侧有候选。
CODEX_PROOF_REQUIRED_MODES = frozenset({"composer_prosemirror_list", "composer_prosemirror_in_turn"})


def codex_proof_binding(
    directory: Path, record: dict[str, Any], saved: Optional[dict[str, Any]] = None,
) -> tuple[Optional[str], Optional[str]]:
    """当前写入尝试优先。已落盘的任务和单向回执互相矛盾时，禁止从两份记录拼接证明。"""
    if record.get("task", directory.name) != directory.name:
        return None, None
    if saved and saved.get("receiptId", directory.name) != directory.name:
        return None, None
    inf = record.get("inFlightAttempt")
    if isinstance(inf, dict):
        wake = bool(record.get("lastWakeMessage"))
        for key, role_key in (("targetAgent", "callerAgent" if wake else "targetAgent"),
                              ("targetSession", "callerSession" if wake else "targetSession"),
                              ("expectedSha256", "expectedSha256"), ("receiptBaseline", "receiptBaseline")):
            if inf.get(key) and record.get(role_key) and inf[key] != record[role_key]:
                return None, None
        path, attempt = inf.get("submitProofFile"), inf.get("attemptId")
    else:
        saved = saved or {}
        for field in ("lastInFlightAttemptId", "submitProofFile", "expectedSha256", "receiptBaseline"):
            if saved.get(field) and record.get(field) and saved[field] != record[field]:
                return None, None
        if any(saved.get(k) and record.get(t) and saved[k] != record[t]
               for k, t in (("agent", "targetAgent"), ("session", "targetSession"))):
            return None, None
        path = saved.get("submitProofFile") or record.get("submitProofFile")
        attempt = saved.get("lastInFlightAttemptId") or record.get("lastInFlightAttemptId")
    if not isinstance(path, str) or not isinstance(attempt, str) or Path(path).parent != directory:
        return None, None
    return path, attempt


def codex_classic_unescape(text: str) -> str:
    cand = text[:-1] if text.endswith("\n") else text
    return re.sub(r"\\([*_`\[\]~])", r"\1", cand)


def codex_composer_unescape(text: str) -> str:
    """只还原桌面 composer 的已知行首列表语法，保留行内字面量和原始空白。"""
    cand = codex_classic_unescape(text)
    if not text.endswith("\n") or re.search(r"^(?:[0-9]{1,9}\. |   - )", cand, re.MULTILINE):
        # 同一正文里只有部分列表标号已转义时，无法证明来自同一套序列化规则。
        return cand
    # 现场仅证实三空格列表首空格编码为实体，禁止通用 HTML 解码或移除任意反斜杠。
    cand = re.sub(r"^&#x20;  \\-(?= )", "   -", cand, flags=re.MULTILINE)
    return re.sub(r"^([0-9]{1,9})\\\.(?= )", r"\1.", cand, flags=re.MULTILINE)


def verified_codex_submit_proof(
    adapters_mod: Any,
    submit_proof_file: Optional[str],
    attempt_id: Optional[str],
    expected_sha: str,
    *,
    record_dir: Optional[Path] = None,
) -> Optional[dict[str, Any]]:
    """拒绝无尝试 ID、其他任务、其他应用或仅规范化摘要相同的证明。"""
    if not isinstance(attempt_id, str) or not re.fullmatch(r"att-[A-Za-z0-9_-]+", attempt_id):
        return None
    if not isinstance(submit_proof_file, str) or not submit_proof_file or not expected_sha:
        return None
    path = Path(submit_proof_file)
    if path.name != f"submit-proof-{attempt_id}.json" or (record_dir is not None and path.parent != record_dir):
        return None
    try:
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o600:
            return None
    except (OSError, ValueError):
        return None
    ok, proof = adapters_mod.read_verified_native_submit_proof(
        str(path), expected_attempt_id=attempt_id, expected_sha256=expected_sha, expected_app="ChatGPT",
    )
    if (not ok or not proof or proof.get("attemptId") != attempt_id
            or proof.get("expectedSha256") != expected_sha or proof.get("app") != "ChatGPT"):
        return None
    return proof


def _codex_in_turn_pair(
    rows: list[tuple[int, dict[str, Any]]], index: int, session: str, turn: str, raw: str,
) -> bool:
    """同轮插话缺少独立 task_started，必须由相邻 UserMessage 对应相同线程、轮次和完整原文。"""
    if index + 1 >= len(rows) or not turn:
        return False
    line, obj = rows[index]
    meta = obj["payload"].get("internal_chat_message_metadata_passthrough")
    if not isinstance(meta, dict) or meta.get("turn_id") != turn:
        return False
    if any(p.get("turn_trigger", "composer") != "composer" for p in (meta, obj["payload"])):
        return False
    if (meta.get("content_item_kinds") != ["user.text"]
            or meta.get("content_item_metadata") != [{"provenance": {"type": "user"}}]):
        return False
    n, following = rows[index + 1]
    event = following.get("payload")
    if n != line + 1 or following.get("type") != "event_msg" or not isinstance(event, dict):
        return False
    item = event.get("item")
    return (
        event.get("type") == "item_completed" and event.get("turn_id") == turn
        and event.get("thread_id") == session and isinstance(item, dict)
        and item.get("type") == "UserMessage"
        and all(isinstance(item.get(k), str) and item[k].strip() for k in ("id", "client_id"))
        and item.get("content") == [{"type": "text", "text": raw, "text_elements": []}]
    )


def codex_message_matches(
    rows: list[tuple[int, dict[str, Any]]], session: str, after: int, expected_sha: str,
    *, composer_channel: bool,
) -> dict[int, str]:
    """扫描只返回候选行。基线以前也要消费首条用户消息，防止把旧触发器借给新消息。"""
    modes: dict[int, str] = {}
    desktop = first = False
    composer_turn = ""
    for index, (line, obj) in enumerate(rows):
        payload = obj.get("payload")
        if not isinstance(payload, dict):
            continue
        kind = obj.get("type")
        if kind == "session_meta":
            if any(payload.get(k) and payload[k] != session for k in ("id", "session_id")):
                raise ValueError("codex_session_meta_mismatch")
            desktop = (
                payload.get("id") == session and payload.get("originator") == "Codex Desktop"
                and payload.get("thread_source") == "user"
            )
            composer_turn, first = "", False
        elif kind == "event_msg":
            if payload.get("type") == "task_started":
                attr = payload.get("turn_attribution")
                first = isinstance(attr, dict) and attr.get("turn_trigger") == "composer"
                turn = payload.get("turn_id")
                composer_turn = ""
                if (first and desktop and isinstance(turn, str) and turn and attr.get("turn_id") == turn
                        and payload.get("root_turn_id", turn) == turn
                        and attr.get("root_turn_id") == turn and not attr.get("parent_turn_id")
                        and not attr.get("initiating_agent_path")):
                    composer_turn = turn
            elif payload.get("type") in ("task_complete", "turn_aborted"):
                composer_turn, first = "", False
        elif kind == "response_item" and payload.get("type") == "message" and payload.get("role") == "user":
            is_first, first = first, False
            if line <= after:
                continue
            content = payload.get("content")
            if not isinstance(content, list) or not content or not all(
                isinstance(c, dict) and c.get("type") == "input_text" and isinstance(c.get("text"), str)
                for c in content
            ):
                continue
            raw = "\n".join(c["text"] for c in content)
            if not raw:
                continue
            if digest(raw) == expected_sha:
                modes[line] = "exact_sha256"
                continue
            if not composer_channel or len(content) != 1:
                continue
            if not is_first and not _codex_in_turn_pair(rows, index, session, composer_turn, raw):
                continue
            if digest(codex_composer_unescape(raw)) == expected_sha:
                if not is_first:
                    modes[line] = "composer_prosemirror_in_turn"
                elif digest(codex_classic_unescape(raw)) == expected_sha:
                    modes[line] = "composer_prosemirror_normalized"
                else:
                    modes[line] = "composer_prosemirror_list"
    return modes


def _default_receipt_timeout() -> float:
    raw = os.environ.get("SYNAPSE_RECEIPT_TIMEOUT")
    if raw is not None:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return 0.6


def _ledger_dir() -> Path:
    root = cfg_mod.home_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def _thread_lock_for(path: Path) -> threading.Lock:
    key = os.path.realpath(str(path))
    with _RECEIPT_THREAD_LOCKS_GUARD:
        lock = _RECEIPT_THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _RECEIPT_THREAD_LOCKS[key] = lock
        return lock


@contextmanager
def _receipt_lock():
    lpath = _ledger_dir() / ".receipt.lock"
    tlock = _thread_lock_for(lpath)
    with tlock:
        fd = os.open(lpath, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _read_json_file(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    # 已有账本读失败不能当成首次投递，否则会抹掉旧归属再签一次。
    if not isinstance(data, dict):
        raise ValueError("invalid_receipt_ledger")
    return data


def _write_json_file(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}")
    raw = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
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


_FINGERPRINT_WINDOW_BYTES = 4096
_DARWIN_ATTR_BIT_MAP_COUNT = 5
_DARWIN_ATTR_CMN_CRTIME = 0x00000200
_DARWIN_ATTR_VOL_UUID = 0x00040000
_DARWIN_ATTR_VOL_INFO = 0x80000000
_DARWIN_LIBC: Optional[Any] = None
_DARWIN_LIBC_INITIALIZED = False


class _DarwinAttrList(ctypes.Structure):
    _fields_ = [
        ("bitmapcount", ctypes.c_uint16),
        ("reserved", ctypes.c_uint16),
        ("commonattr", ctypes.c_uint32),
        ("volattr", ctypes.c_uint32),
        ("dirattr", ctypes.c_uint32),
        ("fileattr", ctypes.c_uint32),
        ("forkattr", ctypes.c_uint32),
    ]


def _get_darwin_libc() -> Optional[Any]:
    global _DARWIN_LIBC, _DARWIN_LIBC_INITIALIZED
    if _DARWIN_LIBC_INITIALIZED:
        return _DARWIN_LIBC
    _DARWIN_LIBC_INITIALIZED = True
    if sys.platform != "darwin":
        return None
    try:
        _DARWIN_LIBC = ctypes.CDLL("/usr/lib/libc.dylib")
    except OSError:
        _DARWIN_LIBC = None
    return _DARWIN_LIBC


def _probe_fd_metadata(fd: int, st: os.stat_result) -> dict[str, Any]:
    """在同一已打开 fd 上读取卷持久化 UUID 与纳秒创建时间，避免路径竞争与重启后 st_dev 漂移。"""
    vol_uuid: Optional[str] = None
    birthtime_ns: Optional[int] = None
    libc = _get_darwin_libc()
    if libc is not None:
        try:
            al_vol = _DarwinAttrList(
                _DARWIN_ATTR_BIT_MAP_COUNT, 0, 0, _DARWIN_ATTR_VOL_INFO | _DARWIN_ATTR_VOL_UUID, 0, 0, 0,
            )
            buf_vol = ctypes.create_string_buffer(64)
            if libc.fgetattrlist(fd, ctypes.byref(al_vol), buf_vol, len(buf_vol), 0) == 0:
                length = struct.unpack("<I", buf_vol.raw[:4])[0]
                if length >= 20:
                    raw_uuid = buf_vol.raw[4:20]
                    if raw_uuid != b"\x00" * 16:
                        vol_uuid = str(uuid.UUID(bytes=raw_uuid))
        except Exception:
            vol_uuid = None
        try:
            al_cr = _DarwinAttrList(_DARWIN_ATTR_BIT_MAP_COUNT, 0, _DARWIN_ATTR_CMN_CRTIME, 0, 0, 0, 0)
            buf_cr = ctypes.create_string_buffer(64)
            if libc.fgetattrlist(fd, ctypes.byref(al_cr), buf_cr, len(buf_cr), 0) == 0:
                length = struct.unpack("<I", buf_cr.raw[:4])[0]
                if length >= 20:
                    sec, nsec = struct.unpack("<qq", buf_cr.raw[4:20])
                    if sec > 0 or nsec > 0:
                        birthtime_ns = sec * 1_000_000_000 + nsec
        except Exception:
            birthtime_ns = None
    if birthtime_ns is None:
        raw_bt_ns = getattr(st, "st_birthtime_ns", None)
        if isinstance(raw_bt_ns, int) and raw_bt_ns > 0:
            birthtime_ns = raw_bt_ns
        else:
            raw_bt = getattr(st, "st_birthtime", None)
            if isinstance(raw_bt, (int, float)) and raw_bt > 0:
                birthtime_ns = int(round(raw_bt * 1_000_000_000))
    return {
        "volUuid": vol_uuid,
        "dev": int(st.st_dev),
        "ino": int(st.st_ino),
        "size": int(st.st_size),
        "birthtimeNs": birthtime_ns,
    }


def _pread_exact(fd: int, length: int, offset: int) -> Optional[bytes]:
    if length <= 0:
        return b""
    chunks: list[bytes] = []
    remaining = length
    cur_off = offset
    while remaining > 0:
        chunk = os.pread(fd, remaining, cur_off)
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
        cur_off += len(chunk)
    return b"".join(chunks)


def _probe_file_store(path: str, *, include_hashes: bool = False) -> Optional[dict[str, Any]]:
    """原子打开目标规范文件并提取物理存储身份与可选内容连续性指纹。"""
    real = os.path.realpath(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(real, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        meta = _probe_fd_metadata(fd, st)
        meta["realPath"] = real
        if include_hashes:
            size = int(meta["size"])
            prefix_len = min(size, _FINGERPRINT_WINDOW_BYTES)
            prefix_bytes = _pread_exact(fd, prefix_len, 0) if prefix_len > 0 else b""
            if prefix_bytes is None:
                return None
            meta["prefixLen"] = prefix_len
            meta["prefixSha256"] = hashlib.sha256(prefix_bytes).hexdigest() if prefix_len > 0 else ""
            if size > _FINGERPRINT_WINDOW_BYTES:
                tail_len = min(size, _FINGERPRINT_WINDOW_BYTES)
                tail_offset = size - tail_len
                tail_bytes = _pread_exact(fd, tail_len, tail_offset)
                if tail_bytes is None:
                    return None
                meta["tailOffset"] = tail_offset
                meta["tailLen"] = tail_len
                meta["tailSha256"] = hashlib.sha256(tail_bytes).hexdigest()
            else:
                meta["tailOffset"] = 0
                meta["tailLen"] = 0
                meta["tailSha256"] = ""
        return meta
    except OSError:
        return None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _format_file_store_id(agent: str, probe: dict[str, Any]) -> str:
    vol_uuid = probe.get("volUuid")
    if isinstance(vol_uuid, str) and vol_uuid:
        return f"{agent}:vol:{vol_uuid}:{probe['ino']}"
    return f"{agent}:ino:{probe['dev']}:{probe['ino']}"


def _build_store_fingerprint(probe: dict[str, Any]) -> dict[str, Any]:
    return {
        "version": 1,
        "volUuid": probe.get("volUuid"),
        "dev": int(probe["dev"]),
        "ino": int(probe["ino"]),
        "birthtimeNs": probe.get("birthtimeNs"),
        "size": int(probe["size"]),
        "prefixLen": int(probe.get("prefixLen", 0)),
        "prefixSha256": str(probe.get("prefixSha256") or ""),
        "tailOffset": int(probe.get("tailOffset", 0)),
        "tailLen": int(probe.get("tailLen", 0)),
        "tailSha256": str(probe.get("tailSha256") or ""),
    }


def _verify_store_fingerprint(path: str, fp: Any) -> bool:
    """在单次打开的 fd 上核验文件连续性：严防换卷同 inode、同路径换文件、inode 复用与原地截断重建。"""
    if not isinstance(fp, dict) or fp.get("version") != 1:
        return False
    fp_ino = fp.get("ino")
    fp_size = fp.get("size")
    fp_prefix_len = fp.get("prefixLen")
    fp_tail_offset = fp.get("tailOffset", 0)
    fp_tail_len = fp.get("tailLen", 0)
    if (
        type(fp_ino) is not int
        or type(fp_size) is not int
        or fp_size < 0
        or type(fp_prefix_len) is not int
        or fp_prefix_len < 0
        or fp_prefix_len > fp_size
        or type(fp_tail_offset) is not int
        or fp_tail_offset < 0
        or type(fp_tail_len) is not int
        or fp_tail_len < 0
        or fp_tail_offset + fp_tail_len > fp_size
    ):
        return False
    real = os.path.realpath(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(real, flags)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False
        meta = _probe_fd_metadata(fd, st)
        if meta["ino"] != fp_ino:
            return False
        fp_vol = fp.get("volUuid")
        if isinstance(fp_vol, str) and fp_vol:
            # 跨卷同 inode 必须拦截；仅同持久化卷 UUID 允许重启后 st_dev 变化
            if meta.get("volUuid") != fp_vol:
                return False
        else:
            # 无持久化卷 UUID 时严禁忽略 st_dev
            if type(fp.get("dev")) is not int or meta["dev"] != fp["dev"]:
                return False
        fp_bt = fp.get("birthtimeNs")
        cur_bt = meta.get("birthtimeNs")
        if fp_bt is not None and cur_bt is not None and int(cur_bt) != int(fp_bt):
            return False
        if meta["size"] < fp_size:
            return False
        if fp_prefix_len > 0:
            exp_prefix = str(fp.get("prefixSha256") or "")
            if not re.fullmatch(r"[0-9a-f]{64}", exp_prefix):
                return False
            raw_prefix = _pread_exact(fd, fp_prefix_len, 0)
            if raw_prefix is None or hashlib.sha256(raw_prefix).hexdigest() != exp_prefix:
                return False
        if fp_tail_len > 0:
            exp_tail = str(fp.get("tailSha256") or "")
            if not re.fullmatch(r"[0-9a-f]{64}", exp_tail):
                return False
            raw_tail = _pread_exact(fd, fp_tail_len, fp_tail_offset)
            if raw_tail is None or hashlib.sha256(raw_tail).hexdigest() != exp_tail:
                return False
        return True
    except OSError:
        return False
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _baseline_backing_path(baseline_info: Optional[dict[str, Any]]) -> Optional[str]:
    base = (baseline_info or {}).get("baseline")
    if isinstance(base, dict):
        for key in ("transcript", "rollout", "jsonl"):
            path = base.get(key)
            if isinstance(path, str) and path:
                return path
    return None


def _file_identity_with_dev(agent: str, path: str) -> tuple[str, Optional[int]]:
    real = os.path.realpath(path)
    probe = _probe_file_store(real, include_hashes=False)
    if probe is None:
        return f"{agent}:path:{os.path.normcase(real)}", None
    return _format_file_store_id(agent, probe), int(probe["dev"])


def _file_identity(agent: str, path: str) -> str:
    store_id, _ = _file_identity_with_dev(agent, path)
    return store_id


def _canonical_store_with_dev(
    agent: str, session: str, baseline_info: Optional[dict[str, Any]] = None,
) -> tuple[str, Optional[int]]:
    agent_l = (agent or "").strip().lower()
    path = _baseline_backing_path(baseline_info)
    if path:
        return _file_identity_with_dev(agent_l, path)
    return f"{agent_l}:sess:{(session or '').strip()}", None


def canonical_store_identity(agent: str, session: str, baseline_info: Optional[dict[str, Any]] = None) -> str:
    """日志未生成时先用路径，生成后优先以持久化卷 UUID + inode（无卷 UUID 时回退 dev + inode）为准。"""
    store_id, _ = _canonical_store_with_dev(agent, session, baseline_info)
    return store_id


def _session_file(agent: str, session: str) -> Optional[Path]:
    """旧账本只有会话名。仅解析宿主索引，不在账本锁内重新扫描整份会话。"""
    from . import adapters

    if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", session) or session in (".", ".."):
        return None
    if agent == "agy":
        return adapters.AGYTargetAdapter()._transcript_path(session)
    if agent == "codex":
        return adapters.CodexTargetAdapter()._rollout_path(session)
    if agent == "claude":
        return adapters.ClaudeTargetAdapter()._session_path(session)
    return None


def _matches_store(
    key: str,
    agent: str,
    session: str,
    current: str,
    *,
    current_dev: Optional[int] = None,
) -> bool:
    """比较旧会话名、sess、path、ino 与 vol 五种身份：
    - 仅同卷 UUID + inode 可跨重启延续；
    - 旧版 ino:dev:ino 仅在同一挂载（old_dev == current_dev 且 inode 相同）时匹配当前 vol 身份，
      跨重启设备号变化且无卷 UUID/指纹证据的旧记录一律拒绝，绝不忽略设备号或仅信路径。
    """
    if key == current:
        return True
    prefix = agent + ":"
    if not key.startswith(prefix):
        return False
    value = key[len(prefix):]
    if value.startswith("vol:"):
        return False
    if value.startswith("ino:"):
        if current_dev is None or not current.startswith(prefix + "vol:"):
            return False
        old_parts = value[4:].split(":", 1)
        cur_parts = current[len(prefix) + 4:].rsplit(":", 1)
        if len(old_parts) != 2 or len(cur_parts) != 2:
            return False
        return old_parts[0] == str(current_dev) and old_parts[1] == cur_parts[1]
    if value.startswith("path:"):
        return _file_identity(agent, value[5:]) == current
    alias = value.removeprefix("sess:")
    if alias.casefold() == session.casefold():
        return True
    if agent not in ("agy", "codex", "claude"):
        return False
    try:
        path = _session_file(agent, alias)
    except (OSError, ValueError):
        return False
    return path is not None and _file_identity(agent, str(path)) == current


def _anchor_key(store_id: str, anchor: Any) -> str:
    return f"{store_id}:{anchor}"


def _extract_attempt_tokens(entry: dict[str, Any]) -> list[str]:
    raw_list = entry.get("attemptTokens")
    if isinstance(raw_list, list):
        tokens: list[str] = []
        for item in raw_list:
            if isinstance(item, str) and item and item not in tokens:
                tokens.append(item)
        if tokens:
            return tokens
    tok = entry.get("attemptToken")
    if isinstance(tok, str) and tok:
        return [tok]
    return [_LEGACY_INFLIGHT_TOKEN]


def register_inflight(
    claim_id: str,
    agent: str,
    session: str,
    message: str,
    baseline_info: Optional[dict[str, Any]] = None,
    *,
    attempt_token: Optional[str] = None,
) -> None:
    """在发送动作前登记在途投递，用于识别并发与串行同文歧义。
    若同 claim_id 已存在未收敛的同存储同文在途尝试，追加保存其 attemptToken，
    防止后续预检退避的 unregister_inflight 误擦除先前未知态在途守卫。"""
    if not claim_id or not agent or not session:
        return
    agent_l = agent.lower()
    sha = digest(normalize_message_body(message))
    store_id, current_dev = _canonical_store_with_dev(agent_l, session, baseline_info)
    now = time.time()
    new_tok = attempt_token if attempt_token else _LEGACY_INFLIGHT_TOKEN
    with _receipt_lock():
        ipath = _ledger_dir() / "receipt_inflight.json"
        inflight = _read_json_file(ipath)
        inflight = {
            k: v for k, v in inflight.items()
            if isinstance(v, dict) and now - float(v.get("ts", 0)) < INFLIGHT_RETENTION_SECONDS
        }
        entry: dict[str, Any] = {
            "storeId": store_id,
            "agent": agent_l,
            "session": session,
            "sha256": sha,
            "ts": now,
        }
        existing = inflight.get(claim_id)
        if isinstance(existing, dict) and _inflight_entry_matches_store(
            existing, agent_l, session, store_id, sha, current_dev=current_dev,
        ):
            tokens = _extract_attempt_tokens(existing)
            if new_tok not in tokens:
                tokens.append(new_tok)
            if len(tokens) > 1 or _LEGACY_INFLIGHT_TOKEN in tokens:
                entry["attemptTokens"] = tokens
            if attempt_token:
                entry["attemptToken"] = attempt_token
            elif isinstance(existing.get("attemptToken"), str) and existing["attemptToken"]:
                entry["attemptToken"] = existing["attemptToken"]
        elif attempt_token:
            entry["attemptToken"] = attempt_token
        inflight[claim_id] = entry
        _write_json_file(ipath, inflight)


def unregister_inflight(claim_id: str, *, attempt_token: Optional[str] = None) -> bool:
    """在发送前拦截（未实际发送）时仅撤销本次拥有的在途登记，避免误伤其他请求或同 claim 既有未知态记录。"""
    if not claim_id:
        return False
    with _receipt_lock():
        ipath = _ledger_dir() / "receipt_inflight.json"
        inflight = _read_json_file(ipath)
        existing = inflight.get(claim_id)
        if not isinstance(existing, dict):
            return False
        if attempt_token is None:
            inflight.pop(claim_id, None)
            _write_json_file(ipath, inflight)
            return True
        tokens = _extract_attempt_tokens(existing)
        if attempt_token not in tokens:
            return False
        remaining = [t for t in tokens if t != attempt_token]
        if not remaining:
            inflight.pop(claim_id, None)
        else:
            if len(remaining) > 1 or _LEGACY_INFLIGHT_TOKEN in remaining:
                existing["attemptTokens"] = remaining
            else:
                existing.pop("attemptTokens", None)
            non_legacy = [t for t in remaining if t != _LEGACY_INFLIGHT_TOKEN]
            if non_legacy:
                existing["attemptToken"] = non_legacy[-1]
            else:
                existing.pop("attemptToken", None)
            inflight[claim_id] = existing
        _write_json_file(ipath, inflight)
        return True


def capture_session_baseline(agent: str, session: str, adapters_mod: Any) -> dict[str, Any]:
    """发送前只读抓取目标原会话的权威基线水位。"""
    agent_l = (agent or "").strip().lower()
    sess = (session or "").strip()
    if not agent_l or not sess:
        return {"available": False, "reason": "missing_session_identity"}
    try:
        adapter = adapters_mod.REGISTRY.get(agent_l)
    except Exception:
        return {"available": False, "reason": "unsupported_authoritative_store"}
    try:
        base = adapter.baseline(sess)
        info: dict[str, Any] = {"available": True, "agent": agent_l, "session": sess, "baseline": base}
        backing_path = _baseline_backing_path(info)
        if backing_path:
            probe = _probe_file_store(backing_path, include_hashes=True)
            if probe is not None:
                info["storeId"] = _format_file_store_id(agent_l, probe)
                info["storeFingerprint"] = _build_store_fingerprint(probe)
            else:
                info["storeId"] = f"{agent_l}:path:{os.path.normcase(os.path.realpath(backing_path))}"
        else:
            info["storeId"] = f"{agent_l}:sess:{sess}"
        return info
    except Exception as exc:
        return {"available": False, "agent": agent_l, "session": sess, "reason": str(exc) or "baseline_unavailable"}


def find_authoritative_matches(
    agent: str,
    session: str,
    baseline_info: dict[str, Any],
    message: str,
    adapters_mod: Any,
    *,
    expected_sha: Optional[str] = None,
    composer_channel: bool = False,
    _claude_snapshot: Optional[list] = None,
) -> dict[str, Any]:
    """在目标原会话的权威存储中查找严格位于发送基线之后且正文 SHA-256 匹配的事件。"""
    expected_sha = expected_sha or digest(normalize_message_body(message))
    if not baseline_info.get("available"):
        return {
            "available": False,
            "count": 0,
            "anchors": [],
            "expectedSha256": expected_sha,
            "reason": baseline_info.get("reason") or "authoritative_store_unavailable",
        }

    agent_l = (agent or "").strip().lower()
    base = baseline_info.get("baseline") or {}
    anchors: list[Any] = []
    match_modes: dict[Any, str] = {}

    try:
        if baseline_info.get("agent", agent_l) != agent_l or baseline_info.get("session", session) != session:
            raise ValueError("receipt_session_mismatch")
        source = _session_file(agent_l, session)
        store_id, current_dev = _canonical_store_with_dev(agent_l, session, baseline_info)
        previous = baseline_info.get("storeId")
        if source is not None and _file_identity(agent_l, str(source)) != store_id:
            raise ValueError("receipt_store_mismatch")
        if previous and not _matches_store(previous, agent_l, session, store_id, current_dev=current_dev):
            raise ValueError("receipt_store_changed")
        if "storeFingerprint" in baseline_info:
            backing_path = _baseline_backing_path(baseline_info)
            if not backing_path or not _verify_store_fingerprint(backing_path, baseline_info.get("storeFingerprint")):
                raise ValueError("receipt_store_changed")
        if agent_l == "agy":
            path = Path(base["transcript"])
            after = int(base.get("step", -1))
            for row in adapters_mod.AGYTargetAdapter._read_rows(path):
                step = row.get("step_index")
                if not isinstance(step, int) or step <= after:
                    continue
                extracted = adapters_mod.AGYTargetAdapter._extract_user_request(row)
                if extracted is not None and digest(normalize_message_body(extracted)) == expected_sha:
                    anchors.append(step)

        elif agent_l == "zcode":
            after = int(base.get("sequence", 0))
            adapter = adapters_mod.ZCodeTargetAdapter()
            with adapter._reader() as db:
                for mid, seq, raw in adapter._inputs(db, session, after):
                    data = json.loads(raw)
                    if not adapter._visible(data):
                        continue
                    intent = data.get("metadata", {}).get("conversationInputIntent") or {}
                    if intent.get("dispatch", {}).get("state") != "drained" or intent.get("attachments"):
                        continue
                    items = adapter._parts(db, session, mid)
                    text_parts = [p.get("text", "") for p in items if p.get("type") == "text" and isinstance(p.get("text"), str)]
                    joined = normalize_message_body("\n".join(text_parts))
                    intent_text = intent.get("text")
                    if not isinstance(intent_text, str) or normalize_message_body(intent_text) != joined:
                        continue
                    if joined and digest(joined) == expected_sha:
                        anchors.append(seq)

        elif agent_l == "codex":
            rollout = Path(base["rollout"])
            after = int(base.get("line", 0))
            rows = adapters_mod.CodexTargetAdapter._read_lines(rollout)
            try:
                match_modes = codex_message_matches(
                    rows, session, after, expected_sha, composer_channel=composer_channel,
                )
            except ValueError as exc:
                if str(exc) != "codex_session_meta_mismatch":
                    raise
                return {
                    "available": True, "count": 0, "anchors": [], "expectedSha256": expected_sha,
                    "reason": "codex_session_meta_mismatch",
                }
            anchors = list(match_modes)

        elif agent_l == "claude":
            jsonl = Path(base["jsonl"])
            after = int(base.get("line", 0))
            rows = (_claude_snapshot if _claude_snapshot is not None
                    else adapters_mod.ClaudeTargetAdapter._read_lines(jsonl))
            if "claudePeerSender" in baseline_info:
                from . import claude_peer
                anchors = claude_peer.matches(rows, session, after, expected_sha, baseline_info["claudePeerSender"])
                match_modes = dict.fromkeys(anchors, claude_peer.CHANNEL)
                rows = []
            for line_no, obj in rows:
                if line_no <= after or obj.get("turnOrigin") == "peer":
                    continue
                row_sid = obj.get("sessionId")
                if isinstance(row_sid, str) and row_sid.strip() and row_sid.strip() != session:
                    continue
                extracted = adapters_mod.ClaudeTargetAdapter._extract_text(obj, "user")
                if extracted and not extracted[1]:
                    if digest(normalize_message_body(extracted[0])) == expected_sha:
                        anchors.append(line_no)
        else:
            return {
                "available": False,
                "count": 0,
                "anchors": [],
                "expectedSha256": expected_sha,
                "reason": "unsupported_authoritative_store",
            }
    except Exception as exc:
        return {
            "available": False,
            "count": 0,
            "anchors": [],
            "expectedSha256": expected_sha,
            "reason": str(exc) or "authoritative_read_failed",
        }

    return {
        "available": True,
        "storeId": store_id,
        "count": len(anchors),
        "anchors": anchors,
        "matchModes": match_modes,
        "expectedSha256": expected_sha,
    }


def _inflight_entry_matches_store(
    entry: dict[str, Any],
    agent: str,
    session: str,
    store_id: str,
    expected_sha: str,
    *,
    current_dev: Optional[int] = None,
) -> bool:
    """兼容新版 vol storeId、旧版 ino storeId 与无 storeId 在途记录的物理/会话等价匹配。"""
    if entry.get("sha256") != expected_sha:
        return False
    entry_store = entry.get("storeId") or f"{entry.get('agent', '')}:{entry.get('session', '')}"
    return _matches_store(entry_store, agent, session, store_id, current_dev=current_dev)


def _find_claim_owners_for_anchor(
    claims: dict[str, Any],
    agent: str,
    session: str,
    store_id: str,
    anchor: Any,
    *,
    current_dev: Optional[int] = None,
) -> set[str]:
    suffix = f":{anchor}"
    return {
        str(owner) for key, owner in claims.items()
        if key.endswith(suffix) and _matches_store(key[:-len(suffix)], agent, session, store_id, current_dev=current_dev)
    }


def codex_anchor_uncontested(
    home: Path, claim_id: str, session: str, expected_sha: str, baseline: dict[str, Any], scan: dict[str, Any],
) -> bool:
    return anchor_uncontested(home, "codex", claim_id, session, expected_sha, baseline, scan)


def anchor_uncontested(
    home: Path, agent: str, claim_id: str, session: str, expected_sha: str, baseline: dict[str, Any],
    scan: dict[str, Any], *, require_owner: bool = False,
) -> bool:
    """审计不创建锁或账本。已有其他归属、同文竞争或读失败均不足以证实历史单。"""
    try:
        store_id, dev = _canonical_store_with_dev(agent, session, baseline)
        if scan.get("storeId") != store_id:
            return False
        claims = _read_json_file(home / "receipt_claims.json")
        owners = _find_claim_owners_for_anchor(
            claims, agent, session, store_id, scan["anchors"][0], current_dev=dev,
        )
        if owners - {claim_id} or (require_owner and not owners):
            return False
        for key, entry in _read_json_file(home / "receipt_inflight.json").items():
            if not isinstance(entry, dict):
                return False
            if _inflight_entry_matches_store(entry, agent, session, store_id, expected_sha, current_dev=dev):
                if key != claim_id or len(_extract_attempt_tokens(entry)) > 1:
                    return False
        return True
    except (OSError, ValueError, TypeError, KeyError, IndexError):
        return False


def claim_unique_anchor(
    claim_id: str,
    agent: str,
    session: str,
    expected_sha: str,
    anchors: list[Any],
    baseline_info: Optional[dict[str, Any]] = None,
    scanned_store: Optional[str] = None,
) -> tuple[str, Any]:
    """在文件锁下基于物理存储规范键执行唯一归属认领（兼容旧账本键与旧在途记录）：
    返回 (outcome, anchor_or_anchors)：
    - ("claimed", anchor) : 唯一未认领锚点（或已由本 claim 唯一认领且无未认领晚到重复）
    - ("late_duplicate", anchors) : 本 claim 已认领 1 条，但之后又出现未被任何其他请求认领的同文重复事件
    - ("ambiguous", anchor) : 存在其他未收敛同文在途投递，无法确定归属
    - ("duplicate", anchors) : 存在多条未认领匹配事件
    - ("none", None) : 无未认领事件
    """
    agent = agent.strip().lower()
    with _receipt_lock():
        # 旧任务首次发送时日志可能尚未生成；扫描后、认领前在锁内重新核对当下的物理身份与连续性指纹。
        store_id, current_dev = _canonical_store_with_dev(agent, session, baseline_info)
        previous = (baseline_info or {}).get("storeId")
        if scanned_store and scanned_store != store_id:
            return "ambiguous", None
        if previous and not _matches_store(previous, agent, session, store_id, current_dev=current_dev):
            return "ambiguous", None
        if isinstance(baseline_info, dict) and "storeFingerprint" in baseline_info:
            backing_path = _baseline_backing_path(baseline_info)
            if not backing_path or not _verify_store_fingerprint(backing_path, baseline_info.get("storeFingerprint")):
                return "ambiguous", None
        now = time.time()
        cpath = _ledger_dir() / "receipt_claims.json"
        ipath = _ledger_dir() / "receipt_inflight.json"
        try:
            claims = _read_json_file(cpath)
            inflight = _read_json_file(ipath)
        except (ValueError, OSError):
            return "ambiguous", None
        inflight = {
            k: v for k, v in inflight.items()
            if isinstance(v, dict) and now - float(v.get("ts", 0)) < INFLIGHT_RETENTION_SECONDS
        }

        own_anchors: list[Any] = []
        unclaimed: list[Any] = []
        for a in anchors:
            owners = _find_claim_owners_for_anchor(claims, agent, session, store_id, a, current_dev=current_dev)
            if len(owners) > 1:
                return "ambiguous", a
            if not owners:
                unclaimed.append(a)
            elif owners == {claim_id}:
                own_anchors.append(a)
            # 若存在其他请求（含旧版文件名/大小写别名/同挂载 dev:ino 键）已认领，则该锚点不可再归本请求

        if own_anchors:
            if unclaimed:
                other_same = [
                    k for k, v in inflight.items()
                    if k != claim_id and _inflight_entry_matches_store(
                        v, agent, session, store_id, expected_sha, current_dev=current_dev,
                    )
                ]
                if not other_same:
                    _write_json_file(ipath, inflight)
                    return "late_duplicate", own_anchors + unclaimed
            if len(own_anchors) == 1:
                inflight.pop(claim_id, None)
                _write_json_file(ipath, inflight)
                return "claimed", own_anchors[0]
            return "duplicate", own_anchors

        if not unclaimed:
            _write_json_file(ipath, inflight)
            return "none", None

        if len(unclaimed) > 1:
            _write_json_file(ipath, inflight)
            return "duplicate", unclaimed

        other_same = [
            k for k, v in inflight.items()
            if k != claim_id and _inflight_entry_matches_store(
                v, agent, session, store_id, expected_sha, current_dev=current_dev,
            )
        ]
        own_entry = inflight.get(claim_id)
        own_multi_attempt = (
            isinstance(own_entry, dict)
            and _inflight_entry_matches_store(
                own_entry, agent, session, store_id, expected_sha, current_dev=current_dev,
            )
            and len(_extract_attempt_tokens(own_entry)) > 1
        )
        if other_same or own_multi_attempt:
            _write_json_file(ipath, inflight)
            return "ambiguous", unclaimed[0]

        chosen = unclaimed[0]
        claims[_anchor_key(store_id, chosen)] = claim_id
        inflight.pop(claim_id, None)
        _write_json_file(cpath, claims)
        _write_json_file(ipath, inflight)
        return "claimed", chosen


def verify_session_receipt(
    agent: str,
    session: str,
    baseline_info: dict[str, Any],
    message: str,
    adapters_mod: Any,
    *,
    claim_id: str = "",
    timeout: Optional[float] = None,
    poll_interval: float = 0.05,
    cancel_check: Optional[Callable[[], bool]] = None,
    queued: bool = False,
    expected_sha: Optional[str] = None,
    composer_channel: bool = False,
    submit_proof_file: Optional[str] = None,
    attempt_id: Optional[str] = None,
    proof_record_id: Optional[str] = None,
) -> dict[str, Any]:
    """在发送动作执行后，核对原会话权威存储中的唯一实收事件并执行原子认领。"""
    norm_sha = expected_sha or digest(normalize_message_body(message))
    eff_claim = claim_id or f"anon-{os.getpid()}-{threading.get_ident()}-{time.time_ns()}-{uuid.uuid4().hex[:6]}"
    if cancel_check and cancel_check():
        return {
            "deliveryState": "cancelled",
            "receiptVerified": False,
            "receiptDetail": "cancelled_before_receipt",
            "receiptAnchor": None,
            "expectedSha256": norm_sha,
            "autoResendAllowed": False,
        }

    if not baseline_info.get("available"):
        return {
            "deliveryState": "queued" if queued else "submitted_unconfirmed",
            "receiptVerified": False,
            "receiptDetail": baseline_info.get("reason") or "authoritative_store_unavailable",
            "receiptAnchor": None,
            "expectedSha256": norm_sha,
            "autoResendAllowed": False,
        }

    wait_sec = _default_receipt_timeout() if timeout is None else max(0.0, float(timeout))
    deadline = time.monotonic() + wait_sec
    last_scan: dict[str, Any] = {}

    while True:
        if cancel_check and cancel_check():
            return {
                "deliveryState": "cancelled",
                "receiptVerified": False,
                "receiptDetail": "cancelled_before_receipt",
                "receiptAnchor": None,
                "expectedSha256": norm_sha,
                "autoResendAllowed": False,
            }

        scan = find_authoritative_matches(
            agent, session, baseline_info, message, adapters_mod,
            expected_sha=norm_sha, composer_channel=composer_channel,
        )
        last_scan = scan
        if not scan.get("available"):
            return {
                "deliveryState": "queued" if queued else "submitted_unconfirmed",
                "receiptVerified": False,
                "receiptDetail": scan.get("reason") or "authoritative_read_failed",
                "receiptAnchor": None,
                "expectedSha256": norm_sha,
                "autoResendAllowed": False,
            }

        anchors = scan.get("anchors") or []
        if CODEX_PROOF_REQUIRED_MODES.intersection((scan.get("matchModes") or {}).values()):
            # 在认领前验证，连暂时写入 claims 再撤回也会污染其他并发请求的判断。
            # prepared 任务的提交证明随派单存储，单向发送仍以 send-* 认领。
            record = proof_record_id or claim_id
            if (not baseline_info.get("storeId") or not baseline_info.get("storeFingerprint")
                    or not re.fullmatch(r"(?:send-[0-9a-f]{12}|[0-9a-f]{32})", record)
                    or not verified_codex_submit_proof(
                        adapters_mod, submit_proof_file, attempt_id, norm_sha,
                        record_dir=cfg_mod.home_root() / "dispatches" / record,
                    )):
                return {
                    "deliveryState": "submitted_unconfirmed",
                    "receiptVerified": False,
                    "receiptDetail": "unproven_submit_cannot_claim_external_match",
                    "receiptAnchor": None,
                    "expectedSha256": norm_sha,
                    "autoResendAllowed": False,
                }
        if anchors:
            outcome, payload = claim_unique_anchor(
                eff_claim, agent, session, norm_sha, anchors, baseline_info=baseline_info,
                scanned_store=scan.get("storeId"),
            )
            if outcome == "claimed":
                mmode = (scan.get("matchModes") or {}).get(payload, "exact_sha256")
                return {
                    "deliveryState": "delivered_verified",
                    "receiptVerified": True,
                    "receiptDetail": "authoritative_session_event_verified",
                    "receiptAnchor": payload,
                    "receiptMatchMode": mmode,
                    "expectedSha256": norm_sha,
                    "autoResendAllowed": False,
                }
            if outcome == "ambiguous":
                return {
                    "deliveryState": "submitted_unconfirmed",
                    "receiptVerified": False,
                    "receiptDetail": "ambiguous_concurrent_or_serial_receipt",
                    "receiptAnchor": None,
                    "expectedSha256": norm_sha,
                    "autoResendAllowed": False,
                }
            if outcome in ("duplicate", "late_duplicate"):
                return {
                    "deliveryState": "submitted_unconfirmed",
                    "receiptVerified": False,
                    "receiptDetail": "late_duplicate_detected" if outcome == "late_duplicate" else "duplicate_receipt_detected",
                    "receiptAnchor": payload,
                    "expectedSha256": norm_sha,
                    "autoResendAllowed": False,
                }

        if time.monotonic() >= deadline:
            break
        time.sleep(min(poll_interval, max(0.005, deadline - time.monotonic())))

    return {
        "deliveryState": "queued" if queued else "submitted_unconfirmed",
        "receiptVerified": False,
        "receiptDetail": "queued_awaiting_session_consumption" if queued else "receipt_timeout_unconfirmed",
        "receiptAnchor": None,
        "expectedSha256": last_scan.get("expectedSha256") or norm_sha,
        "autoResendAllowed": False,
    }
