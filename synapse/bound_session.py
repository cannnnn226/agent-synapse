"""可信绑定的原 Agent 会话纯后台通道（独立于 Ghostty / Wave / Warp 等外层终端）。

设计红线：
1. 仅接受由可信启动器或 Agent 主动显式登记的本地回环（127.0.0.1 / localhost / ::1）原会话绑定，
   绝不猜测端口、绝不提取外部凭据、绝不向普通 shell 发送、绝不启动同名新会话冒充原会话实收。
2. 绑定信息强制包含：agent、session、serverUrl、serverInstanceId、projectId、directory（工作区）、
   可选宿主机标识（host / tty / pane / ownerPid）与撤销时间（revokedAt）。
3. 单请求独占 SQLite 账本（BEGIN IMMEDIATE）：每个请求最多发出一次 POST；
   队列返回仅记为 queued；仅当同会话 /message、/message/<mid>、/inbox 三方核对逐字一致且身份未漂移，
   才标记 delivered_verified。
4. 超时、断连或回包丢失一律保留 unknown 且 autoResendAllowed=False；
   重查走只读 SQLite（mode=ro）与只读 GET，绝不建库、绝不发 POST。
5. 登记、撤销与 POST 按会话互斥。已撤销或被替换的绑定不能发起 POST，
   已经进入 POST 的写入先结束，撤销不撤回已发出的请求。
"""
from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import closing, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

BOUND_PROTOCOLS = {"opencode": "opencode_http"}
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_OPENCODE_SESSION_RE = re.compile(r"^ses_[A-Za-z0-9]+$")
_MSG_ID_RE = re.compile(r"^msg_[a-f0-9]{32}$")


def valid_session(session: str) -> bool:
    return bool(_OPENCODE_SESSION_RE.fullmatch(session))


def _home_root() -> Path:
    return Path(os.environ.get("SYNAPSE_HOME", Path.home() / ".agent-synapse"))


def _bindings_path() -> Path:
    return _home_root() / "bound_sessions.json"


def _ledger_path() -> Path:
    return _home_root() / "bound_session_ledger.sqlite3"


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@contextmanager
def _registry_lock(key: str = "") -> Iterator[None]:
    root = _home_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # 更新登记表时先锁会话再锁公用 JSON。POST 只持会话锁，慢响应不阻塞其他会话撤销。
    lock_file = root / (f".bound_sessions.{_sha256(key)}.lock" if key else ".bound_sessions.lock")
    fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _load_registry_unlocked() -> dict[str, Any]:
    p = _bindings_path()
    if not p.is_file():
        return {"version": 1, "bindings": {}}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("bindings"), dict):
            return raw
    except Exception:
        pass
    return {"version": 1, "bindings": {}}


