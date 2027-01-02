import AppKit
import Darwin
import Foundation

// MARK: - 本地 Unix Domain Socket 守护服务
// 让所有 Agent（AGY/Codex/ZCode/Claude/launchd）通过 CLI 转发给常驻的 AgentSynapse.app 本体执行，
// 全机只需给 AgentSynapse.app 授权一次辅助功能与屏幕录制，彻底解决子进程 TCC 责任进程归属问题。

struct GUIRPCRequest: Codable {
    let args: [String]
}

struct GUIRPCResponse: Codable {
    let exitCode: Int32
    let stdout: String
}

enum GUISocketPaths {
    static var socketPath: String {
        if let custom = ProcessInfo.processInfo.environment["SYNAPSE_GUI_SOCKET"], !custom.isEmpty {
            return custom
        }
        let dir = (NSHomeDirectory() as NSString).appendingPathComponent("Library/Caches/local.agent-synapse")
        try? FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
        return (dir as NSString).appendingPathComponent("gui.sock")
    }
}

final class GUIRPCExecutionContext {
    private static let threadKey = "local.agent-synapse.gui-rpc.execution-context"
    private let lock = NSLock()
    private var fd: Int32
    private var closed: Bool = false
    let enqueuedAt: Date

    init(clientFD: Int32, enqueuedAt: Date = Date()) {
        self.fd = clientFD
        self.enqueuedAt = enqueuedAt
    }

    func markClosed() {
        lock.lock()
        closed = true
        fd = -1
        lock.unlock()
    }

    func isClientDisconnected() -> Bool {
        lock.lock()
        let isClosed = closed
        let currentFD = fd
        lock.unlock()
        if isClosed || currentFD < 0 {
            return true
        }
        return GUIServer.isClientSocketDisconnected(currentFD)
    }

    static var current: GUIRPCExecutionContext? {
        Thread.current.threadDictionary[threadKey] as? GUIRPCExecutionContext
    }

    static func withCurrent<T>(_ ctx: GUIRPCExecutionContext, _ body: () -> T) -> T {
        let dict = Thread.current.threadDictionary
        let previous = dict[threadKey]
        dict[threadKey] = ctx
        defer {
            if let prev = previous {
                dict[threadKey] = prev
            } else {
                dict.removeObject(forKey: threadKey)
            }
        }
        return body()
    }
}

final class GUIServer {
    private let socketPath: String
    private var listenFD: Int32 = -1
    private var readSource: DispatchSourceRead?
    /// 只读诊断命令使用独立并发队列，绝不被重型写/冷启队列阻塞，也不反过来把排队中的写请求堵到过期。
    private let readOnlyQueue = DispatchQueue(
        label: "local.agent-synapse.gui-rpc.readonly",
        qos: .userInitiated,
        attributes: .concurrent
    )
    /// 修改桌面/输入框状态或需互斥协调的动作命令保留串行队列。
    private let actionQueue = DispatchQueue(label: "local.agent-synapse.gui-rpc.action", qos: .userInitiated)
    private let handler: ([String]) -> GUIRPCResponse
    private let onPreflightRejected: (([String], String) -> Void)?

    static let readOnlyCommands: Set<String> = [
        "windows", "idle-seconds", "check-permissions", "runtime-info", "tasks-titles",
        "tree", "draft-check", "help", "--help", "-h",
    ]

    static func isReadOnlyCommand(_ args: [String]) -> Bool {
        guard let cmd = args.first else { return true }
        return readOnlyCommands.contains(cmd)
    }

    init(socketPath: String = GUISocketPaths.socketPath,
         onPreflightRejected: (([String], String) -> Void)? = nil,
         handler: @escaping ([String]) -> GUIRPCResponse) {
        self.socketPath = socketPath
        self.onPreflightRejected = onPreflightRejected
        self.handler = handler
    }

    /// 非阻塞探查对端 Unix Socket 是否已断开（`recv(..., MSG_PEEK | MSG_DONTWAIT) == 0` 或致命错误）。
    static func isClientSocketDisconnected(_ fd: Int32) -> Bool {
        guard fd >= 0 else { return true }
        var byte: UInt8 = 0
        errno = 0
        let n = Darwin.recv(fd, &byte, 1, MSG_PEEK | MSG_DONTWAIT)
        if n == 0 {
            return true
        }
        if n < 0 {
            let err = errno
            if err == EAGAIN || err == EWOULDBLOCK || err == EINTR {
                return false
            }
            return true
        }
        return false
    }

