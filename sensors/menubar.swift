// memlog 菜单栏：各源状态、暂停 / 恢复全部采集、快捷入口、最近提醒。
// 只读 state/status.json、state/alerts.jsonl，暂停时写 / 删 state/pause.json；真正的暂停由核心进程执行。
import AppKit
import Foundation

let env = ProcessInfo.processInfo.environment
let home = env["MEMLOG_HOME"] ?? NSHomeDirectory() + "/Library/Application Support/memlog"
let vault = env["MEMLOG_VAULT"] ?? NSHomeDirectory() + "/memlog-vault"
let stateDir = home + "/state"
// 本程序在 {repo}/bin/ 下，命令行在 {repo}/.venv/bin/memlog
let memlogCLI = URL(fileURLWithPath: CommandLine.arguments[0]).resolvingSymlinksInPath()
    .deletingLastPathComponent().deletingLastPathComponent().appendingPathComponent(".venv/bin/memlog").path
let sourceLabels = ["qq": "QQ", "qqdb": "QQ（本地库）", "wechat": "微信", "slack": "Slack",
                    "jira": "Jira", "claude-session": "agent session"]
let statusStaleAfter: TimeInterval = 300   // status.json 超过 5 分钟没更新：核心进程大概没在跑

struct Source: Decodable {
    let name: String; let ok: Bool; let last: String?; let today: Int; let error: String?
    let enabled: Bool?        // 菜单栏停用的源为 false；旧版核心没有这个字段
    var isEnabled: Bool { enabled ?? true }
}
/// settings.json：菜单栏「设置」里的开关，由 memlog source / memlog setting 写入，这里只读
struct Settings: Decodable {
    let disabled_sources: [String]?
    let notifications: Bool?
    let summary_enabled: Bool?
    let daily_at: String?
    let default_all_sources: [String]?
    let default_dm_sources: [String]?
}
let dailyChoices = ["07:00", "07:30", "08:00", "09:00"]
struct Paused: Decodable { let since: String; let until: String? }
struct Status: Decodable { let updated: String; let paused: Paused?; let sources: [Source]; let pending_people: Int? }
struct Alert: Decodable { let ts: String; let message: String }
struct Conversation: Decodable {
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

final class MenuBar: NSObject, NSApplicationDelegate {
    let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    var timer: Timer?

    func applicationDidFinishLaunching(_ notification: Notification) {
        refresh()
        timer = Timer.scheduledTimer(withTimeInterval: 10, repeats: true) { [weak self] _ in self?.refresh() }
    }

    /// 直接读 pause.json，点了暂停立刻生效，不用等核心进程下一次写 status.json
    func currentPause() -> Paused? {
        guard let p = readJSON(stateDir + "/pause.json", as: Paused.self) else { return nil }
        if let until = parseDate(p.until), until <= Date() { return nil }   // 已到期，核心进程会删掉文件
        return p
    }

    func refresh() {
        let status = readJSON(stateDir + "/status.json", as: Status.self)
        let coreDown = status == nil || Date().timeIntervalSince(parseDate(status?.updated) ?? .distantPast) > statusStaleAfter
        let bad = status?.sources.filter { $0.isEnabled && !$0.ok } ?? []
        let paused = currentPause()

        if let button = item.button {
            let color: NSColor? = paused != nil ? .systemOrange : (coreDown || !bad.isEmpty) ? .systemRed : nil
            button.image = icon(color)
            if paused != nil {
                if let until = parseDate(paused?.until) {
                    button.title = " \(max(1, Int(until.timeIntervalSinceNow / 60)))m"
                } else {
                    button.title = " ∞"
                }
            } else {
                button.title = ""
            }
        }
        item.menu = buildMenu(status: status, coreDown: coreDown, bad: bad, paused: paused)
    }

    /// 菜单栏会忽略 contentTintColor、把模板图统一画成黑 / 白，要变色只能画成非模板的彩色图
    func icon(_ color: NSColor?) -> NSImage? {
        let base = NSImage(systemSymbolName: "tray.full", accessibilityDescription: "memlog")
        guard let color else { return base }   // 正常时保持模板图，跟随深浅色菜单栏
        let img = base?.withSymbolConfiguration(.init(paletteColors: [color]))
        img?.isTemplate = false
        return img
    }

