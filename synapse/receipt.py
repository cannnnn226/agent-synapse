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

import fcntl
import json
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Optional

from . import config as cfg_mod
from .protocol import digest

# 未收敛在途记录保留 7 天（避免 300s 过期导致串行迟到事件误签给后续同文请求）
INFLIGHT_RETENTION_SECONDS = 7 * 86400.0


def normalize_message_body(text: str) -> str:
    # 只有宿主协议的包装可由适配器移除，正文中的空格、制表符和换行均属于消息。
    return text or ""


def codex_composer_unescape(text: str) -> str:
    """ChatGPT/Codex Desktop ProseMirror 富文本确定性序列化逆变换（单个末尾 '\\n' + CommonMark 标点转义）。
    绝不去除空格或 Tab；仅限经桌面 composer 通道发送且命中同轮 turn_trigger=='composer' 时使用。"""
    norm = normalize_message_body(text)
    cand = norm[:-1] if norm.endswith("\n") else norm
    return re.sub(r"\\([*_`\[\]~])", r"\1", cand)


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


@contextmanager
def _receipt_lock():
    lpath = _ledger_dir() / ".receipt.lock"
    with lpath.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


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
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _file_identity(agent: str, path: str) -> str:
    real = os.path.realpath(path)
    try:
        st = os.stat(real)
    except OSError:
        return f"{agent}:path:{os.path.normcase(real)}"
    return f"{agent}:ino:{st.st_dev}:{st.st_ino}"


def canonical_store_identity(agent: str, session: str, baseline_info: Optional[dict[str, Any]] = None) -> str:
    """日志未生成时先用路径，生成后所有别名都以设备号和文件号为准。"""
    agent_l = (agent or "").strip().lower()
    base = (baseline_info or {}).get("baseline")
    if isinstance(base, dict):
        for key in ("transcript", "rollout", "jsonl"):
            path = base.get(key)
            if isinstance(path, str) and path:
                return _file_identity(agent_l, path)
    return f"{agent_l}:sess:{(session or '').strip()}"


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


def _matches_store(key: str, agent: str, session: str, current: str) -> bool:
    """比较旧会话名、sess、path 和 ino 四种身份，兼容大小写与硬链接别名。"""
    if key == current:
        return True
    prefix = agent + ":"
    if not key.startswith(prefix):
        return False
    value = key[len(prefix):]
    if value.startswith("ino:"):
        return False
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


def register_inflight(
    claim_id: str,
    agent: str,
    session: str,
    message: str,
    baseline_info: Optional[dict[str, Any]] = None,
    *,
    attempt_token: Optional[str] = None,
) -> None:
    """在发送动作前登记在途投递，用于识别并发与串行同文歧义。"""
    if not claim_id or not agent or not session:
        return
    sha = digest(normalize_message_body(message))
    store_id = canonical_store_identity(agent, session, baseline_info)
    now = time.time()
    with _receipt_lock():
        ipath = _ledger_dir() / "receipt_inflight.json"
        inflight = _read_json_file(ipath)
        inflight = {
            k: v for k, v in inflight.items()
            if isinstance(v, dict) and now - float(v.get("ts", 0)) < INFLIGHT_RETENTION_SECONDS
        }
        entry: dict[str, Any] = {
            "storeId": store_id,
            "agent": agent.lower(),
            "session": session,
            "sha256": sha,
            "ts": now,
        }
        if attempt_token:
            entry["attemptToken"] = attempt_token
        inflight[claim_id] = entry
        _write_json_file(ipath, inflight)


