// memlog 菜单栏（方案 A 原生 macOS 主面板 + 方案 B 快搜与行内范围选择）。
// 只读 state/status.json、state/whitelist.json、state/alerts.jsonl 和 settings.json；
// 配置与白名单改动经 memlog CLI 执行，暂停 / 恢复写删 state/pause.json，异常重试经 state/refresh/<source>.request 交给核心调度。
// 调试渲染：memlog-menubar --render <home|scope:<source>> <out.png> [search:<query>] 把原生界面画成图片后退出。
import AppKit
import Foundation
import SwiftUI

let env = ProcessInfo.processInfo.environment
let home = env["MEMLOG_HOME"] ?? NSHomeDirectory() + "/Library/Application Support/memlog"
let stateDir = home + "/state"
// 本程序在 {repo}/bin/ 下，命令行在 {repo}/.venv/bin/memlog（隔离测试可用 MEMLOG_CLI 覆盖）
let memlogCLI = env["MEMLOG_CLI"] ?? URL(fileURLWithPath: CommandLine.arguments[0]).resolvingSymlinksInPath()
    .deletingLastPathComponent().deletingLastPathComponent().appendingPathComponent(".venv/bin/memlog").path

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
let stateLabels = ["all": "全部", "related": "与我相关", "off": "不记录", "deny": "完全不记录"]
let statusStaleAfter: TimeInterval = 300   // status.json 超过 5 分钟没更新：核心进程大概没在跑

// ---- 数据模型 ----
struct Source: Decodable, Identifiable {
    let name: String
    let ok: Bool
    let last: String?
    let today: Int
    let error: String?
    let enabled: Bool?        // 停用的源为 false；旧版核心没有这个字段
    var isEnabled: Bool { enabled ?? true }
    var id: String { name }
    var label: String { sourceLabels[name] ?? name }
    var isChat: Bool { chatSourceIDs.contains(name) }
}

/// settings.json：由 memlog source / setting / whitelist-default / whitelist-mentions 写入，这里只读
struct Settings: Decodable {
    let disabled_sources: [String]?
    let notifications: Bool?
    let default_all_sources: [String]?
    let default_dm_sources: [String]?
    let mention_anywhere_sources: [String]?
}

struct Paused: Decodable {
    let since: String
    let until: String?
}

struct Status: Decodable {
    let updated: String
    let paused: Paused?
    let sources: [Source]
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

func readJSON<T: Decodable>(_ path: String, as type: T.Type) -> T? {
    guard let data = FileManager.default.contents(atPath: path) else { return nil }
    return try? JSONDecoder().decode(type, from: data)
}

/// 跑一次 memlog 命令。结果回到主线程：(退出码, 合并后的标准输出与标准错误)
func runCLI(_ args: [String], completion: @escaping (Int32, String) -> Void) {
    let p = Process()
    p.executableURL = URL(fileURLWithPath: memlogCLI)
    p.arguments = args
    let out = Pipe()
    p.standardOutput = out
    p.standardError = out
    p.standardInput = FileHandle.nullDevice
    DispatchQueue.global(qos: .userInitiated).async {
        do { try p.run() } catch {
            DispatchQueue.main.async { completion(-1, "找不到 memlog 命令：\(memlogCLI)") }
            return
        }
        let data = out.fileHandleForReading.readDataToEndOfFile()
        p.waitUntilExit()
        let text = String(data: data, encoding: .utf8) ?? ""
        DispatchQueue.main.async { completion(p.terminationStatus, text) }
    }
}

/// 原子写入文件（与 Python os.replace 一致：目标不存在时直接创建，存在时原子替换）
func atomicWrite(_ data: Data, to dst: String) -> Bool {
    let tmp = dst + ".tmp.\(ProcessInfo.processInfo.processIdentifier)"
    let fm = FileManager.default
    guard fm.createFile(atPath: tmp, contents: data) else { return false }
    if rename(tmp, dst) != 0 {
        try? fm.removeItem(atPath: tmp)
        return false
    }
    return true
}

/// 往 state/refresh/<source>.request 写请求单，并尝试通过 SIGUSR1 叫醒核心进程（与 memlog/refresh.py 协议一致）
func requestSourceRetry(_ source: String) -> Bool {
    let dir = stateDir + "/refresh"
    let fm = FileManager.default
    do {
        try fm.createDirectory(atPath: dir, withIntermediateDirectories: true)
    } catch {
        return false
    }
    let rid = UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased()
    guard let data = rid.data(using: .utf8),
          atomicWrite(data, to: dir + "/\(source).request") else {
        return false
    }
    struct Heartbeat: Decodable { let at: Double?; let pid: Int32?; let wake: Bool? }
    if let hb = readJSON(dir + "/core.heartbeat", as: Heartbeat.self),
       hb.wake == true, let at = hb.at, let pid = hb.pid,
       Date().timeIntervalSince1970 - at <= 5.0, pid > 0 {
        kill(pid, SIGUSR1)
    }
    return true
}

enum Route: Equatable {
    case home
    case scope(String)
}

final class Model: ObservableObject {
    @Published var status: Status?
    @Published var settings: Settings?
    @Published var lists: [String: [Conversation]] = [:]
    @Published var alerts: [Alert] = []
    @Published var paused: Paused?
    @Published var route: Route = .home
    @Published var searchQuery: String = ""
    @Published var showOff: Bool = false
    @Published var alertsExpanded: Bool = false
    @Published var showDenied: Bool = false
    @Published var firstSetupSource: String = ""
    @Published var retrying: Set<String> = []
    @Published var lastError: String?
    @Published var toast: String?
    var onChange: (() -> Void)?

