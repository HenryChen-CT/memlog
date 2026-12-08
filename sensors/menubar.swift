// memlog 菜单栏：点图标弹出一个面板，分「状态 / 未读 / 白名单 / 设置」四页（2026-11-27 重构，原来是四层下拉菜单）。
// 只读 state/status.json、whitelist.json、alerts.jsonl 和 settings.json；改动都经 memlog 命令行，
// 暂停时写 / 删 state/pause.json，真正的暂停由核心进程执行。
// 调试：memlog-menubar --render <status|unread|whitelist|settings> <out.png> 把某一页画成图片后退出。
import AppKit
import Foundation
import SwiftUI

let env = ProcessInfo.processInfo.environment
let home = env["MEMLOG_HOME"] ?? NSHomeDirectory() + "/Library/Application Support/memlog"
let vault = env["MEMLOG_VAULT"] ?? NSHomeDirectory() + "/memlog-vault"
let stateDir = home + "/state"
// 本程序在 {repo}/bin/ 下，命令行在 {repo}/.venv/bin/memlog
let memlogCLI = URL(fileURLWithPath: CommandLine.arguments[0]).resolvingSymlinksInPath()
    .deletingLastPathComponent().deletingLastPathComponent().appendingPathComponent(".venv/bin/memlog").path
let sourceLabels = ["qq": "QQ（读屏）", "qqdb": "QQ", "wechat": "微信", "slack": "Slack",
                    "jira": "Jira", "claude-session": "agent session", "murmur": "录音（Murmur）"]
let stateLabels = ["off": "不采", "all": "全部", "related": "与我相关"]
let providerLabels = [("copilot", "GitHub Copilot"), ("deepseek", "DeepSeek"), ("claude-code", "Claude Code")]
let statusStaleAfter: TimeInterval = 300   // status.json 超过 5 分钟没更新：核心进程大概没在跑

// ---- 数据 ----
struct Source: Decodable, Identifiable {
    let name: String; let ok: Bool; let last: String?; let today: Int; let error: String?
    let enabled: Bool?        // 菜单栏停用的源为 false；旧版核心没有这个字段
    var isEnabled: Bool { enabled ?? true }
    var id: String { name }
    var label: String { sourceLabels[name] ?? name }
}
/// settings.json：由 memlog source / memlog setting 写入，这里只读
struct Settings: Decodable {
    let disabled_sources: [String]?
    let notifications: Bool?
    let summary_enabled: Bool?
    let default_all_sources: [String]?
    let default_dm_sources: [String]?
    let llm_provider: String?
    let llm_model: String?
}
struct Paused: Decodable { let since: String; let until: String? }
/// 归类用的模型来源和进度（核心每分钟写进 status.json）
struct LLMStatus: Decodable {
    let provider: String?; let model: String?; let enabled: Bool?
    let last_ok: String?; let error: String?; let hour: String?; let behind_hours: Int?
}
struct Status: Decodable {
    let updated: String; let paused: Paused?; let sources: [Source]; let pending_people: Int?; let llm: LLMStatus?
}
struct Alert: Decodable, Identifiable { let ts: String; let message: String; var id: String { ts + message } }
struct Conversation: Decodable, Identifiable {
    let id: String
    let name: String
    let allowed: Bool
    let state: String?        // off / all / related；旧格式没有
    let new: Bool?            // 最近 7 天首次发现且没勾过
    let events: Int?          // 该单元已采条数
    let dm: Bool?             // 是否私聊；旧格式没有

    var currentState: String {
        if let state, ["off", "all", "related"].contains(state) { return state }
        return allowed ? "all" : "off"
    }
    var isNew: Bool { (new ?? false) && currentState == "off" }
    var eventCount: Int { events ?? 0 }
    var isDM: Bool { dm ?? false }
}
/// memlog unread --json
struct UnreadMessage: Decodable { let ts: String; let actor: String; let thread: Bool; let text: String }
struct UnreadConversation: Decodable, Identifiable {
    let name: String; let kind: String; let count: Int; let messages: [UnreadMessage]
    var id: String { name }
}
struct UnreadMention: Decodable { let name: String; let count: Int }
struct UnreadSource: Decodable, Identifiable {
    let source: String; let label: String; let note: String?; let caveat: String?; let took: Double?
    let as_of: String?; let total: Int; let conversations: [UnreadConversation]; let elsewhere: Int
    let mentions: [UnreadMention]
    var id: String { source }
}
/// 这次没有检查的来源（没有已读状态、已停用…）
struct UnreadSkipped: Decodable { let source: String; let label: String; let reason: String }
struct UnreadData: Decodable { let at: String; let sources: [UnreadSource]; let unchecked: [UnreadSkipped]? }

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

