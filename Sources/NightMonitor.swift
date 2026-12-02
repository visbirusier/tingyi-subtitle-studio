import AppKit
import AVFoundation
import SwiftUI

enum Night {
    static let base = color(0x263036), panel = color(0x303b42), screen = color(0x20292e)
    static let border = color(0x505d62), ink = color(0xe5e8e4), sub = color(0xbdc8c6)
    static let button = color(0xc6d3c9), onButton = color(0x23342c), wave = color(0x93a5a7)
    static let warning = color(0xe1c1a7)

    private static func color(_ rgb: Int) -> Color {
        Color(red: Double(rgb >> 16) / 255, green: Double((rgb >> 8) & 255) / 255, blue: Double(rgb & 255) / 255)
    }
}

func configureEngine(_ child: Process, _ resources: URL, _ arguments: [String]) {
    let runtime = resources.appendingPathComponent("Runtime")
    child.executableURL = runtime.appendingPathComponent("bin/python3.12")
    child.arguments = arguments
    child.currentDirectoryURL = FileManager.default.temporaryDirectory
    var environment = ProcessInfo.processInfo.environment
    environment["PYTHONHOME"] = runtime.path
    environment.removeValue(forKey: "PYTHONPATH")
    environment["PYTHONNOUSERSITE"] = "1"
    environment["PYTHONUTF8"] = "1"
    environment["PYTHONUNBUFFERED"] = "1"
    child.environment = environment
}

private struct Overview: Decodable {
    let duration: Double?
    let image: Data?
    let wav: Data?
    let peaks: [Double]?
}

@MainActor
private final class Preview: ObservableObject {
    @Published var image: NSImage?
    @Published var peaks: [Double] = []
    @Published var duration = 0.0
    @Published var loading = false
    @Published var playing = false
    @Published var playbackError = false
    var player: AVAudioPlayer?
    private var child: Process?
    private var finish: Task<Void, Never>?

    func close() {
        stop()
        if let child, child.isRunning { child.terminate() }
        child = nil
    }

    func load(_ source: URL?, _ language: String) {
        close()
        image = nil; peaks = []; duration = 0; player = nil; loading = false; playbackError = false
        guard let source, let resources = Bundle.main.resourceURL else { return }
        let process = Process(), pipe = Pipe()
        configureEngine(process, resources, ["-B", resources.appendingPathComponent("Engine/preview.py").path,
                                             source.path, language, resources.appendingPathComponent("Media/ffmpeg").path])
        process.standardOutput = pipe
        process.standardError = FileHandle.nullDevice
        child = process
        do { try process.run() } catch { child = nil; return }
        try? pipe.fileHandleForWriting.close()
        loading = true
        Task {
            let result = await Task.detached {
                let data = pipe.fileHandleForReading.readDataToEndOfFile()
                try? pipe.fileHandleForReading.close()
                process.waitUntilExit()
                return try? JSONDecoder().decode(Overview.self, from: data)
            }.value
            guard child === process else { return }
            child = nil; loading = false
            if let data = result?.image { image = NSImage(data: data) }
            if let data = result?.wav { player = try? AVAudioPlayer(data: data) }
            duration = result?.duration ?? 0
            peaks = result?.peaks ?? []
        }
    }

    func stop() {
        finish?.cancel(); finish = nil
        player?.stop(); player?.currentTime = 0; playing = false
    }

    func toggle() {
        if playing { stop(); return }
        guard let player else { return }
        guard player.play() else { playbackError = true; return }
        playing = true; playbackError = false
        finish = Task {
            try? await Task.sleep(for: .seconds(player.duration))
            if !Task.isCancelled { stop() }
        }
    }
}

private func clock(_ seconds: Double) -> String {
    let t = Int(max(0, seconds))
    return String(format: "%02d:%02d:%02d", t / 3600, t / 60 % 60, t % 60)
}