    var coreDown: Bool {
        status == nil || Date().timeIntervalSince(parseDate(status?.updated) ?? .distantPast) > statusStaleAfter
    }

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

    /// 只统计已启用来源里的新发现会话
    var newConversations: [(source: String, conv: Conversation)] {
        var out: [(String, Conversation)] = []
        for s in sortedSources where isSourceEnabled(s.name) {
            for c in (lists[s.name] ?? []) where c.isNew {
                out.append((s.name, c))
            }
        }
        return out
    }

    /// 已启用、已发现非拉黑会话、但尚未选择任何记录范围的聊天源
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

    /// 首次接入提示：存在待选择记录范围的已启用聊天源
    var needsFirstSetup: Bool { !unconfiguredChatSources.isEmpty }

    var headline: String {
        if let paused {
            return "暂停中（至 \(paused.until == nil ? "手动恢复" : hhmm(parseDate(paused.until)))）"
        }
        if coreDown { return "核心未运行" }
        if !bad.isEmpty { return "\(bad.count) 个源异常" }
        if needsFirstSetup { return "待选择记录范围" }
        return "运行正常"
    }

    var headlineColor: Color {
        if paused != nil { return .orange }
        if coreDown || !bad.isEmpty { return .red }
        if needsFirstSetup { return .accentColor }
        return .green
    }

    func mentionAnywhereEnabled(_ source: String) -> Bool {
        // 与 memlog/settings.py DEFAULTS["mention_anywhere_sources"] = ["slack"] 一致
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
        let visible = (lists[source] ?? []).filter { $0.currentState != "deny" }
        if visible.isEmpty { return (lists[source] ?? []).isEmpty ? "等待发现" : "已全部拉黑" }
        let active = visible.filter { $0.currentState == "all" || $0.currentState == "related" }.count
        if defaultAllEnabled(source) && active == visible.count { return "默认全采" }
        if active == 0 { return "未选会话" }
        return "\(active)/\(visible.count) 会话"
    }

    func refresh() {
        status = readJSON(stateDir + "/status.json", as: Status.self)
        settings = readJSON(home + "/settings.json", as: Settings.self)
        lists = readJSON(stateDir + "/whitelist.json", as: [String: [Conversation]].self) ?? [:]
        alerts = recentAlerts()
        paused = currentPause()
        for s in sortedSources where s.ok {
            retrying.remove(s.name)
        }
        if case .scope(let src) = route, !isSourceEnabled(src) {
            route = .home
            searchQuery = ""
        }
        onChange?()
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
        DispatchQueue.main.asyncAfter(deadline: .now() + 2.2) { [weak self] in
            if self?.toast == msg { self?.toast = nil }
        }
    }

    func run(_ args: [String], okToast: String? = nil, then: ((Int32, String) -> Void)? = nil) {
        runCLI(args) { [weak self] code, out in
            if code != 0 {
                let reason = out.trimmingCharacters(in: .whitespacesAndNewlines)
                self?.lastError = reason.isEmpty ? "memlog \(args.first ?? "") 失败（exit \(code)）" : reason
            } else {
                self?.lastError = nil
                if let okToast { self?.flash(okToast) }
            }
            self?.refresh()
            then?(code, out)
        }
    }

    // ---- 暂停 / 恢复 ----
    func pause(minutes: Int?) {
        let now = Date()
        let f = ISO8601DateFormatter()
        var obj: [String: Any] = ["since": f.string(from: now), "until": NSNull()]
        if let minutes { obj["until"] = f.string(from: now.addingTimeInterval(TimeInterval(minutes * 60))) }
        try? FileManager.default.createDirectory(atPath: stateDir, withIntermediateDirectories: true)
        if let data = try? JSONSerialization.data(withJSONObject: obj) {
            _ = atomicWrite(data, to: stateDir + "/pause.json")
        }
        refresh()
    }

