import Cocoa
import ApplicationServices
import Foundation

// Deterministic macOS Accessibility (AXUIElement) driver for Cursor / Grok Build.
// Multi-window aware, non-interactive, clipboard-safe, JSON stdout / stderr diagnostics.

let args = Array(CommandLine.arguments.dropFirst())
let cmd = args.first ?? "status"

func argValue(_ flag: String) -> String? {
    guard let idx = args.firstIndex(of: flag), idx + 1 < args.count else { return nil }
    return args[idx + 1]
}

func hasFlag(_ flag: String) -> Bool {
    return args.contains(flag)
}

func printJson(_ obj: [String: Any]) {
    if let data = try? JSONSerialization.data(withJSONObject: obj, options: [.prettyPrinted, .sortedKeys]),
       let s = String(data: data, encoding: .utf8) {
        print(s)
    }
}

func fail(_ msg: String, hint: String? = nil, code: Int32 = 1) -> Never {
    fputs("ERROR: \(msg)\n", stderr)
    var obj: [String: Any] = ["ok": false, "error": msg]
    if let h = hint { obj["hint"] = h }
    printJson(obj)
    exit(code)
}

func printHelp() {
    print("""
cursor-ax-driver — Deterministic macOS Accessibility CLI for Cursor / Grok Build

Usage:
  cursor-ax-driver list-windows
  cursor-ax-driver status [--window <substring>]
  cursor-ax-driver read [--window <substring>] [--tail <N>] [--format text|json]
  cursor-ax-driver send --file <path> [--window <substring>] [--verify <str>] [--wait <sec>]
  cursor-ax-driver --help

Exit codes:
  0  Success
  1  Configuration, permission, or target-window error
  2  Wait timeout reached before new completion marker
""")
}

if cmd == "--help" || cmd == "-h" || cmd == "help" || hasFlag("--help") || hasFlag("-h") {
    printHelp()
    exit(0)
}

func findCursorApp() -> NSRunningApplication? {
    return NSWorkspace.shared.runningApplications.first(where: {
        $0.bundleURL?.path.contains("Grok Build") == true ||
        $0.bundleURL?.path.contains("Cursor.app") == true ||
        $0.localizedName == "Cursor" ||
        $0.localizedName == "Grok Build"
    })
}

func getAttr(_ el: AXUIElement, _ attr: String) -> AnyObject? {
    var val: AnyObject?
    if AXUIElementCopyAttributeValue(el, attr as CFString, &val) == .success { return val }
    return nil
}

func getChildren(_ el: AXUIElement) -> [AXUIElement] {
    return (getAttr(el, kAXChildrenAttribute) as? [AXUIElement]) ?? []
}

func findDesc(_ el: AXUIElement, _ desc: String, _ depth: Int = 0) -> AXUIElement? {
    if depth > 25 { return nil }
    if let d = getAttr(el, kAXDescriptionAttribute) as? String, d == desc { return el }
    for k in getChildren(el) { if let f = findDesc(k, desc, depth + 1) { return f } }
    return nil
}

func findPrompt(_ el: AXUIElement, _ depth: Int = 0) -> AXUIElement? {
    if depth > 35 { return nil }
    if let r = getAttr(el, kAXRoleAttribute) as? String, r == "AXTextArea",
       let d = getAttr(el, kAXDescriptionAttribute) as? String, d == "Prompt" { return el }
    for k in getChildren(el) { if let f = findPrompt(k, depth + 1) { return f } }
    return nil
}

func windowTitle(_ win: AXUIElement) -> String {
    return (getAttr(win, kAXTitleAttribute) as? String) ?? "(untitled)"
}

func readChatLines(_ chat: AXUIElement) -> [String] {
    var out: [String] = []
    var count = 0
    func walk(_ el: AXUIElement, _ depth: Int) {
        if count > 10000 || depth > 55 { return }
        count += 1
        let role = (getAttr(el, kAXRoleAttribute) as? String) ?? ""
        let name = (getAttr(el, kAXTitleAttribute) as? String) ?? ""
        let val = getAttr(el, kAXValueAttribute)
        if ["AXStaticText", "AXHeading", "AXButton", "AXLink", "AXTextArea", "AXRadioButton", "AXCheckBox"].contains(role) {
            let s = ((val as? String) ?? name).trimmingCharacters(in: .whitespacesAndNewlines)
            if !s.isEmpty { out.append("\(role): \(s)") }
        }
        for k in getChildren(el) { walk(k, depth + 1) }
    }
    walk(chat, 0)
    return out
}

