// Media Viewer.app — ブラウザの代わりに、Mac 標準の WKWebView でビューアの画面を出す小さなアプリ。
//
// - 作品（フォルダ）1つ = 窓1つ。同じ作品をもう一度開いたら、その窓を前に出す
// - Python のサーバー（mediaviewer/server.py）を子として起動し、アプリを終えたら止める
//   （127.0.0.1:47913 で今の版のサーバーがもう動いていれば、それを使う）
// - Finder の右クリック（サービス「Media Viewer で開く」）、Dock へのフォルダのドラッグで開ける
// - 終了時に開いていた窓を、次に起動したとき戻す
//
// 外部の依存なし。make_app.sh で swiftc を使って作る。
import Cocoa
import WebKit

let kHost = "127.0.0.1"
let kPreferredPort = 47913
let kAPIVersion = 2
let home = FileManager.default.homeDirectoryForCurrentUser.path
let serverFile = home + "/Library/Application Support/media-viewer/server.json"
let serverLogFile = home + "/Library/Logs/media-viewer.log"
let appLogFile = home + "/Library/Logs/media-viewer-app.log"
let kOpenRootsKey = "openRoots"   // 終了時に開いていた作品（前にあったものが先）

func alog(_ msg: String) {
    let f = DateFormatter()
    f.dateFormat = "yyyy-MM-dd HH:mm:ss"
    let line = "\(f.string(from: Date())) \(msg)\n"
    if let h = FileHandle(forWritingAtPath: appLogFile) {
        h.seekToEndOfFile()
        h.write(line.data(using: .utf8)!)
        try? h.close()
    } else {
        try? line.write(toFile: appLogFile, atomically: false, encoding: .utf8)
    }
}

/// サーバー側（Python の os.path.realpath）と同じ形のフォルダの場所にする
func realPath(_ p: String) -> String {
    var buf = [CChar](repeating: 0, count: Int(PATH_MAX))
    let expanded = (p as NSString).expandingTildeInPath
    if realpath(expanded, &buf) != nil { return String(cString: buf) }
    return expanded
}

func isFolder(_ p: String) -> Bool {
    var dir: ObjCBool = false
    return FileManager.default.fileExists(atPath: p, isDirectory: &dir) && dir.boolValue
}

// MARK: - サーバー

final class ServerManager {
    private(set) var port: Int?
    private var child: Process?

    /// その port で今の版のメディアビューアのサーバーが答えるか
    func ping(_ port: Int) -> Bool {
        guard let url = URL(string: "http://\(kHost):\(port)/api/ping") else { return false }
        var req = URLRequest(url: url)
        req.timeoutInterval = 1.5
        req.cachePolicy = .reloadIgnoringLocalCacheData
        let sem = DispatchSemaphore(value: 0)
        var ok = false
        URLSession.shared.dataTask(with: req) { data, _, _ in
            if let d = data, let j = try? JSONSerialization.jsonObject(with: d) as? [String: Any],
               (j["ok"] as? Bool) == true, (j["api"] as? Int ?? 1) >= kAPIVersion {
                ok = true
            }
            sem.signal()
        }.resume()
        _ = sem.wait(timeout: .now() + 2.5)
        return ok
    }

    private func serverInfo() -> [String: Any] {
        guard let d = FileManager.default.contents(atPath: serverFile),
              let j = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else { return [:] }
        return j
    }

    private func findPython() -> String? {
        ["/opt/homebrew/bin/python3", "/usr/local/bin/python3", "/usr/bin/python3"]
            .first { FileManager.default.isExecutableFile(atPath: $0) }
    }

    /// アプリの隣の mediaviewer/（このリポジトリから開いたとき）、無ければアプリに同梱したもの
    private func findServerScript() -> String? {
        let besides = Bundle.main.bundleURL.deletingLastPathComponent()
            .appendingPathComponent("mediaviewer/server.py").path
        let bundled = Bundle.main.resourceURL!.appendingPathComponent("mediaviewer/server.py").path
        return [besides, bundled].first { FileManager.default.fileExists(atPath: $0) }
    }

