// app_main.swift
// Native macOS Desktop Host for K&F Video Delivery Studio.
// Provides:
// - Frameless translucent titlebar macOS window (Apple HIG)
// - Native Finder drag-and-drop delivering exact local file/folder paths (zero-copy)
// - Native NSOpenPanel file/folder/bundle picker (.fcpxmld supported!)
// - Native Finder reveal & macOS UserNotifications
// - Managed lifecycle for the local cross-platform Python/FFmpeg engine server

import AppKit
import Foundation
import UserNotifications
import WebKit

class DropEnabledWebView: WKWebView {
    var onFilesDropped: (([String]) -> Void)?

    override init(frame: CGRect, configuration: WKWebViewConfiguration) {
        super.init(frame: frame, configuration: configuration)
        registerForDraggedTypes([.fileURL])
    }

    required init?(coder: NSCoder) {
        super.init(coder: coder)
        registerForDraggedTypes([.fileURL])
    }

    override func mouseDown(with event: NSEvent) {
        // Allow native window drag from the top 34px titlebar strip even before JS loads.
        // Note: WKWebView uses flipped coordinates (y=0 at top), so check `isFlipped`!
        let pt = convert(event.locationInWindow, from: nil)
        let fromTop = isFlipped ? pt.y : (bounds.height - pt.y)
        if fromTop >= 0 && fromTop <= 34 && pt.x >= 76 && pt.x <= 214 {
            window?.performDrag(with: event)
            return
        }
        super.mouseDown(with: event)
    }

    override func draggingEntered(_ sender: NSDraggingInfo) -> NSDragOperation {
        return .copy
    }

    override func performDragOperation(_ sender: NSDraggingInfo) -> Bool {
        let pb = sender.draggingPasteboard
        guard let urls = pb.readObjects(forClasses: [NSURL.self], options: [.urlReadingFileURLsOnly: true]) as? [URL],
              !urls.isEmpty else {
            return false
        }
        let paths = urls.map { $0.path }
        onFilesDropped?(paths)
        return true
    }
}

class AppDelegate: NSObject, NSApplicationDelegate, WKScriptMessageHandler, WKNavigationDelegate {
    var window: NSWindow!
    var webView: DropEnabledWebView!
    var engineProcess: Process?
    var enginePort: Int = 0

    func readVersionTuple(in dir: URL) -> [Int] {
        let vf = dir.appendingPathComponent("VERSION.json")
        guard let data = try? Data(contentsOf: vf),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let ver = obj["version"] as? String else {
            return [0, 0, 0]
        }
        let cleaned = ver.trimmingCharacters(in: .whitespacesAndNewlines)
            .trimmingCharacters(in: CharacterSet(charactersIn: "vV"))
            .components(separatedBy: "-").first ?? "0.0.0"
        var parts = cleaned.split(separator: ".").map { Int($0) ?? 0 }
        while parts.count < 3 { parts.append(0) }
        return Array(parts.prefix(4))
    }

    func isNewerVersion(_ a: [Int], than b: [Int]) -> Bool {
        let n = max(a.count, b.count)
        for i in 0..<n {
            let av = i < a.count ? a[i] : 0
            let bv = i < b.count ? b[i] : 0
            if av != bv { return av > bv }
        }
        return false
    }

    func embeddedResourcesRoot() -> URL? {
        guard let res = Bundle.main.resourceURL else { return nil }
        let embedded = res.appendingPathComponent("kf-delivery-studio")
        if FileManager.default.fileExists(atPath: embedded.appendingPathComponent("engine/server.py").path) {
            return embedded
        }
        return nil
    }

    func resolveProjectRoot() -> URL {
        // 1. Dev workspace sibling `kf-delivery-studio/`
        let bundleURL = Bundle.main.bundleURL
        let sibling = bundleURL.deletingLastPathComponent().appendingPathComponent("kf-delivery-studio")
        if FileManager.default.fileExists(atPath: sibling.appendingPathComponent("engine/server.py").path) {
            return sibling
        }
        // 2. Compare user-space live hot-update dir vs embedded `.app` Resources; pick whichever is newer
        let embedded = embeddedResourcesRoot()
        let liveApp = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/KFVideoDeliveryStudio/live_app/kf-delivery-studio")
        let hasLive = FileManager.default.fileExists(atPath: liveApp.appendingPathComponent("engine/server.py").path)
        if hasLive {
            if let emb = embedded {
                let liveVer = readVersionTuple(in: liveApp)
                let embVer = readVersionTuple(in: emb)
                if isNewerVersion(liveVer, than: embVer) {
                    return liveApp
                }
                return emb
            }
            return liveApp
        }
        if let emb = embedded {
            return emb
        }
        return URL(fileURLWithPath: FileManager.default.currentDirectoryPath)
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        setupMainMenu()
        setupWindow()
        startEngineServer()
    }

