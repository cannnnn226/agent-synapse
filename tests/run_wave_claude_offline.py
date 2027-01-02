"""用私有 Wave 后端、真实 Claude Code 和回环模拟模型验证按 ID 续聊。仅作为独立脚本运行。"""

from pathlib import Path
import base64
import hashlib
import http.client
import http.server
import select
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from unittest.mock import patch

if (
    __name__ != "__main__"
    or not __debug__
    or not sys.flags.isolated
    or len(sys.argv) != 3
    or sys.argv[2] not in ("mcp", "cli")
):
    raise SystemExit(
        '/usr/bin/python3 -IB tests/run_wave_claude_offline.py "$(command -v claude)" [cli|mcp]'
    )
source = Path(__file__).resolve().parents[1]
assert (source / "synapse/terminal_session.py").is_file()
sys.dont_write_bytecode = True
sys.path.insert(0, str(source.resolve()))
from synapse import adapters, bus, claude_peer, config, terminal_session

entry = sys.argv[2]

# 在临时 HOME 中运行时不继承用户的 Node 启动参数。只载入显式指定的测试依赖。
node = shutil.which("node")
node_modules = os.environ.get("SYNAPSE_TEST_NODE_MODULES")
if not node or not node_modules:
    raise SystemExit("missing_node_or_xterm_dependency (SYNAPSE_TEST_NODE_MODULES, docs/testing-e2e.md)")
modules = Path(node_modules).resolve(strict=True)
package = json.loads((modules / "@xterm/xterm/package.json").read_text())
assert package["name"] == "@xterm/xterm" and package["version"] == "6.0.0"


lab = tempfile.TemporaryDirectory(prefix="synapse-wave-", dir="/private/tmp")
home = Path(lab.name).resolve()
bin = Path(sys.argv[1]).resolve(strict=True)
assert sys.platform == "darwin"
assert bin.is_file() and bin.name in ("claude.exe", "claude")
assert bin.parent.name == "bin" and bin.parent.parent.parts[-2:] == ("@anthropic-ai", "claude-code")
assert all(all(c.isalnum() or c in "/@._-" for c in str(path)) for path in (home, bin))
manifest = bin.parent.parent / "package.json"
assert (
    manifest.resolve() == manifest and json.loads(manifest.read_text())["name"] == "@anthropic-ai/claude-code"
)
subprocess.run(
    [
        "/usr/bin/codesign",
        "--verify",
        "--strict",
        '-R=identifier "com.anthropic.claude-code" and anchor apple generic and certificate leaf[subject.OU] = "Q6L2SF6YDW"',
        str(bin),
    ],
    check=True,
)


