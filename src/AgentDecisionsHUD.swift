import Cocoa
import WebKit

class HUDPanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }
}

class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, WKUIDelegate {
    var statusItem: NSStatusItem!
    var panel: HUDPanel!
    var webView: WKWebView!
    var serverProcess: Process?
    var isCompact = true
    var alwaysOnTop = true
    var pinMenuItem: NSMenuItem!
    var modeMenuItem: NSMenuItem!
    var loginMenuItem: NSMenuItem!

    let port = ProcessInfo.processInfo.environment["AGENT_HUD_PORT"] ?? "8790"
    var baseURL: String { "http://127.0.0.1:\(port)" }
    let launchAgentLabel = "io.agentdecisions.hud"
    var launchAgentPath: String {
        (NSHomeDirectory() as NSString).appendingPathComponent("Library/LaunchAgents/\(launchAgentLabel).plist")
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        setupMenuBar()
        setupFloatingPanel()
        ensureServerRunning { [weak self] in
            DispatchQueue.main.async {
                self?.loadCurrentMode()
                self?.updateBadge()
            }
        }
        Timer.scheduledTimer(withTimeInterval: 30.0, repeats: true) { [weak self] _ in
            self?.updateBadge()
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        if let proc = serverProcess, proc.isRunning {
            proc.terminate()
        }
    }

    func ensureServerRunning(completion: @escaping () -> Void) {
        checkHealth { [weak self] healthy in
            guard let self = self else { return }
            if healthy {
                completion()
                return
            }
            self.startBundledServer()
            self.waitForHealth(retries: 30, completion: completion)
        }
    }

    func checkHealth(completion: @escaping (Bool) -> Void) {
        guard let url = URL(string: "\(baseURL)/health") else { completion(false); return }
        var req = URLRequest(url: url)
        req.timeoutInterval = 1.0
        URLSession.shared.dataTask(with: req) { _, resp, _ in
            let ok = (resp as? HTTPURLResponse)?.statusCode == 200
            completion(ok)
        }.resume()
    }

    func waitForHealth(retries: Int, completion: @escaping () -> Void) {
        if retries <= 0 { completion(); return }
        checkHealth { [weak self] ok in
            if ok {
                completion()
            } else {
                DispatchQueue.global().asyncAfter(deadline: .now() + 0.25) {
                    self?.waitForHealth(retries: retries - 1, completion: completion)
                }
            }
        }
    }

    func startBundledServer() {
        guard let resDir = Bundle.main.resourcePath else { return }
        let serverScript = (resDir as NSString).appendingPathComponent("server.py")
        guard FileManager.default.fileExists(atPath: serverScript) else { return }

        let pythonCandidates = ["/usr/bin/python3", "/opt/homebrew/bin/python3", "/usr/local/bin/python3"]
        let pythonPath = pythonCandidates.first(where: { FileManager.default.isExecutableFile(atPath: $0) }) ?? "/usr/bin/python3"

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: pythonPath)
        proc.arguments = [serverScript]
        var env = ProcessInfo.processInfo.environment
        env["AGENT_HUD_PORT"] = port
        env["PYTHONUNBUFFERED"] = "1"
        proc.environment = env
        proc.standardOutput = FileHandle.nullDevice
        proc.standardError = FileHandle.nullDevice
        do {
            try proc.run()
            serverProcess = proc
        } catch {
            // Keep UI responsive even if server launch fails
        }
    }

    func setupMenuBar() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let btn = statusItem.button {
            btn.title = "◆ …"
            btn.font = NSFont.monospacedDigitSystemFont(ofSize: 12.5, weight: .semibold)
        }
        let menu = NSMenu()

