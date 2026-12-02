import AppKit
import SwiftUI
import UniformTypeIdentifiers

private enum JobState { case waiting, running, done, failed, cancelled }

private struct VideoJob: Identifiable {
    let id = UUID()
    let source: URL
    let language: String
    let selectable: Bool
    let soundLabels: Bool
    var state = JobState.waiting
    var stage = "等待处理"
    var detail = ""
    var fraction = 0.0
    var output: URL?
}

@MainActor
private final class Studio: ObservableObject {
    static let languages = [("Japanese", "日语"), ("English", "英语"), ("Korean", "韩语"),
                            ("French", "法语"), ("German", "德语"), ("Spanish", "西班牙语"),
                            ("Italian", "意大利语"), ("Portuguese", "葡萄牙语"), ("Russian", "俄语")]
    @Published var language = UserDefaults.standard.string(forKey: "sourceLanguage") ?? "Japanese" {
        didSet { UserDefaults.standard.set(language, forKey: "sourceLanguage") }
    }
    @Published var selectable = UserDefaults.standard.object(forKey: "selectableSubtitles") as? Bool ?? true {
        didSet { UserDefaults.standard.set(selectable, forKey: "selectableSubtitles") }
    }
    @Published var soundLabels = UserDefaults.standard.object(forKey: "soundLabels") as? Bool ?? true {
        didSet { UserDefaults.standard.set(soundLabels, forKey: "soundLabels") }
    }
    @Published var jobs = [VideoJob]()
    private var worker: Process?
    private var reviewChild: Process?
    private var reviewKey: [String]?
    private var reviewURL: URL?
    @Published var review: ReviewPane?
    private(set) var reviewBusy = false
    @Published var reviewError = ""
    private var current: UUID?
    var busy: Bool { current != nil || reviewBusy }

    func pick() {
        let panel = NSOpenPanel()
        let extensions = ["mkv", "webm", "avi", "ts", "mts", "m2ts", "m4v", "flv"]
        panel.allowedContentTypes = [.movie, .video] + extensions.compactMap { UTType(filenameExtension: $0) }
        panel.allowsMultipleSelection = true
        panel.prompt = "添加视频"
        if panel.runModal() == .OK { add(panel.urls) }
    }

    func add(_ urls: [URL], retrying previous: VideoJob? = nil) {
        for url in urls where url.isFileURL {
            let path = url.standardizedFileURL
            guard !jobs.contains(where: { $0.source == path && ($0.state == .waiting || $0.state == .running) }) else { continue }
            jobs.append(VideoJob(source: path, language: previous?.language ?? language,
                                 selectable: previous?.selectable ?? selectable,
                                 soundLabels: previous?.soundLabels ?? soundLabels))
        }
        runNext()
    }

    func cancel(_ id: UUID) {
        guard let index = jobs.firstIndex(where: { $0.id == id }) else { return }
        if jobs[index].state == .waiting {
            jobs[index].state = .cancelled
            jobs[index].stage = "已取消"
        } else if current == id {
            jobs[index].stage = "正在取消"
            stopWorker()
        }
    }

    func stopWorker() {
        guard let child = worker, child.isRunning else { return }
        let pid = child.processIdentifier
        if getpgid(pid) == pid { _ = kill(-pid, SIGTERM) }
        else { child.terminate() }
    }

    private func arguments(_ job: VideoJob, _ resources: URL) -> [String] {
        return ["-B", resources.appendingPathComponent("Engine/worker.py").path,
                           job.source.path, "--language", job.language,
                           "--subtitle-mode", job.selectable ? "selectable" : "burned"]
                           + (job.soundLabels ? [] : ["--no-sound-labels"])
    }

    func closeEditor() {
        if let child = reviewChild, child.isRunning { child.terminate() }
        reviewChild = nil
        reviewKey = nil
        reviewURL = nil
        reviewBusy = false
    }

