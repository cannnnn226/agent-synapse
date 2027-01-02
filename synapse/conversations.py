"""同一对话内多轮双向通信存储与访问控制（~/.agent-synapse/conversations/<conv-id>.json）。

设计不变量：
1. conversationId（conv-*）、messageId（msg-*）与 taskId 各自语义独立，绝不混用。
2. 同一对会话之间允许并行存在多条独立 conversationId，绝不按双方、标题、正文或时间自动猜测归并。
3. 严格参与方访问控制：仅 participants 中的真实 (agent, session) 可读、续发、回复或在该对话发起新任务；
   对话本身不授予任何路由改道权限，所有投递仍服从 config.evaluate_route_policy。
4. 仅记录 Synapse 自身实际发起的通信；外部手动/Computer Use/其他工具消息绝不纳入。
5. 通过 idempotencyKey 与 taskId+kind 实现重试与重启去重；迟到实收通过原子更新回填原消息记录。
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from . import adapters, config as cfg_mod, protocol, summary as summary_mod

CONV_ID_RE = re.compile(r"^conv-[a-f0-9]{16}$")
MSG_ID_RE = re.compile(r"^msg-[a-f0-9]{16}$")


def conversations_root() -> Path:
    return cfg_mod.home_root() / "conversations"


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    _ensure_private_dir(path.parent)
    raw = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def _conv_file(conversation_id: str) -> Path:
    if not CONV_ID_RE.fullmatch(conversation_id or ""):
        raise ValueError("invalid_conversation_id")
    return conversations_root() / f"{conversation_id}.json"


@contextmanager
def _conv_lock(conversation_id: str) -> Iterator[None]:
    if not CONV_ID_RE.fullmatch(conversation_id or ""):
        raise ValueError("invalid_conversation_id")
    root = conversations_root()
    _ensure_private_dir(root)
    lock_path = root / f"{conversation_id}.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _norm_participant(agent: str, session: str) -> dict[str, str]:
    return {"agent": (agent or "").strip().lower(), "session": (session or "").strip()}


def is_participant(conv: dict[str, Any], agent: str, session: str) -> bool:
    ag = (agent or "").strip().lower()
    sess = (session or "").strip()
    if not ag:
        return False
    for p in conv.get("participants") or []:
        if not isinstance(p, dict):
            continue
        if str(p.get("agent") or "").strip().lower() == ag and str(p.get("session") or "").strip() == sess:
            return True
    return False


def _load_conv_unlocked(conversation_id: str) -> dict[str, Any]:
    path = _conv_file(conversation_id)
    if not path.is_file():
        raise ValueError("conversation_not_found")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("conversationId") != conversation_id:
        raise ValueError("corrupt_conversation")
    return data


def create_conversation(
    *,
    from_agent: str,
    from_session: str,
    to_agent: str,
    to_session: str,
    topic: Optional[str] = None,
) -> dict[str, Any]:
    conv_id = f"conv-{uuid.uuid4().hex[:16]}"
    now = int(time.time())
    p1 = _norm_participant(from_agent, from_session)
    p2 = _norm_participant(to_agent, to_session)
    participants = [p1] if p1 == p2 else [p1, p2]
    clean_topic = ""
    if topic and topic.strip():
        disp, full = summary_mod.extract_work_summary(topic.strip(), explicit_title=topic.strip())
        clean_topic = full or disp or ""
    conv: dict[str, Any] = {
        "conversationId": conv_id,
        "topic": clean_topic,
        "createdAt": now,
        "updatedAt": now,
        "createdBy": p1,
        "participants": participants,
        "messages": [],
    }
    with _conv_lock(conv_id):
        _atomic_write_json(_conv_file(conv_id), conv)
    return conv


def _sanitize_conv_messages(conv: dict[str, Any]) -> dict[str, Any]:
    msgs = conv.get("messages")
    if isinstance(msgs, list):
        for m in msgs:
            if not isinstance(m, dict):
                continue
            if "readbackFailure" in m:
                safe = adapters.readback_failure_fields(m)
                m.pop("readbackFailure")
                m.update(safe)
            cold = m.get("coldStart")
            rdet = str(m.get("receiptDetail") or "")
            cdet = str(cold.get("detail") or "") if isinstance(cold, dict) else ""
            unverified_cold = (
                isinstance(cold, dict)
                and m.get("noFlash") is True
                and cold.get("ok") is True
                and (cold.get("focusStolen") is not False or cold.get("activationObserved") is not False)
            )
            if (
                (isinstance(cold, dict) and (cold.get("focusStolen") is True or cold.get("activationObserved") is True))
                or unverified_cold
                or "focus_stolen" in rdet
                or "focus_risk" in rdet
                or "focus_unverified" in rdet
                or "focus_evidence_unverified" in rdet
                or "focus_stolen" in cdet
                or "focus_risk" in cdet
                or "focus_unverified" in cdet
                or "focus_evidence_unverified" in cdet
            ):
                m["autoResendAllowed"] = False
    return conv


def get_conversation(
    conversation_id: str,
    *,
    viewer_agent: Optional[str] = None,
    viewer_session: Optional[str] = None,
) -> dict[str, Any]:
    with _conv_lock(conversation_id):
        conv = _load_conv_unlocked(conversation_id)
    if viewer_agent is not None:
        if not is_participant(conv, viewer_agent, viewer_session or ""):
            raise PermissionError("conversation_access_denied")
    return _sanitize_conv_messages(conv)


def find_message(
    message_id: str,
    *,
    viewer_agent: Optional[str] = None,
    viewer_session: Optional[str] = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if not MSG_ID_RE.fullmatch(message_id or ""):
        raise ValueError("invalid_message_id")
    root = conversations_root()
    if not root.is_dir():
        raise ValueError("message_not_found")
    for path in sorted(root.glob("conv-*.json")):
        try:
            conv = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(conv, dict):
            continue
        for msg in conv.get("messages") or []:
            if isinstance(msg, dict) and msg.get("messageId") == message_id:
                if viewer_agent is not None and not is_participant(conv, viewer_agent, viewer_session or ""):
                    raise PermissionError("conversation_access_denied")
                return conv, msg
    raise ValueError("message_not_found")


def list_conversations(
    *,
    viewer_agent: Optional[str] = None,
    viewer_session: Optional[str] = None,
    limit: int = 30,
) -> list[dict[str, Any]]:
    root = conversations_root()
    if not root.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for path in root.glob("conv-*.json"):
        try:
            conv = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(conv, dict) or not conv.get("conversationId"):
            continue
        if viewer_agent is not None and not is_participant(conv, viewer_agent, viewer_session or ""):
            continue
        msgs = conv.get("messages") or []
        last_msg = msgs[-1] if msgs else None
        out.append({
            "conversationId": conv["conversationId"],
            "topic": conv.get("topic") or "",
            "participants": conv.get("participants") or [],
            "messageCount": len(msgs),
            "createdAt": conv.get("createdAt", 0),
            "updatedAt": conv.get("updatedAt", 0),
            "lastMessage": {
                "messageId": last_msg.get("messageId"),
                "kind": last_msg.get("kind"),
                "fromAgent": last_msg.get("fromAgent"),
                "fromSession": last_msg.get("fromSession"),
                "toAgent": last_msg.get("toAgent"),
                "toSession": last_msg.get("toSession"),
                "summary": last_msg.get("summary"),
                "status": last_msg.get("status"),
                "deliveryState": last_msg.get("deliveryState"),
                "receiptVerified": last_msg.get("receiptVerified"),
                "updatedAt": last_msg.get("updatedAt"),
                **adapters.readback_failure_fields(last_msg),
            } if isinstance(last_msg, dict) else None,
        })
    out.sort(key=lambda item: int(item.get("updatedAt") or 0), reverse=True)
    return out[: max(1, int(limit))]


def ensure_participant_access(
    conversation_id: str,
    *,
    from_agent: str,
    from_session: str,
    to_agent: Optional[str] = None,
    to_session: Optional[str] = None,
) -> dict[str, Any]:
    with _conv_lock(conversation_id):
        conv = _load_conv_unlocked(conversation_id)
    if not is_participant(conv, from_agent, from_session):
        raise PermissionError("conversation_access_denied")
    if to_agent is not None and not is_participant(conv, to_agent, to_session or ""):
        raise PermissionError("conversation_target_not_participant")
    return conv


def reserve_or_dedup_message(
    conversation_id: str,
    *,
    from_agent: str,
    from_session: str,
    to_agent: str,
    to_session: str,
    body_text: str,
    kind: str = "message",
    reply_to_message_id: Optional[str] = None,
    task_id: Optional[str] = None,
    explicit_title: Optional[str] = None,
    route_policy: Optional[dict[str, Any]] = None,
    idempotency_key: Optional[str] = None,
    can_retry_deferred: Optional[Callable[[dict[str, Any]], bool]] = None,
) -> tuple[dict[str, Any], bool]:
    """在执行外部投递前，在对话文件锁下原子登记发送中占位或命中幂等去重。
    - 同 idempotencyKey 若方向、回复对象或正文摘要不一致，抛 ValueError('idempotency_key_conflict')；
    - 同 idempotencyKey 遇到在途、写后、残文或未知记录，返回 (existing, True) 零重发；
    - 同 idempotencyKey 若先前为确凿写前退避 deferred，原子将 deliveryState 置为 sending 并同步更新 taskId 为本次句柄，返回 (existing, False)。"""
    now = int(time.time())
    disp_sum, full_sum = summary_mod.extract_work_summary(body_text, explicit_title=explicit_title)
    body_sha = protocol.digest((body_text or "").strip()) if (body_text or "").strip() else ""
    fa = (from_agent or "").strip().lower()
    fs = (from_session or "").strip()
    ta = (to_agent or "").strip().lower()
    ts = (to_session or "").strip()
    from_ep = f"{fa}:{fs}"
    to_ep = f"{ta}:{ts}"

    with _conv_lock(conversation_id):
        conv = _load_conv_unlocked(conversation_id)
        if not is_participant(conv, fa, fs):
            raise PermissionError("conversation_access_denied")
        if not is_participant(conv, ta, ts):
            raise PermissionError("conversation_target_not_participant")
        if reply_to_message_id:
            if not any(m.get("messageId") == reply_to_message_id for m in conv.get("messages") or []):
                raise ValueError("reply_target_not_in_conversation")

        msgs: list[dict[str, Any]] = conv.setdefault("messages", [])
        if idempotency_key:
            for m in msgs:
                if m.get("idempotencyKey") == idempotency_key:
                    if (
                        m.get("fromAgent") != fa
                        or m.get("fromSession") != fs
                        or m.get("toAgent") != ta
                        or m.get("toSession") != ts
                        or (m.get("replyToMessageId") or None) != (reply_to_message_id or None)
                        or m.get("bodySha256") != body_sha
                    ):
                        raise ValueError("idempotency_key_conflict")
                    # 在锁内只放行已知的写前退避或路由拒绝。旧记录缺字段、状态冲突都不能授权补发。
                    retryable = (
                        m.get("deliveryState") == "deferred"
                        and m.get("autoResendAllowed") is True
                        and can_retry_deferred is not None and can_retry_deferred(m)
                    ) or (m.get("deliveryState") == "rejected" and m.get("status") == "route_blocked")
                    if (not retryable or m.get("readbackFailure") is not None or m.get("submitObserved")
                            or m.get("receiptVerified") or m.get("receiptId") or m.get("receiptAnchor") is not None):
                        return dict(m), True
                    # 先前为写前退避 deferred 或 rejected：原地更新为本次新尝试的 taskId 与 sending 状态
                    if task_id:
                        m["taskId"] = task_id
                    m["status"] = "sending"
                    m["deliveryState"] = "sending"
                    m["updatedAt"] = now
                    if route_policy is not None:
                        m["routePolicy"] = route_policy
                    conv["updatedAt"] = now
                    _atomic_write_json(_conv_file(conversation_id), conv)
                    return dict(m), False

        msg_id = f"msg-{uuid.uuid4().hex[:16]}"
        entry: dict[str, Any] = {
            "messageId": msg_id,
            "conversationId": conversation_id,
            "replyToMessageId": reply_to_message_id or None,
            "kind": kind,
            "taskId": task_id or None,
            "from": from_ep,
            "to": to_ep,
            "direction": f"{from_ep} -> {to_ep}",
            "fromAgent": fa,
            "fromSession": fs,
            "toAgent": ta,
            "toSession": ts,
            "createdAt": now,
            "updatedAt": now,
            "summary": disp_sum or "",
            "summaryFull": full_sum or disp_sum or "",
            "bodySha256": body_sha,
            "status": "sending",
            "deliveryState": "sending",
            "receiptVerified": False,
            "receiptDetail": "",
            "receiptAnchor": None,
            "wakeChannel": "",
        }
        if idempotency_key:
            entry["idempotencyKey"] = idempotency_key
        if route_policy is not None:
            entry["routePolicy"] = route_policy
        msgs.append(entry)
        if not conv.get("topic") and (full_sum or disp_sum):
            conv["topic"] = full_sum or disp_sum or ""
        conv["updatedAt"] = now
        _atomic_write_json(_conv_file(conversation_id), conv)
        return dict(entry), False


def append_message(
    conversation_id: str,
    *,
    from_agent: str,
    from_session: str,
    to_agent: str,
    to_session: str,
    body_text: str,
    kind: str = "message",
    reply_to_message_id: Optional[str] = None,
    task_id: Optional[str] = None,
    explicit_title: Optional[str] = None,
    receipt: Optional[dict[str, Any]] = None,
    route_policy: Optional[dict[str, Any]] = None,
    idempotency_key: Optional[str] = None,
    require_participant: bool = True,
) -> dict[str, Any]:
    """向已有对话追加一条消息；支持按 idempotencyKey 或同 task_id+task_wake 去重。"""
    now = int(time.time())
    disp_sum, full_sum = summary_mod.extract_work_summary(body_text, explicit_title=explicit_title)
    body_sha = protocol.digest((body_text or "").strip()) if (body_text or "").strip() else ""

    with _conv_lock(conversation_id):
        conv = _load_conv_unlocked(conversation_id)
        if require_participant:
            if not is_participant(conv, from_agent, from_session):
                raise PermissionError("conversation_access_denied")
            if not is_participant(conv, to_agent, to_session):
                raise PermissionError("conversation_target_not_participant")
        if reply_to_message_id:
            if not any(m.get("messageId") == reply_to_message_id for m in conv.get("messages") or []):
                raise ValueError("reply_target_not_in_conversation")

        msgs: list[dict[str, Any]] = conv.setdefault("messages", [])
        existing: Optional[dict[str, Any]] = None
        if idempotency_key:
            for m in msgs:
                if m.get("idempotencyKey") == idempotency_key:
                    existing = m
                    break
        elif kind == "task_wake" and task_id:
            for m in msgs:
                if m.get("kind") == "task_wake" and m.get("taskId") == task_id:
                    existing = m
                    break

        if existing is not None:
            if task_id and kind != "task_wake":
                existing["taskId"] = task_id
            if receipt:
                _apply_receipt_fields(existing, receipt, now)
            if route_policy is not None:
                existing["routePolicy"] = route_policy
            conv["updatedAt"] = now
            _atomic_write_json(_conv_file(conversation_id), conv)
            return dict(existing)

        msg_id = f"msg-{uuid.uuid4().hex[:16]}"
        fa = (from_agent or "").strip().lower()
        fs = (from_session or "").strip()
        ta = (to_agent or "").strip().lower()
        ts = (to_session or "").strip()
        from_ep = f"{fa}:{fs}"
        to_ep = f"{ta}:{ts}"
        entry: dict[str, Any] = {
            "messageId": msg_id,
            "conversationId": conversation_id,
            "replyToMessageId": reply_to_message_id or None,
            "kind": kind,
            "taskId": task_id or None,
            "from": from_ep,
            "to": to_ep,
            "direction": f"{from_ep} -> {to_ep}",
            "fromAgent": fa,
            "fromSession": fs,
            "toAgent": ta,
            "toSession": ts,
            "createdAt": now,
            "updatedAt": now,
            "summary": disp_sum or "",
            "summaryFull": full_sum or disp_sum or "",
            "bodySha256": body_sha,
            "status": "prepared" if kind == "task_dispatch" else "pending",
            "deliveryState": "pending",
            "receiptVerified": False,
            "receiptDetail": "",
            "receiptAnchor": None,
            "wakeChannel": "",
        }
        if idempotency_key:
            entry["idempotencyKey"] = idempotency_key
        if route_policy is not None:
            entry["routePolicy"] = route_policy
        if receipt:
            _apply_receipt_fields(entry, receipt, now)

        msgs.append(entry)
        if not conv.get("topic") and (full_sum or disp_sum):
            conv["topic"] = full_sum or disp_sum or ""
        conv["updatedAt"] = now
        _atomic_write_json(_conv_file(conversation_id), conv)
        return dict(entry)


def _apply_receipt_fields(entry: dict[str, Any], receipt: dict[str, Any], now: int) -> None:
    entry.update(adapters.readback_failure_fields(receipt))
    if receipt.get("taskId"):
        entry["taskId"] = str(receipt["taskId"])
    if receipt.get("status") is not None:
        entry["status"] = receipt["status"]
    if receipt.get("deliveryState") is not None:
        entry["deliveryState"] = receipt["deliveryState"]
    if receipt.get("receiptVerified") is not None:
        entry["receiptVerified"] = bool(receipt["receiptVerified"])
    if "submitObserved" in receipt and receipt.get("submitObserved") is not None:
        entry["submitObserved"] = bool(receipt["submitObserved"])
    if receipt.get("receiptDetail") is not None:
        entry["receiptDetail"] = str(receipt["receiptDetail"])
    if "receiptAnchor" in receipt:
        entry["receiptAnchor"] = receipt.get("receiptAnchor")
    if receipt.get("receiptMatchMode") is not None:
        entry["receiptMatchMode"] = str(receipt["receiptMatchMode"])
    if receipt.get("wakeChannel") is not None:
        entry["wakeChannel"] = str(receipt["wakeChannel"])
    if receipt.get("queueId"):
        entry["queueId"] = receipt["queueId"]
    if receipt.get("receiptId"):
        entry["receiptId"] = receipt["receiptId"]
    if receipt.get("routePolicy") is not None:
        entry["routePolicy"] = receipt["routePolicy"]
    if receipt.get("autoResendAllowed") is not None:
        entry["autoResendAllowed"] = bool(receipt["autoResendAllowed"])
    if receipt.get("guidance"):
        entry["guidance"] = str(receipt["guidance"])
    if receipt.get("coldStart") is not None:
        entry["coldStart"] = receipt["coldStart"]
    entry["updatedAt"] = now


def update_message_receipt(
    conversation_id: str,
    message_id: str,
    receipt: dict[str, Any],
) -> Optional[dict[str, Any]]:
    if not conversation_id or not message_id:
        return None
    if not CONV_ID_RE.fullmatch(conversation_id) or not MSG_ID_RE.fullmatch(message_id):
        return None
    now = int(time.time())
    with _conv_lock(conversation_id):
        if not _conv_file(conversation_id).is_file():
            return None
        conv = _load_conv_unlocked(conversation_id)
        for msg in conv.get("messages") or []:
            if isinstance(msg, dict) and msg.get("messageId") == message_id:
                _apply_receipt_fields(msg, receipt, now)
                conv["updatedAt"] = now
                _atomic_write_json(_conv_file(conversation_id), conv)
                return dict(msg)
    return None