/// 跑一次 memlog 命令；input 写进标准输入（存 key 用）。结果回到主线程：(退出码, 标准输出)
func runCLI(_ args: [String], input: String? = nil, completion: @escaping (Int32, String) -> Void) {
    let p = Process()
    p.executableURL = URL(fileURLWithPath: memlogCLI)
    p.arguments = args
    let out = Pipe(), inp = Pipe()
    p.standardOutput = out
    p.standardError = FileHandle.nullDevice
    p.standardInput = input == nil ? FileHandle.nullDevice : inp
    DispatchQueue.global(qos: .userInitiated).async {
        do { try p.run() } catch {
            DispatchQueue.main.async { completion(-1, "找不到 memlog 命令：\(memlogCLI)") }
            return
        }
        if let input {
            inp.fileHandleForWriting.write(Data(input.utf8))
            inp.fileHandleForWriting.closeFile()
        }
        let data = out.fileHandleForReading.readDataToEndOfFile()
        p.waitUntilExit()
        let text = String(data: data, encoding: .utf8) ?? ""
        DispatchQueue.main.async { completion(p.terminationStatus, text) }
    }
}

enum Tab: String, CaseIterable, Identifiable {
    case status = "状态", unread = "未读", whitelist = "白名单", settings = "设置"
    var id: String { rawValue }
}

final class Model: ObservableObject {
    @Published var status: Status?
    @Published var settings: Settings?
    @Published var lists: [String: [Conversation]] = [:]
    @Published var alerts: [Alert] = []
    @Published var paused: Paused?
    @Published var tab: Tab = .status
    @Published var unread: UnreadData?
    @Published var unreadLoading = false
    @Published var unreadError: String?
    @Published var deepseekKey: Bool?
    @Published var llmResult = ""
    @Published var llmBusy = false
    @Published var lastError: String?
    var onChange: (() -> Void)?

    var coreDown: Bool {
        status == nil || Date().timeIntervalSince(parseDate(status?.updated) ?? .distantPast) > statusStaleAfter
    }
    var bad: [Source] { status?.sources.filter { $0.isEnabled && !$0.ok } ?? [] }
    var newCount: Int { lists.values.flatMap { $0 }.filter { $0.isNew }.count }
    var headline: String {
        if let paused {
            return "暂停中（至 \(paused.until == nil ? "手动恢复" : hhmm(parseDate(paused.until)))）"
        }
        if coreDown { return "核心进程未运行" }
        return bad.isEmpty ? "正常" : "\(bad.count) 个源异常"
    }
    var headlineColor: Color { paused != nil ? .orange : (coreDown || !bad.isEmpty) ? .red : .green }

    func refresh() {
        status = readJSON(stateDir + "/status.json", as: Status.self)
        settings = readJSON(home + "/settings.json", as: Settings.self)
        lists = readJSON(stateDir + "/whitelist.json", as: [String: [Conversation]].self) ?? [:]
        alerts = recentAlerts()
        paused = currentPause()
        onChange?()
    }

    /// 直接读 pause.json，点了暂停立刻生效，不用等核心进程下一次写 status.json
    func currentPause() -> Paused? {
        guard let p = readJSON(stateDir + "/pause.json", as: Paused.self) else { return nil }
        if let until = parseDate(p.until), until <= Date() { return nil }   // 已到期，核心进程会删掉文件
        return p
    }

    func recentAlerts() -> [Alert] {
        guard let text = try? String(contentsOfFile: stateDir + "/alerts.jsonl", encoding: .utf8) else { return [] }
        let decoder = JSONDecoder()
        return text.split(separator: "\n").suffix(8).reversed().compactMap {
            try? decoder.decode(Alert.self, from: Data($0.utf8))
        }
    }

