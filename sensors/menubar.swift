// memlog 菜单栏（第五版原生 macOS 实现：精简状态主面板 + 按源记录范围 + 独立搜索记录页）。
// 只读 state/status.json、state/whitelist.json、state/alerts.jsonl 和 settings.json；
// 配置与白名单改动经 memlog CLI 执行，暂停 / 恢复写删 state/pause.json，异常重试经 state/refresh/<source>.request 交给核心调度；
// 独立搜索记录页通过只读内部桥接 `memlog._menubar_bridge` 异步检索本地记忆与精确 `source+id` 前后文，不触发采集、不落盘搜索词或原文日志。
// 调试渲染：memlog-menubar --render <home|scope:<source>|search|context> <out.png> [search:<query>] [source:<id>] [dark] [denied] [narrow] [gear] [pause]
import AppKit
import Foundation
import SwiftUI

let env = ProcessInfo.processInfo.environment
let home = env["MEMLOG_HOME"] ?? NSHomeDirectory() + "/Library/Application Support/memlog"
let stateDir = home + "/state"
let repoDir = URL(fileURLWithPath: CommandLine.arguments[0]).resolvingSymlinksInPath()
    .deletingLastPathComponent().deletingLastPathComponent().path
// 本程序在 {repo}/bin/ 下，命令行在 {repo}/.venv/bin/memlog（隔离测试可用 MEMLOG_CLI / MEMLOG_PYTHON 覆盖）
let memlogCLI = env["MEMLOG_CLI"] ?? URL(fileURLWithPath: repoDir).appendingPathComponent(".venv/bin/memlog").path
let memlogPython = env["MEMLOG_PYTHON"] ?? URL(fileURLWithPath: memlogCLI).deletingLastPathComponent().appendingPathComponent("python").path

let sourceLabels: [String: String] = [
    "slack": "Slack",
    "qqdb": "QQ",
    "qq": "QQ（读屏）",
    "wechat": "微信",
    "claude-session": "Claude Code",
    "cursor-session": "Cursor",
    "copilot-session": "Copilot",
    "murmur": "录音（Murmur）",
    "jira": "Jira",
]
let sourceOrder = ["slack", "qqdb", "claude-session", "cursor-session", "copilot-session", "murmur", "jira", "qq", "wechat"]
let chatSourceIDs: Set<String> = ["slack", "qqdb", "qq", "wechat"]
let ruleOnlySourceIDs: Set<String> = ["jira"]
let stateLabels = ["all": "全部", "related": "与我相关", "off": "不记录", "deny": "完全不记录"]
let statusStaleAfter: TimeInterval = 300   // status.json 超过 5 分钟没更新：核心进程大概没在跑
let wakeFirstScreenGrace: TimeInterval = 90 // 刚从真实休眠唤醒、daemon 首次刷新 status.json 前的限时恢复窗口
let wakeSleepGap: TimeInterval = 60        // 墙钟相对 monotonic 多走超过该秒数视为真实系统休眠（与 memlog/wake.py 对齐）

// ---- 数据模型 ----
struct Source: Decodable, Identifiable {
    let name: String
    let ok: Bool
    let last: String?
    let today: Int
    let error: String?
    let enabled: Bool?        // 停用的源为 false；旧版核心没有这个字段
    let state: String?        // ok / syncing / waiting_network / error / disabled；旧版核心没有这个字段
    var isEnabled: Bool { enabled ?? true }
    var isRecovering: Bool { state == "syncing" || state == "waiting_network" }
    var id: String { name }
    var label: String { sourceLabels[name] ?? name }
    var isChat: Bool { chatSourceIDs.contains(name) }
    var supportsScope: Bool { !ruleOnlySourceIDs.contains(name) }
}

/// settings.json：由 memlog source / setting / whitelist-default / whitelist-mentions 写入，这里只读
struct Settings: Decodable {
    let disabled_sources: [String]?
    let notifications: Bool?
    let default_all_sources: [String]?
    let default_dm_sources: [String]?
    let mention_anywhere_sources: [String]?
    let quiet_hours_enabled: Bool?
    let quiet_hours_start: String?
    let quiet_hours_end: String?
}

struct Paused: Decodable {
    let since: String
    let until: String?
}

struct RecoveryState: Decodable {
    let state: String          // syncing | waiting_network
    let since: String?
    let until: String?
    let sources: [String]?
}

struct QuietHoursState: Decodable {
    let enabled: Bool?
    let active: Bool?
    let start: String?
    let end: String?
}

struct Status: Decodable {
    let updated: String
    let paused: Paused?
    let recovery: RecoveryState?
    let quiet_hours: QuietHoursState?
    let sources: [Source]
}

struct WakeStateFile: Decodable {
    let last_wake: Double?
    let last_sleep_duration: Double?
    let sleeps: [[Double]]?
}

struct Alert: Decodable, Identifiable {
    let ts: String
    let message: String
    var id: String { ts + message }
}

struct Conversation: Decodable, Identifiable {
    let id: String
    let name: String
    let allowed: Bool
    let state: String?        // off / all / related / deny；旧格式没有
    let new: Bool?            // 最近 7 天首次发现且没勾过
    let events: Int?          // 该单元已采条数
    let dm: Bool?             // 是否私聊；旧格式没有

    var currentState: String {
        if let state, ["off", "all", "related", "deny"].contains(state) { return state }
        return allowed ? "all" : "off"
    }
    var isNew: Bool { (new ?? false) && currentState == "off" }
    var eventCount: Int { events ?? 0 }
    var isDM: Bool { dm ?? false }
}

/// 只读 `memlog search` 返回项
struct SearchHit: Decodable, Identifiable, Equatable {
    let source: String
    let id: String
    let ts: String?
    let conv_id: String?
    let conv_name: String?
    let actor_name: String?
    let is_me: Bool?
    let text: String
    let match: String?
    let similarity: Double?

