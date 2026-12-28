import Cocoa
import ApplicationServices
import Foundation

// Unified macOS Accessibility (AXUIElement) Desktop Engine for Cursor and VS Code (Copilot).
// - Auto-wakes Electron Chromium AX trees via AXEnhancedUserInterface = true
// - Extracts structured user/assistant turns (no raw AX soup) and interactive pending_actions
// - Zero-focus direct AXValue + AXPress send path with clipboard- & focus-preserving fallback
// - Adaptive completion wait with early exit (code 4) when approval/question cards appear
// - Strict stream separation: JSON on stdout, diagnostics on stderr

// MARK: - CLI Args & JSON Helpers

let cliArgs = Array(CommandLine.arguments.dropFirst())
let subcommand = cliArgs.first ?? "discover"

func argVal(_ flag: String) -> String? {
    guard let idx = cliArgs.firstIndex(of: flag), idx + 1 < cliArgs.count else { return nil }
    return cliArgs[idx + 1]
}

func hasFlag(_ flag: String) -> Bool {
    return cliArgs.contains(flag)
}

func emitJson(_ obj: [String: Any]) {
    let opts: JSONSerialization.WritingOptions = hasFlag("--compact") ? [.sortedKeys] : [.prettyPrinted, .sortedKeys]
    if let data = try? JSONSerialization.data(withJSONObject: obj, options: opts),
       let str = String(data: data, encoding: .utf8) {
        print(str)
    }
}

func fail(_ msg: String, hint: String? = nil, code: Int32 = 1, extra: [String: Any] = [:]) -> Never {
    fputs("ERROR: \(msg)\n", stderr)
    if let h = hint { fputs("HINT: \(h)\n", stderr) }
    var obj: [String: Any] = ["ok": false, "error": msg]
    if let h = hint { obj["hint"] = h }
    for (k, v) in extra { obj[k] = v }
    emitJson(obj)
    exit(code)
}

func printHelp() {
    print("""
desktop-ax-driver — Unified macOS Desktop Accessibility Engine for Cursor & VS Code Copilot

Usage:
  desktop-ax-driver discover  [--app cursor|vscode] [--compact]
  desktop-ax-driver status    --app cursor|vscode [--window <sub|idx>] [--compact]
  desktop-ax-driver read      --app cursor|vscode [--window <sub|idx>] [--turns <N>] [--compact]
  desktop-ax-driver new-chat  --app cursor|vscode [--window <sub|idx>] [--workspace-name <name>] [--compact]
  desktop-ax-driver send      --app cursor|vscode --file <path> [--window <sub|idx>] [--verify <str>] [--wait <sec>] [--no-restore-focus] [--no-focus-fallback] [--compact]
  desktop-ax-driver wait      --app cursor|vscode [--window <sub|idx>] [--wait <sec>] [--no-restore-focus] [--compact]
  desktop-ax-driver click     --app cursor|vscode (--action-id <id> | --label <sub >) [--window <sub|idx>] [--wait <sec>] [--no-restore-focus] [--compact]
  desktop-ax-driver cancel    --app cursor|vscode [--window <sub|idx>] [--compact]
  desktop-ax-driver window-op --app cursor|vscode --op <inspect|raise|minimize|unminimize|set-frame|cover-with> [--window <sub|idx>] [--frame x,y,w,h] [--other-app cursor|vscode] [--other-window <sub>] [--mode full|partial] [--compact]
  desktop-ax-driver --help

Exit codes:
  0  Success
  1  Config, permission, app-not-running, or UI element error
  2  Wait timeout reached before completion
  4  Stopped early: target is waiting for user/card interaction (approval or question)
""")
}

if subcommand == "--help" || subcommand == "-h" || subcommand == "help" || hasFlag("--help") || hasFlag("-h") {
    printHelp()
    exit(0)
}

// MARK: - Low-Level AX Utilities

func axAttr(_ el: AXUIElement, _ attr: String) -> AnyObject? {
    var val: AnyObject?
    if AXUIElementCopyAttributeValue(el, attr as CFString, &val) == .success { return val }
    return nil
}

func axStr(_ el: AXUIElement, _ attr: String) -> String {
    return (axAttr(el, attr) as? String) ?? ""
}

func axBool(_ el: AXUIElement, _ attr: String) -> Bool {
    if let b = axAttr(el, attr) as? Bool { return b }
    if let n = axAttr(el, attr) as? NSNumber { return n.boolValue }
    return false
}

func axChildren(_ el: AXUIElement) -> [AXUIElement] {
    return (axAttr(el, kAXChildrenAttribute) as? [AXUIElement]) ?? []
}

func axClasses(_ el: AXUIElement) -> [String] {
    return (axAttr(el, "AXDOMClassList") as? [String]) ?? []
}

func axHasClass(_ el: AXUIElement, _ substr: String) -> Bool {
    for c in axClasses(el) {
        if c == substr || c.contains(substr) { return true }
    }
    return false
}

func axClassString(_ el: AXUIElement) -> String {
    return axClasses(el).joined(separator: " ")
}

func axRole(_ el: AXUIElement) -> String { axStr(el, kAXRoleAttribute) }
func axDesc(_ el: AXUIElement) -> String { axStr(el, kAXDescriptionAttribute) }
func axTitle(_ el: AXUIElement) -> String { axStr(el, kAXTitleAttribute) }
func axValueStr(_ el: AXUIElement) -> String { axStr(el, kAXValueAttribute) }

func axEnabled(_ el: AXUIElement) -> Bool {
    if let v = axAttr(el, kAXEnabledAttribute) as? NSNumber { return v.boolValue }
    return true
}

func axWindowFrame(_ win: AXUIElement) -> CGRect {
    var pos = CGPoint.zero
    var sz = CGSize.zero
    if let pVal = axAttr(win, kAXPositionAttribute), CFGetTypeID(pVal) == AXValueGetTypeID() {
        AXValueGetValue(pVal as! AXValue, .cgPoint, &pos)
    }
    if let sVal = axAttr(win, kAXSizeAttribute), CFGetTypeID(sVal) == AXValueGetTypeID() {
        AXValueGetValue(sVal as! AXValue, .cgSize, &sz)
    }
    return CGRect(origin: pos, size: sz)
}

func axVisibleRect(for screen: NSScreen) -> CGRect {
    let h0 = NSScreen.screens.first?.frame.height ?? screen.frame.height
    let vf = screen.visibleFrame
    return CGRect(x: vf.minX, y: h0 - vf.maxY, width: vf.width, height: vf.height)
}

func axFullRect(for screen: NSScreen) -> CGRect {
    let h0 = NSScreen.screens.first?.frame.height ?? screen.frame.height
    let f = screen.frame
    return CGRect(x: f.minX, y: h0 - f.maxY, width: f.width, height: f.height)
}

func setWindowFrame(_ win: AXUIElement, rect: CGRect) {
    // Electron ignores AXSize/AXPosition writes while AXEnhancedUserInterface is on, so pause it
    var pid: pid_t = 0
    AXUIElementGetPid(win, &pid)
    let appEl = AXUIElementCreateApplication(pid)
    let wasEnhanced = axBool(appEl, "AXEnhancedUserInterface")
    func hasTextInput() -> Bool {
        return findFirst(win, maxDepth: 50, maxNodes: 12000, match: { axRole($0) == "AXTextArea" }) != nil
    }
    let hadTextInput = wasEnhanced && hasTextInput()
    if wasEnhanced {
        AXUIElementSetAttributeValue(appEl, "AXEnhancedUserInterface" as CFString, false as CFBoolean)
    }
    defer {
        if wasEnhanced {
            AXUIElementSetAttributeValue(appEl, "AXEnhancedUserInterface" as CFString, true as CFBoolean)
            // Chromium rebuilds the DOM tree asynchronously (observed 1-4s)
            let deadline = Date().addingTimeInterval(6.0)
            while hadTextInput && Date() < deadline && !hasTextInput() {
                RunLoop.current.run(until: Date().addingTimeInterval(0.2))
            }
        }
    }

    let cur = axWindowFrame(win)
    let curScreen = NSScreen.screens.first(where: { axFullRect(for: $0).intersects(cur) })
    let dstScreen = NSScreen.screens.first(where: { axFullRect(for: $0).intersects(rect) })
    let crossingDisplays = (curScreen != nil && dstScreen != nil && curScreen !== dstScreen)

    var pt = rect.origin
    var sz = rect.size
    if crossingDisplays {
        // Move to destination display first, let macOS settle space/scale, then apply exact size & position
        if let pVal = AXValueCreate(.cgPoint, &pt) {
            AXUIElementSetAttributeValue(win, kAXPositionAttribute as CFString, pVal)
        }
        RunLoop.current.run(until: Date().addingTimeInterval(0.18))
        if let sVal = AXValueCreate(.cgSize, &sz) {
            AXUIElementSetAttributeValue(win, kAXSizeAttribute as CFString, sVal)
        }
        if let pVal = AXValueCreate(.cgPoint, &pt) {
            AXUIElementSetAttributeValue(win, kAXPositionAttribute as CFString, pVal)
        }
        return
    }

    if sz.width < cur.width || sz.height < cur.height {
        if let sVal = AXValueCreate(.cgSize, &sz) {
            AXUIElementSetAttributeValue(win, kAXSizeAttribute as CFString, sVal)
        }
    }
    if let pVal = AXValueCreate(.cgPoint, &pt) {
        AXUIElementSetAttributeValue(win, kAXPositionAttribute as CFString, pVal)
    }
    if let sVal = AXValueCreate(.cgSize, &sz) {
        AXUIElementSetAttributeValue(win, kAXSizeAttribute as CFString, sVal)
    }
    if let pVal = AXValueCreate(.cgPoint, &pt) {
        AXUIElementSetAttributeValue(win, kAXPositionAttribute as CFString, pVal)
    }
}

struct WindowGeometryInfo {
    let state: String // foreground_top | behind_other_windows | partially_occluded | background_unoccluded | minimized | hidden
    let minimized: Bool
    let hidden: Bool
    let maximized: Bool
    let occlusionRatio: Double
    let bounds: CGRect
    let occludedBy: [String]

    func toDict() -> [String: Any] {
        return [
            "windowState": state,
            "minimized": minimized,
            "hidden": hidden,
            "maximized": maximized,
            "occlusionRatio": (occlusionRatio * 100.0).rounded() / 100.0,
            "bounds": [
                "x": Int(bounds.origin.x.rounded()),
                "y": Int(bounds.origin.y.rounded()),
                "w": Int(bounds.size.width.rounded()),
                "h": Int(bounds.size.height.rounded())
            ],
            "occludedBy": occludedBy
        ]
    }
}

func rectOverlapFraction(target: CGRect, coverers: [CGRect]) -> Double {
    guard target.width > 1 && target.height > 1 else { return 0.0 }
    if coverers.isEmpty { return 0.0 }
    // Deterministic 20x20 grid sampling gives exact union coverage across arbitrary overlapping windows in <0.1ms
    let cols = 20
    let rows = 20
    var covered = 0
    let dx = target.width / CGFloat(cols)
    let dy = target.height / CGFloat(rows)
    for r in 0..<rows {
        let py = target.minY + (CGFloat(r) + 0.5) * dy
        for c in 0..<cols {
            let px = target.minX + (CGFloat(c) + 0.5) * dx
            let pt = CGPoint(x: px, y: py)
            if coverers.contains(where: { $0.contains(pt) }) {
                covered += 1
            }
        }
    }
    return Double(covered) / Double(cols * rows)
}

