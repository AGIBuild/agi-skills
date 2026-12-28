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

/// `open -W` (how the controller launches this app bundle) drops exit codes, so mirror the code into AC_RC_FILE.
func finish(_ code: Int32) -> Never {
    if let p = ProcessInfo.processInfo.environment["AC_RC_FILE"] { try? String(code).write(toFile: p, atomically: true, encoding: .utf8) }
    Foundation.exit(code)
}

func fail(_ msg: String, hint: String? = nil, code: Int32 = 1, errorClass: String? = nil, extra: [String: Any] = [:]) -> Never {
    var obj: [String: Any] = ["ok": false, "error": msg]
    if let ec = errorClass { obj["errorClass"] = ec }
    if let h = hint { obj["hint"] = h }
    for (k, v) in extra { obj[k] = v }
    emitJson(obj)
    finish(code)
}

func printHelp() {
    print("""
desktop-ax-driver — Unified macOS Desktop Accessibility Engine (Spec-Driven)

Usage:
  desktop-ax-driver discover  [--app <key>] [--adapters-dir <dir>] [--compact]
  desktop-ax-driver status    --app <key> [--window <sub|idx>] [--compact]
  desktop-ax-driver read      --app <key> [--window <sub|idx>] [--turns <N>] [--compact]
  desktop-ax-driver chats     --app <key> [--window <sub|idx>] [--compact]
  desktop-ax-driver open-chat --app <key> --title <substring> [--window <sub|idx>] [--no-restore-focus] [--compact]
  desktop-ax-driver new-chat  --app <key> [--window <sub|idx>] [--workspace-name <name>] [--compact]
  desktop-ax-driver send      --app <key> --file <path> [--window <sub|idx>] [--verify <str>] [--wait <sec>] [--stall-timeout <sec>] [--watch-file <path>] [--no-restore-focus] [--no-focus-fallback] [--compact]
  desktop-ax-driver wait      --app <key> [--window <sub|idx>] [--wait <sec>] [--stall-timeout <sec>] [--watch-file <path>] [--no-restore-focus] [--compact]
  desktop-ax-driver click     --app <key> (--action-id <id> | --label <sub >) [--window <sub|idx>] [--wait <sec>] [--stall-timeout <sec>] [--watch-file <path>] [--no-restore-focus] [--compact]
  desktop-ax-driver cancel    --app <key> [--window <sub|idx>] [--compact]
  desktop-ax-driver inspect   --app <key> [--window <sub|idx>] [--query <substr>] [--max-depth <N>] [--max-nodes <N>] [--compact]
  desktop-ax-driver act       --app <key> --path <0.2.1> --op press|click|focus-paste [--file <path>|--text <str>] [--replace] [--window <sub|idx>] [--no-restore-focus] [--compact]
  desktop-ax-driver window-op --app <key> --op <inspect|raise|minimize|unminimize|set-frame|cover-with> [--window <sub|idx>] [--frame x,y,w,h] [--other-app <key>] [--other-window <sub>] [--mode full|partial] [--compact]
  desktop-ax-driver --help

Exit codes:
  0  Success
  1  Config, permission, app-not-running, or UI drift/element error
  2  Stall or hard wait timeout reached before completion
  4  Stopped early: target is waiting for user/card interaction (approval or question)
""")
}