def _validate_loopback_url(server_url: str) -> str:
    raw = (server_url or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("invalid_server_url_scheme")
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        raise ValueError("server_url_must_be_loopback")
    if parsed.port is None:
        raise ValueError("server_url_requires_explicit_port")
    return raw


def _pid_alive(pid: Optional[int]) -> bool:
    if pid is None or pid <= 0:
        return True
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # 回环绑定不能跟随重定向切换服务或把授权头带到其他主机。
    def redirect_request(self, *args, **kwargs):
        return None


_http_deadline: ContextVar[Optional[float]] = ContextVar("bound_http_deadline", default=None)


@contextmanager
def http_deadline(deadline: float) -> Iterator[None]:
    """同一任务的预检、投递和读回共用截止时间，互不影响其他会话。"""
    token = _http_deadline.set(deadline)
    try:
        yield
    finally:
        _http_deadline.reset(token)


def _make_http_api(server_url: str, *, timeout: float = 4.0) -> Callable[[str, Optional[dict[str, Any]]], Any]:
    base = _validate_loopback_url(server_url)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def _call(route: str, body: Optional[dict[str, Any]] = None) -> Any:
        url = f"{base}/api/{route.lstrip('/')}"
        headers = {"Accept": "application/json"}
        # 仅使用当前受信任调用环境中的 OPENCODE_PASSWORD，绝不从外部进程或磁盘偷取凭据，也绝不持久化密码
        pw = os.environ.get("SYNAPSE_OPENCODE_PASSWORD") or os.environ.get("OPENCODE_PASSWORD") or ""
        if pw:
            token = base64.b64encode(f"opencode:{pw}".encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {token}"
        data: Optional[bytes] = None
        method = "GET"
        if body is not None:
            method = "POST"
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        deadline = _http_deadline.get()
        remaining = timeout if deadline is None else min(timeout, deadline - time.monotonic())
        if remaining <= 0:
            raise TimeoutError("bound_session_timeout")
        with opener.open(req, timeout=remaining) as resp:
            raw = resp.read().decode("utf-8", "replace")
            if not raw.strip():
                return {}
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and "data" in parsed:
                return parsed["data"]
            return parsed

    return _call


@dataclass(frozen=True)
class BoundTarget:
    agent: str
    session: str
    project: str
    directory: str
    server_url: str
    server_instance_id: str


class OpenCodeOriginalSession:
    """OpenCode 原会话独占投递与只读三方核验客户端。"""

    def __init__(
        self,
        api: Callable[[str, Optional[dict[str, Any]]], Any],
        target: BoundTarget,
        ledger_path: Path,
        ready: Callable[[], bool],
    ) -> None:
        self.api = api
        self.target = target
        self.ledger = Path(ledger_path)
        self.ready = ready
        self.session_created: Optional[int] = None
        self.post_attempted = False
        if not valid_session(target.session):
            raise ValueError("invalid_session")
        self.route = f"session/{target.session}"

    def _ensure_ledger(self) -> None:
        self.ledger.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(str(self.ledger), timeout=5)) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS sent ("
                "request TEXT PRIMARY KEY, "
                "route TEXT NOT NULL, "
                "body TEXT NOT NULL, "
                "mid TEXT UNIQUE NOT NULL)"
            )
            db.commit()
        try:
            os.chmod(self.ledger, 0o600)
        except OSError:
            pass

    def target_digest(self) -> str:
        return _sha256(
            json.dumps(
                {
                    "agent": self.target.agent,
                    "session": self.target.session,
                    "project": self.target.project,
                    "directory": self.target.directory,
                    "serverUrl": self.target.server_url,
                    "serverInstanceId": self.target.server_instance_id,
                },
                sort_keys=True,
                ensure_ascii=False,
            )
        )

    def bound(self) -> bool:
        info = self.api(self.route, None)
        if not isinstance(info, dict):
            return False
        loc = info.get("location") if isinstance(info.get("location"), dict) else {}
        time_info = info.get("time") if isinstance(info.get("time"), dict) else {}
        self.session_created = time_info.get("created")
        return (
            info.get("id") == self.target.session
            and info.get("projectID") == self.target.project
            and loc.get("directory") == self.target.directory
            and not time_info.get("archived")
            and not info.get("revert")
        )

    def dispatch_baseline(self, binding: dict[str, Any], inbox: Any, rows: Any) -> dict[str, Any]:
        """只在空闲边界派单。旧版本的列表不含 parentID，必须有连续可验证的上轮边界。"""
        if not isinstance(rows, list) or not isinstance(inbox, list):
            raise ValueError("bound_history_unavailable")
        head = rows[0] if rows else None
        if inbox or (rows and (
            not isinstance(head, dict) or head.get("type") != "idle" or not head.get("id")
            or head.get("sessionID", self.target.session) != self.target.session
            or not isinstance(head.get("time"), dict) or type(head["time"].get("created")) is not int
        )):
            raise ValueError("bound_session_busy")
        return {
            "bindingId": binding["bindingId"],
            "targetSha256": self.target_digest(),
            "sessionCreated": self.session_created,
            "previousIdle": head["id"] if head else None,
            "previousIdleAt": head["time"]["created"] if head else None,
        }

    def _matches(self, m: Any, mid: str, body: str, *, queued: bool = False) -> bool:
        if not isinstance(m, dict):
            return False
        if m.get("id") != mid or m.get("type") != "user":
            return False
        if (queued or "sessionID" in m) and m.get("sessionID") != self.target.session:
            return False
        src = m.get("payload", {}) if queued else m
        return isinstance(src, dict) and src.get("text") == body

    def check(self, mid: str, body: str) -> str:
        """只读三方核验（/message + /message/<mid> + /inbox）。"""
        try:
            if not self.bound():
                return "identity_mismatch"
            records = self.api(f"{self.route}/message", None)
            inbox = self.api(f"{self.route}/inbox", None)
            if not isinstance(records, list) or not isinstance(inbox, list):
                return "unknown"
            hits = [m for m in records if isinstance(m, dict) and m.get("id") == mid]
            pending = [m for m in inbox if isinstance(m, dict) and m.get("id") == mid]
            if len(hits) == 1 and not pending and self._matches(hits[0], mid, body, queued=False):
                event = self.api(f"{self.route}/message/{mid}", None)
                if self._matches(event, mid, body, queued=False) and self.bound():
                    return "delivered_verified"
            if not hits and len(pending) == 1 and self._matches(pending[0], mid, body, queued=True):
                return "queued"
        except Exception:
            return "unknown"
        return "unknown"

    def recheck(self, session: str, request_id: str, body: str) -> tuple[str, Optional[str]]:
        """严格只读重查：永不创建账本、永不写库、永不触发补发。"""
        if not request_id or not body or session != self.target.session:
            return "rejected", None
        state, mid = self.lookup(request_id, _sha256(body))
        if mid is None:
            return state, None
        return self.check(mid, body), mid

    def lookup(self, request_id: str, body_digest: str) -> tuple[str, Optional[str]]:
        """只读取原请求的路由、正文摘要与独占消息 ID。账本占位本身不能证明投递。"""
        if not self.ledger.is_file():
            return "unknown", None
        try:
            uri = self.ledger.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
                row = db.execute("SELECT route, body, mid FROM sent WHERE request=?", (request_id,)).fetchone()
            if not row:
                return "unknown", None
            if (row[0], row[1]) != (self.target_digest(), body_digest):
                return "conflict", None
            mid = str(row[2] or "")
            if not _MSG_ID_RE.fullmatch(mid):
                return "unknown", None
            return "reserved", mid
        except (OSError, sqlite3.Error, TypeError):
            return "unknown", None

    def send(
        self, session: str, request_id: str, body: str, *, binding: Optional[dict[str, Any]] = None,
        baseline: Optional[dict[str, Any]] = None,
    ) -> tuple[str, Optional[str]]:
        """每个请求只尝试一次 POST。登记通道传入入口处已核对定位的绑定快照。"""
        if not request_id or not body or session != self.target.session:
            return "rejected", None
        if baseline is not None and (
            not binding or binding.get("bindingId") != baseline.get("bindingId")
            or self.target_digest() != baseline.get("targetSha256")
        ):
            return "binding_revoked", None
        self._ensure_ledger()
        target_dig = self.target_digest()
        body_dig = _sha256(body)
        with closing(sqlite3.connect(str(self.ledger), timeout=5)) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT route, body, mid FROM sent WHERE request=?", (request_id,)).fetchone()
            if row:
                if (row[0], row[1]) != (target_dig, body_dig):
                    return "conflict", None
                mid = str(row[2])
            else:
                try:
                    if not self.ready() or not self.bound():
                        return "unavailable", None
                    mid = "msg_" + uuid.uuid4().hex
                    inbox = self.api(self.route + "/inbox", None)
                    rows = self.api(self.route + "/message", None)
                    if baseline is not None and self.dispatch_baseline(binding, inbox, rows) != baseline:
                        return "conflict", None
                    for existing in (inbox, rows):
                        if not isinstance(existing, list):
                            return "unavailable", None
                        if any(isinstance(m, dict) and m.get("id") == mid for m in existing):
                            return "conflict", None
                except Exception:
                    return "unavailable", None
                db.execute("INSERT INTO sent VALUES(?, ?, ?, ?)", (request_id, target_dig, body_dig, mid))
            db.commit()

        if not row:
            try:
                if not self.bound() or (baseline is not None and self.session_created != baseline["sessionCreated"]):
                    return "unavailable", mid
                # 仅登记通道需要核对绑定快照。锁外完成 GET，允许预检期间撤销。
                key = _binding_key(self.target.agent, session)
                guard = _registry_lock(key) if binding is not None else nullcontext()
                with guard:
                    # 同端点重新注册也会生成新的 bindingId，旧请求不能借用新授权。
                    if binding is not None and (
                        not binding.get("bindingId") or get_binding(self.target.agent, session) != binding
                    ):
                        return "binding_revoked", mid
                    if not self.ready():
                        return "unavailable", mid
                    self.post_attempted = True
                    result = self.api(
                        f"{self.route}/prompt",
                        {"id": mid, "text": body, "delivery": "queue", "resume": True},
                    )
                if not self._matches(result, mid, body, queued=True):
                    return "unknown", mid
            except Exception:
                return "unknown", mid
        return self.check(mid, body), mid


def _binding_key(agent: str, session: str) -> str:
    return f"{(agent or '').strip().lower()}:{(session or '').strip()}"


def bind_session(
    *,
    agent: str,
    session: str,
    server_url: str,
    project_id: str,
    directory: str,
    server_instance_id: str = "",
    workspace: str = "",
    host: str = "",
    tty: str = "",
    pane: str = "",
    window: str = "",
    owner_pid: Optional[int] = None,
    verify_live: bool = True,
) -> dict[str, Any]:
    """登记一条可信的原 Agent 会话后台通道绑定（默认先核验服务端真实会话归属）。"""
    agent_l = (agent or "").strip().lower()
    sess = (session or "").strip()
    if agent_l not in BOUND_PROTOCOLS:
        raise ValueError("unsupported_bound_session_agent")
    if not valid_session(sess):
        raise ValueError("invalid_session")
    clean_url = _validate_loopback_url(server_url)
    proj = (project_id or "").strip()
    dir_s = (directory or "").strip()
    if not proj or not dir_s:
        raise ValueError("missing_project_or_directory")
    inst_id = (server_instance_id or "").strip() or f"loopback:{urllib.parse.urlparse(clean_url).port}"

    if owner_pid is not None and not _pid_alive(owner_pid):
        raise ValueError("owner_process_not_alive")

    if verify_live:
        api = _make_http_api(clean_url)
        target = BoundTarget(
            agent=agent_l,
            session=sess,
            project=proj,
            directory=dir_s,
            server_url=clean_url,
            server_instance_id=inst_id,
        )
        client = OpenCodeOriginalSession(api, target, _ledger_path(), lambda: _pid_alive(owner_pid))
        if not client.bound():
            raise ValueError("session_identity_mismatch")

    now = int(time.time())
    rec = {
        "bindingId": "bind_" + uuid.uuid4().hex[:16],
        "agent": agent_l,
        "session": sess,
        "protocol": BOUND_PROTOCOLS[agent_l],
        "serverUrl": clean_url,
        "serverInstanceId": inst_id,
        "projectId": proj,
        "directory": dir_s,
        "workspace": (workspace or dir_s).strip(),
        "host": (host or "").strip(),
        "tty": (tty or "").strip(),
        "pane": (pane or "").strip(),
        "window": (window or "").strip(),
        "ownerPid": int(owner_pid) if owner_pid is not None else None,
        "createdAt": now,
        "revokedAt": None,
    }
    key = _binding_key(agent_l, sess)
    with _registry_lock(key), _registry_lock():
        reg = _load_registry_unlocked()
        reg["bindings"][key] = rec
        _atomic_write_json(_bindings_path(), reg)
    return dict(rec)


def unbind_session(agent: str, session: str) -> dict[str, Any]:
    """等待本会话已获授权的 POST 调用结束后撤销绑定，保留历史记录便于只读复查。"""
    key = _binding_key(agent, session)
    with _registry_lock(key), _registry_lock():
        reg = _load_registry_unlocked()
        rec = reg["bindings"].get(key)
        if not isinstance(rec, dict):
            raise ValueError("binding_not_found")
        rec["revokedAt"] = int(time.time())
        reg["bindings"][key] = rec
        _atomic_write_json(_bindings_path(), reg)
        return dict(rec)


def get_binding(agent: str, session: str, *, include_revoked: bool = False) -> Optional[dict[str, Any]]:
    key = _binding_key(agent, session)
    reg = _load_registry_unlocked()
    rec = reg.get("bindings", {}).get(key)
    if not isinstance(rec, dict):
        return None
    if not include_revoked and rec.get("revokedAt"):
        return None
    return dict(rec)


def list_bindings(*, include_revoked: bool = False) -> list[dict[str, Any]]:
    reg = _load_registry_unlocked()
    out: list[dict[str, Any]] = []
    for rec in reg.get("bindings", {}).values():
        if not isinstance(rec, dict):
            continue
        if not include_revoked and rec.get("revokedAt"):
            continue
        item = dict(rec)
        item["ownerAlive"] = _pid_alive(item.get("ownerPid"))
        out.append(item)
    out.sort(key=lambda x: int(x.get("createdAt") or 0), reverse=True)
    return out


def _normalize_host_label(raw: str) -> str:
    s = (raw or "").strip().lower()
    if s.endswith(".app"):
        s = s[:-4]
    return s


def _binding_locator_matches(binding: dict[str, Any], task: dict[str, Any]) -> bool:
    """若调用方显式传了 tty / pane / tab / window / app，必须与绑定归属一致，防止错投到同名或不同宿主会话。"""
    for b_key, t_key in (("tty", "callerTty"), ("pane", "callerPane"), ("tab", "callerTab"), ("window", "callerWindow")):
        b_val = str(binding.get(b_key) or "").strip()
        t_val = str(task.get(t_key) or "").strip()
        if t_val:
            if not b_val or b_val != t_val:
                return False
    b_host = _normalize_host_label(str(binding.get("host") or ""))
    t_app = _normalize_host_label(str(task.get("callerApp") or ""))
    policy = task.get("routePolicy") or {}
    mode = task.get("resolvedWakeMode") or task.get("wakeMode")
    # app 不能借用终端绑定。主动指定宿主时，缺少登记信息也不能证明匹配。
    if mode in ("app", "desktop") and (b_host != "opencode" or t_app != b_host):
        return False
    if t_app and b_host != t_app and (b_host or policy.get("requestedApp") or mode != "tui"):
        return False
    return True


def bound_client(
    binding: dict[str, Any], api_override: Optional[Callable] = None,
    can_post: Optional[Callable[[], bool]] = None,
) -> OpenCodeOriginalSession:
    target = BoundTarget(
        agent=binding["agent"], session=binding["session"], project=binding["projectId"],
        directory=binding["directory"], server_url=binding["serverUrl"],
        server_instance_id=binding["serverInstanceId"],
    )
    api = api_override or _make_http_api(target.server_url)
    return OpenCodeOriginalSession(
        api, target, _ledger_path(),
        lambda: _pid_alive(binding.get("ownerPid")) and (can_post is None or can_post()),
    )


def deliver_to_bound_session(
    task: dict[str, Any],
    message: str,
    *,
    verify_timeout: float = 1.5,
    can_post: Optional[Callable[[], bool]] = None,
    api_override: Optional[Callable[[str, Optional[dict[str, Any]]], Any]] = None,
) -> dict[str, Any]:
    """向已显式绑定的原 Agent 会话执行纯后台投递与三方实收核验。"""
    caller_agent = str(task.get("callerAgent") or "").strip().lower()
    caller_session = str(task.get("callerSession") or "").strip()
    req_id = str(task.get("task") or "").strip() or f"send-{uuid.uuid4().hex[:12]}"

    binding = get_binding(caller_agent, caller_session, include_revoked=True)
    if not binding:
        return {
            "status": "not_queued",
            "wakeChannel": "bound_original_session",
            "deliveryState": "rejected",
            "receiptVerified": False,
            "receiptDetail": "binding_not_found",
            "autoResendAllowed": False,
        }
    if (binding.get("revokedAt") or binding.get("agent") != caller_agent
            or binding.get("session") != caller_session or binding.get("protocol") != "opencode_http"):
        return {
            "status": "not_queued",
            "wakeChannel": "bound_original_session",
            "bindingId": binding.get("bindingId"),
            "deliveryState": "binding_revoked",
            "receiptVerified": False,
            "receiptDetail": "binding_revoked",
            "autoResendAllowed": False,
        }
    if not _binding_locator_matches(binding, task):
        return {
            "status": "deferred_window_mismatch",
            "wakeChannel": "bound_original_session",
            "bindingId": binding.get("bindingId"),
            "deliveryState": "rejected",
            "receiptVerified": False,
            "receiptDetail": "bound_locator_mismatch",
            "autoResendAllowed": False,
        }

    client = bound_client(binding, api_override, can_post)
    state, mid = client.send(
        caller_session, req_id, message, binding=binding, baseline=task.get("_boundBaseline"),
    )
    deadline = time.monotonic() + max(0.0, float(verify_timeout))
    while state == "queued" and time.monotonic() < deadline:
        time.sleep(0.05)
        state, mid = client.recheck(caller_session, req_id, message)

    verified = state == "delivered_verified"
    if verified:
        status = "woken"
    elif state == "queued":
        status = "queued"
    elif state == "unknown":
        status = "unknown"
    else:
        status = "not_queued"

    return {
        "status": status,
        "wakeChannel": "bound_original_session",
        "bindingId": binding.get("bindingId"),
        "requestId": req_id,
        "messageId": mid,
        **({"postAttempted": client.post_attempted} if "_boundBaseline" in task else {}),
        "deliveryState": state,
        "receiptVerified": verified,
        "receiptDetail": state,
        "autoResendAllowed": False,
    }


def recheck_bound_delivery(
    *,
    agent: str,
    session: str,
    request_id: str,
    message: str,
    api_override: Optional[Callable[[str, Optional[dict[str, Any]]], Any]] = None,
) -> dict[str, Any]:
    """独立只读复核接口：不建库、不发 POST，仅验证历史请求是否已在原会话收录。"""
    agent_l = (agent or "").strip().lower()
    sess = (session or "").strip()
    binding = get_binding(agent_l, sess, include_revoked=True)
    if not binding:
        return {
            "agent": agent_l,
            "session": sess,
            "requestId": request_id,
            "deliveryState": "unknown",
            "receiptVerified": False,
            "receiptDetail": "binding_not_found",
            "autoResendAllowed": False,
        }
    if binding.get("agent") != agent_l or binding.get("session") != sess:
        raise ValueError("session_identity_mismatch")
    client = bound_client(binding, api_override)
    state, mid = client.recheck(sess, request_id, message)
    return {
        "agent": agent_l,
        "session": sess,
        "bindingId": binding.get("bindingId"),
        "revoked": bool(binding.get("revokedAt")),
        "requestId": request_id,
        "messageId": mid,
        "deliveryState": state,
        "receiptVerified": state == "delivered_verified",
        "receiptDetail": state,
        "autoResendAllowed": False,
    }