class Handler(http.server.BaseHTTPRequestHandler):
    counter = 0
    with_message = 0

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"models":[]}')

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def do_POST(self):
        data = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        # 第三次请求带前文，按当前用户消息计数，避免把历史中的续聊误算为再次投递。
        last = json.dumps(json.loads(data)["messages"][-1]["content"])
        tagged = "only-after-queue" in last
        print(
            json.dumps(dict(local_request=Handler.counter + 1, bytes=len(data), last_is_followup=tagged)),
            flush=True,
        )
        Handler.counter += 1
        Handler.with_message += int(tagged)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        content = (
            "output-queue-OK" if tagged else ("draft-OK" if "LOCALDRAFT88K9" in last else "output-first-OK")
        )
        mid = "msg_" + str(Handler.counter)
        msg = dict(
            type="message",
            id=mid,
            role="assistant",
            model="claude-sonnet-4-6",
            content=[],
            stop_reason=None,
            stop_sequence=None,
            usage=dict(input_tokens=4, output_tokens=1),
        )
        events = [
            dict(type="message_start", message=msg),
            dict(type="content_block_start", index=0, content_block=dict(type="text", text="")),
            dict(type="content_block_delta", index=0, delta=dict(type="text_delta", text=content)),
            dict(type="content_block_stop", index=0),
            dict(
                type="message_delta",
                delta=dict(stop_reason="end_turn", stop_sequence=None),
                usage=dict(output_tokens=5),
            ),
            dict(type="message_stop"),
        ]
        for e in events:
            self.wfile.write(("event: " + e["type"] + "\ndata: " + json.dumps(e) + "\n\n").encode())
        self.wfile.flush()


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
port = server.server_port
profile = """(version 1)
(allow default)
(deny network*)
(allow network-outbound (remote ip "localhost:*"))
(allow network-bind (local ip "localhost:*"))
(allow network-inbound (local ip "localhost:*"))
(allow system-socket)
(allow network* (subpath "%s"))
(deny file-write*)
(allow file-write* (subpath "%s") (subpath "/dev"))
(deny file-read* (subpath "/Users") (subpath "/Library/Keychains"))
(allow file-read-metadata)
(allow file-read* (subpath "%s") (subpath "%s"))
(deny mach-lookup (global-name "com.apple.windowserver.active") (global-name "com.apple.WindowServer") (global-name "com.apple.LaunchServices") (global-name "com.apple.securityd"))
(deny appleevent-send)
(deny process-exec (subpath "/Applications") (subpath "/Users"))
(allow process-exec (literal "%s") (subpath "/Applications/Wave.app/Contents/Resources/app.asar.unpacked/dist/bin"))
(deny process-exec (literal "/bin/launchctl") (literal "/usr/bin/osascript") (literal "/usr/bin/open") (literal "/usr/bin/pbcopy") (literal "/usr/bin/pbpaste") (literal "/usr/sbin/screencapture") (literal "/usr/bin/curl") (literal "/usr/bin/ssh"))
""" % (home, home, home, bin.parent.parent, bin)
env = dict(
    HOME=str(home),
    PATH="/usr/bin:/bin",
    TMPDIR=str(home),
    CLAUDE_CODE_TMPDIR=str(home),
    NO_PROXY="*",
    no_proxy="*",
    XDG_CONFIG_HOME=str(home),
    LANG="en_US.UTF-8",
    TERM="xterm-256color",
    SHELL="/bin/zsh",
    CODEX_HOME=str(home),
    CLAUDE_CONFIG_DIR=str(home),
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
    DISABLE_AUTOUPDATER="1",
    ANTHROPIC_BASE_URL=f"http://127.0.0.1:{port}",
    ANTHROPIC_API_KEY="offline-fake",
)
(home / ".claude.json").write_text(
    json.dumps(
        dict(
            hasCompletedOnboarding=True,
            theme="dark",
            customApiKeyResponses=dict(approved=["offline-fake"]),
            projects={str(home): dict(hasTrustDialogAccepted=True)},
        )
    )
)
sid = str(uuid.uuid4())

env.update(
    XDG_RUNTIME_DIR=str(home),
    XDG_DATA_HOME=str(home),
    XDG_CACHE_HOME=str(home),
    SYNAPSE_DISABLE_LAUNCHCTL="1",
    SYNAPSE_HOME=str(home / "synapse"),
    SYNAPSE_RECEIPT_TIMEOUT="1",
    PWD=str(home),
)

res = Path("/Applications/Wave.app/Contents/Resources")
dist = res / "app.asar.unpacked/dist"
srv = dist / "bin/wavesrv.arm64"
assert srv.is_file() and srv.resolve() == srv
subprocess.run(
    [
        "/usr/bin/codesign",
        "--verify",
        "--strict",
        '-R=identifier wavesrv and anchor apple generic and certificate leaf[subject.OU] = "M4LA8V687Y"',
        str(srv),
    ],
    check=True,
)


def sha(f):
    h = hashlib.sha256()
    with f.open("rb") as b:
        for x in iter(lambda: b.read(131072), b""):
            h.update(x)
    return h.hexdigest()