struct NightMonitor: View {
    let source: URL?
    let language: String
    let pick: () -> Void
    let add: ([URL]) -> Void
    @StateObject private var preview = Preview()
    @State private var highlighted = false

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(source?.lastPathComponent ?? "原片预览").foregroundStyle(Night.sub)
                .lineLimit(1).truncationMode(.middle).help(source?.path ?? "原片预览")
            Button(action: pick) {
                ZStack {
                    Night.screen
                    if let frame = preview.image {
                        Image(nsImage: frame).resizable().aspectRatio(contentMode: .fit)
                    } else {
                        VStack(spacing: 8) {
                            Image(systemName: "film").font(.title2)
                            Text(source == nil ? "将视频拖到这里" : (preview.loading ? "正在读取原片画面…" : "原片画面暂时无法预览"))
                            if source == nil { Text("或点击选择视频").font(.callout) }
                        }.foregroundStyle(Night.sub)
                    }
                }.clipShape(RoundedRectangle(cornerRadius: 6))
                    .overlay(RoundedRectangle(cornerRadius: 6).stroke(highlighted ? Night.button : Night.border))
            }.buttonStyle(.plain).accessibilityLabel("选择或添加原视频")
            HStack(spacing: 12) {
                Button(action: preview.toggle) {
                    Image(systemName: preview.playing ? "stop.fill" : "play.fill")
                        .font(.system(size: 12)).frame(width: 32, height: 32)
                        .foregroundStyle(Night.onButton).background(Night.button, in: Circle())
                }.buttonStyle(.plain).disabled(preview.player == nil).opacity(preview.player == nil ? 0.45 : 1)
                    .accessibilityLabel(preview.playing ? "停止试听" : "试听片头原声")
                TimelineView(.animation(minimumInterval: 0.1, paused: !preview.playing)) { _ in
                    Canvas { context, size in
                        let mid = size.height / 2
                        if preview.peaks.isEmpty {
                            var p = Path(); p.move(to: CGPoint(x: 0, y: mid)); p.addLine(to: CGPoint(x: size.width, y: mid))
                            context.stroke(p, with: .color(Night.border))
                            return
                        }
                        let step = size.width / Double(preview.peaks.count)
                        let peak = max(.init(0.09), preview.peaks.max() ?? 0)
                        let fraction = (preview.player?.currentTime ?? 0) / max(0.01, preview.player?.duration ?? 0)
                        for (i, level) in preview.peaks.enumerated() {
                            let x = (Double(i) + 0.5) * step, h = max(0.5, (mid - 3) * level / peak)
                            var p = Path(); p.move(to: CGPoint(x: x, y: mid - h)); p.addLine(to: CGPoint(x: x, y: mid + h))
                            let played = (Double(i) + 0.5) / Double(preview.peaks.count) <= fraction
                            context.stroke(p, with: .color(played ? Night.button : Night.wave),
                                           style: StrokeStyle(lineWidth: max(1, min(4, step * 0.46)), lineCap: .round))
                        }
                    }
                }.frame(height: 32).accessibilityHidden(true)
            }
            HStack {
                if let player = preview.player {
                    Text(preview.playbackError ? "请检查音频输出设备" : "片头原声  00:00:00 – " + clock(player.duration))
                } else { Text(source != nil && !preview.loading ? "片头原声暂时无法试听" : "片头原声") }
                Spacer()
                if preview.duration > 0 { Text("全片 " + clock(preview.duration)) }
            }.font(.caption.monospacedDigit()).foregroundStyle(Night.sub)
        }.padding(20).background(Night.base)
        .dropDestination(for: URL.self) { urls, _ in add(urls); return !urls.isEmpty } isTargeted: { highlighted = $0 }
        .onChange(of: source, initial: true) { _, _ in preview.load(source, language) }
        .onChange(of: language) { _, _ in preview.load(source, language) }
        .onDisappear { preview.close() }
    }
}