    var ownsServer: Bool { child?.isRunning == true }

    /// 動いているサーバーを使うか、無ければ起動する（時間がかかるので裏のスレッドで呼ぶ）
    func ensure() -> Int? {
        if let p = port, ping(p) { return p }
        var candidates = [kPreferredPort]
        if let p = serverInfo()["port"] as? Int, p != kPreferredPort { candidates.append(p) }
        for p in candidates where ping(p) {
            alog("server: use running server on \(p)")
            port = p
            return p
        }
        return start()
    }

    private func start() -> Int? {
        guard let py = findPython(), let script = findServerScript() else {
            alog("server: python3 or server.py not found")
            return nil
        }
        if let c = child, c.isRunning { c.terminate() }
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: py)
        proc.arguments = [script, "--serve", "--parent", String(getpid())]
        proc.currentDirectoryURL = URL(fileURLWithPath: home)
        var env = ProcessInfo.processInfo.environment
        env["PYTHONDONTWRITEBYTECODE"] = "1"  // アプリの中に書き込まない（署名が崩れるため）
        proc.environment = env
        FileManager.default.createFile(atPath: serverLogFile, contents: nil, attributes: nil) // 無ければ作る
        if let h = FileHandle(forWritingAtPath: serverLogFile) {
            h.seekToEndOfFile()
            proc.standardOutput = h
            proc.standardError = h
        }
        proc.standardInput = FileHandle.nullDevice
        do { try proc.run() } catch {
            alog("server: failed to start \(error)")
            return nil
        }
        child = proc
        let pid = Int(proc.processIdentifier)
        alog("server: started pid=\(pid) \(script)")
        let end = Date().addingTimeInterval(20)
        while Date() < end {
            if !proc.isRunning { alog("server: exited early (\(proc.terminationStatus))"); return nil }
            let info = serverInfo()
            if (info["pid"] as? Int) == pid, let p = info["port"] as? Int, ping(p) {
                alog("server: ready on \(p)")
                port = p
                return p
            }
            Thread.sleep(forTimeInterval: 0.15)
        }
        alog("server: timeout")
        return nil
    }

    /// 自分で起動したサーバーだけ止める（他で動いていたものは残す）
    func stop() {
        guard let c = child, c.isRunning else { return }
        let pid = c.processIdentifier
        c.terminate()  // SIGTERM
        let end = Date().addingTimeInterval(2)
        while c.isRunning && Date() < end { Thread.sleep(forTimeInterval: 0.05) }
        if c.isRunning { kill(pid, SIGKILL) }
        alog("server: stopped pid=\(pid)")
        child = nil
    }
}

// MARK: - 窓