    /// 改设置 / 白名单：跑完重新读一遍文件；失败时把原因显示在面板底部
    func run(_ args: [String], input: String? = nil, then: ((Int32, String) -> Void)? = nil) {
        runCLI(args, input: input) { [weak self] code, out in
            if code != 0 {
                let reason = out.trimmingCharacters(in: .whitespacesAndNewlines)
                self?.lastError = reason.isEmpty ? "memlog \(args.first ?? "") 失败（exit \(code)）" : reason
            } else {
                self?.lastError = nil
            }
            self?.refresh()
            then?(code, out)
        }
    }

    // ---- 暂停 / 恢复：写 / 删 pause.json，格式与 memlog/pause.py 一致 ----
    func pause(minutes: Int?) {
        let now = Date()
        let f = ISO8601DateFormatter()
        var obj: [String: Any] = ["since": f.string(from: now), "until": NSNull()]
        if let minutes { obj["until"] = f.string(from: now.addingTimeInterval(TimeInterval(minutes * 60))) }
        try? FileManager.default.createDirectory(atPath: stateDir, withIntermediateDirectories: true)
        if let data = try? JSONSerialization.data(withJSONObject: obj) {
            let tmp = stateDir + "/pause.json.tmp"
            FileManager.default.createFile(atPath: tmp, contents: data)
            _ = try? FileManager.default.replaceItemAt(URL(fileURLWithPath: stateDir + "/pause.json"),
                                                       withItemAt: URL(fileURLWithPath: tmp))
        }
        refresh()
    }

    func resume() {
        try? FileManager.default.removeItem(atPath: stateDir + "/pause.json")
        refresh()
    }

    // ---- 未读 ----
    func loadUnread(refresh: Bool) {
        if unreadLoading { return }
        unreadLoading = true
        runCLI(["unread", "--json"] + (refresh ? [] : ["--no-refresh"])) { [weak self] code, out in
            self?.unreadLoading = false
            if code == 0, let data = try? JSONDecoder().decode(UnreadData.self, from: Data(out.utf8)) {
                self?.unread = data
                self?.unreadError = nil
            } else {
                self?.unreadError = "读取未读失败（exit \(code)）"
            }
        }
    }

    // ---- 白名单 ----
    func setState(source: String, conv: Conversation, state: String) {
        if state == conv.currentState { return }
        var args = ["whitelist", source, conv.id, state]
        if state == "off" {
            let a = NSAlert()
            a.messageText = "停止采集「\(conv.name)」？"
            a.informativeText = "已采集 \(conv.eventCount) 条历史。"
            a.addButton(withTitle: "只停止采集")
            a.addButton(withTitle: "同时删除 \(conv.eventCount) 条历史")
            a.addButton(withTitle: "取消")
            let r = a.runModal()
            if r == .alertThirdButtonReturn { return }
            if r == .alertSecondButtonReturn { args.append("--purge") }
        }
        run(args)
    }

    func setDefault(source: String, enable: Bool, dm: Bool) {
        let convs = (lists[source] ?? []).filter { !dm || $0.isDM }
        let off = convs.filter { $0.currentState == "off" }.count
        let unit = dm ? "私聊" : "单元"
        var args = ["whitelist-default", source, enable ? "on" : "off"]
        if dm { args.append("--dm") }
        if enable && off > 0 {
            let a = NSAlert()
            a.messageText = "\(sourceLabels[source] ?? source)：新发现的\(dm ? "私聊" : "")默认全部采集"
            a.informativeText = "现在还有 \(off) 个\(unit)是「不采」。要一起改成「全部」吗？"
            a.addButton(withTitle: "只对以后新发现的生效")
            a.addButton(withTitle: "同时改现有 \(off) 个")
            a.addButton(withTitle: "取消")
            let r = a.runModal()
            if r == .alertThirdButtonReturn { return }
            if r == .alertSecondButtonReturn { args.append("--apply-existing") }
        }
        run(args)
    }

    // ---- 模型来源 ----
    var provider: String { settings?.llm_provider ?? status?.llm?.provider ?? "claude-code" }

    func checkKey() {
        runCLI(["llm-key", "deepseek", "--check"]) { [weak self] code, _ in self?.deepseekKey = code == 0 }
    }

    func saveKey(_ key: String) {
        run(["llm-key", "deepseek"], input: key + "\n") { [weak self] _, _ in self?.checkKey() }
    }