func inspectWindowGeometry(app: NSRunningApplication, window: AXUIElement) -> WindowGeometryInfo {
    let minimized = axBool(window, kAXMinimizedAttribute)
    let hidden = app.isHidden
    let frame = axWindowFrame(window)

    var maximized = false
    let hostScreen = NSScreen.screens.first(where: { axFullRect(for: $0).intersects(frame) }) ?? NSScreen.screens.first
    if let scr = hostScreen {
        let vf = axVisibleRect(for: scr)
        maximized = (frame.width >= vf.width * 0.94) && (frame.height >= vf.height * 0.90)
    }

    if minimized {
        return WindowGeometryInfo(state: "minimized", minimized: true, hidden: hidden, maximized: maximized, occlusionRatio: 1.0, bounds: frame, occludedBy: [])
    }
    if hidden {
        return WindowGeometryInfo(state: "hidden", minimized: false, hidden: true, maximized: maximized, occlusionRatio: 1.0, bounds: frame, occludedBy: [])
    }

    let rawList = (CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]]) ?? []
    var coverRects: [CGRect] = []
    var coverOwners: [String] = []
    var matchedSelf = false
    let targetPid = Int(app.processIdentifier)

    for info in rawList {
        let layer = (info[kCGWindowLayer as String] as? Int) ?? 0
        if layer != 0 { continue }
        let alpha = (info[kCGWindowAlpha as String] as? Double) ?? 1.0
        if alpha < 0.05 { continue }
        guard let bDict = info[kCGWindowBounds as String] as? [String: Any],
              let bx = bDict["X"] as? CGFloat,
              let by = bDict["Y"] as? CGFloat,
              let bw = bDict["Width"] as? CGFloat,
              let bh = bDict["Height"] as? CGFloat else { continue }
        if bw < 40 || bh < 40 { continue }
        let rect = CGRect(x: bx, y: by, width: bw, height: bh)
        let ownerPid = (info[kCGWindowOwnerPID as String] as? Int) ?? -1
        let ownerName = (info[kCGWindowOwnerName as String] as? String) ?? "Window"

        if ownerPid == targetPid {
            let tol: CGFloat = 24
            if abs(rect.minX - frame.minX) <= tol && abs(rect.minY - frame.minY) <= tol &&
               abs(rect.width - frame.width) <= tol && abs(rect.height - frame.height) <= tol {
                matchedSelf = true
                break
            }
        }
        // Any normal window above ours in front-to-back CGWindowList order that intersects our frame occludes it
        if rect.intersects(frame) {
            coverRects.append(rect)
            if !coverOwners.contains(ownerName) {
                coverOwners.append(ownerName)
            }
        }
    }

    let ratio = matchedSelf ? rectOverlapFraction(target: frame, coverers: coverRects) : 0.0
    let appEl = AXUIElementCreateApplication(app.processIdentifier)
    let isFrontmost = axBool(appEl, kAXFrontmostAttribute)
    let state: String
    if ratio >= 0.85 {
        state = "behind_other_windows"
    } else if ratio >= 0.05 {
        state = "partially_occluded"
    } else if isFrontmost && coverRects.isEmpty {
        state = "foreground_top"
    } else if !coverRects.isEmpty {
        state = "partially_occluded"
    } else {
        state = "background_unoccluded"
    }
    return WindowGeometryInfo(state: state, minimized: false, hidden: false, maximized: maximized, occlusionRatio: ratio, bounds: frame, occludedBy: coverOwners)
}

struct ClipboardSnapshot {
    let items: [[(NSPasteboard.PasteboardType, Data)]]

    static func capture() -> ClipboardSnapshot {
        let pb = NSPasteboard.general
        var captured: [[(NSPasteboard.PasteboardType, Data)]] = []
        for item in pb.pasteboardItems ?? [] {
            var pairs: [(NSPasteboard.PasteboardType, Data)] = []
            for t in item.types {
                if let d = item.data(forType: t) {
                    pairs.append((t, d))
                }
            }
            if !pairs.isEmpty { captured.append(pairs) }
        }
        return ClipboardSnapshot(items: captured)
    }

    func restore() {
        let pb = NSPasteboard.general
        pb.clearContents()
        guard !items.isEmpty else { return }
        var pbItems: [NSPasteboardItem] = []
        for pairs in items {
            let item = NSPasteboardItem()
            for (t, d) in pairs {
                item.setData(d, forType: t)
            }
            pbItems.append(item)
        }
        pb.writeObjects(pbItems)
    }
}

func liveFrontmostApp() -> NSRunningApplication? {
    RunLoop.current.run(until: Date().addingTimeInterval(0.02))
    for app in NSWorkspace.shared.runningApplications where app.activationPolicy == .regular {
        let el = AXUIElementCreateApplication(app.processIdentifier)
        if axBool(el, kAXFrontmostAttribute) {
            return app
        }
    }
    return NSWorkspace.shared.frontmostApplication
}

struct WindowRestoreContext {
    let prevFrontApp: NSRunningApplication?
    let prevFocusedWindow: AXUIElement?
    let targetApp: NSRunningApplication
    let targetWindow: AXUIElement
    let wasMinimized: Bool
    let wasHidden: Bool

    static func capture(targetApp: NSRunningApplication, targetWindow: AXUIElement) -> WindowRestoreContext {
        let prevFront = liveFrontmostApp()
        var prevWin: AXUIElement? = nil
        if let pf = prevFront {
            let pfEl = AXUIElementCreateApplication(pf.processIdentifier)
            if let fw = axAttr(pfEl, kAXFocusedWindowAttribute) {
                prevWin = (fw as! AXUIElement)
            }
        }
        return WindowRestoreContext(
            prevFrontApp: prevFront,
            prevFocusedWindow: prevWin,
            targetApp: targetApp,
            targetWindow: targetWindow,
            wasMinimized: axBool(targetWindow, kAXMinimizedAttribute),
            wasHidden: targetApp.isHidden
        )
    }

    func restoreFocusNow() {
        if let prev = prevFrontApp {
            if prev.processIdentifier == targetApp.processIdentifier {
                // Same app PID (e.g. VS Code Agents window + VS Code target window): raise previous window
                if let pw = prevFocusedWindow, !CFEqual(pw, targetWindow) {
                    AXUIElementSetAttributeValue(pw, kAXMainAttribute as CFString, true as CFBoolean)
                    AXUIElementPerformAction(pw, kAXRaiseAction as CFString)
                }
            } else {
                forceActivateApp(prev)
                if let pw = prevFocusedWindow {
                    AXUIElementSetAttributeValue(pw, kAXMainAttribute as CFString, true as CFBoolean)
                    AXUIElementPerformAction(pw, kAXRaiseAction as CFString)
                }
            }
        }
    }

    func restoreMinimizedAndHidden() {
        if wasMinimized {
            AXUIElementSetAttributeValue(targetWindow, kAXMinimizedAttribute as CFString, true as CFBoolean)
            Thread.sleep(forTimeInterval: 0.2)
        }
        if wasHidden {
            targetApp.hide()
        }
    }
}

func forceActivateApp(_ app: NSRunningApplication) {
    if let url = app.bundleURL {
        let cfg = NSWorkspace.OpenConfiguration()
        cfg.activates = true
        cfg.createsNewApplicationInstance = false
        let sem = DispatchSemaphore(value: 0)
        NSWorkspace.shared.openApplication(at: url, configuration: cfg) { _, _ in
            sem.signal()
        }
        _ = sem.wait(timeout: .now() + 0.8)
    }
    app.activate()
    let appEl = AXUIElementCreateApplication(app.processIdentifier)
    AXUIElementSetAttributeValue(appEl, kAXFrontmostAttribute as CFString, true as CFBoolean)
}

func activateWindowAndVerifyFrontmost(app: NSRunningApplication, window: AXUIElement, timeout: TimeInterval = 2.0) -> Bool {
    if app.isHidden {
        app.unhide()
        RunLoop.current.run(until: Date().addingTimeInterval(0.2))
    }
    if axBool(window, kAXMinimizedAttribute) {
        AXUIElementSetAttributeValue(window, kAXMinimizedAttribute as CFString, false as CFBoolean)
        let deminDeadline = Date().addingTimeInterval(1.4)
        while Date() < deminDeadline && axBool(window, kAXMinimizedAttribute) {
            RunLoop.current.run(until: Date().addingTimeInterval(0.1))
        }
        RunLoop.current.run(until: Date().addingTimeInterval(0.25))
    }

    let appEl = AXUIElementCreateApplication(app.processIdentifier)
    let deadline = Date().addingTimeInterval(timeout)
    while Date() < deadline {
        forceActivateApp(app)
        AXUIElementSetAttributeValue(window, kAXMainAttribute as CFString, true as CFBoolean)
        AXUIElementPerformAction(window, kAXRaiseAction as CFString)
        RunLoop.current.run(until: Date().addingTimeInterval(0.15))
        if axBool(appEl, kAXFrontmostAttribute) {
            if let fw = axAttr(appEl, kAXFocusedWindowAttribute) {
                let fwEl = fw as! AXUIElement
                if CFEqual(fwEl, window) || axTitle(fwEl) == axTitle(window) {
                    return true
                }
            } else {
                return true
            }
        }
    }
    return axBool(appEl, kAXFrontmostAttribute)
}

func sendKey(_ keyCode: CGKeyCode, flags: CGEventFlags = []) {
    let src = CGEventSource(stateID: .hidSystemState)
    let down = CGEvent(keyboardEventSource: src, virtualKey: keyCode, keyDown: true)
    down?.flags = flags
    let up = CGEvent(keyboardEventSource: src, virtualKey: keyCode, keyDown: false)
    up?.flags = flags
    down?.post(tap: .cghidEventTap)
    up?.post(tap: .cghidEventTap)
}

func wakeElectronAX(_ app: NSRunningApplication) -> AXUIElement {
    let appEl = AXUIElementCreateApplication(app.processIdentifier)
    let alreadyEnhanced = axBool(appEl, "AXEnhancedUserInterface")
    if !alreadyEnhanced {
        AXUIElementSetAttributeValue(appEl, "AXEnhancedUserInterface" as CFString, true as CFBoolean)
        AXUIElementSetAttributeValue(appEl, "AXManualAccessibility" as CFString, true as CFBoolean)
        // Wait briefly for Chromium to populate the AX tree (typically 150-350ms on first wake)
        let deadline = Date().addingTimeInterval(0.9)
        while Date() < deadline {
            Thread.sleep(forTimeInterval: 0.12)
            if let wins = axAttr(appEl, kAXWindowsAttribute) as? [AXUIElement], let w = wins.first {
                if countQuickNodes(w, cap: 35) >= 30 { break }
            }
        }
    }
    return appEl
}

func countQuickNodes(_ el: AXUIElement, cap: Int) -> Int {
    var count = 0
    func walk(_ node: AXUIElement, _ depth: Int) {
        if count >= cap || depth > 18 { return }
        count += 1
        for c in axChildren(node) { walk(c, depth + 1) }
    }
    walk(el, 0)
    return count
}

func collectCleanText(_ root: AXUIElement, skipSubtree: (AXUIElement) -> Bool = { _ in false }, maxNodes: Int = 4000) -> String {
    var parts: [String] = []
    var visited = 0
    func walk(_ el: AXUIElement, _ depth: Int) {
        if visited >= maxNodes || depth > 45 { return }
        if skipSubtree(el) { return }
        visited += 1
        let role = axRole(el)
        if role == "AXStaticText" {
            let v = axValueStr(el).trimmingCharacters(in: .newlines)
            if !v.isEmpty { parts.append(v) }
            return
        }
        if role == "AXHeading" {
            let kids = axChildren(el)
            if kids.isEmpty {
                let t = axTitle(el).trimmingCharacters(in: .whitespacesAndNewlines)
                if !t.isEmpty { parts.append("\n" + t + "\n") }
            } else {
                parts.append("\n")
                for k in kids { walk(k, depth + 1) }
                parts.append("\n")
            }
            return
        }
        if role == "AXTextArea" || role == "AXTextField" {
            let v = axValueStr(el).trimmingCharacters(in: .whitespacesAndNewlines)
            if !v.isEmpty { parts.append(v) }
            return
        }
        let kids = axChildren(el)
        // Treat multi-child containers or AXList as block boundaries; avoid breaking inline bold/link spans
        let isBlock = (role == "AXList") || (role == "AXGroup" && kids.count > 1 && !axHasClass(el, "ui-16yb5cb"))
        for k in kids { walk(k, depth + 1) }
        if isBlock, let last = parts.last, !last.hasSuffix("\n") {
            parts.append("\n")
        }
    }
    walk(root, 0)
    // Collapse excess blank lines while keeping readable markdown-ish layout
    let joined = parts.joined(separator: "")
    let lines = joined.components(separatedBy: .newlines).map { $0.trimmingCharacters(in: .whitespaces) }
    var compact: [String] = []
    var emptyRun = 0
    for line in lines {
        if line.isEmpty {
            emptyRun += 1
            if emptyRun <= 1 && !compact.isEmpty { compact.append("") }
        } else {
            emptyRun = 0
            compact.append(line)
        }
    }
    return compact.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
}