final class ViewerWindowController: NSWindowController, NSWindowDelegate, WKNavigationDelegate,
    WKScriptMessageHandlerWithReply, WKUIDelegate {

    /// この窓の作品（nil = 「最近のフォルダ」の窓）
    private(set) var root: String?
    let webView: WKWebView
    private var titleObs: NSKeyValueObservation?
    private var closing = false
    private var startPage: Bool
    weak var app: AppDelegate?

    init(root: String?, startPage: Bool, app: AppDelegate) {
        self.root = root
        self.startPage = startPage
        self.app = app
        let cfg = WKWebViewConfiguration()
        cfg.mediaTypesRequiringUserActionForPlayback = []
        if #available(macOS 12.3, *) { cfg.preferences.isElementFullscreenEnabled = true }
        webView = WKWebView(frame: NSRect(x: 0, y: 0, width: 1100, height: 800), configuration: cfg)
        webView.allowsBackForwardNavigationGestures = false
        webView.setValue(false, forKey: "drawsBackground")  // 読み込み中に白く光らない
        if #available(macOS 13.3, *) { webView.isInspectable = true }

        let win = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1100, height: 800),
                           styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
                           backing: .buffered, defer: false)
        win.titlebarAppearsTransparent = false
        win.backgroundColor = NSColor(calibratedWhite: 0.07, alpha: 1)
        win.minSize = NSSize(width: 480, height: 360)
        win.contentView = webView
        win.title = "Media Viewer"
        win.tabbingMode = .disallowed
        win.collectionBehavior.insert(.fullScreenPrimary)
        super.init(window: win)
        win.delegate = self
        webView.navigationDelegate = self
        webView.uiDelegate = self
        cfg.userContentController.addScriptMessageHandler(self, contentWorld: .page, name: "mv")
        titleObs = webView.observe(\.title, options: [.new]) { [weak self] wv, _ in
            let t = wv.title ?? ""
            self?.window?.title = t.isEmpty ? "Media Viewer" : t
        }
        applyFrameName()
        updateRepresented()
    }

    required init?(coder: NSCoder) { fatalError() }

    var frameName: String { root.map { "MediaViewer root " + $0 } ?? "MediaViewer start" }

    /// 作品ごとに窓の位置と大きさを覚える
    private func applyFrameName() {
        guard let w = window else { return }
        w.setFrameAutosaveName("")
        if !w.setFrameUsingName(frameName) {
            if let last = app?.lastCascadePoint {
                app?.lastCascadePoint = w.cascadeTopLeft(from: last)
            } else {
                w.center()
                app?.lastCascadePoint = w.cascadeTopLeft(from: NSPoint(x: w.frame.minX, y: w.frame.maxY))
            }
        }
        w.setFrameAutosaveName(frameName)
    }

    private func updateRepresented() {
        window?.representedURL = root.map { URL(fileURLWithPath: $0, isDirectory: true) }
    }

    func load(port: Int) {
        var s = "http://\(kHost):\(port)/"
        if let r = root {
            let allowed = CharacterSet(charactersIn:
                "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~/")
            s += "?root=" + (r.addingPercentEncoding(withAllowedCharacters: allowed) ?? r)
        } else if startPage {
            s += "?start=1"
        }
        guard let url = URL(string: s) else { return }
        webView.load(URLRequest(url: url))
    }

    /// 「最近のフォルダ」の窓で作品を開いたとき: この窓をその作品の窓にする
    func switchTo(root newRoot: String, port: Int) {
        root = newRoot
        startPage = false
        applyFrameName()
        updateRepresented()
        load(port: port)
    }

    var isStartWindow: Bool { root == nil }

    // 閉じる前に、画面に今の位置を保存させる
    func flush(_ done: @escaping () -> Void) {
        var finished = false
        let finish = { if !finished { finished = true; done() } }
        webView.callAsyncJavaScript("if (window.mvFlush) { await window.mvFlush(); } return true;",
                                    arguments: [:], in: nil, in: .page) { _ in finish() }
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.5, execute: finish)
    }

    // MARK: NSWindowDelegate

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        if closing { return true }
        closing = true
        flush { [weak self] in self?.window?.close() }
        return false
    }

    func windowWillClose(_ notification: Notification) {
        titleObs = nil
        webView.configuration.userContentController.removeScriptMessageHandler(forName: "mv", contentWorld: .page)
        app?.windowClosed(self)
    }

    func windowDidBecomeKey(_ notification: Notification) {
        app?.saveOpenRoots()
    }

    func windowDidEnterFullScreen(_ notification: Notification) {
        webView.evaluateJavaScript("window.mvFsChanged && window.mvFsChanged(true)")
    }

    func windowDidExitFullScreen(_ notification: Notification) {
        webView.evaluateJavaScript("window.mvFsChanged && window.mvFsChanged(false)")
    }

    // MARK: 画面とのやり取り

    func userContentController(_ ucc: WKUserContentController, didReceive message: WKScriptMessage,
                               replyHandler: @escaping (Any?, String?) -> Void) {
        guard let body = message.body as? [String: Any], let action = body["action"] as? String,
              let app = app else {
            replyHandler(nil, "bad message"); return
        }
        switch action {
        case "root":  // 画面が作品を読み込んだ（サーバーが決めた正しい場所で覚え直す）
            let r = body["root"] as? String
            alog("page root=\(r ?? "-")" + (body["index"].map { " index=\($0)/\(body["total"] ?? "?")" } ?? ""))
            if let r = r, let other = app.window(for: r), other !== self {
                // 同じ作品がもう開いている: そちらを前に出して、この窓は閉じる
                other.window?.makeKeyAndOrderFront(nil)
                closing = true
                window?.close()
            } else if r != root {
                root = r
                applyFrameName()
                updateRepresented()
                app.saveOpenRoots()
            }
            if let r = r { app.noteRecent(r) }
            replyHandler(["ok": true], nil)
        case "open":
            let r = body["root"] as? String ?? ""
            replyHandler(app.open(path: r, from: self), nil)
        case "choose":
            app.chooseFolder(from: self)
            replyHandler(["ok": true], nil)
        case "start":
            app.openStartWindow()
            replyHandler(["ok": true], nil)
        case "fullscreen":
            window?.toggleFullScreen(nil)
            replyHandler(["ok": true], nil)
        case "quit":
            replyHandler(["ok": true], nil)
            DispatchQueue.main.async { NSApp.terminate(nil) }
        default:
            replyHandler(nil, "unknown action")
        }
    }

    // MARK: 読み込み

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        // このMacの中のビューアだけ。ほかへは行かない
        if let u = action.request.url, u.scheme == "http", u.host == kHost { decisionHandler(.allow); return }
        if action.request.url?.scheme == "about" { decisionHandler(.allow); return }
        alog("blocked navigation: \(action.request.url?.absoluteString ?? "?")")
        decisionHandler(.cancel)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        window?.makeFirstResponder(webView)  // すぐ矢印キーが効くように
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        alog("load failed: \(error.localizedDescription)")
        app?.serverMayBeDown()
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        alog("web content process terminated; reload")
        webView.reload()
    }

    @objc func reloadPage(_ sender: Any?) {
        webView.reload()
    }
}