    func edit(_ job: VideoJob? = nil) {
        guard let resources = Bundle.main.resourceURL else { return }
        let saved = UserDefaults.standard
        let last = saved.url(forKey: "reviewSource").map {
            VideoJob(source: $0, language: saved.string(forKey: "reviewLanguage") ?? "Japanese",
                     selectable: saved.bool(forKey: "reviewSelectable"), soundLabels: saved.bool(forKey: "reviewSounds"))
        }
        guard let choice = job ?? last else { return }
        let args = arguments(choice, resources) + ["--editor"]
        if reviewKey == args, let url = reviewURL, reviewChild?.isRunning == true {
            review = ReviewPane(url: url)
            return
        }
        if reviewBusy { reviewError = "上一部影片正在校对页导出，完成后可以切换。"; return }
        closeEditor()
        let child = Process(), pipe = Pipe()
        configureEngine(child, resources, args)
        child.standardOutput = pipe
        child.standardError = FileHandle.nullDevice
        reviewChild = child
        reviewKey = args
        reviewError = ""
        do { try child.run() }
        catch { reviewError = error.localizedDescription; return }
        try? pipe.fileHandleForWriting.close()
        Task {
            do {
                for try await line in pipe.fileHandleForReading.bytes.lines {
                    guard reviewChild === child, let data = line.data(using: .utf8),
                          let event = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { continue }
                    if let busy = event["review_busy"] as? Bool { reviewBusy = busy }
                    if let text = event["editor_url"] as? String, let url = URL(string: text),
                       url.scheme == "http", url.host == "127.0.0.1" {
                        reviewURL = url
                        review = ReviewPane(url: url)
                    }
                    if let error = event["error"] as? String { reviewError = error }
                }
            } catch { if reviewChild === child { reviewError = error.localizedDescription } }
            if reviewChild === child { reviewBusy = false }
            try? pipe.fileHandleForReading.close()
        }
    }

    private func runNext() {
        guard current == nil, let index = jobs.firstIndex(where: { $0.state == .waiting }),
              let resources = Bundle.main.resourceURL else { return }
        let job = jobs[index]
        current = job.id
        jobs[index].state = .running
        jobs[index].stage = "准备处理"
        let child = Process()
        let pipe = Pipe()
        let args = arguments(job, resources)
        configureEngine(child, resources, args)
        child.standardOutput = pipe
        child.standardError = pipe
        worker = child
        do {
            try child.run()
        } catch {
            finish(index, .failed, "无法启动处理程序", error.localizedDescription)
            return
        }
        try? pipe.fileHandleForWriting.close()
        Task {
            var lastDetail = ""
            var errorMessage: String?
            var result: URL?
            var cueCount = 0
            var soundCount = 0
            var reviews = 0
            do {
                for try await line in pipe.fileHandleForReading.bytes.lines {
                    guard let data = line.data(using: .utf8),
                          let event = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                        if !line.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty { lastDetail = String(line.prefix(500)) }
                        continue
                    }
                    if let error = event["error"] as? String { errorMessage = error }
                    if let output = event["output"] as? String {
                        result = URL(fileURLWithPath: output)
                        cueCount = event["count"] as? Int ?? 0
                        soundCount = event["sounds"] as? Int ?? 0
                        reviews = event["reviews"] as? Int ?? 0
                    }
                    if let stage = event["stage"] as? String, jobs[index].stage != "正在取消" {
                        jobs[index].stage = stage
                        jobs[index].fraction = event["fraction"] as? Double ?? jobs[index].fraction
                        jobs[index].detail = event["detail"] as? String ?? ""
                    }
                }
            } catch { lastDetail = error.localizedDescription }
            // EOF follows the worker's final event even if its exit callback arrives first.
            await Task.detached { child.waitUntilExit() }.value
            try? pipe.fileHandleForReading.close()
            if let result, child.terminationStatus == 0 {
                jobs[index].output = result
                let saved = UserDefaults.standard
                saved.set(job.source, forKey: "reviewSource")
                saved.set(job.language, forKey: "reviewLanguage")
                saved.set(job.selectable, forKey: "reviewSelectable")
                saved.set(job.soundLabels, forKey: "reviewSounds")
                let note = reviews > 0 ? "，其中 \(reviews) 条待核对" : ""
                let summary = cueCount == 0 ? "可直接观看原片\(note)" :
                    "已生成 \(cueCount - soundCount) 条对白字幕、\(soundCount) 条声音标注\(note)"
                finish(index, .done, summary, result.lastPathComponent)
            } else if jobs[index].stage == "正在取消" || child.terminationStatus == 130 {
                finish(index, .cancelled, "已取消", "")
            } else {
                finish(index, .failed, "处理失败", errorMessage ?? (lastDetail.isEmpty ? "处理程序意外结束，可点重试。" : lastDetail))
            }
        }
    }

    private func finish(_ index: Int, _ state: JobState, _ stage: String, _ detail: String) {
        jobs[index].state = state
        jobs[index].stage = stage
        jobs[index].detail = detail
        current = nil
        worker = nil
        runNext()
    }
}