    func clearKey() {
        run(["llm-key", "deepseek", "--clear"]) { [weak self] _, _ in self?.checkKey() }
    }

    func testLLM() {
        llmBusy = true
        llmResult = "正在测试…"
        runCLI(["llm-test"]) { [weak self] _, out in
            self?.llmBusy = false
            self?.llmResult = out.trimmingCharacters(in: .whitespacesAndNewlines)
        }
    }

    // ---- 快捷入口：库在 Obsidian 里注册过就用 Obsidian，否则用系统默认程序（未注册时 obsidian:// 会报错）----
    func obsidianHasVault() -> Bool {
        struct Config: Decodable { struct Vault: Decodable { let path: String }; let vaults: [String: Vault] }
        let cfg = readJSON(NSHomeDirectory() + "/Library/Application Support/obsidian/obsidian.json", as: Config.self)
        return cfg?.vaults.values.contains { vault == $0.path || vault.hasPrefix($0.path + "/") } ?? false
    }

    func open(_ path: String) {
        var c = URLComponents(string: "obsidian://open")!
        c.queryItems = [URLQueryItem(name: "path", value: path)]
        if obsidianHasVault(), let url = c.url {
            NSWorkspace.shared.open(url)
        } else {
            NSWorkspace.shared.open(URL(fileURLWithPath: path))
        }
    }
}

// ---- 界面 ----
struct SectionTitle: View {
    let text: String
    init(_ text: String) { self.text = text }
    var body: some View {
        Text(text).font(.caption).fontWeight(.semibold).foregroundStyle(.secondary)
            .frame(maxWidth: .infinity, alignment: .leading).padding(.top, 6)
    }
}

struct Card<Content: View>: View {
    @ViewBuilder var content: Content
    var body: some View {
        VStack(alignment: .leading, spacing: 6) { content }
            .padding(10)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(RoundedRectangle(cornerRadius: 8).fill(Color.primary.opacity(0.05)))
    }
}

struct Panel: View {
    @ObservedObject var model: Model

    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 8) {
                Circle().fill(model.headlineColor).frame(width: 9, height: 9)
                Text("memlog").fontWeight(.semibold)
                Text(model.headline).foregroundStyle(.secondary)
                Spacer()
                if model.paused != nil {
                    Button("恢复采集") { model.resume() }
                } else {
                    Menu("暂停") {
                        Button("15 分钟") { model.pause(minutes: 15) }
                        Button("1 小时") { model.pause(minutes: 60) }
                        Button("直到手动恢复") { model.pause(minutes: nil) }
                    }.fixedSize()
                }
            }
            .padding(.horizontal, 14).padding(.top, 12).padding(.bottom, 8)
            Picker("", selection: $model.tab) {
                ForEach(Tab.allCases) { Text($0.rawValue).tag($0) }
            }
            .pickerStyle(.segmented).labelsHidden().padding(.horizontal, 14).padding(.bottom, 8)
            Divider()
            Group {
                switch model.tab {
                case .status: StatusTab(model: model)
                case .unread: UnreadTab(model: model)
                case .whitelist: WhitelistTab(model: model)
                case .settings: SettingsTab(model: model)
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
            if let err = model.lastError {
                Divider()
                Text(err).font(.caption).foregroundStyle(.red).lineLimit(3)
                    .frame(maxWidth: .infinity, alignment: .leading).padding(.horizontal, 14).padding(.vertical, 6)
            }
        }
        .frame(width: 440, height: 580)
    }
}