// MARK: - アプリ

final class AppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate {
    let server = ServerManager()
    var windows: [ViewerWindowController] = []
    var pending: [String] = []     // サーバーの準備ができる前に頼まれたフォルダ
    var ready = false
    var terminating = false
    var lastCascadePoint: NSPoint?
    var healthTimer: Timer?
    var recentMenu = NSMenu(title: "最近使った項目を開く")
    var checking = false

    func applicationWillFinishLaunching(_ notification: Notification) {
        buildMenu()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        alog("launch \(Bundle.main.bundlePath)")
        NSApp.servicesProvider = self
        NSUpdateDynamicServices()
        DispatchQueue.global().async {
            let port = self.server.ensure()
            DispatchQueue.main.async { self.serverReady(port) }
        }
    }

    private func serverReady(_ port: Int?) {
        guard port != nil else {
            let a = NSAlert()
            a.messageText = "メディアビューアを起動できませんでした"
            a.informativeText = "裏方のサーバー（Python）が動きませんでした。\nログ: \(serverLogFile)"
            a.alertStyle = .warning
            a.runModal()
            NSApp.terminate(nil)
            return
        }
        ready = true
        // 前回開いていた窓を戻す（後ろにあったものから開いて、前にあったものを最後に前へ）
        let saved = UserDefaults.standard.array(forKey: kOpenRootsKey) as? [String]
        for r in (saved ?? []).reversed() where isFolder(r) {
            _ = openWindow(root: r)
        }
        let req = pending
        pending = []
        for p in req { _ = open(path: p, from: nil) }
        if windows.isEmpty {
            // 初めて: 前回の作品（無ければ最初の画面）。全部閉じて終えていた: 最近のフォルダ
            if saved == nil { _ = openWindow(root: nil, startPage: false) } else { openStartWindow() }
        }
        NSApp.activate(ignoringOtherApps: true)
        healthTimer = Timer.scheduledTimer(withTimeInterval: 20, repeats: true) { [weak self] _ in
            self?.serverMayBeDown()
        }
    }