        let toggleItem = NSMenuItem(title: "Show / Hide Floating HUD", action: #selector(togglePanel), keyEquivalent: "h")
        toggleItem.target = self
        menu.addItem(toggleItem)

        modeMenuItem = NSMenuItem(title: "Switch to Full Panel (920×700)", action: #selector(toggleMode), keyEquivalent: "m")
        modeMenuItem.target = self
        menu.addItem(modeMenuItem)

        pinMenuItem = NSMenuItem(title: "Always on Top", action: #selector(toggleAlwaysOnTop), keyEquivalent: "p")
        pinMenuItem.target = self
        pinMenuItem.state = .on
        menu.addItem(pinMenuItem)

        loginMenuItem = NSMenuItem(title: "Launch at Login", action: #selector(toggleLaunchAtLogin), keyEquivalent: "")
        loginMenuItem.target = self
        loginMenuItem.state = FileManager.default.fileExists(atPath: launchAgentPath) ? .on : .off
        menu.addItem(loginMenuItem)

        menu.addItem(NSMenuItem.separator())

        let browserItem = NSMenuItem(title: "Open in Browser (localhost:\(port))", action: #selector(openInBrowser), keyEquivalent: "o")
        browserItem.target = self
        menu.addItem(browserItem)

        let refreshItem = NSMenuItem(title: "Refresh Data Now", action: #selector(refreshNow), keyEquivalent: "r")
        refreshItem.target = self
        menu.addItem(refreshItem)

        menu.addItem(NSMenuItem.separator())

        let quitItem = NSMenuItem(title: "Quit Agent Decisions HUD", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        menu.addItem(quitItem)

        statusItem.menu = menu
    }

    func setupFloatingPanel() {
        let screen = NSScreen.main?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        let w: CGFloat = 390
        let h: CGFloat = 264
        let rect = NSRect(x: screen.maxX - w - 20, y: screen.maxY - h - 20, width: w, height: h)

        panel = HUDPanel(
            contentRect: rect,
            styleMask: [.titled, .closable, .resizable, .utilityWindow, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        panel.title = "Agent Decisions"
        panel.isFloatingPanel = true
        panel.level = .floating
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        panel.hidesOnDeactivate = false
        panel.isMovableByWindowBackground = true
        panel.titlebarAppearsTransparent = true
        panel.delegate = self

        let config = WKWebViewConfiguration()
        webView = WKWebView(frame: panel.contentView!.bounds, configuration: config)
        webView.autoresizingMask = [.width, .height]
        webView.uiDelegate = self
        panel.contentView?.addSubview(webView)
        panel.orderFront(nil)
    }

    // Handle window.open('/') inside compact HUD by opening default browser
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration, for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = navigationAction.request.url {
            NSWorkspace.shared.open(url)
        }
        return nil
    }

    func loadCurrentMode() {
        let urlStr = isCompact ? "\(baseURL)/?hud=1" : "\(baseURL)/"
        if let url = URL(string: urlStr) {
            webView.load(URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData))
        }
    }

    @objc func togglePanel() {
        if panel.isVisible {
            panel.orderOut(nil)
        } else {
            panel.orderFront(nil)
            updateBadge()
        }
    }

    @objc func toggleMode() {
        isCompact.toggle()
        let cur = panel.frame
        let newW: CGFloat = isCompact ? 390 : 920
        let newH: CGFloat = isCompact ? 264 : 700
        let newX = max(20, cur.maxX - newW)
        let newY = max(20, cur.maxY - newH)
        panel.setFrame(NSRect(x: newX, y: newY, width: newW, height: newH), display: true, animate: true)
        modeMenuItem.title = isCompact ? "Switch to Full Panel (920×700)" : "Switch to Compact HUD (390×264)"
        loadCurrentMode()
        panel.orderFront(nil)
    }

    @objc func toggleAlwaysOnTop() {
        alwaysOnTop.toggle()
        panel.level = alwaysOnTop ? .floating : .normal
        pinMenuItem.state = alwaysOnTop ? .on : .off
    }

    @objc func toggleLaunchAtLogin() {
        let fm = FileManager.default
        if fm.fileExists(atPath: launchAgentPath) {
            try? fm.removeItem(atPath: launchAgentPath)
            loginMenuItem.state = .off
        } else if let exePath = Bundle.main.executablePath {
            let dir = (launchAgentPath as NSString).deletingLastPathComponent
            try? fm.createDirectory(atPath: dir, withIntermediateDirectories: true)
            let plist: [String: Any] = [
                "Label": launchAgentLabel,
                "ProgramArguments": [exePath],
                "RunAtLoad": true,
                "KeepAlive": false
            ]
            if let data = try? PropertyListSerialization.data(fromPropertyList: plist, format: .xml, options: 0) {
                try? data.write(to: URL(fileURLWithPath: launchAgentPath))
                loginMenuItem.state = .on
            }
        }
    }

    @objc func openInBrowser() {
        if let url = URL(string: baseURL) {
            NSWorkspace.shared.open(url)
        }
    }

    @objc func refreshNow() {
        guard let url = URL(string: "\(baseURL)/api/refresh") else { return }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        URLSession.shared.dataTask(with: req) { [weak self] _, _, _ in
            DispatchQueue.main.async {
                self?.loadCurrentMode()
                self?.updateBadge()
            }
        }.resume()
    }

    func formatCompact(_ n: Int) -> String {
        if n >= 1_000_000 { return String(format: "%.1fM", Double(n) / 1_000_000.0) }
        if n >= 1_000 { return String(format: "%.1fk", Double(n) / 1_000.0) }
        return "\(n)"
    }

    func updateBadge() {
        guard let url = URL(string: "\(baseURL)/api/stats") else { return }
        URLSession.shared.dataTask(with: url) { [weak self] data, _, _ in
            guard let self = self,
                  let data = data,
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let today = obj["today_summary"] as? [String: Any],
                  let eff = today["eff"] as? Int else { return }
            let toks = today["tokens"] as? Int ?? 0
            let title = toks > 0 ? "◆ \(eff) · \(self.formatCompact(toks))" : "◆ \(eff)"
            DispatchQueue.main.async {
                self.statusItem.button?.title = title
            }
        }.resume()
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        panel.orderOut(nil)
        return false
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.run()