func findFirst(_ root: AXUIElement, maxDepth: Int = 50, maxNodes: Int = 9000, skip: (AXUIElement) -> Bool = { _ in false }, match: (AXUIElement) -> Bool) -> AXUIElement? {
    var visited = 0
    func walk(_ el: AXUIElement, _ depth: Int) -> AXUIElement? {
        if visited >= maxNodes || depth > maxDepth { return nil }
        if skip(el) { return nil }
        visited += 1
        if match(el) { return el }
        for c in axChildren(el) {
            if let hit = walk(c, depth + 1) { return hit }
        }
        return nil
    }
    return walk(root, 0)
}

func findAll(_ root: AXUIElement, maxDepth: Int = 55, maxNodes: Int = 10000, skip: (AXUIElement) -> Bool = { _ in false }, match: (AXUIElement) -> Bool) -> [AXUIElement] {
    var visited = 0
    var out: [AXUIElement] = []
    func walk(_ el: AXUIElement, _ depth: Int) {
        if visited >= maxNodes || depth > maxDepth { return }
        if skip(el) { return }
        visited += 1
        if match(el) {
            out.append(el)
            return
        }
        for c in axChildren(el) { walk(c, depth + 1) }
    }
    walk(root, 0)
    return out
}

// MARK: - Domain Models

struct ChatTurn {
    let index: Int
    let role: String // "user" | "assistant"
    let text: String

    func toDict() -> [String: Any] {
        return ["index": index, "role": role, "text": text]
    }
}

struct PendingAction {
    let id: String
    let label: String
    let category: String // "approval" | "question" | "stop" | "session"
    let element: AXUIElement

    func toDict() -> [String: Any] {
        return ["id": id, "label": label, "category": category]
    }
}

struct WindowSnapshot {
    let appKey: String
    let appName: String
    let bundleId: String
    let pid: pid_t
    let windowIndex: Int
    let windowTitle: String
    let chatTitle: String
    let hasChatPanel: Bool
    let hasPrompt: Bool
    let mode: String
    let model: String
    let busy: Bool
    let completionAnchors: Int
    let turns: [ChatTurn]
    let pendingActions: [PendingAction]
    let promptElement: AXUIElement?
    let sendButton: AXUIElement?
    let stopButton: AXUIElement?

    var latestReply: String {
        return turns.last(where: { $0.role == "assistant" && !$0.text.isEmpty })?.text ?? ""
    }

    var assistantCount: Int {
        return turns.filter { $0.role == "assistant" }.count
    }

    var blockingActions: [PendingAction] {
        return pendingActions.filter { $0.category == "approval" || $0.category == "question" }
    }
}

struct TurnSignal {
    let busy: Bool
    let promptReady: Bool
    let assistantCount: Int
    let completionAnchors: Int
    let tailSignature: String
    let pendingActions: [PendingAction]

    var blockingKeys: Set<String> {
        return Set(pendingActions.filter { $0.category == "approval" || $0.category == "question" }.map { "\($0.category):\($0.label)" })
    }
}

func baselineDict(_ sig: TurnSignal) -> [String: Any] {
    return ["assistantCount": sig.assistantCount, "completionAnchors": sig.completionAnchors, "tailSignature": sig.tailSignature]
}

// Empty VS Code response rows expose only this accessibility hint as their description
func stripA11yHint(_ text: String) -> String {
    return text.replacingOccurrences(of: "Inspect this in the accessible view with Option+F2", with: "")
        .trimmingCharacters(in: .whitespacesAndNewlines)
}

// MARK: - Adapter Protocol

protocol DesktopAppAdapter {
    var key: String { get }
    var displayName: String { get }
    func findRunningApp() -> NSRunningApplication?
    func inspectWindow(app: NSRunningApplication, window: AXUIElement, index: Int) -> WindowSnapshot
    func inspectTurnSignal(window: AXUIElement) -> TurnSignal
    func findNewChatButton(window: AXUIElement, workspaceName: String?) -> AXUIElement?
}

func actionCategory(label: String) -> String? {
    let l = label.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if l.isEmpty || l.count > 80 { return nil }
    let approvalExact = ["allow", "allow once", "allow always", "allow for this session", "approve", "run", "accept", "continue", "keep", "keep all", "undo", "reject", "deny", "decline", "cancel", "skip", "dismiss", "yes", "no"]
    if approvalExact.contains(l) { return "approval" }
    if l.hasPrefix("allow ") || l.hasPrefix("approve ") || l.hasPrefix("run ") || l.hasPrefix("accept ") || l.hasPrefix("reject ") || l.hasPrefix("deny ") {
        return "approval"
    }
    if l.hasPrefix("submit") || l.hasPrefix("send answer") || l.hasPrefix("confirm") {
        return "question"
    }
    return nil
}

// MARK: - Cursor Desktop Adapter (Cursor.app / Grok Build.app)

struct CursorDesktopAdapter: DesktopAppAdapter {
    let key = "cursor"
    let displayName = "Cursor Desktop"

    func findRunningApp() -> NSRunningApplication? {
        return NSWorkspace.shared.runningApplications.first(where: { app in
            let bid = app.bundleIdentifier ?? ""
            let path = app.bundleURL?.path ?? ""
            if path.contains("Helper") || path.contains("XPCServices") { return false }
            return bid == "com.todesktop.230313mzl4w4u92" ||
                   bid == "com.anysphere.cursor" ||
                   path.contains("Cursor.app") ||
                   path.contains("Grok Build.app")
        })
    }

    func inspectWindow(app: NSRunningApplication, window: AXUIElement, index: Int) -> WindowSnapshot {
        let wTitle = axTitle(window).isEmpty ? "(untitled)" : axTitle(window)
        let chatRoot = findFirst(window, maxDepth: 28, maxNodes: 3000) { el in
            axRole(el) == "AXGroup" && axDesc(el) == "Chat"
        }

        guard let chat = chatRoot else {
            return WindowSnapshot(
                appKey: key, appName: app.localizedName ?? displayName, bundleId: app.bundleIdentifier ?? "",
                pid: app.processIdentifier, windowIndex: index, windowTitle: wTitle, chatTitle: "",
                hasChatPanel: false, hasPrompt: false, mode: "", model: "", busy: false,
                completionAnchors: 0, turns: [], pendingActions: [],
                promptElement: nil, sendButton: nil, stopButton: nil
            )
        }

        let headingEl = findFirst(chat, maxDepth: 10, maxNodes: 200) { axRole($0) == "AXHeading" }
        let chatTitle = headingEl.map { axTitle($0).isEmpty ? collectCleanText($0, maxNodes: 20) : axTitle($0) } ?? ""

        let skipTranscript: (AXUIElement) -> Bool = { el in
            axDesc(el) == "Chat transcript" || axHasClass(el, "mg-transcript-scroller")
        }

        let promptEl = findFirst(chat, maxDepth: 35, maxNodes: 6000, skip: skipTranscript) { el in
            axRole(el) == "AXTextArea" && (axDesc(el) == "Prompt" || axHasClass(el, "ui-prompt-input-editor__input") || axHasClass(el, "ProseMirror"))
        }

        let promptContainer = findFirst(chat, maxDepth: 30, maxNodes: 5000, skip: skipTranscript) { el in
            axHasClass(el, "ui-prompt-input")
        }

        var sendBtn: AXUIElement? = nil
        var stopBtn: AXUIElement? = nil
        var modeStr = ""
        var modelStr = ""

        if let pc = promptContainer {
            let btns = findAll(pc, maxDepth: 14, maxNodes: 800) { el in
                let r = axRole(el)
                return r == "AXButton" || r == "AXPopUpButton" || r == "AXComboBox"
            }
            for b in btns {
                let d = axDesc(b).lowercased()
                let t = axTitle(b).lowercased()
                let combined = "\(d) \(t)"
                if combined.contains("stop") || combined.contains("cancel generation") || combined.contains("abort") {
                    stopBtn = b
                } else if combined.contains("send") || combined.contains("submit") {
                    sendBtn = b
                } else if d.contains("model") || d.contains("select model") {
                    if modelStr.isEmpty {
                        let raw = axTitle(b).isEmpty ? axDesc(b) : axTitle(b)
                        modelStr = raw.replacingOccurrences(of: "Model, ", with: "").trimmingCharacters(in: .whitespacesAndNewlines)
                    }
                } else if d.contains("mode") || ["agent", "ask", "plan", "debug"].contains(t) {
                    if modeStr.isEmpty {
                        let raw = axTitle(b).isEmpty ? axDesc(b) : axTitle(b)
                        modeStr = raw.replacingOccurrences(of: "Mode, ", with: "").trimmingCharacters(in: .whitespacesAndNewlines)
                    }
                }
            }
        }

        // Transcript turns
        var turns: [ChatTurn] = []
        var workedForCount = 0
        var busy = (stopBtn != nil)
        var actions: [PendingAction] = []

        if let scroller = findFirst(chat, maxDepth: 25, maxNodes: 3000, match: { el in
            axDesc(el) == "Chat transcript" || axHasClass(el, "mg-transcript-scroller")
        }) {
            let turnNodes = findAll(scroller, maxDepth: 20, maxNodes: 8000) { el in
                let r = axRole(el)
                let d = axDesc(el)
                if r == "AXGroup" && d == "You" { return true }
                if r == "AXGroup" && (d == "Agent" || axHasClass(el, "agent-transcript-row-markdown")) { return true }
                return false
            }

            for (i, node) in turnNodes.enumerated() {
                let role = axDesc(node) == "You" ? "user" : "assistant"
                let text = collectCleanText(node, skipSubtree: { sub in
                    let sd = axDesc(sub)
                    return sd == "Code Block Actions" || axHasClass(sub, "agent-transcript-turn-actions") ||
                           (axRole(sub) == "AXStaticText" && axValueStr(sub).hasPrefix("Message sent "))
                })
                if !text.isEmpty {
                    turns.append(ChatTurn(index: i, role: role, text: text))
                }
            }

            let anchorNodes = findAll(scroller, maxDepth: 20, maxNodes: 6000) { el in
                (axRole(el) == "AXButton" && axTitle(el).hasPrefix("Worked for ")) ||
                axHasClass(el, "agent-transcript-turn-actions")
            }
            workedForCount = anchorNodes.count

            // Busy text check in trailing region of transcript
            if !busy {
                let busyMarkers = ["Thinking", "Planning next moves", "Exploring", "Editing", "Working", "Generating"]
                let tailText = findAll(scroller, maxDepth: 25, maxNodes: 5000) { axRole($0) == "AXStaticText" }.suffix(10)
                for st in tailText {
                    let v = axValueStr(st).trimmingCharacters(in: .whitespacesAndNewlines)
                    if busyMarkers.contains(where: { v == $0 || v.hasPrefix($0 + " ") || v.hasPrefix($0 + "...") }) {
                        busy = true
                        break
                    }
                }
            }

            // Interactive approval/question buttons inside transcript
            let candidateButtons = findAll(scroller, maxDepth: 25, maxNodes: 6000, skip: { sub in
                let sd = axDesc(sub)
                return sd == "Code Block Actions" || axHasClass(sub, "agent-transcript-turn-actions") || axHasClass(sub, "ui-collapsible-header")
            }) { el in
                axRole(el) == "AXButton" && axEnabled(el)
            }
            var idxCounter = 0
            for b in candidateButtons {
                let label = axTitle(b).isEmpty ? axDesc(b) : axTitle(b)
                if let cat = actionCategory(label: label) {
                    idxCounter += 1
                    actions.append(PendingAction(id: "act-\(idxCounter)", label: label, category: cat, element: b))
                }
            }
        }

        if let sb = stopBtn {
            let label = axTitle(sb).isEmpty ? (axDesc(sb).isEmpty ? "Stop" : axDesc(sb)) : axTitle(sb)
            actions.append(PendingAction(id: "stop", label: label, category: "stop", element: sb))
        }

        return WindowSnapshot(
            appKey: key, appName: app.localizedName ?? displayName, bundleId: app.bundleIdentifier ?? "",
            pid: app.processIdentifier, windowIndex: index, windowTitle: wTitle, chatTitle: chatTitle,
            hasChatPanel: true, hasPrompt: promptEl != nil, mode: modeStr, model: modelStr,
            busy: busy, completionAnchors: workedForCount, turns: turns, pendingActions: actions,
            promptElement: promptEl, sendButton: sendBtn, stopButton: stopBtn
        )
    }