    var uid: String { "\(source):\(id)" }
    var sourceLabel: String { sourceLabels[source] ?? source }
    var displayConv: String {
        let s = (conv_name ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        return s.isEmpty ? (conv_id ?? sourceLabel) : s
    }
    var displayActor: String {
        let a = (actor_name ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        return a.isEmpty ? ((is_me ?? false) ? "我" : "未知") : a
    }
}

struct SearchResponse: Decodable {
    let hits: [SearchHit]
    let notes: [String]?
}

/// 菜单栏内部只读桥接返回的前后文事件（含本机原图路径）
struct FeedEvent: Decodable, Identifiable, Equatable {
    let source: String
    let id: String
    let ts: String
    let conv_id: String?
    let conv_name: String?
    let actor_name: String?
    let is_me: Bool?
    let text: String
    let images: [String]?
    let thread_id: String?

    var uid: String { "\(source):\(id)" }
    var displayActor: String {
        let a = (actor_name ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        return a.isEmpty ? ((is_me ?? false) ? "我" : "未知") : a
    }
    var localImages: [String] {
        (images ?? []).filter { FileManager.default.isReadableFile(atPath: $0) }
    }
}

struct ContextResponse: Decodable {
    let found: Bool
    let events: [FeedEvent]
}

struct UpdateBlock: Decodable, Identifiable {
    let code: String
    let message: String
    let details: [String]?
    let migration_hint: String?
    var id: String { code + ":" + message }
}

struct UpdateInfo: Decodable {
    let version: String
    let release_notes_url: String?
    let release_notes: String?
}

struct UpdateCheckResponse: Decodable {
    let status: String
    let code: String?
    let current_version: String?
    let latest_version: String?
    let message: String?
    let update: UpdateInfo?
    let blocks: [UpdateBlock]?
}

struct PostUpdateNotice: Decodable {
    let previous_version: String
    let new_version: String
    let backup_path: String
    let updated_at: String?
    let run_id: String?
}

struct UpdateStateFile: Decodable {
    let run_id: String?
    let status: String
    let stage: String?
    let stage_label: String?
    let completed_stages: [String]?
    let current_version: String?
    let target_version: String?
    let previous_version: String?
    let new_version: String?
    let code: String?
    let message: String?
    let blocks: [UpdateBlock]?
    let rolled_back: Bool?
    let backup_path: String?
    let rebuilt_binaries: [String]?
    let pid: Int32?
    let started_at: String?
    let updated_at: String?
    let finished_at: String?
}

let updateStageDefs: [(key: String, title: String)] = [
    ("checking", "检查版本与预检"),
    ("downloading", "下载官方安装包"),
    ("verifying", "校验完整性与二次预检"),
    ("backing_up", "备份当前版本与数据库"),
    ("installing", "停止旧服务并安装文件"),
    ("restarting", "重启后台服务与菜单栏"),
    ("verifying_health", "验证新版本与健康心跳"),
]

let activeTaskBlockCodes: Set<String> = [
    "pending_refresh_requests",
    "active_poll_tasks",
    "active_housekeeping",
]

func isOnlyActiveTaskBlocked(_ blocks: [UpdateBlock]?) -> Bool {
    guard let blocks, !blocks.isEmpty else { return false }
    return blocks.allSatisfy { activeTaskBlockCodes.contains($0.code) }
}

func isProcessAlive(_ pid: Int32) -> Bool {
    guard pid > 0 else { return false }
    if kill(pid, 0) == 0 { return true }
    return errno == EPERM
}

// ---- 工具函数 ----
/// Python 的 isoformat 带 6 位微秒，ISO8601DateFormatter 不认，先去掉小数部分
func parseDate(_ s: String?) -> Date? {
    guard let s else { return nil }
    let cleaned = s.replacingOccurrences(of: #"\.\d+"#, with: "", options: .regularExpression)
    return ISO8601DateFormatter().date(from: cleaned)
}

func hhmm(_ d: Date?) -> String {
    guard let d else { return "—" }
    let f = DateFormatter()
    f.dateFormat = Calendar.current.isDateInToday(d) ? "HH:mm" : "MM-dd HH:mm"
    return f.string(from: d)
}

func recordTime(_ ts: String?) -> String {
    guard let d = parseDate(ts) else { return "—" }
    let f = DateFormatter()
    if Calendar.current.isDateInToday(d) {
        f.dateFormat = "今天 HH:mm"
    } else if Calendar.current.isDateInYesterday(d) {
        f.dateFormat = "昨天 HH:mm"
    } else {
        f.dateFormat = "MM-dd HH:mm"
    }
    return f.string(from: d)
}

func readJSON<T: Decodable>(_ path: String, as type: T.Type) -> T? {
    guard let data = try? Data(contentsOf: URL(fileURLWithPath: path)) else { return nil }
    return try? JSONDecoder().decode(type, from: data)
}

/// 仅用于配置 / 白名单写命令：合并 stderr 以便出错时提示用户
func runCLI(_ args: [String], completion: @escaping (Int32, String) -> Void) {
    DispatchQueue.global(qos: .userInitiated).async {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: memlogCLI)
        p.arguments = args
        let out = Pipe()
        p.standardOutput = out
        p.standardError = out
        do {
            try p.run()
            let data = out.fileHandleForReading.readDataToEndOfFile()
            p.waitUntilExit()
            let text = String(data: data, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            DispatchQueue.main.async { completion(p.terminationStatus, text) }
        } catch {
            DispatchQueue.main.async { completion(1, error.localizedDescription) }
        }
    }
}

/// 菜单栏专用内部只读桥接（`python -m memlog._menubar_bridge`）：
/// stdin 传入搜索词避免进 ps/命令行历史，stdout 与 stderr 分离，只读打开 SQLite，不触发采集、不写日志
@discardableResult
func runBridgeJSON(_ args: [String], stdinText: String? = nil, completion: @escaping (Int32, Data, String) -> Void) -> Process {
    let p = Process()
    p.executableURL = URL(fileURLWithPath: memlogPython)
    p.arguments = ["-m", "memlog._menubar_bridge"] + args
    var procEnv = ProcessInfo.processInfo.environment
    if FileManager.default.fileExists(atPath: repoDir + "/memlog/_menubar_bridge.py") {
        let existing = procEnv["PYTHONPATH"] ?? ""
        if existing.isEmpty {
            procEnv["PYTHONPATH"] = repoDir
        } else if !existing.split(separator: ":").map(String.init).contains(repoDir) {
            procEnv["PYTHONPATH"] = repoDir + ":" + existing
        }
    }
    p.environment = procEnv
    let outPipe = Pipe()
    let errPipe = Pipe()
    p.standardOutput = outPipe
    p.standardError = errPipe
    let inPipe: Pipe? = stdinText != nil ? Pipe() : nil
    if let inPipe { p.standardInput = inPipe }
    DispatchQueue.global(qos: .userInitiated).async {
        do {
            try p.run()
            if let inPipe, let stdinText {
                if let d = stdinText.data(using: .utf8) {
                    inPipe.fileHandleForWriting.write(d)
                }
                try? inPipe.fileHandleForWriting.close()
            }
            var outData = Data()
            var errData = Data()
            let group = DispatchGroup()
            group.enter()
            DispatchQueue.global(qos: .userInitiated).async {
                outData = outPipe.fileHandleForReading.readDataToEndOfFile()
                group.leave()
            }
            group.enter()
            DispatchQueue.global(qos: .userInitiated).async {
                errData = errPipe.fileHandleForReading.readDataToEndOfFile()
                group.leave()
            }
            group.wait()
            p.waitUntilExit()
            let errText = String(data: errData, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            DispatchQueue.main.async { completion(p.terminationStatus, outData, errText) }
        } catch {
            DispatchQueue.main.async { completion(1, Data(), error.localizedDescription) }
        }
    }
    return p
}

/// 原子写文件（同目录临时文件 + rename(2)）：目标文件尚不存在或已存在都能原子落盘
func atomicWrite(_ data: Data, to dst: String) -> Bool {
    let url = URL(fileURLWithPath: dst)
    let dir = url.deletingLastPathComponent()
    do {
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let tmp = dir.appendingPathComponent(".\(url.lastPathComponent).tmp.\(UUID().uuidString)")
        try data.write(to: tmp, options: .atomic)
        if rename(tmp.path, dst) == 0 { return true }
        try? FileManager.default.removeItem(at: tmp)
        return false
    } catch { return false }
}

/// 写 state/refresh/<source>.request 交给核心进程立刻跑一轮（协议同 memlog/refresh.py）
let retryNudgeFresh: TimeInterval = 5.0

func retryNudgeTargetPID(
    refreshDir: String = stateDir + "/refresh",
    now: Double = Date().timeIntervalSince1970
) -> Int32? {
    struct Heartbeat: Decodable { let at: Double?; let pid: Int32?; let wake: Bool? }
    guard let hb = readJSON(refreshDir + "/core.heartbeat", as: Heartbeat.self),
          hb.wake == true,
          let at = hb.at,
          let pid = hb.pid,
          pid > 1 else {
        return nil
    }
    let age = now - at
    guard age >= -retryNudgeFresh && age <= retryNudgeFresh else {
        return nil
    }
    return pid
}

func requestSourceRetry(_ source: String, nudge: (Int32) -> Void = { _ = kill($0, SIGUSR1) }) -> Bool {
    let reqDir = stateDir + "/refresh"
    let rid = UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased()
    guard let data = rid.data(using: .utf8) else { return false }
    guard atomicWrite(data, to: "\(reqDir)/\(source).request") else { return false }
    // 仅当 core.heartbeat 表明支持 wake、时间新鲜且 PID 有效时发 SIGUSR1；否则等待核心轮询认领，不盲发信号
    if let pid = retryNudgeTargetPID(refreshDir: reqDir) {
        nudge(pid)
    }
    return true
}

/// 关键词高亮（按空格拆词，大小写不敏感）
func highlightedText(_ text: String, query: String) -> AttributedString {
    var attr = AttributedString(text)
    let tokens = query.split(whereSeparator: { $0.isWhitespace }).map(String.init).filter { !$0.isEmpty }
    guard !tokens.isEmpty else { return attr }
    let markBg = Color(NSColor(name: nil) { appearance in
        appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
            ? NSColor(red: 1.0, green: 0.84, blue: 0.04, alpha: 0.34)
            : NSColor(red: 1.0, green: 0.80, blue: 0.0, alpha: 0.38)
    })
    for tok in tokens {
        var searchStart = attr.startIndex
        while searchStart < attr.endIndex,
              let range = attr[searchStart..<attr.endIndex].range(of: tok, options: .caseInsensitive) {
            attr[range].backgroundColor = markBg
            attr[range].font = .system(size: 12.5, weight: .medium)
            searchStart = range.upperBound
        }
    }
    return attr
}

/// 精修菜单栏托盘图标（沿用原版 SF Symbol tray.full 开口托盘 + 两行纸条造型，微调外框 1.55pt / 内纸 1.35pt 比例与光学重心）
func makeRefinedTrayIcon(_ color: NSColor?) -> NSImage {
    let size = NSSize(width: 18, height: 18)
    let img = NSImage(size: size, flipped: true) { _ in
        let strokeColor = color ?? NSColor.labelColor
        strokeColor.setStroke()

        // 外框（1.55pt，光学重心略上移）
        let outer = NSBezierPath()
        outer.lineWidth = 1.55
        outer.lineCapStyle = .round
        outer.lineJoinStyle = .round
        outer.move(to: NSPoint(x: 2.5, y: 10.0))
        outer.line(to: NSPoint(x: 3.9, y: 4.7))
        outer.curve(to: NSPoint(x: 5.5, y: 3.5), controlPoint1: NSPoint(x: 4.1, y: 3.95), controlPoint2: NSPoint(x: 4.75, y: 3.5))
        outer.line(to: NSPoint(x: 12.5, y: 3.5))
        outer.curve(to: NSPoint(x: 14.1, y: 4.7), controlPoint1: NSPoint(x: 13.25, y: 3.5), controlPoint2: NSPoint(x: 13.9, y: 3.95))
        outer.line(to: NSPoint(x: 15.5, y: 10.0))
        outer.line(to: NSPoint(x: 15.5, y: 12.8))
        outer.curve(to: NSPoint(x: 13.8, y: 14.5), controlPoint1: NSPoint(x: 15.5, y: 13.75), controlPoint2: NSPoint(x: 14.75, y: 14.5))
        outer.line(to: NSPoint(x: 4.2, y: 14.5))
        outer.curve(to: NSPoint(x: 2.5, y: 12.8), controlPoint1: NSPoint(x: 3.25, y: 14.5), controlPoint2: NSPoint(x: 2.5, y: 13.75))
        outer.close()
        outer.stroke()

        // 托盘前凹口
        let lip = NSBezierPath()
        lip.lineWidth = 1.55
        lip.lineCapStyle = .round
        lip.lineJoinStyle = .round
        lip.move(to: NSPoint(x: 2.6, y: 10.0))
        lip.line(to: NSPoint(x: 6.35, y: 10.0))
        lip.curve(to: NSPoint(x: 9.0, y: 11.75), controlPoint1: NSPoint(x: 6.75, y: 11.05), controlPoint2: NSPoint(x: 7.75, y: 11.75))
        lip.curve(to: NSPoint(x: 11.65, y: 10.0), controlPoint1: NSPoint(x: 10.25, y: 11.75), controlPoint2: NSPoint(x: 11.25, y: 11.05))
        lip.line(to: NSPoint(x: 15.4, y: 10.0))
        lip.stroke()

        // 内部两行纸条（1.35pt 拉开主次）
        let lines = NSBezierPath()
        lines.lineWidth = 1.35
        lines.lineCapStyle = .round
        lines.move(to: NSPoint(x: 5.9, y: 6.0))
        lines.line(to: NSPoint(x: 12.1, y: 6.0))
        lines.move(to: NSPoint(x: 5.3, y: 8.0))
        lines.line(to: NSPoint(x: 12.7, y: 8.0))
        lines.stroke()
        return true
    }
    img.isTemplate = (color == nil)
    img.accessibilityDescription = "memlog"
    return img
}

// ---- 颜色体系（对齐 v5 浅/深色无描边柔和语义）----
enum Theme {
    static func adaptive(light: NSColor, dark: NSColor) -> Color {
        Color(NSColor(name: nil) { app in
            app.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua ? dark : light
        })
    }

    static let greenText = adaptive(
        light: NSColor(red: 0.118, green: 0.494, blue: 0.204, alpha: 1),
        dark: NSColor(red: 0.196, green: 0.843, blue: 0.294, alpha: 1)
    )
    static let greenDot = adaptive(
        light: NSColor(red: 0.157, green: 0.804, blue: 0.255, alpha: 1),
        dark: NSColor(red: 0.196, green: 0.843, blue: 0.294, alpha: 1)
    )
    static let greenSoft = adaptive(
        light: NSColor(red: 0.157, green: 0.804, blue: 0.255, alpha: 0.12),
        dark: NSColor(red: 0.196, green: 0.843, blue: 0.294, alpha: 0.16)
    )

    static let amberText = adaptive(
        light: NSColor(red: 0.541, green: 0.294, blue: 0.031, alpha: 1),
        dark: NSColor(red: 0.961, green: 0.765, blue: 0.447, alpha: 1)
    )
    static let amberDot = adaptive(
        light: NSColor(red: 0.878, green: 0.545, blue: 0.098, alpha: 1),
        dark: NSColor(red: 1.0, green: 0.624, blue: 0.039, alpha: 1)
    )
    static let amberSoft = adaptive(
        light: NSColor(red: 0.961, green: 0.651, blue: 0.137, alpha: 0.13),
        dark: NSColor(red: 1.0, green: 0.624, blue: 0.039, alpha: 0.16)
    )

    static let redText = adaptive(
        light: NSColor(red: 0.706, green: 0.137, blue: 0.094, alpha: 1),
        dark: NSColor(red: 1.0, green: 0.502, blue: 0.471, alpha: 1)
    )
    static let redDot = adaptive(
        light: NSColor(red: 1.0, green: 0.231, blue: 0.188, alpha: 1),
        dark: NSColor(red: 1.0, green: 0.271, blue: 0.227, alpha: 1)
    )
    static let redSoft = adaptive(
        light: NSColor(red: 1.0, green: 0.231, blue: 0.188, alpha: 0.11),
        dark: NSColor(red: 1.0, green: 0.271, blue: 0.227, alpha: 0.17)
    )
    static let redBorder = adaptive(
        light: NSColor(red: 1.0, green: 0.231, blue: 0.188, alpha: 0.26),
        dark: NSColor(red: 1.0, green: 0.271, blue: 0.227, alpha: 0.36)
    )

    static let cardFill = adaptive(
        light: NSColor(white: 1.0, alpha: 0.90),
        dark: NSColor(red: 0.204, green: 0.212, blue: 0.235, alpha: 0.76)
    )
    static let controlFill = adaptive(
        light: NSColor(white: 1.0, alpha: 0.94),
        dark: NSColor(red: 0.267, green: 0.275, blue: 0.306, alpha: 0.78)
    )
    static let menuFill = adaptive(
        light: NSColor(white: 0.99, alpha: 0.98),
        dark: NSColor(red: 0.18, green: 0.19, blue: 0.21, alpha: 0.98)
    )
    static let border = adaptive(
        light: NSColor(white: 0.0, alpha: 0.105),
        dark: NSColor(white: 1.0, alpha: 0.13)
    )
    static let sep = adaptive(
        light: NSColor(white: 0.0, alpha: 0.07),
        dark: NSColor(white: 1.0, alpha: 0.085)
    )
}

// ---- 路由与弹层 ----
enum Route: Equatable {
    case home
    case scope(String)
    case search
    case searchContext(SearchHit)
}

enum HeaderMenu: Equatable {
    case pause
    case gear
}

// ---- 状态模型 ----
final class Model: ObservableObject {
    @Published var status: Status?
    @Published var settings: Settings?
    @Published var lists: [String: [Conversation]] = [:]
    @Published var alerts: [Alert] = []
    @Published var paused: Paused?
    @Published var route: Route = .home
    @Published var openMenu: HeaderMenu? = nil
    @Published var maxPanelHeight: CGFloat = 624

    // 来源详情页内会话筛选（与独立搜索记录完全分离）
    @Published var scopeQuery: String = ""
    @Published var showOff: Bool = false
    @Published var showDenied: Bool = false

    // 独立搜索记录页状态（返回上下文时保留，退出搜索或关闭面板时清空）
    @Published var recordQuery: String = ""
    @Published var recordSourceFilter: String = "all"
    @Published var recordHits: [SearchHit] = []
    @Published var recordAllCounts: [String: Int] = [:]
    @Published var recordAllTotal: Int = 0
    @Published var recordSearching: Bool = false
    @Published var recordSearchError: String? = nil

    // 上下文页状态
    @Published var contextEvents: [FeedEvent] = []
    @Published var contextMissingAnchor: Bool = false
    @Published var contextLoading: Bool = false
    @Published var contextError: String? = nil
    @Published var zoomedImagePath: String? = nil

    @Published var quietHoursError: String? = nil
    @Published var alertsExpanded: Bool = false
    @Published var firstSetupSource: String = ""
    @Published var retrying: Set<String> = []
    @Published var lastError: String?
    @Published var toast: String?

    // OSS 公开版更新状态（独立更新窗口承载，不依赖菜单栏弹窗焦点，绝不静默覆盖）
    @Published var updateChecking: Bool = false
    @Published var updateApplying: Bool = false
    @Published var updateCheck: UpdateCheckResponse? = nil
    @Published var updateState: UpdateStateFile? = nil
    @Published var postUpdateNotice: PostUpdateNotice? = nil

    var onChange: (() -> Void)?
    var onOpenUpdateWindow: (() -> Void)?
    private var updatePollTimer: Timer?
    private var activeApplyProc: Process?
    private var activeCheckGen: Int = 0

    // 异步防过期覆盖（generation 递增 + 取消旧任务/进程）
    private var searchGen: Int = 0
    private var searchDebounce: DispatchWorkItem?
    private var activeSearchProc: Process?
    private var contextGen: Int = 0
    private var activeContextProc: Process?

    // 真实系统休眠唤醒追踪（NSWorkspace.willSleep/didWake + 墙钟相对 monotonic 跳跃 + state/wake.json）
    var localWakeAt: Date? = nil
    var localSleepStart: Double? = nil
    var localSleeps: [[Double]] = []
    var preSleepCoreDown: Bool = false
    private var lastAwakeCoreDown: Bool = false
    var wakeState: WakeStateFile? = nil
    var nowProvider: () -> Date = { Date() }
    private var lastWallClock: Double = Date().timeIntervalSince1970
    private var lastMonoClock: Double = ProcessInfo.processInfo.systemUptime

    func recordLocalSleep(start: Double, end: Double) {
        guard end > start else { return }
        localSleeps.append([start, end])
        localSleeps = Self.mergeSleeps(localSleeps)
        if localSleeps.count > 64 {
            localSleeps = Array(localSleeps.suffix(64))
        }
    }

    func noteSystemSleep(at date: Date? = nil) {
        let now = date ?? nowProvider()
        // 记录进入休眠前的真实状态：如果睡前核心就已停机，唤醒后不能掩盖
        preSleepCoreDown = preSleepCoreDown || coreDown
        localSleepStart = now.timeIntervalSince1970
    }

    func noteSystemWake(at date: Date? = nil, wallNow: Double? = nil, monoNow: Double? = nil) {
        let now = nowProvider()
        let wakeDate = date ?? now
        let w = wallNow ?? wakeDate.timeIntervalSince1970
        let m = monoNow ?? ProcessInfo.processInfo.systemUptime
        // 先基于睡前时钟基准算出本轮真实休眠区间，再重置基准，避免开盖通知抹掉本轮睡眠时长
        let gap = (w - lastWallClock) - (m - lastMonoClock)
        if gap > wakeSleepGap {
            let sleepStart = max(lastWallClock, w - gap)
            recordLocalSleep(start: sleepStart, end: w)
            preSleepCoreDown = preSleepCoreDown || lastAwakeCoreDown
        } else if let sStart = localSleepStart, w > sStart {
            recordLocalSleep(start: sStart, end: w)
        }
        localSleepStart = nil
        localWakeAt = wakeDate
        lastWallClock = now.timeIntervalSince1970
        lastMonoClock = ProcessInfo.processInfo.systemUptime
    }

    func checkClockSleepGap(wallNow: Double? = nil, monoNow: Double? = nil) {
        let w = wallNow ?? nowProvider().timeIntervalSince1970
        let m = monoNow ?? ProcessInfo.processInfo.systemUptime
        let gap = (w - lastWallClock) - (m - lastMonoClock)
        let prevWall = lastWallClock
        lastWallClock = w
        lastMonoClock = m
        if gap > wakeSleepGap {
            let sleepStart = max(prevWall, w - gap)
            recordLocalSleep(start: sleepStart, end: w)
            preSleepCoreDown = preSleepCoreDown || lastAwakeCoreDown
            localSleepStart = nil
            localWakeAt = Date(timeIntervalSince1970: w)
        }
    }

    private var effectiveWakeDate: Date? {
        var latest = localWakeAt
        if let fw = wakeState?.last_wake {
            let d = Date(timeIntervalSince1970: fw)
            if latest == nil || d > latest! { latest = d }
        }
        return latest
    }

    private var statusUpdatedDate: Date? {
        parseDate(status?.updated)
    }

    private static func mergeSleeps(_ raw: [[Double]]) -> [[Double]] {
        let valid = raw.filter { $0.count == 2 && $0[1] > $0[0] }.sorted { $0[0] < $1[0] }
        guard !valid.isEmpty else { return [] }
        var merged: [[Double]] = [valid[0]]
        for item in valid.dropFirst() {
            let last = merged[merged.count - 1]
            if item[0] <= last[1] {
                merged[merged.count - 1] = [last[0], max(last[1], item[1])]
            } else {
                merged.append(item)
            }
        }
        return merged
    }

    /// 刚从真实休眠唤醒、daemon 尚未写出新 status.json 的限时首屏保护窗口（超时仍按真实停机报红）。
    var wakingFirstScreen: Bool {
        guard let status, let updated = statusUpdatedDate, let wakeAt = effectiveWakeDate else {
            return false
        }
        let now = nowProvider()
        guard now.timeIntervalSince(updated) > statusStaleAfter else { return false }
        // 仅当 status.updated 早于本次唤醒（说明是睡前旧文件），且距离唤醒不超过限时窗口
        guard updated <= wakeAt else { return false }
        let sinceWake = now.timeIntervalSince(wakeAt)
        guard sinceWake >= 0 && sinceWake <= wakeFirstScreenGrace else { return false }
        // 已知睡前就已经停机：绝不靠唤醒掩盖
        if preSleepCoreDown {
            return false
        }

        let wakeTs = wakeAt.timeIntervalSince1970
        let updatedTs = updated.timeIntervalSince1970
        let fileSleeps = wakeState?.sleeps ?? []
        let allSleeps = Self.mergeSleeps(fileSleeps + localSleeps)

        // 区分「覆盖本轮的记录」与「仅含旧历史的 wake.json」：
        // 1) wake.json 的 last_wake 与本轮唤醒时间对齐（差值 <= 宽限期），或
        // 2) 本地已通过 willSleep / 时钟跳跃测得覆盖本轮唤醒的休眠区间。
        let wakeFileCoversCurrent = (wakeState?.last_wake).map { abs($0 - wakeTs) <= wakeFirstScreenGrace } ?? false
        let localCoversCurrent = localSleeps.contains { $0.count == 2 && abs($0[1] - wakeTs) <= wakeFirstScreenGrace }

        if wakeFileCoversCurrent || localCoversCurrent {
            let sleptBeforeWake = Self.sleepOverlap(start: updatedTs, end: wakeTs, sleeps: allSleeps)
            let awakeBeforeWake = (wakeTs - updatedTs) - sleptBeforeWake
            if awakeBeforeWake > statusStaleAfter {
                return false
            }
        } else if let prevFileWake = wakeState?.last_wake, updatedTs < prevFileWake {
            // wake.json 仅有旧记录（如昨日），但 status.updated 甚至早于那次旧唤醒：
            // 在 [updated, prevFileWake] 这段历史里 wake.json 是完整的，若当时就已停机则不能放行。
            let sleptBeforeOldWake = Self.sleepOverlap(start: updatedTs, end: prevFileWake, sleeps: fileSleeps)
            let awakeBeforeOldWake = (prevFileWake - updatedTs) - sleptBeforeOldWake
            if awakeBeforeOldWake > statusStaleAfter {
                return false
            }
        }
        _ = status
        return true
    }

    private static func sleepOverlap(start: Double, end: Double, sleeps: [[Double]]) -> Double {
        guard end > start else { return 0 }
        var total = 0.0
        for item in sleeps where item.count == 2 {
            let s0 = item[0], s1 = item[1]
            if s1 <= start || s0 >= end { continue }
            let lo = max(start, s0)
            let hi = min(end, s1)
            if hi > lo { total += hi - lo }
        }
        return total
    }

    var coreDown: Bool {
        guard let updated = statusUpdatedDate else { return true }
        if nowProvider().timeIntervalSince(updated) <= statusStaleAfter {
            return false
        }
        return !wakingFirstScreen
    }

    /// 有效的恢复态：优先使用 daemon 写入的 status.recovery（带截止时间），或刚醒第一屏的限时兜底。
    var activeRecovery: RecoveryState? {
        if paused != nil || coreDown { return nil }
        if wakingFirstScreen {
            return RecoveryState(state: "syncing", since: nil, until: nil, sources: nil)
        }
        guard let rec = status?.recovery else { return nil }
        guard rec.state == "syncing" || rec.state == "waiting_network" else { return nil }
        if let until = parseDate(rec.until), until <= nowProvider() {
            return nil
        }
        return rec
    }

    var isRecovering: Bool { activeRecovery != nil }
    var isWaitingNetwork: Bool { activeRecovery?.state == "waiting_network" }

    var sortedSources: [Source] {
        (status?.sources ?? []).sorted { a, b in
            let ia = sourceOrder.firstIndex(of: a.name) ?? sourceOrder.count
            let ib = sourceOrder.firstIndex(of: b.name) ?? sourceOrder.count
            return ia != ib ? ia < ib : a.name < b.name
        }
    }

    var bad: [Source] { sortedSources.filter { isSourceEnabled($0.name) && !$0.ok } }

    func isSourceEnabled(_ name: String) -> Bool {
        if let disabled = settings?.disabled_sources {
            return !disabled.contains(name)
        }
        return sortedSources.first(where: { $0.name == name })?.isEnabled ?? true
    }

    var newConversations: [(source: String, conv: Conversation)] {
        var out: [(String, Conversation)] = []
        for s in sortedSources where isSourceEnabled(s.name) && s.supportsScope {
            for c in (lists[s.name] ?? []) where c.isNew {
                out.append((s.name, c))
            }
        }
        return out
    }

    var unconfiguredChatSources: [Source] {
        if coreDown || paused != nil { return [] }
        return sortedSources.filter { s in
            guard isSourceEnabled(s.name), s.isChat else { return false }
            let visible = (lists[s.name] ?? []).filter { $0.currentState != "deny" }
            guard !visible.isEmpty else { return false }
            return visible.allSatisfy { $0.currentState == "off" }
        }
    }

    var activeFirstSetupSource: Source? {
        let candidates = unconfiguredChatSources
        if let picked = candidates.first(where: { $0.name == firstSetupSource }) { return picked }
        return candidates.first
    }

    var statusPillText: String {
        if coreDown { return "核心未运行" }
        if let paused {
            return paused.until == nil ? "暂停至手动恢复" : "暂停至 \(hhmm(parseDate(paused.until)))"
        }
        if let rec = activeRecovery {
            return rec.state == "waiting_network" ? "等待网络" : "正在同步"
        }
        return "正在记录"
    }

    func mentionAnywhereEnabled(_ source: String) -> Bool {
        let list = settings?.mention_anywhere_sources ?? ["slack"]
        return list.contains(source)
    }

    func defaultAllEnabled(_ source: String) -> Bool {
        (settings?.default_all_sources ?? []).contains(source)
    }

    func defaultDMEnabled(_ source: String) -> Bool {
        (settings?.default_dm_sources ?? []).contains(source)
    }

    func scopeSummary(for source: String) -> String {
        if !isSourceEnabled(source) { return "已停用" }
        if ruleOnlySourceIDs.contains(source) { return "按规则" }
        let visible = (lists[source] ?? []).filter { $0.currentState != "deny" }
        if visible.isEmpty { return (lists[source] ?? []).isEmpty ? "等待发现" : "已全拉黑" }
        let active = visible.filter { $0.currentState == "all" || $0.currentState == "related" }.count
        if defaultAllEnabled(source) && active == visible.count { return "全采 · \(visible.count)" }
        return "\(active)/\(visible.count)"
    }

    var filteredRecordHits: [SearchHit] {
        // 指定来源筛选时后端已直接按该来源检索，不再受跨源前 30 条截断影响
        recordHits
    }

    var availableRecordSources: [(id: String, label: String, count: Int?)] {
        var ids: [String] = []
        var seen: Set<String> = []
        func add(_ s: String) {
            guard !s.isEmpty, s != "all", !seen.contains(s) else { return }
            seen.insert(s)
            ids.append(s)
        }
        // 已配置的来源始终可选，避免某来源在跨源前 30 条之外时根本点不到
        for s in sortedSources where isSourceEnabled(s.name) { add(s.name) }
        for s in sourceOrder where (recordAllCounts[s] ?? 0) > 0 || recordSourceFilter == s { add(s) }
        for (k, c) in recordAllCounts where c > 0 { add(k) }
        if recordSourceFilter != "all" { add(recordSourceFilter) }

        return ids.map { s in
            let count: Int?
            if recordSourceFilter == s {
                count = recordHits.count
            } else if let c = recordAllCounts[s], c > 0 {
                count = c
            } else {
                count = nil
            }
            return (s, sourceLabels[s] ?? s, count)
        }
    }

    func refresh() {
        checkClockSleepGap()
        status = readJSON(stateDir + "/status.json", as: Status.self)
        wakeState = readJSON(stateDir + "/wake.json", as: WakeStateFile.self)
        settings = readJSON(home + "/settings.json", as: Settings.self)
        lists = readJSON(stateDir + "/whitelist.json", as: [String: [Conversation]].self) ?? [:]
        alerts = recentAlerts()
        paused = currentPause()
        loadUpdateFeedback()
        for s in sortedSources where s.ok {
            retrying.remove(s.name)
        }
        if let updated = statusUpdatedDate, nowProvider().timeIntervalSince(updated) <= statusStaleAfter {
            preSleepCoreDown = false
        }
        if !wakingFirstScreen {
            lastAwakeCoreDown = coreDown
        }
        if case .scope(let src) = route, !isSourceEnabled(src) {
            route = .home
            scopeQuery = ""
        }
        onChange?()
    }

    func currentRepoVersion() -> String {
        let mPath = repoDir + "/update-manifest.json"
        if let data = try? Data(contentsOf: URL(fileURLWithPath: mPath)),
           let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           let v = obj["version"] as? String {
            let trimmed = v.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmed.isEmpty { return trimmed }
        }
        let vPath = repoDir + "/VERSION"
        if let s = try? String(contentsOfFile: vPath, encoding: .utf8) {
            let trimmed = s.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmed.isEmpty { return trimmed }
        }
        return ""
    }

    var hasUnreadUpdateBanner: Bool {
        if updateApplying { return true }
        if let st = updateState, ["updated", "failed", "rollback_failed", "blocked"].contains(st.status) {
            return true
        }
        return postUpdateNotice != nil
    }

    private func updateApplyLogPath() -> String {
        stateDir + "/update-apply.log"
    }

    private func startUpdatePolling() {
        guard updatePollTimer == nil else { return }
        updatePollTimer = Timer.scheduledTimer(withTimeInterval: 0.35, repeats: true) { [weak self] _ in
            self?.loadUpdateFeedback()
        }
    }

    private func stopUpdatePolling() {
        updatePollTimer?.invalidate()
        updatePollTimer = nil
    }

    func loadUpdateFeedback() {
        let cur = currentRepoVersion()

        // 1) 兼容 v0.2.0 写入的 last-update.json（首次从 v0.2.0 升到 v0.2.1 时旧版只会写此文件）
        if let n = readJSON(home + "/last-update.json", as: PostUpdateNotice.self) {
            if cur.isEmpty || cur == n.new_version {
                postUpdateNotice = n
            } else {
                postUpdateNotice = nil
            }
        } else {
            postUpdateNotice = nil
        }

        // 2) 读取跨进程状态文件 state/update-state.json（进行中阶段或终态结果）
        let procRunning = activeApplyProc?.isRunning ?? false
        if let raw = readJSON(stateDir + "/update-state.json", as: UpdateStateFile.self) {
            if raw.status == "updated" {
                if cur.isEmpty || cur == (raw.new_version ?? "") {
                    updateState = raw
                } else {
                    // 过期成功状态（例如已被外部回滚）：绝不冒充成功
                    updateState = nil
                }
                updateApplying = procRunning
                if !updateApplying { stopUpdatePolling() }
                return
            }

            if raw.status == "running" {
                let alive = (raw.pid.map { isProcessAlive($0) } ?? false) || procRunning
                if alive {
                    updateState = raw
                    updateApplying = true
                    startUpdatePolling()
                } else {
                    // 更新进程意外退出但未写终态：立即退出忙碌态并给出明确失败原因
                    let stageText = raw.stage_label ?? raw.stage ?? "更新"
                    let fallback = UpdateStateFile(
                        run_id: raw.run_id,
                        status: "failed",
                        stage: raw.stage,
                        stage_label: raw.stage_label,
                        completed_stages: raw.completed_stages,
                        current_version: raw.current_version ?? cur,
                        target_version: raw.target_version,
                        previous_version: raw.previous_version ?? cur,
                        new_version: nil,
                        code: "process_exited",
                        message: "更新进程在「\(stageText)」阶段意外退出，未完成升级。请核对状态后重试。",
                        blocks: nil,
                        rolled_back: false,
                        backup_path: raw.backup_path,
                        rebuilt_binaries: nil,
                        pid: raw.pid,
                        started_at: raw.started_at,
                        updated_at: raw.updated_at,
                        finished_at: nil
                    )
                    updateState = fallback
                    updateApplying = false
                    stopUpdatePolling()
                }
                return
            }

            // failed / rollback_failed / blocked / up_to_date 等终态
            updateState = raw
            updateApplying = procRunning
            if !updateApplying { stopUpdatePolling() }
            return
        }

        // 磁盘尚无 update-state.json：若当前仍由本进程刚拉起 apply，保持本地过渡态；否则清空
        if !procRunning {
            if updateState?.status == "running" {
                updateState = nil
            }
            updateApplying = false
            stopUpdatePolling()
        }
    }

    func openUpdatePanel(autoCheck: Bool = false) {
        openMenu = nil
        loadUpdateFeedback()
        onOpenUpdateWindow?()
        if autoCheck && !updateChecking && !updateApplying {
            checkForUpdates(openWindow: false)
        }
    }

    func dismissPostUpdateNotice() {
        postUpdateNotice = nil
        if updateState?.status != "running" {
            updateState = nil
        }
        run(["update", "notice", "--dismiss"])
    }

    func retryUpdateCheck() {
        guard !updateChecking && !updateApplying else { return }
        if updateState?.status != "running" {
            updateState = nil
            postUpdateNotice = nil
            run(["update", "notice", "--dismiss"])
        }
        checkForUpdates(openWindow: false)
    }

    func checkForUpdates(openWindow: Bool = true) {
        openMenu = nil
        if openWindow {
            onOpenUpdateWindow?()
        }
        guard !updateChecking && !updateApplying else { return }
        activeCheckGen += 1
        let gen = activeCheckGen
        updateChecking = true
        updateCheck = nil
        runCLI(["update", "check", "--json"]) { [weak self] _, text in
            guard let self, self.activeCheckGen == gen else { return }
            self.updateChecking = false
            if let data = text.data(using: .utf8),
               let resp = try? JSONDecoder().decode(UpdateCheckResponse.self, from: data) {
                self.updateCheck = resp
            } else {
                self.updateCheck = UpdateCheckResponse(
                    status: "error", code: "parse_error",
                    current_version: self.currentRepoVersion(), latest_version: nil,
                    message: text.isEmpty ? "检查更新失败，未收到有效响应。" : text, update: nil, blocks: nil
                )
            }
        }
    }

    /// 独立更新面板内的单次明确确认入口：点击后直接后台执行更新，不再二次弹窗确认。
    /// pauseToUpdate 为 true 时传递 --pause-to-update，允许在仅被活跃采集拦截时临时暂停采集、等在途任务结束后更新并自动恢复。
    func confirmAndApplyUpdate(pauseToUpdate: Bool = false) {
        guard !updateApplying && !updateChecking else { return }
        let targetVer: String
        if let check = updateCheck, check.status == "available", let info = check.update {
            targetVer = info.version
        } else if pauseToUpdate {
            if let check = updateCheck, check.status == "blocked", isOnlyActiveTaskBlocked(check.blocks) {
                targetVer = check.latest_version ?? check.update?.version ?? ""
            } else if let st = updateState, st.status == "blocked", isOnlyActiveTaskBlocked(st.blocks) {
                targetVer = st.target_version ?? ""
            } else {
                return
            }
        } else {
            return
        }

        let cur = currentRepoVersion()
        updateApplying = true
        postUpdateNotice = nil
        updateState = UpdateStateFile(
            run_id: nil,
            status: "running",
            stage: "checking",
            stage_label: pauseToUpdate ? "正在临时暂停新采集并等待在途任务结束…" : "正在启动更新程序…",
            completed_stages: [],
            current_version: cur,
            target_version: targetVer.isEmpty ? nil : targetVer,
            previous_version: cur,
            new_version: nil,
            code: nil,
            message: nil,
            blocks: nil,
            rolled_back: nil,
            backup_path: nil,
            rebuilt_binaries: nil,
            pid: nil,
            started_at: nil,
            updated_at: nil,
            finished_at: nil
        )
        startUpdatePolling()

        // 独立后台启动 CLI apply，避免 launchctl bootout 停止菜单栏时中断更新进程；
        // 输出落盘到 state/update-apply.log 而非管道，避免菜单栏退出触发 SIGPIPE。
        let logPath = updateApplyLogPath()
        try? FileManager.default.createDirectory(atPath: stateDir, withIntermediateDirectories: true)
        FileManager.default.createFile(atPath: logPath, contents: Data())
        let logHandle = FileHandle(forWritingAtPath: logPath)

        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/nohup")
        var cliArgs = [memlogCLI, "update", "apply"]
        if pauseToUpdate {
            cliArgs.append("--pause-to-update")
        }
        cliArgs.append("--json")
        p.arguments = cliArgs
        p.standardOutput = logHandle ?? FileHandle.nullDevice
        p.standardError = logHandle ?? FileHandle.nullDevice
        p.terminationHandler = { [weak self] proc in
            try? logHandle?.close()
            DispatchQueue.main.async {
                guard let self else { return }
                if self.activeApplyProc === proc {
                    self.activeApplyProc = nil
                }
                self.loadUpdateFeedback()
                // 若进程在停服前就已退出且磁盘未留下终态结果（如异常退出、并发锁拦截），立即解除忙碌并展示真实原因
                if self.updateState == nil || self.updateState?.status == "running" {
                    var parsed: UpdateStateFile? = nil
                    if let rawText = try? String(contentsOfFile: logPath, encoding: .utf8) {
                        let trimmed = rawText.trimmingCharacters(in: .whitespacesAndNewlines)
                        if let data = trimmed.data(using: .utf8),
                           let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                           let st = obj["status"] as? String {
                            let blocksData = (obj["blocks"]).flatMap { try? JSONSerialization.data(withJSONObject: $0) }
                            let decodedBlocks = blocksData.flatMap { try? JSONDecoder().decode([UpdateBlock].self, from: $0) }
                            parsed = UpdateStateFile(
                                run_id: nil,
                                status: st == "blocked" ? "blocked" : (st == "up_to_date" ? "up_to_date" : "failed"),
                                stage: self.updateState?.stage,
                                stage_label: self.updateState?.stage_label,
                                completed_stages: self.updateState?.completed_stages,
                                current_version: cur,
                                target_version: targetVer.isEmpty ? nil : targetVer,
                                previous_version: cur,
                                new_version: nil,
                                code: obj["code"] as? String,
                                message: (obj["message"] as? String) ?? "更新未完成（退出码 \(proc.terminationStatus)）。",
                                blocks: decodedBlocks,
                                rolled_back: obj["rolled_back"] as? Bool,
                                backup_path: obj["backup_path"] as? String,
                                rebuilt_binaries: nil,
                                pid: proc.processIdentifier,
                                started_at: nil,
                                updated_at: nil,
                                finished_at: nil
                            )
                        } else if !trimmed.isEmpty {
                            parsed = UpdateStateFile(
                                run_id: nil, status: "failed",
                                stage: self.updateState?.stage, stage_label: self.updateState?.stage_label,
                                completed_stages: self.updateState?.completed_stages,
                                current_version: cur, target_version: targetVer.isEmpty ? nil : targetVer,
                                previous_version: cur, new_version: nil,
                                code: "process_exited",
                                message: String(trimmed.suffix(320)),
                                blocks: nil, rolled_back: false, backup_path: nil,
                                rebuilt_binaries: nil, pid: proc.processIdentifier,
                                started_at: nil, updated_at: nil, finished_at: nil
                            )
                        }
                    }
                    self.updateState = parsed ?? UpdateStateFile(
                        run_id: nil, status: "failed",
                        stage: self.updateState?.stage, stage_label: self.updateState?.stage_label,
                        completed_stages: self.updateState?.completed_stages,
                        current_version: cur, target_version: targetVer.isEmpty ? nil : targetVer,
                        previous_version: cur, new_version: nil,
                        code: "process_exited",
                        message: "更新程序意外退出（退出码 \(proc.terminationStatus)），未完成升级，请重试。",
                        blocks: nil, rolled_back: false, backup_path: nil,
                        rebuilt_binaries: nil, pid: proc.processIdentifier,
                        started_at: nil, updated_at: nil, finished_at: nil
                    )
                    self.updateApplying = false
                    self.stopUpdatePolling()
                }
            }
        }
        do {
            activeApplyProc = p
            try p.run()
        } catch {
            try? logHandle?.close()
            activeApplyProc = nil
            updateApplying = false
            stopUpdatePolling()
            updateState = UpdateStateFile(
                run_id: nil, status: "failed", stage: "checking", stage_label: "启动更新程序失败",
                completed_stages: [], current_version: cur, target_version: targetVer.isEmpty ? nil : targetVer,
                previous_version: cur, new_version: nil, code: "launch_failed",
                message: "无法启动更新程序：\(error.localizedDescription)",
                blocks: nil, rolled_back: false, backup_path: nil, rebuilt_binaries: nil,
                pid: nil, started_at: nil, updated_at: nil, finished_at: nil
            )
        }
    }

    func currentPause() -> Paused? {
        guard let p = readJSON(stateDir + "/pause.json", as: Paused.self) else { return nil }
        if let until = parseDate(p.until), until <= Date() { return nil }
        return p
    }

    func recentAlerts() -> [Alert] {
        guard let text = try? String(contentsOfFile: stateDir + "/alerts.jsonl", encoding: .utf8) else { return [] }
        let decoder = JSONDecoder()
        return text.split(separator: "\n").suffix(5).reversed().compactMap {
            try? decoder.decode(Alert.self, from: Data($0.utf8))
        }
    }

    func flash(_ msg: String) {
        toast = msg
        DispatchQueue.main.asyncAfter(deadline: .now() + 2.4) { [weak self] in
            if self?.toast == msg { self?.toast = nil }
        }
    }

    func run(_ args: [String], okToast: String? = nil, then: ((Int32, String) -> Void)? = nil) {
        runCLI(args) { [weak self] code, text in
            guard let self else { return }
            if code != 0 {
                self.lastError = text.isEmpty ? "命令失败：\(args.joined(separator: " "))" : text
            } else {
                self.lastError = nil
                if let okToast { self.flash(okToast) }
            }
            self.refresh()
            then?(code, text)
        }
    }

    // ---- 休息时间 ----
    var quietHoursEnabled: Bool { settings?.quiet_hours_enabled ?? false }
    var quietHoursStart: String { settings?.quiet_hours_start ?? "22:00" }
    var quietHoursEnd: String { settings?.quiet_hours_end ?? "08:00" }

    static func normalizeQuietHHMM(_ raw: String) -> String? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        let parts = trimmed.split(separator: ":", omittingEmptySubsequences: false)
        guard parts.count == 2,
              parts[0].count >= 1, parts[0].count <= 2,
              parts[1].count == 2,
              let h = Int(parts[0]), let m = Int(parts[1]),
              (0...23).contains(h), (0...59).contains(m) else {
            return nil
        }
        return String(format: "%02d:%02d", h, m)
    }

    func saveQuietHoursRange(start: String, end: String, then: ((Bool, String?) -> Void)? = nil) {
        guard let normStart = Self.normalizeQuietHHMM(start),
              let normEnd = Self.normalizeQuietHHMM(end) else {
            let msg = "时间格式应为 24 小时制 HH:MM（如 22:00）"
            quietHoursError = msg
            then?(false, msg)
            return
        }
        if normStart == normEnd {
            let msg = "休息时间开始与结束不能相同"
            quietHoursError = msg
            then?(false, msg)
            return
        }
        quietHoursError = nil
        run(["setting", "quiet_hours", "\(normStart)-\(normEnd)"], okToast: "休息时间已设为 \(normStart)–\(normEnd)") { [weak self] code, text in
            guard let self else { return }
            if code != 0 {
                let err = text.isEmpty ? "保存休息时间失败" : text
                self.quietHoursError = err
                then?(false, err)
            } else {
                self.quietHoursError = nil
                then?(true, nil)
            }
        }
    }

    // ---- 暂停 / 恢复 ----
    func pause(minutes: Int?) {
        let fmt = ISO8601DateFormatter()
        var obj: [String: Any] = ["since": fmt.string(from: Date())]
        if let m = minutes { obj["until"] = fmt.string(from: Date().addingTimeInterval(Double(m * 60))) }
        openMenu = nil
        if let data = try? JSONSerialization.data(withJSONObject: obj) {
            _ = atomicWrite(data, to: stateDir + "/pause.json")
        }
        refresh()
    }

    func resume() {
        openMenu = nil
        try? FileManager.default.removeItem(atPath: stateDir + "/pause.json")
        refresh()
    }

    // ---- 独立搜索记录（只读、异步防过期覆盖、关闭/退出即清空、不落盘）----
    func openSearch() {
        openMenu = nil
        clearSearchState()
        route = .search
    }

    func exitSearchToHome() {
        clearSearchState()
        route = .home
    }

    func onPopoverClosed() {
        openMenu = nil
        zoomedImagePath = nil
        clearSearchState()
        if case .search = route { route = .home }
        if case .searchContext = route { route = .home }
    }

    func clearSearchState() {
        searchDebounce?.cancel()
        searchDebounce = nil
        searchGen += 1
        activeSearchProc?.terminate()
        activeSearchProc = nil

        contextGen += 1
        activeContextProc?.terminate()
        activeContextProc = nil

        recordQuery = ""
        recordSourceFilter = "all"
        recordHits = []
        recordAllCounts = [:]
        recordAllTotal = 0
        recordSearching = false
        recordSearchError = nil
        contextEvents = []
        contextMissingAnchor = false
        contextLoading = false
        contextError = nil
        zoomedImagePath = nil
    }

    func updateRecordQuery(_ newQuery: String, immediate: Bool = false) {
        recordQuery = newQuery
        let trimmed = newQuery.trimmingCharacters(in: .whitespacesAndNewlines)
        searchDebounce?.cancel()
        searchDebounce = nil

        if trimmed.isEmpty {
            searchGen += 1
            activeSearchProc?.terminate()
            activeSearchProc = nil
            recordSourceFilter = "all"
            recordHits = []
            recordAllCounts = [:]
            recordAllTotal = 0
            recordSearching = false
            recordSearchError = nil
            return
        }

        let work = DispatchWorkItem { [weak self] in
            guard let self else { return }
            self.performRecordSearch(query: trimmed, source: self.recordSourceFilter)
        }
        searchDebounce = work
        if immediate {
            work.perform()
        } else {
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.18, execute: work)
        }
    }

    func setRecordSourceFilter(_ source: String, immediate: Bool = true) {
        let next = source.isEmpty ? "all" : source
        if next == recordSourceFilter && !recordSearching { return }
        recordSourceFilter = next
        let trimmed = recordQuery.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        searchDebounce?.cancel()
        searchDebounce = nil
        if immediate {
            performRecordSearch(query: trimmed, source: next)
        } else {
            let work = DispatchWorkItem { [weak self] in
                self?.performRecordSearch(query: trimmed, source: next)
            }
            searchDebounce = work
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.05, execute: work)
        }
    }

    private func performRecordSearch(query: String, source: String) {
        searchGen += 1
        let myGen = searchGen
        activeSearchProc?.terminate()
        recordSearching = true
        recordSearchError = nil

        // 通过 stdin 传 query，避免搜索词出现在命令行参数中；指定来源时直接按该来源检索，不截断跨源前 30 条
        var args = ["search", "--limit", "30"]
        if source != "all" {
            args += ["--source", source]
        }
        activeSearchProc = runBridgeJSON(args, stdinText: query) { [weak self] code, data, err in
            guard let self, self.searchGen == myGen else { return }
            self.activeSearchProc = nil
            self.recordSearching = false
            if code != 0 {
                self.recordHits = []
                self.recordSearchError = err.isEmpty ? "检索失败，请稍后重试" : err
                return
            }
            if let resp = try? JSONDecoder().decode(SearchResponse.self, from: data) {
                self.recordHits = resp.hits
                if source == "all" {
                    var counts: [String: Int] = [:]
                    for h in resp.hits { counts[h.source, default: 0] += 1 }
                    self.recordAllCounts = counts
                    self.recordAllTotal = resp.hits.count
                }
                self.recordSearchError = nil
            } else {
                self.recordHits = []
                self.recordSearchError = "检索结果解析失败"
            }
        }
    }

    func openRecordContext(_ hit: SearchHit) {
        openMenu = nil
        zoomedImagePath = nil
        route = .searchContext(hit)
        loadContext(for: hit)
    }

    func backToSearchResults() {
        contextGen += 1
        activeContextProc?.terminate()
        activeContextProc = nil
        zoomedImagePath = nil
        route = .search
    }

    private func loadContext(for hit: SearchHit) {
        contextGen += 1
        let myGen = contextGen
        activeContextProc?.terminate()
        contextLoading = true
        contextError = nil
        contextMissingAnchor = false
        contextEvents = []

        // 按精确 (source, id) 锚定，复用 memlog.context.event_context 与 image_paths：
        // 兼顾非 session 的 thread、同时间戳 rowid、QQ/微信 order_key 与跨来源同 ID；
        // 锚点缺失时返回 found=false，明确提示，绝不兜底展示无关消息。
        let args = ["context", "--source", hit.source, "--id", hit.id, "--radius", "3"]
        activeContextProc = runBridgeJSON(args) { [weak self] code, data, err in
            guard let self, self.contextGen == myGen else { return }
            self.activeContextProc = nil
            self.contextLoading = false
            if code != 0 {
                self.contextError = err.isEmpty ? "加载前后文失败" : err
                return
            }
            guard let resp = try? JSONDecoder().decode(ContextResponse.self, from: data) else {
                self.contextError = "前后文结果解析失败"
                return
            }
            if !resp.found || resp.events.isEmpty {
                self.contextMissingAnchor = true
                self.contextEvents = []
                return
            }
            self.contextEvents = resp.events
        }
    }

    // ---- 异常重试 ----
    func retry(source: String) {
        guard !retrying.contains(source) else { return }
        if coreDown {
            lastError = "核心进程未运行，请先运行 memlog doctor 检查服务"
            return
        }
        retrying.insert(source)
        if requestSourceRetry(source) {
            lastError = nil
            flash("已请求核心立即重试 \(sourceLabels[source] ?? source)")
            DispatchQueue.main.asyncAfter(deadline: .now() + 8.0) { [weak self] in
                self?.retrying.remove(source)
                self?.refresh()
            }
        } else {
            retrying.remove(source)
            lastError = "写入重试请求失败，请检查 \(stateDir)/refresh 权限"
        }
    }

    // ---- 首次接入策略（仅对明确选定的单一来源操作，批量放行前确认范围与数量）----
    func applyFirstSetup(source: String, mode: String) {
        if mode == "manual" {
            route = .scope(source)
            scopeQuery = ""
            showOff = false
            showDenied = false
            return
        }
        let dm = (mode == "dm")
        let label = sourceLabels[source] ?? source
        let visible = (lists[source] ?? []).filter { $0.currentState != "deny" }
        let off = visible.filter { $0.currentState == "off" && (!dm || $0.isDM) }.count
        let unit = dm ? "私聊" : "会话"
        let a = NSAlert()
        a.messageText = "确认设置 \(label) 的默认记录范围？"
        if off > 0 {
            a.informativeText = "仅针对「\(label)」，不影响其他来源和已拉黑会话。将开启新\(unit)默认全部记录，并可选择是否同时放行当前 \(off) 个未记录的\(unit)。"
            a.addButton(withTitle: "开启并放行现有 \(off) 个\(unit)")
            a.addButton(withTitle: "仅对以后新发现的\(unit)生效")
            a.addButton(withTitle: "取消")
            let r = a.runModal()
            if r == .alertThirdButtonReturn { return }
            var args = ["whitelist-default", source, "on"]
            if dm { args.append("--dm") }
            if r == .alertFirstButtonReturn { args.append("--apply-existing") }
            run(args, okToast: r == .alertFirstButtonReturn
                ? "\(label) 已放行 \(off) 个\(unit)并开启默认记录"
                : "\(label) 已开启新\(unit)默认记录")
        } else {
            a.informativeText = "仅针对「\(label)」，当前没有待放行的\(unit)。确认开启新发现\(unit)默认全部记录？"
            a.addButton(withTitle: "确认开启")
            a.addButton(withTitle: "取消")
            if a.runModal() != .alertFirstButtonReturn { return }
            var args = ["whitelist-default", source, "on"]
            if dm { args.append("--dm") }
            run(args, okToast: "\(label) 已开启新\(unit)默认记录")
        }
    }

    // ---- 记录范围（三档 + 完全不记录拉黑）----
    func setState(source: String, conv: Conversation, state: String) {
        if state == conv.currentState { return }
        let wasDenied = conv.currentState == "deny"
        let mentionOn = mentionAnywhereEnabled(source)
        var args = ["whitelist", source, conv.id, state]

        if wasDenied && state == "off" {
            let a = NSAlert()
            a.messageText = "解除「\(conv.name)」的完全不记录？"
            a.informativeText = mentionOn
                ? "解除后将回到「不记录」状态。注意：当前来源已开启「未勾选也采 @我」，解除拉黑后该会话里 @我 及所在 thread / 前后文会重新被记录。"
                : "解除后将回到「不记录」状态：默认仍不写入新消息，但该会话会重新出现在未记录列表中。"
            a.addButton(withTitle: "确认解除")
            a.addButton(withTitle: "取消")
            if a.runModal() != .alertFirstButtonReturn { return }
            run(args, okToast: "已解除「\(conv.name)」拉黑")
            return
        }

        if state == "off" || state == "deny" {
            let a = NSAlert()
            if state == "deny" {
                a.messageText = "完全不记录「\(conv.name)」？"
                a.informativeText = "拉黑后即使被 @我 也不再记录、不出现在搜索或新发现提示（可在「已拉黑」折叠区解除）。已采集 \(conv.eventCount) 条历史。"
            } else {
                a.messageText = "停止记录「\(conv.name)」？"
                a.informativeText = mentionOn
                    ? "设为「不记录」后默认不再写入新消息；但当前来源已开启「未勾选也采 @我」，被 @我 及前后文仍会记录（如需彻底忽略请选「完全不记录 ⊘」）。已采集 \(conv.eventCount) 条历史。"
                    : "设为「不记录」后不再写入新消息。已采集 \(conv.eventCount) 条历史。"
            }
            a.addButton(withTitle: "只停止记录（保留历史）")
            if conv.eventCount > 0 {
                a.addButton(withTitle: "同时删除 \(conv.eventCount) 条历史")
            }
            a.addButton(withTitle: "取消")
            let r = a.runModal()
            if conv.eventCount > 0 {
                if r == .alertThirdButtonReturn { return }
                if r == .alertSecondButtonReturn { args.append("--purge") }
            } else {
                if r == .alertSecondButtonReturn { return }
            }
        }
        run(args)
    }

    func setDefault(source: String, enable: Bool, dm: Bool) {
        let convs = (lists[source] ?? []).filter { !dm || $0.isDM }
        let off = convs.filter { $0.currentState == "off" }.count
        let unit = dm ? "私聊" : "会话"
        var args = ["whitelist-default", source, enable ? "on" : "off"]
        if dm { args.append("--dm") }
        if enable && off > 0 {
            let a = NSAlert()
            a.messageText = "\(sourceLabels[source] ?? source)：新发现的\(dm ? "私聊" : "会话")默认全部记录"
            a.informativeText = "当前还有 \(off) 个\(unit)是「不记录」。要一起改成「全部」吗？（已拉黑的不受影响）"
            a.addButton(withTitle: "只对以后新发现的生效")
            a.addButton(withTitle: "同时改现有 \(off) 个")
            a.addButton(withTitle: "取消")
            let r = a.runModal()
            if r == .alertThirdButtonReturn { return }
            if r == .alertSecondButtonReturn { args.append("--apply-existing") }
        }
        run(args)
    }

    func setMentionAnywhere(source: String, enable: Bool) {
        run(["whitelist-mentions", source, enable ? "on" : "off"],
            okToast: enable ? "已开启未勾选会话 @我 例外" : "已关闭未勾选会话 @我 例外")
    }

    func copyDoctorCommand() {
        openMenu = nil
        let cmd = "\(memlogCLI) doctor"
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(cmd, forType: .string)
        flash("已复制诊断命令：memlog doctor")
    }
}

// ---- 通用视觉组件（对齐 v5 4px 尺度与无描边柔和状态）----
struct SectionHeader: View {
    let title: String
    var trailing: String? = nil

    var body: some View {
        HStack {
            Text(title)
                .font(.system(size: 11.5, weight: .semibold))
                .foregroundStyle(.secondary)
            Spacer()
            if let trailing {
                Text(trailing)
                    .font(.system(size: 11, weight: .medium))
                    .foregroundStyle(.tertiary)
                    .monospacedDigit()
            }
        }
        .padding(.horizontal, 2)
    }
}

struct NativeCard<Content: View>: View {
    @ViewBuilder let content: () -> Content
    var body: some View {
        VStack(alignment: .leading, spacing: 0) { content() }
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(RoundedRectangle(cornerRadius: 10).fill(Theme.cardFill))
            .overlay(RoundedRectangle(cornerRadius: 10).stroke(Theme.border, lineWidth: 1))
    }
}

struct BannerBox<Content: View>: View {
    let tint: Color
    @ViewBuilder let content: () -> Content
    var body: some View {
        VStack(alignment: .leading, spacing: 6) { content() }
            .padding(.horizontal, 12).padding(.vertical, 9)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(RoundedRectangle(cornerRadius: 10).fill(tint.opacity(0.10)))
            .overlay(RoundedRectangle(cornerRadius: 10).stroke(tint.opacity(0.28), lineWidth: 1))
    }
}

struct SoftStatusPill: View {
    let text: String
    let bg: Color
    let fg: Color
    let dot: Color

    var body: some View {
        HStack(spacing: 6) {
            Circle().fill(dot).frame(width: 6.5, height: 6.5)
            Text(text).font(.system(size: 11.5, weight: .medium)).lineLimit(1)
        }
        .foregroundStyle(fg)
        .padding(.horizontal, 8)
        .frame(height: 24)
        .background(RoundedRectangle(cornerRadius: 6).fill(bg))
    }
}

struct TopIconButton: View {
    let systemName: String
    let active: Bool
    let help: String
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            Image(systemName: systemName)
                .font(.system(size: 13.5, weight: .medium))
                .foregroundStyle(active ? Color.accentColor : Color.secondary)
                .frame(width: 28, height: 28)
                .background(RoundedRectangle(cornerRadius: 7).fill(active ? Color.accentColor.opacity(0.12) : Theme.controlFill))
                .overlay(RoundedRectangle(cornerRadius: 7).stroke(active ? Color.accentColor.opacity(0.32) : Theme.border, lineWidth: 1))
        }
        .buttonStyle(.plain)
        .help(help)
    }
}