func countWorkedFor(_ lines: [String]) -> Int {
    return lines.filter { $0.contains("Worked for ") && $0.contains("Message sent ") }.count
}

func isBusy(_ lines: [String]) -> Bool {
    let tail = lines.suffix(12)
    let busyMarkers = [
        "AXStaticText: Thinking",
        "AXStaticText: Planning next moves",
        "AXStaticText: Exploring",
        "AXStaticText: Editing",
        "AXStaticText: Working",
        "AXStaticText: Generating"
    ]
    return tail.contains { line in busyMarkers.contains { line.hasPrefix($0) } }
}

func sendKeyCode(_ keyCode: CGKeyCode, flags: CGEventFlags = []) {
    let src = CGEventSource(stateID: .hidSystemState)
    let down = CGEvent(keyboardEventSource: src, virtualKey: keyCode, keyDown: true)
    down?.flags = flags
    let up = CGEvent(keyboardEventSource: src, virtualKey: keyCode, keyDown: false)
    up?.flags = flags
    down?.post(tap: .cghidEventTap)
    up?.post(tap: .cghidEventTap)
}

func selectTargetWindow(_ wins: [AXUIElement], filter: String?) -> (AXUIElement, AXUIElement, String) {
    let candidates: [AXUIElement]
    if let f = filter, !f.isEmpty {
        candidates = wins.filter { windowTitle($0).localizedCaseInsensitiveContains(f) }
        if candidates.isEmpty {
            let titles = wins.map { windowTitle($0) }.joined(separator: ", ")
            fail("No Cursor window matching '--window \(f)'", hint: "Available windows: \(titles)")
        }
    } else {
        candidates = wins
    }
    for win in candidates {
        if let chat = findDesc(win, "Chat") {
            return (win, chat, windowTitle(win))
        }
    }
    let titles = candidates.map { windowTitle($0) }.joined(separator: ", ")
    fail("Could not locate Chat panel in any inspected Cursor window (\(titles))",
         hint: "Open the Agent/Chat panel in Cursor or prefer headless CLI transport (cursor-agent).")
}

guard let app = findCursorApp() else {
    fail("Cursor / Grok Build is not running", hint: "Launch Cursor or use headless cursor-agent transport.")
}
let appEl = AXUIElementCreateApplication(app.processIdentifier)
guard let wins = getAttr(appEl, kAXWindowsAttribute) as? [AXUIElement], !wins.isEmpty else {
    fail("No visible Cursor window found", hint: "Grant macOS Accessibility permission to your terminal/editor.")
}

let windowFilter = argValue("--window")

