"""显式绑定的 OpenCode 2.x 原会话。监听只读投递账本和原会话 HTTP 记录。"""
from __future__ import annotations

import json
import re
from http.client import HTTPException
from typing import Any

from . import bound_session as bound
from .protocol import Observation, digest


def _fingerprint(*parts: Any) -> str:
    return digest(json.dumps(parts, sort_keys=True, ensure_ascii=False))


def request_id(task: dict[str, Any]) -> str:
    # 提交后进程可能在写 dispatchDelivery 前退出。同任务下一次 send 只能命中原账本行。
    return "dispatch-" + _fingerprint(
        task["task"], task["callerAgent"], task["callerSession"], task["targetAgent"],
        task["targetSession"], task["sha256"], task["baseline"],
    )


def _registration(session: str) -> dict[str, Any]:
    reg = bound.get_binding("opencode", session, include_revoked=True)
    if not reg:
        raise ValueError("binding_not_found")
    if reg.get("revokedAt") is not None or not reg.get("bindingId"):
        raise ValueError("binding_revoked")
    if (reg.get("session") != session or reg.get("agent") != "opencode"
            or reg.get("protocol") != "opencode_http" or not reg.get("serverInstanceId")
            or not reg.get("projectId") or not reg.get("directory") or not reg.get("serverUrl")):
        raise ValueError("session_identity_mismatch")
    return reg


def _verify(client: bound.OpenCodeOriginalSession, reg: dict[str, Any]) -> None:
    if not client.ready():
        raise ValueError("owner_process_not_alive")
    if not client.bound():
        raise ValueError("session_identity_mismatch")
    if _registration(client.target.session) != reg:
        raise ValueError("binding_revoked")


def baseline(session: str) -> dict[str, Any]:
    reg = _registration(session)
    client = bound.bound_client(reg)
    try:
        _verify(client, reg)
        inbox = client.api(client.route + "/inbox", None)
        rows = client.api(client.route + "/message", None)
        result = client.dispatch_baseline(reg, inbox, rows)
        _verify(client, reg)
        if client.session_created != result["sessionCreated"]:
            raise ValueError("session_identity_mismatch")
        return result
    except (OSError, HTTPException, json.JSONDecodeError) as exc:
        raise ValueError("bound_history_unavailable") from exc


def pending_attempt(delivery: Any) -> bool:
    """回包丢失只能授权只读复核，不能当作服务已收录。"""
    return (
        isinstance(delivery, dict) and delivery.get("via") == "bound_original_session"
        and delivery.get("postAttempted") is True and delivery.get("deliveryState") == "unknown"
    )


def delivery_record(receipt: dict[str, Any], request: str, body_sha: str) -> dict[str, Any]:
    """对话另有 messageId。在释放投递锁前保存服务端原始 ID 和回包状态。"""
    state = receipt.get("deliveryState")
    if (receipt.get("wakeChannel") != "bound_original_session" or receipt.get("requestId") != request
            or not receipt.get("messageId") or not receipt.get("bindingId")
            or not (state in ("delivered_verified", "queued") or (state == "unknown" and receipt.get("postAttempted")))):
        return {}
    return {
        "via": receipt["wakeChannel"], "receiptId": request, "bindingId": receipt["bindingId"],
        "receiptAnchor": receipt["messageId"], "expectedSha256": body_sha,
        "postAttempted": receipt.get("postAttempted") is True,
        "submitObserved": state != "unknown", "deliveryState": state,
        "receiptVerified": receipt.get("receiptVerified") is True,
    }


def _timestamp(row: dict[str, Any], key: str = "created") -> int:
    times = row.get("time")
    val = times.get(key) if isinstance(times, dict) else None
    if type(val) is not int or val <= 0:
        raise ValueError("bound_invalid_timestamp")
    return val


def _check_scope(row: dict[str, Any], target: bound.BoundTarget, anchor: str = "") -> None:
    location = row.get("location")
    if isinstance(location, dict) and location.get("directory", target.directory) != target.directory:
        raise ValueError("bound_message_scope_mismatch")
    for keys, value in (
        (("sessionID", "sessionId", "session_id"), target.session),
        (("projectID", "projectId", "project_id"), target.project),
        (("directory",), target.directory),
        (("parentID", "parentId", "parent_id", "parentMessageID", "parentMessageId"), anchor),
    ):
        if any(key in row and row[key] != value for key in keys):
            raise ValueError("bound_message_scope_mismatch")


