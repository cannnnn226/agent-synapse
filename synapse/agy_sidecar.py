"""Antigravity App 托管的单次投递。宿主接受请求后，实收仍由原会话核验。"""
from __future__ import annotations

import fcntl
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import stat
import struct
import subprocess
import sys
import time
from typing import Any, Callable, Optional

from . import agy_sidecar_config
from .config import config_path, evaluate_route_policy, home_root, normalize_config, normalize_mode
from .protocol import digest

_MAX_SECONDS = 20.0
_MAX_BYTES = 96 * 1024
_SHA = re.compile(r"[a-f0-9]{64}")
_ALL = "*"
CHANNEL = "antigravity_sidecar"
_PROOF_VERSION = 2
_ATTEMPT = re.compile(r"att-[0-9a-f]{12}")
_SEND = re.compile(r"send-[0-9a-f]{12}")
_TASK = re.compile(r"[0-9a-f]{32}")


def route_allowed() -> bool:
    # 普通配置展示可以补缺省值。代用户发送前必须从同一份可读快照确认路由，
    # 避免把截断、重复键或格式错误的禁用列表解释为“全部启用”。
    def unique(pairs: list) -> dict:
        if len({k.casefold() for k, _ in pairs}) != len(pairs):
            raise ValueError("duplicate_config_key")
        return dict(pairs)

    try:
        raw = json.loads(config_path().read_text(encoding="utf-8"), object_pairs_hook=unique)
        if not isinstance(raw, dict):
            return False
        disabled = raw.get("disabledAgents", [])
        if not isinstance(disabled, list) or any(not isinstance(x, str) or not x.strip() for x in disabled):
            return False
        for key in ("agentWakeModes", "agentApps"):
            mapping = raw.get(key, {})
            if not isinstance(mapping, dict):
                return False
            for name, value in mapping.items():
                if name.strip().lower() != "agy":
                    continue
                if name.strip() != name or not isinstance(value, str) or not value.strip():
                    return False
                if key == "agentWakeModes":
                    normalize_mode(value)
        if "defaultWakeMode" in raw:
            if not isinstance(raw["defaultWakeMode"], str):
                return False
            normalize_mode(raw["defaultWakeMode"])
        policy = evaluate_route_policy("agy", requested_mode="app", requested_app="Antigravity",
                                       cfg=normalize_config(raw), enforce=True)
    except (OSError, ValueError, OverflowError, RecursionError):
        return False
    return policy["allowed"] and policy["effectiveMode"] == "app"


def existing_session(sid: str) -> bool:
    if not agy_sidecar_config._valid_session(sid):
        return False
    # 仅接受宿主已有的根会话。会话目录或转录别名不能将授权指向另一个目标。
    from .adapters import AGYTargetAdapter
    try:
        path = AGYTargetAdapter.brain_dir() / sid / ".system_generated/logs/transcript_full.jsonl"
        info = path.stat()
        return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size > 0 and path.resolve() == path
    except (OSError, RuntimeError):
        return False


def _target_allowed(scope: str, sid: str, probe: bool) -> bool:
    # 星号只表示本地授权范围。唯一允许省略目标的操作是全会话通道的连通性探测。
    if probe and scope == _ALL and sid == "":
        return True
    return scope in (_ALL, sid) and existing_session(sid)


def _private(path: Path, kind: int) -> None:
    info = path.lstat()
    if (stat.S_IFMT(info.st_mode) != kind or info.st_uid != os.geteuid()
            or info.st_mode & 0o077):
        raise PermissionError("unsafe_sidecar_path")


def _paths(*, create: bool = False) -> tuple[Path, Path]:
    root = home_root()
    info = root.stat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise PermissionError("unsafe_synapse_home")
    state = root / "agy-sidecar"
    endpoint = state
    # Darwin 的 sun_path 只有 104 字节，长 HOME 下单独缩短套接字路径。去重记录始终留在用户目录。
    if len(os.fsencode(state / "ipc")) >= 104:
        endpoint = Path("/tmp") / f"synapse-{os.geteuid()}-{digest(str(state))[:24]}"
    for path in {state, endpoint}:
        if create:
            path.mkdir(mode=0o700, exist_ok=True)
        _private(path, stat.S_IFDIR)
    return state, endpoint / "ipc"