    func applicationWillTerminate(_ notification: Notification) {
        stopEngineServer()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        return true
    }

    func setupMainMenu() {
        let mainMenu = NSMenu()
        let appItem = NSMenuItem()
        mainMenu.addItem(appItem)
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "关于 K&F Video Delivery Studio", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "退出 K&F Video Delivery Studio", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu

        // Edit menu so Cmd+C / Cmd+V / Cmd+A / Cmd+Z work natively inside WKWebView inputs
        let editItem = NSMenuItem()
        mainMenu.addItem(editItem)
        let editMenu = NSMenu(title: "编辑")
        editMenu.addItem(withTitle: "撤销", action: Selector(("undo:")), keyEquivalent: "z")
        editMenu.addItem(withTitle: "重做", action: Selector(("redo:")), keyEquivalent: "Z")
        editMenu.addItem(.separator())
        editMenu.addItem(withTitle: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "拷贝", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "全选", action: #selector(handleSelectAll(_:)), keyEquivalent: "a")
        editItem.submenu = editMenu

        NSApp.mainMenu = mainMenu
    }

    @objc func handleSelectAll(_ sender: Any?) {
        webView?.evaluateJavaScript("window.__handleSelectAll ? window.__handleSelectAll() : false") { handled, _ in
            if (handled as? Bool) != true {
                NSApp.sendAction(#selector(NSText.selectAll(_:)), to: nil, from: sender)
            }
        }
    }

    func setupWindow() {
        let rect = NSRect(x: 0, y: 0, width: 1280, height: 820)
        window = NSWindow(
            contentRect: rect,
            styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
            backing: .buffered,
            defer: false
        )
        window.title = "K&F Video Delivery Studio"
        window.titleVisibility = .hidden
        window.titlebarAppearsTransparent = true
        window.isMovableByWindowBackground = true
        window.backgroundColor = NSColor.windowBackgroundColor
        window.minSize = NSSize(width: 1020, height: 680)
        window.center()

        let cfg = WKWebViewConfiguration()
        cfg.userContentController.add(self, name: "native")
        cfg.preferences.setValue(true, forKey: "developerExtrasEnabled")

        webView = DropEnabledWebView(frame: rect, configuration: cfg)
        webView.autoresizingMask = [.width, .height]
        webView.navigationDelegate = self
        webView.onFilesDropped = { [weak self] paths in
            self?.sendDropToJS(paths: paths)
        }

        window.contentView = webView
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    func startEngineServer() {
        let projectRoot = resolveProjectRoot()
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        proc.arguments = ["-u", "-m", "engine.server", "--port", "0"]
        proc.currentDirectoryURL = projectRoot

        var env = ProcessInfo.processInfo.environment
        let basePath = env["PATH"] ?? "/usr/bin:/bin"
        env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:\(basePath)"
        env["PYTHONUNBUFFERED"] = "1"
        env["KF_APP_BUNDLE_PATH"] = Bundle.main.bundlePath
        if let emb = embeddedResourcesRoot() {
            env["KF_EMBEDDED_RESOURCES_ROOT"] = emb.path
        }
        proc.environment = env

        let outPipe = Pipe()
        proc.standardOutput = outPipe
        proc.standardError = FileHandle.standardError

        outPipe.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            guard !data.isEmpty, let text = String(data: data, encoding: .utf8) else { return }
            for line in text.components(separatedBy: .newlines) {
                if line.hasPrefix("KF_STUDIO_READY port="),
                   let portStr = line.components(separatedBy: "=").last,
                   let port = Int(portStr.trimmingCharacters(in: .whitespacesAndNewlines)) {
                    DispatchQueue.main.async {
                        self?.enginePort = port
                        if let url = URL(string: "http://127.0.0.1:\(port)/") {
                            self?.webView.load(URLRequest(url: url))
                        }
                    }
                    outPipe.fileHandleForReading.readabilityHandler = nil
                }
            }
        }

        do {
            try proc.run()
            self.engineProcess = proc
        } catch {
            let alert = NSAlert()
            alert.messageText = "启动本地渲染引擎失败"
            alert.informativeText = error.localizedDescription
            alert.runModal()
        }
    }

    func stopEngineServer() {
        if let proc = engineProcess, proc.isRunning {
            proc.terminate()
        }
        engineProcess = nil
    }

    func sendDropToJS(paths: [String]) {
        guard let data = try? JSONSerialization.data(withJSONObject: paths),
              let jsonStr = String(data: data, encoding: .utf8) else { return }
        DispatchQueue.main.async {
            self.webView.evaluateJavaScript("window.__onNativeDrop && window.__onNativeDrop(\(jsonStr));", completionHandler: nil)
        }
    }

    func sendCallbackToJS(cbId: String, result: Any) {
        guard let data = try? JSONSerialization.data(withJSONObject: result),
              let jsonStr = String(data: data, encoding: .utf8) else { return }
        DispatchQueue.main.async {
            self.webView.evaluateJavaScript("window.__nativeCallback && window.__nativeCallback('\(cbId)', \(jsonStr));", completionHandler: nil)
        }
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard let body = message.body as? [String: Any],
              let action = body["action"] as? String,
              let cbId = body["cbId"] as? String else { return }
        let payload = body["payload"] as? [String: Any] ?? [:]

        switch action {
        case "startDrag":
            if let evt = NSApp.currentEvent {
                window.performDrag(with: evt)
            }
            sendCallbackToJS(cbId: cbId, result: ["ok": true])

        case "toggleZoom":
            window.performZoom(nil)
            sendCallbackToJS(cbId: cbId, result: ["ok": true])

        case "pickFile":
            let panel = NSOpenPanel()
            panel.title = (payload["title"] as? String) ?? "选择文件"
            panel.canChooseFiles = (payload["allowFiles"] as? Bool) ?? true
            panel.canChooseDirectories = (payload["allowDirs"] as? Bool) ?? false
            panel.allowsMultipleSelection = false
            panel.treatsFilePackagesAsDirectories = false
            panel.beginSheetModal(for: window) { [weak self] resp in
                if resp == .OK {
                    let paths = panel.urls.map { $0.path }
                    self?.sendCallbackToJS(cbId: cbId, result: ["paths": paths])
                } else {
                    self?.sendCallbackToJS(cbId: cbId, result: ["paths": []])
                }
            }

        case "openInFinder":
            if let path = payload["path"] as? String {
                let url = URL(fileURLWithPath: path)
                var isDir: ObjCBool = false
                if FileManager.default.fileExists(atPath: path, isDirectory: &isDir) {
                    if isDir.boolValue {
                        NSWorkspace.shared.open(url)
                    } else {
                        NSWorkspace.shared.activateFileViewerSelecting([url])
                    }
                    sendCallbackToJS(cbId: cbId, result: ["ok": true])
                    return
                }
            }
            sendCallbackToJS(cbId: cbId, result: ["ok": false])

        case "notify":
            let title = (payload["title"] as? String) ?? "K&F Video Delivery Studio"
            let msg = (payload["body"] as? String) ?? ""
            let center = UNUserNotificationCenter.current()
            center.requestAuthorization(options: [.alert, .sound]) { granted, _ in
                if granted {
                    let content = UNMutableNotificationContent()
                    content.title = title
                    content.body = msg
                    content.sound = .default
                    let req = UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil)
                    center.add(req, withCompletionHandler: nil)
                }
            }
            sendCallbackToJS(cbId: cbId, result: ["ok": true])

        case "relaunchApp":
            let hotReload = (payload["hot_reload"] as? Bool) ?? false
            let isTranslocated = Bundle.main.bundlePath.contains("/AppTranslocation/")
            if hotReload || isTranslocated {
                // App is running in a read-only mount (e.g. App Translocation):
                // hot-restart the embedded Python engine in-process so it boots the newly installed live_app!
                sendCallbackToJS(cbId: cbId, result: ["ok": true, "mode": "hot_reload"])
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.25) { [weak self] in
                    self?.stopEngineServer()
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.35) { [weak self] in
                        self?.startEngineServer()
                    }
                }
                return
            }
            let bundlePath = (payload["app_bundle"] as? String) ?? Bundle.main.bundlePath
            let targetPath = bundlePath.isEmpty ? Bundle.main.bundlePath : bundlePath
            let launcher = Process()
            launcher.executableURL = URL(fileURLWithPath: "/bin/zsh")
            launcher.arguments = ["-c", "sleep 1.2 && open -n \"\(targetPath.replacingOccurrences(of: "\"", with: "\\\""))\""]
            try? launcher.run()
            sendCallbackToJS(cbId: cbId, result: ["ok": true])
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.15) {
                NSApp.terminate(nil)
            }

        case "openExternal":
            if let urlStr = payload["url"] as? String, let url = URL(string: urlStr) {
                NSWorkspace.shared.open(url)
                sendCallbackToJS(cbId: cbId, result: ["ok": true])
            } else {
                sendCallbackToJS(cbId: cbId, result: ["ok": false])
            }

        default:
            sendCallbackToJS(cbId: cbId, result: ["ok": false])
        }
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let delegate = AppDelegate()
app.delegate = delegate
app.run()