def _authority(task: dict[str, Any]) -> tuple[bound.OpenCodeOriginalSession, dict, str]:
    """必须同时有本次 send 记录、匹配的账本行、原服务唯一实收及 prepare 的空闲边界。"""
    session = task["targetSession"]
    marker = f"[synapse:{task['task']}]\n\n"
    base = task.get("baseline")
    delivery = task.get("dispatchDelivery")
    if (task.get("targetAgent") != "opencode" or task.get("marker") != marker
            or not isinstance(base, dict) or not isinstance(delivery, dict)
            or delivery.get("via") != "bound_original_session"
            or delivery.get("receiptId") != request_id(task)
            or delivery.get("expectedSha256") != task.get("sha256")
            or delivery.get("bindingId") != base.get("bindingId")
            or not (
                pending_attempt(delivery)
                or (delivery.get("submitObserved") is True and delivery.get("deliveryState") == "queued")
                or (delivery.get("submitObserved") is True and delivery.get("deliveryState") == "delivered_verified"
                    and delivery.get("receiptVerified") is True)
            )):
        raise ValueError("bound_dispatch_unverified")
    reg = _registration(session)
    if reg["bindingId"] != base.get("bindingId"):
        raise ValueError("binding_revoked")
    client = bound.bound_client(reg)
    state, mid = client.lookup(delivery["receiptId"], task["sha256"])
    if (state != "reserved" or not mid or delivery.get("receiptAnchor") != mid
            or client.target_digest() != base.get("targetSha256")):
        raise ValueError("bound_ledger_mismatch")
    return client, reg, mid


def storage_ready(task: dict[str, Any]) -> tuple[bool, str]:
    # 诊断入口只读本地证据。真正读取时仍必须前后核验服务归属。
    try:
        client, _, _ = _authority(task)
        return (True, "ready") if client.ready() else (False, "owner_process_not_alive")
    except ValueError as exc:
        return False, str(exc)


def _read(task: dict[str, Any]) -> tuple[dict[str, Any], list, bound.OpenCodeOriginalSession, dict]:
    client, reg, mid = _authority(task)
    base, marker = task["baseline"], task["marker"]
    _verify(client, reg)
    if client.session_created != base.get("sessionCreated"):
        raise ValueError("session_identity_mismatch")
    rows = client.api(client.route + "/message", None)
    inbox = client.api(client.route + "/inbox", None)
    if not isinstance(rows, list) or not isinstance(inbox, list):
        raise ValueError("bound_history_unavailable")
    if any(not isinstance(m, dict) or m.get("id") == mid or marker.strip() in str(m) for m in inbox):
        raise ValueError("bound_dispatch_pending")
    ids = [m.get("id") for m in rows if isinstance(m, dict)]
    if (len(ids) != len(rows) or not all(isinstance(i, str) and i for i in ids)
            or len(set(ids)) != len(ids) or mid not in ids):
        raise ValueError("bound_anchor_missing_or_ambiguous")
    idx = ids.index(mid)
    user = rows[idx]
    _check_scope(user, client.target)
    text = user.get("text")
    if (user.get("type") != "user" or not isinstance(text, str) or not text.startswith(marker)
            or digest(text) != task["sha256"]
            or any(m["id"] != mid and m.get("type") == "user" and marker.strip() in str(m.get("text")) for m in rows)):
        raise ValueError("bound_anchor_mismatch")
    # 列表按时间倒序。拒绝穿过缺页、替换的历史或 prepare 和投递之间插入的请求。
    if client.dispatch_baseline(reg, [], rows[idx + 1:]) != base:
        raise ValueError("bound_history_changed")
    created = _timestamp(user)
    if idx + 1 < len(rows) and created <= _timestamp(rows[idx + 1]):
        raise ValueError("bound_history_changed")
    if inbox and not any(m.get("type") == "idle" for m in rows[:idx]):
        raise ValueError("bound_request_interrupted")
    if client.api(f"{client.route}/message/{mid}", None) != user:
        raise ValueError("bound_anchor_mismatch")
    binding = {"anchor": mid, "created": created, "bindingId": reg["bindingId"], "requestId": request_id(task)}
    return binding, rows[:idx][::-1], client, reg


