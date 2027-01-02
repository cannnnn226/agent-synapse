"""指定 OpenCode ID 的 run 只使用登记的原服务。目标投递与结果回传分开记账。"""
from __future__ import annotations

import math
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Optional

from . import bound_session as bound, config, opencode_watch as watch
from .acp_client import ProtocolRunResult
from .protocol import digest


def _allowed(policy: dict, cfg: dict) -> bool:
    return (policy["allowed"] and policy["effectiveMode"] in ("auto", "acp")
            and not (cfg.get("acpCommands") or {}).get("opencode"))


def plan(session: str, policy: dict, cfg: dict, cmd: Optional[list], cwd: Optional[str]) -> dict:
    """建单及执行前均核对。指定了独立执行器时不能替用户换成原服务。"""
    if not bound.valid_session(session):
        raise ValueError("invalid_session")
    if policy["requestedTransport"] != "auto" or cmd or not _allowed(policy, cfg):
        raise ValueError("session_resume_unsupported")
    reg = watch.registration(session)
    if cwd and Path(cwd).expanduser().resolve() != Path(reg["directory"]).expanduser().resolve():
        raise ValueError("bound_directory_mismatch")
    return {
        "targetSessionRoute": "bound_original_session", "targetBindingId": reg["bindingId"],
        "targetTerminalOutputVerified": False, "targetReceiptVerified": False,
        "targetAutoResendAllowed": False, "cwd": reg["directory"],
    }


def reject(issue: str, transport: str) -> dict:
    return {
        "status": "error", "event": "error", "transport": transport, "issue": issue, "executionIssue": issue,
        "deliveryState": "rejected", "receiptVerified": False, "receiptDetail": issue, "submitObserved": False,
        "autoResendAllowed": False, "targetReceiptVerified": False, "targetTerminalOutputVerified": False,
    }


def execute(task: dict[str, Any], active: Callable[[], bool], record: Callable[..., None]) -> ProtocolRunResult:
    session = task["targetSession"]
    timeout = float(task["timeout"])
    deadline = time.monotonic() + timeout

    def can_post() -> bool:
        cfg = config.load_config()
        current = config.evaluate_route_policy(
            "opencode", requested_transport=task["requestedTransport"], entry_kind="protocol_run", cfg=cfg,
        )
        return _allowed(current, cfg) and time.monotonic() < deadline and active()

    def check() -> None:
        if not math.isfinite(timeout) or time.monotonic() >= deadline:
            raise ValueError("bound_session_timeout")
        if not active():
            raise ValueError("cancelled")

    try:
        check()
        with bound.http_deadline(deadline):
            marker = f"[synapse:{task['task']}]\n\n"
            body = marker + task["prompt"]
            replay = "targetRequestId" in task
            base = task.get("targetBaseline") if replay else watch.baseline(session)
            if not isinstance(base, dict) or base.get("bindingId") != task["targetBindingId"]:
                raise ValueError("binding_revoked")
            turn = dict(task, marker=marker, sha256=digest(body), baseline=base)
            turn.pop("binding", None)
            request = watch.request_id(turn)
            check()
            if replay:
                # 在写入意图落盘后崩溃，哪怕账本缺失也只读，不能补投。
                if task["targetRequestId"] != request:
                    raise ValueError("bound_ledger_mismatch")
                receipt = bound.recheck_bound_delivery(
                    agent="opencode", session=session, request_id=request, message=body,
                )
                receipt["wakeChannel"] = "bound_original_session"
            else:
                record(targetRequestId=request, targetBaseline=base, targetDeliveryState="unknown")
                receipt = bound.deliver_to_bound_session(
                    {"callerAgent": "opencode", "callerSession": session, "task": request, "_boundBaseline": base},
                    body, can_post=can_post, verify_timeout=0,
                )
            record(targetDeliveryState=receipt["deliveryState"], targetMessageId=receipt.get("messageId"))
            check()
            turn["dispatchDelivery"] = watch.delivery_record(receipt, request, turn["sha256"])
            if not turn["dispatchDelivery"]:
                raise ValueError(receipt["receiptDetail"])
            while True:
                check()
                if "binding" not in turn:
                    try:
                        turn["binding"] = watch.bind(turn)
                    except ValueError as exc:
                        if str(exc) not in {"bound_dispatch_pending", "bound_history_unavailable",
                                            "bound_anchor_missing_or_ambiguous"}:
                            raise
                    else:
                        record(targetReceiptVerified=True, targetDeliveryState="delivered_verified")
                if "binding" in turn:
                    obs = watch.observe(turn)
                    if obs.kind == "stop":
                        check()
                        return ProtocolRunResult(True, "opencode_http", obs.text, session_id=session)
                    if obs.kind in {"error", "interrupted"}:
                        raise ValueError(obs.interruption_reason or obs.text or "bound_final_unverified")
                time.sleep(min(0.1, max(0, deadline - time.monotonic())))
    except (OSError, sqlite3.Error, ValueError) as exc:
        issue = str(exc) if isinstance(exc, ValueError) else "bound_history_unavailable"
        if time.monotonic() >= deadline:
            issue = "bound_session_timeout"
        return ProtocolRunResult(False, "opencode_http", "", session_id=session, stop_reason="", error=issue)