    /// サーバーが止まっていたら起動し直す（ポートが変わったら窓を読み直す）
    func serverMayBeDown() {
        guard ready, !checking, !terminating else { return }
        checking = true
        let before = server.port
        DispatchQueue.global().async {
            let port = self.server.ensure()
            DispatchQueue.main.async {
                self.checking = false
                guard let p = port else { alog("server check: unavailable"); return }
                if p != before {
                    alog("server moved \(before.map(String.init) ?? "-") -> \(p); reload windows")
                    self.windows.forEach { $0.load(port: p) }
                }
            }
        }
    }

    // MARK: 開く

    func window(for root: String) -> ViewerWindowController? {
        windows.first { $0.root == root }
    }

    @discardableResult
    func openWindow(root: String?, startPage: Bool = false) -> ViewerWindowController {
        let wc = ViewerWindowController(root: root, startPage: startPage, app: self)
        windows.append(wc)
        if let p = server.port { wc.load(port: p) }
        wc.showWindow(nil)
        wc.window?.makeKeyAndOrderFront(nil)
        alog("window open root=\(root ?? "-") start=\(startPage)")
        saveOpenRoots()
        return wc
    }

    /// フォルダを開く。同じ作品の窓があれば前に出す。sender が「最近のフォルダ」の窓ならそこで開く
    func open(path: String, from sender: ViewerWindowController?) -> [String: Any] {
        let p = (path.trimmingCharacters(in: .whitespacesAndNewlines) as NSString).expandingTildeInPath
        guard !p.isEmpty, isFolder(p) else {
            return ["ok": false, "error": "フォルダが見つかりません: \(path)"]
        }
        let r = realPath(p)
        guard ready, let port = server.port else { pending.append(r); return ["ok": true] }
        if let w = window(for: r) {
            w.window?.makeKeyAndOrderFront(nil)
            alog("focus existing window root=\(r)")
        } else if let s = sender, s.isStartWindow {
            s.switchTo(root: r, port: port)
            alog("start window -> root=\(r)")
            saveOpenRoots()
        } else {
            openWindow(root: r)
        }
        noteRecent(r)
        NSApp.activate(ignoringOtherApps: true)
        return ["ok": true, "root": r]
    }

    func openStartWindow() {
        if let w = windows.first(where: { $0.isStartWindow }) {
            w.window?.makeKeyAndOrderFront(nil)
        } else {
            openWindow(root: nil, startPage: true)
        }
    }

    func chooseFolder(from sender: ViewerWindowController?) {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = true
        panel.canCreateDirectories = false
        panel.prompt = "開く"
        panel.message = "見たいフォルダ（作品）を選んでください。作品ごとに別の窓で開きます。"
        if let r = (sender?.root ?? windows.last?.root) {
            panel.directoryURL = URL(fileURLWithPath: r).deletingLastPathComponent()
        }
        let handle: (NSApplication.ModalResponse) -> Void = { resp in
            guard resp == .OK else { return }
            var target = sender
            for u in panel.urls {
                _ = self.open(path: u.path, from: target)
                target = nil  // 2つ目からは新しい窓
            }
        }
        if let w = sender?.window, sender?.isStartWindow == true {
            panel.beginSheetModal(for: w, completionHandler: handle)
        } else {
            handle(panel.runModal())
        }
    }