def _finish_read(client: bound.OpenCodeOriginalSession, reg: dict, base: dict) -> None:
    _verify(client, reg)
    if client.session_created != base.get("sessionCreated"):
        raise ValueError("session_identity_mismatch")


def bind(task: dict[str, Any]) -> dict[str, Any]:
    try:
        binding, _, client, reg = _read(task)
        _finish_read(client, reg, task["baseline"])
    except (OSError, HTTPException, json.JSONDecodeError) as exc:
        raise ValueError("bound_history_unavailable") from exc
    task["dispatchDelivery"].update(deliveryState="delivered_verified", receiptVerified=True, submitObserved=True)
    return binding


def _turn(binding: dict, rows: list, client: bound.OpenCodeOriginalSession) -> Observation:
    # 2.5.1 的列表没有 parentID。只接受本轮连续的 assistant 步骤和紧随完整终答的 idle；
    # 有父消息标识时仍逐条核对。成功边界之后的输入属于下一轮。
    anchor, last = binding["anchor"], binding["created"]
    final = None
    text = ""
    for index, row in enumerate(rows):
        _check_scope(row, client.target, anchor)
        created = _timestamp(row)
        if created < last:
            raise ValueError("bound_history_changed")
        last = created
        kind = row.get("type")
        if kind == "user":
            raise ValueError("bound_request_interrupted")
        cancelled = ("cancelled", "canceled", "aborted", "interrupted")
        failure = row.get("error")
        if (kind in cancelled or row.get("outcome") in cancelled or row.get("finish") in cancelled
                or (isinstance(failure, dict) and failure.get("name") == "MessageAbortedError")):
            raise ValueError("bound_request_cancelled")
        if (kind == "error" or failure is not None or row.get("outcome") == "failed"
                or row.get("finish") == "error"):
            return Observation("error", last, "opencode_request_failed")
        if kind == "idle":
            if index + 1 < len(rows) and rows[index + 1].get("type") != "user":
                raise ValueError("bound_ambiguous_turn")
            if row.get("outcome") != "succeeded" or not final or not text.strip():
                raise ValueError("bound_final_unverified")
            fid = final["id"]
            if (not re.fullmatch(r"msg_[A-Za-z0-9]+", fid)
                    or client.api(f"{client.route}/message/{fid}", None) != final):
                raise ValueError("bound_final_mismatch")
            proof = _fingerprint(binding, fid, final["time"], row["id"], last, digest(text))
            return Observation("stop", last, text, callback_sha256=proof)
        if kind != "assistant" or final:
            raise ValueError("bound_ambiguous_turn")
        if row.get("finish") is None or row["time"].get("completed") is None:
            if row is rows[-1]:
                return Observation("working", last)
            raise ValueError("bound_incomplete_step")
        completed = _timestamp(row, "completed")
        if completed < last:
            raise ValueError("bound_invalid_timestamp")
        last = completed
        if row["finish"] in ("tool-calls", "tool_calls"):
            continue
        if row["finish"] != "stop" or row.get("rawFinish") in ("error", "length", "tool-calls", "cancelled"):
            return Observation("error", last, "opencode_incomplete_reply")
        content = row.get("content")
        if (not isinstance(content, list)
                or any(not isinstance(p, dict) or p.get("type") not in ("reasoning", "text")
                       or p.get("ignored") or p.get("synthetic") for p in content)):
            raise ValueError("bound_final_unverified")
        parts = [p.get("text") for p in content if p["type"] == "text"]
        if not all(isinstance(part, str) for part in parts):
            raise ValueError("bound_final_unverified")
        text = "".join(parts)
        final = row
    return Observation("working" if rows else "pending", last)


def observe(task: dict[str, Any]) -> Observation:
    try:
        binding, rows, client, reg = _read(task)
        if task.get("binding") != binding:
            raise ValueError("bound_anchor_changed")
        obs = _turn(binding, rows, client)
        _finish_read(client, reg, task["baseline"])
        if task.get("event") == "stop" and (
            obs.kind != "stop" or obs.callback_sha256 != task.get("callbackSha256")
            or digest(obs.text) != task.get("replySha256")
        ):
            raise ValueError("bound_final_changed")
        return obs
    except (OSError, HTTPException, json.JSONDecodeError):
        return Observation("waiting_target", 0, "bound_history_unavailable")
    except ValueError as exc:
        return Observation("interrupted", 0, interruption_reason=str(exc))
