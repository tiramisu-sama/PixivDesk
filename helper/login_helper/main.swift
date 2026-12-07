// helper/login_helper/main.swift — PixivDesk 无痕登录 helper（协议 v1）
// 红线：不访问钥匙串、不写文件；只用 nonPersistent 数据存储；stdout 只写一行 JSON。
// 编译：packaging/build_login_helper.sh（arm64-apple-macos13.0，-swift-version 5）。
// Cookie 选取纯逻辑在 CookieSelection.swift（单测：packaging/test_login_helper.sh）。
import AppKit
import WebKit

private let loginURL = URL(string: "https://accounts.pixiv.net/login?return_to=https%3A%2F%2Fwww.pixiv.net%2F&lang=zh")!
private var emitted = false
private let startedAt = Date()

/// 相对启动时刻的秒数：只用于诊断时间线。
private func timestamp() -> String { String(format: "t+%.3f", Date().timeIntervalSince(startedAt)) }

private func writeAll(_ fd: Int32, _ data: Data) {
    data.withUnsafeBytes { raw in
        guard var p = raw.baseAddress else { return }
        var left = raw.count
        while left > 0 {
            let n = write(fd, p, left)
            if n < 0 { if errno == EINTR { continue }; return }  // EPIPE 等：放弃输出
            p = p.advanced(by: n); left -= n
        }
    }
}

/// 只在主线程调用（stdin 线程经 DispatchQueue.main.async 转发）；全进程只输出一次，然后退出。
func finish(_ status: String, code: String? = nil, cookie: String? = nil) -> Never {
    precondition(Thread.isMainThread)
    if !emitted {
        emitted = true
        var obj: [String: Any] = ["v": 1, "status": status]
        if let code = code { obj["code"] = code }
        if let cookie = cookie { obj["cookie"] = cookie }
        if var data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys]) {
            data.append(0x0A)
            writeAll(STDOUT_FILENO, data)
        }
    }
    exit(0)
}

/// stderr 诊断：调用方只能传固定文案、主机名、错误域/错误码。
func diag(_ text: String) { writeAll(STDERR_FILENO, Data(("[login-helper] " + text + "\n").utf8)) }

func isPixivHost(_ host: String?) -> Bool {
    guard let h = host?.lowercased() else { return false }
    return h == "pixiv.net" || h.hasSuffix(".pixiv.net")
}

// 启动第一步：忽略 SIGPIPE（父进程先关管道时 write 不杀进程）。
signal(SIGPIPE, SIG_IGN)

// ---- 参数（主线程顶层代码，App 启动前执行）----
var timeout: TimeInterval = 900
do {
    var it = CommandLine.arguments.dropFirst().makeIterator()
    var protocolOK = false
    var bad = false
    while let a = it.next() {
        switch a {
        case "--protocol":
            if it.next() == "1" { protocolOK = true } else { bad = true }
        case "--timeout-seconds":
            if let s = it.next(), let n = Int(s), (1...900).contains(n) { timeout = TimeInterval(n) } else { bad = true }
        default:
            bad = true
        }
    }
    if bad || !protocolOK { finish("error", code: "bad_args") }  // 同步输出并退出，不启动窗口
}

// ---- stdin EOF 监视 ----
Thread.detachNewThread {
    var buf = [UInt8](repeating: 0, count: 64)
    while true {
        let n = read(STDIN_FILENO, &buf, buf.count)
        if n > 0 { continue }
        if n < 0 && errno == EINTR { continue }
        break
    }
    DispatchQueue.main.async { finish("cancelled", code: "stdin_eof") }
}

final class Controller: NSObject, NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate {
    private var window: NSWindow!
    private var webView: WKWebView!
    private var probe = LoginProbeMachine()
    private var pendingProbe: DispatchWorkItem?
    private var alertShown = false

    /// 单调时钟：不受系统改时间影响。
    private func now() -> TimeInterval { ProcessInfo.processInfo.systemUptime }

    private func onHome() -> Bool {
        LoginProbePolicy.isPixivHome(scheme: webView.url?.scheme, host: webView.url?.host)
    }

    /// 把事件交给状态机，并执行它返回的动作。
    private func send(_ event: ProbeEvent) { apply(probe.handle(event, now: now())) }