def _check_peer(conn: socket.socket) -> None:
    if sys.platform == "darwin":
        # LOCAL_PEERCRED 返回 xucred，首字段为版本，第二个字段为有效 UID。
        cred = conn.getsockopt(0, socket.LOCAL_PEERCRED, 128)
        uid = struct.unpack_from("II", cred)[1]
    elif sys.platform.startswith("linux"):
        cred = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        uid = struct.unpack("iII", cred)[1]
    else:
        raise PermissionError("unsupported_peer_credentials")
    if uid != os.geteuid():
        raise PermissionError("wrong_sidecar_user")


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if not left > 0:
        raise TimeoutError
    return left


def _write(conn: socket.socket, data: dict, deadline: float) -> None:
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    conn.settimeout(_remaining(deadline))
    conn.sendall(struct.pack("!I", len(raw)) + raw)


def _read(conn: socket.socket, deadline: float, limit: int = 2048) -> dict:
    def take(size: int) -> bytes:
        data = bytearray()
        while len(data) < size:
            conn.settimeout(_remaining(deadline))
            chunk = conn.recv(size - len(data))
            if not chunk:
                raise ConnectionError
            data.extend(chunk)
        return bytes(data)

    size, = struct.unpack("!I", take(4))
    if not 0 < size <= limit:
        raise ValueError
    obj = json.loads(take(size))
    if not isinstance(obj, dict):
        raise ValueError
    return obj


def _binding(header: dict) -> str:
    return digest(json.dumps(header, sort_keys=True, separators=(",", ":")))


def _valid_text(text: str) -> bool:
    return (isinstance(text, str) and bool(text.strip()) and "\0" not in text
            and not text.startswith("-") and len(text.encode()) <= _MAX_BYTES)


def status(session_id: str = "") -> dict[str, Any]:
    result = _exchange(session_id, "", "", time.monotonic() + 3.0, None)
    return {"ready": result["ok"], "reason": result["reason"]}


def send(session_id: str, text: str, *, request_id: str, deadline: float,
         before_send: Callable[[], Any], require_proof: bool = False) -> dict[str, Any]:
    if not callable(before_send):
        return {"ok": False, "attempted": False, "reason": "missing_gate"}
    return _exchange(session_id, text, request_id, deadline, before_send, require_proof)