if subcommand == "--help" || subcommand == "-h" || subcommand == "help" || hasFlag("--help") || hasFlag("-h") {
    printHelp()
    finish(0)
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

func axActionNames(_ el: AXUIElement) -> [String] {
    var names: CFArray?
    AXUIElementCopyActionNames(el, &names)
    return (names as? [String]) ?? []
}

/// Real left click at the element's center (for rows without AXPress). Needs keyboard/mouse event permission; restores the cursor.
func clickCenter(of el: AXUIElement) {
    let f = axWindowFrame(el)
    let pt = CGPoint(x: f.midX, y: f.midY)
    let origin = CGEvent(source: nil)?.location ?? pt
    let src = CGEventSource(stateID: .hidSystemState)
    for type in [CGEventType.mouseMoved, .leftMouseDown, .leftMouseUp] {
        CGEvent(mouseEventSource: src, mouseType: type, mouseCursorPosition: pt, mouseButton: .left)?.post(tap: .cghidEventTap)
        Thread.sleep(forTimeInterval: 0.04)
    }
    CGWarpMouseCursorPosition(origin)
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

func collectCleanTextBounded(_ root: AXUIElement, skipSubtree: (AXUIElement) -> Bool = { _ in false }, maxNodes: Int = 4000, maxDepth: Int = 64) -> (text: String, truncated: Bool) {
    var parts: [String] = []
    var visited = 0
    var truncated = false
    func walk(_ el: AXUIElement, _ depth: Int) {
        if visited >= maxNodes {
            truncated = true
            return
        }
        if depth > maxDepth {
            truncated = true
            return
        }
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
    return (compact.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines), truncated)
}

func collectCleanText(_ root: AXUIElement, skipSubtree: (AXUIElement) -> Bool = { _ in false }, maxNodes: Int = 4000) -> String {
    return collectCleanTextBounded(root, skipSubtree: skipSubtree, maxNodes: maxNodes).text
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
    let domTruncated: Bool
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
    let hasActiveProgress: Bool
    let hasBusyTail: Bool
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

/// One existing conversation listed in an app's sidebar (only rows currently rendered in the AX tree).
struct ChatItem {
    let title: String
    let selected: Bool
    let element: AXUIElement
    /// true when the row supports AXPress; otherwise it needs a real mouse click.
    let pressable: Bool
}

protocol DesktopAppAdapter {
    var key: String { get }
    var displayName: String { get }
    func findRunningApp() -> NSRunningApplication?
    func inspectWindow(app: NSRunningApplication, window: AXUIElement, index: Int) -> WindowSnapshot
    func inspectTurnSignal(window: AXUIElement) -> TurnSignal
    func findNewChatButton(window: AXUIElement, workspaceName: String?) -> AXUIElement?
    func listChats(window: AXUIElement) -> [ChatItem]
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

/// Stricter classifier for interactive cards rendered outside the transcript (e.g. docked AskQuestion / approval bars),
/// deliberately excluding post-edit file review controls like "Keep", "Keep all", "Undo", or "Dismiss".
func dockActionCategory(label: String) -> String? {
    let l = label.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if l.isEmpty || l.count > 80 { return nil }
    if l.hasPrefix("submit") || l.hasPrefix("send answer") || l.hasPrefix("confirm") || l == "skip" {
        return "question"
    }
    let dockApprovalExact = ["allow", "allow once", "allow always", "allow for this session", "approve", "reject", "deny", "decline"]
    if dockApprovalExact.contains(l) { return "approval" }
    if l.hasPrefix("allow ") || l.hasPrefix("approve ") || l.hasPrefix("reject ") || l.hasPrefix("deny ") || l.hasPrefix("run ") {
        return "approval"
    }
    return nil
}

// MARK: - Declarative Spec-Driven Adapter Engine (scripts/adapters/*.json)

final class SelectorSpec: Decodable {
    let role: String?
    let roles: [String]?
    let desc: String?
    let descPrefix: String?
    let descContains: String?
    let title: String?
    let titlePrefix: String?
    let titleContains: String?
    let valuePrefix: String?
    let labelContainsAny: [String]?
    let classAny: [String]?
    let classAll: [String]?
    let enabled: Bool?
    let hasAction: String?
    let nonEmptyDesc: Bool?
    let anyOf: [SelectorSpec]?
    let not: SelectorSpec?

    func matches(_ el: AXUIElement) -> Bool {
        if let r = role, axRole(el) != r { return false }
        if let rs = roles, !rs.contains(axRole(el)) { return false }
        if let d = desc, axDesc(el) != d { return false }
        if let dp = descPrefix, !axDesc(el).hasPrefix(dp) { return false }
        if let dc = descContains, !axDesc(el).localizedCaseInsensitiveContains(dc) { return false }
        if let t = title, axTitle(el) != t { return false }
        if let tp = titlePrefix, !axTitle(el).hasPrefix(tp) { return false }
        if let tc = titleContains, !axTitle(el).localizedCaseInsensitiveContains(tc) { return false }
        if let vp = valuePrefix, !axValueStr(el).hasPrefix(vp) { return false }
        if let lca = labelContainsAny {
            let combined = "\(axDesc(el).lowercased()) \(axTitle(el).lowercased())"
            if !lca.contains(where: { combined.contains($0.lowercased()) }) { return false }
        }
        if let ca = classAny, !ca.contains(where: { axHasClass(el, $0) }) { return false }
        if let call = classAll, !call.allSatisfy({ axHasClass(el, $0) }) { return false }
        if let en = enabled, axEnabled(el) != en { return false }
        if let ha = hasAction, !axActionNames(el).contains(ha) { return false }
        if let ned = nonEmptyDesc, ned && axDesc(el).isEmpty { return false }
        if let neg = not, neg.matches(el) { return false }
        if let any = anyOf, !any.isEmpty, !any.contains(where: { $0.matches(el) }) { return false }
        return true
    }
}

struct SearchSpec: Decodable {
    let selector: SelectorSpec
    let skip: SelectorSpec?
    let skipTranscript: Bool?
    let scope: String?
    let source: String?
    let fallbackLabel: String?
    let maxDepth: Int
    let maxNodes: Int
}

struct AppMatchSpec: Decodable {
    let bundleIds: [String]
    let pathContains: [String]
    let pathExcludes: [String]
}

struct CompletionAnchorSpec: Decodable {
    let mode: String
    let selector: SelectorSpec
}

struct TurnsSpec: Decodable {
    let rowSelector: SelectorSpec
    let userSelector: SelectorSpec
    let assistantSelector: SelectorSpec
    let stickySelector: SelectorSpec?
    let assistantPartsSelector: SelectorSpec?
    let skipSubtree: SelectorSpec
    let fallbackRowDesc: Bool
    let completionAnchors: CompletionAnchorSpec
    let busyTailMarkers: [String]
    let pendingActionSkip: SelectorSpec
    let pendingActionButton: SelectorSpec
}

struct ChatsSpec: Decodable {
    let sidebar: SearchSpec?
    let listContainer: SearchSpec?
    let rowSelector: SelectorSpec
    let maxDepth: Int
    let maxNodes: Int
    let chromeExclude: [String]
    let excludeDescPrefixes: [String]
    let titleCutBefore: [String]
    let selectedClass: String?
    let pressable: Bool
}

struct NewChatSpec: Decodable {
    let workspaceDescContains: String?
    let buttonSelector: SelectorSpec
    let maxDepth: Int
    let maxNodes: Int
}

struct AdapterSpec: Decodable {
    let key: String
    let aliases: [String]
    let displayName: String
    let app: AppMatchSpec
    let chatRoot: SearchSpec
    let chatTitle: SearchSpec
    let transcript: SearchSpec
    let prompt: SearchSpec
    let promptContainer: SearchSpec?
    let metaStrategy: String
    let stopButton: SearchSpec
    let sendButton: SearchSpec
    let activeProgress: SearchSpec?
    let turns: TurnsSpec
    let chats: ChatsSpec
    let newChat: NewChatSpec
}

struct SpecDesktopAdapter: DesktopAppAdapter {
    let spec: AdapterSpec
    var key: String { spec.key }
    var displayName: String { spec.displayName }

    func findRunningApp() -> NSRunningApplication? {
        return NSWorkspace.shared.runningApplications.first(where: { app in
            let bid = app.bundleIdentifier ?? ""
            let path = app.bundleURL?.path ?? ""
            if spec.app.pathExcludes.contains(where: { path.contains($0) }) { return false }
            return spec.app.bundleIds.contains(bid) || spec.app.pathContains.contains(where: { path.contains($0) })
        })
    }

    private func skipFn(_ sel: SelectorSpec?, transcript: Bool = false) -> (AXUIElement) -> Bool {
        let tSel = transcript ? spec.transcript.selector : nil
        return { el in
            if let s = sel, s.matches(el) { return true }
            if let ts = tSel, ts.matches(el) { return true }
            return false
        }
    }

    private func parseVSCodePromptMeta(_ desc: String) -> (mode: String, model: String) {
        var mode = ""
        var model = ""
        if let open = desc.firstIndex(of: "("), let close = desc[open...].firstIndex(of: ")") {
            mode = String(desc[desc.index(after: open)..<close]).trimmingCharacters(in: .whitespacesAndNewlines)
        }
        let parts = desc.components(separatedBy: ",").map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }.filter { !$0.isEmpty }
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

    private func extractMeta(chat: AXUIElement, promptEl: AXUIElement?, promptContainer: AXUIElement?) -> (mode: String, model: String) {
        if spec.metaStrategy == "cursor_buttons", let pc = promptContainer {
            var modeStr = ""
            var modelStr = ""
            let btns = findAll(pc, maxDepth: 14, maxNodes: 800) {
                let r = axRole($0)
                return r == "AXButton" || r == "AXPopUpButton" || r == "AXComboBox"
            }
            for b in btns {
                let d = axDesc(b).lowercased()
                let t = axTitle(b).lowercased()
                if (d.contains("model") || d.contains("select model")) && modelStr.isEmpty {
                    let raw = axTitle(b).isEmpty ? axDesc(b) : axTitle(b)
                    modelStr = raw.replacingOccurrences(of: "Model, ", with: "").trimmingCharacters(in: .whitespacesAndNewlines)
                } else if (d.contains("mode") || ["agent", "ask", "plan", "debug"].contains(t)) && modeStr.isEmpty {
                    let raw = axTitle(b).isEmpty ? axDesc(b) : axTitle(b)
                    modeStr = raw.replacingOccurrences(of: "Mode, ", with: "").trimmingCharacters(in: .whitespacesAndNewlines)
                }
            }
            return (modeStr, modelStr)
        }
        if spec.metaStrategy == "vscode_prompt_and_toolbar" {
            var meta: (mode: String, model: String) = promptEl.map { parseVSCodePromptMeta(axDesc($0)) } ?? ("", "")
            if meta.mode.isEmpty || meta.model.isEmpty {
                let skipT = skipFn(nil, transcript: true)
                if let tb = findFirst(chat, maxDepth: 20, maxNodes: 2500, skip: skipT, match: { axHasClass($0, "chat-input-toolbars") }) {
                    for p in findAll(tb, maxDepth: 10, maxNodes: 400, match: { axRole($0) == "AXPopUpButton" }) {
                        let d = axDesc(p).trimmingCharacters(in: .whitespacesAndNewlines)
                        if axHasClass(p, "model-picker-name") && meta.model.isEmpty {
                            meta.model = d.replacingOccurrences(of: "Models, ", with: "").trimmingCharacters(in: .whitespacesAndNewlines)
                        } else if axHasClass(p, "action-label") && meta.mode.isEmpty && !d.isEmpty && !d.lowercased().contains("model") {
                            meta.mode = d
                        }
                    }
                }
            }
            return meta
        }
        return ("", "")
    }

    private func extractAssistantText(_ row: AXUIElement, maxNodes: Int) -> (text: String, truncated: Bool) {
        let skip = skipFn(spec.turns.skipSubtree)
        var text = ""
        var truncated = false
        if let partsSel = spec.turns.assistantPartsSelector {
            let parts = findAll(row, maxDepth: 15, maxNodes: maxNodes, skip: skip) { partsSel.matches($0) }
            var chunks: [String] = []
            for p in parts {
                let res = collectCleanTextBounded(p, maxNodes: min(maxNodes, 6000))
                if res.truncated { truncated = true }
                if !res.text.isEmpty { chunks.append(res.text) }
            }
            text = chunks.joined(separator: "\n\n")
        } else {
            let res = collectCleanTextBounded(row, skipSubtree: skip, maxNodes: maxNodes)
            text = res.text
            truncated = res.truncated
        }
        if text.isEmpty && spec.turns.fallbackRowDesc {
            text = stripA11yHint(axDesc(row))
        }
        return (text, truncated)
    }

    private func collectPendingActions(chat: AXUIElement?, transcript: AXUIElement?, stopBtn: AXUIElement?, maxNodes: Int) -> [PendingAction] {
        var actions: [PendingAction] = []
        var seenLabels: Set<String> = []
        let skip = skipFn(spec.turns.pendingActionSkip)
        var idx = 0
        if let tr = transcript {
            let btns = findAll(tr, maxDepth: 25, maxNodes: maxNodes, skip: skip) { spec.turns.pendingActionButton.matches($0) }
            for b in btns {
                let label = axTitle(b).isEmpty ? axDesc(b) : axTitle(b)
                if let cat = actionCategory(label: label) {
                    idx += 1
                    seenLabels.insert("\(cat):\(label.lowercased())")
                    actions.append(PendingAction(id: "act-\(idx)", label: label, category: cat, element: b))
                }
            }
        }
        // Also scan chat dock outside transcript for AskQuestion / tool approval overlays (e.g. Submit / Skip / Allow)
        if let chatRoot = chat {
            let dockSkip = skipFn(spec.turns.pendingActionSkip, transcript: true)
            let dockBtns = findAll(chatRoot, maxDepth: 20, maxNodes: 2500, skip: dockSkip) { spec.turns.pendingActionButton.matches($0) }
            for b in dockBtns {
                let label = axTitle(b).isEmpty ? axDesc(b) : axTitle(b)
                if let cat = dockActionCategory(label: label) {
                    let key = "\(cat):\(label.lowercased())"
                    if !seenLabels.contains(key) {
                        idx += 1
                        seenLabels.insert(key)
                        actions.append(PendingAction(id: "act-\(idx)", label: label, category: cat, element: b))
                    }
                }
            }
        }
        if let sb = stopBtn {
            let fallback = spec.stopButton.fallbackLabel ?? "Stop"
            let label = !axTitle(sb).isEmpty ? axTitle(sb) : (!axDesc(sb).isEmpty ? axDesc(sb) : fallback)
            actions.append(PendingAction(id: "stop", label: label, category: "stop", element: sb))
        }
        return actions
    }

    private func hasBusyTailMarker(transcript: AXUIElement, maxNodes: Int, suffixCount: Int) -> Bool {
        guard !spec.turns.busyTailMarkers.isEmpty else { return false }
        let tailText = findAll(transcript, maxDepth: 25, maxNodes: maxNodes) { axRole($0) == "AXStaticText" }.suffix(suffixCount)
        for st in tailText {
            let v = axValueStr(st).trimmingCharacters(in: .whitespacesAndNewlines)
            if spec.turns.busyTailMarkers.contains(where: { v == $0 || v.hasPrefix($0 + " ") || v.hasPrefix($0 + "...") }) {
                return true
            }
        }
        return false
    }

    func inspectWindow(app: NSRunningApplication, window: AXUIElement, index: Int) -> WindowSnapshot {
        let wTitle = axTitle(window).isEmpty ? "(untitled)" : axTitle(window)
        guard let chat = findFirst(window, maxDepth: spec.chatRoot.maxDepth, maxNodes: spec.chatRoot.maxNodes,
                                   skip: skipFn(spec.chatRoot.skip), match: { spec.chatRoot.selector.matches($0) }) else {
            return WindowSnapshot(
                appKey: key, appName: app.localizedName ?? displayName, bundleId: app.bundleIdentifier ?? "",
                pid: app.processIdentifier, windowIndex: index, windowTitle: wTitle, chatTitle: "",
                hasChatPanel: false, hasPrompt: false, mode: "", model: "", busy: false,
                completionAnchors: 0, domTruncated: false, turns: [], pendingActions: [],
                promptElement: nil, sendButton: nil, stopButton: nil
            )
        }

        let titleRoot = (spec.chatTitle.scope == "window") ? window : chat
        let titleEl = findFirst(titleRoot, maxDepth: spec.chatTitle.maxDepth, maxNodes: spec.chatTitle.maxNodes,
                                skip: skipFn(spec.chatTitle.skip), match: { spec.chatTitle.selector.matches($0) })
        let chatTitle: String
        if let te = titleEl {
            if spec.chatTitle.source == "desc" {
                chatTitle = axDesc(te)
            } else if spec.chatTitle.source == "text_or_desc" {
                let firstText = findFirst(te, maxDepth: 6, maxNodes: 30, match: {
                    guard axRole($0) == "AXStaticText" else { return false }
                    let v = axValueStr($0).trimmingCharacters(in: .whitespacesAndNewlines)
                    return !v.isEmpty && v.lowercased() != "chat" && v.unicodeScalars.contains(where: { CharacterSet.alphanumerics.contains($0) })
                }).map { axValueStr($0).trimmingCharacters(in: .whitespacesAndNewlines) } ?? ""
                if !firstText.isEmpty {
                    chatTitle = firstText
                } else {
                    let rawDesc = axDesc(te)
                    if let lastSeg = rawDesc.components(separatedBy: " / ").last?.trimmingCharacters(in: .whitespacesAndNewlines), !lastSeg.isEmpty {
                        chatTitle = lastSeg
                    } else {
                        chatTitle = rawDesc
                    }
                }
            } else {
                chatTitle = axTitle(te).isEmpty ? collectCleanText(te, maxNodes: 20) : axTitle(te)
            }
        } else {
            chatTitle = (spec.chatTitle.scope == "window") ? wTitle : ""
        }

        let promptEl = findFirst(chat, maxDepth: spec.prompt.maxDepth, maxNodes: spec.prompt.maxNodes,
                                 skip: skipFn(spec.prompt.skip, transcript: spec.prompt.skipTranscript ?? false),
                                 match: { spec.prompt.selector.matches($0) })

        let promptContainer: AXUIElement? = spec.promptContainer.flatMap { pc in
            findFirst(chat, maxDepth: pc.maxDepth, maxNodes: pc.maxNodes,
                      skip: skipFn(pc.skip, transcript: pc.skipTranscript ?? false),
                      match: { pc.selector.matches($0) })
        }

        let stopRoot: AXUIElement? = (spec.stopButton.scope == "promptContainer") ? promptContainer : chat
        let stopBtn = stopRoot.flatMap {
            findFirst($0, maxDepth: spec.stopButton.maxDepth, maxNodes: spec.stopButton.maxNodes,
                      skip: skipFn(spec.stopButton.skip, transcript: spec.stopButton.scope != "promptContainer"),
                      match: { spec.stopButton.selector.matches($0) })
        }

        let sendRoot: AXUIElement? = (spec.sendButton.scope == "promptContainer") ? promptContainer : chat
        let sendBtn = sendRoot.flatMap {
            findFirst($0, maxDepth: spec.sendButton.maxDepth, maxNodes: spec.sendButton.maxNodes,
                      skip: skipFn(spec.sendButton.skip, transcript: spec.sendButton.scope != "promptContainer"),
                      match: { spec.sendButton.selector.matches($0) })
        }

        let activeProgress = spec.activeProgress.flatMap { ap in
            findFirst(chat, maxDepth: ap.maxDepth, maxNodes: ap.maxNodes, match: { ap.selector.matches($0) })
        }

        let meta = extractMeta(chat: chat, promptEl: promptEl, promptContainer: promptContainer)
        var turns: [ChatTurn] = []
        var anchorCount = 0
        var domTruncated = false
        var busy = (stopBtn != nil) || (activeProgress != nil)
        var actions: [PendingAction] = []

        if let transcript = findFirst(chat, maxDepth: spec.transcript.maxDepth, maxNodes: spec.transcript.maxNodes,
                                      match: { spec.transcript.selector.matches($0) }) {
            let rows = findAll(transcript, maxDepth: 20, maxNodes: 8000) { spec.turns.rowSelector.matches($0) }
            var normalUserTexts: Set<String> = []
            var stickyUsers: [ChatTurn] = []
            for row in rows {
                let isSticky = spec.turns.stickySelector?.matches(row) ?? false
                let isUser = spec.turns.userSelector.matches(row)
                let role = isUser ? "user" : "assistant"
                let text: String
                if isUser {
                    let t = collectCleanText(row, skipSubtree: skipFn(spec.turns.skipSubtree), maxNodes: 2000)
                    text = t.isEmpty ? axDesc(row) : t
                } else {
                    let extracted = extractAssistantText(row, maxNodes: 15000)
                    text = extracted.text
                    if extracted.truncated { domTruncated = true }
                }
                if !text.isEmpty {
                    if isSticky && isUser {
                        stickyUsers.append(ChatTurn(index: 0, role: "user", text: text))
                    } else {
                        if isUser { normalUserTexts.insert(text) }
                        turns.append(ChatTurn(index: turns.count, role: role, text: text))
                    }
                }
            }
            let missingSticky = stickyUsers.filter { !normalUserTexts.contains($0.text) }
            if !missingSticky.isEmpty {
                turns = (missingSticky + turns).enumerated().map { ChatTurn(index: $0.offset, role: $0.element.role, text: $0.element.text) }
            }

            if spec.turns.completionAnchors.mode == "count_in_transcript" {
                anchorCount = findAll(transcript, maxDepth: 20, maxNodes: 6000) { spec.turns.completionAnchors.selector.matches($0) }.count
            } else {
                anchorCount = turns.filter { $0.role == "assistant" }.count
            }

            if !busy && hasBusyTailMarker(transcript: transcript, maxNodes: 5000, suffixCount: 10) {
                busy = true
            }
            actions = collectPendingActions(chat: chat, transcript: transcript, stopBtn: stopBtn, maxNodes: 6000)
        } else {
            actions = collectPendingActions(chat: chat, transcript: nil, stopBtn: stopBtn, maxNodes: 3000)
        }

        return WindowSnapshot(
            appKey: key, appName: app.localizedName ?? displayName, bundleId: app.bundleIdentifier ?? "",
            pid: app.processIdentifier, windowIndex: index, windowTitle: wTitle, chatTitle: chatTitle,
            hasChatPanel: true, hasPrompt: promptEl != nil, mode: meta.mode, model: meta.model,
            busy: busy, completionAnchors: anchorCount, domTruncated: domTruncated, turns: turns, pendingActions: actions,
            promptElement: promptEl, sendButton: sendBtn, stopButton: stopBtn
        )
    }

    func listChats(window: AXUIElement) -> [ChatItem] {
        let cs = spec.chats
        let searchRoot: AXUIElement
        if let sb = cs.sidebar {
            guard let el = findFirst(window, maxDepth: sb.maxDepth, maxNodes: sb.maxNodes, match: { sb.selector.matches($0) }) else {
                return []
            }
            searchRoot = el
        } else {
            searchRoot = window
        }

        let containers: [AXUIElement]
        if let lc = cs.listContainer {
            containers = findAll(searchRoot, maxDepth: lc.maxDepth, maxNodes: lc.maxNodes, match: { lc.selector.matches($0) })
        } else {
            containers = [searchRoot]
        }

        let chrome = Set(cs.chromeExclude)
        let rows = containers.flatMap { c in
            findAll(c, maxDepth: cs.maxDepth, maxNodes: cs.maxNodes) { el in
                guard cs.rowSelector.matches(el) else { return false }
                let d = axDesc(el)
                if chrome.contains(d) { return false }
                if cs.excludeDescPrefixes.contains(where: { d.hasPrefix($0) }) { return false }
                return true
            }
        }

        return rows.map { el in
            var title = axDesc(el)
            for cut in cs.titleCutBefore {
                if let range = title.range(of: cut) {
                    title = String(title[..<range.lowerBound])
                }
            }
            let selected = cs.selectedClass.map { axHasClass(el, $0) } ?? false
            return ChatItem(title: title, selected: selected, element: el, pressable: cs.pressable)
        }
    }

    func findNewChatButton(window: AXUIElement, workspaceName: String?) -> AXUIElement? {
        if let ws = workspaceName, !ws.isEmpty, let wsDesc = spec.newChat.workspaceDescContains {
            if let wsBtn = findFirst(window, maxDepth: spec.newChat.maxDepth, maxNodes: spec.newChat.maxNodes, match: { el in
                axRole(el) == "AXButton" &&
                axDesc(el).localizedCaseInsensitiveContains(wsDesc) &&
                axDesc(el).localizedCaseInsensitiveContains(ws)
            }) {
                return wsBtn
            }
        }
        return findFirst(window, maxDepth: spec.newChat.maxDepth, maxNodes: spec.newChat.maxNodes) {
            spec.newChat.buttonSelector.matches($0)
        }
    }

    func inspectTurnSignal(window: AXUIElement) -> TurnSignal {
        guard let chat = findFirst(window, maxDepth: spec.chatRoot.maxDepth, maxNodes: spec.chatRoot.maxNodes,
                                   skip: skipFn(spec.chatRoot.skip), match: { spec.chatRoot.selector.matches($0) }) else {
            return TurnSignal(busy: false, promptReady: false, hasActiveProgress: false, hasBusyTail: false, assistantCount: 0, completionAnchors: 0, tailSignature: "", pendingActions: [])
        }

        let promptEl = findFirst(chat, maxDepth: spec.prompt.maxDepth, maxNodes: min(spec.prompt.maxNodes, 4500),
                                 skip: skipFn(spec.prompt.skip, transcript: spec.prompt.skipTranscript ?? false),
                                 match: { spec.prompt.selector.matches($0) })

        let promptContainer: AXUIElement? = spec.promptContainer.flatMap { pc in
            findFirst(chat, maxDepth: pc.maxDepth, maxNodes: min(pc.maxNodes, 3500),
                      skip: skipFn(pc.skip, transcript: pc.skipTranscript ?? false),
                      match: { pc.selector.matches($0) })
        }

        let stopRoot: AXUIElement? = (spec.stopButton.scope == "promptContainer") ? promptContainer : chat
        let stopBtn = stopRoot.flatMap {
            findFirst($0, maxDepth: spec.stopButton.maxDepth, maxNodes: min(spec.stopButton.maxNodes, 3500),
                      skip: skipFn(spec.stopButton.skip, transcript: spec.stopButton.scope != "promptContainer"),
                      match: { spec.stopButton.selector.matches($0) })
        }

        let activeProgress = spec.activeProgress.flatMap { ap in
            findFirst(chat, maxDepth: ap.maxDepth, maxNodes: ap.maxNodes, match: { ap.selector.matches($0) })
        }

        let hasActiveProgress = (activeProgress != nil)
        var hasBusyTail = false
        var busy = (stopBtn != nil) || hasActiveProgress
        var assistantCount = 0
        var completionAnchors = 0
        var tailSig = ""
        var actions: [PendingAction] = []

        if let transcript = findFirst(chat, maxDepth: spec.transcript.maxDepth, maxNodes: min(spec.transcript.maxNodes, 2500),
                                      match: { spec.transcript.selector.matches($0) }) {
            let asstNodes = findAll(transcript, maxDepth: 18, maxNodes: 5000) { spec.turns.assistantSelector.matches($0) }
            assistantCount = asstNodes.count
            if let lastAsst = asstNodes.last {
                let rawTail = extractAssistantText(lastAsst, maxNodes: 6000).text
                tailSig = rawTail.isEmpty ? "" : "\(rawTail.count):\(String(rawTail.suffix(240)))"
                if spec.turns.completionAnchors.mode == "last_row_has" {
                    let hasFooter = findFirst(lastAsst, maxDepth: 12, maxNodes: 600, match: {
                        spec.turns.completionAnchors.selector.matches($0)
                    }) != nil
                    completionAnchors = hasFooter ? assistantCount : 0
                }
            }
            if spec.turns.completionAnchors.mode == "count_in_transcript" {
                completionAnchors = findAll(transcript, maxDepth: 18, maxNodes: 4000) {
                    spec.turns.completionAnchors.selector.matches($0)
                }.count
            }
            hasBusyTail = hasBusyTailMarker(transcript: transcript, maxNodes: 3500, suffixCount: 8)
            if !busy && hasBusyTail {
                busy = true
            }
            actions = collectPendingActions(chat: chat, transcript: transcript, stopBtn: stopBtn, maxNodes: 4500)
        } else {
            actions = collectPendingActions(chat: chat, transcript: nil, stopBtn: stopBtn, maxNodes: 3000)
        }

        let promptReady = (promptEl != nil) && !busy
        return TurnSignal(busy: busy, promptReady: promptReady, hasActiveProgress: hasActiveProgress, hasBusyTail: hasBusyTail,
                          assistantCount: assistantCount, completionAnchors: completionAnchors, tailSignature: tailSig, pendingActions: actions)
    }
}

// MARK: - Adapter Registry & Window Resolution

func loadAdapters() -> [SpecDesktopAdapter] {
    var searchDirs: [URL] = []
    if let explicit = argVal("--adapters-dir"), !explicit.isEmpty {
        searchDirs.append(URL(fileURLWithPath: explicit, isDirectory: true))
    }
    let exeDir = URL(fileURLWithPath: CommandLine.arguments[0]).deletingLastPathComponent()
    searchDirs.append(exeDir.appendingPathComponent("adapters", isDirectory: true))
    searchDirs.append(exeDir.deletingLastPathComponent().appendingPathComponent("Resources/adapters", isDirectory: true))

    let fm = FileManager.default
    guard let dir = searchDirs.first(where: { fm.fileExists(atPath: $0.path) }) else {
        fail("Adapter specs directory not found",
             hint: "Pass --adapters-dir <path-to-scripts/adapters> containing cursor.json and vscode.json.",
             errorClass: "config")
    }
    guard let files = try? fm.contentsOfDirectory(at: dir, includingPropertiesForKeys: nil)
        .filter({ $0.pathExtension == "json" })
        .sorted(by: { $0.lastPathComponent < $1.lastPathComponent }), !files.isEmpty else {
        fail("No adapter *.json specs found in \(dir.path)", errorClass: "config")
    }
    let decoder = JSONDecoder()
    var loaded: [SpecDesktopAdapter] = []
    for f in files {
        do {
            let data = try Data(contentsOf: f)
            let spec = try decoder.decode(AdapterSpec.self, from: data)
            if spec.key.isEmpty || spec.app.bundleIds.isEmpty {
                fail("Invalid adapter spec \(f.lastPathComponent): missing key or bundleIds", errorClass: "config")
            }
            loaded.append(SpecDesktopAdapter(spec: spec))
        } catch {
            fail("Failed to load adapter spec \(f.lastPathComponent): \(error)", errorClass: "config")
        }
    }
    return loaded
}

let allAdapters: [SpecDesktopAdapter] = loadAdapters()

func adapterFor(_ key: String) -> SpecDesktopAdapter {
    let k = key.lowercased()
    if let match = allAdapters.first(where: { $0.key.lowercased() == k || $0.spec.aliases.contains(where: { $0.lowercased() == k }) }) {
        return match
    }
    let keys = allAdapters.map { $0.key }.joined(separator: ", ")
    fail("Unsupported desktop app '\(key)'", hint: "Loaded adapter specs: \(keys).", errorClass: "config")
}

func requireAccessibilityPermission() {
    if !AXIsProcessTrusted() {
        fail(
            "macOS Accessibility permission not granted to driver (AXIsProcessTrusted=false)",
            hint: "Run 'python3 scripts/agent_controller.py grant-accessibility' to guide the user through one-time consent, then retry—or use --transport cli.",
            errorClass: "permission"
        )
    }
}

func resolveAppAndWindowRaw(appKey: String, windowFilter: String?) -> (SpecDesktopAdapter, NSRunningApplication, Int, AXUIElement) {
    requireAccessibilityPermission()
    let adapter = adapterFor(appKey)
    guard let app = adapter.findRunningApp() else {
        fail("\(adapter.displayName) is not running", hint: "Launch \(adapter.displayName) or use --transport cli.", errorClass: "target_error")
    }
    let appEl = wakeElectronAX(app)
    guard let wins = axAttr(appEl, kAXWindowsAttribute) as? [AXUIElement], !wins.isEmpty else {
        fail("No visible \(adapter.displayName) window found", hint: "Open a window in \(adapter.displayName) or verify Accessibility permission.", errorClass: "target_error")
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
                fail("No \(adapter.displayName) window matching '--window \(wf)'", hint: "Available windows: \(titles)", errorClass: "target_error")
            }
            candidates = filtered
        }
    }
    return (adapter, app, candidates[0].0, candidates[0].1)
}

func resolveAppAndWindow(appKey: String, windowFilter: String?) -> (DesktopAppAdapter, NSRunningApplication, AXUIElement, WindowSnapshot) {
    requireAccessibilityPermission()
    let adapter = adapterFor(appKey)
    guard let app = adapter.findRunningApp() else {
        fail("\(adapter.displayName) is not running", hint: "Launch \(adapter.displayName) or use --transport cli.", errorClass: "target_error")
    }
    let appEl = wakeElectronAX(app)
    guard let wins = axAttr(appEl, kAXWindowsAttribute) as? [AXUIElement], !wins.isEmpty else {
        fail("No visible \(adapter.displayName) window found", hint: "Open a window in \(adapter.displayName) or verify Accessibility permission.", errorClass: "target_error")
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
                fail("No \(adapter.displayName) window matching '--window \(wf)'", hint: "Available windows: \(titles)", errorClass: "target_error")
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
    fail("Could not inspect any window for \(adapter.displayName)", errorClass: "target_error")
}

// MARK: - Adaptive Wait Loop (Stall-Based Liveness + Optional Disk Watch)

func fileActivityFingerprint(_ path: String?) -> String {
    guard let p = path, !p.isEmpty,
          let attrs = try? FileManager.default.attributesOfItem(atPath: p) else { return "" }
    let size = (attrs[.size] as? NSNumber)?.int64Value ?? 0
    let mtime = (attrs[.modificationDate] as? Date)?.timeIntervalSince1970 ?? 0
    return "\(size):\(Int64(mtime * 1000))"
}

struct WaitOutcome {
    let completed: Bool
    let waitingForAction: Bool
    let stalled: Bool
    let idleSec: Int
    let stickyStop: Bool
    let snapshot: WindowSnapshot

    init(completed: Bool, waitingForAction: Bool, stalled: Bool, idleSec: Int, stickyStop: Bool = false, snapshot: WindowSnapshot) {
        self.completed = completed
        self.waitingForAction = waitingForAction
        self.stalled = stalled
        self.idleSec = idleSec
        self.stickyStop = stickyStop
        self.snapshot = snapshot
    }
}

func waitForTurnCompletion(
    adapter: DesktopAppAdapter,
    app: NSRunningApplication,
    window: AXUIElement,
    windowIndex: Int,
    beforeSignal: TurnSignal,
    requireChange: Bool = true,
    restoreCtx: WindowRestoreContext? = nil,
    restoreFocus: Bool = true,
    waitSec: Int,
    stallTimeoutSec: Int = 120,
    watchFile: String? = nil
) -> WaitOutcome {
    let startTime = Date()
    let deadline = startTime.addingTimeInterval(TimeInterval(waitSec))
    var interval: TimeInterval = 0.20
    var sawBusy = !requireChange
    var stableSince: Date? = nil
    var blockingSince: Date? = nil
    var lastTailSig = beforeSignal.tailSignature
    var lastFlushTime = startTime
    var lastActivityAt = startTime
    let beforeBlockingIds = beforeSignal.blockingKeys
    let stickyStopIdleSec: TimeInterval = 15.0

    func activityKey(_ sig: TurnSignal) -> String {
        return "\(sig.busy)|\(sig.assistantCount)|\(sig.completionAnchors)|\(sig.tailSignature)|\(sig.blockingKeys.count)|\(fileActivityFingerprint(watchFile))"
    }
    var lastActivityKey = activityKey(beforeSignal)

    func noteActivity(_ sig: TurnSignal, now: Date) {
        let key = activityKey(sig)
        if key != lastActivityKey {
            lastActivityKey = key
            lastActivityAt = now
        }
    }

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
        let now = Date()
        noteActivity(sig, now: now)

        // Early exit if a NEW approval/question card appeared
        let newBlocking = sig.blockingKeys.subtracting(beforeBlockingIds)
        if !newBlocking.isEmpty && !sig.busy {
            return WaitOutcome(completed: false, waitingForAction: true, stalled: false, idleSec: 0,
                               snapshot: adapter.inspectWindow(app: app, window: window, index: windowIndex))
        }

        if sig.busy { sawBusy = true }

        // Chromium/Electron suspends AX DOM repaints when 100% occluded or minimized.
        // Periodically perform a brief visibility flush so DOM completion surfaces promptly, then restore window stack.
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
                noteActivity(flushed, now: Date())
                if flushed.busy { sawBusy = true }

                if !flushed.blockingKeys.subtracting(beforeBlockingIds).isEmpty && !flushed.busy {
                    let finalSnap = adapter.inspectWindow(app: app, window: window, index: windowIndex)
                    if restoreFocus {
                        if wasMinNow { AXUIElementSetAttributeValue(window, kAXMinimizedAttribute as CFString, true as CFBoolean) }
                        restoreCtx?.restoreFocusNow()
                    }
                    return WaitOutcome(completed: false, waitingForAction: true, stalled: false, idleSec: 0, snapshot: finalSnap)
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
                        return WaitOutcome(completed: true, waitingForAction: false, stalled: false, idleSec: 0, snapshot: finalSnap)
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
                        return WaitOutcome(completed: true, waitingForAction: false, stalled: false, idleSec: 0,
                                           snapshot: adapter.inspectWindow(app: app, window: window, index: windowIndex))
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

        // Dedicated blocking-card timer (independent of stableSince, because Cursor keeps Stop visible during AskQuestion/approvals)
        let activeBlocking = sig.blockingKeys.subtracting(beforeBlockingIds)
        if !activeBlocking.isEmpty {
            if let bSince = blockingSince {
                if Date().timeIntervalSince(bSince) >= 0.85 {
                    return WaitOutcome(completed: false, waitingForAction: true, stalled: false, idleSec: 0,
                                       snapshot: adapter.inspectWindow(app: app, window: window, index: windowIndex))
                }
            } else {
                blockingSince = Date()
            }
        } else {
            blockingSince = nil
        }

        let idle = Date().timeIntervalSince(lastActivityAt)

        // Sticky-stop guard: if a completed turn leaves a ghost Stop button with zero DOM/watchFile activity,
        // a new completion anchor, a new reply, no active progress/busy-tail marker, and no pending card, finish cleanly.
        if sig.busy && !sig.hasActiveProgress && !sig.hasBusyTail && activeBlocking.isEmpty &&
           sig.completionAnchors > beforeSignal.completionAnchors && hasReplyIn(sig) && idle >= stickyStopIdleSec {
            return WaitOutcome(completed: true, waitingForAction: false, stalled: false, idleSec: Int(idle),
                               stickyStop: true,
                               snapshot: adapter.inspectWindow(app: app, window: window, index: windowIndex))
        }

        if stallTimeoutSec > 0 && idle >= TimeInterval(stallTimeoutSec) {
            let finalSnap = adapter.inspectWindow(app: app, window: window, index: windowIndex)
            return WaitOutcome(completed: false, waitingForAction: !finalSnap.blockingActions.isEmpty,
                               stalled: true, idleSec: Int(idle), snapshot: finalSnap)
        }

        RunLoop.current.run(until: Date().addingTimeInterval(interval))
        interval = min(interval * 1.35, 0.90)
    }

    let finalSnap = adapter.inspectWindow(app: app, window: window, index: windowIndex)
    return WaitOutcome(completed: false, waitingForAction: !finalSnap.blockingActions.isEmpty,
                       stalled: false, idleSec: Int(Date().timeIntervalSince(lastActivityAt)), snapshot: finalSnap)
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
    if s.domTruncated {
        out["domTruncated"] = true
    }
    if let g = geometry {
        out["windowState"] = g.state
        out["minimized"] = g.minimized
        out["maximized"] = g.maximized
        out["occlusionRatio"] = (g.occlusionRatio * 100.0).rounded() / 100.0
    }
    return out
}

func normalizeChatTitle(_ raw: String) -> String {
    var s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    if s.lowercased().hasPrefix("chat:") {
        s = String(s.dropFirst(5)).trimmingCharacters(in: .whitespacesAndNewlines)
    }
    return s.lowercased()
}

func isPlaceholderChatTitle(_ raw: String) -> Bool {
    let norm = normalizeChatTitle(raw)
    return norm.isEmpty || norm == "new agent" || norm == "new chat" || norm == "new session"
}

func chatTitlesMatch(_ actual: String, _ expected: String) -> Bool {
    let a = normalizeChatTitle(actual)
    let e = normalizeChatTitle(expected)
    if e.isEmpty || a.isEmpty { return false }
    if a == e { return true }
    if isPlaceholderChatTitle(a) { return false }
    return a.contains(e) || e.contains(a)
}

struct OpenChatOutcome {
    let ok: Bool
    let alreadyOpen: Bool
    let openedTitle: String
    let snapshot: WindowSnapshot
    let error: String?
    let errorClass: String?
    let hint: String?
    let extra: [String: Any]
}

func openChatInWindow(
    adapter: DesktopAppAdapter,
    app: NSRunningApplication,
    window: AXUIElement,
    snap: WindowSnapshot,
    query: String,
    restoreFocus: Bool
) -> OpenChatOutcome {
    let items = adapter.listChats(window: window)
    let cleanQuery = query.lowercased().hasPrefix("chat:")
        ? String(query.dropFirst(5)).trimmingCharacters(in: .whitespacesAndNewlines)
        : query.trimmingCharacters(in: .whitespacesAndNewlines)
    let exact = items.filter { $0.title.caseInsensitiveCompare(cleanQuery) == .orderedSame }
    let matches = exact.isEmpty ? items.filter { $0.title.localizedCaseInsensitiveContains(cleanQuery) } : exact
    if matches.isEmpty {
        return OpenChatOutcome(
            ok: false, alreadyOpen: false, openedTitle: "", snapshot: snap,
            error: "No chat matching '\(cleanQuery)' in \(snap.appName) window '\(snap.windowTitle)'",
            errorClass: items.isEmpty ? "ui_drift" : "target_error",
            hint: "Only sidebar rows currently rendered are visible; expand the section or scroll the list, then retry. Run 'chats' to list them.",
            extra: ["available": Array(items.prefix(30).map { $0.title })]
        )
    }
    if matches.count > 1 {
        return OpenChatOutcome(
            ok: false, alreadyOpen: false, openedTitle: "", snapshot: snap,
            error: "\(matches.count) chats match '\(cleanQuery)'",
            errorClass: "ambiguous",
            hint: "Pass a longer or exact --title.",
            extra: ["candidates": matches.map { $0.title }]
        )
    }
    let target = matches[0]
    let alreadyActive = snap.chatTitle.isEmpty
        ? target.selected
        : chatTitlesMatch(snap.chatTitle, target.title)
    if alreadyActive {
        return OpenChatOutcome(
            ok: true, alreadyOpen: true, openedTitle: target.title, snapshot: snap,
            error: nil, errorClass: nil, hint: nil, extra: [:]
        )
    }
    let restoreCtx = WindowRestoreContext.capture(targetApp: app, targetWindow: window)
    var opened = false
    if target.pressable {
        opened = AXUIElementPerformAction(target.element, kAXPressAction as CFString) == .success
    } else {
        if !CGPreflightPostEventAccess() {
            return OpenChatOutcome(
                ok: false, alreadyOpen: false, openedTitle: "", snapshot: snap,
                error: "macOS keyboard-event permission not granted to driver (CGPreflightPostEventAccess=false); this chat list needs a real mouse click",
                errorClass: "permission",
                hint: "Run 'python3 scripts/agent_controller.py grant-accessibility' to guide the user through consent, or use --transport cli.",
                extra: [:]
            )
        }
        guard activateWindowAndVerifyFrontmost(app: app, window: window) else {
            return OpenChatOutcome(
                ok: false, alreadyOpen: false, openedTitle: "", snapshot: snap,
                error: "Refused to click: could not confirm \(snap.appName) window '\(snap.windowTitle)' became frontmost.",
                errorClass: "target_error", hint: nil, extra: [:]
            )
        }
        AXUIElementPerformAction(target.element, "AXScrollToVisible" as CFString)
        Thread.sleep(forTimeInterval: 0.25)
        let titleClickTarget = findFirst(target.element, maxDepth: 6, maxNodes: 20, match: {
            guard axRole($0) == "AXStaticText" else { return false }
            let f = axWindowFrame($0)
            return f.width > 4 && f.height > 4 && !axValueStr($0).trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        })
        clickCenter(of: titleClickTarget ?? target.element)
        opened = true
    }
    var after = snap
    var switched = false
    for attempt in 0..<15 {
        Thread.sleep(forTimeInterval: 0.2)
        after = adapter.inspectWindow(app: app, window: window, index: snap.windowIndex)
        if chatTitlesMatch(after.chatTitle, target.title) { switched = true; break }
        if attempt == 4 && !target.pressable {
            // Nested or previously-selected monaco-list rows may focus on single click without activating; Return opens the focused row.
            sendKey(36)
        }
    }
    if restoreFocus && !target.pressable {
        restoreCtx.restoreFocusNow()
        restoreCtx.restoreMinimizedAndHidden()
    }
    if opened && switched {
        return OpenChatOutcome(
            ok: true, alreadyOpen: false, openedTitle: target.title, snapshot: after,
            error: nil, errorClass: nil, hint: nil, extra: [:]
        )
    }
    return OpenChatOutcome(
        ok: false, alreadyOpen: false, openedTitle: target.title, snapshot: after,
        error: "Activated '\(target.title)' but the window did not switch to that chat",
        errorClass: "target_error", hint: nil, extra: [:]
    )
}

func pressSendButtonIfEnabled(_ sbtn: AXUIElement?) -> Bool {
    guard let btn = sbtn else { return false }
    if !axEnabled(btn) || axHasClass(btn, "disabled") { return false }
    return AXUIElementPerformAction(btn, kAXPressAction as CFString) == .success
}

switch subcommand {
case "discover":
    let filterApp = argVal("--app")?.lowercased()
    // --prompt-permissions: show the native consent dialogs (also registers this app in the Settings lists).
    let axTrusted = hasFlag("--prompt-permissions")
        ? AXIsProcessTrustedWithOptions([kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary)
        : AXIsProcessTrusted()
    if hasFlag("--prompt-permissions") && !CGPreflightPostEventAccess() { _ = CGRequestPostEventAccess() }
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
    let postTrusted = CGPreflightPostEventAccess()
    var discOut: [String: Any] = ["ok": true, "accessibilityTrusted": axTrusted, "postEventTrusted": postTrusted, "apps": appsOut]
    if !axTrusted {
        discOut["hint"] = "macOS Accessibility permission not granted to driver (AXIsProcessTrusted=false). Run 'python3 scripts/agent_controller.py grant-accessibility' to guide the user through consent, or use --transport cli."
    } else if !postTrusted {
        discOut["hint"] = "macOS keyboard-event permission not granted to driver (CGPreflightPostEventAccess=false); the paste fallback needs it. Run 'python3 scripts/agent_controller.py grant-accessibility' to guide the user through consent, or use --transport cli."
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
        fail("Chat panel not visible in \(snap.appName) window '\(snap.windowTitle)'",
             hint: "Open the Chat/Agent view in \(snap.appName) first, or run 'inspect --target \(snap.appKey)' to check for UI drift (scripts/adapters/\(snap.appKey).json).",
             errorClass: "ui_drift")
    }
    let geom = inspectWindowGeometry(app: app, window: win)
    var out = snapshotSummaryDict(snap, geometry: geom, maxTurns: maxTurns)
    out["ok"] = true
    emitJson(out)

case "chats":
    guard let appKey = argVal("--app") else { fail("chats requires --app cursor|vscode") }
    let (adapter, _, win, snap) = resolveAppAndWindow(appKey: appKey, windowFilter: argVal("--window"))
    let items = adapter.listChats(window: win)
    emitJson([
        "ok": true, "app": snap.appKey, "window": snap.windowTitle, "currentChat": snap.chatTitle,
        "chats": items.map { ["title": $0.title, "selected": $0.selected] as [String: Any] }
    ])
    finish(0)

case "open-chat":
    guard let appKey = argVal("--app") else { fail("open-chat requires --app cursor|vscode") }
    guard let query = argVal("--title"), !query.isEmpty else { fail("open-chat requires --title <substring>") }
    let restoreFocus = !hasFlag("--no-restore-focus")
    let (adapter, app, win, snap) = resolveAppAndWindow(appKey: appKey, windowFilter: argVal("--window"))
    let res = openChatInWindow(adapter: adapter, app: app, window: win, snap: snap, query: query, restoreFocus: restoreFocus)
    if !res.ok {
        fail(res.error ?? "Failed to open chat '\(query)'", hint: res.hint, errorClass: res.errorClass, extra: res.extra)
    }
    var out = snapshotSummaryDict(res.snapshot, geometry: inspectWindowGeometry(app: app, window: win), maxTurns: 2)
    out["ok"] = true
    out["action"] = "open-chat"
    out["opened"] = res.openedTitle
    if res.alreadyOpen { out["alreadyOpen"] = true }
    emitJson(out)
    finish(0)

case "new-chat":
    guard let appKey = argVal("--app") else { fail("new-chat requires --app cursor|vscode") }
    let wsName = argVal("--workspace-name")
    let restoreFocus = !hasFlag("--no-restore-focus")
    let (adapter, app, win, snap) = resolveAppAndWindow(appKey: appKey, windowFilter: argVal("--window"))
    let restoreCtx = WindowRestoreContext.capture(targetApp: app, targetWindow: win)
    guard let btn = adapter.findNewChatButton(window: win, workspaceName: wsName) else {
        fail("Could not locate New Chat / New Session button in \(snap.appName) window '\(snap.windowTitle)'",
             hint: "Run 'inspect --target \(snap.appKey) --query New' to inspect current UI buttons (scripts/adapters/\(snap.appKey).json).",
             errorClass: "ui_drift")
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
    finish(pressed ? 0 : 1)

case "cancel":
    guard let appKey = argVal("--app") else { fail("cancel requires --app cursor|vscode") }
    let (_, _, _, snap) = resolveAppAndWindow(appKey: appKey, windowFilter: argVal("--window"))
    guard let sb = snap.stopButton else {
        emitJson(["ok": true, "cancelled": false, "reason": "not_busy", "app": snap.appKey, "window": snap.windowTitle])
        finish(0)
    }
    let res = AXUIElementPerformAction(sb, kAXPressAction as CFString)
    emitJson(["ok": res == .success, "cancelled": res == .success, "app": snap.appKey, "window": snap.windowTitle])
    finish(res == .success ? 0 : 1)

case "click":
    guard let appKey = argVal("--app") else { fail("click requires --app cursor|vscode") }
    let actionId = argVal("--action-id")
    let labelQuery = argVal("--label")
    if actionId == nil && labelQuery == nil {
        fail("click requires --action-id <id> or --label <substring>")
    }
    let waitSec = Int(argVal("--wait") ?? "0") ?? 0
    let stallSec = Int(argVal("--stall-timeout") ?? "120") ?? 120
    let watchFile = argVal("--watch-file")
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
        finish(0)
    }

    let outcome = waitForTurnCompletion(
        adapter: adapter, app: app, window: win, windowIndex: snap.windowIndex,
        beforeSignal: beforeSignal, requireChange: true, restoreCtx: restoreCtx, restoreFocus: restoreFocus,
        waitSec: waitSec, stallTimeoutSec: stallSec, watchFile: watchFile
    )
    if neededActivate && restoreFocus {
        restoreCtx.restoreMinimizedAndHidden()
    }
    let geom = inspectWindowGeometry(app: app, window: win)
    var out = snapshotSummaryDict(outcome.snapshot, geometry: geom, maxTurns: 4)
    out["clicked"] = act.label
    out["completed"] = outcome.completed
    out["waitingForAction"] = outcome.waitingForAction
    if outcome.stickyStop { out["stickyStop"] = true }
    out["ok"] = outcome.completed || outcome.waitingForAction
    if !outcome.completed && !outcome.waitingForAction {
        out["stalled"] = outcome.stalled
        out["idleSec"] = outcome.idleSec
        out["error"] = outcome.stalled ? "stalled" : "wait_timeout"
        out["errorClass"] = outcome.stalled ? "stalled" : "timeout"
    }
    emitJson(out)
    if outcome.waitingForAction { finish(4) }
    finish(outcome.completed ? 0 : 2)

case "send":
    guard let appKey = argVal("--app") else { fail("send requires --app cursor|vscode") }
    guard let filePath = argVal("--file") else { fail("send requires --file <path>") }
    guard let payload = try? String(contentsOfFile: filePath, encoding: .utf8), !payload.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
        fail("Could not read non-empty UTF-8 payload from \(filePath)")
    }
    let verifyNeedle = argVal("--verify") ?? String(payload.prefix(28))
    let expectedChat = argVal("--expected-chat")
    let waitSec = Int(argVal("--wait") ?? "0") ?? 0
    let stallSec = Int(argVal("--stall-timeout") ?? "120") ?? 120
    let watchFile = argVal("--watch-file")
    let restoreFocus = !hasFlag("--no-restore-focus")
    let allowFocusFallback = !hasFlag("--no-focus-fallback")

    let (adapter, app, win, initialSnap) = resolveAppAndWindow(appKey: appKey, windowFilter: argVal("--window"))
    let restoreCtx = WindowRestoreContext.capture(targetApp: app, targetWindow: win)
    let geomBefore = inspectWindowGeometry(app: app, window: win)

    var snap = initialSnap
    var chatRebound = false
    if let exp = expectedChat, !isPlaceholderChatTitle(exp), !chatTitlesMatch(snap.chatTitle, exp) {
        let rebindRes = openChatInWindow(adapter: adapter, app: app, window: win, snap: snap, query: exp, restoreFocus: false)
        if !rebindRes.ok {
            if restoreFocus {
                restoreCtx.restoreFocusNow()
                restoreCtx.restoreMinimizedAndHidden()
            }
            var driftExtra = rebindRes.extra
            driftExtra["expectedChat"] = exp
            driftExtra["actualChat"] = snap.chatTitle
            fail(
                "Session drifted: expected chat '\(exp)', but window '\(snap.windowTitle)' is showing '\(snap.chatTitle)' and auto-rebind failed (\(rebindRes.error ?? "not found")).",
                hint: "Run 'rebind --session <handle>' or switch back to '\(exp)' in the sidebar before sending.",
                errorClass: "session_drifted",
                extra: driftExtra
            )
        }
        snap = rebindRes.snapshot
        chatRebound = !rebindRes.alreadyOpen
        if chatRebound && restoreFocus {
            // If ax_background succeeds below without focus fallback, restore focus cleanly afterwards
            // (focus_paste_restore will also restore focus at the end)
            restoreCtx.restoreFocusNow()
        }
    }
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
        fail("Prompt input not found in \(snap.appName) window '\(snap.windowTitle)'",
             hint: "Open the Chat panel and make sure the input box is visible, or run 'inspect --target \(snap.appKey) --query Prompt' to check for UI drift (scripts/adapters/\(snap.appKey).json).",
             errorClass: "ui_drift")
    }
    if snap.busy {
        if unminimizedForRecovery && restoreFocus {
            restoreCtx.restoreFocusNow()
            restoreCtx.restoreMinimizedAndHidden()
        }
        fail("\(snap.appName) is currently busy generating a response", hint: "Wait for completion or run 'cancel' first.", errorClass: "busy", extra: ["busy": true, "window": snap.windowTitle])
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
        if !CGPreflightPostEventAccess() {
            fail(
                "macOS keyboard-event permission not granted to driver (CGPreflightPostEventAccess=false); synthetic Cmd+V would be dropped",
                hint: "Run 'python3 scripts/agent_controller.py grant-accessibility' to guide the user through consent, or use --transport cli.",
                errorClass: "permission"
            )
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
        var outNow: [String: Any] = [
            "ok": submitted,
            "app": snap.appKey,
            "window": snap.windowTitle,
            "chatTitle": snap.chatTitle,
            "sendMethod": sendMethod,
            "windowStateBefore": geomBefore.state,
            "windowStateAfter": geomAfter.state,
            "sent": submitted,
            "waited": false,
            "baseline": baselineDict(beforeSignal)
        ]
        if chatRebound { outNow["chatRebound"] = true }
        emitJson(outNow)
        finish(submitted ? 0 : 1)
    }

    let outcome = waitForTurnCompletion(
        adapter: adapter, app: app, window: win, windowIndex: snap.windowIndex,
        beforeSignal: beforeSignal, requireChange: true, restoreCtx: restoreCtx, restoreFocus: restoreFocus,
        waitSec: waitSec, stallTimeoutSec: stallSec, watchFile: watchFile
    )
    if restoreCtx.wasMinimized && restoreFocus && !axBool(win, kAXMinimizedAttribute) {
        restoreCtx.restoreMinimizedAndHidden()
        restoreCtx.restoreFocusNow()
    }
    let geomAfter = inspectWindowGeometry(app: app, window: win)
    var out = snapshotSummaryDict(outcome.snapshot, geometry: geomAfter, maxTurns: 2)
    out["sendMethod"] = sendMethod
    out["windowStateBefore"] = geomBefore.state
    out["windowStateAfter"] = geomAfter.state
    out["sent"] = true
    if chatRebound { out["chatRebound"] = true }
    if outcome.stickyStop { out["stickyStop"] = true }
    out["baseline"] = baselineDict(beforeSignal)
    out["completed"] = outcome.completed
    out["waitingForAction"] = outcome.waitingForAction
    if outcome.waitingForAction {
        out["ok"] = true
        emitJson(out)
        finish(4)
    }
    if outcome.completed {
        out["ok"] = true
        emitJson(out)
        finish(0)
    }
    out["ok"] = false
    out["stalled"] = outcome.stalled
    out["idleSec"] = outcome.idleSec
    out["error"] = outcome.stalled ? "stalled" : "wait_timeout"
    out["errorClass"] = outcome.stalled ? "stalled" : "timeout"
    emitJson(out)
    finish(2)

case "wait":
    guard let appKey = argVal("--app") else { fail("wait requires --app <key>", errorClass: "config") }
    let waitSec = Int(argVal("--wait") ?? "1800") ?? 1800
    let stallSec = Int(argVal("--stall-timeout") ?? "120") ?? 120
    let watchFile = argVal("--watch-file")
    let restoreFocus = !hasFlag("--no-restore-focus")
    let (adapter, app, win, snap) = resolveAppAndWindow(appKey: appKey, windowFilter: argVal("--window"))
    let restoreCtx = WindowRestoreContext.capture(targetApp: app, targetWindow: win)
    let sig0 = adapter.inspectTurnSignal(window: win)
    // With a pre-send baseline, an idle DOM may just mean the response has not started yet
    let baseline: TurnSignal? = argVal("--baseline-count").flatMap { Int($0) }.map { count in
        TurnSignal(busy: false, promptReady: true, hasActiveProgress: false, hasBusyTail: false, assistantCount: count,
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
        finish(0)
    }
    if !sig0.blockingKeys.isEmpty && !sig0.busy {
        let geom = inspectWindowGeometry(app: app, window: win)
        var out = snapshotSummaryDict(snap, geometry: geom, maxTurns: 2)
        out["ok"] = true
        out["completed"] = false
        out["waitingForAction"] = true
        emitJson(out)
        finish(4)
    }
    let outcome = waitForTurnCompletion(
        adapter: adapter, app: app, window: win, windowIndex: snap.windowIndex,
        beforeSignal: baseline ?? sig0, requireChange: baseline != nil, restoreCtx: restoreCtx, restoreFocus: restoreFocus,
        waitSec: waitSec, stallTimeoutSec: stallSec, watchFile: watchFile
    )
    if restoreCtx.wasMinimized && restoreFocus && !axBool(win, kAXMinimizedAttribute) {
        restoreCtx.restoreMinimizedAndHidden()
        restoreCtx.restoreFocusNow()
    }
    let geomAfter = inspectWindowGeometry(app: app, window: win)
    var out = snapshotSummaryDict(outcome.snapshot, geometry: geomAfter, maxTurns: 2)
    out["completed"] = outcome.completed
    out["waitingForAction"] = outcome.waitingForAction
    if outcome.stickyStop { out["stickyStop"] = true }
    if outcome.waitingForAction {
        out["ok"] = true
        emitJson(out)
        finish(4)
    }
    if outcome.completed {
        out["ok"] = true
        emitJson(out)
        finish(0)
    }
    out["ok"] = false
    out["stalled"] = outcome.stalled
    out["idleSec"] = outcome.idleSec
    out["error"] = outcome.stalled ? "stalled" : "wait_timeout"
    out["errorClass"] = outcome.stalled ? "stalled" : "timeout"
    emitJson(out)
    finish(2)

case "inspect":
    guard let appKey = argVal("--app") else { fail("inspect requires --app <key>", errorClass: "config") }
    let query = (argVal("--query") ?? "").lowercased()
    let maxDepth = min(max(Int(argVal("--max-depth") ?? "56") ?? 56, 1), 96)
    let maxNodes = min(max(Int(argVal("--max-nodes") ?? "400") ?? 400, 1), 2000)
    let (adapter, _, winIdx, win) = resolveAppAndWindowRaw(appKey: appKey, windowFilter: argVal("--window"))

    var results: [[String: Any]] = []
    var visited = 0
    let visitBudget = query.isEmpty ? maxNodes : 12000
    var stack: [(AXUIElement, String, Int)] = [(win, "0", 0)]
    while !stack.isEmpty && visited < visitBudget && results.count < maxNodes {
        let (el, path, depth) = stack.removeLast()
        visited += 1
        let role = axRole(el)
        let desc = axDesc(el)
        let title = axTitle(el)
        let val = axValueStr(el)
        let classes = axClasses(el)
        let matchesQuery: Bool
        if query.isEmpty {
            matchesQuery = true
        } else {
            matchesQuery = role.lowercased().contains(query) ||
                           desc.lowercased().contains(query) ||
                           title.lowercased().contains(query) ||
                           val.lowercased().contains(query) ||
                           classes.contains(where: { $0.lowercased().contains(query) })
        }
        if matchesQuery {
            var item: [String: Any] = ["path": path, "role": role]
            if !desc.isEmpty { item["desc"] = String(desc.prefix(160)) }
            if !title.isEmpty { item["title"] = String(title.prefix(160)) }
            if !val.isEmpty { item["value"] = String(val.prefix(160)) }
            if !classes.isEmpty { item["classes"] = Array(classes.prefix(8)) }
            let acts = axActionNames(el).filter { $0 == "AXPress" || $0 == "AXConfirm" || $0 == "AXShowMenu" || $0 == "AXScrollToVisible" }
            if !acts.isEmpty { item["actions"] = acts }
            if !axEnabled(el) { item["enabled"] = false }
            let f = axWindowFrame(el)
            if f.width > 0 && f.height > 0 {
                item["frame"] = [Int(f.origin.x), Int(f.origin.y), Int(f.width), Int(f.height)]
            }
            results.append(item)
        }
        if depth < maxDepth {
            let kids = axChildren(el)
            for (idx, kid) in kids.enumerated().reversed() {
                stack.append((kid, "\(path).\(idx)", depth + 1))
            }
        }
    }
    emitJson([
        "ok": true,
        "app": adapter.key,
        "windowIndex": winIdx,
        "window": axTitle(win),
        "visited": visited,
        "truncated": !stack.isEmpty || results.count >= maxNodes,
        "nodes": results
    ])
    finish(0)

case "act":
    guard let appKey = argVal("--app") else { fail("act requires --app <key>", errorClass: "config") }
    guard let pathStr = argVal("--path"), !pathStr.isEmpty else { fail("act requires --path <0.2.1>", errorClass: "config") }
    guard let op = argVal("--op"), ["press", "click", "focus-paste"].contains(op) else {
        fail("act requires --op press|click|focus-paste", errorClass: "config")
    }
    let parts = pathStr.split(separator: ".", omittingEmptySubsequences: false)
    guard !parts.isEmpty, parts.count <= 96, parts[0] == "0" else {
        fail("Invalid --path '\(pathStr)' (must start with '0' and contain dot-separated non-negative integers)", errorClass: "config")
    }
    var indices: [Int] = []
    for p in parts.dropFirst() {
        guard let i = Int(p), i >= 0 else {
            fail("Invalid --path segment '\(p)' in '\(pathStr)'", errorClass: "config")
        }
        indices.append(i)
    }
    let restoreFocus = !hasFlag("--no-restore-focus")
    let (adapter, app, winIdx, win) = resolveAppAndWindowRaw(appKey: appKey, windowFilter: argVal("--window"))
    var cur = win
    for (step, idx) in indices.enumerated() {
        let kids = axChildren(cur)
        guard idx < kids.count else {
            fail("Path '\(pathStr)' out of bounds at step \(step + 1) (index \(idx) >= \(kids.count) children)",
                 hint: "Re-run 'inspect --target \(adapter.key)' to refresh element paths.",
                 errorClass: "ui_drift")
        }
        cur = kids[idx]
    }
    let restoreCtx = WindowRestoreContext.capture(targetApp: app, targetWindow: win)
    switch op {
    case "press":
        let ok = AXUIElementPerformAction(cur, kAXPressAction as CFString) == .success
        emitJson(["ok": ok, "app": adapter.key, "windowIndex": winIdx, "path": pathStr, "op": op, "role": axRole(cur), "desc": axDesc(cur)])
        finish(ok ? 0 : 1)
    case "click":
        if !CGPreflightPostEventAccess() {
            fail("macOS keyboard-event permission not granted to driver (CGPreflightPostEventAccess=false)",
                 hint: "Run 'python3 scripts/agent_controller.py grant-accessibility'.",
                 errorClass: "permission")
        }
        guard activateWindowAndVerifyFrontmost(app: app, window: win) else {
            fail("Refused to click: target window did not become frontmost.", errorClass: "target_error")
        }
        AXUIElementPerformAction(cur, "AXScrollToVisible" as CFString)
        Thread.sleep(forTimeInterval: 0.2)
        clickCenter(of: cur)
        if restoreFocus {
            Thread.sleep(forTimeInterval: 0.15)
            restoreCtx.restoreFocusNow()
            restoreCtx.restoreMinimizedAndHidden()
        }
        emitJson(["ok": true, "app": adapter.key, "windowIndex": winIdx, "path": pathStr, "op": op, "role": axRole(cur), "desc": axDesc(cur)])
        finish(0)
    case "focus-paste":
        if !CGPreflightPostEventAccess() {
            fail("macOS keyboard-event permission not granted to driver (CGPreflightPostEventAccess=false)",
                 hint: "Run 'python3 scripts/agent_controller.py grant-accessibility'.",
                 errorClass: "permission")
        }
        let payload: String
        if let fp = argVal("--file") {
            guard let s = try? String(contentsOfFile: fp, encoding: .utf8), !s.isEmpty else {
                fail("Could not read non-empty UTF-8 payload from \(fp)", errorClass: "config")
            }
            payload = s
        } else if let t = argVal("--text"), !t.isEmpty {
            payload = t
        } else {
            fail("act --op focus-paste requires --file <path> or --text <str>", errorClass: "config")
        }
        let clipSnap = ClipboardSnapshot.capture()
        defer { clipSnap.restore() }
        guard activateWindowAndVerifyFrontmost(app: app, window: win) else {
            fail("Refused to paste: target window did not become frontmost.", errorClass: "target_error")
        }
        _ = AXUIElementSetAttributeValue(cur, kAXFocusedAttribute as CFString, true as CFBoolean)
        Thread.sleep(forTimeInterval: 0.15)
        if !axBool(cur, kAXFocusedAttribute) {
            clickCenter(of: cur)
            Thread.sleep(forTimeInterval: 0.15)
        }
        guard axBool(cur, kAXFocusedAttribute) else {
            if restoreFocus { restoreCtx.restoreFocusNow(); restoreCtx.restoreMinimizedAndHidden() }
            fail("Refused to paste: target element at '\(pathStr)' did not report AXFocused=true (3-point focus guard).", errorClass: "ui_drift")
        }
        let pb = NSPasteboard.general
        pb.clearContents()
        pb.setString(payload, forType: .string)
        Thread.sleep(forTimeInterval: 0.08)
        if hasFlag("--replace") {
            sendKey(0x00, flags: .maskCommand) // Cmd+A
            Thread.sleep(forTimeInterval: 0.06)
        }
        sendKey(0x09, flags: .maskCommand) // Cmd+V
        Thread.sleep(forTimeInterval: 0.2)
        if restoreFocus {
            restoreCtx.restoreFocusNow()
            restoreCtx.restoreMinimizedAndHidden()
        }
        emitJson(["ok": true, "app": adapter.key, "windowIndex": winIdx, "path": pathStr, "op": op, "pastedChars": payload.count])
        finish(0)
    default:
        fail("Unsupported --op '\(op)'", errorClass: "config")
    }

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
        finish(ok ? 0 : 1)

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
        finish(axBool(win, kAXMinimizedAttribute) ? 0 : 1)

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
        finish(!axBool(win, kAXMinimizedAttribute) ? 0 : 1)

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

finish(0)