print(
    json.dumps(
        {
            "wave_signed": True,
            "wave_sha256": sha(srv),
            "claude_sha256": sha(bin),
            "claude_package_version": json.loads((bin.parent.parent / "package.json").read_text())["version"],
            "source_sha256": {
                file: sha(source / "synapse" / file)
                for file in (
                    "cli.py",
                    "mcp_runtime.py",
                    "mcp_server.py",
                    "adapters.py",
                    "bus.py",
                    "claude_peer.py",
                    "terminal_session.py",
                    "terminal_bg.py",
                    "config.py",
                )
            },
        }
    ),
    flush=True,
)
# 认证仅用本次新进程的一次性随机值，不接入任何现有 Wave 服务。
key = secrets.token_urlsafe(32)
wcfg = home / "cfg"
wcfg.mkdir()
(wcfg / "settings.json").write_text(
    json.dumps({"telemetry:enabled": False, "autoupdate:enabled": False, "term:localshellpath": "/bin/zsh"})
)
wenv = {
    **env,
    "WAVETERM_CONFIG_HOME": str(wcfg),
    "WAVETERM_DATA_HOME": str(home / "data"),
    "WAVETERM_APP_PATH": str(dist),
    "WAVETERM_RESOURCES_PATH": str(res),
    "WAVETERM_NOPING": "1",
    "WAVETERM_AUTH_KEY": key,
}
launch = home / "start.sh"
launch.write_text(
    "#!/bin/sh\n"
    + shlex.join(
        [
            "exec",
            "/usr/bin/env",
            "-i",
            *[k + "=" + v for k, v in env.items()],
            str(bin),
            "--session-id",
            sid,
            "--no-chrome",
            "--strict-mcp-config",
            "--setting-sources",
            "user",
        ]
    )
    + "\n"
)
launch.chmod(0o700)


