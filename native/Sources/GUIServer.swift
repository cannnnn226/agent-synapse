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

final class GUIServer {
    private let socketPath: String
    private var listenFD: Int32 = -1
    private var readSource: DispatchSourceRead?
    private let handler: ([String]) -> GUIRPCResponse

    init(socketPath: String = GUISocketPaths.socketPath,
         handler: @escaping ([String]) -> GUIRPCResponse) {
        self.socketPath = socketPath
        self.handler = handler
    }

    @discardableResult
    func start() -> Bool {
        stop()
        let dir = (socketPath as NSString).deletingLastPathComponent
        try? FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
        unlink(socketPath)

        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { return false }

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

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self else {
                close(clientFD)
                return
            }
            var buffer = Data()
            var chunk = [UInt8](repeating: 0, count: 4096)
            while buffer.count < 524_288 {
                let n = Darwin.read(clientFD, &chunk, chunk.count)
                if n <= 0 { break }
                buffer.append(contentsOf: chunk[0..<n])
                if buffer.contains(0x0A) { break }
            }
            guard let req = try? JSONDecoder().decode(GUIRPCRequest.self, from: buffer) else {
                Self.writeAndClose(clientFD, response: GUIRPCResponse(exitCode: 2, stdout: "{\"error\":\"invalid_rpc\"}\n"))
                return
            }
            // wait-idle / terminal-run / jump-session 可能阻塞数秒，放到后台线程跑，避免卡住主线程菜单栏；其余 AppKit/AX 命令在主线程执行
            if let first = req.args.first, ["wait-idle", "terminal-run", "jump-session"].contains(first) {
                let resp = self.handler(req.args)
                Self.writeAndClose(clientFD, response: resp)
            } else {
                DispatchQueue.main.async {
                    let resp = self.handler(req.args)
                    Self.writeAndClose(clientFD, response: resp)
                }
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
        let sent = payload.withUnsafeBytes { raw -> Bool in
            guard let base = raw.baseAddress else { return false }
            var written = 0
            while written < payload.count {
                let n = Darwin.write(fd, base.advanced(by: written), payload.count - written)
                if n <= 0 { return false }
                written += n
            }
            return true
        }
        guard sent else { return nil }

        var data = Data()
        var chunk = [UInt8](repeating: 0, count: 4096)
        while data.count < 4_194_304 {
            let n = Darwin.read(fd, &chunk, chunk.count)
            if n <= 0 { break }
            data.append(contentsOf: chunk[0..<n])
            if data.contains(0x0A) { break }
        }
        return try? JSONDecoder().decode(GUIRPCResponse.self, from: data)
    }
}