    func applicationDidFinishLaunching(_ note: Notification) {
        buildMenu()
        let config = WKWebViewConfiguration()
        config.websiteDataStore = WKWebsiteDataStore.nonPersistent()
        config.applicationNameForUserAgent = "Version/17.0 Safari/605.1.15"
        webView = WKWebView(frame: .zero, configuration: config)
        webView.navigationDelegate = self
        webView.uiDelegate = self
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 960, height: 760),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        window.title = "登录 Pixiv（无痕窗口 · 关闭即取消）"
        window.isReleasedWhenClosed = false
        window.contentView = webView
        window.delegate = self
        window.center()
        window.makeKeyAndOrderFront(nil)
        window.orderFrontRegardless()
        NSApp.activate(ignoringOtherApps: true)
        webView.load(URLRequest(url: loginURL))
        DispatchQueue.main.asyncAfter(deadline: .now() + timeout) { finish("timeout") }
    }

    func windowWillClose(_ note: Notification) { finish("cancelled", code: "window_closed") }
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        finish("cancelled", code: "quit")
    }

    // 导航白名单
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url, let scheme = url.scheme?.lowercased() else {
            decisionHandler(.cancel); return
        }
        let isMain = action.targetFrame?.isMainFrame ?? true
        if !isMain {
            decisionHandler(["https", "about", "blob", "data"].contains(scheme) ? .allow : .cancel)
            return
        }
        if scheme == "https" && isPixivHost(url.host) { decisionHandler(.allow); return }
        diag("blocked main-frame navigation host=\(url.host ?? "-")")
        decisionHandler(.cancel)
    }

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = action.request.url, url.scheme?.lowercased() == "https", isPixivHost(url.host) {
            webView.load(action.request)
        }
        return nil
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        handleLoadError(error)
    }
    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        handleLoadError(error)
    }

    private func handleLoadError(_ error: Error) {
        let ns = error as NSError
        let effects = probe.handle(.loadFailed(domain: ns.domain, code: ns.code), now: now())
        guard !effects.isEmpty else { return }  // 取消类失败：不影响状态
        diag("\(timestamp()) load failed domain=\(ns.domain) code=\(ns.code)")
        apply(effects)
    }

    private func showLoadError() {
        guard !alertShown else { return }
        alertShown = true
        let alert = NSAlert()
        alert.messageText = "Pixiv 页面加载失败"
        alert.informativeText = "请检查网络或 macOS 系统代理设置。登录窗口只使用系统代理，不读取终端环境变量里的代理。"
        alert.addButton(withTitle: "重试")
        alert.addButton(withTitle: "关闭")
        alert.beginSheetModal(for: window) { resp in
            self.alertShown = false
            if resp == .alertFirstButtonReturn { self.webView.load(URLRequest(url: loginURL)) }
            else { finish("error", code: "load_failed") }
        }
    }

    func webView(_ webView: WKWebView, didStartProvisionalNavigation navigation: WKNavigation!) {
        // 新导航开始：状态机递增代际并作废旧代的探测 / 重试 / 兜底。
        send(.navigationStarted)
    }

    func webView(_ webView: WKWebView, didCommit navigation: WKNavigation!) {
        let home = onHome()
        if home, let url = webView.url {
            diag("\(timestamp()) commit host=\(url.host ?? "-")")
        }
        send(.committed(onHome: home))
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        let home = onHome()
        if home, let url = webView.url {
            diag("\(timestamp()) finish-load host=\(url.host ?? "-")")
        }
        // didFinish 是兜底：不取消挂起的重试，只登记 finishPending。
        send(.finished(onHome: home))
    }

    /// 逐项执行状态机返回的动作。
    private func apply(_ effects: [ProbeEffect]) {
        for effect in effects {
            switch effect {
            case .cancelTimer:
                pendingProbe?.cancel()
                pendingProbe = nil
            case let .schedule(gen, after, _):
                pendingProbe?.cancel()
                let item = DispatchWorkItem { [weak self] in
                    guard let self = self else { return }
                    self.pendingProbe = nil
                    self.send(.timerFired(gen: gen, onHome: self.onHome()))
                }
                pendingProbe = item
                DispatchQueue.main.asyncAfter(deadline: .now() + after, execute: item)
            case let .startProbe(gen, trigger):
                startProbe(gen: gen, trigger: trigger)
            case let .extractCookie(gen):
                extractCookie(gen: gen)
            case .acceptCookie:
                break  // 只在 extractCookie 回调里处理
            case .showLoadError:
                showLoadError()
            }
        }
    }

    private func startProbe(gen: Int, trigger: ProbeTrigger) {
        diag("\(timestamp()) probe start trigger=\(trigger.rawValue) gen=\(gen)")
        let js = """
        const r = await fetch('/ajax/user/extra', {credentials: 'same-origin', cache: 'no-store'});
        const uid = r.headers.get('x-userid') || '';
        let bodyOK = false;
        if (r.ok) { try { const j = await r.json(); bodyOK = (j && j.error === false); } catch (e) {} }
        return (/^[0-9]+$/.test(uid) || bodyOK) ? 'yes' : 'no';
        """
        webView.callAsyncJavaScript(js, arguments: [:], in: nil, in: .defaultClient) { result in
            if gen != self.probe.generation {
                diag("\(timestamp()) probe stale gen=\(gen)")
                return
            }
            let outcome: ProbeOutcome
            if case .success(let value) = result {
                outcome = (value as? String) == "yes" ? .yes : .no
            } else {
                outcome = .error
            }
            let label = outcome == .yes ? "yes" : (outcome == .no ? "no" : "error")
            let home = self.onHome()
            diag("\(timestamp()) probe result=\(label) gen=\(gen)")
            if !home {
                diag("\(timestamp()) probe offsite gen=\(gen) host=\(self.webView.url?.host ?? "-")")
            }
            self.send(.probeResult(gen: gen, outcome: outcome, onHome: home))
        }
    }

    private func extractCookie(gen: Int) {
        webView.configuration.websiteDataStore.httpCookieStore.getAllCookies { cookies in
            let home = self.onHome()
            let stale = gen != self.probe.generation
            let effects = self.probe.handle(.cookieResult(gen: gen, onHome: home), now: self.now())
            guard effects.contains(.acceptCookie) else {
                if stale {
                    diag("\(timestamp()) cookie stale gen=\(gen)")
                } else {
                    diag("\(timestamp()) cookie offsite gen=\(gen) host=\(self.webView.url?.host ?? "-")")
                }
                return
            }
            switch selectLoginCookie(cookies, now: Date()) {
            case .ok(let cookie):
                self.webView.stopLoading()
                diag("\(timestamp()) finish status=ok")
                finish("ok", cookie: cookie)
            case .noCookie: finish("error", code: "no_cookie")
            case .ambiguousCookie: finish("error", code: "ambiguous_cookie")
            case .invalidCookie: finish("error", code: "invalid_cookie")
            }
        }
    }

    // 页面内 alert()/confirm()：不实现的话会静默失效（计划 §4.4 补充建议）。
    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let alert = NSAlert()
        alert.messageText = message
        alert.addButton(withTitle: "好")
        alert.beginSheetModal(for: window) { _ in completionHandler() }
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let alert = NSAlert()
        alert.messageText = message
        alert.addButton(withTitle: "好")
        alert.addButton(withTitle: "取消")
        alert.beginSheetModal(for: window) { resp in completionHandler(resp == .alertFirstButtonReturn) }
    }

    private func buildMenu() {
        let main = NSMenu()
        let appItem = NSMenuItem(); main.addItem(appItem)
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "退出登录窗口", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu

        let editItem = NSMenuItem(); main.addItem(editItem)
        let edit = NSMenu(title: "编辑")
        edit.addItem(withTitle: "撤销", action: Selector(("undo:")), keyEquivalent: "z")
        let redo = edit.addItem(withTitle: "重做", action: Selector(("redo:")), keyEquivalent: "z")
        redo.keyEquivalentModifierMask = [.command, .shift]
        edit.addItem(.separator())
        edit.addItem(withTitle: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        edit.addItem(withTitle: "拷贝", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = edit

        let winItem = NSMenuItem(); main.addItem(winItem)
        let win = NSMenu(title: "窗口")
        win.addItem(withTitle: "关闭", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        winItem.submenu = win
        NSApp.mainMenu = main
    }
}

let app = NSApplication.shared
let controller = Controller()   // 顶层常量强持有（app.delegate 是 weak）
app.delegate = controller
app.setActivationPolicy(.regular)
app.run()