    func buildMenu(status: Status?, coreDown: Bool, bad: [Source], paused: Paused?) -> NSMenu {
        let menu = NSMenu()
        menu.autoenablesItems = false   // 否则有 action 的项一律可点，「今日日报」不存在时也不会置灰
        let title: String
        if let paused {
            title = "memlog · 暂停中（至 \(paused.until == nil ? "手动恢复" : hhmm(parseDate(paused.until)))）"
        } else if coreDown {
            title = "memlog · 核心进程未运行"
        } else {
            title = bad.isEmpty ? "memlog · 正常" : "memlog · \(bad.count) 个源异常"
        }
        let lists = whitelistLists()
        let newCount = lists.values.flatMap { $0 }.filter { $0.isNew }.count
        menu.addItem(info(newCount > 0 ? "\(title) · \(newCount) 个新发现" : title))
        if let n = status?.pending_people, n > 0 {   // 不推送，只在这里显示；确认在 agent 里用 list_people / link_person
            menu.addItem(info("\(n) 个账号待确认是谁（问 agent：list_people）"))
        }
        menu.addItem(.separator())

        for s in status?.sources ?? [] {
            let color: NSColor = !s.isEnabled ? .tertiaryLabelColor : s.ok ? .systemGreen : .systemRed
            let dot = NSAttributedString(string: s.isEnabled ? "● " : "○ ", attributes: [.foregroundColor: color])
            let text = NSMutableAttributedString(attributedString: dot)
            var line = s.isEnabled ? "\(s.name) · \(hhmm(parseDate(s.last))) · 今日 \(s.today)" : "\(s.name) · 已停用"
            if !s.ok, let err = s.error, !err.isEmpty { line += "  ⚠ \(err.prefix(40))" }
            text.append(NSAttributedString(string: line))
            let row = NSMenuItem(title: line, action: nil, keyEquivalent: "")
            row.attributedTitle = text
            menu.addItem(row)
        }
        menu.addItem(.separator())

        if paused != nil {
            menu.addItem(action("恢复采集", #selector(resume)))
        } else {
            let sub = NSMenu()
            sub.addItem(action("15 分钟", #selector(pause15)))
            sub.addItem(action("1 小时", #selector(pause60)))
            sub.addItem(action("直到手动恢复", #selector(pauseForever)))
            let parent = NSMenuItem(title: "暂停全部采集", action: nil, keyEquivalent: "")
            parent.submenu = sub
            menu.addItem(parent)
        }
        menu.addItem(.separator())

        menu.addItem(whitelistMenu(lists: lists))
        menu.addItem(settingsMenu(sources: status?.sources ?? []))
        menu.addItem(action("打开状态页", #selector(openStatus)))
        let journal = action("打开今日日报", #selector(openJournal))
        journal.isEnabled = FileManager.default.fileExists(atPath: journalPath())   // M3 之后才有日报
        menu.addItem(journal)

        let alerts = recentAlerts()
        let alertMenu = NSMenu()
        if alerts.isEmpty { alertMenu.addItem(info("没有提醒")) }
        for a in alerts { alertMenu.addItem(info("\(hhmm(parseDate(a.ts)))  \(a.message)")) }
        let alertParent = NSMenuItem(title: "最近提醒", action: nil, keyEquivalent: "")
        alertParent.submenu = alertMenu
        menu.addItem(alertParent)

        menu.addItem(.separator())
        menu.addItem(action("退出菜单栏", #selector(quit)))
        return menu
    }

    func info(_ title: String) -> NSMenuItem {
        let i = NSMenuItem(title: title, action: nil, keyEquivalent: "")
        i.isEnabled = false
        return i
    }

    func action(_ title: String, _ selector: Selector) -> NSMenuItem {
        let i = NSMenuItem(title: title, action: selector, keyEquivalent: "")
        i.target = self
        return i
    }

    func whitelistLists() -> [String: [Conversation]] {
        readJSON(stateDir + "/whitelist.json", as: [String: [Conversation]].self) ?? [:]
    }

    /// 白名单：每个来源一个子菜单，只放「已选」和「新发现」两段；三档：不采 / 全部 / 与我相关
    func whitelistMenu(lists: [String: [Conversation]]) -> NSMenuItem {
        let sub = NSMenu()
        sub.autoenablesItems = false
        let settings = readJSON(home + "/settings.json", as: Settings.self)
        let defaultAll = Set(settings?.default_all_sources ?? [])
        let defaultDM = Set(settings?.default_dm_sources ?? [])
        for source in lists.keys.sorted() {
            let convs = lists[source] ?? []
            let selected = convs.filter { $0.currentState != "off" }
            let news = convs.filter { $0.isNew }
            let sourceMenu = NSMenu()
            sourceMenu.autoenablesItems = false
            // 新发现的单元默认全部采集（如 agent session）；打开时可选择是否把现有「不采」的也改掉
            let on = defaultAll.contains(source)
            let toggle = action("新发现的默认全部采集", #selector(toggleDefaultAll(_:)))
            toggle.state = on ? .on : .off
            toggle.representedObject = ["source": source, "enable": !on,
                                        "off": convs.filter { $0.currentState == "off" }.count] as [String: Any]
            sourceMenu.addItem(toggle)
            // 只对私聊：新发现的私聊默认全部采集（如 QQ），群仍默认不采；来源里有私聊才显示
            let dms = convs.filter { $0.isDM }
            if !dms.isEmpty {
                let dmOn = defaultDM.contains(source)
                let dmToggle = action("新发现的私聊默认全部采集", #selector(toggleDefaultAll(_:)))
                dmToggle.state = dmOn ? .on : .off
                dmToggle.representedObject = ["source": source, "enable": !dmOn, "dm": true,
                                              "off": dms.filter { $0.currentState == "off" }.count] as [String: Any]
                sourceMenu.addItem(dmToggle)
            }
            sourceMenu.addItem(.separator())
            if selected.isEmpty {
                sourceMenu.addItem(info("还没有勾选的会话"))
            } else {
                sourceMenu.addItem(info("已选"))
                for c in selected.prefix(15) { sourceMenu.addItem(conversationItem(source, c)) }
                if selected.count > 15 {
                    sourceMenu.addItem(info("…还有 \(selected.count - 15) 个已选，见白名单文件"))
                }
            }
            if !news.isEmpty {
                sourceMenu.addItem(.separator())
                sourceMenu.addItem(info("新发现（最近 7 天）"))
                for c in news.prefix(10) { sourceMenu.addItem(conversationItem(source, c)) }
                if news.count > 10 {
                    sourceMenu.addItem(info("…还有 \(news.count - 10) 个新发现，见白名单文件"))
                }
            }
            sourceMenu.addItem(.separator())
            sourceMenu.addItem(info("其余会话用「用编辑器打开白名单文件…」管理"))
            sourceMenu.addItem(action("用编辑器打开白名单文件…", #selector(openWhitelist)))
            let label = sourceLabels[source] ?? source
            let parent = NSMenuItem(title: "\(label)（已选 \(selected.count) / 共 \(convs.count)）",
                                    action: nil, keyEquivalent: "")
            parent.submenu = sourceMenu
            sub.addItem(parent)
        }
        if lists.isEmpty {
            sub.addItem(info("核心进程还没生成白名单"))
            sub.addItem(.separator())
        }
        sub.addItem(info("默认不采（各来源可改为新发现的默认全部 / 私聊默认全部）；未勾选的会话内容不写盘"))
        sub.addItem(action("用编辑器打开白名单文件…", #selector(openWhitelist)))
        let parent = NSMenuItem(title: "采集白名单", action: nil, keyEquivalent: "")
        parent.submenu = sub
        return parent
    }

    func conversationItem(_ source: String, _ c: Conversation) -> NSMenuItem {
        let sub = NSMenu()
        sub.autoenablesItems = false
        for state in ["off", "all", "related"] {
            let label = ["off": "不采", "all": "全部", "related": "与我相关"][state]!
            let i = action(label, #selector(setConversationState(_:)))
            i.state = c.currentState == state ? .on : .off
            i.representedObject = ["source": source, "id": c.id, "state": state,
                                   "current": c.currentState, "events": c.eventCount]
            sub.addItem(i)
        }
        let item = NSMenuItem(title: c.name, action: nil, keyEquivalent: "")
        item.submenu = sub
        return item
    }

    @objc func toggleDefaultAll(_ sender: NSMenuItem) {
        guard let d = sender.representedObject as? [String: Any], let source = d["source"] as? String,
              let enable = d["enable"] as? Bool else { return }
        let dm = d["dm"] as? Bool ?? false
        let unit = dm ? "私聊" : "单元"
        var args = ["whitelist-default", source, enable ? "on" : "off"]
        if dm { args.append("--dm") }
        let off = d["off"] as? Int ?? 0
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
        runMemlog(args)
    }

    @objc func setConversationState(_ sender: NSMenuItem) {
        guard let d = sender.representedObject as? [String: Any],
              let source = d["source"] as? String, let id = d["id"] as? String,
              let state = d["state"] as? String else { return }
        let current = d["current"] as? String ?? "off"
        let events = d["events"] as? Int ?? 0
        var args = ["whitelist", source, id, state]
        if state == "off" && current != "off" {
            let a = NSAlert()
            a.messageText = "停止采集「\(id)」？"
            a.informativeText = "已采集 \(events) 条历史。"
            a.addButton(withTitle: "只停止采集")
            a.addButton(withTitle: "同时删除 \(events) 条历史")
            a.addButton(withTitle: "取消")
            let r = a.runModal()
            if r == .alertThirdButtonReturn { return }               // 取消
            if r == .alertSecondButtonReturn { args.append("--purge") } // 同时删除
        }
        runMemlog(args)
    }

    /// 设置：数据源开关、系统通知、自动总结、日报时间。改动经 memlog 命令写 settings.json，核心进程几秒内生效
    func settingsMenu(sources: [Source]) -> NSMenuItem {
        let s = readJSON(home + "/settings.json", as: Settings.self)
        let disabled = Set(s?.disabled_sources ?? [])
        let sub = NSMenu()
        sub.autoenablesItems = false
        sub.addItem(info("数据源（取消勾选即停用，已采数据保留）"))
        for src in sources {
            let on = !disabled.contains(src.name)
            let i = action(sourceLabels[src.name] ?? src.name, #selector(runSetting(_:)))
            i.state = on ? .on : .off
            i.indentationLevel = 1
            i.representedObject = ["source", src.name, on ? "off" : "on"]
            sub.addItem(i)
        }
        sub.addItem(.separator())
        let notify = s?.notifications ?? true
        let n = action("系统通知", #selector(runSetting(_:)))
        n.state = notify ? .on : .off
        n.representedObject = ["setting", "notifications", notify ? "off" : "on"]
        sub.addItem(n)
        let summary = s?.summary_enabled ?? true
        let m = action("自动总结（小时摘要 / 日报）", #selector(runSetting(_:)))
        m.state = summary ? .on : .off
        m.representedObject = ["setting", "summary", summary ? "off" : "on"]
        sub.addItem(m)
        let current = s?.daily_at ?? "07:30"
        let times = NSMenu()
        times.autoenablesItems = false
        for t in dailyChoices {
            let i = action(t, #selector(runSetting(_:)))
            i.state = t == current ? .on : .off
            i.representedObject = ["setting", "daily_at", t]
            times.addItem(i)
        }
        let timesParent = NSMenuItem(title: "日报生成时间（\(current)）", action: nil, keyEquivalent: "")
        timesParent.submenu = times
        sub.addItem(timesParent)
        let parent = NSMenuItem(title: "设置", action: nil, keyEquivalent: "")
        parent.submenu = sub
        return parent
    }

    @objc func runSetting(_ sender: NSMenuItem) {
        guard let args = sender.representedObject as? [String] else { return }
        runMemlog(args)
    }

    func runMemlog(_ args: [String]) {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: memlogCLI)
        p.arguments = args
        p.terminationHandler = { [weak self] proc in
            DispatchQueue.main.async {
                if proc.terminationStatus != 0 {
                    self?.showError("memlog \(args.joined(separator: " ")) 失败（exit \(proc.terminationStatus)）")
                }
                self?.refresh()
            }
        }
        do { try p.run() } catch { showError("找不到 memlog 命令：\(memlogCLI)") }
    }

    func showError(_ message: String) {
        let a = NSAlert()
        a.messageText = "memlog"
        a.informativeText = message
        a.runModal()
    }

    func recentAlerts() -> [Alert] {
        guard let text = try? String(contentsOfFile: stateDir + "/alerts.jsonl", encoding: .utf8) else { return [] }
        let decoder = JSONDecoder()
        return text.split(separator: "\n").suffix(10).reversed().compactMap {
            try? decoder.decode(Alert.self, from: Data($0.utf8))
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

    @objc func pause15() { pause(minutes: 15) }
    @objc func pause60() { pause(minutes: 60) }
    @objc func pauseForever() { pause(minutes: nil) }
    @objc func resume() {
        try? FileManager.default.removeItem(atPath: stateDir + "/pause.json")
        refresh()
    }

    // ---- 快捷入口：库在 Obsidian 里注册过就用 Obsidian，否则用系统默认程序（未注册时 obsidian:// 会报错）----
    func obsidianHasVault() -> Bool {
        struct Config: Decodable { struct Vault: Decodable { let path: String }; let vaults: [String: Vault] }
        let cfg = readJSON(NSHomeDirectory() + "/Library/Application Support/obsidian/obsidian.json", as: Config.self)
        return cfg?.vaults.values.contains { vault == $0.path || vault.hasPrefix($0.path + "/") } ?? false
    }

    func openInObsidian(_ path: String) {
        var c = URLComponents(string: "obsidian://open")!
        c.queryItems = [URLQueryItem(name: "path", value: path)]
        if obsidianHasVault(), let url = c.url {
            NSWorkspace.shared.open(url)
        } else {
            NSWorkspace.shared.open(URL(fileURLWithPath: path))
        }
    }

    func journalPath() -> String {
        let f = DateFormatter()
        f.dateFormat = "yyyy-MM-dd"
        return vault + "/Journal/\(f.string(from: Date())).md"
    }

    @objc func openWhitelist() { openInObsidian(vault + "/memlog/白名单.md") }
    @objc func openStatus() { openInObsidian(vault + "/memlog/状态.md") }
    @objc func openJournal() { openInObsidian(journalPath()) }
    @objc func quit() { NSApp.terminate(nil) }
}

let app = NSApplication.shared
let delegate = MenuBar()
app.delegate = delegate
app.setActivationPolicy(.accessory)   // 不出现在 Dock
app.run()