    func findNewChatButton(window: AXUIElement, workspaceName: String?) -> AXUIElement? {
        if let ws = workspaceName, !ws.isEmpty {
            if let wsBtn = findFirst(window, maxDepth: 25, maxNodes: 3000, match: { el in
                axRole(el) == "AXButton" &&
                axDesc(el).localizedCaseInsensitiveContains("New Agent in") &&
                axDesc(el).localizedCaseInsensitiveContains(ws)
            }) {
                return wsBtn
            }
        }
        return findFirst(window, maxDepth: 25, maxNodes: 3000) { el in
            axRole(el) == "AXButton" && (axTitle(el) == "New Chat" || axDesc(el).localizedCaseInsensitiveContains("New Chat"))
        }
    }

    func inspectTurnSignal(window: AXUIElement) -> TurnSignal {
        guard let chat = findFirst(window, maxDepth: 28, maxNodes: 2500, match: {
            axRole($0) == "AXGroup" && axDesc($0) == "Chat"
        }) else {
            return TurnSignal(busy: false, promptReady: false, assistantCount: 0, completionAnchors: 0, tailSignature: "", pendingActions: [])
        }

        let skipTranscript: (AXUIElement) -> Bool = { el in
            axDesc(el) == "Chat transcript" || axHasClass(el, "mg-transcript-scroller")
        }
        let promptEl = findFirst(chat, maxDepth: 35, maxNodes: 4500, skip: skipTranscript) { el in
            axRole(el) == "AXTextArea" && (axDesc(el) == "Prompt" || axHasClass(el, "ui-prompt-input-editor__input") || axHasClass(el, "ProseMirror"))
        }
        var stopBtn: AXUIElement? = nil
        if let pc = findFirst(chat, maxDepth: 30, maxNodes: 3500, skip: skipTranscript, match: { axHasClass($0, "ui-prompt-input") }) {
            stopBtn = findFirst(pc, maxDepth: 14, maxNodes: 500) { el in
                let r = axRole(el)
                if r != "AXButton" { return false }
                let combined = "\(axDesc(el).lowercased()) \(axTitle(el).lowercased())"
                return combined.contains("stop") || combined.contains("cancel generation") || combined.contains("abort")
            }
        }

        var busy = (stopBtn != nil)
        var assistantCount = 0
        var completionAnchors = 0
        var tailSig = ""
        var actions: [PendingAction] = []

        if let scroller = findFirst(chat, maxDepth: 24, maxNodes: 2500, match: {
            axDesc($0) == "Chat transcript" || axHasClass($0, "mg-transcript-scroller")
        }) {
            // Only extract text from the SINGLE trailing assistant node (skips historical turn text walks)
            let asstNodes = findAll(scroller, maxDepth: 18, maxNodes: 5000) { el in
                axRole(el) == "AXGroup" && (axDesc(el) == "Agent" || axHasClass(el, "agent-transcript-row-markdown"))
            }
            assistantCount = asstNodes.count
            if let lastAsst = asstNodes.last {
                let rawTail = collectCleanText(lastAsst, skipSubtree: { sub in
                    let sd = axDesc(sub)
                    return sd == "Code Block Actions" || axHasClass(sub, "agent-transcript-turn-actions")
                }, maxNodes: 800)
                tailSig = rawTail.isEmpty ? "" : "\(rawTail.count):\(String(rawTail.suffix(240)))"
            }

            completionAnchors = findAll(scroller, maxDepth: 18, maxNodes: 4000) { el in
                (axRole(el) == "AXButton" && axTitle(el).hasPrefix("Worked for ")) ||
                axHasClass(el, "agent-transcript-turn-actions")
            }.count

            if !busy {
                let busyMarkers = ["Thinking", "Planning next moves", "Exploring", "Editing", "Working", "Generating"]
                let tailText = findAll(scroller, maxDepth: 22, maxNodes: 3500) { axRole($0) == "AXStaticText" }.suffix(8)
                for st in tailText {
                    let v = axValueStr(st).trimmingCharacters(in: .whitespacesAndNewlines)
                    if busyMarkers.contains(where: { v == $0 || v.hasPrefix($0 + " ") || v.hasPrefix($0 + "...") }) {
                        busy = true
                        break
                    }
                }
            }

            let candButtons = findAll(scroller, maxDepth: 22, maxNodes: 4500, skip: { sub in
                let sd = axDesc(sub)
                return sd == "Code Block Actions" || axHasClass(sub, "agent-transcript-turn-actions") || axHasClass(sub, "ui-collapsible-header")
            }) { axRole($0) == "AXButton" && axEnabled($0) }
            var idxCounter = 0
            for b in candButtons {
                let label = axTitle(b).isEmpty ? axDesc(b) : axTitle(b)
                if let cat = actionCategory(label: label) {
                    idxCounter += 1
                    actions.append(PendingAction(id: "act-\(idxCounter)", label: label, category: cat, element: b))
                }
            }
        }
        if let sb = stopBtn {
            let label = axTitle(sb).isEmpty ? (axDesc(sb).isEmpty ? "Stop" : axDesc(sb)) : axTitle(sb)
            actions.append(PendingAction(id: "stop", label: label, category: "stop", element: sb))
        }
        let promptReady = (promptEl != nil) && !busy
        return TurnSignal(busy: busy, promptReady: promptReady, assistantCount: assistantCount, completionAnchors: completionAnchors, tailSignature: tailSig, pendingActions: actions)
    }
}

// MARK: - VS Code / GitHub Copilot Desktop Adapter

struct VSCodeCopilotAdapter: DesktopAppAdapter {
    let key = "vscode"
    let displayName = "VS Code (GitHub Copilot)"

    func findRunningApp() -> NSRunningApplication? {
        return NSWorkspace.shared.runningApplications.first(where: { app in
            let bid = app.bundleIdentifier ?? ""
            let path = app.bundleURL?.path ?? ""
            if path.contains("Helper") || path.contains("Plugin") { return false }
            return bid == "com.microsoft.VSCode" ||
                   bid == "com.microsoft.VSCodeInsiders" ||
                   path.contains("Visual Studio Code.app")
        })
    }

    private func parsePromptMeta(_ desc: String) -> (mode: String, model: String) {
        // Example: "Chat Input (Agent), edit files in your workspace., Gemini 4 Neon, use Shift+Option+F1..."
        var mode = ""
        var model = ""
        if let open = desc.firstIndex(of: "("), let close = desc[open...].firstIndex(of: ")") {
            mode = String(desc[desc.index(after: open)..<close]).trimmingCharacters(in: .whitespacesAndNewlines)
        }
        let parts = desc.components(separatedBy: ",")
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
        for part in parts.dropFirst() {
            let low = part.lowercased()
            if low.contains("workspace") || low.contains("shift+option") || low.contains("accessibility") || low.contains("type ") || low.contains("ask ") || low.contains("edit files") {
                continue
            }
            model = part
            break
        }
        return (mode, model)
    }

    func inspectWindow(app: NSRunningApplication, window: AXUIElement, index: Int) -> WindowSnapshot {
        let wTitle = axTitle(window).isEmpty ? "(untitled)" : axTitle(window)

        let skipSidebar: (AXUIElement) -> Bool = { el in
            axHasClass(el, "session-list-inset-row") ||
            axHasClass(el, "session-list-section-row") ||
            axHasClass(el, "explorer-folders-view") ||
            axHasClass(el, "outline-tree")
        }

        // Locate interactive chat container (works for both Agents window and Editor Chat panel)
        let chatSession = findFirst(window, maxDepth: 48, maxNodes: 12000, skip: skipSidebar) { el in
            axHasClass(el, "interactive-session") || axHasClass(el, "chat-view-widget")
        }

        guard let sessionEl = chatSession else {
            return WindowSnapshot(
                appKey: key, appName: app.localizedName ?? displayName, bundleId: app.bundleIdentifier ?? "",
                pid: app.processIdentifier, windowIndex: index, windowTitle: wTitle, chatTitle: "",
                hasChatPanel: false, hasPrompt: false, mode: "", model: "", busy: false,
                completionAnchors: 0, turns: [], pendingActions: [],
                promptElement: nil, sendButton: nil, stopButton: nil
            )
        }

        let headerBar = findFirst(window, maxDepth: 36, maxNodes: 3000, skip: skipSidebar) { el in
            axHasClass(el, "chat-composite-bar") && !axDesc(el).isEmpty
        }
        let chatTitle = headerBar.map { axDesc($0) } ?? wTitle

        let skipList: (AXUIElement) -> Bool = { el in
            axHasClass(el, "interactive-list")
        }

        let promptEl = findFirst(sessionEl, maxDepth: 28, maxNodes: 4000, skip: skipList) { el in
            axRole(el) == "AXTextArea" && (axHasClass(el, "native-edit-context") || axDesc(el).hasPrefix("Chat Input"))
        }

        var meta: (mode: String, model: String) = promptEl.map { parsePromptMeta(axDesc($0)) } ?? (mode: "", model: "")
        if meta.mode.isEmpty || meta.model.isEmpty {
            if let toolbarRoot = findFirst(sessionEl, maxDepth: 20, maxNodes: 2500, skip: skipList, match: { axHasClass($0, "chat-input-toolbars") }) {
                let popups = findAll(toolbarRoot, maxDepth: 10, maxNodes: 400) { axRole($0) == "AXPopUpButton" }
                for p in popups {
                    let d = axDesc(p).trimmingCharacters(in: .whitespacesAndNewlines)
                    if axHasClass(p, "model-picker-name") && meta.model.isEmpty {
                        meta.model = d.replacingOccurrences(of: "Models, ", with: "").trimmingCharacters(in: .whitespacesAndNewlines)
                    } else if axHasClass(p, "action-label") && meta.mode.isEmpty && !d.isEmpty && !d.lowercased().contains("model") {
                        meta.mode = d
                    }
                }
            }
        }

        let stopBtn = findFirst(sessionEl, maxDepth: 28, maxNodes: 4000, skip: skipList) { el in
            axRole(el) == "AXButton" && (
                axHasClass(el, "codicon-stop-circle") ||
                axHasClass(el, "codicon-debug-stop") ||
                axDesc(el).localizedCaseInsensitiveContains("Cancel (")
            )
        }

        let sendBtn = findFirst(sessionEl, maxDepth: 28, maxNodes: 4000, skip: skipList) { el in
            if axRole(el) != "AXButton" { return false }
            if axHasClass(el, "codicon-arrow-up-compact") || axHasClass(el, "codicon-send") { return true }
            let d = axDesc(el)
            return d.hasPrefix("Send ") || d == "Send" || d.localizedCaseInsensitiveContains("Send (")
        }

        let activeProgress = findFirst(sessionEl, maxDepth: 28, maxNodes: 4000) { el in
            axHasClass(el, "chat-working-progress-active") || axHasClass(el, "chat-terminal-running-spinner")
        }
        let busy = (stopBtn != nil) || (activeProgress != nil)

        // Extract structured turns from interactive-list
        var turns: [ChatTurn] = []
        var actions: [PendingAction] = []

        if let listEl = findFirst(sessionEl, maxDepth: 15, maxNodes: 2000, match: { el in
            axHasClass(el, "interactive-list") || (axRole(el) == "AXList" && axDesc(el) == "Chat")
        }) {
            let rows = findAll(listEl, maxDepth: 12, maxNodes: 5000) { el in
                axHasClass(el, "monaco-list-row") && (axHasClass(el, "request") || axHasClass(el, "response"))
            }

            var seenTurnCount = 0
            var normalRequestTexts: Set<String> = []
            var stickyUserTurns: [ChatTurn] = []
            for row in rows {
                let isSticky = axHasClass(row, "monaco-tree-sticky-row")
                let isRequest = axHasClass(row, "request")
                let role = isRequest ? "user" : "assistant"
                var text = ""
                if isRequest {
                    text = collectCleanText(row, maxNodes: 800)
                    if text.isEmpty { text = axDesc(row) }
                } else {
                    // For assistant responses, collect markdown parts outside collapsed thinking/tool blocks
                    let mdParts = findAll(row, maxDepth: 15, maxNodes: 3000, skip: { sub in
                        axHasClass(sub, "chat-thinking-tool-wrapper") ||
                        axHasClass(sub, "chat-tool-invocation-part") ||
                        axHasClass(sub, "chat-used-context") ||
                        axHasClass(sub, "chat-confirmation-widget") ||
                        axHasClass(sub, "progress-container")
                    }) { sub in
                        axHasClass(sub, "chat-markdown-part")
                    }
                    let chunks = mdParts.map { collectCleanText($0, maxNodes: 1500) }.filter { !$0.isEmpty }
                    text = chunks.joined(separator: "\n\n")
                    if text.isEmpty {
                        text = stripA11yHint(axDesc(row))
                    }
                }
                if !text.isEmpty {
                    if isSticky && isRequest {
                        stickyUserTurns.append(ChatTurn(index: 0, role: "user", text: text))
                    } else {
                        if isRequest { normalRequestTexts.insert(text) }
                        turns.append(ChatTurn(index: seenTurnCount, role: role, text: text))
                        seenTurnCount += 1
                    }
                }
            }
            // Prepend sticky user turn if virtualized list scrolled the original request out of DOM
            let missingSticky = stickyUserTurns.filter { !normalRequestTexts.contains($0.text) }
            if !missingSticky.isEmpty {
                turns = (missingSticky + turns).enumerated().map { ChatTurn(index: $0.offset, role: $0.element.role, text: $0.element.text) }
            }

            // Detect open confirmation/question buttons inside the chat list
            let candButtons = findAll(listEl, maxDepth: 25, maxNodes: 5000, skip: { sub in
                axHasClass(sub, "chat-confirmation-widget-title") || axHasClass(sub, "collapsed")
            }) { el in
                axRole(el) == "AXButton" && axEnabled(el) && !axHasClass(el, "chat-confirmation-widget-title")
            }
            var idxCounter = 0
            for b in candButtons {
                let label = axTitle(b).isEmpty ? axDesc(b) : axTitle(b)
                if let cat = actionCategory(label: label) {
                    idxCounter += 1
                    actions.append(PendingAction(id: "act-\(idxCounter)", label: label, category: cat, element: b))
                }
            }
        }

        if let sb = stopBtn {
            let label = axDesc(sb).isEmpty ? "Cancel" : axDesc(sb)
            actions.append(PendingAction(id: "stop", label: label, category: "stop", element: sb))
        }

        return WindowSnapshot(
            appKey: key, appName: app.localizedName ?? displayName, bundleId: app.bundleIdentifier ?? "",
            pid: app.processIdentifier, windowIndex: index, windowTitle: wTitle, chatTitle: chatTitle,
            hasChatPanel: true, hasPrompt: promptEl != nil, mode: meta.mode, model: meta.model,
            busy: busy, completionAnchors: turns.filter { $0.role == "assistant" }.count,
            turns: turns, pendingActions: actions,
            promptElement: promptEl, sendButton: sendBtn, stopButton: stopBtn
        )
    }