def _exchange(sid: str, text: str, request_id: str, deadline: float,
              before_send: Optional[Callable[[], Any]], require_proof: bool = False) -> dict[str, Any]:
    attempted = False

    def result(reason: str, ok: bool = False) -> dict[str, Any]:
        return {"ok": ok, "attempted": attempted, "reason": reason}

    try:
        probe = before_send is None
        registration = agy_sidecar_config.status()
        scope = agy_sidecar_config.active_session()
        if probe and sid == "" and scope != _ALL:
            sid = scope
        registered_scope = _ALL if registration.get("scope") == "all" else registration["sessionId"]
        if (not registration["enabled"] or not scope or scope != registered_scope
                or not _target_allowed(scope, sid, probe)):
            return result("session_not_enabled")

        def still_enabled() -> bool:
            return (agy_sidecar_config.status() == registration and route_allowed()
                    and _target_allowed(scope, sid, probe))

        if not probe and (not isinstance(request_id, str) or not request_id.strip() or not _valid_text(text)):
            return result("invalid_request")
        if type(deadline) not in (int, float) or not math.isfinite(deadline):
            return result("invalid_deadline")
        deadline = min(deadline, time.monotonic() + _MAX_SECONDS)
        _, path = _paths()
        _private(path, stat.S_IFSOCK)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(_remaining(deadline))
            conn.connect(str(path))
            _check_peer(conn)
            # 不假设不同解释器的单调时钟有共同原点。两端都限制剩余时间，另用墙钟挡住休眠后的旧请求。
            header = {"session": sid, "id": digest(request_id) if not probe else "",
                      "sha": digest(text) if not probe else "", "expires": time.time() + _remaining(deadline)}
            if scope == _ALL:
                # 同一用户撤销后可立即重新启用。新登记不能沿用旧进程的就绪证明。
                header["sidecarId"] = registration["sidecarId"]
            binding = _binding(header)
            _write(conn, header, deadline)
            ready = _read(conn, deadline)
            if ready.get("binding") != binding:
                return result("invalid_preflight")
            if ready.get("state") == "duplicate":
                return result("duplicate")
            nonce = ready.get("nonce")
            if ready.get("state") != "ready" or not isinstance(nonce, str) or not _SHA.fullmatch(nonce):
                return result("preflight_failed")
            if not still_enabled() or time.time() >= header["expires"]:
                return result("expired_or_disabled")
            _remaining(deadline)
            if probe:
                return result("ready", True)
            try:
                if before_send() is not None:
                    return result("gate_blocked")
            except Exception:
                return result("gate_failed")
            if not still_enabled() or time.time() >= header["expires"]:
                return result("expired_or_disabled")
            # 不更改既有帧。旧托管进程仍按原协议验证请求并留下独立的消费摘要。
            if require_proof:
                pending = _pending(request_id, sid, header["sha"], registration["sidecarId"])
                if not pending or pending.get("composerChannel") is not False:
                    return result("unbound_attempt")
                kind, _, key = request_id.partition(":")
                folder = home_root() / "dispatches" / key
                context = _proof_context(
                    folder, kind=kind, claim=pending.get("claimId"), attempt=pending.get("attemptId"),
                    sid=sid, sha=header["sha"], baseline=pending.get("receiptBaseline"),
                    registration=registration["sidecarId"], header=header, nonce_hash=digest(nonce),
                )
                proof_path = folder / f"submit-proof-{context['attemptId']}.json"
                if (pending.get("submitProofFile") != str(proof_path)
                        or folder.resolve() != folder or os.path.lexists(proof_path)):
                    return result("invalid_proof_path")
            _remaining(deadline)
            # 从写出正文开始即有可能已提交。连接中断、应答丢失或无效只允许复核。
            attempted = True
            _write(conn, {"nonce": nonce, "binding": binding, "request": request_id, "text": text}, deadline)
            ack = _read(conn, deadline)
            if (ack == {"nonce": nonce, "binding": binding, "state": "accepted"}
                    and time.time() < header["expires"] and time.monotonic() < deadline):
                if require_proof:
                    # 仅在本次有效应答到达时原子发布。不提供脱离 IPC 补签历史的入口。
                    if (_pending(request_id, sid, header["sha"], registration["sidecarId"]) != pending
                            or not _matching_claim(folder, context)):
                        return result("unconfirmed")
                    agy_sidecar_config._publish(proof_path, agy_sidecar_config._encode(_acceptance(context)))
                    parent_fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    try:
                        os.fsync(parent_fd)
                    finally:
                        os.close(parent_fd)
                return {**result("accepted", True), "exchangeSha256": binding}
            return result("unconfirmed")
    except (OSError, ValueError, TypeError, OverflowError, RuntimeError, struct.error):
        return result("unconfirmed" if attempted else "unavailable")


def _agentapi() -> str:
    # 只用宿主在 Sidecar 进程中提供的 agentapi，不从调用方接收路径或环境。
    if not os.environ.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR"):
        return ""
    executable = shutil.which("agentapi")
    if not executable or not os.path.isabs(executable):
        return ""
    info = os.stat(executable)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.geteuid())
            or info.st_mode & 0o022):
        return ""
    return executable


def _invoke(executable: str, deadline: float, *args: str) -> dict:
    proc = subprocess.run([executable, *args], stdin=subprocess.DEVNULL, capture_output=True,
                          timeout=_remaining(deadline))
    if proc.returncode:
        return {}
    obj = json.loads(proc.stdout or proc.stderr)
    if not isinstance(obj, dict) or obj.get("error"):
        return {}
    response = obj.get("response")
    return response if isinstance(response, dict) and not response.get("error") else {}


def _matches(part: dict, sid: str) -> bool:
    return (not part.get("error") and not part.get("errors")
            and all(part.get(key, sid) == sid for key in ("conversationId", "rootConversationId", "recipientId"))
            and all(part.get(key, True) is True for key in ("ok", "success", "accepted")))


def _matching_metadata(response: dict, sid: str) -> bool:
    item = response.get("conversationMetadata")
    if not isinstance(item, dict):
        return False
    metadata = item.get("metadata")
    if not isinstance(metadata, dict) or "createdAt" not in metadata or metadata.get("rootConversationId") != sid:
        return False
    return all(_matches(part, sid) and not part.get("parentConversationId")
               for part in (response, item, metadata))