private struct ScrollContentHeightKey: PreferenceKey {
    static var defaultValue: CGFloat = 0
    static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) {
        value = max(value, nextValue())
    }
}

private struct MeasureScrollContent: ViewModifier {
    func body(content: Content) -> some View {
        content.background(
            GeometryReader { geo in
                Color.clear.preference(key: ScrollContentHeightKey.self, value: geo.size.height)
            }
        )
    }
}

/// 紧凑自适应滚动容器修饰器：短内容按实际高度贴合、无底部大片空白；
/// 超长内容严格受外层 Panel.maxHeight 约束并保持可滚动，绝不顶出顶部导航与筛选栏。
private struct AdaptiveScrollContainer: ViewModifier {
    let maxHeight: CGFloat
    @State private var contentHeight: CGFloat = 0

    func body(content: Content) -> some View {
        content
            .onPreferenceChange(ScrollContentHeightKey.self) { h in
                if h > 0, abs(h - contentHeight) > 0.5 {
                    contentHeight = h
                }
            }
            .frame(
                idealHeight: contentHeight > 0 ? min(contentHeight, maxHeight) : nil,
                maxHeight: contentHeight > 0 ? contentHeight : maxHeight
            )
    }
}

// ---- 顶层面板（动态自适应高度，无底部大片空白，超长时仅内容区滚动）----
struct Panel: View {
    @ObservedObject var model: Model
    var panelWidth: CGFloat = 448