    func findNewChatButton(window: AXUIElement, workspaceName: String?) -> AXUIElement? {
        return findFirst(window, maxDepth: 35, maxNodes: 4500) { el in
            let d = axDesc(el)
            let t = axTitle(el)
            if d.localizedCaseInsensitiveContains("Send to New Chat") { return false }
            if axRole(el) == "AXButton" && (d.hasPrefix("New Chat") || d.hasPrefix("New Session") || t == "New Chat") {
                return true
            }
            return axHasClass(el, "session-list-shortcut-row") && d.localizedCaseInsensitiveContains("New Session")
        }
    }

    func inspectTurnSignal(window: AXUIElement) -> TurnSignal {
        let skipSidebar: (AXUIElement) -> Bool = { el in
            axHasClass(el, "session-list-inset-row") ||
            axHasClass(el, "session-list-section-row") ||
            axHasClass(el, "explorer-folders-view") ||
            axHasClass(el, "outline-tree")
        }
        guard let sessionEl = findFirst(window, maxDepth: 48, maxNodes: 12000, skip: skipSidebar, match: {
            axHasClass($0, "interactive-session") || axHasClass($0, "chat-view-widget")
        }) else {
            return TurnSignal(busy: false, promptReady: false, assistantCount: 0, completionAnchors: 0, tailSignature: "", pendingActions: [])
        }

        let skipList: (AXUIElement) -> Bool = { el in
            axHasClass(el, "interactive-list")
        }
        let promptEl = findFirst(sessionEl, maxDepth: 28, maxNodes: 3500, skip: skipList) { el in
            axRole(el) == "AXTextArea" && (axHasClass(el, "native-edit-context") || axDesc(el).hasPrefix("Chat Input"))
        }
        let stopBtn = findFirst(sessionEl, maxDepth: 28, maxNodes: 3500, skip: skipList) { el in
            axRole(el) == "AXButton" && (
                axHasClass(el, "codicon-stop-circle") ||
                axHasClass(el, "codicon-debug-stop") ||
                axDesc(el).localizedCaseInsensitiveContains("Cancel (")
            )
        }
        let activeProgress = findFirst(sessionEl, maxDepth: 28, maxNodes: 4000) { el in
            axHasClass(el, "chat-working-progress-active") || axHasClass(el, "chat-terminal-running-spinner")
        }
        let busy = (stopBtn != nil) || (activeProgress != nil)

        var assistantCount = 0
        var completionAnchors = 0
        var tailSig = ""
        var actions: [PendingAction] = []

        if let listEl = findFirst(sessionEl, maxDepth: 15, maxNodes: 1800, match: {
            axHasClass($0, "interactive-list") || (axRole($0) == "AXList" && axDesc($0) == "Chat")
        }) {
            let responseRows = findAll(listEl, maxDepth: 12, maxNodes: 4000) { el in
                axHasClass(el, "monaco-list-row") && axHasClass(el, "response")
            }
            assistantCount = responseRows.count
            if let lastRow = responseRows.last {
                let mdParts = findAll(lastRow, maxDepth: 14, maxNodes: 1800, skip: { sub in
                    axHasClass(sub, "chat-thinking-tool-wrapper") ||
                    axHasClass(sub, "chat-tool-invocation-part") ||
                    axHasClass(sub, "chat-used-context") ||
                    axHasClass(sub, "chat-confirmation-widget") ||
                    axHasClass(sub, "progress-container")
                }) { axHasClass($0, "chat-markdown-part") }
                let rawTail = mdParts.map { collectCleanText($0, maxNodes: 700) }.filter { !$0.isEmpty }.joined(separator: "\n")
                let fallbackTail = rawTail.isEmpty ? stripA11yHint(axDesc(lastRow)) : rawTail
                tailSig = fallbackTail.isEmpty ? "" : "\(fallbackTail.count):\(String(fallbackTail.suffix(240)))"
                // VS Code renders feedback/copy toolbar once a response completes
                let hasFooterBar = findFirst(lastRow, maxDepth: 12, maxNodes: 600, match: { axHasClass($0, "chat-footer-toolbar") || axHasClass($0, "monaco-toolbar") }) != nil
                completionAnchors = hasFooterBar ? assistantCount : 0
            }

            let candButtons = findAll(listEl, maxDepth: 22, maxNodes: 4000, skip: { sub in
                axHasClass(sub, "chat-confirmation-widget-title") || axHasClass(sub, "collapsed")
            }) { axRole($0) == "AXButton" && axEnabled($0) && !axHasClass($0, "chat-confirmation-widget-title") }
            var idxCounter = 0
            for b in candButtons {
                let label = axTitle(b).isEmpty ? axDesc(b) : axTitle(b)
                if let cat = actionCategory(label: label) {
                    idxCounter += 1
                    actions.append(PendingAction(id: "act-\(idxCounter)", label: label, category: cat, element: b))
                }
            }
        }
        if let sb = stopBtn {
            let label = axDesc(sb).isEmpty ? "Cancel" : axDesc(sb)
            actions.append(PendingAction(id: "stop", label: label, category: "stop", element: sb))
        }
        let promptReady = (promptEl != nil) && !busy
        return TurnSignal(busy: busy, promptReady: promptReady, assistantCount: assistantCount, completionAnchors: completionAnchors, tailSignature: tailSig, pendingActions: actions)
    }
}

// MARK: - Adapter Registry & Window Resolution

let allAdapters: [DesktopAppAdapter] = [CursorDesktopAdapter(), VSCodeCopilotAdapter()]

func adapterFor(_ key: String) -> DesktopAppAdapter {
    let k = key.lowercased()
    if k == "copilot" || k == "vscode" || k == "code" { return VSCodeCopilotAdapter() }
    if k == "cursor" || k == "grok" || k == "grok-build" { return CursorDesktopAdapter() }
    fail("Unsupported desktop app '\(key)'", hint: "Supported Tier 1 desktop apps: cursor, vscode (alias: copilot).")
}

func requireAccessibilityPermission() {
    if !AXIsProcessTrusted() {
        fail(
            "macOS Accessibility permission not granted to host process (AXIsProcessTrusted=false)",
            hint: "Enable your host IDE/terminal (e.g. Cursor / Grok Build / Visual Studio Code / Terminal) in System Settings -> Privacy & Security -> Accessibility, then retry—or use --transport cli."
        )
    }
}

func resolveAppAndWindow(appKey: String, windowFilter: String?) -> (DesktopAppAdapter, NSRunningApplication, AXUIElement, WindowSnapshot) {
    requireAccessibilityPermission()
    let adapter = adapterFor(appKey)
    guard let app = adapter.findRunningApp() else {
        fail("\(adapter.displayName) is not running", hint: "Launch \(adapter.displayName) or use --transport cli.")
    }
    let appEl = wakeElectronAX(app)
    guard let wins = axAttr(appEl, kAXWindowsAttribute) as? [AXUIElement], !wins.isEmpty else {
        fail("No visible \(adapter.displayName) window found", hint: "Open a window in \(adapter.displayName) or verify Accessibility permission is active after restarting the host app.")
    }

    var candidates: [(Int, AXUIElement)] = wins.enumerated().map { ($0.offset, $0.element) }
    if let wf = windowFilter, !wf.isEmpty {
        if let idx = Int(wf), idx >= 0 && idx < wins.count {
            candidates = [(idx, wins[idx])]
        } else {
            let filtered = candidates.filter { (_, w) in
                axTitle(w).localizedCaseInsensitiveContains(wf)
            }
            if filtered.isEmpty {
                let titles = wins.map { axTitle($0) }.joined(separator: ", ")
                fail("No \(adapter.displayName) window matching '--window \(wf)'", hint: "Available windows: \(titles)")
            }
            candidates = filtered
        }
    }

    var firstSnap: WindowSnapshot? = nil
    var firstWin: AXUIElement? = nil
    for (idx, w) in candidates {
        let snap = adapter.inspectWindow(app: app, window: w, index: idx)
        if firstSnap == nil { firstSnap = snap; firstWin = w }
        if snap.hasChatPanel {
            return (adapter, app, w, snap)
        }
    }

    if let fs = firstSnap, let fw = firstWin {
        return (adapter, app, fw, fs)
    }
    fail("Could not inspect any window for \(adapter.displayName)")
}

// MARK: - Adaptive Wait Loop (Lightweight Tool-Only DOM Completion Tracker)

