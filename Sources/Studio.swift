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

    private func configure(_ child: Process, _ resources: URL, _ args: [String]) {
        let runtime = resources.appendingPathComponent("Runtime")
        child.executableURL = runtime.appendingPathComponent("bin/python3.12")
        child.arguments = args
        child.currentDirectoryURL = FileManager.default.temporaryDirectory
        var environment = ProcessInfo.processInfo.environment
        environment["PYTHONHOME"] = runtime.path
        environment.removeValue(forKey: "PYTHONPATH")
        environment["PYTHONNOUSERSITE"] = "1"
        environment["PYTHONUTF8"] = "1"
        environment["PYTHONUNBUFFERED"] = "1"
        child.environment = environment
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
            NSWorkspace.shared.open(url)
            return
        }
        if reviewBusy { reviewError = "上一部影片正在校对页导出，完成后可以切换。"; return }
        closeEditor()
        let child = Process(), pipe = Pipe()
        configure(child, resources, args)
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
                    if let text = event["editor_url"] as? String, let url = URL(string: text) {
                        reviewURL = url
                        NSWorkspace.shared.open(url)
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
        configure(child, resources, args)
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

private let accent = Color(red: 0.10, green: 0.43, blue: 0.39)

private struct StudioView: View {
    @ObservedObject var studio: Studio
    @State private var highlighted = false

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            HStack(alignment: .center) {
                Label("听译字幕", systemImage: "captions.bubble.fill")
                    .font(.system(size: 25, weight: .semibold)).foregroundStyle(.primary)
                Spacer()
                Picker("原声语言", selection: $studio.language) {
                    ForEach(Studio.languages, id: \.0) { lang in Text(lang.1).tag(lang.0) }
                }.fixedSize()
                Picker("输出", selection: $studio.selectable) {
                    Text("字幕写入画面").tag(false)
                    Text("保留原画质").tag(true)
                }.fixedSize()
            }
            VStack(spacing: 11) {
                Image(systemName: "film.stack").font(.system(size: 32, weight: .regular)).foregroundStyle(accent)
                Text("将视频拖到这里").font(.system(size: 20, weight: .medium))
                Button("选择视频…") { studio.pick() }
                    .buttonStyle(.borderedProminent).tint(accent).controlSize(.large)
                    .keyboardShortcut("o", modifiers: .command)
            }
            .frame(maxWidth: .infinity).frame(height: studio.jobs.isEmpty ? 218 : 154)
            .background(RoundedRectangle(cornerRadius: 14).fill(accent.opacity(highlighted ? 0.15 : 0.055)))
            .overlay(RoundedRectangle(cornerRadius: 14).strokeBorder(accent.opacity(highlighted ? 1 : 0.45),
                                                                      style: StrokeStyle(lineWidth: 1.4, dash: [5, 5])))
            .dropDestination(for: URL.self) { urls, _ in
                studio.add(urls)
                return !urls.isEmpty
            } isTargeted: { highlighted = $0 }
            if !studio.jobs.isEmpty {
                ScrollViewReader { scroll in
                    ScrollView {
                        VStack(spacing: 0) {
                            ForEach(studio.jobs) { job in
                                row(job).id(job.id)
                                Divider()
                            }
                        }
                    }.onChange(of: studio.jobs.count) { _, _ in
                        if let last = studio.jobs.last { scroll.scrollTo(last.id, anchor: .bottom) }
                    }
                }
            } else { Spacer(minLength: 0) }
            if !studio.reviewError.isEmpty { Text(studio.reviewError).foregroundStyle(.red).font(.callout) }
            if studio.jobs.isEmpty && UserDefaults.standard.url(forKey: "reviewSource") != nil {
                Button("校对上次字幕…") { studio.edit() }
            }
            Toggle("用括号标注无对白时的声音", isOn: $studio.soundLabels)
            Text(studio.selectable
                 ? "成片保存在原视频旁边。原画质模式保留原声和画面，可在播放器中开关中文字幕。"
                 : "成片默认保存在原视频旁边，打开 MP4 即可看到简体中文字幕。")
                .font(.callout).foregroundStyle(.secondary)
        }
        .padding(26).frame(minWidth: 570, minHeight: 385)
    }

    @ViewBuilder private func row(_ job: VideoJob) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 10) {
                Text(job.source.lastPathComponent).font(.headline).lineLimit(1).truncationMode(.middle)
                Spacer()
                if let output = job.output {
                    Button("校对字幕…") { studio.edit(job) }
                    Button("播放成片") { NSWorkspace.shared.open(output) }
                    Button { NSWorkspace.shared.activateFileViewerSelecting([output]) } label: {
                        Image(systemName: "folder")
                    }.help("在访达中显示")
                } else if job.state == .failed || job.state == .cancelled {
                    Button("重试") { studio.add([job.source], retrying: job) }
                } else {
                    Button("取消") { studio.cancel(job.id) }.buttonStyle(.link)
                }
            }
            if job.state == .running {
                ProgressView(value: job.fraction).tint(accent)
            }
            Text(job.detail.isEmpty ? job.stage : "\(job.stage)　\(job.detail)")
                .font(.callout).foregroundStyle(job.state == .failed ? Color.red : Color.secondary)
                .lineLimit(job.state == .failed ? 5 : 2).textSelection(.enabled)
        }.padding(.vertical, 9)
    }
}

@main
@MainActor
final class SubtitleApp: NSObject, NSApplicationDelegate {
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
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 670, height: 465),
                              styleMask: [.titled, .closable, .miniaturizable, .resizable],
                              backing: .buffered, defer: false)
        window.title = "听译字幕"
        window.contentView = NSHostingView(rootView: StudioView(studio: studio))
        window.minSize = NSSize(width: 580, height: 425)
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
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard studio.reviewBusy else { return .terminateNow }
        let alert = NSAlert()
        alert.messageText = "校对页正在导出成片。要停止并退出吗？"
        alert.addButton(withTitle: "继续导出")
        alert.addButton(withTitle: "停止并退出")
        return alert.runModal() == .alertSecondButtonReturn ? .terminateNow : .terminateCancel
    }
    func applicationWillTerminate(_ notification: Notification) { studio.stopWorker(); studio.closeEditor() }
}