    var body: some View {
        let isNarrow = panelWidth < 400
        ZStack(alignment: .topTrailing) {
            VStack(spacing: 0) {
                switch model.route {
                case .home:
                    HomeView(model: model, isNarrow: isNarrow)
                case .scope(let src):
                    ScopeView(model: model, source: src, isNarrow: isNarrow)
                case .search:
                    SearchRecordsView(model: model, isNarrow: isNarrow)
                case .searchContext(let hit):
                    SearchContextView(model: model, hit: hit, isNarrow: isNarrow)
                }

                if let err = model.lastError {
                    Divider()
                    Text(err).font(.system(size: 11.5)).foregroundStyle(Theme.redText).lineLimit(3)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(.horizontal, isNarrow ? 12 : 16).padding(.vertical, 7)
                } else if let toast = model.toast {
                    Divider()
                    Text(toast).font(.system(size: 11.5)).foregroundStyle(.secondary).lineLimit(2)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(.horizontal, isNarrow ? 12 : 16).padding(.vertical, 7)
                }
            }

            // 顶栏向内弹层（暂停菜单 / 齿轮轻菜单），严格落在面板右缘以内
            if let menu = model.openMenu, case .home = model.route {
                Color.black.opacity(0.001)
                    .contentShape(Rectangle())
                    .onTapGesture { model.openMenu = nil }
                InwardHeaderMenu(model: model, menu: menu, isNarrow: isNarrow)
                    .padding(.top, 46)
                    .padding(.trailing, isNarrow ? 12 : 16)
            }

            // 本地图片放大弹层
            if let imgPath = model.zoomedImagePath {
                ImageLightbox(path: imgPath) {
                    model.zoomedImagePath = nil
                }
            }
        }
        .frame(width: panelWidth)
        .frame(maxHeight: model.maxPanelHeight, alignment: .top)
    }
}

// ---- 顶栏向内弹层 ----
struct InwardHeaderMenu: View {
    @ObservedObject var model: Model
    let menu: HeaderMenu
    let isNarrow: Bool
    @State private var quietStartDraft: String = "22:00"
    @State private var quietEndDraft: String = "08:00"
    @State private var quietDraftLoaded: Bool = false

    private func futureTime(_ minutes: Int) -> String {
        let f = DateFormatter()
        f.dateFormat = "HH:mm"
        return "至 " + f.string(from: Date().addingTimeInterval(Double(minutes * 60)))
    }

    private func syncQuietDrafts() {
        quietStartDraft = model.quietHoursStart
        quietEndDraft = model.quietHoursEnd
        quietDraftLoaded = true
    }

    private var quietRangeIsOvernight: Bool {
        guard let s = Model.normalizeQuietHHMM(quietStartDraft),
              let e = Model.normalizeQuietHHMM(quietEndDraft) else { return false }
        return s > e
    }

    private var quietRangeDirty: Bool {
        quietStartDraft.trimmingCharacters(in: .whitespacesAndNewlines) != model.quietHoursStart
            || quietEndDraft.trimmingCharacters(in: .whitespacesAndNewlines) != model.quietHoursEnd
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            if menu == .pause {
                menuRow("暂停 15 分钟", trailing: futureTime(15)) { model.pause(minutes: 15) }
                menuRow("暂停 1 小时", trailing: futureTime(60)) { model.pause(minutes: 60) }
                Divider().padding(.vertical, 2)
                menuRow("暂停至手动恢复", trailing: nil) { model.pause(minutes: nil) }
            } else {
                HStack(spacing: 10) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text("异常通知").font(.system(size: 12, weight: .medium))
                        Text("采集停滞或插件崩溃时发送系统通知")
                            .font(.system(size: 11)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                    }
                    Spacer(minLength: 4)
                    Toggle("", isOn: Binding(
                        get: { model.settings?.notifications ?? true },
                        set: { model.run(["setting", "notifications", $0 ? "on" : "off"]) }
                    ))
                    .labelsHidden().toggleStyle(.switch).controlSize(.mini)
                }
                .padding(.horizontal, 8).padding(.vertical, 6)

                VStack(alignment: .leading, spacing: 6) {
                    HStack(spacing: 10) {
                        VStack(alignment: .leading, spacing: 2) {
                            HStack(spacing: 5) {
                                Text("休息时间降频").font(.system(size: 12, weight: .medium))
                                if quietRangeIsOvernight {
                                    Text("跨午夜")
                                        .font(.system(size: 10, weight: .medium))
                                        .foregroundStyle(.secondary)
                                        .padding(.horizontal, 5).padding(.vertical, 1)
                                        .background(Capsule().fill(Theme.controlFill))
                                }
                            }
                            Text("降低后台轮询频率，不停止采集")
                                .font(.system(size: 11)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                        }
                        Spacer(minLength: 4)
                        Toggle("", isOn: Binding(
                            get: { model.quietHoursEnabled },
                            set: { model.run(["setting", "quiet_hours_enabled", $0 ? "on" : "off"]) }
                        ))
                        .labelsHidden().toggleStyle(.switch).controlSize(.mini)
                    }

                    HStack(spacing: 6) {
                        TextField("22:00", text: $quietStartDraft)
                            .textFieldStyle(.roundedBorder)
                            .font(.system(size: 11, design: .monospaced))
                            .frame(width: 58)
                            .onSubmit { model.saveQuietHoursRange(start: quietStartDraft, end: quietEndDraft) }
                        Text("至")
                            .font(.system(size: 11)).foregroundStyle(.secondary)
                        TextField("08:00", text: $quietEndDraft)
                            .textFieldStyle(.roundedBorder)
                            .font(.system(size: 11, design: .monospaced))
                            .frame(width: 58)
                            .onSubmit { model.saveQuietHoursRange(start: quietStartDraft, end: quietEndDraft) }
                        Spacer(minLength: 2)
                        Button("保存") {
                            model.saveQuietHoursRange(start: quietStartDraft, end: quietEndDraft)
                        }
                        .controlSize(.small)
                        .disabled(!quietRangeDirty && model.quietHoursError == nil)
                    }

                    if let err = model.quietHoursError {
                        Text(err)
                            .font(.system(size: 10.5))
                            .foregroundStyle(Theme.redText)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
                .onAppear {
                    if !quietDraftLoaded { syncQuietDrafts() }
                }
                .onChange(of: model.quietHoursStart) { syncQuietDrafts() }
                .onChange(of: model.quietHoursEnd) { syncQuietDrafts() }
                .padding(.horizontal, 8).padding(.vertical, 6)

                Divider().padding(.vertical, 2)
                menuRow(
                    model.updateApplying ? "查看更新进度…" : (model.updateChecking ? "正在检查更新…" : "检查更新"),
                    trailing: model.currentRepoVersion().isEmpty ? nil : "v\(model.currentRepoVersion())",
                    mono: true
                ) {
                    model.openUpdatePanel(autoCheck: !model.updateApplying && !model.updateChecking)
                }
                menuRow("复制诊断命令", trailing: "memlog doctor", mono: true) { model.copyDoctorCommand() }
                menuRow(
                    model.alertsExpanded ? "收起最近提醒" : "查看最近提醒",
                    trailing: model.alerts.isEmpty ? "无" : "\(model.alerts.count)",
                    badge: !model.alerts.isEmpty
                ) {
                    model.openMenu = nil
                    if model.alerts.isEmpty {
                        model.flash("当前没有异常提醒")
                    } else {
                        model.alertsExpanded.toggle()
                    }
                }
                Divider().padding(.vertical, 2)
                Text("各数据源的记录范围与隐私策略，请点击对应来源进入详情设置。")
                    .font(.system(size: 11)).foregroundStyle(.secondary)
                    .padding(.horizontal, 8).padding(.vertical, 4)
            }
        }
        .padding(6)
        .frame(width: menu == .pause ? 188 : (isNarrow ? 252 : 272))
        .background(RoundedRectangle(cornerRadius: 10).fill(Theme.menuFill))
        .overlay(RoundedRectangle(cornerRadius: 10).stroke(Theme.border, lineWidth: 1))
        .shadow(color: .black.opacity(0.18), radius: 14, x: 0, y: 6)
    }

    private func menuRow(_ title: String, trailing: String?, mono: Bool = false, badge: Bool = false, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            HStack(spacing: 8) {
                Text(title).font(.system(size: 12))
                Spacer()
                if let trailing {
                    if badge {
                        Text(trailing)
                            .font(.system(size: 11, weight: .semibold)).monospacedDigit()
                            .foregroundStyle(Theme.redText)
                            .padding(.horizontal, 6).padding(.vertical, 1)
                            .background(Capsule().fill(Theme.redSoft))
                    } else {
                        Text(trailing)
                            .font(mono ? .system(size: 11, design: .monospaced) : .system(size: 11))
                            .foregroundStyle(.secondary)
                            .monospacedDigit()
                    }
                }
            }
            .padding(.horizontal, 8).padding(.vertical, 6)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }
}

// ---- 主面板（v5：无首页搜索框、无描边状态、唯一恢复按钮、清晰列对齐）----
struct HomeView: View {
    @ObservedObject var model: Model
    let isNarrow: Bool

    var body: some View {
        let hPad: CGFloat = isNarrow ? 12 : 16
        let pillBg: Color = model.coreDown ? Theme.redSoft : ((model.paused != nil || model.isRecovering) ? Theme.amberSoft : Theme.greenSoft)
        let pillFg: Color = model.coreDown ? Theme.redText : ((model.paused != nil || model.isRecovering) ? Theme.amberText : Theme.greenText)
        let pillDot: Color = model.coreDown ? Theme.redDot : ((model.paused != nil || model.isRecovering) ? Theme.amberDot : Theme.greenDot)

        VStack(spacing: 0) {
            // 顶部栏
            HStack(spacing: isNarrow ? 6 : 8) {
                Text("memlog").font(.system(size: 14, weight: .semibold))
                SoftStatusPill(text: model.statusPillText, bg: pillBg, fg: pillFg, dot: pillDot)
                if !model.coreDown && !model.bad.isEmpty {
                    SoftStatusPill(text: "\(model.bad.count) 项异常", bg: Theme.redSoft, fg: Theme.redText, dot: Theme.redDot)
                }
                Spacer(minLength: 4)

                // 独立搜索记录入口（放大镜）
                TopIconButton(systemName: "magnifyingglass", active: false, help: "搜索记录") {
                    model.openSearch()
                }

                // 唯一暂停 / 恢复动作按钮
                if model.paused != nil {
                    Button { model.resume() } label: {
                        Text("恢复记录")
                            .font(.system(size: 12, weight: .medium))
                            .foregroundStyle(.white)
                            .padding(.horizontal, isNarrow ? 8 : 10)
                            .frame(height: 28)
                            .background(RoundedRectangle(cornerRadius: 7).fill(Color.accentColor))
                    }
                    .buttonStyle(.plain)
                } else {
                    Button {
                        model.openMenu = (model.openMenu == .pause) ? nil : .pause
                    } label: {
                        HStack(spacing: 4) {
                            Text("暂停").font(.system(size: 12, weight: .medium))
                            Image(systemName: "chevron.down").font(.system(size: 9.5, weight: .semibold))
                        }
                        .foregroundStyle(.primary)
                        .padding(.horizontal, isNarrow ? 8 : 10)
                        .frame(height: 28)
                        .background(RoundedRectangle(cornerRadius: 7).fill(model.openMenu == .pause ? Color.accentColor.opacity(0.12) : Theme.controlFill))
                        .overlay(RoundedRectangle(cornerRadius: 7).stroke(model.openMenu == .pause ? Color.accentColor.opacity(0.32) : Theme.border, lineWidth: 1))
                    }
                    .buttonStyle(.plain)
                }

                // 齿轮轻菜单
                TopIconButton(systemName: "gearshape", active: model.openMenu == .gear, help: "设置与诊断") {
                    model.openMenu = (model.openMenu == .gear) ? nil : .gear
                }
            }
            .padding(.horizontal, hPad)
            .padding(.vertical, isNarrow ? 10 : 12)

            Divider()

            // 主体内容（紧凑自适应，仅在超出最大高度时滚动）
            ScrollView {
                VStack(alignment: .leading, spacing: 12) {
                    if model.updateApplying, let st = model.updateState {
                        BannerBox(tint: .accentColor) {
                            HStack(spacing: 8) {
                                ProgressView().controlSize(.small)
                                Text(st.stage_label ?? "正在后台执行更新…")
                                    .font(.system(size: 12, weight: .semibold)).lineLimit(1)
                                Spacer()
                                Button("打开更新窗口") { model.openUpdatePanel(autoCheck: false) }
                                    .controlSize(.small)
                            }
                        }
                    } else if let st = model.updateState, st.status == "updated" {
                        BannerBox(tint: .green) {
                            HStack {
                                Text("已更新至 v\(st.new_version ?? model.currentRepoVersion())")
                                    .font(.system(size: 12, weight: .semibold))
                                Spacer()
                                Button("查看详情") { model.openUpdatePanel(autoCheck: false) }.controlSize(.small)
                                Button("知道了") { model.dismissPostUpdateNotice() }.controlSize(.small)
                            }
                            if let prev = st.previous_version, let bp = st.backup_path {
                                Text("旧版（v\(prev)）已备份至 \(bp)")
                                    .font(.system(size: 11)).foregroundStyle(.secondary).lineLimit(2)
                            }
                        }
                    } else if let st = model.updateState, st.status == "failed" || st.status == "rollback_failed" || st.status == "blocked" {
                        let isRb = st.rolled_back == true
                        let title = st.status == "blocked"
                            ? "已拦截一键更新"
                            : (st.status == "rollback_failed"
                               ? "更新失败且自动回滚未完成"
                               : (isRb ? "更新失败，已自动回滚至 v\(model.currentRepoVersion())" : "更新失败"))
                        BannerBox(tint: (st.status == "blocked" || isRb) ? .orange : .red) {
                            HStack {
                                Text(title).font(.system(size: 12, weight: .semibold))
                                Spacer()
                                Button("查看详情") { model.openUpdatePanel(autoCheck: false) }.controlSize(.small)
                                Button("知道了") { model.dismissPostUpdateNotice() }.controlSize(.small)
                            }
                            if let msg = st.message, !msg.isEmpty {
                                Text(msg).font(.system(size: 11)).foregroundStyle(.secondary).lineLimit(2)
                            }
                        }
                    } else if let notice = model.postUpdateNotice {
                        BannerBox(tint: .green) {
                            HStack {
                                Text("已更新至 v\(notice.new_version)").font(.system(size: 12, weight: .semibold))
                                Spacer()
                                Button("查看详情") { model.openUpdatePanel(autoCheck: false) }.controlSize(.small)
                                Button("知道了") { model.dismissPostUpdateNotice() }.controlSize(.small)
                            }
                            Text("旧版（v\(notice.previous_version)）已备份至 \(notice.backup_path)")
                                .font(.system(size: 11)).foregroundStyle(.secondary).lineLimit(2)
                        }
                    }

                    if model.coreDown {
                        BannerBox(tint: .red) {
                            HStack {
                                Text("后台核心进程未运行").font(.system(size: 12, weight: .semibold))
                                Spacer()
                                Button("复制诊断命令") { model.copyDoctorCommand() }
                                    .controlSize(.small)
                            }
                            Text("请运行 memlog doctor 检查 com.memlog.daemon 状态。")
                                .font(.system(size: 11.5)).foregroundStyle(.secondary)
                        }
                    } else if let paused = model.paused {
                        Text(paused.until == nil
                             ? "已暂停新消息采集，需手动恢复，已有记录保持不变。"
                             : "已暂停新消息采集，将于 \(hhmm(parseDate(paused.until))) 自动恢复，已有记录保持不变。")
                            .font(.system(size: 11)).foregroundStyle(.secondary)
                            .padding(.horizontal, 2)
                    } else if let target = model.activeFirstSetupSource {
                        let candidates = model.unconfiguredChatSources
                        let targetConvs = (model.lists[target.name] ?? []).filter { $0.currentState != "deny" }
                        let dmCount = targetConvs.filter { $0.isDM && $0.currentState == "off" }.count
                        let offCount = targetConvs.filter { $0.currentState == "off" }.count
                        BannerBox(tint: .accentColor) {
                            HStack(spacing: 6) {
                                Text("首次接入：设置 \(target.label) 记录范围").font(.system(size: 12, weight: .semibold))
                                Spacer()
                                if candidates.count > 1 {
                                    Picker("", selection: Binding(
                                        get: { target.name },
                                        set: { model.firstSetupSource = $0 }
                                    )) {
                                        ForEach(candidates) { c in Text(c.label).tag(c.name) }
                                    }
                                    .labelsHidden().controlSize(.small).fixedSize()
                                }
                            }
                            Text("仅作用于 \(target.label)（当前 \(offCount) 个会话，其中私聊 \(dmCount) 个），点击后确认范围再放行：")
                                .font(.system(size: 11.5)).foregroundStyle(.secondary)
                            HStack(spacing: 6) {
                                if dmCount > 0 {
                                    Button("仅私聊默认全采（\(dmCount)）") { model.applyFirstSetup(source: target.name, mode: "dm") }
                                        .buttonStyle(.borderedProminent).controlSize(.small)
                                }
                                Button("全部默认全采（\(offCount)）") { model.applyFirstSetup(source: target.name, mode: "all") }
                                    .controlSize(.small)
                                Button("手动勾选") { model.applyFirstSetup(source: target.name, mode: "manual") }
                                    .controlSize(.small)
                            }
                        }
                    } else if let firstNew = model.newConversations.first, model.bad.isEmpty {
                        BannerBox(tint: .accentColor) {
                            HStack {
                                Text("发现 \(model.newConversations.count) 个新会话尚未决定是否记录")
                                    .font(.system(size: 11.5))
                                Spacer()
                                Button("去选择") {
                                    model.route = .scope(firstNew.source)
                                    model.scopeQuery = ""
                                }
                                .controlSize(.small)
                            }
                        }
                    }

                    // 数据源表格（带明确列头与等宽数字对齐）
                    VStack(alignment: .leading, spacing: 6) {
                        let enabledCount = model.sortedSources.filter { model.isSourceEnabled($0.name) }.count
                        SectionHeader(title: "数据源", trailing: "已启用 \(enabledCount)/\(model.sortedSources.count)")
                        NativeCard {
                            if model.status == nil {
                                Text("还没有状态文件（核心进程尚未生成 status.json）")
                                    .font(.system(size: 11.5)).foregroundStyle(.secondary).padding(12)
                            } else {
                                SourceColumnHeader(isNarrow: isNarrow)
                                Divider()
                                ForEach(Array(model.sortedSources.enumerated()), id: \.element.id) { idx, s in
                                    if idx > 0 { Divider() }
                                    SourceRow(model: model, source: s, isNarrow: isNarrow)
                                }
                            }
                        }
                    }

                    // 最近提醒（默认折叠，异常或通过齿轮展开时显示）
                    if !model.alerts.isEmpty && (model.alertsExpanded || !model.bad.isEmpty) {
                        VStack(alignment: .leading, spacing: 6) {
                            HStack {
                                Text("最近提醒（\(model.alerts.count)）")
                                    .font(.system(size: 11.5, weight: .semibold)).foregroundStyle(.secondary)
                                Spacer()
                                Button(model.alertsExpanded ? "收起" : "展开") { model.alertsExpanded.toggle() }
                                    .buttonStyle(.link).font(.system(size: 11.5))
                            }
                            .padding(.horizontal, 2)

                            if model.alertsExpanded {
                                NativeCard {
                                    ForEach(Array(model.alerts.prefix(4).enumerated()), id: \.element.id) { idx, a in
                                        if idx > 0 { Divider() }
                                        HStack(alignment: .top, spacing: 8) {
                                            Text(hhmm(parseDate(a.ts)))
                                                .font(.system(size: 11)).foregroundStyle(.tertiary)
                                                .monospacedDigit().frame(width: 44, alignment: .leading)
                                            Text(a.message).font(.system(size: 11.5)).foregroundStyle(.secondary).lineLimit(2)
                                        }
                                        .padding(.horizontal, 12).padding(.vertical, 8)
                                    }
                                }
                            }
                        }
                    }
                }
                .padding(.horizontal, hPad)
                .padding(.top, 12)
                .padding(.bottom, 14)
                .modifier(MeasureScrollContent())
            }
            .modifier(AdaptiveScrollContainer(maxHeight: model.maxPanelHeight))
        }
    }
}

struct SourceColumnHeader: View {
    let isNarrow: Bool
    var body: some View {
        let gap: CGFloat = isNarrow ? 6 : 10
        HStack(spacing: gap) {
            Text("来源").frame(maxWidth: .infinity, alignment: .leading)
            Text("记录范围").frame(width: isNarrow ? 58 : 74, alignment: .trailing)
            Text("今日").frame(width: isNarrow ? 36 : 44, alignment: .trailing)
            Text("同步").frame(width: isNarrow ? 40 : 48, alignment: .trailing)
            Spacer().frame(width: isNarrow ? 10 : 12)
            Text("启用").frame(width: 32, alignment: .center)
        }
        .font(.system(size: 11, weight: .semibold))
        .foregroundStyle(.tertiary)
        .padding(.horizontal, isNarrow ? 10 : 12)
        .padding(.vertical, 7)
    }
}

struct SourceRow: View {
    @ObservedObject var model: Model
    let source: Source
    let isNarrow: Bool