    /// 串行 RPC 队列出队前守卫：针对 `bg-send` / `launch-app` 检查取消哨兵、绝对/相对截止时间、调用进程存活及 client socket 连通性。
    /// 命中任意项即直接返回写前拒发回执（0 锁竞争、0 handler 调用、0 写入）。
    static func preflightGuardQueuedRequest(
        args: [String],
        context: GUIRPCExecutionContext
    ) -> (response: GUIRPCResponse, detail: String)? {
        guard let cmd = args.first, cmd == "bg-send" || cmd == "launch-app" || cmd == "retract-residue" else {
            return nil
        }
        let ctrl = DesktopActor.parseExecutionControlArgs(args)
        let effectiveDeadline = DesktopActor.resolveEffectiveDeadline(
            timeoutSeconds: ctrl.timeoutSeconds,
            deadlineEpoch: ctrl.deadlineEpoch,
            now: context.enqueuedAt
        )
        guard let stop = DesktopActor.evaluatePreflightStopReason(
            deadline: effectiveDeadline,
            cancelFile: ctrl.cancelFilePath,
            callerPid: ctrl.callerPid,
            shouldCancel: nil,
            isClientDisconnected: { context.isClientDisconnected() }
        ) else {
            return nil
        }
        let stdout = DesktopActor.buildPreflightRejectionJSON(
            command: cmd,
            args: args,
            stop: stop,
            enqueuedAt: context.enqueuedAt
        )
        return (GUIRPCResponse(exitCode: 1, stdout: stdout), stop.rawValue)
    }

    private static func disableSigPipe(_ fd: Int32) {
        var one: Int32 = 1
        _ = Darwin.setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, socklen_t(MemoryLayout<Int32>.size))
    }

    private static func setSocketTimeout(_ fd: Int32, option: Int32, seconds: Double) {
        let clamped = max(0.0, seconds)
        let whole = Int(clamped)
        let usec = Int32((clamped - Double(whole)) * 1_000_000.0)
        var tv = timeval(tv_sec: whole, tv_usec: usec)
        _ = Darwin.setsockopt(fd, SOL_SOCKET, option, &tv, socklen_t(MemoryLayout<timeval>.size))
    }

    @discardableResult
    func start() -> Bool {
        stop()
        let dir = (socketPath as NSString).deletingLastPathComponent
        try? FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
        unlink(socketPath)

        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { return false }
        _ = Darwin.signal(SIGPIPE, SIG_IGN)
        Self.disableSigPipe(fd)

        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let maxLen = MemoryLayout.size(ofValue: addr.sun_path)
        guard socketPath.utf8.count < maxLen else {
            close(fd)
            return false
        }
        socketPath.withCString { cstr in
            withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
                ptr.withMemoryRebound(to: CChar.self, capacity: maxLen) { dst in
                    _ = strncpy(dst, cstr, maxLen - 1)
                }
            }
        }

        let bound = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockPtr in
                Darwin.bind(fd, sockPtr, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard bound == 0, Darwin.listen(fd, 16) == 0 else {
            close(fd)
            return false
        }
        chmod(socketPath, 0o600)

        listenFD = fd
        let source = DispatchSource.makeReadSource(fileDescriptor: fd, queue: .main)
        source.setEventHandler { [weak self] in
            self?.acceptClient()
        }
        source.resume()
        readSource = source
        return true
    }

    func stop() {
        readSource?.cancel()
        readSource = nil
        if listenFD >= 0 {
            close(listenFD)
            listenFD = -1
        }
        unlink(socketPath)
    }

    deinit {
        stop()
    }

    private func acceptClient() {
        guard listenFD >= 0 else { return }
        let clientFD = Darwin.accept(listenFD, nil, nil)
        guard clientFD >= 0 else { return }
        Self.disableSigPipe(clientFD)

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self else {
                close(clientFD)
                return
            }
            Self.setSocketTimeout(clientFD, option: SO_RCVTIMEO, seconds: 5.0)
            var buffer = Data()
            var chunk = [UInt8](repeating: 0, count: 4096)
            while buffer.count < 524_288 {
                let n = Darwin.read(clientFD, &chunk, chunk.count)
                if n < 0 && errno == EINTR { continue }
                if n <= 0 { break }
                buffer.append(contentsOf: chunk[0..<n])
                if buffer.contains(0x0A) { break }
            }
            Self.setSocketTimeout(clientFD, option: SO_RCVTIMEO, seconds: 0.0)
            guard buffer.contains(0x0A), let req = try? JSONDecoder().decode(GUIRPCRequest.self, from: buffer) else {
                Self.writeAndClose(clientFD, response: GUIRPCResponse(exitCode: 2, stdout: "{\"error\":\"invalid_rpc\"}\n"))
                return
            }
            let enqueuedAt = Date()
            let targetQueue = Self.isReadOnlyCommand(req.args) ? self.readOnlyQueue : self.actionQueue
            targetQueue.async {
                let ctx = GUIRPCExecutionContext(clientFD: clientFD, enqueuedAt: enqueuedAt)
                let resp: GUIRPCResponse
                if let rejected = Self.preflightGuardQueuedRequest(args: req.args, context: ctx) {
                    self.onPreflightRejected?(req.args, rejected.detail)
                    resp = rejected.response
                } else {
                    resp = GUIRPCExecutionContext.withCurrent(ctx) {
                        self.handler(req.args)
                    }
                }
                ctx.markClosed()
                Self.writeAndClose(clientFD, response: resp)
            }
        }
    }

    private static func writeAndClose(_ fd: Int32, response: GUIRPCResponse) {
        if var data = try? JSONEncoder().encode(response) {
            data.append(0x0A)
            data.withUnsafeBytes { raw in
                guard let base = raw.baseAddress else { return }
                var written = 0
                while written < data.count {
                    let n = Darwin.write(fd, base.advanced(by: written), data.count - written)
                    if n < 0 && errno == EINTR { continue }
                    if n <= 0 { break }
                    written += n
                }
            }
        }
        close(fd)
    }
}