    func resume() {
        try? FileManager.default.removeItem(atPath: stateDir + "/pause.json")
        refresh()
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
            searchQuery = ""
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
        let cmd = "\(memlogCLI) doctor"
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(cmd, forType: .string)
        flash("已复制诊断命令：memlog doctor")
    }
}

// ---- 基础组件 ----
struct SectionHeader: View {
    let title: String
    var trailing: String? = nil
    var body: some View {
        HStack {
            Text(title).font(.caption).fontWeight(.semibold).foregroundStyle(.secondary)
            Spacer()
            if let trailing {
                Text(trailing).font(.caption).foregroundStyle(.secondary).monospacedDigit()
            }
        }
        .padding(.horizontal, 2)
        .padding(.top, 4)
    }
}

struct NativeCard<Content: View>: View {
    @ViewBuilder var content: Content
    var body: some View {
        VStack(alignment: .leading, spacing: 0) { content }
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(RoundedRectangle(cornerRadius: 10).fill(Color(NSColor.controlBackgroundColor).opacity(0.72)))
            .overlay(RoundedRectangle(cornerRadius: 10).stroke(Color.primary.opacity(0.08), lineWidth: 1))
    }
}

struct BannerBox<Content: View>: View {
    let tint: Color
    @ViewBuilder var content: Content
    var body: some View {
        VStack(alignment: .leading, spacing: 6) { content }
            .padding(10)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(RoundedRectangle(cornerRadius: 10).fill(tint.opacity(0.11)))
            .overlay(RoundedRectangle(cornerRadius: 10).stroke(tint.opacity(0.24), lineWidth: 1))
    }
}

// ---- 顶层面板：方案 A 原生主面板 + 方案 B 快搜与行内范围选择 ----
struct Panel: View {
    @ObservedObject var model: Model

    var body: some View {
        VStack(spacing: 0) {
            switch model.route {
            case .home:
                HomeView(model: model)
            case .scope(let src):
                ScopeView(model: model, source: src)
            }
            if let err = model.lastError {
                Divider()
                Text(err).font(.caption).foregroundStyle(.red).lineLimit(3)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 14).padding(.vertical, 6)
            } else if let toast = model.toast {
                Divider()
                Text(toast).font(.caption).foregroundStyle(.secondary).lineLimit(2)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 14).padding(.vertical, 5)
            }
        }
        .frame(width: 440, height: 560)
    }
}

// ---- 主面板（原生 macOS 精简列表 + 顶部快搜直达）----
struct HomeView: View {
    @ObservedObject var model: Model

    private var trimmedQuery: String {
        model.searchQuery.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    }

    private var filteredSources: [Source] {
        let q = trimmedQuery
        guard !q.isEmpty else { return model.sortedSources }
        return model.sortedSources.filter {
            $0.label.lowercased().contains(q) || $0.name.lowercased().contains(q)
        }
    }

    private var quickConvHits: [(source: Source, conv: Conversation)] {
        let q = trimmedQuery
        guard !q.isEmpty else { return [] }
        var hits: [(Source, Conversation)] = []
        for s in model.sortedSources where model.isSourceEnabled(s.name) {
            for c in (model.lists[s.name] ?? []) where c.currentState != "deny" && c.name.lowercased().contains(q) {
                hits.append((s, c))
                if hits.count >= 8 { return hits }
            }
        }
        return hits
    }