switch cmd {
case "list-windows":
    let list: [[String: Any]] = wins.enumerated().map { idx, w in
        let hasChat = findDesc(w, "Chat") != nil
        let hasPrompt = hasChat && (findPrompt(w) != nil)
        return [
            "index": idx,
            "title": windowTitle(w),
            "hasChatPanel": hasChat,
            "hasPrompt": hasPrompt
        ]
    }
    printJson(["ok": true, "pid": app.processIdentifier, "windows": list])

case "status":
    let (_, chat, title) = selectTargetWindow(wins, filter: windowFilter)
    let lines = readChatLines(chat)
    let heading = lines.first(where: { $0.hasPrefix("AXHeading: Chat:") }) ?? "unknown"
    printJson([
        "ok": true,
        "pid": app.processIdentifier,
        "window": title,
        "chat": heading,
        "lineCount": lines.count,
        "workedForCount": countWorkedFor(lines),
        "busy": isBusy(lines)
    ])

case "read":
    let (_, chat, title) = selectTargetWindow(wins, filter: windowFilter)
    let tailN = Int(argValue("--tail") ?? "120") ?? 120
    let format = (argValue("--format") ?? "text").lowercased()
    let lines = Array(readChatLines(chat).suffix(tailN))
    if format == "json" {
        printJson(["ok": true, "window": title, "lines": lines])
    } else {
        print(lines.joined(separator: "\n"))
    }

case "send":
    guard let filePath = argValue("--file") else {
        fail("send requires --file <path>", hint: "Write prompt text to a temp file and pass --file /tmp/agent_controller_prompt.txt")
    }
    guard let payload = try? String(contentsOfFile: filePath, encoding: .utf8), !payload.isEmpty else {
        fail("Could not read non-empty payload from \(filePath)")
    }
    let verifyNeedle = argValue("--verify") ?? String(payload.prefix(32))
    let waitSec = Int(argValue("--wait") ?? "0") ?? 0

    let (win, chat, title) = selectTargetWindow(wins, filter: windowFilter)
    let beforeLines = readChatLines(chat)
    let beforeWorked = countWorkedFor(beforeLines)

    guard let ta = findPrompt(win) else {
        fail("Prompt AXTextArea not found in window '\(title)'", hint: "Ensure the Chat input area is visible.")
    }
    app.activate()
    AXUIElementPerformAction(win, kAXRaiseAction as CFString)
    Thread.sleep(forTimeInterval: 0.25)
    AXUIElementSetAttributeValue(ta, kAXFocusedAttribute as CFString, true as CFBoolean)
    Thread.sleep(forTimeInterval: 0.15)

    // Attempt 1: Direct AXValue write (zero clipboard touch)
    let setRes = AXUIElementSetAttributeValue(ta, kAXValueAttribute as CFString, payload as CFString)
    Thread.sleep(forTimeInterval: 0.15)
    var currentVal = (getAttr(ta, kAXValueAttribute) as? String) ?? ""

    // Attempt 2: Clipboard-preserving paste fallback if Electron ignores direct AXValue write
    if setRes != .success || !currentVal.contains(verifyNeedle) {
        let pb = NSPasteboard.general
        let savedClipboard = pb.string(forType: .string)
        pb.clearContents()
        pb.setString(payload, forType: .string)
        sendKeyCode(0, flags: .maskCommand) // Cmd+A
        Thread.sleep(forTimeInterval: 0.1)
        sendKeyCode(9, flags: .maskCommand) // Cmd+V
        Thread.sleep(forTimeInterval: 0.25)
        currentVal = (getAttr(ta, kAXValueAttribute) as? String) ?? ""
        if let saved = savedClipboard {
            pb.clearContents()
            pb.setString(saved, forType: .string)
        }
    }

    guard currentVal.contains(verifyNeedle) else {
        fail("Pre-submit verification failed: Prompt text did not match expected needle '\(verifyNeedle)'. Aborted before pressing Return.")
    }

    sendKeyCode(36) // Return

    if waitSec <= 0 {
        printJson(["ok": true, "window": title, "sent": true, "waited": false])
        exit(0)
    }

    let deadline = Date().addingTimeInterval(TimeInterval(waitSec))
    Thread.sleep(forTimeInterval: 4.0)
    while Date() < deadline {
        let nowLines = readChatLines(chat)
        if countWorkedFor(nowLines) > beforeWorked && !isBusy(nowLines) {
            printJson([
                "ok": true,
                "window": title,
                "sent": true,
                "completed": true,
                "lines": Array(nowLines.suffix(120))
            ])
            exit(0)
        }
        Thread.sleep(forTimeInterval: 4.0)
    }
    let finalLines = readChatLines(chat)
    fputs("WARN: wait timeout (\(waitSec)s) reached before new Worked-for completion marker.\n", stderr)
    printJson([
        "ok": false,
        "window": title,
        "sent": true,
        "completed": false,
        "error": "wait_timeout",
        "lines": Array(finalLines.suffix(120))
    ])
    exit(2)

default:
    fail("Unknown command '\(cmd)'", hint: "Run 'cursor-ax-driver --help' for valid subcommands.")
}