private struct StudioView: View {
    @ObservedObject var studio: Studio
    @State private var selected: UUID?
    private var film: VideoJob? {
        studio.jobs.first(where: { $0.id == selected }) ?? studio.jobs.first(where: { $0.state == .running }) ?? studio.jobs.last
    }

    var body: some View {
        if let review = studio.review {
            VStack(spacing: 0) {
                HStack {
                    Button("← 返回影片") {
                        review.confirmLeave { allowed in if allowed { studio.review = nil } }
                    }
                    Spacer()
                }.padding(.horizontal, 12).padding(.vertical, 5)
                ReviewBrowser(pane: review)
            }.background(Night.base).preferredColorScheme(.dark)
        } else {
            mainPane
        }
    }

    private var mainPane: some View {
        VStack(spacing: 0) {
            HStack(spacing: 9) {
                Image(systemName: "waveform").font(.system(size: 16, weight: .medium))
                    .foregroundStyle(Night.onButton).frame(width: 27, height: 27).background(Night.button, in: RoundedRectangle(cornerRadius: 7))
                Text("听译字幕").font(.system(size: 17, weight: .semibold))
                Spacer()
                Text("●  模型就绪").font(.callout).foregroundStyle(Night.sub)
            }.padding(.horizontal, 22).padding(.vertical, 12)
            Rectangle().fill(Night.border).frame(height: 1)
            GeometryReader { proxy in
                let narrow = proxy.size.width < 730
                let panes = narrow ? AnyLayout(VStackLayout(spacing: 0)) : AnyLayout(HStackLayout(spacing: 0))
                panes {
                    NightMonitor(source: film?.source, language: film?.language ?? studio.language,
                                 pick: studio.pick, add: { studio.add($0) })
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                    Rectangle().fill(Night.border).frame(width: narrow ? nil : 1, height: narrow ? 1 : nil)
                    ScrollView {
                        VStack(alignment: .leading, spacing: 16) {
                            if let job = film {
                                Text(job.state == .done ? "字幕已生成" : "任务进度").font(.title2.weight(.semibold))
                                Text(job.stage).font(.headline)
                                if job.state == .running { ProgressView(value: job.fraction).tint(Night.button) }
                                if !job.detail.isEmpty {
                                    Text(job.detail).foregroundStyle(job.state == .failed ? Night.warning : Night.sub)
                                        .font(.callout).textSelection(.enabled)
                                }
                                jobActions(job)
                                if studio.jobs.count > 1 {
                                    DisclosureGroup("影片队列（\(studio.jobs.count)）") {
                                        VStack(alignment: .leading, spacing: 8) {
                                            ForEach(studio.jobs) { item in
                                                Button { selected = item.id } label: {
                                                    HStack {
                                                        Text(item.source.lastPathComponent).lineLimit(1).truncationMode(.middle)
                                                        Spacer(); Text(stateLabel(item)).font(.caption).foregroundStyle(Night.sub)
                                                    }.contentShape(Rectangle())
                                                }.buttonStyle(.plain)
                                            }
                                        }.padding(.top, 6)
                                    }
                                }
                                Divider()
                                DisclosureGroup("下一部影片的设置") { settings.padding(.top, 8) }
                            } else {
                                Text("影片设置").font(.title2.weight(.semibold))
                                settings
                                if UserDefaults.standard.url(forKey: "reviewSource") != nil {
                                    Button("校对上次字幕…") { studio.edit() }
                                }
                            }
                            Button(film == nil ? "选择视频…" : "添加视频…") { studio.pick() }
                                .keyboardShortcut("o", modifiers: .command)
                                .buttonStyle(.borderedProminent).tint(Night.button).foregroundStyle(Night.onButton)
                            if !studio.reviewError.isEmpty { Text(studio.reviewError).font(.callout).foregroundStyle(Night.warning) }
                        }.padding(22).frame(maxWidth: .infinity, minHeight: narrow ? 0 : proxy.size.height, alignment: .leading)
                    }.background(Night.panel).frame(width: narrow ? nil : max(315, proxy.size.width * 0.37),
                                                    height: narrow ? proxy.size.height * 0.49 : nil)
                }
            }
            Rectangle().fill(Night.border).frame(height: 1)
            HStack {
                Text((Studio.languages.first { $0.0 == (film?.language ?? studio.language) }?.1 ?? "原声") + "  →  简体中文")
                Spacer()
                Text(((film?.selectable ?? studio.selectable) ? "保留原画质" : "字幕写入画面") +
                     ((film?.soundLabels ?? studio.soundLabels) ? "  ·  声音用括号标注" : ""))
            }.padding(.horizontal, 22).padding(.vertical, 9).font(.caption).foregroundStyle(Night.sub)
        }.foregroundStyle(Night.ink).background(Night.base).tint(Night.button).preferredColorScheme(.dark)
    }