def _pending(request_id: str, sid: str, sha: str, registration: str, *, verify_baseline: bool = False) -> Optional[dict]:
    """只消费总线为本次投递持久化的授权，不能把同用户的套接字连接当成派单。"""
    if not isinstance(request_id, str):
        return None
    kind, _, key = request_id.partition(":")
    if kind not in {"message", "reply", "dispatch", "result"} or not re.fullmatch(
        r"send-[a-f0-9]{12}|[a-f0-9]{32}", key
    ):
        return None
    folder = home_root() / "dispatches" / key
    path = folder / "task.json"
    _private(folder, stat.S_IFDIR)
    _private(path, stat.S_IFREG)
    record = json.loads(agy_sidecar_config._read(path).raw, object_pairs_hook=agy_sidecar_config._object)
    if not isinstance(record, dict) or record.get("task") != key or record.get("archivedAt") is not None:
        return None
    group_result = kind == "result" and record.get("groupId")
    if not group_result and ((folder / "cancel.flag").exists() or record.get("status") == "cancelled"
                             or record.get("cancelRequestedAt") is not None):
        return None
    attempt = record.get("inFlightAttempt")
    if not (isinstance(attempt, dict) and attempt.get("stage") == "write_in_flight"
            and attempt.get("wakeChannel") == CHANNEL
            and attempt.get("targetAgent") == "agy" and attempt.get("targetSession") == sid
            and attempt.get("sidecarRequest") == request_id and attempt.get("expectedSha256") == sha
            and type(attempt.get("startedAt")) in (int, float)
            and -0.01 <= time.time() - attempt["startedAt"] <= _MAX_SECONDS):
        return None
    if registration and attempt.get("sidecarId") != registration:
        return None
    if not registration or not verify_baseline:
        return attempt
    # 登记范围跨会话时，宿主在真正写入前还要确认双方看到同一个转录文件和水位。
    from . import adapters, receipt
    baseline = receipt.capture_session_baseline("agy", sid, adapters)
    if (baseline.get("storeFingerprint") and baseline["baseline"].get("step", -1) >= 0
            and attempt.get("receiptBaseline") == baseline):
        return attempt
    return None


def _proof_context(folder: Path, *, kind: str, claim: str, attempt: str, sid: str, sha: str,
                   baseline: dict, registration: str, header: dict, nonce_hash: str) -> dict:
    """消费记录与接受证明共用的绑定。单向、派单和回传的任务 ID 与认领 ID 关系各不相同。"""
    key = folder.name
    valid_pair = (
        (kind in ("message", "reply") and _SEND.fullmatch(key) and claim == key)
        or (kind == "dispatch" and _TASK.fullmatch(key) and _SEND.fullmatch(claim))
        or (kind == "result" and _TASK.fullmatch(key) and claim == key)
    )
    if (not valid_pair or not _ATTEMPT.fullmatch(attempt) or not _SHA.fullmatch(sha)
            or not agy_sidecar_config._valid_session(sid) or not agy_sidecar_config._ID.fullmatch(registration)
            or not _SHA.fullmatch(nonce_hash) or not isinstance(baseline, dict)
            or baseline.get("available") is not True or baseline.get("agent") != "agy"
            or baseline.get("session") != sid or not baseline.get("storeId")
            or not baseline.get("storeFingerprint") or not isinstance(baseline.get("baseline"), dict)
            or type(baseline["baseline"].get("step")) is not int or baseline["baseline"]["step"] < 0):
        raise ValueError("invalid_sidecar_proof_context")
    request = f"{kind}:{key}"
    if (not isinstance(header, dict) or type(header.get("expires")) is not float
            or not math.isfinite(header["expires"]) or header["expires"] <= 0):
        raise ValueError("invalid_sidecar_header")
    expected = {"session": sid, "id": digest(request), "sha": sha, "expires": header["expires"]}
    if "sidecarId" in header:
        expected["sidecarId"] = registration
    if header != expected:
        raise ValueError("sidecar_header_mismatch")
    return {
        "version": _PROOF_VERSION, "transport": CHANNEL, "composerChannel": False,
        "agent": "agy", "app": "Antigravity", "session": sid, "recordId": key,
        "claimId": claim, "attemptId": attempt, "sidecarRequest": request,
        "expectedSha256": sha, "baselineSha256": _binding(baseline),
        "sidecarId": registration, "exchangeSha256": _binding(header), "header": header,
        "nonceSha256": nonce_hash, "state": "accepted",
    }