    var body: some View {
        let enabled = model.isSourceEnabled(source.name)
        let sourceRecovering = enabled && model.paused == nil && !model.coreDown && (source.isRecovering || model.wakingFirstScreen)
        let dotColor: Color = !enabled ? Color.gray.opacity(0.42) : ((model.coreDown || !source.ok) ? Theme.redDot : ((model.paused != nil || sourceRecovering) ? Theme.amberDot : Theme.greenDot))
        let syncText: String = {
            if !enabled { return "—" }
            if !source.ok { return "失败" }
            if sourceRecovering {
                return (source.state == "waiting_network" || model.isWaitingNetwork) ? "等网" : "同步中"
            }
            return hhmm(parseDate(source.last))
        }()
        let syncColor: Color = !enabled ? Color.secondary.opacity(0.6) : (!source.ok ? Theme.redText : (sourceRecovering ? Theme.amberText : .secondary))
        let gap: CGFloat = isNarrow ? 6 : 10
        let scopeW: CGFloat = isNarrow ? 58 : 74
        let todayW: CGFloat = isNarrow ? 36 : 44
        let syncW: CGFloat = isNarrow ? 40 : 48
        let chevW: CGFloat = isNarrow ? 10 : 12

        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: gap) {
                Button {
                    if enabled {
                        model.openMenu = nil
                        model.route = .scope(source.name)
                        model.scopeQuery = ""
                        model.showOff = false
                        model.showDenied = false
                    }
                } label: {
                    HStack(spacing: gap) {
                        HStack(spacing: isNarrow ? 6 : 8) {
                            Circle().fill(dotColor).frame(width: 7.5, height: 7.5)
                            Text(source.label)
                                .font(.system(size: isNarrow ? 12.5 : 13, weight: enabled ? .medium : .regular))
                                .foregroundStyle(enabled ? .primary : .tertiary)
                                .lineLimit(1)
                                .truncationMode(.tail)
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)

                        Text(model.scopeSummary(for: source.name))
                            .font(.system(size: 11.5)).monospacedDigit().lineLimit(1)
                            .foregroundStyle(!enabled || !source.supportsScope ? .tertiary : .secondary)
                            .frame(width: scopeW, alignment: .trailing)

                        Text(!enabled || model.coreDown ? "—" : "\(source.today)")
                            .font(.system(size: 11.5)).monospacedDigit().lineLimit(1)
                            .foregroundStyle(enabled ? .secondary : .tertiary)
                            .frame(width: todayW, alignment: .trailing)

                        Text(syncText)
                            .font(.system(size: 11.5, weight: (enabled && !source.ok) ? .semibold : .regular))
                            .monospacedDigit().lineLimit(1)
                            .foregroundStyle(syncColor)
                            .frame(width: syncW, alignment: .trailing)

                        Image(systemName: "chevron.right")
                            .font(.system(size: 10, weight: .semibold))
                            .foregroundStyle(.tertiary)
                            .opacity(enabled ? 1 : 0)
                            .frame(width: chevW, alignment: .center)
                    }
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .disabled(!enabled)

                Toggle("", isOn: Binding(
                    get: { enabled },
                    set: { model.run(["source", source.name, $0 ? "on" : "off"]) }
                ))
                .labelsHidden().toggleStyle(.switch).controlSize(.mini)
                .frame(width: 32, alignment: .center)
            }

            if enabled, !source.ok, let err = source.error, !err.isEmpty {
                HStack(spacing: 8) {
                    Text(err).font(.system(size: 11)).foregroundStyle(Theme.redText).lineLimit(2)
                    Spacer()
                    Button(model.retrying.contains(source.name) ? "重试中…" : "重试") {
                        model.retry(source: source.name)
                    }
                    .controlSize(.mini)
                    .disabled(model.retrying.contains(source.name))
                }
                .padding(.horizontal, 8).padding(.vertical, 6)
                .background(RoundedRectangle(cornerRadius: 6).fill(Theme.redSoft))
                .overlay(RoundedRectangle(cornerRadius: 6).stroke(Theme.redBorder, lineWidth: 1))
                .padding(.leading, 15)
            }
        }
        .padding(.horizontal, isNarrow ? 10 : 12)
        .padding(.vertical, isNarrow ? 8 : 9)
        .opacity(model.paused != nil && enabled ? 0.76 : 1)
    }
}

// ---- 独立搜索记录页（空白进入，按来源筛选，关键词高亮，真实只读检索）----
struct SearchRecordsView: View {
    @ObservedObject var model: Model
    let isNarrow: Bool

    var body: some View {
        let hPad: CGFloat = isNarrow ? 12 : 16
        let q = model.recordQuery.trimmingCharacters(in: .whitespacesAndNewlines)
        let hits = model.filteredRecordHits

        VStack(spacing: 0) {
            VStack(alignment: .leading, spacing: 8) {
                HStack(spacing: 8) {
                    Button { model.exitSearchToHome() } label: {
                        HStack(spacing: 3) {
                            Image(systemName: "chevron.left").font(.system(size: 11.5, weight: .semibold))
                            Text("返回").font(.system(size: 12.5, weight: .medium))
                        }
                        .foregroundStyle(Color.accentColor)
                    }
                    .buttonStyle(.plain)

                    Text("搜索记录").font(.system(size: 13.5, weight: .semibold))
                    Spacer()
                    Text(q.isEmpty ? "跨来源检索" : (model.recordSearching ? "检索中…" : "命中 \(hits.count) 条"))
                        .font(.system(size: 11.5)).foregroundStyle(.secondary).monospacedDigit()
                }

                // 搜索框
                HStack(spacing: 7) {
                    Image(systemName: "magnifyingglass").font(.system(size: 12.5)).foregroundStyle(.secondary)
                    TextField("输入关键词搜索已记录内容…", text: Binding(
                        get: { model.recordQuery },
                        set: { model.updateRecordQuery($0) }
                    ))
                    .textFieldStyle(.plain)
                    .font(.system(size: 12.5))
                    if !model.recordQuery.isEmpty {
                        Button { model.updateRecordQuery("", immediate: true) } label: {
                            Image(systemName: "xmark.circle.fill").font(.system(size: 12.5)).foregroundStyle(.secondary)
                        }
                        .buttonStyle(.plain)
                    }
                }
                .padding(.horizontal, 10).frame(height: 30)
                .background(RoundedRectangle(cornerRadius: 8).fill(Color.primary.opacity(0.06)))

                // 来源筛选条（有输入时始终可按来源独立检索，避免某来源不在跨源前 30 条内时点不到）
                if !q.isEmpty && (!model.availableRecordSources.isEmpty || model.recordSourceFilter != "all") {
                    ScrollView(.horizontal, showsIndicators: false) {
                        HStack(spacing: 6) {
                            FilterChip(
                                title: "全部",
                                count: model.recordSourceFilter == "all" ? model.recordHits.count : (model.recordAllTotal > 0 ? model.recordAllTotal : nil),
                                active: model.recordSourceFilter == "all"
                            ) {
                                model.setRecordSourceFilter("all")
                            }
                            ForEach(model.availableRecordSources, id: \.id) { item in
                                FilterChip(title: item.label, count: item.count, active: model.recordSourceFilter == item.id) {
                                    model.setRecordSourceFilter(item.id)
                                }
                            }
                        }
                    }
                }
            }
            .padding(.horizontal, hPad)
            .padding(.top, 12).padding(.bottom, 10)

            Divider()

            ScrollView {
                VStack(alignment: .leading, spacing: 10) {
                    if q.isEmpty {
                        VStack(spacing: 8) {
                            Image(systemName: "magnifyingglass")
                                .font(.system(size: 16, weight: .medium))
                                .foregroundStyle(.tertiary)
                                .frame(width: 36, height: 36)
                                .background(RoundedRectangle(cornerRadius: 10).fill(Theme.cardFill))
                                .overlay(RoundedRectangle(cornerRadius: 10).stroke(Theme.border, lineWidth: 1))
                            Text("搜索全部已记录的工作记忆")
                                .font(.system(size: 13, weight: .semibold))
                            Text("空白进入不展示历史；输入关键词后仅在本地只读检索，支持按来源筛选与查看前后文。")
                                .font(.system(size: 11.5)).foregroundStyle(.secondary)
                                .multilineTextAlignment(.center)
                                .frame(maxWidth: 310)
                        }
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 22)
                    } else if model.recordSearching && hits.isEmpty {
                        HStack(spacing: 8) {
                            ProgressView().controlSize(.small)
                            Text("正在检索本地记录…").font(.system(size: 12)).foregroundStyle(.secondary)
                        }
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 24)
                    } else if let err = model.recordSearchError {
                        NativeCard {
                            Text(err).font(.system(size: 12)).foregroundStyle(Theme.redText).padding(14)
                        }
                    } else if hits.isEmpty {
                        NativeCard {
                            VStack(spacing: 8) {
                                Text("未找到相关记录").font(.system(size: 13, weight: .semibold))
                                if model.recordSourceFilter != "all" {
                                    Text("当前来源「\(sourceLabels[model.recordSourceFilter] ?? model.recordSourceFilter)」下没有命中「\(q)」的记录。")
                                        .font(.system(size: 11.5)).foregroundStyle(.secondary)
                                        .multilineTextAlignment(.center)
                                    Button("查看全部来源") { model.setRecordSourceFilter("all") }
                                        .controlSize(.small)
                                } else {
                                    Text("没有包含「\(q)」的记录，可换个关键词或用空格拆词重试。")
                                        .font(.system(size: 11.5)).foregroundStyle(.secondary)
                                        .multilineTextAlignment(.center)
                                }
                            }
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 20).padding(.horizontal, 14)
                        }
                    } else {
                        NativeCard {
                            ForEach(Array(hits.enumerated()), id: \.element.uid) { idx, hit in
                                if idx > 0 { Divider() }
                                Button { model.openRecordContext(hit) } label: {
                                    VStack(alignment: .leading, spacing: 5) {
                                        HStack(spacing: 5) {
                                            Text(hit.sourceLabel)
                                                .font(.system(size: 10.5, weight: .semibold))
                                                .padding(.horizontal, 6).padding(.vertical, 2)
                                                .background(RoundedRectangle(cornerRadius: 4).fill(Color.primary.opacity(0.08)))
                                            Text(hit.displayConv)
                                                .font(.system(size: 11.5, weight: .medium))
                                                .lineLimit(1)
                                            Text("· \(hit.displayActor)")
                                                .font(.system(size: 11.5)).foregroundStyle(.tertiary)
                                                .lineLimit(1)
                                            Spacer(minLength: 4)
                                            Text(recordTime(hit.ts))
                                                .font(.system(size: 11)).foregroundStyle(.tertiary)
                                                .monospacedDigit()
                                        }
                                        Text(highlightedText(hit.text, query: q))
                                            .font(.system(size: 12.5))
                                            .lineLimit(2)
                                            .frame(maxWidth: .infinity, alignment: .leading)
                                        HStack {
                                            Spacer()
                                            HStack(spacing: 2) {
                                                Text("查看前后文").font(.system(size: 11))
                                                Image(systemName: "chevron.right").font(.system(size: 9.5, weight: .semibold))
                                            }
                                            .foregroundStyle(.tertiary)
                                        }
                                    }
                                    .padding(.horizontal, isNarrow ? 10 : 12).padding(.vertical, 10)
                                    .contentShape(Rectangle())
                                }
                                .buttonStyle(.plain)
                            }
                        }
                    }
                }
                .padding(.horizontal, hPad)
                .padding(.top, 12).padding(.bottom, 14)
                .modifier(MeasureScrollContent())
            }
            .modifier(AdaptiveScrollContainer(maxHeight: model.maxPanelHeight))
        }
    }
}

struct FilterChip: View {
    let title: String
    let count: Int?
    let active: Bool
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            HStack(spacing: 4) {
                Text(title).font(.system(size: 11, weight: .medium))
                if let count {
                    Text("\(count)").font(.system(size: 10.5)).monospacedDigit().opacity(0.78)
                }
            }
            .padding(.horizontal, 8).frame(height: 24)
            .background(RoundedRectangle(cornerRadius: 6).fill(active ? Color.accentColor.opacity(0.12) : Theme.controlFill))
            .overlay(RoundedRectangle(cornerRadius: 6).stroke(active ? Color.accentColor.opacity(0.32) : Theme.border, lineWidth: 1))
            .foregroundStyle(active ? Color.accentColor : .secondary)
        }
        .buttonStyle(.plain)
    }
}

// ---- 搜索结果前后文页（含本地图片缩略图与点击放大，返回保留搜索条件）----
struct SearchContextView: View {
    @ObservedObject var model: Model
    let hit: SearchHit
    let isNarrow: Bool

    var body: some View {
        let hPad: CGFloat = isNarrow ? 12 : 16

        VStack(spacing: 0) {
            VStack(alignment: .leading, spacing: 8) {
                HStack(spacing: 8) {
                    Button { model.backToSearchResults() } label: {
                        HStack(spacing: 3) {
                            Image(systemName: "chevron.left").font(.system(size: 11.5, weight: .semibold))
                            Text("返回结果").font(.system(size: 12.5, weight: .medium))
                        }
                        .foregroundStyle(Color.accentColor)
                    }
                    .buttonStyle(.plain)

                    Text(hit.displayConv)
                        .font(.system(size: 13.5, weight: .semibold))
                        .lineLimit(1)
                    Spacer()
                }
                HStack(spacing: 6) {
                    Text(hit.sourceLabel)
                        .font(.system(size: 10.5, weight: .semibold))
                        .padding(.horizontal, 6).padding(.vertical, 2)
                        .background(RoundedRectangle(cornerRadius: 4).fill(Color.primary.opacity(0.08)))
                    Text("发送人：\(hit.displayActor)")
                        .font(.system(size: 11.5)).foregroundStyle(.secondary).lineLimit(1)
                    Spacer()
                    Text(recordTime(hit.ts))
                        .font(.system(size: 11)).foregroundStyle(.tertiary).monospacedDigit()
                }
            }
            .padding(.horizontal, hPad)
            .padding(.top, 12).padding(.bottom, 10)

            Divider()

            ScrollView {
                VStack(alignment: .leading, spacing: 6) {
                    SectionHeader(title: "前后文（共 \(model.contextEvents.count) 条）", trailing: "返回保留当前搜索")
                    if model.contextLoading {
                        NativeCard {
                            HStack(spacing: 8) {
                                ProgressView().controlSize(.small)
                                Text("正在加载前后文…").font(.system(size: 12)).foregroundStyle(.secondary)
                            }
                            .frame(maxWidth: .infinity).padding(18)
                        }
                    } else if let err = model.contextError {
                        NativeCard {
                            Text(err).font(.system(size: 12)).foregroundStyle(Theme.redText).padding(14)
                        }
                    } else if model.contextMissingAnchor || model.contextEvents.isEmpty {
                        NativeCard {
                            VStack(spacing: 6) {
                                Text("未找到该条记录的前后文").font(.system(size: 12.5, weight: .semibold))
                                Text("原始记录可能已被移除或不在当前本地库中，未展示其他会话或无关消息。")
                                    .font(.system(size: 11.5)).foregroundStyle(.secondary)
                                    .multilineTextAlignment(.center)
                            }
                            .frame(maxWidth: .infinity).padding(.vertical, 18).padding(.horizontal, 14)
                        }
                    } else {
                        NativeCard {
                            ForEach(Array(model.contextEvents.enumerated()), id: \.element.uid) { idx, ev in
                                if idx > 0 { Divider() }
                                let isHit = (ev.source == hit.source && ev.id == hit.id)
                                VStack(alignment: .leading, spacing: 5) {
                                    HStack {
                                        HStack(spacing: 6) {
                                            Text(ev.displayActor).font(.system(size: 11.5, weight: .semibold))
                                            if isHit {
                                                Text("命中")
                                                    .font(.system(size: 10, weight: .semibold))
                                                    .foregroundStyle(.white)
                                                    .padding(.horizontal, 5).padding(.vertical, 1)
                                                    .background(RoundedRectangle(cornerRadius: 4).fill(Color.accentColor))
                                            }
                                        }
                                        Spacer()
                                        Text(hhmm(parseDate(ev.ts)))
                                            .font(.system(size: 11)).foregroundStyle(.tertiary).monospacedDigit()
                                    }
                                    Text(highlightedText(ev.text, query: model.recordQuery))
                                        .font(.system(size: 12.5))
                                        .frame(maxWidth: .infinity, alignment: .leading)
                                    ForEach(ev.localImages, id: \.self) { imgPath in
                                        if let nsImg = NSImage(contentsOfFile: imgPath) {
                                            Button { model.zoomedImagePath = imgPath } label: {
                                                VStack(spacing: 0) {
                                                    Image(nsImage: nsImg)
                                                        .resizable()
                                                        .aspectRatio(contentMode: .fill)
                                                        .frame(maxWidth: .infinity, maxHeight: 168)
                                                        .clipped()
                                                    Divider()
                                                    HStack {
                                                        Text(URL(fileURLWithPath: imgPath).lastPathComponent)
                                                            .font(.system(size: 11)).foregroundStyle(.secondary).lineLimit(1)
                                                        Spacer()
                                                        Text("点击放大").font(.system(size: 11, weight: .medium)).foregroundStyle(Color.accentColor)
                                                    }
                                                    .padding(.horizontal, 10).padding(.vertical, 6)
                                                }
                                                .background(RoundedRectangle(cornerRadius: 8).fill(Theme.controlFill))
                                                .clipShape(RoundedRectangle(cornerRadius: 8))
                                                .overlay(RoundedRectangle(cornerRadius: 8).stroke(Theme.border, lineWidth: 1))
                                            }
                                            .buttonStyle(.plain)
                                            .padding(.top, 4)
                                        }
                                    }
                                }
                                .padding(.horizontal, isNarrow ? 10 : 12).padding(.vertical, 10)
                                .background(isHit ? Color.accentColor.opacity(0.09) : Color.clear)
                                .overlay(alignment: .leading) {
                                    if isHit {
                                        Rectangle().fill(Color.accentColor).frame(width: 3)
                                    }
                                }
                            }
                        }
                    }
                }
                .padding(.horizontal, hPad)
                .padding(.top, 12).padding(.bottom, 14)
                .modifier(MeasureScrollContent())
            }
            .modifier(AdaptiveScrollContainer(maxHeight: model.maxPanelHeight))
        }
    }
}

