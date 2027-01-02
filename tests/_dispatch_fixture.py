"""测试夹具辅助：模拟经 Synapse 真实投递 prepared 准备单时写入与生产一致的 dispatchDelivery 证明（无任何生产豁免）。"""
from __future__ import annotations

from typing import Any

from synapse import bus


def mark_fixture_dispatched(
    prep: dict[str, Any],
    raw_prompt: str,
    *,
    channel: str = "app_bg_skylight",
    send_id: str = "send-fixture00001",
) -> None:
    """调用生产 `_maybe_record_prepared_dispatch_delivery`，为夹具已写入的标记正文记录 Synapse 提交证明。"""
    target_agent = str(prep.get("targetAgent") or "")
    target_session = str(prep.get("targetSession") or "")
    if (not target_agent or not target_session) and isinstance(prep.get("to"), str) and ":" in prep["to"]:
        target_agent, target_session = prep["to"].split(":", 1)
    if not target_agent or not target_session:
        trec = bus.load_task(str(prep["task"]))
        target_agent = str(trec["targetAgent"])
        target_session = str(trec["targetSession"])
    full_text = str(prep["marker"]) + raw_prompt.strip()
    bus._maybe_record_prepared_dispatch_delivery(
        target_agent,
        target_session,
        full_text,
        send_id,
        {"submitObserved": True, "receiptVerified": True, "wakeChannel": channel, "receiptId": send_id},
    )