    var body: some View {
        VStack(spacing: 0) {
            // 顶部状态栏
            HStack(spacing: 8) {
                Circle().fill(model.headlineColor).frame(width: 9, height: 9)
                Text("memlog").fontWeight(.semibold)
                Text(model.headline).foregroundStyle(.secondary).lineLimit(1)
                Spacer()
                if model.paused != nil {
                    Button("恢复采集") { model.resume() }
                        .buttonStyle(.borderedProminent).controlSize(.small)
                } else {
                    Menu("暂停") {
                        Button("15 分钟") { model.pause(minutes: 15) }
                        Button("1 小时") { model.pause(minutes: 60) }
                        Button("直到手动恢复") { model.pause(minutes: nil) }
                    }
                    .controlSize(.small)
                    .fixedSize()
                }
            }
            .padding(.horizontal, 14).padding(.top, 12).padding(.bottom, 8)

            // 顶部快搜（来自方案 B：筛选数据源或跨源直达会话）
            HStack(spacing: 6) {
                Image(systemName: "magnifyingglass").foregroundStyle(.secondary).font(.caption)
                TextField("筛选数据源或直达会话…", text: $model.searchQuery)
                    .textFieldStyle(.plain)
                    .font(.subheadline)
                if !model.searchQuery.isEmpty {
                    Button { model.searchQuery = "" } label: {
                        Image(systemName: "xmark.circle.fill").foregroundStyle(.secondary)
                    }.buttonStyle(.plain)
                }
            }
            .padding(.horizontal, 9).padding(.vertical, 6)
            .background(RoundedRectangle(cornerRadius: 7).fill(Color.primary.opacity(0.06)))
            .padding(.horizontal, 14).padding(.bottom, 8)

            Divider()

            ScrollView {
                VStack(alignment: .leading, spacing: 9) {
                    if model.coreDown {
                        BannerBox(tint: .red) {
                            HStack {
                                Text("后台核心进程未运行").fontWeight(.semibold)
                                Spacer()
                                Button("复制诊断命令") { model.copyDoctorCommand() }
                                    .controlSize(.small)
                            }
                            Text("请运行 memlog doctor 检查 com.memlog.daemon 状态。").font(.caption).foregroundStyle(.secondary)
                        }
                    } else if let target = model.activeFirstSetupSource {
                        let candidates = model.unconfiguredChatSources
                        let targetConvs = (model.lists[target.name] ?? []).filter { $0.currentState != "deny" }
                        let dmCount = targetConvs.filter { $0.isDM && $0.currentState == "off" }.count
                        let offCount = targetConvs.filter { $0.currentState == "off" }.count
                        BannerBox(tint: .accentColor) {
                            HStack(spacing: 6) {
                                Text("首次接入：设置 \(target.label) 记录范围").fontWeight(.semibold)
                                Spacer()
                                if candidates.count > 1 {
                                    Picker("", selection: Binding(
                                        get: { target.name },
                                        set: { model.firstSetupSource = $0 }
                                    )) {
                                        ForEach(candidates) { c in
                                            Text(c.label).tag(c.name)
                                        }
                                    }
                                    .labelsHidden().controlSize(.small).fixedSize()
                                }
                            }
                            Text("仅作用于 \(target.label)（当前 \(offCount) 个会话，其中私聊 \(dmCount) 个），点击后确认范围再放行：")
                                .font(.caption).foregroundStyle(.secondary)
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
                    } else if trimmedQuery.isEmpty, let firstNew = model.newConversations.first, model.paused == nil {
                        BannerBox(tint: .accentColor) {
                            HStack {
                                Text("发现 \(model.newConversations.count) 个新会话尚未决定是否记录").font(.caption)
                                Spacer()
                                Button("去选择") {
                                    model.route = .scope(firstNew.source)
                                    model.searchQuery = ""
                                }
                                .controlSize(.small)
                            }
                        }
                    }

                    // 单一数据源列表（合并健康状态 + 启用开关 + 按源下钻）；搜会话名时若仅命中会话则隐藏空数据源卡
                    if trimmedQuery.isEmpty || !filteredSources.isEmpty || quickConvHits.isEmpty {
                        let enabledCount = model.sortedSources.filter { model.isSourceEnabled($0.name) }.count
                        SectionHeader(title: "数据源（点击进入记录范围）", trailing: "\(enabledCount) 个启用")
                        NativeCard {
                            if model.status == nil {
                                Text("还没有状态文件（核心进程尚未生成 status.json）")
                                    .font(.caption).foregroundStyle(.secondary).padding(10)
                            } else if filteredSources.isEmpty {
                                Text("没有匹配的数据源或会话")
                                    .font(.caption).foregroundStyle(.secondary).padding(10)
                            } else {
                                ForEach(Array(filteredSources.enumerated()), id: \.element.id) { idx, s in
                                    if idx > 0 { Divider().padding(.leading, 11) }
                                    SourceRow(model: model, source: s)
                                }
                            }
                        }
                    }

                    // 快搜跨源直达会话
                    if !quickConvHits.isEmpty {
                        SectionHeader(title: "直达会话", trailing: "\(quickConvHits.count)")
                        NativeCard {
                            ForEach(Array(quickConvHits.enumerated()), id: \.offset) { idx, hit in
                                if idx > 0 { Divider().padding(.leading, 11) }
                                Button {
                                    model.route = .scope(hit.source.name)
                                    model.searchQuery = hit.conv.name
                                } label: {
                                    HStack(spacing: 8) {
                                        Text(hit.source.label).font(.caption2)
                                            .padding(.horizontal, 5).padding(.vertical, 2)
                                            .background(RoundedRectangle(cornerRadius: 4).fill(Color.primary.opacity(0.08)))
                                        Text(hit.conv.name).lineLimit(1)
                                        Spacer()
                                        Text(stateLabels[hit.conv.currentState] ?? hit.conv.currentState)
                                            .font(.caption).foregroundStyle(.secondary)
                                        Image(systemName: "chevron.right").font(.caption2).foregroundStyle(.tertiary)
                                    }
                                    .padding(.horizontal, 11).padding(.vertical, 7)
                                    .contentShape(Rectangle())
                                }
                                .buttonStyle(.plain)
                            }
                        }
                    }

                    // 最近提醒（默认折叠，异常或用户展开时显示）
                    if trimmedQuery.isEmpty, !model.alerts.isEmpty {
                        let alertsVisible = model.alertsExpanded || !model.bad.isEmpty
                        HStack {
                            Text("最近提醒（\(model.alerts.count)）").font(.caption).fontWeight(.semibold).foregroundStyle(.secondary)
                            Spacer()
                            if model.bad.isEmpty {
                                Button(alertsVisible ? "收起" : "展开") { model.alertsExpanded.toggle() }
                                    .buttonStyle(.link).font(.caption)
                            }
                        }
                        .padding(.horizontal, 2).padding(.top, 4)

                        if alertsVisible {
                            NativeCard {
                                ForEach(Array(model.alerts.prefix(4).enumerated()), id: \.element.id) { idx, a in
                                    if idx > 0 { Divider().padding(.leading, 11) }
                                    HStack(alignment: .top, spacing: 8) {
                                        Text(hhmm(parseDate(a.ts))).font(.caption).foregroundStyle(.secondary)
                                            .monospacedDigit().frame(width: 68, alignment: .leading)
                                        Text(a.message).font(.caption).lineLimit(2)
                                    }
                                    .padding(.horizontal, 11).padding(.vertical, 7)
                                }
                            }
                        }
                    }
                }
                .padding(.horizontal, 14).padding(.vertical, 10)
            }

            Divider()
            // 底部精简栏（通知开关 + 诊断命令）
            HStack {
                Toggle("异常通知", isOn: Binding(
                    get: { model.settings?.notifications ?? true },
                    set: { model.run(["setting", "notifications", $0 ? "on" : "off"]) }
                ))
                .toggleStyle(.switch).controlSize(.mini).font(.caption)
                Spacer()
                Button("复制诊断命令") { model.copyDoctorCommand() }
                    .buttonStyle(.link).font(.caption)
            }
            .padding(.horizontal, 14).padding(.vertical, 8)
            .background(Color.primary.opacity(0.025))
        }
    }
}

struct SourceRow: View {
    @ObservedObject var model: Model
    let source: Source

