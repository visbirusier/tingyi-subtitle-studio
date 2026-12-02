import SwiftUI
import WebKit

@MainActor
final class ReviewPane: NSObject, WKUIDelegate {
    let web: WKWebView
    private var checking = false

    init(url: URL) {
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        web = WKWebView(frame: .zero, configuration: configuration)
        super.init()
        web.uiDelegate = self
        web.load(URLRequest(url: url))
    }

    private func confirm(_ message: String, accept: String, cancel: String) -> Bool {
        let alert = NSAlert()
        alert.messageText = message
        alert.addButton(withTitle: cancel)
        alert.addButton(withTitle: accept)
        return alert.runModal() == .alertSecondButtonReturn
    }

    func confirmLeave(_ completion: @escaping (Bool) -> Void) {
        guard !checking else { completion(false); return }
        checking = true
        web.evaluateJavaScript("typeof dirty !== 'undefined' && dirty") { value, _ in
            let allowed = value as? Bool != true || self.confirm("这句有尚未保存的修改。要放弃修改并离开吗？",
                                                               accept: "放弃并离开", cancel: "继续校对")
            self.checking = false
            completion(allowed)
        }
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        completionHandler(confirm(message, accept: "确定", cancel: "取消"))
    }
}

struct ReviewBrowser: NSViewRepresentable {
    let pane: ReviewPane
    func makeNSView(context: Context) -> WKWebView { pane.web }
    func updateNSView(_ web: WKWebView, context: Context) {}
}