def _acceptance(context: dict) -> dict:
    return {**context, "submitObserved": True, "submitDetail": "sidecar_accepted",
            "acceptanceSha256": _binding(context)}


def _matching_claim(folder: Path, context: dict) -> bool:
    state = folder.parent.parent / "agy-sidecar"
    _private(state, stat.S_IFDIR)
    marker = agy_sidecar_config._read(state / digest(context["sidecarRequest"]))
    return marker.mode == 0o600 and marker.raw == context["exchangeSha256"].encode()


def verified_submission(folder: Path, ref: dict, *, kind: str, claim: str, sid: str,
                        sha: str, baseline: dict, exchange: Optional[str] = None) -> Optional[dict]:
    """只读核对固定路径上的宿主接受证明和写前消费记录。不遍历旧文件、不读取外部指定路径。"""
    try:
        attempt = ref.get("lastInFlightAttemptId")
        if not isinstance(attempt, str) or not _ATTEMPT.fullmatch(attempt):
            return None
        path = folder / f"submit-proof-{attempt}.json"
        if ref.get("submitProofFile") != str(path) or folder.resolve() != folder:
            return None
        _private(folder, stat.S_IFDIR)
        proof = agy_sidecar_config._read(path)
        obj = json.loads(proof.raw, object_pairs_hook=agy_sidecar_config._object)
        if proof.mode != 0o600 or not isinstance(obj, dict):
            return None
        context = _proof_context(
            folder, kind=kind, claim=claim, attempt=attempt, sid=sid, sha=sha, baseline=baseline,
            registration=obj.get("sidecarId"), header=obj.get("header"), nonce_hash=obj.get("nonceSha256"),
        )
        # 使用规范 JSON 摘要比较，避免 Python 将 1、0 与布尔值当成同一字段。
        if _binding(obj) != _binding(_acceptance(context)):
            return None
        if (exchange is None or context["exchangeSha256"] == exchange) and _matching_claim(folder, context):
            return obj
    except (OSError, TypeError, ValueError, RuntimeError, OverflowError):
        pass
    return None


def verified_inflight_submission(folder: Path, task: dict, *, result: bool = False) -> bool:
    """崩溃收敛仅允许客户端已记录本次 ACK 的尝试。宿主已写文件但回包丢失仍保留未知态。"""
    attempt = task.get("inFlightAttempt")
    if not isinstance(attempt, dict) or task.get("task") != folder.name:
        return False
    endpoint = "caller" if result else "target"
    sid = task.get(endpoint + "Session")
    sha = task.get("expectedSha256")
    if (attempt.get("wakeChannel") != CHANNEL or attempt.get("composerChannel") is not False
            or attempt.get("stage") != "submit_observed" or attempt.get("submitObserved") is not True
            or task.get(endpoint + "Agent") != "agy" or attempt.get("targetAgent") != "agy"
            or attempt.get("targetSession") != sid or attempt.get("expectedSha256") != sha
            or attempt.get("receiptBaseline") != task.get("receiptBaseline")):
        return False
    if result:
        kind = "result"
        message = task.get("lastWakeMessage")
        if not isinstance(message, str) or not message or digest(message) != sha:
            return False
    elif _SEND.fullmatch(folder.name):
        kind = "reply" if task.get("replyToMessageId") else "message"
    else:
        kind = "dispatch"
        if task.get("sha256") != sha:
            return False
    proof = verified_submission(
        folder, {**attempt, "lastInFlightAttemptId": attempt.get("attemptId")},
        kind=kind, claim=attempt.get("claimId"), sid=sid, sha=sha, baseline=task.get("receiptBaseline"),
    )
    return bool(proof and all(proof[k] == attempt.get(k) for k in ("sidecarId", "sidecarRequest")))


