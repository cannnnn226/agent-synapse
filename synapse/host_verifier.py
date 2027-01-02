"""真实宿主生产投递证据只读验证器（严格区分 passed / failed / blocked / not_run，零写盘、零桌面操作、零发信）。"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any, Optional

from . import adapters, agy_sidecar, agy_sidecar_config, config, protocol, receipt as receipt_mod

VERDICT_PASSED = "passed"
VERDICT_FAILED = "failed"
VERDICT_BLOCKED = "blocked"
VERDICT_NOT_RUN = "not_run"

BUILTIN_HOSTS: tuple[str, ...] = (
    "agy",
    "codex",
    "claude",
    "zcode",
    "opencode",
    "gemini",
    "cursor",
    "windsurf",
)

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _is_hex64(val: Any) -> bool:
    return isinstance(val, str) and bool(_HEX64_RE.fullmatch(val.strip().lower()))


def _baseline_position(baseline: dict[str, Any]) -> tuple[Optional[str], Optional[int]]:
    inner = baseline.get("baseline") if isinstance(baseline.get("baseline"), dict) else None
    if not inner:
        return None, None
    for key in ("line", "step", "maxSequence", "maxRowId", "count"):
        if isinstance(inner.get(key), int):
            return key, int(inner[key])
    return None, None


def _parse_anchor_position(anchor: Any) -> Optional[int]:
    if isinstance(anchor, int):
        return anchor
    if isinstance(anchor, str):
        m = re.search(r"(\d+)$", anchor.strip())
        if m:
            return int(m.group(1))
    return None


def _load_submit_proof(receipt_obj: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    pfile = receipt_obj.get("submitProofFile")
    if isinstance(pfile, str) and pfile.strip():
        path = Path(pfile)
        try:
            snapshot = agy_sidecar_config._read(path)
            loaded = json.loads(snapshot.raw, object_pairs_hook=agy_sidecar_config._object)
            if snapshot.mode == 0o600 and isinstance(loaded, dict):
                return True, loaded
        except (OSError, ValueError, RuntimeError):
            return False, {"reason": "corrupt_submit_proof_file"}
        return False, {"reason": "missing_submit_proof_file"}
    return False, {"reason": "missing_submit_proof"}


def _sidecar_proof(target: dict, delivery: dict, baseline: Optional[dict]) -> Optional[dict]:
    """证据包只提供预期身份。任务、证明与消费记录均从当前实例的规范路径独立读取。"""
    key = target.get("recordId") or target.get("task")
    claim = delivery.get("receiptId")
    if (not isinstance(key, str) or not adapters._PERSIST_RECORD_ID_RE.fullmatch(key)
            or target.get("app") != "Antigravity" or target.get("agent") != "agy"
            or delivery.get("composerChannel") is not False or "submitProof" in delivery
            or any(obj[k] != key for obj in (target, delivery) for k in ("task", "recordId") if k in obj)
            or not isinstance(claim, str) or not baseline):
        return None
    folder = config.home_root() / "dispatches" / key
    send = key.startswith("send-")
    dispatch = not send and claim.startswith("send-")
    try:
        def read(name: str) -> dict:
            raw = agy_sidecar_config._read(folder / name).raw
            obj = json.loads(raw, object_pairs_hook=agy_sidecar_config._object)
            return obj if isinstance(obj, dict) else {}

        task = read("task.json")
        saved = read("receipt.json") if send else None
    except (OSError, ValueError, RuntimeError):
        return None
    ref = task.get("dispatchDelivery") if dispatch else task
    if (not isinstance(ref, dict) or ref.get("receiptBaseline") != baseline
            or any(ref.get(k) != delivery.get(k) for k in (
                "expectedSha256", "lastInFlightAttemptId", "submitProofFile", "receiptAnchor",
                "deliveryState", "receiptVerified", "submitObserved",
            ))):
        return None
    proof = agy_sidecar.verified_record_submission(folder, task, saved=saved, dispatch=dispatch)
    if (proof and proof["claimId"] == claim and proof["session"] == target.get("session")
            and all(proof[k] == delivery[k] for k in ("attemptId", "claimId", "sidecarRequest", "sidecarId")
                    if k in delivery)):
        return proof
    return None


def normalize_host_coverage(raw: Optional[dict[str, Any]] = None) -> dict[str, dict[str, Any]]:
    """规范化 8 宿主覆盖清单，杜绝把未测或隔离模拟写成真实宿主已通过。"""
    src = raw if isinstance(raw, dict) else {}
    out: dict[str, dict[str, Any]] = {}
    for host in BUILTIN_HOSTS:
        item = src.get(host) if isinstance(src.get(host), dict) else {}
        out[host] = {
            "host": host,
            "layer": str(item.get("layer") or "not_run"),
            "status": str(item.get("status") or VERDICT_NOT_RUN),
            "app": item.get("app"),
            "scope": str(item.get("scope") or "本轮未执行真实宿主实测"),
            "evidence": item.get("evidence"),
        }
    return out


def verify_real_host_bundle(
    bundle: dict[str, Any],
    *,
    verify_live_store: bool = False,
) -> dict[str, Any]:
    """对单次真实宿主生产投递证据包执行只读闭环核验。

    返回包含 verdict（passed / failed / blocked / not_run）、checks、failures、warnings、hostCoverage 的结构化报告。
    """
    if not isinstance(bundle, dict):
        return {
            "ok": False,
            "readOnly": True,
            "verdict": VERDICT_FAILED,
            "failures": ["invalid_bundle_object"],
            "warnings": [],
            "checks": {},
            "hostCoverage": normalize_host_coverage(None),
        }

    checks: dict[str, dict[str, Any]] = {}
    failures: list[str] = []
    warnings: list[str] = []

    def record(name: str, passed: bool, detail: str, *, fatal: bool = True) -> None:
        checks[name] = {"ok": bool(passed), "detail": detail}
        if not passed:
            if fatal:
                failures.append(f"{name}:{detail}")
            else:
                warnings.append(f"{name}:{detail}")

    host_coverage = normalize_host_coverage(bundle.get("hostCoverage"))

    # 0) 明确未执行
    if bundle.get("notRun") is True:
        reason = str(bundle.get("notRunReason") or "explicitly_not_run")
        record("execution_state", True, f"not_run:{reason}")
        return {
            "ok": False,
            "readOnly": True,
            "runId": bundle.get("runId"),
            "verifiedAt": int(time.time()),
            "verdict": VERDICT_NOT_RUN,
            "reason": reason,
            "failures": [],
            "warnings": [],
            "checks": checks,
            "hostCoverage": host_coverage,
        }

    # 1) 环境阻塞（仅当零写零副作用时允许报 blocked；若出现抢前台/残文/误写则降级 failed）
    blocked_reason = str(bundle.get("blockedReason") or "").strip()
    if blocked_reason:
        post = bundle.get("postcheck") if isinstance(bundle.get("postcheck"), dict) else {}
        write_attempted = bool(bundle.get("writeAttempted", False))
        focus_stolen = bool(post.get("focusStolen", False))
        residue = bool(post.get("residueObserved", False))
        wrong_win = bool(post.get("wrongWindowObserved", False))
        if write_attempted or focus_stolen or residue or wrong_win:
            record(
                "blocked_cleanliness",
                False,
                f"blocked_with_side_effect(write={write_attempted},focus={focus_stolen},residue={residue},wrongWin={wrong_win})",
            )
            return {
                "ok": False,
                "readOnly": True,
                "runId": bundle.get("runId"),
                "verifiedAt": int(time.time()),
                "verdict": VERDICT_FAILED,
                "reason": blocked_reason,
                "failures": failures,
                "warnings": warnings,
                "checks": checks,
                "hostCoverage": host_coverage,
            }
        record("blocked_cleanliness", True, f"clean_environment_block:{blocked_reason}")
        return {
            "ok": False,
            "readOnly": True,
            "runId": bundle.get("runId"),
            "verifiedAt": int(time.time()),
            "verdict": VERDICT_BLOCKED,
            "reason": blocked_reason,
            "failures": [],
            "warnings": [],
            "checks": checks,
            "hostCoverage": host_coverage,
        }

    target = bundle.get("target") if isinstance(bundle.get("target"), dict) else None
    preflight = bundle.get("preflight") if isinstance(bundle.get("preflight"), dict) else None
    receipt_obj = bundle.get("deliveryReceipt") if isinstance(bundle.get("deliveryReceipt"), dict) else None
    postcheck = bundle.get("postcheck") if isinstance(bundle.get("postcheck"), dict) else None
    exp_rt = bundle.get("expectedRuntime") if isinstance(bundle.get("expectedRuntime"), dict) else None
    obs_rt = bundle.get("observedRuntime") if isinstance(bundle.get("observedRuntime"), dict) else None

    if not target or not preflight or not receipt_obj or not postcheck:
        missing = [
            k for k, v in (
                ("target", target),
                ("preflight", preflight),
                ("deliveryReceipt", receipt_obj),
                ("postcheck", postcheck),
            )
            if not v
        ]
        record("required_sections", False, f"missing_{','.join(missing)}")
        return {
            "ok": False,
            "readOnly": True,
            "runId": bundle.get("runId"),
            "verifiedAt": int(time.time()),
            "verdict": VERDICT_FAILED,
            "reason": "missing_required_evidence",
            "failures": failures,
            "warnings": warnings,
            "checks": checks,
            "hostCoverage": host_coverage,
        }
    record("required_sections", True, "target+preflight+deliveryReceipt+postcheck present")

    # 2) 校验目标与会话绑定（防止串会话、串目标 App、串对话或串消息）
    t_agent = str(target.get("agent") or "").strip().lower()
    t_session = str(target.get("session") or "").strip()
    t_app = str(target.get("app") or "").strip()
    t_conv = str(target.get("conversationId") or "").strip()
    t_reply_to = str(target.get("replyToMessageId") or "").strip()
    t_idem = str(target.get("idempotencyKey") or "").strip()

    r_agent = str(receipt_obj.get("agent") or receipt_obj.get("targetAgent") or "").strip().lower()
    r_session = str(receipt_obj.get("session") or receipt_obj.get("targetSession") or "").strip()
    r_conv = str(receipt_obj.get("conversationId") or "").strip()
    r_reply_to = str(receipt_obj.get("replyTo") or "").strip()
    r_idem = str(receipt_obj.get("idempotencyKey") or "").strip()

    target_match = (
        bool(t_agent)
        and bool(t_session)
        and r_agent == t_agent
        and r_session == t_session
        and (not t_conv or r_conv == t_conv)
        and (not t_reply_to or r_reply_to == t_reply_to)
        and (not t_idem or not r_idem or r_idem == t_idem)
    )
    record(
        "target_session_binding",
        target_match,
        f"expected={t_agent}:{t_session[:8]} conv={t_conv} replyTo={t_reply_to} got={r_agent}:{r_session[:8]} conv={r_conv} replyTo={r_reply_to}",
    )

    # 3) 校验构建与运行态版本指纹（守护进程必须与最终安装包逐字节一致且未过期）
    if exp_rt and obs_rt:
        exp_app_sha = str(exp_rt.get("expectedAppBinarySha256") or "").strip().lower()
        gui_obs = obs_rt.get("guiDaemon") if isinstance(obs_rt.get("guiDaemon"), dict) else obs_rt
        obs_loaded_sha = str(gui_obs.get("daemonLoadedBinarySha256") or gui_obs.get("loadedBinarySha256") or "").strip().lower()
        obs_disk_sha = str(gui_obs.get("installedAppSha256") or gui_obs.get("onDiskBinarySha256") or "").strip().lower()
        daemon_stale = gui_obs.get("daemonStale")
        if daemon_stale is None:
            daemon_stale = gui_obs.get("stale")
        dist_matches = gui_obs.get("distMatchesInstalled")
        gui_ok = (
            _is_hex64(exp_app_sha)
            and obs_loaded_sha == exp_app_sha
            and obs_disk_sha == exp_app_sha
            and daemon_stale is False
            and dist_matches is not False
        )
        record(
            "runtime_gui_version",
            gui_ok,
            f"exp={exp_app_sha[:12]} loaded={obs_loaded_sha[:12]} disk={obs_disk_sha[:12]} stale={daemon_stale} distMatches={dist_matches}",
        )
        require_fresh_mcp = bool(exp_rt.get("requireFreshResidentMcp", False))
        mcp_verified = obs_rt.get("residentMcpLoadedVersionVerified")
        mcp_stale = obs_rt.get("residentMcpStale")
        if require_fresh_mcp:
            record(
                "runtime_resident_mcp_version",
                bool(mcp_verified is True and mcp_stale is False),
                f"verified={mcp_verified} stale={mcp_stale}",
            )
        elif mcp_verified is not True or mcp_stale is True:
            record(
                "runtime_resident_mcp_version",
                False,
                f"resident_mcp_unupgraded_or_legacy(verified={mcp_verified},stale={mcp_stale})",
                fatal=False,
            )
        else:
            record("runtime_resident_mcp_version", True, "verified_current")
    else:
        record("runtime_version_evidence", False, "missing_expected_or_observed_runtime_fingerprint")

    # 4) 校验发前安全预检条件（后台、唯一目标窗、空输入框、显式零附件、无并发、含明确基线位置）
    baseline = preflight.get("baseline") if isinstance(preflight.get("baseline"), dict) else None
    _, base_pos = _baseline_position(baseline) if isinstance(baseline, dict) else (None, None)
    baseline_ok = (
        isinstance(baseline, dict)
        and baseline.get("available") is True
        and str(baseline.get("agent") or "").lower() == t_agent
        and str(baseline.get("session") or "") == t_session
        and isinstance(baseline.get("storeFingerprint"), dict)
        and base_pos is not None
    )
    raw_att = preflight.get("attachmentsCount")
    att_ok = (type(raw_att) is int) and raw_att == 0
    preflight_ok = (
        preflight.get("targetInBackground") is True
        and (type(preflight.get("uniqueTargetWindowCount")) is int and preflight.get("uniqueTargetWindowCount") == 1)
        and preflight.get("draftAllEmpty") is True
        and att_ok
        and preflight.get("concurrencyIdle") is True
        and baseline_ok
    )
    record(
        "preflight_safety_and_baseline",
        preflight_ok,
        f"bg={preflight.get('targetInBackground')} wins={preflight.get('uniqueTargetWindowCount')} empty={preflight.get('draftAllEmpty')} att={raw_att} idle={preflight.get('concurrencyIdle')} basePos={base_pos} baselineOk={baseline_ok}",
    )

    # 5) 校验预期正文哈希与格式约束（如有 expectedLength / requireBlankLine / requireThreeSpaceIndent）
    exp_sha = str(receipt_obj.get("expectedSha256") or "").strip().lower()
    payload_text = receipt_obj.get("payloadText")
    if isinstance(payload_text, str):
        norm_sha = protocol.digest(receipt_mod.normalize_message_body(payload_text)).lower()
        raw_sha = _sha256_text(payload_text).lower()
        if not exp_sha:
            exp_sha = norm_sha
        sha_consistent = exp_sha in (norm_sha, raw_sha)
    else:
        sha_consistent = _is_hex64(exp_sha)
    exp_len = receipt_obj.get("expectedLength")
    len_ok = True if (exp_len is None or not isinstance(payload_text, str)) else (len(payload_text) == int(exp_len))
    record("payload_integrity", bool(_is_hex64(exp_sha) and sha_consistent and len_ok), f"sha={exp_sha[:12]} lenOk={len_ok}")

    # 6) 校验本方 0600 提交归属证明（绝不把“仅返回码=0”或“仅输入框清空”当成实收通过！）
    submit_observed = receipt_obj.get("submitObserved") is True
    channel = receipt_obj.get("via", receipt_obj.get("wakeChannel", receipt_obj.get("transport", "app")))
    channel_ok = all(obj.get(k, channel) == channel for obj in (receipt_obj, target)
                     for k in ("via", "wakeChannel", "transport"))
    sidecar = channel == adapters.AGY_SIDECAR
    if sidecar:
        proof_obj = _sidecar_proof(target, receipt_obj, baseline) or {}
        proof_found = bool(proof_obj)
    else:
        proof_found, proof_obj = _load_submit_proof(receipt_obj)
        detail = proof_obj.get("submitDetail")
        channel_ok = (
            channel_ok and channel in ("app", "app_bg_zero_focus", "app_bg_skylight", "app_gentle_flash")
            and receipt_obj.get("composerChannel", True) is True and proof_obj.get("transport") != adapters.AGY_SIDECAR
            and "sidecarRequest" not in proof_obj and isinstance(detail, str)
            and (detail in adapters._PROVEN_CLEARED_BG_DETAILS or detail in adapters._VALID_VERIFIED_BG_DETAILS)
        )
    proof_sha = str(proof_obj.get("expectedSha256") or "").strip().lower() if proof_found else ""
    proof_ok = (
        submit_observed
        and channel_ok
        and proof_found
        and proof_obj.get("submitObserved") is True
        and bool(exp_sha)
        and proof_sha == exp_sha
    )
    record(
        "own_submit_proof",
        proof_ok,
        f"submitObserved={receipt_obj.get('submitObserved')} proofFound={proof_found} proofShaMatch={proof_sha == exp_sha if proof_found else False}",
    )

    # 7) 校验目标权威存储基线后唯一新增精确匹配（严格拒绝缺失锚点、锚点与计数矛盾、负计数、缺正文哈希、旧数据/基线前位置、存储漂移）
    auth_scan = postcheck.get("authoritativeScan") if isinstance(postcheck.get("authoritativeScan"), dict) else None
    if verify_live_store and baseline_ok and _is_hex64(exp_sha):
        live_scan = receipt_mod.find_authoritative_matches(
            t_agent,
            t_session,
            baseline,
            "",
            adapters,
            expected_sha=exp_sha,
            composer_channel=not sidecar,
        )
        if isinstance(live_scan, dict):
            auth_scan = dict(live_scan)
            if (
                auth_scan.get("available") is True
                and type(auth_scan.get("count")) is int
                and auth_scan.get("count") == 1
                and isinstance(auth_scan.get("anchors"), list)
                and len(auth_scan["anchors"]) == 1
                and not auth_scan.get("matchedSha256")
            ):
                auth_scan["matchedSha256"] = auth_scan.get("expectedSha256")
    if not isinstance(auth_scan, dict):
        record("authoritative_unique_receipt", False, "missing_authoritative_scan_input_cleared_or_returncode_not_sufficient")
    else:
        avail = auth_scan.get("available") is True
        raw_cnt = auth_scan.get("count")
        cnt_valid_int = type(raw_cnt) is int
        anchors_raw = auth_scan.get("anchors")
        anchors_valid_list = isinstance(anchors_raw, list)
        anchors = anchors_raw if anchors_valid_list else []
        reason = str(auth_scan.get("reason") or "")
        matched_sha = str(auth_scan.get("matchedSha256") or "").strip().lower()
        parsed_anchor = _parse_anchor_position(anchors[0]) if len(anchors) == 1 else None
        if not avail:
            record("authoritative_unique_receipt", False, f"untrusted_or_unavailable_store:{reason or 'unavailable'}")
        elif not cnt_valid_int or raw_cnt < 0:
            record("authoritative_unique_receipt", False, f"invalid_authoritative_count:{raw_cnt}")
        elif raw_cnt == 0:
            record("authoritative_unique_receipt", False, "zero_authoritative_matches_input_cleared_not_sufficient")
        elif raw_cnt > 1:
            record("authoritative_unique_receipt", False, f"duplicate_delivery_count_{raw_cnt}")
        elif not anchors_valid_list or len(anchors) == 0:
            record("authoritative_unique_receipt", False, "missing_authoritative_anchor")
        elif len(anchors) > 1:
            record("authoritative_unique_receipt", False, f"duplicate_anchors_contradict_count(anchors={len(anchors)},count={raw_cnt})")
        elif base_pos is None or parsed_anchor is None:
            record("authoritative_unique_receipt", False, f"missing_baseline_or_anchor_position(base={base_pos},anchor={anchors[0]})")
        elif parsed_anchor <= base_pos:
            record("authoritative_unique_receipt", False, f"stale_pre_baseline_anchor(anchor={anchors[0]},base={base_pos})")
        elif not _is_hex64(matched_sha) or matched_sha != exp_sha:
            record("authoritative_unique_receipt", False, f"missing_or_mismatched_authoritative_sha(matched={matched_sha[:12]})")
        elif sidecar and (not proof_ok or not agy_sidecar.verified_anchor(
            config.home_root(), proof_obj, {**receipt_obj, "receiptBaseline": baseline}, auth_scan,
        )):
            record("authoritative_unique_receipt", False, "sidecar_anchor_unverified_or_contested")
        else:
            # 实时扫描按锚点返回匹配方式，JSON 存档会把整数键转成字符串。
            modes = auth_scan.get("matchModes")
            mode = auth_scan.get("matchMode")
            if isinstance(modes, dict):
                mode = modes.get(anchors[0], modes.get(str(anchors[0]), mode))
            record("authoritative_unique_receipt", True,
                   f"unique_post_baseline_match(count=1,anchors={anchors},matchMode={mode})")

    # 8) 校验原回执状态一致性（显式要求 sendAttemptCount == 1，绝不把 0/缺失默当 1）
    dstate = str(receipt_obj.get("deliveryState") or "")
    r_verified = receipt_obj.get("receiptVerified") is True
    raw_attempts = receipt_obj.get("sendAttemptCount")
    attempts_ok = (type(raw_attempts) is int) and raw_attempts == 1
    receipt_state_ok = (dstate == "delivered_verified") and r_verified and attempts_ok
    record(
        "delivery_receipt_state",
        receipt_state_ok,
        f"deliveryState={dstate} receiptVerified={receipt_obj.get('receiptVerified')} attempts={raw_attempts}",
    )

    # 9) 校验无抢前台、无串窗、发后零残文（全部要求显式布尔与非空前台证据，绝不缺失默当通过）
    front_before_raw = preflight.get("frontmostBefore")
    front_after_raw = postcheck.get("frontmostAfter")
    front_before = front_before_raw.strip() if isinstance(front_before_raw, str) else ""
    front_after = front_after_raw.strip() if isinstance(front_after_raw, str) else ""
    focus_stolen_raw = postcheck.get("focusStolen")
    wrong_win_raw = postcheck.get("wrongWindowObserved")
    target_became_front = bool(t_app and front_after and front_after.lower() == t_app.lower())
    focus_ok = (
        bool(front_before)
        and bool(front_after)
        and (focus_stolen_raw is False)
        and (wrong_win_raw is False)
        and (not target_became_front)
    )
    record(
        "no_focus_steal_no_wrong_window",
        focus_ok,
        f"before={front_before or 'missing'} after={front_after or 'missing'} focusStolen={focus_stolen_raw} wrongWindow={wrong_win_raw}",
    )

    residue_raw = postcheck.get("residueObserved")
    post_empty = postcheck.get("postDraftAllEmpty")
    residue_ok = (residue_raw is False) and (post_empty is True)
    record(
        "zero_post_send_residue",
        residue_ok,
        f"residueObserved={residue_raw} postDraftAllEmpty={post_empty}",
    )

    verdict = VERDICT_PASSED if not failures else VERDICT_FAILED
    return {
        "ok": verdict == VERDICT_PASSED,
        "readOnly": True,
        "runId": bundle.get("runId"),
        "verifiedAt": int(time.time()),
        "verdict": verdict,
        "failures": failures,
        "warnings": warnings,
        "checks": checks,
        "hostCoverage": host_coverage,
    }