struct StatusTab: View {
    @ObservedObject var model: Model

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 8) {
                SectionTitle("数据源")
                Card {
                    if model.status == nil { Text("还没有状态文件（核心进程没跑过）").foregroundStyle(.secondary) }
                    ForEach(model.status?.sources ?? []) { s in
                        VStack(alignment: .leading, spacing: 2) {
                            HStack(spacing: 8) {
                                Circle().fill(!s.isEnabled ? Color.gray.opacity(0.4) : s.ok ? Color.green : Color.red)
                                    .frame(width: 8, height: 8)
                                Text(s.label)
                                Spacer()
                                if s.isEnabled {
                                    Text("今日 \(s.today)").foregroundStyle(.secondary)
                                    Text(hhmm(parseDate(s.last))).foregroundStyle(.secondary).monospacedDigit()
                                        .frame(width: 84, alignment: .trailing)
                                } else {
                                    Text("已停用").foregroundStyle(.secondary)
                                }
                            }
                            if s.isEnabled, !s.ok, let err = s.error, !err.isEmpty {
                                Text(err).font(.caption).foregroundStyle(.red).lineLimit(2).padding(.leading, 16)
                            }
                        }
                    }
                }
                SectionTitle("归类（大模型）")
                Card { LLMProgress(model: model) }
                if let n = model.status?.pending_people, n > 0 {
                    SectionTitle("待处理")
                    Card { Text("\(n) 个账号待确认是谁，问 agent：list_people") }
                }
                if model.newCount > 0 {
                    Card {
                        HStack {
                            Text("\(model.newCount) 个新发现的会话还没决定采不采")
                            Spacer()
                            Button("去白名单") { model.tab = .whitelist }
                        }
                    }
                }
                SectionTitle("最近提醒")
                Card {
                    if model.alerts.isEmpty { Text("没有提醒").foregroundStyle(.secondary) }
                    ForEach(model.alerts) { a in
                        HStack(alignment: .top, spacing: 8) {
                            Text(hhmm(parseDate(a.ts))).font(.caption).foregroundStyle(.secondary).monospacedDigit()
                                .frame(width: 76, alignment: .leading)
                            Text(a.message).font(.caption).lineLimit(2)
                        }
                    }
                }
                HStack {
                    Button("打开状态页") { model.open(vault + "/memlog/状态.md") }
                    Button("打开白名单文件") { model.open(vault + "/memlog/白名单.md") }
                    Spacer()
                }
                .padding(.top, 4)
            }
            .padding(.horizontal, 14).padding(.vertical, 8)
        }
    }
}

/// 归类线程的状态：用哪个模型、做到哪个小时、落后多少、最近的错误
struct LLMProgress: View {
    @ObservedObject var model: Model

    var body: some View {
        let llm = model.status?.llm
        let name = providerLabels.first { $0.0 == model.provider }?.1 ?? model.provider
        VStack(alignment: .leading, spacing: 4) {
            HStack {
                Text(name)
                Text(model.settings?.llm_model ?? llm?.model ?? "").foregroundStyle(.secondary)
                Spacer()
                if llm?.enabled == false { Text("已关闭").foregroundStyle(.secondary) }
            }
            if let hour = llm?.hour {
                let behind = llm?.behind_hours ?? 0
                Text(behind > 1 ? "做到 \(hour.replacingOccurrences(of: "T", with: " ")) 点，还差 \(behind) 小时没归类"
                                : "已归类到 \(hour.replacingOccurrences(of: "T", with: " ")) 点")
                    .font(.caption).foregroundStyle(behind > 1 ? Color.orange : Color.secondary)
            }
            if let err = llm?.error, !err.isEmpty {
                Text(err).font(.caption).foregroundStyle(.red).lineLimit(3)
            }
        }
    }
}