func waitForTurnCompletion(
    adapter: DesktopAppAdapter,
    app: NSRunningApplication,
    window: AXUIElement,
    windowIndex: Int,
    beforeSignal: TurnSignal,
    requireChange: Bool = true,
    restoreCtx: WindowRestoreContext? = nil,
    restoreFocus: Bool = true,
    waitSec: Int
) -> (completed: Bool, waitingForAction: Bool, snapshot: WindowSnapshot) {
    let startTime = Date()
    let deadline = startTime.addingTimeInterval(TimeInterval(waitSec))
    var interval: TimeInterval = 0.20
    var sawBusy = !requireChange
    var stableSince: Date? = nil
    var lastTailSig = beforeSignal.tailSignature
    var lastFlushTime = startTime
    let beforeBlockingIds = beforeSignal.blockingKeys

    func hasReplyIn(_ sig: TurnSignal) -> Bool {
        if !requireChange { return true }
        return !sig.tailSignature.isEmpty &&
               (sig.tailSignature != beforeSignal.tailSignature || sig.assistantCount > beforeSignal.assistantCount)
    }

    // An empty response row is not an end signal: VS Code adds it before the Stop button appears.
    // Require real reply text, or a busy -> idle transition (covers errored/empty turns).
    func turnEnded(_ sig: TurnSignal) -> Bool {
        return !sig.busy && sig.promptReady && (sawBusy || hasReplyIn(sig))
    }

    func settleThreshold(for sig: TurnSignal) -> TimeInterval {
        // Explicit completion anchor (e.g. "Worked for ..." / action toolbar) + ready prompt -> fast settle
        return (sig.completionAnchors > beforeSignal.completionAnchors && sig.promptReady) ? 0.55 : 1.10
    }

    RunLoop.current.run(until: Date().addingTimeInterval(requireChange ? 0.35 : 0.15))

    while Date() < deadline {
        var sig = adapter.inspectTurnSignal(window: window)

        // Early exit if a NEW approval/question card appeared
        let newBlocking = sig.blockingKeys.subtracting(beforeBlockingIds)
        if !newBlocking.isEmpty && !sig.busy {
            return (false, true, adapter.inspectWindow(app: app, window: window, index: windowIndex))
        }

        if sig.busy { sawBusy = true }

        // Chromium/Electron suspends AX DOM repaints when 100% occluded or minimized.
        // Periodically perform a brief visibility flush so DOM completion surfaces promptly, then restore window stack.
        let now = Date()
        if now.timeIntervalSince(lastFlushTime) >= 3.0 && (!hasReplyIn(sig) || sig.busy) {
            let geom = inspectWindowGeometry(app: app, window: window)
            if geom.minimized || geom.occlusionRatio >= 0.90 {
                lastFlushTime = now
                let wasMinNow = geom.minimized
                if wasMinNow {
                    AXUIElementSetAttributeValue(window, kAXMinimizedAttribute as CFString, false as CFBoolean)
                    RunLoop.current.run(until: Date().addingTimeInterval(0.40))
                } else {
                    _ = activateWindowAndVerifyFrontmost(app: app, window: window, timeout: 0.8)
                    RunLoop.current.run(until: Date().addingTimeInterval(0.30))
                }
                let flushed = adapter.inspectTurnSignal(window: window)
                sig = flushed
                if flushed.busy { sawBusy = true }

                if !flushed.blockingKeys.subtracting(beforeBlockingIds).isEmpty && !flushed.busy {
                    let finalSnap = adapter.inspectWindow(app: app, window: window, index: windowIndex)
                    if restoreFocus {
                        if wasMinNow { AXUIElementSetAttributeValue(window, kAXMinimizedAttribute as CFString, true as CFBoolean) }
                        restoreCtx?.restoreFocusNow()
                    }
                    return (false, true, finalSnap)
                }

                if turnEnded(flushed) {
                    RunLoop.current.run(until: Date().addingTimeInterval(settleThreshold(for: flushed)))
                    let settled = adapter.inspectTurnSignal(window: window)
                    if !settled.busy && settled.promptReady && settled.tailSignature == flushed.tailSignature {
                        let finalSnap = adapter.inspectWindow(app: app, window: window, index: windowIndex)
                        if restoreFocus {
                            if wasMinNow { AXUIElementSetAttributeValue(window, kAXMinimizedAttribute as CFString, true as CFBoolean) }
                            restoreCtx?.restoreFocusNow()
                        }
                        return (true, false, finalSnap)
                    }
                    lastTailSig = settled.tailSignature
                    stableSince = Date()
                }

                if restoreFocus {
                    if wasMinNow {
                        AXUIElementSetAttributeValue(window, kAXMinimizedAttribute as CFString, true as CFBoolean)
                    }
                    restoreCtx?.restoreFocusNow()
                }
            }
        }

        if turnEnded(sig) {
            if sig.tailSignature == lastTailSig {
                if let since = stableSince {
                    if Date().timeIntervalSince(since) >= settleThreshold(for: sig) {
                        return (true, false, adapter.inspectWindow(app: app, window: window, index: windowIndex))
                    }
                } else {
                    stableSince = Date()
                }
            } else {
                lastTailSig = sig.tailSignature
                stableSince = Date()
            }
        } else {
            stableSince = nil
            lastTailSig = sig.tailSignature
        }

        if !newBlocking.isEmpty {
            if let since = stableSince, Date().timeIntervalSince(since) >= 0.85 {
                return (false, true, adapter.inspectWindow(app: app, window: window, index: windowIndex))
            }
            if stableSince == nil { stableSince = Date() }
        }

        RunLoop.current.run(until: Date().addingTimeInterval(interval))
        interval = min(interval * 1.35, 0.90)
    }

    let finalSnap = adapter.inspectWindow(app: app, window: window, index: windowIndex)
    return (false, !finalSnap.blockingActions.isEmpty, finalSnap)
}

// MARK: - Subcommands

func snapshotSummaryDict(_ s: WindowSnapshot, geometry: WindowGeometryInfo? = nil, maxTurns: Int? = nil) -> [String: Any] {
    let selectedTurns: [ChatTurn]
    if let n = maxTurns, n > 0 {
        selectedTurns = Array(s.turns.suffix(n))
    } else {
        selectedTurns = s.turns
    }
    var out: [String: Any] = [
        "app": s.appKey,
        "appName": s.appName,
        "bundleId": s.bundleId,
        "pid": s.pid,
        "windowIndex": s.windowIndex,
        "window": s.windowTitle,
        "chatTitle": s.chatTitle,
        "hasChatPanel": s.hasChatPanel,
        "hasPrompt": s.hasPrompt,
        "mode": s.mode,
        "model": s.model,
        "busy": s.busy,
        "turnCount": s.turns.count,
        "assistantCount": s.assistantCount,
        "latestReply": s.latestReply,
        "turns": selectedTurns.map { $0.toDict() },
        "pendingActions": s.pendingActions.map { $0.toDict() }
    ]
    if let g = geometry {
        out["windowState"] = g.state
        out["minimized"] = g.minimized
        out["maximized"] = g.maximized
        out["occlusionRatio"] = (g.occlusionRatio * 100.0).rounded() / 100.0
    }
    return out
}

func pressSendButtonIfEnabled(_ sbtn: AXUIElement?) -> Bool {
    guard let btn = sbtn else { return false }
    if !axEnabled(btn) || axHasClass(btn, "disabled") { return false }
    return AXUIElementPerformAction(btn, kAXPressAction as CFString) == .success
}