    private var settings: some View {
        VStack(alignment: .leading, spacing: 14) {
            Picker("原声语言", selection: $studio.language) {
                ForEach(Studio.languages, id: \.0) { lang in Text(lang.1).tag(lang.0) }
            }
            Picker("字幕输出", selection: $studio.selectable) {
                Text("保留原画质，可开关字幕").tag(true)
                Text("将字幕写入画面（MP4）").tag(false)
            }
            Toggle("用括号标注无对白时的声音", isOn: $studio.soundLabels)
        }
    }

    private func stateLabel(_ job: VideoJob) -> String {
        switch job.state {
        case .waiting: return "等待"
        case .running: return "处理中"
        case .done: return "已完成"
        case .failed: return "失败"
        case .cancelled: return "已取消"
        }
    }

    @ViewBuilder private func jobActions(_ job: VideoJob) -> some View {
        if let output = job.output {
            HStack {
                Button("校对字幕…") { studio.edit(job) }
                Button("播放成片") { NSWorkspace.shared.open(output) }
                Button { NSWorkspace.shared.activateFileViewerSelecting([output]) } label: { Image(systemName: "folder") }
                    .accessibilityLabel("在访达中显示").help("在访达中显示")
            }
        } else if job.state == .failed || job.state == .cancelled {
            Button("重试") { selected = nil; studio.add([job.source], retrying: job) }
        } else { Button("取消处理") { studio.cancel(job.id) } }
    }
}

@main
@MainActor
final class SubtitleApp: NSObject, NSApplicationDelegate, NSWindowDelegate {
    private let studio = Studio()
    private var window: NSWindow?

    static func main() {
        let delegate = SubtitleApp()
        let app = NSApplication.shared
        app.setActivationPolicy(.regular)
        app.delegate = delegate
        withExtendedLifetime(delegate) { app.run() }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        let mainMenu = NSMenu()
        let appItem = NSMenuItem()
        mainMenu.addItem(appItem)
        let appMenu = NSMenu()
        appItem.submenu = appMenu
        appMenu.addItem(withTitle: "退出听译字幕", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        let fileItem = NSMenuItem()
        mainMenu.addItem(fileItem)
        let fileMenu = NSMenu(title: "文件")
        fileItem.submenu = fileMenu
        let open = fileMenu.addItem(withTitle: "添加视频…", action: #selector(pick), keyEquivalent: "o")
        open.target = self
        fileMenu.addItem(withTitle: "关闭窗口", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        NSApp.mainMenu = mainMenu
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1030, height: 575),
                              styleMask: [.titled, .closable, .miniaturizable, .resizable],
                              backing: .buffered, defer: false)
        window.title = "听译字幕"
        window.appearance = NSAppearance(named: .darkAqua)
        let host = NSHostingView(rootView: StudioView(studio: studio))
        host.sizingOptions = []
        window.contentView = host
        window.minSize = NSSize(width: 560, height: 465)
        window.delegate = self
        window.isReleasedWhenClosed = false
        window.center()
        self.window = window
        showWindow()
    }

    @objc private func pick() { studio.pick() }
    private func showWindow() {
        window?.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }
    func application(_ application: NSApplication, open urls: [URL]) {
        showWindow()
        studio.add(urls)
    }
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showWindow()
        return true
    }
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { !studio.busy }
    func windowShouldClose(_ sender: NSWindow) -> Bool {
        guard let review = studio.review else { return true }
        review.confirmLeave { allowed in
            if allowed { self.studio.review = nil; sender.close() }
        }
        return false
    }
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        if let review = studio.review {
            review.confirmLeave { allowed in
                sender.reply(toApplicationShouldTerminate: allowed && self.canStopExport())
            }
            return .terminateLater
        }
        return canStopExport() ? .terminateNow : .terminateCancel
    }
    private func canStopExport() -> Bool {
        guard studio.reviewBusy else { return true }
        let alert = NSAlert()
        alert.messageText = "校对页正在导出成片。要停止并退出吗？"
        alert.addButton(withTitle: "继续导出")
        alert.addButton(withTitle: "停止并退出")
        return alert.runModal() == .alertSecondButtonReturn
    }
    func applicationWillTerminate(_ notification: Notification) { studio.stopWorker(); studio.closeEditor() }
}