    func noteRecent(_ root: String) {
        NSDocumentController.shared.noteNewRecentDocumentURL(URL(fileURLWithPath: root, isDirectory: true))
    }

    func windowClosed(_ wc: ViewerWindowController) {
        windows.removeAll { $0 === wc }
        alog("window closed root=\(wc.root ?? "-")")
        if !terminating { saveOpenRoots() }
    }

    /// 今開いている作品を覚える（前にある窓が先）
    func saveOpenRoots() {
        guard ready, !terminating else { return }
        let order = NSApp.orderedWindows
        let roots = windows
            .sorted { (order.firstIndex(of: $0.window!) ?? .max) < (order.firstIndex(of: $1.window!) ?? .max) }
            .compactMap { $0.root }
        UserDefaults.standard.set(roots, forKey: kOpenRootsKey)
    }

    // Finder のフォルダを Dock のアイコンにドラッグ / 「このアプリで開く」
    func application(_ application: NSApplication, open urls: [URL]) {
        for u in urls {
            var p = u.path
            if !isFolder(p) { p = u.deletingLastPathComponent().path }  // ファイルならその入っているフォルダ
            alog("open request \(p)")
            _ = open(path: p, from: nil)
        }
    }

    // Finder の右クリック →「サービス」/「クイックアクション」→「Media Viewer で開く」
    @objc func openFolders(_ pboard: NSPasteboard, userData: String?,
                           error: AutoreleasingUnsafeMutablePointer<NSString>) {
        let urls = pboard.readObjects(forClasses: [NSURL.self],
                                      options: [.urlReadingFileURLsOnly: true]) as? [URL] ?? []
        alog("service request \(urls.map { $0.path })")
        if urls.isEmpty { error.pointee = "フォルダを受け取れませんでした" as NSString; return }
        application(NSApp, open: urls)
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !flag && ready {
            if let w = windows.first { w.window?.makeKeyAndOrderFront(nil) } else { openStartWindow() }
        }
        return true
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        saveOpenRoots()
        terminating = true
        healthTimer?.invalidate()
        if windows.isEmpty { return .terminateNow }
        // 各窓に今の位置を保存させてから終わる
        let group = DispatchGroup()
        for w in windows { group.enter(); w.flush { group.leave() } }
        group.notify(queue: .main) { NSApp.reply(toApplicationShouldTerminate: true) }
        return .terminateLater
    }

    func applicationWillTerminate(_ notification: Notification) {
        server.stop()
        alog("quit")
    }

    func applicationSupportsSecureRestorableState(_ app: NSApplication) -> Bool { true }

    // MARK: メニュー

    @objc func newWindow(_ sender: Any?) { if ready { openStartWindow() } }
    @objc func openDocument(_ sender: Any?) {
        chooseFolder(from: NSApp.keyWindow.flatMap { kw in windows.first { $0.window === kw } })
    }
    @objc func openRecent(_ sender: NSMenuItem) {
        if let u = sender.representedObject as? URL { _ = open(path: u.path, from: nil) }
    }
    @objc func clearRecent(_ sender: Any?) { NSDocumentController.shared.clearRecentDocuments(nil) }