switch subcommand {
case "discover":
    let filterApp = argVal("--app")?.lowercased()
    let axTrusted = AXIsProcessTrusted()
    var appsOut: [[String: Any]] = []
    for adapter in allAdapters {
        if let f = filterApp, adapter.key != f && !(f == "copilot" && adapter.key == "vscode") { continue }
        guard let app = adapter.findRunningApp() else {
            appsOut.append([
                "app": adapter.key,
                "displayName": adapter.displayName,
                "running": false,
                "windows": []
            ])
            continue
        }
        var winInfos: [[String: Any]] = []
        if axTrusted {
            let appEl = wakeElectronAX(app)
            let wins = (axAttr(appEl, kAXWindowsAttribute) as? [AXUIElement]) ?? []
            winInfos = wins.enumerated().map { idx, w in
                let s = adapter.inspectWindow(app: app, window: w, index: idx)
                let g = inspectWindowGeometry(app: app, window: w)
                return [
                    "index": idx,
                    "title": s.windowTitle,
                    "chatTitle": s.chatTitle,
                    "hasChatPanel": s.hasChatPanel,
                    "hasPrompt": s.hasPrompt,
                    "mode": s.mode,
                    "model": s.model,
                    "busy": s.busy,
                    "turnCount": s.turns.count,
                    "pendingActionCount": s.pendingActions.count,
                    "windowState": g.state,
                    "minimized": g.minimized,
                    "maximized": g.maximized,
                    "occlusionRatio": (g.occlusionRatio * 100.0).rounded() / 100.0
                ]
            }
        }
        appsOut.append([
            "app": adapter.key,
            "displayName": adapter.displayName,
            "running": true,
            "pid": app.processIdentifier,
            "bundleId": app.bundleIdentifier ?? "",
            "windows": winInfos
        ])
    }
    var discOut: [String: Any] = ["ok": true, "accessibilityTrusted": axTrusted, "apps": appsOut]
    if !axTrusted {
        discOut["hint"] = "macOS Accessibility permission not granted to host process (AXIsProcessTrusted=false). Enable your host IDE/terminal in System Settings -> Privacy & Security -> Accessibility, or use --transport cli."
    }
    emitJson(discOut)

case "status":
    guard let appKey = argVal("--app") else { fail("status requires --app cursor|vscode") }
    let (_, app, win, snap) = resolveAppAndWindow(appKey: appKey, windowFilter: argVal("--window"))
    let geom = inspectWindowGeometry(app: app, window: win)
    var out = snapshotSummaryDict(snap, geometry: geom, maxTurns: 2)
    out["ok"] = true
    emitJson(out)

case "read":
    guard let appKey = argVal("--app") else { fail("read requires --app cursor|vscode") }
    let maxTurns = Int(argVal("--turns") ?? "10") ?? 10
    let (_, app, win, snap) = resolveAppAndWindow(appKey: appKey, windowFilter: argVal("--window"))
    if !snap.hasChatPanel {
        fail("Chat panel not visible in \(snap.appName) window '\(snap.windowTitle)'", hint: "Open the Chat/Agent view in \(snap.appName) first.")
    }
    let geom = inspectWindowGeometry(app: app, window: win)
    var out = snapshotSummaryDict(snap, geometry: geom, maxTurns: maxTurns)
    out["ok"] = true
    emitJson(out)

case "new-chat":
    guard let appKey = argVal("--app") else { fail("new-chat requires --app cursor|vscode") }
    let wsName = argVal("--workspace-name")
    let restoreFocus = !hasFlag("--no-restore-focus")
    let (adapter, app, win, snap) = resolveAppAndWindow(appKey: appKey, windowFilter: argVal("--window"))
    let restoreCtx = WindowRestoreContext.capture(targetApp: app, targetWindow: win)
    guard let btn = adapter.findNewChatButton(window: win, workspaceName: wsName) else {
        fail("Could not locate New Chat / New Session button in \(snap.appName) window '\(snap.windowTitle)'")
    }
    var pressed = (AXUIElementPerformAction(btn, kAXPressAction as CFString) == .success)
    if !pressed {
        _ = activateWindowAndVerifyFrontmost(app: app, window: win)
        Thread.sleep(forTimeInterval: 0.2)
        if let freshBtn = adapter.findNewChatButton(window: win, workspaceName: wsName) {
            pressed = (AXUIElementPerformAction(freshBtn, kAXPressAction as CFString) == .success)
        }
        if restoreFocus {
            restoreCtx.restoreFocusNow()
            restoreCtx.restoreMinimizedAndHidden()
        }
    }
    Thread.sleep(forTimeInterval: 0.45)
    let afterSnap = adapter.inspectWindow(app: app, window: win, index: snap.windowIndex)
    let geom = inspectWindowGeometry(app: app, window: win)
    var out = snapshotSummaryDict(afterSnap, geometry: geom, maxTurns: 2)
    out["ok"] = pressed
    out["action"] = "new-chat"
    emitJson(out)
    exit(pressed ? 0 : 1)

case "cancel":
    guard let appKey = argVal("--app") else { fail("cancel requires --app cursor|vscode") }
    let (_, _, _, snap) = resolveAppAndWindow(appKey: appKey, windowFilter: argVal("--window"))
    guard let sb = snap.stopButton else {
        emitJson(["ok": true, "cancelled": false, "reason": "not_busy", "app": snap.appKey, "window": snap.windowTitle])
        exit(0)
    }
    let res = AXUIElementPerformAction(sb, kAXPressAction as CFString)
    emitJson(["ok": res == .success, "cancelled": res == .success, "app": snap.appKey, "window": snap.windowTitle])
    exit(res == .success ? 0 : 1)

case "click":
    guard let appKey = argVal("--app") else { fail("click requires --app cursor|vscode") }
    let actionId = argVal("--action-id")
    let labelQuery = argVal("--label")
    if actionId == nil && labelQuery == nil {
        fail("click requires --action-id <id> or --label <substring>")
    }
    let waitSec = Int(argVal("--wait") ?? "0") ?? 0
    let restoreFocus = !hasFlag("--no-restore-focus")
    let (adapter, app, win, snap) = resolveAppAndWindow(appKey: appKey, windowFilter: argVal("--window"))
    let restoreCtx = WindowRestoreContext.capture(targetApp: app, targetWindow: win)

    let targetAction: PendingAction? = snap.pendingActions.first(where: { a in
        if let aid = actionId, a.id == aid { return true }
        if let lq = labelQuery, a.label.localizedCaseInsensitiveContains(lq) { return true }
        return false
    })
    guard let act = targetAction else {
        let avail = snap.pendingActions.map { "\($0.id):\($0.label)" }.joined(separator: ", ")
        fail("Matching action button not found", hint: avail.isEmpty ? "No pending actions visible." : "Available: \(avail)")
    }

    let beforeSignal = adapter.inspectTurnSignal(window: win)

    var okPress = (AXUIElementPerformAction(act.element, kAXPressAction as CFString) == .success)
    var neededActivate = false
    if !okPress {
        neededActivate = true
        _ = activateWindowAndVerifyFrontmost(app: app, window: win)
        Thread.sleep(forTimeInterval: 0.2)
        okPress = (AXUIElementPerformAction(act.element, kAXPressAction as CFString) == .success)
        if restoreFocus {
            restoreCtx.restoreFocusNow()
        }
    }
    guard okPress else {
        if neededActivate && restoreFocus { restoreCtx.restoreMinimizedAndHidden() }
        fail("AXPress failed on button '\(act.label)'")
    }

    if waitSec <= 0 {
        if neededActivate && restoreFocus { restoreCtx.restoreMinimizedAndHidden() }
        emitJson(["ok": true, "clicked": act.label, "actionId": act.id, "app": snap.appKey, "window": snap.windowTitle])
        exit(0)
    }

    let (completed, waiting, afterSnap) = waitForTurnCompletion(
        adapter: adapter, app: app, window: win, windowIndex: snap.windowIndex,
        beforeSignal: beforeSignal, requireChange: true, restoreCtx: restoreCtx, restoreFocus: restoreFocus, waitSec: waitSec
    )
    if neededActivate && restoreFocus {
        restoreCtx.restoreMinimizedAndHidden()
    }
    let geom = inspectWindowGeometry(app: app, window: win)
    var out = snapshotSummaryDict(afterSnap, geometry: geom, maxTurns: 4)
    out["clicked"] = act.label
    out["completed"] = completed
    out["waitingForAction"] = waiting
    out["ok"] = completed || waiting
    emitJson(out)
    if waiting { exit(4) }
    exit(completed ? 0 : 2)

case "send":
    guard let appKey = argVal("--app") else { fail("send requires --app cursor|vscode") }
    guard let filePath = argVal("--file") else { fail("send requires --file <path>") }
    guard let payload = try? String(contentsOfFile: filePath, encoding: .utf8), !payload.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
        fail("Could not read non-empty UTF-8 payload from \(filePath)")
    }
    let verifyNeedle = argVal("--verify") ?? String(payload.prefix(28))
    let waitSec = Int(argVal("--wait") ?? "0") ?? 0
    let restoreFocus = !hasFlag("--no-restore-focus")
    let allowFocusFallback = !hasFlag("--no-focus-fallback")

    let (adapter, app, win, initialSnap) = resolveAppAndWindow(appKey: appKey, windowFilter: argVal("--window"))
    let restoreCtx = WindowRestoreContext.capture(targetApp: app, targetWindow: win)
    let geomBefore = inspectWindowGeometry(app: app, window: win)

    var snap = initialSnap
    var unminimizedForRecovery = false
    if (!snap.hasChatPanel || snap.promptElement == nil) && (restoreCtx.wasMinimized || restoreCtx.wasHidden) {
        if !allowFocusFallback {
            fail("Minimized/hidden window '\(snap.windowTitle)' did not expose prompt input and --no-focus-fallback was set.")
        }
        unminimizedForRecovery = true
        _ = activateWindowAndVerifyFrontmost(app: app, window: win)
        Thread.sleep(forTimeInterval: 0.35)
        snap = adapter.inspectWindow(app: app, window: win, index: snap.windowIndex)
    }

    guard snap.hasChatPanel, let promptEl = snap.promptElement else {
        if unminimizedForRecovery && restoreFocus {
            restoreCtx.restoreFocusNow()
            restoreCtx.restoreMinimizedAndHidden()
        }
        fail("Prompt input not found in \(snap.appName) window '\(snap.windowTitle)'", hint: "Open the Chat panel and make sure the input box is visible.")
    }
    if snap.busy {
        if unminimizedForRecovery && restoreFocus {
            restoreCtx.restoreFocusNow()
            restoreCtx.restoreMinimizedAndHidden()
        }
        fail("\(snap.appName) is currently busy generating a response", hint: "Wait for completion or run 'cancel' first.", extra: ["busy": true, "window": snap.windowTitle])
    }

    let beforeSignal = adapter.inspectTurnSignal(window: win)

    var sendMethod = "ax_background"
    var submitted = false
    var usedFocusFallback = unminimizedForRecovery

    // Attempt 1: Pure background AXValue write + AXPress(Send) — zero focus hijack, zero clipboard touch
    let directSet = AXUIElementSetAttributeValue(promptEl, kAXValueAttribute as CFString, payload as CFString)
    Thread.sleep(forTimeInterval: 0.15)
    var curVal = axValueStr(promptEl)
    if directSet == .success && curVal.contains(verifyNeedle) {
        let midSnap = adapter.inspectWindow(app: app, window: win, index: snap.windowIndex)
        if pressSendButtonIfEnabled(midSnap.sendButton) {
            Thread.sleep(forTimeInterval: 0.25)
            let afterVal = axValueStr(promptEl)
            if afterVal.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || afterVal != curVal {
                submitted = true
            }
        }
    }

    // Attempt 2: Focus-verified, multi-type clipboard-preserving paste fallback (handles Monaco native-edit-context & minimized recovery)
    if !submitted {
        if !allowFocusFallback {
            fail("Background AX send did not sync with editor state and --no-focus-fallback was set.")
        }
        usedFocusFallback = true
        sendMethod = restoreCtx.wasMinimized ? "unminimize_paste_restore" : "focus_paste_restore"

        let becameFront = activateWindowAndVerifyFrontmost(app: app, window: win, timeout: 1.8)
        guard becameFront else {
            if restoreFocus {
                restoreCtx.restoreFocusNow()
                restoreCtx.restoreMinimizedAndHidden()
            }
            fail("Refused to paste: could not confirm \(snap.appName) window '\(snap.windowTitle)' became frontmost.")
        }

        // Re-inspect prompt element after unminimize/activation in case Electron refreshed AX handles
        let activeSnap = adapter.inspectWindow(app: app, window: win, index: snap.windowIndex)
        let activePrompt = activeSnap.promptElement ?? promptEl
        AXUIElementPerformAction(activePrompt, kAXPressAction as CFString)
        AXUIElementSetAttributeValue(activePrompt, kAXFocusedAttribute as CFString, true as CFBoolean)
        Thread.sleep(forTimeInterval: 0.18)

        // Confirm prompt is focused before emitting any synthetic keystrokes
        var isFocused = axBool(activePrompt, kAXFocusedAttribute)
        if !isFocused {
            AXUIElementPerformAction(activePrompt, kAXPressAction as CFString)
            AXUIElementSetAttributeValue(activePrompt, kAXFocusedAttribute as CFString, true as CFBoolean)
            Thread.sleep(forTimeInterval: 0.18)
            isFocused = axBool(activePrompt, kAXFocusedAttribute)
        }
        guard isFocused else {
            if restoreFocus {
                restoreCtx.restoreFocusNow()
                restoreCtx.restoreMinimizedAndHidden()
            }
            fail("Refused to paste: prompt input did not report AXFocused=true in '\(snap.windowTitle)'.")
        }

        let clipBackup = ClipboardSnapshot.capture()
        let pb = NSPasteboard.general
        pb.clearContents()
        pb.setString(payload, forType: .string)
        sendKey(0, flags: .maskCommand) // Cmd+A
        Thread.sleep(forTimeInterval: 0.08)
        sendKey(9, flags: .maskCommand) // Cmd+V
        Thread.sleep(forTimeInterval: 0.25)

        var verified = false
        curVal = axValueStr(activePrompt)
        if curVal.contains(verifyNeedle) {
            verified = true
        } else if axDesc(activePrompt).localizedCaseInsensitiveContains("not accessible") || activeSnap.appKey == "vscode" {
            // VS Code with editor.accessibilitySupport="off" hides AXValue; clear clipboard then Cmd+A/Cmd+C readback proves Monaco holds payload
            pb.clearContents()
            Thread.sleep(forTimeInterval: 0.05)
            sendKey(0, flags: .maskCommand) // Cmd+A
            Thread.sleep(forTimeInterval: 0.06)
            sendKey(8, flags: .maskCommand) // Cmd+C
            Thread.sleep(forTimeInterval: 0.14)
            if let readback = pb.string(forType: .string), readback.contains(verifyNeedle) {
                verified = true
            }
        }
        clipBackup.restore()

        guard verified else {
            if restoreFocus {
                restoreCtx.restoreFocusNow()
                restoreCtx.restoreMinimizedAndHidden()
            }
            fail("Pre-submit verification failed: expected '\(verifyNeedle)' in prompt input. Aborted before submitting.")
        }

        // Prefer AXPress on Send button if enabled, else Return key while still focused
        let midSnap = adapter.inspectWindow(app: app, window: win, index: snap.windowIndex)
        if pressSendButtonIfEnabled(midSnap.sendButton) {
            submitted = true
        } else {
            sendKey(36) // Return
            submitted = true
        }

        if restoreFocus {
            Thread.sleep(forTimeInterval: 0.15)
            restoreCtx.restoreFocusNow()
        }
    }

    if waitSec <= 0 {
        if usedFocusFallback && restoreFocus {
            Thread.sleep(forTimeInterval: 0.2)
            restoreCtx.restoreMinimizedAndHidden()
        }
        let geomAfter = inspectWindowGeometry(app: app, window: win)
        emitJson([
            "ok": submitted,
            "app": snap.appKey,
            "window": snap.windowTitle,
            "sendMethod": sendMethod,
            "windowStateBefore": geomBefore.state,
            "windowStateAfter": geomAfter.state,
            "sent": submitted,
            "waited": false,
            "baseline": baselineDict(beforeSignal)
        ])
        exit(submitted ? 0 : 1)
    }

    let (completed, waiting, afterSnap) = waitForTurnCompletion(
        adapter: adapter, app: app, window: win, windowIndex: snap.windowIndex,
        beforeSignal: beforeSignal, requireChange: true, restoreCtx: restoreCtx, restoreFocus: restoreFocus, waitSec: waitSec
    )
    if restoreCtx.wasMinimized && restoreFocus && !axBool(win, kAXMinimizedAttribute) {
        restoreCtx.restoreMinimizedAndHidden()
        restoreCtx.restoreFocusNow()
    }
    let geomAfter = inspectWindowGeometry(app: app, window: win)
    var out = snapshotSummaryDict(afterSnap, geometry: geomAfter, maxTurns: 2)
    out["sendMethod"] = sendMethod
    out["windowStateBefore"] = geomBefore.state
    out["windowStateAfter"] = geomAfter.state
    out["sent"] = true
    out["baseline"] = baselineDict(beforeSignal)
    out["completed"] = completed
    out["waitingForAction"] = waiting
    if waiting {
        out["ok"] = true
        emitJson(out)
        exit(4)
    }
    if completed {
        out["ok"] = true
        emitJson(out)
        exit(0)
    }
    fputs("WARN: wait timeout (\(waitSec)s) reached before completion.\n", stderr)
    out["ok"] = false
    out["error"] = "wait_timeout"
    emitJson(out)
    exit(2)