    var body: some View {
        let enabled = model.isSourceEnabled(source.name)
        let dotColor: Color = !enabled ? Color.gray.opacity(0.4) : (source.ok ? .green : .red)
        VStack(alignment: .leading, spacing: 5) {
            HStack(spacing: 8) {
                Button {
                    if enabled {
                        model.route = .scope(source.name)
                        model.searchQuery = ""
                        model.showOff = false
                    }
                } label: {
                    HStack(spacing: 8) {
                        Circle().fill(dotColor).frame(width: 8, height: 8)
                        Text(source.label).fontWeight(.medium).foregroundStyle(enabled ? .primary : .secondary)
                        Spacer()
                        if enabled {
                            Text(model.scopeSummary(for: source.name)).font(.caption).foregroundStyle(.secondary)
                            Text("今日 \(source.today)").font(.caption).foregroundStyle(.secondary).monospacedDigit()
                            Text(hhmm(parseDate(source.last))).font(.caption).foregroundStyle(.secondary).monospacedDigit()
                                .frame(width: 44, alignment: .trailing)
                            Image(systemName: "chevron.right").font(.caption2).foregroundStyle(.tertiary)
                        } else {
                            Text("已停用").font(.caption).foregroundStyle(.secondary)
                        }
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
            }

            if enabled, !source.ok, let err = source.error, !err.isEmpty {
                HStack(spacing: 8) {
                    Text(err).font(.caption).foregroundStyle(.red).lineLimit(2)
                    Spacer()
                    Button(model.retrying.contains(source.name) ? "重试中…" : "重试") {
                        model.retry(source: source.name)
                    }
                    .controlSize(.mini)
                    .disabled(model.retrying.contains(source.name))
                }
                .padding(.leading, 16)
            }
        }
        .padding(.horizontal, 11).padding(.vertical, 8)
    }
}

// ---- 记录范围子页（方案 B 快搜 + 行内三档分段 + 独立完全不记录按钮）----
struct ScopeView: View {
    @ObservedObject var model: Model
    let source: String

    private var label: String { sourceLabels[source] ?? source }
    private var convs: [Conversation] { model.lists[source] ?? [] }
    private var supportsMentionAnywhere: Bool { source == "slack" || model.mentionAnywhereEnabled(source) }

    var body: some View {
        let q = model.searchQuery.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let selected = convs.filter { $0.currentState == "all" || $0.currentState == "related" }
        let news = convs.filter { $0.isNew }
        let rest = convs.filter { $0.currentState == "off" && !$0.isNew }
        let denied = convs.filter { $0.currentState == "deny" }

        VStack(spacing: 0) {
            // 顶部返回 + 快搜
            HStack(spacing: 8) {
                Button {
                    model.route = .home
                    model.searchQuery = ""
                } label: {
                    HStack(spacing: 3) {
                        Image(systemName: "chevron.left").font(.caption.weight(.semibold))
                        Text("返回")
                    }
                }
                .buttonStyle(.plain).foregroundStyle(Color.accentColor)

                Text(label).fontWeight(.semibold)
                Spacer()
                Text(model.scopeSummary(for: source)).font(.caption).foregroundStyle(.secondary).monospacedDigit()
            }
            .padding(.horizontal, 14).padding(.top, 12).padding(.bottom, 8)

            HStack(spacing: 6) {
                Image(systemName: "magnifyingglass").foregroundStyle(.secondary).font(.caption)
                TextField("在 \(label) 中搜索会话…", text: $model.searchQuery)
                    .textFieldStyle(.plain).font(.subheadline)
                if !model.searchQuery.isEmpty {
                    Button { model.searchQuery = "" } label: {
                        Image(systemName: "xmark.circle.fill").foregroundStyle(.secondary)
                    }.buttonStyle(.plain)
                }
            }
            .padding(.horizontal, 9).padding(.vertical, 6)
            .background(RoundedRectangle(cornerRadius: 7).fill(Color.primary.opacity(0.06)))
            .padding(.horizontal, 14).padding(.bottom, 8)

            // 默认策略与 @我 例外（单来源清晰可见）
            HStack(spacing: 8) {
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
            .padding(.horizontal, 14).padding(.bottom, 8)

            Divider()

            ScrollView {
                LazyVStack(alignment: .leading, spacing: 6) {
                    if convs.isEmpty {
                        Text("核心进程尚未发现 \(label) 的会话列表（启动后 1～2 分钟内生成）")
                            .font(.caption).foregroundStyle(.secondary).padding(.top, 12)
                    } else if !q.isEmpty {
                        // 搜索仅命中非拉黑会话，避免已拉黑会话在日常搜索中被反复提示
                        let hits = convs.filter { $0.currentState != "deny" && $0.name.lowercased().contains(q) }
                        SectionHeader(title: "匹配会话", trailing: hits.count > 200 ? "显示前 200 / 共 \(hits.count)" : "\(hits.count)")
                        if hits.isEmpty {
                            Text("没有匹配的会话").font(.caption).foregroundStyle(.secondary).padding(.vertical, 6)
                        } else {
                            NativeCard {
                                ForEach(Array(hits.prefix(200).enumerated()), id: \.element.id) { idx, c in
                                    if idx > 0 { Divider().padding(.leading, 10) }
                                    ConvInlineRow(model: model, source: source, conv: c)
                                }
                            }
                        }
                    } else {
                        SectionHeader(title: "已选（\(selected.count)）", trailing: "⊘ = 完全不记录")
                        NativeCard {
                            if selected.isEmpty {
                                Text("还没有勾选的会话").font(.caption).foregroundStyle(.secondary).padding(10)
                            } else {
                                ForEach(Array(selected.enumerated()), id: \.element.id) { idx, c in
                                    if idx > 0 { Divider().padding(.leading, 10) }
                                    ConvInlineRow(model: model, source: source, conv: c)
                                }
                            }
                        }

                        if !news.isEmpty {
                            SectionHeader(title: "新发现 · 近 7 天", trailing: "\(news.count)")
                            NativeCard {
                                ForEach(Array(news.enumerated()), id: \.element.id) { idx, c in
                                    if idx > 0 { Divider().padding(.leading, 10) }
                                    ConvInlineRow(model: model, source: source, conv: c)
                                }
                            }
                        }

                        if !rest.isEmpty {
                            HStack {
                                Text("未记录（\(rest.count)）").font(.caption).fontWeight(.semibold).foregroundStyle(.secondary)
                                Spacer()
                                Button(model.showOff ? "收起" : "展开") { model.showOff.toggle() }
                                    .buttonStyle(.link).font(.caption)
                            }
                            .padding(.horizontal, 2).padding(.top, 4)
                            if model.showOff {
                                NativeCard {
                                    ForEach(Array(rest.prefix(300).enumerated()), id: \.element.id) { idx, c in
                                        if idx > 0 { Divider().padding(.leading, 10) }
                                        ConvInlineRow(model: model, source: source, conv: c)
                                    }
                                }
                                if rest.count > 300 {
                                    Text("仅显示前 300 个，其余请用上方搜索定位").font(.caption2).foregroundStyle(.secondary)
                                }
                            }
                        }

                        if !denied.isEmpty {
                            HStack {
                                Text("已拉黑 · 完全不记录（\(denied.count)）").font(.caption).fontWeight(.semibold).foregroundStyle(.secondary)
                                Spacer()
                                Button(model.showDenied ? "收起" : "展开") { model.showDenied.toggle() }
                                    .buttonStyle(.link).font(.caption)
                            }
                            .padding(.horizontal, 2).padding(.top, 4)
                            if model.showDenied {
                                NativeCard {
                                    ForEach(Array(denied.enumerated()), id: \.element.id) { idx, c in
                                        if idx > 0 { Divider().padding(.leading, 10) }
                                        ConvInlineRow(model: model, source: source, conv: c)
                                    }
                                }
                                Text(model.mentionAnywhereEnabled(source)
                                     ? "已拉黑会话不写入白名单文件、不出现在搜索与新发现；点 ⊘ 解除后回到「不记录」（本来源已开 @我 例外，解除后 @我 会重新记录）。"
                                     : "已拉黑会话不写入白名单文件、不出现在搜索与新发现；点 ⊘ 解除后回到「不记录」。")
                                    .font(.caption2).foregroundStyle(.secondary)
                            }
                        }
                    }
                }
                .padding(.horizontal, 14).padding(.vertical, 8)
            }

            Divider()
            Text(privacyNote)
                .font(.caption2).foregroundStyle(.secondary)
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.horizontal, 14).padding(.vertical, 7)
        }
    }

    private var privacyNote: String {
        if supportsMentionAnywhere && model.mentionAnywhereEnabled(source) {
            return "未勾选会话默认不写盘；已开启「@我例外」：未勾选会话里 @我 及所在 thread / 前后文仍会记录（点 ⊘ 完全不记录的除外）。停止记录不默认删历史。"
        }
        return "未勾选会话内容不写盘。「相关」只收私聊、我发的、@我 和我参与的 thread；「⊘」完全不记录。停止记录默认保留已有历史。"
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
                Image(systemName: active ? "checkmark" : "plus").font(.system(size: 9, weight: .bold))
                Text(title).font(.caption2).fontWeight(active ? .medium : .regular)
            }
            .padding(.horizontal, 7).padding(.vertical, 4)
            .background(RoundedRectangle(cornerRadius: 6).fill(active ? tint.opacity(0.14) : Color.primary.opacity(0.05)))
            .overlay(RoundedRectangle(cornerRadius: 6).stroke(active ? tint.opacity(0.35) : Color.primary.opacity(0.1), lineWidth: 1))
            .foregroundStyle(active ? tint : .secondary)
        }
        .buttonStyle(.plain)
    }
}

struct ConvInlineRow: View {
    @ObservedObject var model: Model
    let source: String
    let conv: Conversation

