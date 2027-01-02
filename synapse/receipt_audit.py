"""历史派单与单向消息实收只读归因审计工具（严禁补签、重发、改记录、二次撤回或接管外部消息）。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from pathlib import Path
from typing import Any, Optional

from . import adapters, agy_sidecar, protocol, receipt as receipt_mod

_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)


def _load_json(path: Path) -> Optional[dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _diagnostic_raw_post_position_scan(
    agent: str,
    baseline: dict[str, Any],
    expected_sha: str,
    *,
    composer_channel: bool = False,
) -> Optional[dict[str, Any]]:
    """纯诊断用途：在忽略 storeId 漂移下查看目标文件位置之后是否存在同文哈希。
    严禁据此追认实收或补签，仅用于区分「执行侧曾出现同文但缺本方/跨重启证据」与「零命中」。"""
    b = baseline.get("baseline") if isinstance(baseline.get("baseline"), dict) else None
    if not b or not expected_sha:
        return None
    if agent == "agy":
        tpath = Path(str(b.get("transcript") or ""))
        if not tpath.is_file():
            return {"agent": "agy", "fileExists": False, "shaHits": []}
        step0 = int(b.get("step", -1))
        hits: list[int] = []
        with tpath.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                st = obj.get("step_index")
                if not isinstance(st, int) or st <= step0 or obj.get("type") != "USER_INPUT":
                    continue
                raw_c = str(obj.get("content") or "")
                m = _USER_REQUEST_RE.search(raw_c)
                body = m.group(1) if m else raw_c
                h = hashlib.sha256(receipt_mod.normalize_message_body(body).encode("utf-8")).hexdigest()
                if h == expected_sha:
                    hits.append(st)
        return {"agent": "agy", "fileExists": True, "afterStep": step0, "shaHits": hits}
    if agent == "codex":
        rpath = Path(str(b.get("rollout") or ""))
        if not rpath.is_file():
            return {"agent": "codex", "fileExists": False, "shaHits": []}
        ln0 = int(b.get("line", 0))
        try:
            hits = list(receipt_mod.codex_message_matches(
                adapters.CodexTargetAdapter._read_lines(rpath), str(baseline.get("session") or ""),
                ln0, expected_sha, composer_channel=composer_channel,
            ))
        except (OSError, ValueError):
            return None
        return {"agent": "codex", "fileExists": True, "afterLine": ln0, "shaHits": hits}
    return None


def _inspect_submit_proofs(tdir: Path, expected_sha: str) -> list[dict[str, Any]]:
    if not tdir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for pf in sorted(tdir.glob("submit-proof-*.json")):
        try:
            info = pf.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600):
                continue
        except OSError:
            continue
        po = _load_json(pf)
        if not po:
            out.append({"file": pf.name, "valid": False, "reason": "corrupt"})
            continue
        p_sha = str(po.get("expectedSha256") or "").lower()
        detail = po.get("submitDetail")
        valid = bool(
            po.get("submitObserved") is True and expected_sha and p_sha == expected_sha.lower()
            and isinstance(detail, str)
            and (detail in adapters._PROVEN_CLEARED_BG_DETAILS or detail in adapters._VALID_VERIFIED_BG_DETAILS)
            and po.get("transport") != adapters.AGY_SIDECAR and "sidecarRequest" not in po
            and pf.name == f"submit-proof-{po.get('attemptId')}.json"
        )
        out.append({
            "file": pf.name,
            "valid": valid,
            "submitObserved": po.get("submitObserved"),
            "submitDetail": po.get("submitDetail"),
            "transport": po.get("transport"),
            "shaMatches": (p_sha == expected_sha.lower()) if expected_sha else None,
        })
    return out


def _audit_sidecar(folder: Path, task: dict, saved: dict, *, dispatch: bool,
                   sha_counts: dict[str, int]) -> dict[str, Any]:
    """以实际投递方向复核，不拿任务执行结果或另一方向的实收替代当前归属。"""
    send = folder.name.startswith("send-")
    ref = task.get("dispatchDelivery") if dispatch else task
    if not isinstance(ref, dict):
        ref = task
    sid = task.get("targetSession" if dispatch or send else "callerSession")
    sha = str(ref.get("expectedSha256") or "")
    baseline = ref.get("receiptBaseline") or task.get("receiptBaseline")
    available = isinstance(baseline, dict) and baseline.get("available") is True
    proof = agy_sidecar.verified_record_submission(folder, task, saved=saved, dispatch=dispatch)
    scan = None
    if available and isinstance(sid, str) and sid and sha:
        scan = receipt_mod.find_authoritative_matches(
            "agy", sid, baseline, "", adapters, expected_sha=sha, composer_channel=False,
        )
    shared = sha_counts.get(sha, 1)
    attribution = "insufficient_evidence_unverifiable"
    if not proof:
        reason = "sidecar_submission_unproven"
    elif shared != 1 or not scan or not agy_sidecar.verified_anchor(folder.parent.parent, proof, ref, scan):
        reason = "sidecar_anchor_unverified_or_contested"
    elif ref.get("receiptVerified") is True:
        attribution = "confirmed_delivered"
        reason = "sidecar_accepted_unique_owned_anchor"
    elif ref.get("deliveryState") == "submitted_unconfirmed":
        attribution = "verifiable_delivered_readonly"
        reason = "sidecar_accepted_unique_uncontested_anchor"
    else:
        reason = "sidecar_inconsistent_delivery_state"
    return {
        "channelRole": "task_dispatch_to_target" if dispatch else ("one_way_send" if send else "task_wake_to_caller"),
        "deliveryState": ref.get("deliveryState"),
        "deliveryAttribution": attribution,
        "basis": [reason],
        "evidence": {
            "channel": adapters.AGY_SIDECAR, "composerChannel": False,
            "taskSubmitObserved": task.get("submitObserved"), "receiptSubmitObserved": ref.get("submitObserved"),
            "validSubmitProofFiles": [Path(ref["submitProofFile"]).name] if proof else [],
            "hasBaseline": available, "hasStoreFingerprint": bool(available and baseline.get("storeFingerprint")),
            "baselineStoreId": baseline.get("storeId") if available else None,
            "authoritativeScan": scan, "sharedShaRecordCount": shared, "expectedSha256Prefix": sha[:12],
        },
        "canBackSign": False,
    }


def audit_single_record(
    record_id: str,
    *,
    synapse_home: Path,
    conversation_messages: Optional[list[dict[str, Any]]] = None,
    shared_sha_counts: Optional[dict[str, int]] = None,
) -> dict[str, Any]:
    """纯只读归因单条派单或单向记录：严格区分执行结果与消息实收，无充分本方证明与可信基线绝不追认。"""
    tdir = synapse_home.resolve() / "dispatches" / record_id
    td = _load_json(tdir / "task.json")
    rd = _load_json(tdir / "receipt.json")
    retract_claim = (synapse_home / "retract-claims" / f"{record_id}.json").is_file()
    retract_retry = (synapse_home / "retract-claims" / f"{record_id}.focus-retry.json").is_file()

    conv_msgs = [
        {
            "messageId": m.get("messageId"),
            "kind": m.get("kind"),
            "from": m.get("from"),
            "to": m.get("to"),
            "status": m.get("status"),
            **adapters.readback_failure_fields(m),
        }
        for m in (conversation_messages or [])
    ]

    if td is None and rd is None:
        return {
            "recordId": record_id,
            "existsOnDisk": False,
            "executionState": "unknown_record_missing",
            "deliveryAttribution": "insufficient_evidence_unverifiable",
            "basis": ["本地 dispatches/<id> 记录已清理或缺失，仅对话时间线残存摘要，无法独立证实本方提交与权威实收"],
            "conversationMessages": conv_msgs,
            "canBackSign": False,
        }

    t = td or {}
    r = rd or {}
    is_send = record_id.startswith("send-")
    ev = t.get("event")
    st = t.get("status")
    dstate = t.get("deliveryState")

    # 1) 区分任务执行态（与消息投递实收完全独立）
    if is_send:
        exec_state = "not_applicable_one_way_message"
    elif ev in {"stop", "done"} or st == "done":
        exec_state = f"execution_completed:{ev or st}"
    elif ev == "interrupted" or st == "interrupted":
        exec_state = "execution_interrupted"
    elif ev == "cancelled" or st == "cancelled":
        exec_state = "execution_cancelled"
    elif st == "unsubmitted_residue":
        exec_state = "execution_not_started_dispatch_unsubmitted"
    else:
        exec_state = f"execution_unconfirmed:{st or 'unknown'}"

    # 2) 判断本条审计对应的投递通道（普通派单/单向为 target，已完成任务的回传为 caller）
    is_task_wake = (not is_send and (ev in {"stop", "error", "interrupted"} or t.get("deliveryKind") == "result")
                    and isinstance(t.get("lastWakeMessage"), str) and bool(t.get("lastWakeMessage")))
    dd = t.get("dispatchDelivery")
    sidecar_dispatch = isinstance(dd, dict) and dd.get("via") == adapters.AGY_SIDECAR
    dispatch_audit = None
    if sidecar_dispatch:
        dispatch_audit = _audit_sidecar(tdir, t, r, dispatch=True, sha_counts=shared_sha_counts or {})
    sidecar_current = adapters.AGY_SIDECAR in (r.get("wakeChannel"), t.get("wakeChannel"))
    inline = dstate == "returned_inline" or t.get("inlineReturned") is True
    if inline and dispatch_audit:
        return {
            "recordId": record_id, "existsOnDisk": True, "status": st, "executionState": exec_state,
            "channelRole": "task_inline_to_caller", "deliveryState": dstate,
            "deliveryAttribution": "returned_inline_no_desktop_wake", "basis": ["returned_inline"],
            "evidence": {"desktopWake": False}, "dispatchAudit": dispatch_audit,
            "conversationMessages": conv_msgs, "canBackSign": False,
        }
    if not inline and ((sidecar_dispatch and not is_task_wake) or (sidecar_current and dstate != "deferred")):
        forward = not (is_send or is_task_wake)
        current = dispatch_audit if forward and dispatch_audit else _audit_sidecar(
            tdir, t, r, dispatch=forward, sha_counts=shared_sha_counts or {},
        )
        return {
            "recordId": record_id, "existsOnDisk": True, "status": st, "executionState": exec_state,
            "taskDeliveryState": dstate, "detail": t.get("detail"), "receiptDetail": t.get("receiptDetail"),
            "conversationMessages": conv_msgs, **current,
            **({"dispatchAudit": dispatch_audit} if dispatch_audit and not forward else {}),
        }
    if is_task_wake:
        scan_agent = str(t.get("callerAgent") or "")
        scan_sess = str(t.get("callerSession") or "")
        expected_sha = protocol.digest(receipt_mod.normalize_message_body(str(t["lastWakeMessage"])))
        channel_role = "task_wake_to_caller"
    else:
        scan_agent = str(r.get("agent") or t.get("targetAgent") or "")
        scan_sess = str(r.get("session") or t.get("targetSession") or "")
        expected_sha = str(r.get("expectedSha256") or t.get("expectedSha256") or t.get("sha256") or "").lower()
        channel_role = "one_way_send" if is_send else "task_dispatch_to_target"

    baseline = r.get("receiptBaseline") if isinstance(r.get("receiptBaseline"), dict) else t.get("receiptBaseline")
    has_baseline = isinstance(baseline, dict) and bool(baseline.get("available"))
    has_fingerprint = bool(has_baseline and isinstance(baseline.get("storeFingerprint"), dict))
    channel = ((dd.get("via") if isinstance(dd, dict) and not is_task_wake else None)
               or r.get("wakeChannel") or t.get("wakeChannel") or t.get("resolvedWakeMode") or "")
    composer_channel = channel in ("app", "app_bg_zero_focus", "app_bg_skylight", "app_gentle_flash")
    if scan_agent == "codex":
        # 不遍历历史尝试挑同文证明。旧记录缺少绑定信息时只展示目标侧扫描结果。
        path, attempt = receipt_mod.codex_proof_binding(tdir, t, r)
        proof = receipt_mod.verified_codex_submit_proof(adapters, path, attempt, expected_sha)
        proofs = [{"file": Path(path).name, "valid": True}] if path and proof else []
        if not channel and proof:
            composer_channel = True
    else:
        proofs = _inspect_submit_proofs(tdir, expected_sha) if composer_channel or not channel else []
        if any(src.get(k) for src in (t, r) for k in ("submitProofFile", "lastInFlightAttemptId")):
            path, attempt = receipt_mod.codex_proof_binding(tdir, t, r)
            proofs = [p for p in proofs if path and attempt
                      and p["file"] == Path(path).name == f"submit-proof-{attempt}.json"]
        elif len(proofs) != 1:
            proofs = []
    has_valid_proof_file = any(p.get("valid") is True for p in proofs)
    t_sub = t.get("submitObserved")
    r_sub = r.get("submitObserved")
    own_submit_proven = has_valid_proof_file
    explicitly_not_submitted = (t_sub is False and r_sub is not True and not has_valid_proof_file) or (
        r_sub is False and t_sub is not True and not has_valid_proof_file
    )

    auth_scan: Optional[dict[str, Any]] = None
    if has_baseline and scan_agent and scan_sess and expected_sha:
        try:
            auth_scan = receipt_mod.find_authoritative_matches(
                scan_agent,
                scan_sess,
                baseline,
                "",
                adapters,
                expected_sha=expected_sha,
                composer_channel=composer_channel,
            )
        except Exception as exc:
            auth_scan = {"available": False, "count": 0, "reason": f"scan_error:{type(exc).__name__}"}

    if scan_agent == "codex" and auth_scan and auth_scan.get("available") and not auth_scan.get("reason"):
        # 权威扫描已核对完整 rollout，无须为了同一诊断再读一次长会话。
        diag_raw = {
            "agent": "codex", "fileExists": True, "afterLine": baseline["baseline"].get("line", 0),
            "shaHits": auth_scan["anchors"],
        }
    else:
        diag_raw = _diagnostic_raw_post_position_scan(
            scan_agent, baseline, expected_sha, composer_channel=composer_channel,
        ) if (has_baseline and scan_agent and expected_sha) else None
    sha_duplicate_records = int((shared_sha_counts or {}).get(expected_sha, 1)) if expected_sha else 1
    codex_conflict = False
    if scan_agent == "codex" and own_submit_proven and auth_scan and auth_scan.get("count") == 1:
        claim_id = str(t.get("lastInFlightClaimId") or record_id)
        codex_conflict = not (
            composer_channel and has_fingerprint and baseline.get("storeId")
            and receipt_mod.codex_anchor_uncontested(
                synapse_home, claim_id, scan_sess, expected_sha, baseline, auth_scan,
            )
        )

    basis: list[str] = []
    if dstate == "returned_inline" or t.get("inlineReturned") is True:
        attribution = "returned_inline_no_desktop_wake"
        basis.append("该任务经原请求内联直返（returnVia=auto/inline），未经过桌面输入框回传")
    elif st == "cancelled" or ev == "cancelled":
        attribution = "cancelled_no_delivery"
        basis.append("任务已取消，无实收要求")
    elif st == "interrupted" and not is_task_wake:
        attribution = "interrupted_no_wake_delivery"
        basis.append("任务在执行阶段被用户中断（user_interrupted），未产生完成回传")
    elif (t.get("receiptVerified") is True and dstate == "delivered_verified" and own_submit_proven
          and not codex_conflict and has_fingerprint and auth_scan and auth_scan.get("available") is True
          and auth_scan.get("count") == 1 and auth_scan.get("anchors") == [t.get("receiptAnchor")]
          and sha_duplicate_records == 1):
        attribution = "confirmed_delivered"
        basis.append(f"磁盘已核实 delivered_verified，权威锚点={t.get('receiptAnchor')}，matchMode={t.get('receiptMatchMode')}")
    elif dstate == "deferred" and not has_baseline:
        attribution = "confirmed_unsubmitted"
        basis.append(f"写前安全退避（status={st}，deliveryState=deferred，无投递基线，零发送）")
    elif st == "unsubmitted_residue" or dstate == "unsubmitted_residue":
        auth_cnt = int((auth_scan or {}).get("count") or 0)
        if auth_scan and auth_scan.get("available") and auth_cnt == 0 and not own_submit_proven:
            attribution = "confirmed_unsubmitted"
            basis.append(f"明确写中残文中止（detail={t.get('detail')}），submitObserved=false，无提交证明，权威基线后匹配数为 0")
            if retract_claim:
                basis.append("已存在一次性规范撤回租约记录（retract-claims）")
        elif auth_scan and not auth_scan.get("available"):
            attribution = "confirmed_unsubmitted" if (explicitly_not_submitted and diag_raw and len(diag_raw.get("shaHits") or []) == 0) else "insufficient_evidence_unverifiable"
            basis.append(f"记录标明 unsubmitted_residue（detail={t.get('detail')}，submitObserved=false），但旧基线不可信（{auth_scan.get('reason')}）")
        else:
            attribution = "insufficient_evidence_unverifiable"
            basis.append("残文状态与权威扫描结果存在冲突，按保守口径拒认")
    elif (
        own_submit_proven
        and dstate != "delivered_verified"
        and has_fingerprint
        and not codex_conflict
        and auth_scan
        and auth_scan.get("available") is True
        and int(auth_scan.get("count") or 0) == 1
        and sha_duplicate_records == 1
    ):
        attribution = "verifiable_delivered_readonly"
        basis.append(
            f"具备完整三元证据：本方 0600 提交证明有效 + 可信存储基线（storeId={baseline.get('storeId')}）+ 目标权威存储唯一新增精确匹配（anchor={auth_scan.get('anchors')}）；原单仅因当时确认超时停留在 {t.get('receiptDetail')}，只读可证实、绝不补签篡改历史"
        )
    elif explicitly_not_submitted and not (scan_agent == "codex" and dstate == "submitted_unconfirmed") and (
        (auth_scan and auth_scan.get("available") and int(auth_scan.get("count") or 0) == 0)
        or (diag_raw is not None and len(diag_raw.get("shaHits") or []) == 0)
    ):
        attribution = "confirmed_unsubmitted"
        basis.append(f"驱动明确 submitObserved=false（detail={t.get('detail')}），无本方提交证明，目标存储后续零同文命中")
        if auth_scan and not auth_scan.get("available"):
            basis.append(f"注：历史基线亦因 {auth_scan.get('reason')} 无法跨重启校验")
    else:
        attribution = "insufficient_evidence_unverifiable"
        if codex_conflict:
            basis.append("codex_channel_baseline_or_claim_unverified")
        if not own_submit_proven:
            basis.append(f"缺少本方 0600 提交归属证明（task.submitObserved={t_sub}，receipt.submitObserved={r_sub}，submitProofs={len(proofs)}）")
        if not has_baseline:
            basis.append("缺少可用收据基线")
        elif auth_scan and not auth_scan.get("available"):
            basis.append(f"基线无法跨重启校验：{auth_scan.get('reason')}（hasStoreFingerprint={has_fingerprint}，storeId={baseline.get('storeId')}）")
        if sha_duplicate_records > 1:
            basis.append(f"同对话内存在 {sha_duplicate_records} 条共享相同 expectedSha256 的历史记录，严禁按同文归属到单一记录")
        if diag_raw and diag_raw.get("shaHits"):
            basis.append(
                f"仅诊断参考：忽略存储指纹后原始文件在位置 {diag_raw.get('shaHits')} 见同文，但因缺本方提交证明或跨重启基线不可信，严格区分「目标可能曾执行/收到外部同文」与「Synapse 本单可证实实收」，绝不追认或补签"
            )

    return {
        "recordId": record_id,
        "existsOnDisk": True,
        "channelRole": channel_role,
        "status": st,
        "deliveryState": dstate,
        "detail": t.get("detail"),
        "receiptDetail": t.get("receiptDetail"),
        **(adapters.readback_failure_fields(t) or adapters.readback_failure_fields(r)),
        "executionState": exec_state,
        "deliveryAttribution": attribution,
        "basis": basis,
        "evidence": {
            "taskSubmitObserved": t_sub,
            "receiptSubmitObserved": r_sub,
            "validSubmitProofFiles": [p["file"] for p in proofs if p.get("valid")],
            "hasBaseline": has_baseline,
            "hasStoreFingerprint": has_fingerprint,
            "baselineStoreId": baseline.get("storeId") if has_baseline else None,
            "authoritativeScan": auth_scan,
            "diagnosticRawPostPositionScan": diag_raw,
            "retractClaimExists": retract_claim,
            "retractFocusRetryExists": retract_retry,
            "sharedShaRecordCount": sha_duplicate_records,
            "expectedSha256Prefix": expected_sha[:12] if expected_sha else "",
        },
        "conversationMessages": conv_msgs,
        **({"dispatchAudit": dispatch_audit} if dispatch_audit else {}),
        "canBackSign": False,
    }


def audit_records(
    *,
    synapse_home: Optional[Path] = None,
    conversation_id: Optional[str] = None,
    record_ids: Optional[list[str]] = None,
    only_unconfirmed: bool = False,
) -> dict[str, Any]:
    """批量只读审计历史记录，返回分类汇总与逐单证据（零写盘、零补签、零重发）。"""
    home = synapse_home or Path(os.environ.get("SYNAPSE_HOME") or Path.home() / ".agent-synapse").expanduser().resolve()
    conv_map: dict[str, list[dict[str, Any]]] = {}
    ordered_ids: list[str] = []
    seen: set[str] = set()

    if conversation_id:
        cfile = home / "conversations" / f"{conversation_id}.json"
        cobj = _load_json(cfile)
        if not cobj:
            return {"ok": False, "readOnly": True, "error": "conversation_not_found", "conversationId": conversation_id, "records": []}
        for m in cobj.get("messages") or []:
            if not isinstance(m, dict):
                continue
            tid = str(m.get("taskId") or "").strip()
            if not tid:
                continue
            conv_map.setdefault(tid, []).append(m)
            if tid not in seen:
                seen.add(tid)
                ordered_ids.append(tid)

    if record_ids:
        for rid in record_ids:
            clean = str(rid or "").strip()
            if clean and clean not in seen:
                seen.add(clean)
                ordered_ids.append(clean)

    if not ordered_ids:
        disp = home / "dispatches"
        if disp.is_dir():
            for sub in sorted(disp.iterdir()):
                if sub.is_dir() and (sub / "task.json").is_file():
                    ordered_ids.append(sub.name)

    # 预统计同批记录的 expectedSha256 重复次数，用于拦截两条失败单争抢同一条原始消息
    sha_counts: dict[str, int] = {}
    for rid in ordered_ids:
        tdir = home / "dispatches" / rid
        td = _load_json(tdir / "task.json") or {}
        rd = _load_json(tdir / "receipt.json") or {}
        is_wake = (not rid.startswith("send-")) and bool(td.get("event") in {"stop", "error", "interrupted"}) and isinstance(td.get("lastWakeMessage"), str) and bool(td.get("lastWakeMessage"))
        if is_wake:
            sha = protocol.digest(receipt_mod.normalize_message_body(str(td["lastWakeMessage"]))).lower()
        else:
            sha = str(rd.get("expectedSha256") or td.get("expectedSha256") or td.get("sha256") or "").lower()
        if sha:
            sha_counts[sha] = sha_counts.get(sha, 0) + 1

    records: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for rid in ordered_ids:
        item = audit_single_record(
            rid,
            synapse_home=home,
            conversation_messages=conv_map.get(rid),
            shared_sha_counts=sha_counts,
        )
        attr = item["deliveryAttribution"]
        unresolved_dispatch = item.get("dispatchAudit", {}).get("deliveryAttribution") == "insufficient_evidence_unverifiable"
        if (only_unconfirmed and not unresolved_dispatch
                and attr in {"confirmed_delivered", "returned_inline_no_desktop_wake", "cancelled_no_delivery"}):
            continue
        counts[attr] = counts.get(attr, 0) + 1
        records.append(item)

    return {
        "ok": True,
        "readOnly": True,
        "conversationId": conversation_id,
        "totalAudited": len(records),
        "countsByAttribution": counts,
        "records": records,
    }