def verified_record_submission(folder: Path, task: dict, *, saved: Optional[dict] = None,
                               dispatch: bool = False) -> Optional[dict]:
    """按投递方向读取当次证明。回传会重用任务顶层字段，派单在 dispatchDelivery 保留自己的快照。"""
    key = folder.name
    if task.get("task") != key:
        return None
    claim = key
    ref = task
    fields = ("submitProofFile", "lastInFlightAttemptId", "expectedSha256", "receiptBaseline")
    if dispatch:
        kind = "dispatch"
        delivery = task.get("dispatchDelivery")
        if isinstance(delivery, dict):
            ref = delivery
            claim = ref.get("receiptId")
            if ref.get("via") != CHANNEL or ref.get("composerChannel") is not False:
                return None
            binding = task.get("binding")
            if binding is not None and (not isinstance(binding, dict)
                                        or binding.get("anchor") != ref.get("receiptAnchor")):
                return None
            if not task.get("lastWakeMessage"):
                if (task.get("submitObserved") is not True or any(task.get(k) != ref.get(k) for k in fields)
                        or task.get("wakeChannel") not in (None, CHANNEL, "inline_result")):
                    return None
        else:
            # 写后超时的派单尚未建立 dispatchDelivery，只能复核原有在途凭据。
            if (task.get("lastWakeMessage") or task.get("wakeChannel") != CHANNEL
                    or task.get("dispatchUnconfirmedReadonly") is not True):
                return None
            claim = task.get("lastInFlightClaimId")
        if task.get("sha256") != ref.get("expectedSha256"):
            return None
    elif _SEND.fullmatch(key):
        kind = "reply" if task.get("replyToMessageId") else "message"
        if (not isinstance(saved, dict) or saved.get("receiptId") != key or saved.get("wakeChannel") != CHANNEL
                or saved.get("submitObserved") is not True or saved.get("agent") != "agy"
                or saved.get("session") != task.get("targetSession")
                or any(task.get(k) != saved.get(k) for k in fields)):
            return None
    else:
        kind = "result"
        message = task.get("lastWakeMessage")
        if (not isinstance(message, str) or not message or digest(message) != task.get("expectedSha256")):
            return None
    if (ref.get("submitObserved") is not True or ref.get("composerChannel", False) is not False
            or any(ref.get(k, CHANNEL) != CHANNEL for k in ("via", "wakeChannel"))
            or ref.get("receiptId", claim) != claim
            or (ref is task and task.get("wakeChannel") != CHANNEL)):
        return None
    endpoint = "caller" if kind == "result" else "target"
    if task.get(endpoint + "Agent") != "agy":
        return None
    return verified_submission(
        folder, ref, kind=kind, claim=claim, sid=task.get(endpoint + "Session"),
        sha=ref.get("expectedSha256"), baseline=ref.get("receiptBaseline"),
    )


def verified_anchor(home: Path, proof: dict, ref: dict, scan: dict) -> bool:
    """审计和宿主验收使用同一归属口径。已确认的实收还必须有本单的唯一账本记录。"""
    from . import receipt
    baseline = ref.get("receiptBaseline")
    anchors = scan.get("anchors")
    confirmed = ref.get("receiptVerified") is True
    if (not isinstance(baseline, dict) or _binding(baseline) != proof["baselineSha256"]
            or confirmed != (ref.get("deliveryState") == "delivered_verified")
            or scan.get("available") is not True or scan.get("reason")
            or scan.get("storeId") != baseline["storeId"] or type(scan.get("count")) is not int
            or scan["count"] != 1 or not isinstance(anchors, list) or len(anchors) != 1
            or type(anchors[0]) is not int or anchors[0] <= baseline["baseline"]["step"]
            or scan.get("expectedSha256", proof["expectedSha256"]) != proof["expectedSha256"]
            or scan.get("matchedSha256", proof["expectedSha256"]) != proof["expectedSha256"]
            or (confirmed and (type(ref.get("receiptAnchor")) is not int or ref["receiptAnchor"] != anchors[0]))):
        return False
    return receipt.anchor_uncontested(
        home, "agy", proof["claimId"], proof["session"], proof["expectedSha256"],
        baseline, scan, require_owner=confirmed,
    )