    func menuNeedsUpdate(_ menu: NSMenu) {
        guard menu === recentMenu else { return }
        menu.removeAllItems()
        for u in NSDocumentController.shared.recentDocumentURLs {
            let it = NSMenuItem(title: u.lastPathComponent, action: #selector(openRecent(_:)), keyEquivalent: "")
            it.representedObject = u
            it.target = self
            it.toolTip = u.path
            let icon = NSWorkspace.shared.icon(forFile: u.path)
            icon.size = NSSize(width: 16, height: 16)
            it.image = icon
            menu.addItem(it)
        }
        if menu.items.isEmpty {
            menu.addItem(NSMenuItem(title: "（なし）", action: nil, keyEquivalent: ""))
        }
        menu.addItem(.separator())
        let clear = NSMenuItem(title: "メニューを消去", action: #selector(clearRecent(_:)), keyEquivalent: "")
        clear.target = self
        menu.addItem(clear)
    }

    func applicationDockMenu(_ sender: NSApplication) -> NSMenu? {
        let m = NSMenu()
        let n = NSMenuItem(title: "最近のフォルダ一覧", action: #selector(newWindow(_:)), keyEquivalent: "")
        n.target = self
        let o = NSMenuItem(title: "開く…", action: #selector(openDocument(_:)), keyEquivalent: "")
        o.target = self
        m.addItem(n)
        m.addItem(o)
        return m
    }

    private func buildMenu() {
        let main = NSMenu()
        func add(_ menu: NSMenu, _ title: String, _ action: Selector?, _ key: String = "",
                 _ mods: NSEvent.ModifierFlags = .command, target: AnyObject? = nil) {
            let it = NSMenuItem(title: title, action: action, keyEquivalent: key)
            it.keyEquivalentModifierMask = mods
            it.target = target
            menu.addItem(it)
        }
        func top(_ title: String) -> NSMenu {
            let item = NSMenuItem()
            let m = NSMenu(title: title)
            item.submenu = m
            main.addItem(item)
            return m
        }
        let appM = top("Media Viewer")
        add(appM, "Media Viewer について", #selector(NSApplication.orderFrontStandardAboutPanel(_:)))
        appM.addItem(.separator())
        let services = NSMenu(title: "サービス")
        let sItem = NSMenuItem(title: "サービス", action: nil, keyEquivalent: "")
        sItem.submenu = services
        appM.addItem(sItem)
        NSApp.servicesMenu = services
        appM.addItem(.separator())
        add(appM, "Media Viewer を隠す", #selector(NSApplication.hide(_:)), "h")
        add(appM, "ほかを隠す", #selector(NSApplication.hideOtherApplications(_:)), "h", [.command, .option])
        add(appM, "すべてを表示", #selector(NSApplication.unhideAllApplications(_:)))
        appM.addItem(.separator())
        add(appM, "Media Viewer を終了", #selector(NSApplication.terminate(_:)), "q")

        let file = top("ファイル")
        add(file, "最近のフォルダ一覧（新規ウインドウ）", #selector(newWindow(_:)), "n", target: self)
        add(file, "開く…", #selector(openDocument(_:)), "o", target: self)
        let recentItem = NSMenuItem(title: "最近使った項目を開く", action: nil, keyEquivalent: "")
        recentMenu.delegate = self
        recentItem.submenu = recentMenu
        file.addItem(recentItem)
        file.addItem(.separator())
        add(file, "閉じる", #selector(NSWindow.performClose(_:)), "w")
        add(file, "再読み込み", #selector(ViewerWindowController.reloadPage(_:)), "r")

        let edit = top("編集")
        add(edit, "取り消す", Selector(("undo:")), "z")
        add(edit, "やり直す", Selector(("redo:")), "z", [.command, .shift])
        edit.addItem(.separator())
        add(edit, "カット", #selector(NSText.cut(_:)), "x")
        add(edit, "コピー", #selector(NSText.copy(_:)), "c")
        add(edit, "ペースト", #selector(NSText.paste(_:)), "v")
        add(edit, "すべてを選択", #selector(NSText.selectAll(_:)), "a")

        let view = top("表示")
        add(view, "フルスクリーンにする", #selector(NSWindow.toggleFullScreen(_:)), "f", [.command, .control])

        let win = top("ウインドウ")
        add(win, "しまう", #selector(NSWindow.performMiniaturize(_:)), "m")
        add(win, "拡大／縮小", #selector(NSWindow.performZoom(_:)))
        win.addItem(.separator())
        add(win, "すべてを手前に移動", #selector(NSApplication.arrangeInFront(_:)))
        NSApp.windowsMenu = win

        NSApp.mainMenu = main
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