struct ImageLightbox: View {
    let path: String
    let onClose: () -> Void

    var body: some View {
        ZStack {
            Color.black.opacity(0.68).onTapGesture(perform: onClose)
            VStack(spacing: 0) {
                HStack {
                    Text(URL(fileURLWithPath: path).lastPathComponent)
                        .font(.system(size: 12, weight: .semibold)).lineLimit(1)
                    Spacer()
                    Button("关闭") { onClose() }.controlSize(.small)
                }
                .padding(.horizontal, 12).padding(.vertical, 8)
                Divider()
                if let nsImg = NSImage(contentsOfFile: path) {
                    Image(nsImage: nsImg)
                        .resizable()
                        .aspectRatio(contentMode: .fit)
                        .padding(12)
                }
            }
            .background(RoundedRectangle(cornerRadius: 11).fill(Color(NSColor.windowBackgroundColor)))
            .overlay(RoundedRectangle(cornerRadius: 11).stroke(Theme.border, lineWidth: 1))
            .padding(16)
        }
    }
}

// ---- 按来源记录范围详情页（保留来源内会话筛选、默认策略、@我例外、三档切换与拉黑恢复）----
struct ScopeView: View {
    @ObservedObject var model: Model
    let source: String
    let isNarrow: Bool

    private var label: String { sourceLabels[source] ?? source }
    private var convs: [Conversation] { model.lists[source] ?? [] }
    private var supportsScope: Bool { !ruleOnlySourceIDs.contains(source) }
    private var supportsMentionAnywhere: Bool { source == "slack" || model.mentionAnywhereEnabled(source) }

    var body: some View {
        let hPad: CGFloat = isNarrow ? 12 : 16
        let q = model.scopeQuery.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let selected = convs.filter { $0.currentState == "all" || $0.currentState == "related" }
        let news = convs.filter { $0.isNew }
        let rest = convs.filter { $0.currentState == "off" && !$0.isNew }
        let denied = convs.filter { $0.currentState == "deny" }

        VStack(spacing: 0) {
            VStack(alignment: .leading, spacing: 8) {
                HStack(spacing: 8) {
                    Button {
                        model.route = .home
                        model.scopeQuery = ""
                    } label: {
                        HStack(spacing: 3) {
                            Image(systemName: "chevron.left").font(.system(size: 11.5, weight: .semibold))
                            Text("返回").font(.system(size: 12.5, weight: .medium))
                        }
                        .foregroundStyle(Color.accentColor)
                    }
                    .buttonStyle(.plain)

                    Text("\(label) · 记录范围").font(.system(size: 13.5, weight: .semibold)).lineLimit(1)
                    Spacer()
                    Text(model.scopeSummary(for: source))
                        .font(.system(size: 11.5)).foregroundStyle(.secondary).monospacedDigit()
                }

                if supportsScope {
                    HStack(spacing: 7) {
                        Image(systemName: "magnifyingglass").font(.system(size: 12.5)).foregroundStyle(.secondary)
                        TextField("在 \(label) 中筛选会话名…", text: $model.scopeQuery)
                            .textFieldStyle(.plain).font(.system(size: 12.5))
                        if !model.scopeQuery.isEmpty {
                            Button { model.scopeQuery = "" } label: {
                                Image(systemName: "xmark.circle.fill").font(.system(size: 12.5)).foregroundStyle(.secondary)
                            }
                            .buttonStyle(.plain)
                        }
                    }
                    .padding(.horizontal, 10).frame(height: 30)
                    .background(RoundedRectangle(cornerRadius: 8).fill(Color.primary.opacity(0.06)))

                    HStack(spacing: 6) {
                        PolicyChip(title: "新会话默认全采", active: model.defaultAllEnabled(source)) {
                            model.setDefault(source: source, enable: !model.defaultAllEnabled(source), dm: false)
                        }
                        if convs.contains(where: { $0.isDM }) {
                            PolicyChip(title: "新私聊默认全采", active: model.defaultDMEnabled(source)) {
                                model.setDefault(source: source, enable: !model.defaultDMEnabled(source), dm: true)
                            }
                        }
                        if supportsMentionAnywhere {
                            PolicyChip(title: "未勾选也采 @我", active: model.mentionAnywhereEnabled(source), tint: .orange) {
                                model.setMentionAnywhere(source: source, enable: !model.mentionAnywhereEnabled(source))
                            }
                        }
                        Spacer(minLength: 0)
                    }
                }
            }
            .padding(.horizontal, hPad)
            .padding(.top, 12).padding(.bottom, 10)

            Divider()

            ScrollView {
                LazyVStack(alignment: .leading, spacing: 12) {
                    if !supportsScope {
                        NativeCard {
                            VStack(alignment: .leading, spacing: 6) {
                                Text("采集方式：按规则").font(.system(size: 12.5, weight: .semibold))
                                Text("\(label) 为引用源，按规则自动记录近 30 天与你相关的状态变化和评论，不支持按单个会话拆分勾选。")
                                    .font(.system(size: 12)).foregroundStyle(.secondary)
                            }
                            .padding(12)
                        }
                    } else if convs.isEmpty {
                        Text("核心进程尚未发现 \(label) 的会话列表（启动后 1～2 分钟内生成）")
                            .font(.system(size: 12)).foregroundStyle(.secondary).padding(.top, 10)
                    } else if !q.isEmpty {
                        let hits = convs.filter { $0.currentState != "deny" && $0.name.lowercased().contains(q) }
                        VStack(alignment: .leading, spacing: 6) {
                            SectionHeader(title: "匹配会话", trailing: hits.count > 200 ? "显示前 200 / 共 \(hits.count)" : "\(hits.count)")
                            NativeCard {
                                if hits.isEmpty {
                                    Text("没有匹配的会话（已拉黑会话不出现在搜索中）")
                                        .font(.system(size: 12)).foregroundStyle(.secondary).padding(12)
                                } else {
                                    ForEach(Array(hits.prefix(200).enumerated()), id: \.element.id) { idx, c in
                                        if idx > 0 { Divider() }
                                        ConvInlineRow(model: model, source: source, conv: c, isNarrow: isNarrow)
                                    }
                                }
                            }
                        }
                    } else {
                        VStack(alignment: .leading, spacing: 6) {
                            SectionHeader(title: "已选（\(selected.count)）", trailing: "⊘ = 完全不记录")
                            NativeCard {
                                if selected.isEmpty {
                                    Text("还没有勾选的会话").font(.system(size: 12)).foregroundStyle(.secondary).padding(12)
                                } else {
                                    ForEach(Array(selected.enumerated()), id: \.element.id) { idx, c in
                                        if idx > 0 { Divider() }
                                        ConvInlineRow(model: model, source: source, conv: c, isNarrow: isNarrow)
                                    }
                                }
                            }
                        }

                        if !news.isEmpty {
                            VStack(alignment: .leading, spacing: 6) {
                                SectionHeader(title: "新发现 · 近 7 天", trailing: "\(news.count)")
                                NativeCard {
                                    ForEach(Array(news.enumerated()), id: \.element.id) { idx, c in
                                        if idx > 0 { Divider() }
                                        ConvInlineRow(model: model, source: source, conv: c, isNarrow: isNarrow)
                                    }
                                }
                            }
                        }

                        if !rest.isEmpty || !denied.isEmpty {
                            NativeCard {
                                if !rest.isEmpty {
                                    Button { model.showOff.toggle() } label: {
                                        HStack {
                                            Text("未记录（\(rest.count)）").font(.system(size: 11.5, weight: .medium)).foregroundStyle(.secondary)
                                            Spacer()
                                            Text(model.showOff ? "收起" : "展开").font(.system(size: 11.5)).foregroundStyle(Color.accentColor)
                                        }
                                        .padding(.horizontal, 12).padding(.vertical, 8)
                                        .contentShape(Rectangle())
                                    }
                                    .buttonStyle(.plain)

                                    if model.showOff {
                                        Divider()
                                        ForEach(Array(rest.prefix(300).enumerated()), id: \.element.id) { idx, c in
                                            if idx > 0 { Divider() }
                                            ConvInlineRow(model: model, source: source, conv: c, isNarrow: isNarrow)
                                        }
                                        if rest.count > 300 {
                                            Divider()
                                            Text("仅显示前 300 个，其余请用上方筛选定位")
                                                .font(.system(size: 11)).foregroundStyle(.secondary).padding(10)
                                        }
                                    }
                                }

                                if !rest.isEmpty && !denied.isEmpty { Divider() }

                                if !denied.isEmpty {
                                    Button { model.showDenied.toggle() } label: {
                                        HStack {
                                            Text("已拉黑 · 完全不记录（\(denied.count)）").font(.system(size: 11.5, weight: .medium)).foregroundStyle(.secondary)
                                            Spacer()
                                            Text(model.showDenied ? "收起" : "展开").font(.system(size: 11.5)).foregroundStyle(Color.accentColor)
                                        }
                                        .padding(.horizontal, 12).padding(.vertical, 8)
                                        .contentShape(Rectangle())
                                    }
                                    .buttonStyle(.plain)

                                    if model.showDenied {
                                        Divider()
                                        ForEach(Array(denied.enumerated()), id: \.element.id) { idx, c in
                                            if idx > 0 { Divider() }
                                            ConvInlineRow(model: model, source: source, conv: c, isNarrow: isNarrow)
                                        }
                                        Divider()
                                        Text(model.mentionAnywhereEnabled(source)
                                             ? "已拉黑会话不写入白名单文件、不出现在搜索与新发现；点 ⊘ 解除后回到「不记录」（本来源已开 @我 例外，解除后 @我 会重新记录）。"
                                             : "已拉黑会话不写入白名单文件、不出现在搜索与新发现；点 ⊘ 解除后回到「不记录」。")
                                            .font(.system(size: 11)).foregroundStyle(.secondary)
                                            .padding(.horizontal, 12).padding(.vertical, 8)
                                    }
                                }
                            }
                        }
                    }
                }
                .padding(.horizontal, hPad)
                .padding(.top, 12).padding(.bottom, 14)
                .modifier(MeasureScrollContent())
            }
            .modifier(AdaptiveScrollContainer(maxHeight: model.maxPanelHeight))

            if supportsScope {
                Divider()
                Text(privacyNote)
                    .font(.system(size: 11)).foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, hPad).padding(.vertical, 8)
            }
        }
    }

    private var privacyNote: String {
        if supportsMentionAnywhere && model.mentionAnywhereEnabled(source) {
            return "未勾选会话默认不写盘；已开启「@我例外」：未勾选会话里 @我 及所在 thread / 前后文仍会记录（拉黑会话除外）。停止记录默认保留历史。"
        }
        return "未勾选会话内容不写盘。「相关」只收私聊、我发的、@我 和我参与的 thread；拉黑即完全不记录。停止记录默认保留历史。"
    }
}

struct PolicyChip: View {
    let title: String
    let active: Bool
    var tint: Color = .accentColor
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            HStack(spacing: 4) {
                Image(systemName: active ? "checkmark" : "plus").font(.system(size: 9.5, weight: .bold))
                Text(title).font(.system(size: 11, weight: .medium))
            }
            .padding(.horizontal, 8).frame(height: 24)
            .background(RoundedRectangle(cornerRadius: 6).fill(active ? tint.opacity(0.13) : Theme.controlFill))
            .overlay(RoundedRectangle(cornerRadius: 6).stroke(active ? tint.opacity(0.32) : Theme.border, lineWidth: 1))
            .foregroundStyle(active ? tint : .secondary)
        }
        .buttonStyle(.plain)
    }
}

struct ConvInlineRow: View {
    @ObservedObject var model: Model
    let source: String
    let conv: Conversation
    let isNarrow: Bool

    var body: some View {
        let cur = conv.currentState
        HStack(spacing: isNarrow ? 6 : 10) {
            VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: 5) {
                    Text(conv.name).font(.system(size: 12.5, weight: .medium)).lineLimit(1)
                    if conv.isNew {
                        Text("新").font(.system(size: 10, weight: .semibold))
                            .padding(.horizontal, 5).padding(.vertical, 1)
                            .background(RoundedRectangle(cornerRadius: 4).fill(Color.accentColor.opacity(0.14)))
                            .foregroundStyle(Color.accentColor)
                    }
                    if cur == "deny" {
                        Text("已拉黑").font(.system(size: 10, weight: .semibold))
                            .padding(.horizontal, 5).padding(.vertical, 1)
                            .background(RoundedRectangle(cornerRadius: 4).fill(Theme.redSoft))
                            .foregroundStyle(Theme.redText)
                    }
                }
                if conv.eventCount > 0 {
                    Text("\(conv.eventCount) 条历史").font(.system(size: 11)).foregroundStyle(.tertiary).monospacedDigit()
                }
            }
            Spacer(minLength: 4)

            HStack(spacing: 1) {
                segButton("全部", state: "all", current: cur, activeColor: .accentColor)
                segButton("相关", state: "related", current: cur, activeColor: .orange)
                segButton("不记", state: "off", current: cur, activeColor: Color(NSColor.controlBackgroundColor), textWhenActive: .primary)
            }
            .padding(2)
            .frame(height: 26)
            .background(RoundedRectangle(cornerRadius: 6).fill(Color.primary.opacity(0.07)))

            Button {
                model.setState(source: source, conv: conv, state: cur == "deny" ? "off" : "deny")
            } label: {
                Image(systemName: "nosign")
                    .font(.system(size: 11.5, weight: .medium))
                    .frame(width: 26, height: 26)
                    .background(RoundedRectangle(cornerRadius: 6).fill(cur == "deny" ? Theme.redSoft : Theme.controlFill))
                    .overlay(RoundedRectangle(cornerRadius: 6).stroke(cur == "deny" ? Theme.redBorder : Theme.border, lineWidth: 1))
                    .foregroundStyle(cur == "deny" ? Theme.redText : .secondary)
            }
            .buttonStyle(.plain)
            .help(cur == "deny" ? "解除完全不记录" : "完全不记录（拉黑）")
        }
        .padding(.horizontal, isNarrow ? 10 : 12).padding(.vertical, 7)
    }

    private func segButton(_ title: String, state: String, current: String, activeColor: Color, textWhenActive: Color = .white) -> some View {
        let on = (current == state)
        return Button {
            model.setState(source: source, conv: conv, state: state)
        } label: {
            Text(title)
                .font(.system(size: isNarrow ? 10.5 : 11, weight: .medium))
                .padding(.horizontal, isNarrow ? 5 : 7).frame(height: 22)
                .background(RoundedRectangle(cornerRadius: 4.5).fill(on ? activeColor : Color.clear))
                .foregroundStyle(on ? textWhenActive : .secondary)
        }
        .buttonStyle(.plain)
    }
}

// ---- 独立原生更新面板（不依赖菜单栏弹窗焦点）----
struct UpdateWindowView: View {
    @ObservedObject var model: Model
    var onClose: (() -> Void)? = nil