struct UnreadTab: View {
    @ObservedObject var model: Model

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                if model.unreadLoading {
                    ProgressView().controlSize(.small)
                    Text("正在现查…").foregroundStyle(.secondary)
                } else if let data = model.unread {
                    Text("查于 \(hhmm(parseDate(data.at)))").foregroundStyle(.secondary)
                    let took = data.sources.compactMap { s in s.took.map { "\(s.label) \(String(format: "%.1f", $0)) 秒" } }
                    if !took.isEmpty { Text("现查用时：" + took.joined(separator: "、")).foregroundStyle(.secondary) }
                }
                Spacer()
                Button("刷新") { model.loadUnread(refresh: true) }.disabled(model.unreadLoading)
            }
            .font(.caption).padding(.horizontal, 14).padding(.vertical, 6)
            Divider()
            ScrollView {
                VStack(alignment: .leading, spacing: 8) {
                    if let err = model.unreadError { Text(err).foregroundStyle(.red) }
                    ForEach(model.unread?.sources ?? []) { s in
                        HStack {
                            SectionTitle("\(s.label) · \(s.conversations.count) 个会话 \(s.total) 条")
                            if let at = s.as_of {
                                Text("截至 \(hhmm(parseDate(at)))").font(.caption).foregroundStyle(.secondary).padding(.top, 6)
                            }
                        }
                        if let note = s.note { Text(note + "，下面是上一次采到的状态").font(.caption).foregroundStyle(.orange) }
                        if s.as_of == nil { Text("还没有已读位置").font(.caption).foregroundStyle(.secondary) }
                        if s.conversations.isEmpty && s.as_of != nil {
                            Card { Text("没有未读").foregroundStyle(.secondary) }
                        }
                        ForEach(s.conversations) { c in
                            Card {
                                HStack {
                                    Text(c.name).fontWeight(.medium).lineLimit(1)
                                    Text(c.kind).font(.caption).foregroundStyle(.secondary)
                                    Spacer()
                                    Text("\(c.count)").font(.caption).fontWeight(.semibold)
                                        .padding(.horizontal, 6).padding(.vertical, 1)
                                        .background(Capsule().fill(Color.accentColor.opacity(0.2)))
                                }
                                ForEach(Array(c.messages.enumerated()), id: \.offset) { _, m in
                                    HStack(alignment: .top, spacing: 6) {
                                        Text(hhmm(parseDate(m.ts))).font(.caption).foregroundStyle(.secondary)
                                            .monospacedDigit().frame(width: 76, alignment: .leading)
                                        Text("\(m.actor)\(m.thread ? "（thread）" : "")：\(m.text)")
                                            .font(.caption).lineLimit(3)
                                    }
                                }
                                if c.count > c.messages.count {
                                    Text("还有 \(c.count - c.messages.count) 条更早的").font(.caption).foregroundStyle(.secondary)
                                }
                            }
                        }
                        if s.elsewhere > 0 {
                            let names = s.mentions.map { "\($0.name)（\($0.count)）" }.joined(separator: "、")
                            Text("另有 \(s.elsewhere) 个会话有未读、memlog 没采到正文" + (names.isEmpty ? "" : "；其中 @我 的：\(names)"))
                                .font(.caption).foregroundStyle(.secondary)
                        }
                        if let caveat = s.caveat { Text(caveat).font(.caption).foregroundStyle(.secondary) }
                    }
                    if let skipped = model.unread?.unchecked, !skipped.isEmpty {
                        Divider().padding(.top, 4)
                        Text("没有检查的来源：" + skipped.map { "\($0.label)（\($0.reason)）" }.joined(separator: "、")
                             + "。这些来源里有没有新消息不在上面。")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    if model.unread == nil && !model.unreadLoading && model.unreadError == nil {
                        Text("点「刷新」现查一次").foregroundStyle(.secondary)
                    }
                }
                .padding(.horizontal, 14).padding(.vertical, 8)
            }
        }
        .onAppear { if model.unread == nil { model.loadUnread(refresh: true) } }
    }
}

struct WhitelistTab: View {
    @ObservedObject var model: Model
    @State private var source = ""
    @State private var query = ""
    @State private var showAll = false

    /// 常用的排前面，其余按名字
    var sources: [String] {
        let order = ["slack", "qqdb", "claude-session", "jira", "murmur"]
        return model.lists.keys.sorted {
            let a = order.firstIndex(of: $0) ?? order.count, b = order.firstIndex(of: $1) ?? order.count
            return a != b ? a < b : $0 < $1
        }
    }
    var current: String { model.lists[source] != nil ? source : (sources.first ?? "") }