    var body: some View {
        let cur = conv.currentState
        HStack(spacing: 6) {
            VStack(alignment: .leading, spacing: 1) {
                HStack(spacing: 4) {
                    Text(conv.name).font(.subheadline).lineLimit(1)
                    if conv.isNew {
                        Text("新").font(.system(size: 9, weight: .semibold))
                            .padding(.horizontal, 4).padding(.vertical, 1)
                            .background(RoundedRectangle(cornerRadius: 3).fill(Color.accentColor.opacity(0.16)))
                            .foregroundStyle(Color.accentColor)
                    }
                    if cur == "deny" {
                        Text("已拉黑").font(.system(size: 9, weight: .semibold))
                            .padding(.horizontal, 4).padding(.vertical, 1)
                            .background(RoundedRectangle(cornerRadius: 3).fill(Color.red.opacity(0.14)))
                            .foregroundStyle(.red)
                    }
                }
                if conv.eventCount > 0 {
                    Text("\(conv.eventCount) 条历史").font(.caption2).foregroundStyle(.secondary).monospacedDigit()
                }
            }
            Spacer(minLength: 4)

            // 行内三档快速切换（全部 / 相关 / 不记）
            HStack(spacing: 1) {
                segButton("全部", state: "all", current: cur, activeColor: .accentColor)
                segButton("相关", state: "related", current: cur, activeColor: .orange)
                segButton("不记", state: "off", current: cur, activeColor: Color(NSColor.controlBackgroundColor), textWhenActive: .primary)
            }
            .padding(2)
            .background(RoundedRectangle(cornerRadius: 6).fill(Color.primary.opacity(0.07)))

            // 独立完全不记录（拉黑）按钮
            Button {
                model.setState(source: source, conv: conv, state: cur == "deny" ? "off" : "deny")
            } label: {
                Image(systemName: "nosign")
                    .font(.system(size: 11))
                    .frame(width: 22, height: 22)
                    .background(RoundedRectangle(cornerRadius: 5).fill(cur == "deny" ? Color.red.opacity(0.16) : Color.clear))
                    .overlay(RoundedRectangle(cornerRadius: 5).stroke(cur == "deny" ? Color.red.opacity(0.4) : Color.primary.opacity(0.1), lineWidth: 1))
                    .foregroundStyle(cur == "deny" ? .red : .secondary)
            }
            .buttonStyle(.plain)
            .help(cur == "deny" ? "已完全不记录（点击解除为不记录）" : "完全不记录（拉黑：@我也不采）")
        }
        .padding(.horizontal, 10).padding(.vertical, 6)
    }