enum GUIClient {
    /// 尝试把命令发给常驻运行的 AgentSynapse.app 执行；若未运行则返回 nil，由调用方回退本地执行。
    static func send(_ args: [String], socketPath: String = GUISocketPaths.socketPath) -> GUIRPCResponse? {
        guard FileManager.default.fileExists(atPath: socketPath) else { return nil }
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { return nil }
        defer { close(fd) }
        _ = Darwin.signal(SIGPIPE, SIG_IGN)
        var one: Int32 = 1
        _ = Darwin.setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, socklen_t(MemoryLayout<Int32>.size))
        var sendTv = timeval(tv_sec: 5, tv_usec: 0)
        _ = Darwin.setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &sendTv, socklen_t(MemoryLayout<timeval>.size))

        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let maxLen = MemoryLayout.size(ofValue: addr.sun_path)
        guard socketPath.utf8.count < maxLen else { return nil }
        socketPath.withCString { cstr in
            withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
                ptr.withMemoryRebound(to: CChar.self, capacity: maxLen) { dst in
                    _ = strncpy(dst, cstr, maxLen - 1)
                }
            }
        }

        let connected = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockPtr in
                Darwin.connect(fd, sockPtr, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard connected == 0 else { return nil }

        guard var payload = try? JSONEncoder().encode(GUIRPCRequest(args: args)) else { return nil }
        payload.append(0x0A)
        var written = 0
        let sent = payload.withUnsafeBytes { raw -> Bool in
            guard let base = raw.baseAddress else { return false }
            while written < payload.count {
                let n = Darwin.write(fd, base.advanced(by: written), payload.count - written)
                if n < 0 && errno == EINTR { continue }
                if n <= 0 { return false }
                written += n
            }
            return true
        }
        if !sent {
            if written == 0 { return nil }
            // 部分字节已写出（可能已含完整 JSON，仅末尾换行失败）：绝不返回 nil 触发本地重跑造成双投
            let err = ActionResultDTO(ok: false, action: args.first ?? "rpc", detail: "rpc_write_partial", app: nil, pid: nil, path: nil)
            let enc = JSONEncoder()
            enc.outputFormatting = [.prettyPrinted, .sortedKeys]
            let out = (try? enc.encode(err)).flatMap { String(data: $0, encoding: .utf8) } ?? "{\"ok\":false,\"detail\":\"rpc_write_partial\"}"
            return GUIRPCResponse(exitCode: 1, stdout: out + "\n")
        }

        var data = Data()
        var chunk = [UInt8](repeating: 0, count: 4096)
        while data.count < 4_194_304 {
            let n = Darwin.read(fd, &chunk, chunk.count)
            if n < 0 && errno == EINTR { continue }
            if n <= 0 { break }
            data.append(contentsOf: chunk[0..<n])
            if data.contains(0x0A) { break }
        }
        if let decoded = try? JSONDecoder().decode(GUIRPCResponse.self, from: data) {
            return decoded
        }
        // 请求已经完整写出到守护进程，但回执丢失或损坏：绝不返回 nil 触发本地二次重跑，避免重复投递！
        let err = ActionResultDTO(
            ok: false,
            action: args.first ?? "rpc",
            detail: "rpc_response_lost",
            app: nil,
            pid: nil,
            path: nil
        )
        let enc = JSONEncoder()
        enc.outputFormatting = [.prettyPrinted, .sortedKeys]
        let out = (try? enc.encode(err)).flatMap { String(data: $0, encoding: .utf8) } ?? "{\"ok\":false,\"detail\":\"rpc_response_lost\"}"
        return GUIRPCResponse(exitCode: 1, stdout: out + "\n")
    }
}