    var body: some View {
        let convs = model.lists[current] ?? []
        let selected = convs.filter { $0.currentState != "off" }
        let news = convs.filter { $0.isNew }
        let q = query.trimmingCharacters(in: .whitespaces).lowercased()
        let rest = convs.filter { $0.currentState == "off" && !$0.isNew }
        VStack(spacing: 0) {
            if sources.isEmpty {
                Text("核心进程还没生成白名单").foregroundStyle(.secondary).padding()
            } else {
                HStack {
                    Picker("", selection: Binding(get: { current }, set: { source = $0; query = ""; showAll = false })) {
                        ForEach(sources, id: \.self) { s in
                            let n = (model.lists[s] ?? []).filter { $0.currentState != "off" }.count
                            Text("\(sourceLabels[s] ?? s)（\(n)）").tag(s)
                        }
                    }.labelsHidden().fixedSize()
                    TextField("搜会话名", text: $query).textFieldStyle(.roundedBorder)
                }
                .padding(.horizontal, 14).padding(.top, 8)
                HStack(spacing: 14) {
                    Toggle("新发现的默认全部采", isOn: Binding(
                        get: { model.settings?.default_all_sources?.contains(current) ?? false },
                        set: { model.setDefault(source: current, enable: $0, dm: false) }))
                    if convs.contains(where: { $0.isDM }) {
                        Toggle("新私聊默认全部采", isOn: Binding(
                            get: { model.settings?.default_dm_sources?.contains(current) ?? false },
                            set: { model.setDefault(source: current, enable: $0, dm: true) }))
                    }
                    Spacer()
                }
                .toggleStyle(.checkbox).font(.caption).padding(.horizontal, 14).padding(.vertical, 6)
                Divider()
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 2) {
                        if !q.isEmpty {
                            let hits = convs.filter { $0.name.lowercased().contains(q) }
                            SectionTitle("搜到 \(hits.count) 个")
                            ForEach(hits.prefix(200)) { row($0) }
                        } else {
                            SectionTitle("已选 \(selected.count) 个")
                            if selected.isEmpty { Text("还没有勾选的会话").font(.caption).foregroundStyle(.secondary) }
                            ForEach(selected) { row($0) }
                            if !news.isEmpty {
                                SectionTitle("新发现 \(news.count) 个（最近 7 天）")
                                ForEach(news) { row($0) }
                            }
                            if !rest.isEmpty {
                                HStack {
                                    SectionTitle("没采的 \(rest.count) 个")
                                    Button(showAll ? "收起" : "展开") { showAll.toggle() }.buttonStyle(.link).font(.caption)
                                        .padding(.top, 6)
                                }
                                if showAll { ForEach(rest.prefix(300)) { row($0) } }
                            }
                        }
                    }
                    .padding(.horizontal, 14).padding(.vertical, 6)
                }
                Divider()
                Text("没勾选的会话内容不写盘。「与我相关」只收私聊、我发的、@我 的和我参与的 thread。")
                    .font(.caption).foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, alignment: .leading).padding(.horizontal, 14).padding(.vertical, 6)
            }
        }
    }

    func row(_ c: Conversation) -> some View {
        HStack(spacing: 8) {
            Text(c.name).lineLimit(1)
            if c.eventCount > 0 { Text("\(c.eventCount) 条").font(.caption).foregroundStyle(.secondary) }
            Spacer()
            Menu(stateLabels[c.currentState] ?? c.currentState) {
                ForEach(["all", "related", "off"], id: \.self) { state in
                    Button((c.currentState == state ? "✓ " : "    ") + (stateLabels[state] ?? state)) {
                        model.setState(source: current, conv: c, state: state)
                    }
                }
            }
            .fixedSize()
        }
        .padding(.vertical, 1)
    }
}

