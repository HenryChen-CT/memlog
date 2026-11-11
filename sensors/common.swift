// memlog Swift 传感器共用代码：命令行参数、本机 socket 推送。
import Darwin
import Foundation

/// 读取 `--name value` 形式的参数。
func arg(_ name: String) -> String? {
    let a = CommandLine.arguments
    return a.firstIndex(of: name).flatMap { $0 + 1 < a.count ? a[$0 + 1] : nil }
}

func logStderr(_ line: String) {
    FileHandle.standardError.write((line + "\n").data(using: .utf8)!)
}

func isoNow() -> String {
    ISO8601DateFormatter().string(from: Date())
}

/// 只接受一个客户端的本机 socket；新客户端连上时补发最新一条 snapshot=true 的消息。
/// 传感器只把内容发到本机进程，不写任何图片或临时文件。
final class Outbox {
    private var client: Int32 = -1
    private var latest: Data?
    private let lock = NSLock()
    private let path: String

    init(path: String) {
        self.path = path
        unlink(path)
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        withUnsafeMutableBytes(of: &addr.sun_path) { buf in
            path.utf8CString.withUnsafeBytes { raw in
                buf.copyMemory(from: UnsafeRawBufferPointer(rebasing: raw.prefix(buf.count)))
            }
        }
        _ = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                bind(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        chmod(path, 0o600)
        listen(fd, 1)
        Thread {
            while true {
                let c = accept(fd, nil, nil)
                guard c >= 0 else { continue }
                var on: Int32 = 1
                setsockopt(c, SOL_SOCKET, SO_NOSIGPIPE, &on, socklen_t(MemoryLayout<Int32>.size))
                self.lock.lock()
                if self.client >= 0 { Darwin.close(self.client) }
                self.client = c
                let pending = self.latest
                self.lock.unlock()
                if let p = pending { self.write(p) }
            }
        }.start()
    }

    func send(_ obj: [String: Any], snapshot: Bool = false) {
        guard var data = try? JSONSerialization.data(withJSONObject: obj) else { return }
        data.append(0x0A)
        if snapshot {
            lock.lock()
            latest = data
            lock.unlock()
        }
        write(data)
    }

    private func write(_ data: Data) {
        lock.lock()
        defer { lock.unlock() }
        guard client >= 0 else { return }
        let ok = data.withUnsafeBytes { Darwin.write(client, $0.baseAddress, data.count) } == data.count
        if !ok {
            Darwin.close(client)
            client = -1
        }
    }

    /// 退出前关闭客户端并删除 socket 文件。
    func close() {
        lock.lock()
        if client >= 0 {
            Darwin.close(client)
            client = -1
        }
        lock.unlock()
        unlink(path)
    }
}