    private func segButton(_ title: String, state: String, current: String, activeColor: Color, textWhenActive: Color = .white) -> some View {
        let on = current == state
        return Button(title) {
            model.setState(source: source, conv: conv, state: state)
        }
        .buttonStyle(.plain)
        .font(.system(size: 11, weight: on ? .semibold : .regular))
        .padding(.horizontal, 6).padding(.vertical, 3)
        .background(RoundedRectangle(cornerRadius: 4.5).fill(on ? activeColor : Color.clear))
        .foregroundStyle(on ? textWhenActive : .secondary)
    }
}

// ---- 菜单栏图标 + 弹出面板 ----
final class MenuBar: NSObject, NSApplicationDelegate {
    let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    let popover = NSPopover()
    let model = Model()
    var timer: Timer?

    func applicationDidFinishLaunching(_ notification: Notification) {
        popover.behavior = .transient
        popover.contentViewController = NSHostingController(rootView: Panel(model: model))
        item.button?.target = self
        item.button?.action = #selector(toggle)
        model.onChange = { [weak self] in self?.updateIcon() }
        model.refresh()
        timer = Timer.scheduledTimer(withTimeInterval: 10, repeats: true) { [weak self] _ in self?.model.refresh() }
    }

    @objc func toggle() {
        guard let button = item.button else { return }
        if popover.isShown {
            popover.performClose(nil)
            return
        }
        model.refresh()
        popover.show(relativeTo: button.bounds, of: button, preferredEdge: .minY)
        NSApp.activate(ignoringOtherApps: true)
        popover.contentViewController?.view.window?.makeKey()
    }