struct SettingsTab: View {
    @ObservedObject var model: Model
    @State private var modelName = ""
    @State private var key = ""

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 8) {
                SectionTitle("数据源（关掉即停用，已采数据保留）")
                Card {
                    ForEach(model.status?.sources ?? []) { s in
                        Toggle(s.label, isOn: Binding(
                            get: { !(model.settings?.disabled_sources ?? []).contains(s.name) },
                            set: { model.run(["source", s.name, $0 ? "on" : "off"]) }))
                    }
                }
                SectionTitle("归类用的大模型")
                Card {
                    Toggle("每小时自动归类（哪些消息属于哪个 ticket、哪些已经回复）", isOn: Binding(
                        get: { model.settings?.summary_enabled ?? true },
                        set: { model.run(["setting", "summary", $0 ? "on" : "off"]) }))
                    Picker("来源", selection: Binding(
                        get: { model.provider },
                        set: { model.run(["setting", "llm_provider", $0]); modelName = "" })) {
                        ForEach(providerLabels, id: \.0) { Text($0.1).tag($0.0) }
                        if !providerLabels.contains(where: { $0.0 == model.provider }) {
                            Text(model.provider).tag(model.provider)
                        }
                    }
                    HStack {
                        TextField("模型名（留空 = 默认 \(model.status?.llm?.model ?? "")）", text: $modelName)
                            .textFieldStyle(.roundedBorder)
                        Button("保存") {
                            let name = modelName.trimmingCharacters(in: .whitespaces)
                            model.run(["setting", "llm_model", name.isEmpty ? "default" : name])
                        }
                    }
                    if model.provider == "deepseek" {
                        HStack {
                            SecureField(model.deepseekKey == true ? "key 已保存在钥匙串，填新的可替换" : "DeepSeek API key",
                                        text: $key).textFieldStyle(.roundedBorder)
                            Button("保存") { model.saveKey(key.trimmingCharacters(in: .whitespaces)); key = "" }
                                .disabled(key.trimmingCharacters(in: .whitespaces).isEmpty)
                            if model.deepseekKey == true { Button("删除") { model.clearKey() } }
                        }
                        Text("key 存在系统钥匙串里，不写进配置文件。").font(.caption).foregroundStyle(.secondary)
                    }
                    if model.provider == "copilot" {
                        Text("用本机 Copilot CLI 的登录（或 gh 的登录）。模型名在 Copilot 里用 /model 查。")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    HStack {
                        Button("测试连接") { model.testLLM() }.disabled(model.llmBusy)
                        Text(model.llmResult).font(.caption).lineLimit(2)
                            .foregroundStyle(model.llmResult.hasPrefix("失败") ? Color.red : Color.secondary)
                    }
                    Divider()
                    LLMProgress(model: model)
                    Text("归类会把每小时的 Slack、Jira 和 agent session 提问发给所选的模型；QQ 和录音不发。")
                        .font(.caption).foregroundStyle(.secondary)
                }
                SectionTitle("其他")
                Card {
                    Toggle("系统通知（采集停了、插件反复崩溃时提醒）", isOn: Binding(
                        get: { model.settings?.notifications ?? true },
                        set: { model.run(["setting", "notifications", $0 ? "on" : "off"]) }))
                }
                HStack {
                    Spacer()
                    Button("退出菜单栏") { NSApp.terminate(nil) }
                }
                .padding(.top, 4)
            }
            .padding(.horizontal, 14).padding(.vertical, 8)
        }
        .onAppear {
            modelName = model.settings?.llm_model ?? ""
            model.checkKey()
        }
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
        if model.tab == .unread { model.loadUnread(refresh: true) }
        popover.show(relativeTo: button.bounds, of: button, preferredEdge: .minY)
        NSApp.activate(ignoringOtherApps: true)            // 不激活的话面板里的输入框打不了字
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
        guard let color else { return base }   // 正常时保持模板图，跟随深浅色菜单栏
        let img = base?.withSymbolConfiguration(.init(paletteColors: [color]))
        img?.isTemplate = false
        return img
    }
}

/// --render <页> <out.png>：把某一页画成图片（改界面时自己看效果用），不出现在菜单栏
func renderTab(_ name: String, to path: String) {
    let tabs: [String: Tab] = ["status": .status, "unread": .unread, "whitelist": .whitelist, "settings": .settings]
    let model = Model()
    model.refresh()
    model.tab = tabs[name] ?? .status
    if model.tab == .unread { model.loadUnread(refresh: false) }
    let host = NSHostingView(rootView: Panel(model: model))
    host.frame = NSRect(x: 0, y: 0, width: 440, height: 580)
    let window = NSWindow(contentRect: host.frame, styleMask: [.borderless], backing: .buffered, defer: false)
    window.contentView = host
    RunLoop.main.run(until: Date().addingTimeInterval(3.0))      // 等布局和 memlog 命令返回
    host.layoutSubtreeIfNeeded()
    guard let rep = host.bitmapImageRepForCachingDisplay(in: host.bounds) else { exit(1) }
    host.cacheDisplay(in: host.bounds, to: rep)
    guard let png = rep.representation(using: .png, properties: [:]) else { exit(1) }
    try? png.write(to: URL(fileURLWithPath: path))
}

let app = NSApplication.shared
let cliArgs = CommandLine.arguments
if let i = cliArgs.firstIndex(of: "--render"), i + 2 < cliArgs.count {
    app.setActivationPolicy(.prohibited)
    renderTab(cliArgs[i + 1], to: cliArgs[i + 2])
    exit(0)
}
let delegate = MenuBar()
app.delegate = delegate
app.setActivationPolicy(.accessory)   // 不出现在 Dock
app.run()