def unregister_inflight(claim_id: str, *, attempt_token: Optional[str] = None) -> bool:
    """在发送前拦截（未实际发送）时仅撤销本次拥有的在途登记，避免误伤其他请求或未知态记录。"""
    if not claim_id:
        return False
    with _receipt_lock():
        ipath = _ledger_dir() / "receipt_inflight.json"
        inflight = _read_json_file(ipath)
        existing = inflight.get(claim_id)
        if not isinstance(existing, dict):
            return False
        if attempt_token is not None and existing.get("attemptToken") != attempt_token:
            return False
        inflight.pop(claim_id, None)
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
        info = {"available": True, "agent": agent_l, "session": sess, "baseline": base}
        info["storeId"] = canonical_store_identity(agent_l, sess, info)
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
        store_id = canonical_store_identity(agent_l, session, baseline_info)
        previous = baseline_info.get("storeId")
        if source is not None and _file_identity(agent_l, str(source)) != store_id:
            raise ValueError("receipt_store_mismatch")
        if previous and not _matches_store(previous, agent_l, session, store_id):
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
            # 来源一致性：若 rollout 中存在 session_meta.id 且与目标线程 ID 矛盾，整份文件拒绝归属本线程
            for _, obj in rows:
                if obj.get("type") == "session_meta":
                    meta_payload = obj.get("payload")
                    if isinstance(meta_payload, dict):
                        meta_id = str(meta_payload.get("id") or "").strip()
                        if meta_id and meta_id != session:
                            return {
                                "available": True,
                                "count": 0,
                                "anchors": [],
                                "expectedSha256": expected_sha,
                                "reason": "codex_session_meta_mismatch",
                            }
            current_turn_trigger: Optional[str] = None
            for line_no, obj in rows:
                if obj.get("type") == "event_msg":
                    ev_payload = obj.get("payload")
                    if isinstance(ev_payload, dict):
                        ev_type = ev_payload.get("type")
                        if ev_type == "task_started":
                            attr = ev_payload.get("turn_attribution")
                            current_turn_trigger = str(attr.get("turn_trigger") or "") if isinstance(attr, dict) else ""
                        elif ev_type in ("task_complete", "turn_aborted"):
                            current_turn_trigger = None
                if line_no <= after or obj.get("type") != "response_item":
                    continue
                payload = obj.get("payload")
                if not isinstance(payload, dict):
                    continue
                text = adapters_mod.CodexTargetAdapter._extract_message_text(payload, "user")
                if text is None:
                    continue
                turn_trigger = current_turn_trigger
                # 每轮 task_started 仅对应其后首条用户消息，防止跨轮串联
                current_turn_trigger = None
                norm = normalize_message_body(text)
                if digest(norm) == expected_sha:
                    anchors.append(line_no)
                    match_modes[line_no] = "exact_sha256"
                elif composer_channel and turn_trigger == "composer":
                    unescaped = codex_composer_unescape(norm)
                    if digest(unescaped) == expected_sha:
                        anchors.append(line_no)
                        match_modes[line_no] = "composer_prosemirror_normalized"

        elif agent_l == "claude":
            jsonl = Path(base["jsonl"])
            after = int(base.get("line", 0))
            for line_no, obj in adapters_mod.ClaudeTargetAdapter._read_lines(jsonl):
                if line_no <= after:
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
) -> bool:
    """兼容新版 storeId 与旧版 (agent, session, sha256) 在途记录的物理/会话等价匹配。"""
    if entry.get("sha256") != expected_sha:
        return False
    entry_store = entry.get("storeId") or f"{entry.get('agent', '')}:{entry.get('session', '')}"
    return _matches_store(entry_store, agent, session, store_id)


def _find_claim_owners_for_anchor(
    claims: dict[str, Any], agent: str, session: str, store_id: str, anchor: Any,
) -> set[str]:
    suffix = f":{anchor}"
    return {
        str(owner) for key, owner in claims.items()
        if key.endswith(suffix) and _matches_store(key[:-len(suffix)], agent, session, store_id)
    }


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
        # 旧任务首次发送时日志可能尚未生成；扫描后、认领前重新核对当下的物理身份。
        store_id = canonical_store_identity(agent, session, baseline_info)
        previous = (baseline_info or {}).get("storeId")
        if scanned_store and scanned_store != store_id:
            return "ambiguous", None
        if previous and not _matches_store(previous, agent, session, store_id):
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
            owners = _find_claim_owners_for_anchor(claims, agent, session, store_id, a)
            if len(owners) > 1:
                return "ambiguous", a
            if not owners:
                unclaimed.append(a)
            elif owners == {claim_id}:
                own_anchors.append(a)
            # 若存在其他请求（含旧版文件名/大小写别名键）已认领，则该锚点不可再归本请求

        if own_anchors:
            if unclaimed:
                other_same = [
                    k for k, v in inflight.items()
                    if k != claim_id and _inflight_entry_matches_store(v, agent, session, store_id, expected_sha)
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
            if k != claim_id and _inflight_entry_matches_store(v, agent, session, store_id, expected_sha)
        ]
        if other_same:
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
) -> dict[str, Any]:
    """在发送动作执行后，核对原会话权威存储中的唯一实收事件并执行原子认领。"""
    norm_sha = expected_sha or digest(normalize_message_body(message))
    eff_claim = claim_id or f"anon-{os.getpid()}-{time.time_ns()}"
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