    func updateIcon() {
        guard let button = item.button else { return }
        let color: NSColor? = model.paused != nil ? .systemOrange : (model.coreDown || !model.bad.isEmpty) ? .systemRed : nil
        button.image = icon(color)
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

    /// 菜单栏会忽略 contentTintColor、把模板图统一画成黑 / 白，要变色只能画成非模板的彩色图
    func icon(_ color: NSColor?) -> NSImage? {
        let base = NSImage(systemSymbolName: "tray.full", accessibilityDescription: "memlog")
        guard let color else { return base }
        let img = base?.withSymbolConfiguration(.init(paletteColors: [color]))
        img?.isTemplate = false
        return img
    }
}

/// --render <home|scope:<source>> <out.png> [search:<query>] [dark] [denied]：离屏渲染原生界面截图（调试 / 验收用）
func renderView(_ spec: String, to path: String, query: String? = nil, dark: Bool = false, showDenied: Bool = false) {
    let model = Model()
    model.refresh()
    if spec.hasPrefix("scope:") {
        model.route = .scope(String(spec.dropFirst("scope:".count)))
    } else {
        model.route = .home
    }
    if let query { model.searchQuery = query }
    if showDenied { model.showDenied = true }
    let appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
    let root = Panel(model: model)
        .background(Color(NSColor.windowBackgroundColor))
        .environment(\.colorScheme, dark ? .dark : .light)
    let host = NSHostingView(rootView: root)
    host.appearance = appearance
    host.frame = NSRect(x: 0, y: 0, width: 440, height: 560)
    let window = NSWindow(contentRect: host.frame, styleMask: [.borderless], backing: .buffered, defer: false)
    window.appearance = appearance
    window.backgroundColor = .windowBackgroundColor
    window.contentView = host
    RunLoop.main.run(until: Date().addingTimeInterval(0.6))
    host.layoutSubtreeIfNeeded()
    guard let rep = host.bitmapImageRepForCachingDisplay(in: host.bounds) else { exit(1) }
    host.cacheDisplay(in: host.bounds, to: rep)
    guard let png = rep.representation(using: .png, properties: [:]) else { exit(1) }
    try? png.write(to: URL(fileURLWithPath: path))
}

let app = NSApplication.shared
let cliArgs = CommandLine.arguments
if let i = cliArgs.firstIndex(of: "--selftest-retry"), i + 1 < cliArgs.count {
    exit(requestSourceRetry(cliArgs[i + 1]) ? 0 : 1)
}
if let i = cliArgs.firstIndex(of: "--render"), i + 2 < cliArgs.count {
    app.setActivationPolicy(.prohibited)
    let tail = Array(cliArgs[(i + 3)...])
    let q = tail.first(where: { $0.hasPrefix("search:") }).map { String($0.dropFirst("search:".count)) }
    let dark = tail.contains("dark")
    let showDenied = tail.contains("denied")
    renderView(cliArgs[i + 1], to: cliArgs[i + 2], query: q, dark: dark, showDenied: showDenied)
    exit(0)
}
let delegate = MenuBar()
app.delegate = delegate
app.setActivationPolicy(.accessory)   // 不出现在 Dock
app.run()