def _handle(conn: socket.socket, directory: int, scope: str, executable: str, parent: int) -> None:
    _check_peer(conn)
    header = _read(conn, time.monotonic() + 2.0)
    fields = {"session", "id", "sha", "expires"}
    registration = ""
    if scope == _ALL:
        fields.add("sidecarId")
        registration = os.environ.get("SYNAPSE_AGY_SIDECAR_ID", "")
        if not registration or header.get("sidecarId") != registration:
            return
    if set(header) != fields:
        return
    sid = header["session"]
    expires = header["expires"]
    if type(expires) not in (float, int) or not 0 < expires - time.time() <= _MAX_SECONDS:
        return
    deadline = time.monotonic() + (expires - time.time())

    def allowed() -> bool:
        return (os.getppid() == parent and scope == agy_sidecar_config.active_session()
                and executable == _agentapi() and route_allowed() and _target_allowed(scope, sid, probe)
                and time.time() < expires and time.monotonic() < deadline)

    request, sha = header["id"], header["sha"]
    probe = request == sha == ""
    if not probe and not all(isinstance(v, str) and _SHA.fullmatch(v) for v in (request, sha)):
        return
    if not allowed():
        return
    binding = _binding(header)
    if not probe:
        try:
            os.stat(request, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            _write(conn, {"binding": binding, "state": "duplicate"}, deadline)
            return
    if sid:
        metadata = _invoke(executable, deadline, "get-conversation-metadata", sid)
        if not _matching_metadata(metadata, sid) or not allowed():
            _write(conn, {"binding": binding, "state": "rejected"}, deadline)
            return
    nonce = secrets.token_hex(32)
    _write(conn, {"binding": binding, "nonce": nonce, "state": "ready"}, deadline)
    if probe:
        return
    commit = _read(conn, deadline, 6 * _MAX_BYTES + 2048)
    text = commit.get("text")
    request_id = commit.get("request")
    if (commit.get("nonce") != nonce or commit.get("binding") != binding or not _valid_text(text)
            or digest(text) != sha or not isinstance(request_id, str) or digest(request_id) != request
            or not _pending(request_id, sid, sha, registration) or not allowed()):
        return
    # 单用户目录中按请求 ID 独占并持久化。崩溃只会留下已消费的摘要，绝不恢复发送。
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open(request, flags, 0o600, dir_fd=directory), "wb") as claim:
        claim.write(binding.encode())
        claim.flush()
        os.fsync(claim.fileno())
    os.fsync(directory)
    if not _pending(request_id, sid, sha, registration, verify_baseline=True) or not allowed():
        return
    response = _invoke(executable, deadline, "send-message", "--as-user", sid, text)
    receipt = response.get("sendMessage")
    if isinstance(receipt, dict) and _matches(response, sid) and _matches(receipt, sid):
        _write(conn, {"binding": binding, "nonce": nonce, "state": "accepted"}, deadline)


def serve() -> int:
    """入口只供 App 登记。单实例串行处理，每次重启都从等待新请求开始。"""
    scope, parent = agy_sidecar_config.active_session(), os.getppid()
    # 普通客户端也能读绑定。宿主还须提供登记 ID，若额外指定会话也必须与绑定完全相同。
    if (not scope or parent <= 1 or not os.environ.get("SYNAPSE_HOME")
            or not os.environ.get("SYNAPSE_AGY_SIDECAR_ID")
            or os.environ.get("SYNAPSE_AGY_SESSION_ID", scope) != scope):
        return 1
    try:
        executable = _agentapi()
        if not executable:
            return 1
        state, path = _paths(create=True)
        directory = os.open(state, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if os.path.lexists(path):
                _private(path, stat.S_IFSOCK)
                path.unlink()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.bind(str(path))
                path.chmod(0o600)
                listener.listen(8)
                listener.settimeout(1.0)
                try:
                    while os.getppid() == parent and agy_sidecar_config.active_session() == scope:
                        try:
                            conn, _ = listener.accept()
                        except socket.timeout:
                            continue
                        with conn:
                            try:
                                _handle(conn, directory, scope, executable, parent)
                            except (OSError, ValueError, OverflowError, RecursionError, struct.error,
                                    subprocess.SubprocessError):
                                # 关闭本次连接。宿主错误或超时异常可含正文，不得转发或打印。
                                pass
                finally:
                    _private(path, stat.S_IFSOCK)
                    path.unlink()
        finally:
            os.close(directory)
        return 0
    except OSError:
        return 1


if __name__ == "__main__":
    raise SystemExit(serve() if len(sys.argv) == 1 else 2)