class RPC:
    def __init__(self, ws):
        self.sock = socket.create_connection(("127.0.0.1", ws), timeout=5)
        self.f = self.sock.makefile("rb")
        client = str(uuid.uuid4())
        nonce = base64.b64encode(secrets.token_bytes(16)).decode()
        self.sock.sendall(
            (
                f"GET /ws?stableid={client} HTTP/1.1\r\nHost: 127.0.0.1:{ws}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {nonce}\r\nSec-WebSocket-Version: 13\r\nX-AuthKey: {key}\r\n\r\n"
            ).encode()
        )
        assert b"101 " in self.f.readline()
        while self.f.readline() not in (b"\r\n", b""):
            pass

    def frame(self, b, op=1):
        mask = secrets.token_bytes(4)
        header = bytes([128 + op])
        header += bytes([128 + len(b)]) if len(b) < 126 else b"\xfe" + struct.pack("!H", len(b))
        self.sock.sendall(header + mask + bytes(v ^ mask[i % 4] for i, v in enumerate(b)))

    def call(self, cmd, data):
        req = str(uuid.uuid4())
        self.frame(
            json.dumps(
                dict(
                    wscommand="rpc",
                    message=dict(reqid=req, command=cmd, route="wavesrv", data=data, timeout=4000),
                )
            ).encode()
        )
        while True:
            op, n = self.f.read(2)
            assert op & 128 and not n & 128
            if n == 126:
                n = struct.unpack("!H", self.f.read(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self.f.read(8))[0]
            raw = self.f.read(n)
            if op == 137:
                self.frame(raw, 10)
                continue
            assert op in (129, 130)
            obj = json.loads(raw)
            if obj.get("type") == "error":
                raise ValueError("ws error")
            if obj.get("eventtype") != "rpc":
                continue
            msg = obj.get("data", {})
            if msg.get("resid") == req:
                if msg.get("error"):
                    raise ValueError(str(msg["error"]).replace(key, "[omitted]")[:150])
                return msg.get("data")

    def close(self):
        self.f.close()
        self.sock.close()


def wait(cond, what, timeout=14):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        if proc.poll() is not None:
            raise RuntimeError("wavesrv exited")
        if cond():
            return
        time.sleep(0.12)
    raise TimeoutError(what)


def log(info):
    print(json.dumps(info, ensure_ascii=False), flush=True)


ports = []


def collect():
    for b in proc.stderr:
        x = b.decode(errors="replace").strip()
        m = re.search(
            r"WAVESRV-ESTART ws:127\.0\.0\.1:(\d+) web:127\.0\.0\.1:(\d+) version:([\d.]+) buildtime:(\d+)", x
        )
        if m:
            ports.append(m.groups())


def read(block):
    assert str(uuid.UUID(block)) == block
    # 终端正在刷新时，Wave 偶尔返回不完整的文件。只对只读 GET 重新取一次完整快照。
    # 不拼接残包，不重试输入、发送或回车。
    for attempt in range(2):
        assert proc.poll() is None
        c = http.client.HTTPConnection("127.0.0.1", web, timeout=3)
        try:
            c.request("GET", f"/wave/file?zoneid={block}&name=term", headers={"X-AuthKey": key})
            resp = c.getresponse()
            assert resp.status in (200, 204)
            return resp.read()
        except http.client.IncompleteRead:
            if attempt:
                raise
            log(dict(retry="incomplete_read_only_snapshot"))
            time.sleep(0.12)
        finally:
            c.close()


def check_screen(before, answered, stable, other, answer, draft):
    """向 xterm 内存实例提供隔离测试数据。屏幕复核失败时禁止把字节到达算作通过。"""
    packet = {
        k: base64.b64encode(v).decode("ascii")
        for k, v in (("before", before), ("answered", answered), ("stable", stable), ("other", other))
    }
    packet.update(answer=answer.decode(), draft=draft)
    proof = subprocess.run(
        [node, str(source / "tests/verify_wave_screen.cjs")],
        input=json.dumps(packet),
        text=True,
        stdout=subprocess.PIPE,
        env={"HOME": str(home), "SYNAPSE_TEST_NODE_MODULES": str(modules), "PATH": "/usr/bin:/bin"},
        cwd=home,
        check=True,
        timeout=10,
    )
    log(dict(xterm=json.loads(proof.stdout)))


def enter(block, text, *, channel=None):
    (channel or rpc).call(
        "controllerinput", dict(blockid=block, inputdata64=base64.b64encode(text.encode()).decode())
    )
    time.sleep(0.45)


def service(name, method, *args):
    assert proc.poll() is None
    c = http.client.HTTPConnection("127.0.0.1", web, timeout=3)
    try:
        c.request(
            "POST",
            "/wave/service",
            json.dumps(dict(service=name, method=method, args=args)).encode(),
            headers={"X-AuthKey": key, "Content-Type": "application/json"},
        )
        resp = c.getresponse()
        assert resp.status == 200
        obj = json.loads(resp.read())
        if obj.get("error"):
            raise ValueError(obj["error"][:150])
        return obj.get("data")
    finally:
        c.close()


class SynapseClient:
    """独立 CLI 进程或常驻 MCP。保留发送 PID，供 Claude 原会话交叉核验。"""

    worker = None
    sender_pid = None
    sequence = 0

    def _start(self, args):
        child_env = dict(
            env, SYNAPSE_DISABLE_AUTO_RECOVERY="1", SYNAPSE_NOTIFICATION_SINK=str(home / "notify.jsonl")
        )
        return subprocess.Popen(
            [sys.executable, "-B", "-m", "synapse.cli", *args],
            cwd=source,
            env=child_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )

    def cli(self, args, text=""):
        with self._start(args) as child:
            try:
                stdout, _ = child.communicate(text.encode(), timeout=25)
            except BaseException:
                child.kill()
                child.wait()
                raise
            assert child.returncode == 0, (args[0], child.returncode)
            if args[0] == "send":
                self.sender_pid = child.pid
            log(dict(entrypoint=args[0], process=child.pid, status=child.returncode))
            return json.loads(stdout)

    def _rpc(self, method, params, notify=False):
        msg = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            self.sequence += 1
            msg["id"] = self.sequence
        self.worker.stdin.write((json.dumps(msg) + "\n").encode())
        self.worker.stdin.flush()
        if not notify:
            assert select.select([self.worker.stdout], [], [], 25)[0], method
            response = json.loads(self.worker.stdout.readline())
            assert response["id"] == self.sequence and "error" not in response, method
            return response["result"]

    def mcp(self, action, caller, **kwargs):
        if self.worker is None:
            self.worker = self._start(["mcp"])
            monitored.add(self.worker.pid)
            hello = self._rpc(
                "initialize",
                {"protocolVersion": "2025-03-26", "clientInfo": {"name": "synapse-offline", "version": "1"}},
            )
            assert hello["serverInfo"]["name"] == "agent-synapse"
            self._rpc("notifications/initialized", {}, notify=True)
            tools = self._rpc("tools/list", {})
            assert "synapse_send" in {tool["name"] for tool in tools["tools"]}
        result = self._rpc(
            "tools/call", {"name": "synapse_" + action, "arguments": {"from": caller, **kwargs}}
        )
        assert not result.get("isError"), action
        reg = json.loads((home / "synapse" / "runtime" / f"mcp-{self.worker.pid}.json").read_text())
        assert reg["pid"] == self.worker.pid and reg["workerPid"] > 0
        monitored.add(reg["workerPid"])
        if action == "send":
            self.sender_pid = reg["workerPid"]
        log(dict(entrypoint=action, process=self.worker.pid, worker=reg["workerPid"]))
        return json.loads(result["content"][0]["text"])

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if self.worker is None:
            return
        with self.worker:
            try:
                self.worker.communicate(timeout=12)
            except BaseException:
                self.worker.kill()
                self.worker.wait()
                raise
            assert self.worker.returncode == 0


def run():
    (window,) = service("client", "GetClientData")["windowids"]
    work = service("window", "GetWindow", window)["workspaceid"]
    tab = service("workspace", "CreateTab", work, "runtime", False)
    log(dict(tab=tab))

    def blocks():
        return [b for b in (rpc.call("blockslist", dict(workspaceid=work)) or []) if b["tabid"] == tab]

    if not any(b["meta"].get("view") == "term" for b in blocks()):
        rpc.call("createblock", dict(tabid=tab, blockdef=dict(meta=dict(view="term", controller="shell"))))
    log(dict(blocks=[(b["blockid"], b["meta"].get("view"), b["meta"].get("controller")) for b in blocks()]))
    target = next(b["blockid"] for b in blocks() if b["meta"].get("view") == "term")
    rpc.call(
        "controllerresync", dict(blockid=target, tabid=tab, rtopts=dict(termsize=dict(rows=48, cols=145)))
    )
    wait(lambda: read(target), "shell")
    time.sleep(0.8)
    enter(target, "exec " + str(launch) + "\r")
    wait(lambda: b"Claude" in read(target) and any((home / "sessions").glob("*.json")), "interactive")
    screen = read(target)
    log(
        dict(
            size=len(screen),
            claude=b"Claude" in screen,
            reg=[p.name for p in (home / "sessions").glob("*.json")],
        )
    )
    with patch.dict(os.environ, env, clear=True):
        before = claude_peer.locate(sid, "wave")
    log(dict(peer=bool(before)))
    assert before is not None
    enter(target, "first-localtest")
    enter(target, "\r")
    wait(lambda: b"output-first-OK" in read(target), "first")
    log(dict(answer=True))
    draft = "LOCALDRAFT88K9"
    enter(target, draft)
    wait(lambda: draft.encode() in read(target), "draft")
    other_tab = service("workspace", "CreateTab", work, "isolation", True)

    def active():
        return service("workspace", "GetWorkspace", work)["activetabid"]

    entries = lambda: [
        b
        for b in rpc.call("blockslist", dict(workspaceid=work))
        if b["tabid"] == other_tab and b["meta"].get("view") == "term"
    ]
    if not entries():
        rpc.call(
            "createblock", dict(tabid=other_tab, blockdef=dict(meta=dict(view="term", controller="shell")))
        )
    other = entries()[0]["blockid"]
    assert other_tab != tab and active() == other_tab and other != target
    rpc.call(
        "controllerresync",
        dict(blockid=other, tabid=other_tab, rtopts=dict(termsize=dict(rows=48, cols=145))),
    )
    wait(lambda: read(other), "other shell")
    time.sleep(0.9)
    capture = home / "other.bin"
    enter(other, "stty raw -echo && exec /bin/cat > " + str(capture) + "\r")
    wait(capture.exists, "other ready")

    def measure(p):
        row = terminal_session._processes()[p.pid]
        return dict(
            pid=p.pid,
            tty=p.tty,
            started=p.started,
            registered=p.registered,
            socket_inode=p.inode,
            parent=row.parent,
        )

    def record_rows():
        (path,) = list((home / "projects").glob("*/" + sid + ".jsonl"))
        return [(n, json.loads(line)) for n, line in enumerate(path.read_text().splitlines(), 1) if line]

    body = "only-after-queue\nfrom-synapse-wave"
    with patch.dict(os.environ, env, clear=True), SynapseClient() as client:
        config_obj = config.default_config()
        config_obj["agentTerminals"]["claude"] = "Wave"
        config_obj["agentWakeModes"]["claude"] = "tui"
        config_obj["agentWakeModes"]["codex"] = "app"
        config.save_config(config_obj)
        assert before == claude_peer.locate(sid, "wave")
        identity = measure(before)
        monitored.add(before.pid)
        log(dict(before=identity, other_block=other, active_tab=active()))
        assert identity["parent"] == proc.pid and terminal_session._executable(before.pid) == str(bin)
        assert terminal_session._host(before.pid, terminal_session._processes()) == "wave"
        target_id = "claude:" + sid
        caller = "codex:" + str(uuid.uuid4())
        log(dict(entry=entry))
        if entry == "mcp":
            prepared = client.mcp("prepare", caller, to=target_id, prompt=body, returnVia="inline")
        else:
            prepared = client.cli(
                ["prepare", "--from", caller, "--to", target_id, "--return-via", "inline", "--no-flash"], body
            )
        prompt = prepared["marker"] + body
        old = read(target)
        ans = b"output-queue-OK"
        assert ans not in old and b"output-first-OK" in old and draft.encode() in old
        assert Handler.with_message == 0 and Handler.counter == 1
        assert active() == other_tab and not capture.stat().st_size
        # 续聊期间只走产品接口，不再向 Wave 写入。
        if entry == "mcp":
            result = client.mcp(
                "send",
                caller,
                to=target_id,
                text=prompt,
                mode="auto",
                noFlash=True,
                task=prepared["task"],
                waitTimeoutSeconds=0,
            )
        else:
            result = client.cli(
                ["send", "--from", caller, "--to", target_id, "--mode", "tui", "--no-flash", "--text", prompt]
            )
        log(
            {
                k: result.get(k)
                for k in (
                    "status",
                    "wakeChannel",
                    "receiptAnchor",
                    "deliveryState",
                    "receiptVerified",
                    "receiptDetail",
                    "terminalVisibilityVerified",
                )
            }
        )
        wait(lambda: ans in read(target)[len(old) :], "new PTY answer")
        time.sleep(0.6)
        now = claude_peer.locate(sid, "wave")
        new = read(target)
        assert new.startswith(old)
        delta = new[len(old) :]
        key_id = prepared["task"]
        if entry == "mcp":
            client.mcp("confirm", caller, task=key_id, noLaunch=True)
            public = client.mcp("result", caller, task=key_id, waitSeconds=5)
        else:
            client.cli(["confirm", key_id, "--from", caller, "--no-launch"])
            public = client.cli(["result", key_id, "--from", caller, "--wait", "5"])
        log(
            dict(
                event=public.get("event"),
                observed_answer=public.get("text"),
                sequence=public.get("replySequence"),
            )
        )
        task = bus.load_task(key_id)
        adapter = adapters.ClaudeTargetAdapter()
        task["binding"] = adapter.bind(task)
        reply = adapter.observe(task)
        after = measure(now)
        log(
            dict(
                after=after,
                active_tab=active(),
                observe=dict(kind=reply.kind, text=reply.text, line=reply.sequence),
            )
        )

        def evidence(blob, needle):
            i = blob.find(needle)
            if i < 0:
                return None
            region = blob[max(0, i - 9) : i + len(needle) + 10]
            return dict(offset=i, match=needle.decode(), raw_hex=region.hex())

        log(
            dict(
                block=target,
                source="/wave/file?name=term",
                baseline_bytes=len(old),
                total_bytes=len(new),
                delta_bytes=len(delta),
                baseline_draft=evidence(old, draft.encode()),
                baseline_answer=evidence(old, b"output-first-OK"),
                delta_answer=evidence(delta, ans),
                delta_draft=evidence(delta, draft.encode()),
                delta_sha256=hashlib.sha256(delta).hexdigest(),
            )
        )
        rows = record_rows()
        index = result.get("receiptAnchor")
        events = dict(rows)
        peer_event = events[index]
        sender = peer_event.get("origin", {}).get("verifiedPeerPid")
        queued = [
            n
            for n, r in rows
            if r.get("sessionId") == sid
            and r.get("type") == "queue-operation"
            and r.get("operation") == "enqueue"
            and r.get("content") == prompt
        ]
        answers = [
            n
            for n, r in rows
            if r.get("sessionId") == sid
            and r.get("type") == "assistant"
            and any(b.get("text") == "output-queue-OK" for b in r["message"].get("content", []))
        ]
        log(
            dict(
                queue=queued,
                peer=index,
                verified_sender=sender,
                synapse_pid=client.sender_pid,
                answers=answers,
            )
        )
        check = dict(
            same_wave_writer=now == before and identity == after and after["parent"] == proc.pid,
            native_peer_only=result["wakeChannel"] == claude_peer.CHANNEL,
            authoritative_receipt=result.get("receiptVerified") is True
            and result.get("deliveryState") == "delivered_verified",
            ordered_proof=len(queued) == len(answers) == 1
            and queued[0] < index < answers[0]
            and sender == client.sender_pid
            and sender != os.getpid()
            and peer_event["sessionId"] == sid,
            fake_model_received_once=Handler.with_message == 1 and Handler.counter == 2,
            original_pty_new_answer=ans in delta,
            public_result=public.get("event") == "stop"
            and public.get("text") == ans.decode()
            and public.get("replySequence") == reply.sequence
            and public.get("to") == target_id,
            unchanged_prefix=new.startswith(old),
            other_pane_no_input=capture.stat().st_size == 0,
            other_pane_no_answer=ans not in read(other),
            other_tab_still_active=active() == other_tab,
            original_answer=reply.kind == "stop" and reply.text == "output-queue-OK",
            no_notification=not (home / "notify.jsonl").exists(),
            visibility_unclaimed=result.get("terminalVisibilityVerified") is False,
        )
        log(dict(checks=check))
        assert all(check.values())
        time.sleep(2)
        check_screen(old, new, read(target), read(other), ans, draft)
        assert active() == other_tab and claude_peer.locate(sid, "wave") == before

        # 仅在全部测量完成后，以一次空回车验证原草稿仍是当前输入。
        def draft_events():
            return [
                n
                for n, r in record_rows()
                if r.get("sessionId") == sid
                and r.get("type") == "user"
                and r.get("message", {}).get("content") == draft
            ]

        assert not draft_events()
        # 结果观察期间不读取设置终端时的 WebSocket，服务端可能已因心跳超时关闭它。
        # 用新连接发送唯一一次测试回车。断线只报错，绝不重发。
        postcheck = RPC(int(ws))
        try:
            assert active() == other_tab and claude_peer.locate(sid, "wave") == before
            enter(target, "\r", channel=postcheck)
        finally:
            postcheck.close()
        wait(lambda: len(draft_events()) == 1, "exact draft")
        assert not capture.stat().st_size and active() == other_tab
        log(
            dict(
                postcheck="single CR only",
                exact_draft_submitted=True,
                draft_line=draft_events()[0],
                other_bytes=capture.stat().st_size,
            )
        )
        wait(lambda: Handler.counter >= 3, "postcheck model")
        time.sleep(0.5)
        assert Handler.with_message == 1 and Handler.counter == 3
        log(dict(verified=True, graphical=False, followup_requests=Handler.with_message))


monitored = set()
rpc = None
proc = subprocess.Popen(
    ["/usr/bin/sandbox-exec", "-p", profile, str(srv)],
    env=wenv,
    cwd=home,
    start_new_session=True,
    stdin=subprocess.PIPE,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.PIPE,
)
threading.Thread(target=collect, daemon=True).start()
try:
    wait(lambda: ports, "boot", 8)
    ws, web, version, build = ports[0]
    assert terminal_session._executable(proc.pid) == str(srv)
    log(dict(wavesrv=str(srv), version=version, build=build, pid=proc.pid, session=sid))
    rpc = RPC(int(ws))
    run()
except BaseException:
    print(json.dumps({"failure": "test failed", "wave_exited": proc.poll() is not None}))
    raise
finally:
    if rpc:
        rpc.close()
    proc.stdin.close()
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    server.shutdown()
    server.server_close()
    lab.cleanup()

    def running():
        return sorted(p for p in monitored.union({proc.pid}) if terminal_session._executable(p))

    for _ in range(20):
        if not running():
            break
        time.sleep(0.1)
    log(
        dict(
            wave_exited=proc.poll() is not None,
            monitored_alive=running(),
            temp_home_removed=not home.exists(),
        )
    )
    assert not running() and not home.exists()