    private var currentVersionText: String {
        let v = model.currentRepoVersion()
        return v.isEmpty ? "未知" : "v\(v)"
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            // 顶部标题栏
            HStack(spacing: 10) {
                Image(systemName: "arrow.triangle.2.circlepath.circle.fill")
                    .font(.system(size: 22))
                    .foregroundStyle(Color.accentColor)
                VStack(alignment: .leading, spacing: 2) {
                    Text("memlog 软件更新")
                        .font(.system(size: 14.5, weight: .semibold))
                    Text("当前安装版本：\(currentVersionText)")
                        .font(.system(size: 11.5))
                        .foregroundStyle(.secondary)
                        .monospacedDigit()
                }
                Spacer()
                if model.updateApplying || model.updateState?.status == "running" {
                    SoftStatusPill(text: "更新中", bg: Color.accentColor.opacity(0.14), fg: Color.accentColor, dot: Color.accentColor)
                } else if model.updateChecking {
                    SoftStatusPill(text: "检查中", bg: Theme.amberSoft, fg: Theme.amberText, dot: Theme.amberDot)
                }
            }
            .padding(.horizontal, 18)
            .padding(.vertical, 14)

            Divider()

            ScrollView {
                VStack(alignment: .leading, spacing: 12) {
                    if model.updateApplying || model.updateState?.status == "running" {
                        progressSection(state: model.updateState)
                    } else if let st = model.updateState, st.status != "up_to_date" {
                        terminalStateSection(state: st)
                    } else if let notice = model.postUpdateNotice, model.updateCheck == nil && !model.updateChecking {
                        legacyNoticeSection(notice: notice)
                    } else if model.updateChecking {
                        checkingSection()
                    } else if let chk = model.updateCheck {
                        checkResultSection(chk: chk)
                    } else {
                        idleSection()
                    }
                }
                .padding(18)
            }
        }
        .frame(width: 472)
        .frame(minHeight: 280, maxHeight: 540)
        .background(Color(NSColor.windowBackgroundColor))
    }

    @ViewBuilder
    private func checkingSection() -> some View {
        NativeCard {
            HStack(spacing: 12) {
                ProgressView().controlSize(.regular)
                VStack(alignment: .leading, spacing: 4) {
                    Text("正在检查更新…")
                        .font(.system(size: 13, weight: .semibold))
                    Text("正在查询官方 GitHub Releases 最新发行版并执行本地安全预检。")
                        .font(.system(size: 11.5))
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
                Spacer()
            }
            .padding(14)
        }
    }

    @ViewBuilder
    private func idleSection() -> some View {
        NativeCard {
            VStack(alignment: .leading, spacing: 10) {
                Text("检查官方公开版更新")
                    .font(.system(size: 13, weight: .semibold))
                Text("仅从官方 GitHub Releases（HenryChen-CT/memlog）校验并获取发行包；更新前自动备份受管文件与数据库，发现本地定制或活跃任务会自动拦截。")
                    .font(.system(size: 11.5))
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                HStack {
                    Spacer()
                    Button("立即检查更新") { model.checkForUpdates(openWindow: false) }
                        .buttonStyle(.borderedProminent)
                }
            }
            .padding(14)
        }
    }

    @ViewBuilder
    private func progressSection(state: UpdateStateFile?) -> some View {
        let cur = state?.current_version ?? model.currentRepoVersion()
        let tgt = state?.target_version ?? model.updateCheck?.latest_version ?? ""
        let completed = Set(state?.completed_stages ?? [])
        let activeKey = state?.stage ?? "checking"

        BannerBox(tint: .accentColor) {
            HStack(spacing: 8) {
                ProgressView().controlSize(.small)
                Text(tgt.isEmpty ? "正在执行更新…" : "正在更新：v\(cur) → v\(tgt)")
                    .font(.system(size: 13, weight: .semibold))
                    .monospacedDigit()
                Spacer()
            }
            Text(state?.stage_label ?? "正在按阶段执行备份、替换与健康验证，请稍候…")
                .font(.system(size: 11.5))
                .foregroundStyle(.secondary)
        }

        NativeCard {
            VStack(alignment: .leading, spacing: 0) {
                ForEach(Array(updateStageDefs.enumerated()), id: \.element.key) { idx, item in
                    if idx > 0 { Divider() }
                    let isDone = completed.contains(item.key)
                    let isCurrent = !isDone && activeKey == item.key
                    HStack(spacing: 10) {
                        if isDone {
                            Image(systemName: "checkmark.circle.fill")
                                .font(.system(size: 13))
                                .foregroundStyle(Theme.greenDot)
                                .frame(width: 16)
                        } else if isCurrent {
                            ProgressView()
                                .controlSize(.mini)
                                .frame(width: 16)
                        } else {
                            Image(systemName: "circle")
                                .font(.system(size: 12))
                                .foregroundStyle(.tertiary)
                                .frame(width: 16)
                        }
                        Text(item.title)
                            .font(.system(size: 12, weight: isCurrent ? .semibold : .regular))
                            .foregroundStyle(isDone || isCurrent ? .primary : .secondary)
                        Spacer()
                        Text(isDone ? "已完成" : (isCurrent ? "进行中" : "等待中"))
                            .font(.system(size: 11))
                            .foregroundStyle(isDone ? Theme.greenText : (isCurrent ? Color.accentColor : Color.secondary.opacity(0.6)))
                    }
                    .padding(.horizontal, 12)
                    .padding(.vertical, 8)
                }
            }
        }

        Text("安装阶段会短暂重启后台采集与菜单栏；若启动验证失败会自动回滚到旧版并保留失败原因。")
            .font(.system(size: 11))
            .foregroundStyle(.secondary)
            .fixedSize(horizontal: false, vertical: true)
    }

    @ViewBuilder
    private func checkResultSection(chk: UpdateCheckResponse) -> some View {
        let cur = chk.current_version ?? model.currentRepoVersion()
        if chk.status == "up_to_date" {
            BannerBox(tint: .green) {
                HStack(spacing: 8) {
                    Image(systemName: "checkmark.circle.fill")
                        .foregroundStyle(Theme.greenDot)
                        .font(.system(size: 15))
                    Text("已是最新版本")
                        .font(.system(size: 13, weight: .semibold))
                    Spacer()
                }
                Text(chk.message ?? "当前版本 v\(cur) 已与最新官方发行版一致。")
                    .font(.system(size: 12))
                    .foregroundStyle(.secondary)
                if let latest = chk.latest_version, !latest.isEmpty {
                    Text("当前版本：v\(cur)    最新发行版：v\(latest)")
                        .font(.system(size: 11.5))
                        .foregroundStyle(.tertiary)
                        .monospacedDigit()
                }
            }
            HStack {
                Spacer()
                Button("重新检查") { model.checkForUpdates(openWindow: false) }
                if let onClose {
                    Button("关闭") { onClose() }
                        .buttonStyle(.borderedProminent)
                }
            }
        } else if chk.status == "available", let info = chk.update {
            NativeCard {
                VStack(alignment: .leading, spacing: 10) {
                    HStack {
                        Text("发现新版本")
                            .font(.system(size: 13, weight: .semibold))
                        Spacer()
                        Text("v\(cur)  →  v\(info.version)")
                            .font(.system(size: 12.5, weight: .semibold, design: .monospaced))
                            .foregroundStyle(Color.accentColor)
                    }
                    Divider()
                    Text("更新说明")
                        .font(.system(size: 11.5, weight: .semibold))
                        .foregroundStyle(.secondary)
                    let notes = (info.release_notes ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                    if !notes.isEmpty {
                        ScrollView {
                            Text(notes)
                                .font(.system(size: 12))
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .textSelection(.enabled)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                        .frame(maxHeight: 150)
                        .padding(10)
                        .background(RoundedRectangle(cornerRadius: 7).fill(Color.primary.opacity(0.04)))
                    } else {
                        Text("本次发布未附带更新说明摘要，可点击下方链接前往 GitHub Releases 查看完整变更。")
                            .font(.system(size: 11.5))
                            .foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                            .padding(10)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .background(RoundedRectangle(cornerRadius: 7).fill(Color.primary.opacity(0.04)))
                    }
                    if let urlStr = info.release_notes_url, let url = URL(string: urlStr) {
                        Link("在 GitHub Releases 查看发布说明", destination: url)
                            .font(.system(size: 11.5))
                    }
                }
                .padding(14)
            }

            Text("确认后将自动执行下载、校验、备份当前版本与数据库、重启服务与健康验证；失败自动回滚，配置、数据与自定义插件不会丢失。")
                .font(.system(size: 11))
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)

            HStack(spacing: 8) {
                Button("重新检查") { model.checkForUpdates(openWindow: false) }
                    .disabled(model.updateChecking || model.updateApplying)
                Spacer()
                if let onClose {
                    Button("稍后") { onClose() }
                }
                Button("确认并更新到 v\(info.version)") {
                    model.confirmAndApplyUpdate()
                }
                .buttonStyle(.borderedProminent)
                .disabled(model.updateApplying || model.updateChecking)
            }
        } else if chk.status == "blocked" {
            let canPause = isOnlyActiveTaskBlocked(chk.blocks)
            blocksCard(
                title: canPause ? "当前正在采集，可暂停后更新" : "已拦截一键更新",
                subtitle: chk.latest_version.map { "当前 v\(cur) → 目标 v\($0)" } ?? "当前版本 v\(cur)",
                message: chk.message,
                blocks: chk.blocks ?? []
            )
            if canPause {
                Text("确认后将临时暂停新采集、等待当前在途任务结束（最多 30 秒）再继续更新；更新完成或失败回滚后都会自动恢复采集。")
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            HStack {
                if canPause {
                    Button("重新检查") { model.checkForUpdates(openWindow: false) }
                    Spacer()
                    if let onClose {
                        Button("取消") { onClose() }
                    }
                    Button("暂停采集并更新") {
                        model.confirmAndApplyUpdate(pauseToUpdate: true)
                    }
                    .buttonStyle(.borderedProminent)
                    .disabled(model.updateApplying || model.updateChecking)
                } else {
                    Spacer()
                    Button("重新检查") { model.checkForUpdates(openWindow: false) }
                        .buttonStyle(.borderedProminent)
                    if let onClose {
                        Button("关闭") { onClose() }
                    }
                }
            }
        } else {
            BannerBox(tint: .red) {
                Text(chk.status == "disabled_private" ? "当前为私有版仓库" : "检查更新失败")
                    .font(.system(size: 13, weight: .semibold))
                Text(chk.message ?? "无法获取更新信息，请检查网络后重试。")
                    .font(.system(size: 12))
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                if let code = chk.code, !code.isEmpty {
                    Text("错误码：\(code)")
                        .font(.system(size: 11, design: .monospaced))
                        .foregroundStyle(.tertiary)
                }
            }
            HStack {
                Spacer()
                Button("重试检查") { model.checkForUpdates(openWindow: false) }
                    .buttonStyle(.borderedProminent)
                if let onClose {
                    Button("关闭") { onClose() }
                }
            }
        }
    }

    @ViewBuilder
    private func terminalStateSection(state: UpdateStateFile) -> some View {
        if state.status == "updated" {
            BannerBox(tint: .green) {
                HStack(spacing: 8) {
                    Image(systemName: "checkmark.circle.fill")
                        .foregroundStyle(Theme.greenDot)
                        .font(.system(size: 15))
                    Text("更新完成：v\(state.new_version ?? model.currentRepoVersion())")
                        .font(.system(size: 13, weight: .semibold))
                    Spacer()
                }
                if let prev = state.previous_version, let nv = state.new_version {
                    Text("已成功从 v\(prev) 升级到 v\(nv)，后台服务与健康心跳已验证通过。")
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                }
                if let bins = state.rebuilt_binaries, !bins.isEmpty {
                    Text("已重编本地组件：\(bins.joined(separator: ", "))")
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                }
                if let bp = state.backup_path, !bp.isEmpty {
                    Text("旧版备份位置：\(bp)")
                        .font(.system(size: 11, design: .monospaced))
                        .foregroundStyle(.secondary)
                        .textSelection(.enabled)
                }
            }
            HStack {
                Button("再次检查更新") { model.retryUpdateCheck() }
                Spacer()
                Button("知道了") {
                    model.dismissPostUpdateNotice()
                    onClose?()
                }
                .buttonStyle(.borderedProminent)
            }
        } else if state.status == "blocked" {
            let canPause = isOnlyActiveTaskBlocked(state.blocks)
            blocksCard(
                title: canPause ? "当前正在采集，可暂停后更新" : "本次更新已被安全预检拦截",
                subtitle: state.target_version.map { "当前 v\(model.currentRepoVersion()) → 目标 v\($0)" } ?? "未修改任何文件",
                message: state.message,
                blocks: state.blocks ?? []
            )
            if canPause {
                Text("确认后将临时暂停新采集、等待当前在途任务结束（最多 30 秒）再继续更新；更新完成或失败回滚后都会自动恢复采集。")
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            HStack {
                Button("关闭提示") { model.dismissPostUpdateNotice() }
                Spacer()
                if canPause {
                    Button("重新检查") { model.retryUpdateCheck() }
                    Button("暂停采集并更新") {
                        model.confirmAndApplyUpdate(pauseToUpdate: true)
                    }
                    .buttonStyle(.borderedProminent)
                    .disabled(model.updateApplying || model.updateChecking)
                } else {
                    Button("重新检查") { model.retryUpdateCheck() }
                        .buttonStyle(.borderedProminent)
                }
            }
        } else {
            let isRb = state.rolled_back == true
            let isRbFailed = state.status == "rollback_failed"
            let title = isRbFailed
                ? "更新失败且自动回滚未完成"
                : (isRb ? "更新失败，已自动回滚至 v\(model.currentRepoVersion())" : "更新失败（未覆盖现有版本）")
            BannerBox(tint: isRb ? .orange : .red) {
                HStack(spacing: 8) {
                    Image(systemName: isRb ? "arrow.uturn.backward.circle.fill" : "exclamationmark.triangle.fill")
                        .foregroundStyle(isRb ? Theme.amberDot : Theme.redDot)
                        .font(.system(size: 15))
                    Text(title)
                        .font(.system(size: 13, weight: .semibold))
                    Spacer()
                }
                if let msg = state.message, !msg.isEmpty {
                    Text(msg)
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                        .textSelection(.enabled)
                }
                if let stage = state.stage_label, !stage.isEmpty {
                    Text("失败阶段：\(stage)")
                        .font(.system(size: 11))
                        .foregroundStyle(.tertiary)
                }
                if let code = state.code, !code.isEmpty {
                    Text("错误码：\(code)")
                        .font(.system(size: 11, design: .monospaced))
                        .foregroundStyle(.tertiary)
                }
                if let bp = state.backup_path, !bp.isEmpty {
                    Text("备份目录：\(bp)")
                        .font(.system(size: 11, design: .monospaced))
                        .foregroundStyle(.secondary)
                        .textSelection(.enabled)
                }
            }
            HStack {
                Button("关闭提示") {
                    model.dismissPostUpdateNotice()
                    onClose?()
                }
                Spacer()
                if !isRbFailed {
                    Button("重新检查并重试") { model.retryUpdateCheck() }
                        .buttonStyle(.borderedProminent)
                }
            }
        }
    }

    @ViewBuilder
    private func legacyNoticeSection(notice: PostUpdateNotice) -> some View {
        BannerBox(tint: .green) {
            HStack(spacing: 8) {
                Image(systemName: "checkmark.circle.fill")
                    .foregroundStyle(Theme.greenDot)
                    .font(.system(size: 15))
                Text("已更新至 v\(notice.new_version)")
                    .font(.system(size: 13, weight: .semibold))
                Spacer()
            }
            Text("旧版（v\(notice.previous_version)）已备份至：\(notice.backup_path)")
                .font(.system(size: 11.5))
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
                .textSelection(.enabled)
        }
        HStack {
            Button("检查更新") { model.retryUpdateCheck() }
            Spacer()
            Button("知道了") {
                model.dismissPostUpdateNotice()
                onClose?()
            }
            .buttonStyle(.borderedProminent)
        }
    }

    @ViewBuilder
    private func blocksCard(title: String, subtitle: String, message: String?, blocks: [UpdateBlock]) -> some View {
        BannerBox(tint: .orange) {
            HStack {
                Text(title).font(.system(size: 13, weight: .semibold))
                Spacer()
                Text(subtitle).font(.system(size: 11, design: .monospaced)).foregroundStyle(.secondary)
            }
            if let message, !message.isEmpty, blocks.isEmpty {
                Text(message)
                    .font(.system(size: 12))
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            ForEach(blocks.prefix(5)) { b in
                VStack(alignment: .leading, spacing: 3) {
                    Text("• \(b.message)")
                        .font(.system(size: 12))
                        .fixedSize(horizontal: false, vertical: true)
                    if let details = b.details, !details.isEmpty {
                        ForEach(details.prefix(5), id: \.self) { d in
                            Text("   - \(d)")
                                .font(.system(size: 11, design: .monospaced))
                                .foregroundStyle(.secondary)
                                .lineLimit(2)
                        }
                    }
                    if let hint = b.migration_hint, !hint.isEmpty {
                        Text(hint)
                            .font(.system(size: 11))
                            .foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
            }
        }
    }
}

final class UpdateWindowController: NSObject, NSWindowDelegate {
    private var window: NSWindow?
    private let model: Model

    init(model: Model) {
        self.model = model
    }

    func show() {
        if window == nil {
            let view = UpdateWindowView(model: model, onClose: { [weak self] in
                self?.window?.close()
            })
            let hosting = NSHostingController(rootView: view)
            let w = NSWindow(
                contentRect: NSRect(x: 0, y: 0, width: 472, height: 380),
                styleMask: [.titled, .closable, .miniaturizable],
                backing: .buffered,
                defer: false
            )
            w.title = "memlog 更新"
            w.isReleasedWhenClosed = false
            w.delegate = self
            w.contentViewController = hosting
            w.center()
            window = w
        }
        window?.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }
}

// ---- 菜单栏图标 + 弹出面板（关闭时自动清空独立搜索状态）----
final class MenuBar: NSObject, NSApplicationDelegate, NSPopoverDelegate {
    let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    let popover = NSPopover()
    let model = Model()
    var timer: Timer?
    private var hostingController: NSHostingController<Panel>?
    private var preferredSizeObserver: NSKeyValueObservation?
    private var updateWindowController: UpdateWindowController?

    func applicationDidFinishLaunching(_ notification: Notification) {
        popover.behavior = .transient
        popover.delegate = self
        let hosting = NSHostingController(rootView: Panel(model: model))
        hosting.sizingOptions = [.preferredContentSize, .intrinsicContentSize]
        hostingController = hosting
        popover.contentViewController = hosting
        preferredSizeObserver = hosting.observe(\.preferredContentSize, options: [.new]) { [weak self] _, change in
            guard let self, let size = change.newValue else { return }
            self.syncPopoverSize(size)
        }
        let uwc = UpdateWindowController(model: model)
        updateWindowController = uwc
        model.onOpenUpdateWindow = { [weak self] in
            self?.popover.performClose(nil)
            self?.updateWindowController?.show()
        }
        item.button?.target = self
        item.button?.action = #selector(toggle)
        model.onChange = { [weak self] in self?.updateIcon() }
        NSWorkspace.shared.notificationCenter.addObserver(
            self,
            selector: #selector(handleSystemSleep),
            name: NSWorkspace.willSleepNotification,
            object: nil
        )
        NSWorkspace.shared.notificationCenter.addObserver(
            self,
            selector: #selector(handleSystemWake),
            name: NSWorkspace.didWakeNotification,
            object: nil
        )
        model.refresh()
        if let st = model.updateState, st.status == "failed" || st.status == "rollback_failed" {
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) { [weak self] in
                self?.updateWindowController?.show()
            }
        }
        syncPopoverSize(hosting.preferredContentSize)
        timer = Timer.scheduledTimer(withTimeInterval: 10, repeats: true) { [weak self] _ in self?.model.refresh() }
    }

    @objc func handleSystemSleep() {
        model.noteSystemSleep()
    }

    @objc func handleSystemWake() {
        model.noteSystemWake()
        model.refresh()
    }

    private func syncPopoverSize(_ raw: NSSize) {
        let fallbackW: CGFloat = 448
        let w = raw.width > 10 ? raw.width : fallbackW
        let h = raw.height > 10 ? min(max(raw.height, 180), model.maxPanelHeight) : min(420, model.maxPanelHeight)
        let target = NSSize(width: w, height: h)
        if abs(popover.contentSize.width - target.width) > 0.5 || abs(popover.contentSize.height - target.height) > 0.5 {
            popover.contentSize = target
        }
    }

    func popoverDidClose(_ notification: Notification) {
        model.onPopoverClosed()
    }

    @objc func toggle() {
        guard let button = item.button else { return }
        if popover.isShown {
            popover.performClose(nil)
            return
        }
        if let screen = button.window?.screen ?? NSScreen.main {
            let cap = max(320, min(624, floor(screen.visibleFrame.height - 80)))
            if abs(model.maxPanelHeight - cap) > 1 {
                model.maxPanelHeight = cap
            }
        }
        model.refresh()
        if let hosting = hostingController {
            hosting.view.layoutSubtreeIfNeeded()
            let fit = hosting.preferredContentSize.width > 10 ? hosting.preferredContentSize : hosting.view.fittingSize
            syncPopoverSize(fit)
        }
        popover.show(relativeTo: button.bounds, of: button, preferredEdge: .minY)
        NSApp.activate(ignoringOtherApps: true)
        popover.contentViewController?.view.window?.makeKey()
    }

    func updateIcon() {
        guard let button = item.button else { return }
        let color: NSColor? = model.paused != nil
            ? .systemOrange
            : (model.coreDown || !model.bad.isEmpty)
                ? .systemRed
                : (model.isRecovering ? .systemOrange : nil)
        button.image = makeRefinedTrayIcon(color)
        if let paused = model.paused {
            if let until = parseDate(paused.until) {
                button.title = " \(max(1, Int(until.timeIntervalSinceNow / 60)))m"
            } else {
                button.title = " ∞"
            }
        } else {
            button.title = ""
        }
    }
}

// ---- 离屏渲染与自检（测试 / 验收用）----
func waitUntil(_ condition: () -> Bool, timeout: TimeInterval = 5.0) {
    let deadline = Date().addingTimeInterval(timeout)
    while condition() && Date() < deadline {
        RunLoop.main.run(until: Date().addingTimeInterval(0.05))
    }
}

func runSelftestStatus(wakeAgo: Double?, sleepStartAgo: Double? = nil, preDown: Bool = false, clockJump: Double? = nil) {
    let model = Model()
    let now = Date()
    if preDown {
        model.preSleepCoreDown = true
    }
    if let wakeAgo {
        let wakeDate = now.addingTimeInterval(-wakeAgo)
        if let sleepStartAgo {
            model.noteSystemSleep(at: now.addingTimeInterval(-sleepStartAgo))
            model.noteSystemWake(at: wakeDate)
        } else if let clockJump {
            // 模拟先经由时钟跳跃检测到休眠、再由 didWakeNotification 触发 noteSystemWake
            let wakeTs = wakeDate.timeIntervalSince1970
            let monoNow = ProcessInfo.processInfo.systemUptime
            model.checkClockSleepGap(wallNow: wakeTs - clockJump, monoNow: monoNow)
            model.noteSystemWake(at: wakeDate, wallNow: wakeTs, monoNow: monoNow)
        } else {
            model.noteSystemWake(at: wakeDate)
        }
    }
    model.refresh()
    let payload: [String: Any] = [
        "core_down": model.coreDown,
        "waking_first_screen": model.wakingFirstScreen,
        "is_recovering": model.isRecovering,
        "is_waiting_network": model.isWaitingNetwork,
        "status_pill": model.statusPillText,
        "paused": model.paused != nil,
        "bad": model.bad.map(\.name),
        "local_sleeps": model.localSleeps.count,
        "sources": model.sortedSources.map { s in
            [
                "name": s.name,
                "ok": s.ok,
                "state": s.state ?? "",
                "error": s.error ?? "",
            ]
        },
    ]
    if let data = try? JSONSerialization.data(withJSONObject: payload),
       let text = String(data: data, encoding: .utf8) {
        print(text)
    }
}

func runSelftestSearch(query: String, source: String?) {
    let model = Model()
    model.refresh()
    model.route = .search
    if let source, !source.isEmpty {
        model.recordSourceFilter = source
    }
    model.updateRecordQuery(query, immediate: true)
    waitUntil({ model.recordSearching }, timeout: 8.0)
    let payload: [String: Any] = [
        "query": model.recordQuery,
        "source_filter": model.recordSourceFilter,
        "error": model.recordSearchError as Any,
        "hits": model.filteredRecordHits.map { h in
            [
                "source": h.source,
                "id": h.id,
                "ts": h.ts ?? "",
                "conv_id": h.conv_id ?? "",
                "conv_name": h.conv_name ?? "",
                "actor_name": h.displayActor,
                "text": h.text,
            ]
        },
    ]
    if let data = try? JSONSerialization.data(withJSONObject: payload),
       let text = String(data: data, encoding: .utf8) {
        print(text)
    }
}

func runSelftestContext(source: String, eventID: String) {
    let model = Model()
    model.refresh()
    let hit = SearchHit(source: source, id: eventID, ts: nil, conv_id: nil, conv_name: nil,
                        actor_name: nil, is_me: nil, text: "", match: nil, similarity: nil)
    model.openRecordContext(hit)
    waitUntil({ model.contextLoading }, timeout: 8.0)
    let payload: [String: Any] = [
        "found": !model.contextMissingAnchor && !model.contextEvents.isEmpty,
        "missing_anchor": model.contextMissingAnchor,
        "error": model.contextError as Any,
        "events": model.contextEvents.map { ev in
            [
                "source": ev.source,
                "id": ev.id,
                "ts": ev.ts,
                "conv_id": ev.conv_id ?? "",
                "actor_name": ev.displayActor,
                "text": ev.text,
                "images": ev.localImages,
                "thread_id": ev.thread_id ?? "",
            ]
        },
    ]
    if let data = try? JSONSerialization.data(withJSONObject: payload),
       let text = String(data: data, encoding: .utf8) {
        print(text)
    }
}

func runSelftestLayout(query: String, maxHeight: CGFloat = 624, scrollToBottom: Bool = false) {
    let model = Model()
    model.maxPanelHeight = maxHeight
    model.refresh()

    // 模拟真实 NSPopover：初始 320x320，由 NSHostingController([.preferredContentSize, .intrinsicContentSize]) 自动传播尺寸
    let hosting = NSHostingController(rootView: Panel(model: model, panelWidth: 448))
    hosting.sizingOptions = [.preferredContentSize, .intrinsicContentSize]
    let window = NSWindow(contentRect: NSRect(x: -5000, y: -5000, width: 320, height: 320),
                          styleMask: [.borderless], backing: .buffered, defer: false)
    window.contentViewController = hosting
    let obs = hosting.observe(\.preferredContentSize, options: [.new]) { _, ch in
        guard let sz = ch.newValue, sz.width > 10, sz.height > 10 else { return }
        window.setContentSize(NSSize(width: sz.width, height: min(max(sz.height, 180), maxHeight)))
    }
    defer { obs.invalidate() }

    func settle() {
        RunLoop.main.run(until: Date().addingTimeInterval(0.30))
        hosting.view.layoutSubtreeIfNeeded()
        if hosting.preferredContentSize.width > 10, hosting.preferredContentSize.height > 10 {
            let target = NSSize(width: hosting.preferredContentSize.width,
                                height: min(max(hosting.preferredContentSize.height, 180), maxHeight))
            if abs(window.contentRect(forFrameRect: window.frame).width - target.width) > 0.5 ||
               abs(window.contentRect(forFrameRect: window.frame).height - target.height) > 0.5 {
                window.setContentSize(target)
            }
        }
        RunLoop.main.run(until: Date().addingTimeInterval(0.15))
        hosting.view.layoutSubtreeIfNeeded()
    }

    func inspect() -> (textFieldVisible: Bool, clipH: Double, docH: Double, sv: NSScrollView?, minX: Double, maxX: Double, switchCount: Int, switchesInBounds: Bool) {
        let host = hosting.view
        var scrollViews: [NSScrollView] = []
        var tfVisible = false
        var minX = Double.greatestFiniteMagnitude
        var maxX = -Double.greatestFiniteMagnitude
        var switchCount = 0
        var switchesInBounds = true
        func walk(_ v: NSView) {
            if let sv = v as? NSScrollView { scrollViews.append(sv) }
            if v !== host {
                let f = v.convert(v.bounds, to: host)
                if f.width > 0 && f.height > 0 {
                    // 忽略水平滚动容器内部超宽的文档视图
                    let isHorizDoc = (v.superview is NSClipView) && ((v.superview?.superview as? NSScrollView)?.hasHorizontalScroller ?? false)
                    if !isHorizDoc {
                        minX = min(minX, Double(f.minX))
                        maxX = max(maxX, Double(f.maxX))
                    }
                }
                let cls = String(describing: type(of: v))
                if cls.contains("AppKitTextField") {
                    if f.minX >= 0 && f.maxX <= host.bounds.maxX && f.minY >= 0 && f.maxY <= host.bounds.maxY {
                        tfVisible = true
                    }
                }
                if v is NSSwitch {
                    switchCount += 1
                    if f.minX < 0 || f.maxX > host.bounds.maxX + 0.5 || f.minY < 0 || f.maxY > host.bounds.maxY + 0.5 {
                        switchesInBounds = false
                    }
                }
            }
            for sub in v.subviews { walk(sub) }
        }
        walk(host)
        let verticalSV = scrollViews.max(by: { ($0.documentView?.frame.height ?? 0) < ($1.documentView?.frame.height ?? 0) })
        return (tfVisible, Double(verticalSV?.contentView.bounds.height ?? 0), Double(verticalSV?.documentView?.frame.height ?? 0), verticalSV,
                minX == Double.greatestFiniteMagnitude ? 0 : minX, maxX == -Double.greatestFiniteMagnitude ? 0 : maxX, switchCount, switchesInBounds)
    }

    // 1) 首页首次打开（从 320x320 自动撑开到 448pt，左右不裁切、全部开关在边界内）
    settle()
    let home = inspect()
    let homeW = Double(hosting.view.frame.width)
    let homeH = Double(hosting.view.frame.height)
    let homePrefW = Double(hosting.preferredContentSize.width)
    let homePrefH = Double(hosting.preferredContentSize.height)

    // 2) 进入搜索并查询长列表
    model.openSearch()
    model.updateRecordQuery(query, immediate: true)
    waitUntil({ model.recordSearching }, timeout: 8.0)
    settle()
    let initial = inspect()
    var scrolledTo: Double = 0
    if let sv = initial.sv, initial.docH > initial.clipH + 1 {
        let targetY = scrollToBottom ? max(0, initial.docH - initial.clipH) : min(180, max(0, initial.docH - initial.clipH))
        sv.documentView?.scroll(NSPoint(x: 0, y: targetY))
        RunLoop.main.run(until: Date().addingTimeInterval(0.08))
        scrolledTo = Double(sv.contentView.bounds.origin.y)
    }

    // 3) 进出详情页往返验证
    var detailHeight: Double = 0
    var backTextFieldVisible = false
    var backScrollable = false
    if let first = model.filteredRecordHits.first {
        model.openRecordContext(first)
        waitUntil({ model.contextLoading }, timeout: 8.0)
        settle()
        detailHeight = Double(hosting.view.frame.height)
        model.backToSearchResults()
        settle()
        let afterBack = inspect()
        backTextFieldVisible = afterBack.textFieldVisible
        backScrollable = afterBack.docH > afterBack.clipH + 1
    }

    let payload: [String: Any] = [
        "home_width": homeW,
        "home_height": homeH,
        "home_preferred_width": homePrefW,
        "home_preferred_height": homePrefH,
        "home_min_x": home.minX,
        "home_max_x": home.maxX,
        "home_switch_count": home.switchCount,
        "home_switches_in_bounds": home.switchesInBounds,
        "hits_count": model.recordHits.count,
        "host_width": Double(hosting.view.frame.width),
        "host_height": Double(hosting.view.frame.height),
        "fitting_height": Double(hosting.view.fittingSize.height),
        "textfield_visible": initial.textFieldVisible,
        "clip_height": initial.clipH,
        "doc_height": initial.docH,
        "scrollable": initial.docH > initial.clipH + 1,
        "scrolled_to": scrolledTo,
        "detail_height": detailHeight,
        "back_textfield_visible": backTextFieldVisible,
        "back_scrollable": backScrollable,
    ]
    if let data = try? JSONSerialization.data(withJSONObject: payload),
       let text = String(data: data, encoding: .utf8) {
        print(text)
    }
}

func runSelftestUpdate() {
    let model = Model()
    model.refresh()
    let payload: [String: Any] = [
        "current_version": model.currentRepoVersion(),
        "update_applying": model.updateApplying,
        "has_banner": model.hasUnreadUpdateBanner,
        "post_notice_version": model.postUpdateNotice?.new_version as Any,
        "state_status": model.updateState?.status as Any,
        "state_code": model.updateState?.code as Any,
        "state_stage": model.updateState?.stage as Any,
        "state_message": model.updateState?.message as Any,
        "state_rolled_back": model.updateState?.rolled_back as Any,
    ]
    if let data = try? JSONSerialization.data(withJSONObject: payload),
       let text = String(data: data, encoding: .utf8) {
        print(text)
    }
}

func renderUpdateWindow(_ stateSpec: String, to path: String, dark: Bool = false) {
    let model = Model()
    model.refresh()
    switch stateSpec {
    case "checking":
        model.updateState = nil
        model.postUpdateNotice = nil
        model.updateChecking = true
        model.updateCheck = nil
    case "available":
        model.updateState = nil
        model.postUpdateNotice = nil
        model.updateChecking = false
        model.updateCheck = UpdateCheckResponse(
            status: "available", code: nil,
            current_version: "0.2.0", latest_version: "0.2.1", message: nil,
            update: UpdateInfo(
                version: "0.2.1",
                release_notes_url: "https://github.com/HenryChen-CT/memlog/releases/tag/v0.2.1",
                release_notes: "- 独立原生更新面板：点击检查立即弹出，不受菜单栏焦点影响\n- 实时展示检查、下载、校验、备份、安装、重启与验证阶段\n- 跨进程状态传递：失败、被拦与自动回滚后明确展示原因并支持重试"
            ),
            blocks: []
        )
    case "available-fallback":
        model.updateState = nil
        model.postUpdateNotice = nil
        model.updateChecking = false
        model.updateCheck = UpdateCheckResponse(
            status: "available", code: nil,
            current_version: "0.2.0", latest_version: "0.2.1", message: nil,
            update: UpdateInfo(
                version: "0.2.1",
                release_notes_url: "https://github.com/HenryChen-CT/memlog/releases/tag/v0.2.1",
                release_notes: ""
            ),
            blocks: []
        )
    case "up-to-date":
        model.updateState = nil
        model.postUpdateNotice = nil
        model.updateChecking = false
        model.updateCheck = UpdateCheckResponse(
            status: "up_to_date", code: nil,
            current_version: "0.2.1", latest_version: "0.2.1",
            message: "已是最新版本（v0.2.1）。", update: nil, blocks: nil
        )
    case "progress":
        model.postUpdateNotice = nil
        model.updateChecking = false
        model.updateApplying = true
        model.updateState = UpdateStateFile(
            run_id: "demo01", status: "running",
            stage: "verifying", stage_label: "正在校验 v0.2.2 安装包并复检环境…",
            completed_stages: ["checking", "downloading"],
            current_version: "0.2.1", target_version: "0.2.2",
            previous_version: "0.2.1", new_version: nil,
            code: nil, message: nil, blocks: nil, rolled_back: nil,
            backup_path: nil, rebuilt_binaries: nil, pid: ProcessInfo.processInfo.processIdentifier,
            started_at: nil, updated_at: nil, finished_at: nil
        )
    case "rolled-back":
        model.postUpdateNotice = nil
        model.updateChecking = false
        model.updateApplying = false
        model.updateState = UpdateStateFile(
            run_id: "demo02", status: "failed",
            stage: "verifying_health", stage_label: "正在验证 v0.2.2 启动与健康心跳…",
            completed_stages: ["checking", "downloading", "verifying", "backing_up", "installing", "restarting"],
            current_version: "0.2.1", target_version: "0.2.2",
            previous_version: "0.2.1", new_version: nil,
            code: "health_check_failed",
            message: "新核心进程 com.memlog.daemon 在 15 秒内未产生匹配新 PID 的健康心跳（已拒绝旧心跳）。",
            blocks: nil, rolled_back: true,
            backup_path: "/tmp/demo-home/backups/memlog-0.2.1-20261222-143000",
            rebuilt_binaries: nil, pid: nil, started_at: nil, updated_at: nil, finished_at: nil
        )
    case "blocked":
        model.postUpdateNotice = nil
        model.updateChecking = false
        model.updateApplying = false
        model.updateState = UpdateStateFile(
            run_id: "demo03", status: "blocked",
            stage: "verifying", stage_label: "正在校验 v0.2.2 安装包并复检环境…",
            completed_stages: ["checking", "downloading"],
            current_version: "0.2.1", target_version: "0.2.2",
            previous_version: "0.2.1", new_version: nil,
            code: "active_poll_tasks",
            message: "后台正在执行采集任务（slack），请稍后再继续。",
            blocks: [UpdateBlock(code: "active_poll_tasks", message: "后台正在执行采集任务（slack），请稍后再继续。", details: ["slack"], migration_hint: nil)],
            rolled_back: false, backup_path: nil, rebuilt_binaries: nil,
            pid: nil, started_at: nil, updated_at: nil, finished_at: nil
        )
    case "updated":
        model.postUpdateNotice = nil
        model.updateChecking = false
        model.updateApplying = false
        model.updateState = UpdateStateFile(
            run_id: "demo04", status: "updated",
            stage: "verifying_health", stage_label: "正在验证 v0.2.1 启动与健康心跳…",
            completed_stages: ["checking", "downloading", "verifying", "backing_up", "installing", "restarting", "verifying_health"],
            current_version: "0.2.0", target_version: "0.2.1",
            previous_version: "0.2.0", new_version: "0.2.1",
            code: nil, message: "已成功从 v0.2.0 更新至 v0.2.1。",
            blocks: nil, rolled_back: nil,
            backup_path: "/tmp/demo-home/backups/memlog-0.2.0-20261222-143000",
            rebuilt_binaries: ["memlog-menubar"], pid: nil, started_at: nil, updated_at: nil, finished_at: nil
        )
    default:
        break
    }

    let appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
    let root = UpdateWindowView(model: model, onClose: {})
        .environment(\.colorScheme, dark ? .dark : .light)
    let host = NSHostingView(rootView: root)
    host.appearance = appearance
    let fit = host.fittingSize
    let h = min(max(fit.height, 280), 540)
    host.frame = NSRect(x: 0, y: 0, width: 472, height: h)
    let window = NSWindow(contentRect: host.frame, styleMask: [.borderless], backing: .buffered, defer: false)
    window.appearance = appearance
    window.backgroundColor = .windowBackgroundColor
    window.contentView = host
    RunLoop.main.run(until: Date().addingTimeInterval(0.35))
    host.layoutSubtreeIfNeeded()
    let finalH = min(max(host.fittingSize.height, 280), 540)
    if abs(finalH - host.frame.height) > 2 {
        host.frame = NSRect(x: 0, y: 0, width: 472, height: finalH)
        window.setContentSize(NSSize(width: 472, height: finalH))
        RunLoop.main.run(until: Date().addingTimeInterval(0.2))
        host.layoutSubtreeIfNeeded()
    }
    guard let rep = host.bitmapImageRepForCachingDisplay(in: host.bounds) else { exit(1) }
    host.cacheDisplay(in: host.bounds, to: rep)
    guard let png = rep.representation(using: .png, properties: [:]) else { exit(1) }
    try? png.write(to: URL(fileURLWithPath: path))
}

func renderView(_ spec: String, to path: String, query: String? = nil, sourceFilter: String? = nil,
                dark: Bool = false, showDenied: Bool = false, narrow: Bool = false, menu: HeaderMenu? = nil,
                zoomImage: Bool = false, maxHeight: CGFloat = 624, scrollBottom: Bool = false) {
    let model = Model()
    model.maxPanelHeight = maxHeight
    model.refresh()
    model.openMenu = menu
    if spec.hasPrefix("scope:") {
        model.route = .scope(String(spec.dropFirst("scope:".count)))
        if let query { model.scopeQuery = query }
    } else if spec == "search" {
        model.route = .search
        if let query, !query.isEmpty {
            model.updateRecordQuery(query, immediate: true)
            waitUntil({ model.recordSearching }, timeout: 8.0)
            if let sourceFilter, !sourceFilter.isEmpty {
                model.setRecordSourceFilter(sourceFilter, immediate: true)
                waitUntil({ model.recordSearching }, timeout: 8.0)
            }
        }
    } else if spec == "context" {
        model.route = .search
        if let query, !query.isEmpty {
            model.updateRecordQuery(query, immediate: true)
            waitUntil({ model.recordSearching }, timeout: 8.0)
            if let sourceFilter, !sourceFilter.isEmpty {
                model.setRecordSourceFilter(sourceFilter, immediate: true)
                waitUntil({ model.recordSearching }, timeout: 8.0)
            }
            if let first = model.filteredRecordHits.first {
                model.openRecordContext(first)
                waitUntil({ model.contextLoading }, timeout: 8.0)
                if zoomImage, let img = model.contextEvents.flatMap(\.localImages).first {
                    model.zoomedImagePath = img
                }
            }
        }
    } else {
        model.route = .home
    }
    if showDenied { model.showDenied = true }

    let width: CGFloat = narrow ? 356 : 448
    let appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
    let root = Panel(model: model, panelWidth: width)
        .background(Color(NSColor.windowBackgroundColor))
        .environment(\.colorScheme, dark ? .dark : .light)
    let host = NSHostingView(rootView: root)
    host.appearance = appearance
    let fitting = host.fittingSize
    let h = min(max(fitting.height, 180), maxHeight)
    host.frame = NSRect(x: 0, y: 0, width: width, height: h)
    let window = NSWindow(contentRect: host.frame, styleMask: [.borderless], backing: .buffered, defer: false)
    window.appearance = appearance
    window.backgroundColor = .windowBackgroundColor
    window.contentView = host
    RunLoop.main.run(until: Date().addingTimeInterval(0.6))
    host.layoutSubtreeIfNeeded()
    let finalH = min(max(host.fittingSize.height, 180), maxHeight)
    if abs(finalH - host.frame.height) > 2 {
        host.frame = NSRect(x: 0, y: 0, width: width, height: finalH)
        window.setContentSize(NSSize(width: width, height: finalH))
        RunLoop.main.run(until: Date().addingTimeInterval(0.25))
        host.layoutSubtreeIfNeeded()
    }
    if scrollBottom {
        var scrollViews: [NSScrollView] = []
        func collectSV(_ v: NSView) {
            if let sv = v as? NSScrollView { scrollViews.append(sv) }
            for sub in v.subviews { collectSV(sub) }
        }
        collectSV(host)
        if let sv = scrollViews.max(by: { ($0.documentView?.frame.height ?? 0) < ($1.documentView?.frame.height ?? 0) }),
           let doc = sv.documentView {
            let maxY = max(0, doc.frame.height - sv.contentView.bounds.height)
            doc.scroll(NSPoint(x: 0, y: maxY))
            RunLoop.main.run(until: Date().addingTimeInterval(0.15))
            host.layoutSubtreeIfNeeded()
        }
    }
    guard let rep = host.bitmapImageRepForCachingDisplay(in: host.bounds) else { exit(1) }
    host.cacheDisplay(in: host.bounds, to: rep)
    guard let png = rep.representation(using: .png, properties: [:]) else { exit(1) }
    try? png.write(to: URL(fileURLWithPath: path))
}

let app = NSApplication.shared
let cliArgs = CommandLine.arguments
if let i = cliArgs.firstIndex(of: "--selftest-retry"), i + 1 < cliArgs.count {
    let tail = Array(cliArgs[(i + 2)...])
    if tail.contains("mock-nudge") {
        var nudgedPID: Int32? = nil
        let ok = requestSourceRetry(cliArgs[i + 1], nudge: { nudgedPID = $0 })
        let payload: [String: Any] = [
            "ok": ok,
            "nudged": nudgedPID != nil,
            "pid": nudgedPID.map { Int($0) } ?? NSNull(),
        ]
        if let data = try? JSONSerialization.data(withJSONObject: payload),
           let text = String(data: data, encoding: .utf8) {
            print(text)
        }
        exit(ok ? 0 : 1)
    }
    exit(requestSourceRetry(cliArgs[i + 1]) ? 0 : 1)
}
func runSelftestQuiet() {
    let model = Model()
    model.refresh()
    let initEnabled = model.quietHoursEnabled
    let initStart = model.quietHoursStart
    let initEnd = model.quietHoursEnd

    var overnightOK = false
    var overnightDone = false
    model.saveQuietHoursRange(start: "23:30", end: "7:15") { ok, _ in
        overnightOK = ok
        overnightDone = true
    }
    waitUntil({ !overnightDone }, timeout: 8.0)

    let afterOvernightStart = model.quietHoursStart
    let afterOvernightEnd = model.quietHoursEnd

    var sameRejected = false
    var sameError = ""
    var sameDone = false
    model.saveQuietHoursRange(start: "22:00", end: "22:00") { ok, err in
        sameRejected = !ok
        sameError = err ?? ""
        sameDone = true
    }
    waitUntil({ !sameDone }, timeout: 4.0)

    var toggleDone = false
    model.run(["setting", "quiet_hours_enabled", "on"]) { _, _ in
        toggleDone = true
    }
    waitUntil({ !toggleDone }, timeout: 8.0)

    let payload: [String: Any] = [
        "init_enabled": initEnabled,
        "init_start": initStart,
        "init_end": initEnd,
        "overnight_ok": overnightOK,
        "after_start": afterOvernightStart,
        "after_end": afterOvernightEnd,
        "same_rejected": sameRejected,
        "same_error": sameError,
        "final_enabled": model.quietHoursEnabled,
        "final_start": model.quietHoursStart,
        "final_end": model.quietHoursEnd,
    ]
    if let data = try? JSONSerialization.data(withJSONObject: payload),
       let text = String(data: data, encoding: .utf8) {
        print(text)
    }
}

if let i = cliArgs.firstIndex(of: "--selftest-quiet") {
    _ = i
    app.setActivationPolicy(.prohibited)
    runSelftestQuiet()
    exit(0)
}
if let i = cliArgs.firstIndex(of: "--selftest-status") {
    app.setActivationPolicy(.prohibited)
    let tail = Array(cliArgs[(i + 1)...])
    let wakeAgo = tail.first(where: { $0.hasPrefix("wake_ago:") })
        .flatMap { Double($0.dropFirst("wake_ago:".count)) }
    let sleepStartAgo = tail.first(where: { $0.hasPrefix("sleep_start_ago:") })
        .flatMap { Double($0.dropFirst("sleep_start_ago:".count)) }
    let clockJump = tail.first(where: { $0.hasPrefix("clock_jump:") })
        .flatMap { Double($0.dropFirst("clock_jump:".count)) }
    let preDown = tail.contains("pre_down")
    runSelftestStatus(wakeAgo: wakeAgo, sleepStartAgo: sleepStartAgo, preDown: preDown, clockJump: clockJump)
    exit(0)
}
if let i = cliArgs.firstIndex(of: "--selftest-search"), i + 1 < cliArgs.count {
    app.setActivationPolicy(.prohibited)
    let tail = Array(cliArgs[(i + 2)...])
    let sf = tail.first(where: { $0.hasPrefix("source:") }).map { String($0.dropFirst("source:".count)) }
    runSelftestSearch(query: cliArgs[i + 1], source: sf)
    exit(0)
}
if let i = cliArgs.firstIndex(of: "--selftest-context"), i + 2 < cliArgs.count {
    app.setActivationPolicy(.prohibited)
    runSelftestContext(source: cliArgs[i + 1], eventID: cliArgs[i + 2])
    exit(0)
}
if let i = cliArgs.firstIndex(of: "--selftest-layout"), i + 1 < cliArgs.count {
    app.setActivationPolicy(.prohibited)
    let tail = Array(cliArgs[(i + 2)...])
    let maxH = tail.compactMap(Double.init).first ?? 624.0
    let scrollBottom = tail.contains("bottom")
    runSelftestLayout(query: cliArgs[i + 1], maxHeight: CGFloat(maxH), scrollToBottom: scrollBottom)
    exit(0)
}
if cliArgs.contains("--selftest-update") {
    app.setActivationPolicy(.prohibited)
    runSelftestUpdate()
    exit(0)
}
if let i = cliArgs.firstIndex(of: "--render"), i + 2 < cliArgs.count {
    let spec = cliArgs[i + 1]
    if spec.hasPrefix("update:") {
        app.setActivationPolicy(.prohibited)
        let dark = cliArgs[(i + 3)...].contains("dark")
        renderUpdateWindow(String(spec.dropFirst("update:".count)), to: cliArgs[i + 2], dark: dark)
        exit(0)
    }
    app.setActivationPolicy(.prohibited)
    let tail = Array(cliArgs[(i + 3)...])
    let q = tail.first(where: { $0.hasPrefix("search:") }).map { String($0.dropFirst("search:".count)) }
    let sf = tail.first(where: { $0.hasPrefix("source:") }).map { String($0.dropFirst("source:".count)) }
    let maxH = tail.first(where: { $0.hasPrefix("maxh:") }).flatMap { Double($0.dropFirst("maxh:".count)) } ?? 624.0
    let dark = tail.contains("dark")
    let showDenied = tail.contains("denied")
    let narrow = tail.contains("narrow")
    let zoomImage = tail.contains("zoom")
    let scrollBottom = tail.contains("bottom")
    let menu: HeaderMenu? = tail.contains("gear") ? .gear : (tail.contains("pause") ? .pause : nil)
    renderView(cliArgs[i + 1], to: cliArgs[i + 2], query: q, sourceFilter: sf,
               dark: dark, showDenied: showDenied, narrow: narrow, menu: menu, zoomImage: zoomImage,
               maxHeight: CGFloat(maxH), scrollBottom: scrollBottom)
    exit(0)
}
let delegate = MenuBar()
app.delegate = delegate
app.setActivationPolicy(.accessory)   // 不出现在 Dock
app.run()