case "wait":
    guard let appKey = argVal("--app") else { fail("wait requires --app cursor|vscode") }
    let waitSec = Int(argVal("--wait") ?? "180") ?? 180
    let restoreFocus = !hasFlag("--no-restore-focus")
    let (adapter, app, win, snap) = resolveAppAndWindow(appKey: appKey, windowFilter: argVal("--window"))
    let restoreCtx = WindowRestoreContext.capture(targetApp: app, targetWindow: win)
    let sig0 = adapter.inspectTurnSignal(window: win)
    // With a pre-send baseline, an idle DOM may just mean the response has not started yet
    let baseline: TurnSignal? = argVal("--baseline-count").flatMap { Int($0) }.map { count in
        TurnSignal(busy: false, promptReady: true, assistantCount: count,
                   completionAnchors: Int(argVal("--baseline-anchors") ?? "0") ?? 0,
                   tailSignature: argVal("--baseline-tail") ?? "", pendingActions: [])
    }
    if baseline == nil && !sig0.busy && sig0.promptReady && sig0.blockingKeys.isEmpty {
        let geom = inspectWindowGeometry(app: app, window: win)
        var out = snapshotSummaryDict(snap, geometry: geom, maxTurns: 2)
        out["ok"] = true
        out["completed"] = true
        out["alreadyIdle"] = true
        out["waitingForAction"] = false
        emitJson(out)
        exit(0)
    }
    if !sig0.blockingKeys.isEmpty && !sig0.busy {
        let geom = inspectWindowGeometry(app: app, window: win)
        var out = snapshotSummaryDict(snap, geometry: geom, maxTurns: 2)
        out["ok"] = true
        out["completed"] = false
        out["waitingForAction"] = true
        emitJson(out)
        exit(4)
    }
    let (completed, waiting, afterSnap) = waitForTurnCompletion(
        adapter: adapter, app: app, window: win, windowIndex: snap.windowIndex,
        beforeSignal: baseline ?? sig0, requireChange: baseline != nil, restoreCtx: restoreCtx, restoreFocus: restoreFocus, waitSec: waitSec
    )
    if restoreCtx.wasMinimized && restoreFocus && !axBool(win, kAXMinimizedAttribute) {
        restoreCtx.restoreMinimizedAndHidden()
        restoreCtx.restoreFocusNow()
    }
    let geomAfter = inspectWindowGeometry(app: app, window: win)
    var out = snapshotSummaryDict(afterSnap, geometry: geomAfter, maxTurns: 2)
    out["completed"] = completed
    out["waitingForAction"] = waiting
    if waiting {
        out["ok"] = true
        emitJson(out)
        exit(4)
    }
    if completed {
        out["ok"] = true
        emitJson(out)
        exit(0)
    }
    fputs("WARN: wait timeout (\(waitSec)s) reached before completion.\n", stderr)
    out["ok"] = false
    out["error"] = "wait_timeout"
    emitJson(out)
    exit(2)

case "window-op":
    guard let appKey = argVal("--app") else { fail("window-op requires --app cursor|vscode") }
    guard let op = argVal("--op") else { fail("window-op requires --op inspect|raise|minimize|unminimize|set-frame|cover-with") }
    let (_, app, win, snap) = resolveAppAndWindow(appKey: appKey, windowFilter: argVal("--window"))

    switch op {
    case "inspect":
        var g = inspectWindowGeometry(app: app, window: win).toDict()
        g["ok"] = true
        g["app"] = snap.appKey
        g["window"] = snap.windowTitle
        g["windowIndex"] = snap.windowIndex
        emitJson(g)

    case "raise":
        let ok = activateWindowAndVerifyFrontmost(app: app, window: win, timeout: 1.5)
        Thread.sleep(forTimeInterval: 0.2)
        var g = inspectWindowGeometry(app: app, window: win).toDict()
        g["ok"] = ok
        g["app"] = snap.appKey
        g["window"] = snap.windowTitle
        emitJson(g)
        exit(ok ? 0 : 1)

    case "minimize":
        AXUIElementSetAttributeValue(win, kAXMinimizedAttribute as CFString, true as CFBoolean)
        let deadline = Date().addingTimeInterval(1.2)
        while Date() < deadline && !axBool(win, kAXMinimizedAttribute) {
            Thread.sleep(forTimeInterval: 0.08)
        }
        Thread.sleep(forTimeInterval: 0.2)
        var g = inspectWindowGeometry(app: app, window: win).toDict()
        g["ok"] = axBool(win, kAXMinimizedAttribute)
        g["app"] = snap.appKey
        g["window"] = snap.windowTitle
        emitJson(g)
        exit(axBool(win, kAXMinimizedAttribute) ? 0 : 1)

    case "unminimize":
        AXUIElementSetAttributeValue(win, kAXMinimizedAttribute as CFString, false as CFBoolean)
        let deadline = Date().addingTimeInterval(1.2)
        while Date() < deadline && axBool(win, kAXMinimizedAttribute) {
            Thread.sleep(forTimeInterval: 0.08)
        }
        Thread.sleep(forTimeInterval: 0.25)
        var g = inspectWindowGeometry(app: app, window: win).toDict()
        g["ok"] = !axBool(win, kAXMinimizedAttribute)
        g["app"] = snap.appKey
        g["window"] = snap.windowTitle
        emitJson(g)
        exit(!axBool(win, kAXMinimizedAttribute) ? 0 : 1)

    case "set-frame":
        guard let frameStr = argVal("--frame") else { fail("set-frame requires --frame x,y,w,h") }
        let nums = frameStr.split(separator: ",").compactMap { Double($0.trimmingCharacters(in: .whitespaces)) }
        guard nums.count == 4 else { fail("Invalid --frame '\(frameStr)'; expected x,y,w,h") }
        if axBool(win, kAXMinimizedAttribute) {
            AXUIElementSetAttributeValue(win, kAXMinimizedAttribute as CFString, false as CFBoolean)
            Thread.sleep(forTimeInterval: 0.3)
        }
        setWindowFrame(win, rect: CGRect(x: nums[0], y: nums[1], width: nums[2], height: nums[3]))
        Thread.sleep(forTimeInterval: 0.2)
        var g = inspectWindowGeometry(app: app, window: win).toDict()
        g["ok"] = true
        g["app"] = snap.appKey
        g["window"] = snap.windowTitle
        emitJson(g)

    case "cover-with":
        guard let otherAppKey = argVal("--other-app") else { fail("cover-with requires --other-app cursor|vscode") }
        let mode = (argVal("--mode") ?? "full").lowercased()
        let (_, otherApp, otherWin, _) = resolveAppAndWindow(appKey: otherAppKey, windowFilter: argVal("--other-window"))

        if axBool(win, kAXMinimizedAttribute) {
            AXUIElementSetAttributeValue(win, kAXMinimizedAttribute as CFString, false as CFBoolean)
            Thread.sleep(forTimeInterval: 0.3)
        }
        if axBool(otherWin, kAXMinimizedAttribute) {
            AXUIElementSetAttributeValue(otherWin, kAXMinimizedAttribute as CFString, false as CFBoolean)
            Thread.sleep(forTimeInterval: 0.3)
        }

        let curFrame = axWindowFrame(win)
        let otherCurFrame = axWindowFrame(otherWin)
        let targetScreen = NSScreen.screens.first(where: { axFullRect(for: $0).intersects(curFrame) }) ?? NSScreen.screens.first
        let otherScreen = NSScreen.screens.first(where: { axFullRect(for: $0).intersects(otherCurFrame) }) ?? targetScreen

        func arrangeOnScreen(_ screen: NSScreen) {
            let vf = axVisibleRect(for: screen)
            // Secondary monitors expose full screen height in visibleFrame even when macOS draws a ~30px menu bar at top
            let safeMinY = (screen === NSScreen.screens.first) ? vf.minY : (vf.minY + 32.0)
            let safeHeight = vf.maxY - safeMinY
            if mode == "partial" {
                let tw = min(900.0, max(700.0, vf.width * 0.54))
                let th = min(640.0, max(500.0, safeHeight * 0.66))
                let tx = vf.minX + 36.0
                let ty = safeMinY + 24.0
                setWindowFrame(win, rect: CGRect(x: tx, y: ty, width: tw, height: th))
                RunLoop.current.run(until: Date().addingTimeInterval(0.25))
                let actualT = axWindowFrame(win)
                let ox = actualT.minX + actualT.width * 0.50
                let ow = min(960.0, max(700.0, vf.maxX - ox - 16.0))
                let oh = min(safeHeight - 24.0, max(actualT.height + 30.0, 560.0))
                let oy = max(safeMinY + 8.0, actualT.minY - 10.0)
                setWindowFrame(otherWin, rect: CGRect(x: ox, y: oy, width: ow, height: oh))
            } else {
                // Full occlusion: place non-maximized target with menu-bar clearance, then wrap actualT cleanly with otherWin
                let tw = min(840.0, max(680.0, vf.width * 0.50))
                let th = min(580.0, max(480.0, safeHeight * 0.58))
                let tx = vf.minX + 80.0
                let ty = safeMinY + 30.0
                setWindowFrame(win, rect: CGRect(x: tx, y: ty, width: tw, height: th))
                RunLoop.current.run(until: Date().addingTimeInterval(0.25))
                let actualT = axWindowFrame(win)
                let ox = max(vf.minX + 8.0, actualT.minX - 40.0)
                let oy = max(safeMinY, actualT.minY - 16.0)
                let ow = min(vf.maxX - ox - 8.0, actualT.width + 140.0)
                let oh = min(vf.maxY - oy - 8.0, actualT.height + 100.0)
                setWindowFrame(otherWin, rect: CGRect(x: ox, y: oy, width: ow, height: oh))
            }
            RunLoop.current.run(until: Date().addingTimeInterval(0.25))
            _ = activateWindowAndVerifyFrontmost(app: otherApp, window: otherWin, timeout: 2.0)
            RunLoop.current.run(until: Date().addingTimeInterval(0.25))
        }

        if let scr = targetScreen {
            arrangeOnScreen(scr)
            let checkGeom = inspectWindowGeometry(app: app, window: win)
            // If macOS blocked otherWin from moving onto target's monitor, arrange both on otherWin's monitor instead
            if let oScr = otherScreen, oScr !== scr {
                let needsSwap = (mode == "full" && checkGeom.occlusionRatio < 0.85) || (mode == "partial" && checkGeom.occlusionRatio < 0.10)
                if needsSwap {
                    arrangeOnScreen(oScr)
                }
            }
        }

        var g = inspectWindowGeometry(app: app, window: win).toDict()
        g["ok"] = true
        g["app"] = snap.appKey
        g["window"] = snap.windowTitle
        g["mode"] = mode
        emitJson(g)

    default:
        fail("Unknown --op '\(op)'", hint: "Supported ops: inspect, raise, minimize, unminimize, set-frame, cover-with.")
    }

default:
    fail("Unknown command '\(subcommand)'", hint: "Run 'desktop-ax-driver --help' for usage.")
}
