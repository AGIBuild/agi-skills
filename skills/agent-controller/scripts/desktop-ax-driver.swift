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
    if let data = try? JSONSerialization.data(withJSONObject: obj, options: [.prettyPrinted, .sortedKeys]),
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
  desktop-ax-driver discover [--app cursor|vscode]
  desktop-ax-driver status   --app cursor|vscode [--window <sub|idx>]
  desktop-ax-driver read     --app cursor|vscode [--window <sub|idx>] [--turns <N>]
  desktop-ax-driver new-chat --app cursor|vscode [--window <sub|idx>] [--workspace-name <name>]
  desktop-ax-driver send     --app cursor|vscode --file <path> [--window <sub|idx>] [--verify <str>] [--wait <sec>] [--no-restore-focus] [--no-focus-fallback]
  desktop-ax-driver click    --app cursor|vscode (--action-id <id> | --label <sub >) [--window <sub|idx>] [--wait <sec>] [--no-restore-focus]
  desktop-ax-driver cancel   --app cursor|vscode [--window <sub|idx>]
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

// MARK: - Adapter Protocol

protocol DesktopAppAdapter {
    var key: String { get }
    var displayName: String { get }
    func findRunningApp() -> NSRunningApplication?
    func inspectWindow(app: NSRunningApplication, window: AXUIElement, index: Int) -> WindowSnapshot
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

        let promptEl = findFirst(chat, maxDepth: 35, maxNodes: 6000) { el in
            axRole(el) == "AXTextArea" && (axDesc(el) == "Prompt" || axHasClass(el, "ui-prompt-input-editor__input") || axHasClass(el, "ProseMirror"))
        }

        let promptContainer = findFirst(chat, maxDepth: 30, maxNodes: 5000) { el in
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
            axHasClass(el, "session-list-inset-row") || axHasClass(el, "session-list-section-row")
        }

        // Locate interactive chat container (works for both Agents window and Editor Chat panel)
        let chatSession = findFirst(window, maxDepth: 48, maxNodes: 6000, skip: skipSidebar) { el in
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

        let promptEl = findFirst(sessionEl, maxDepth: 25, maxNodes: 4000) { el in
            axRole(el) == "AXTextArea" && (axHasClass(el, "native-edit-context") || axDesc(el).hasPrefix("Chat Input"))
        }

        let meta: (mode: String, model: String) = promptEl.map { parsePromptMeta(axDesc($0)) } ?? (mode: "", model: "")

        let stopBtn = findFirst(sessionEl, maxDepth: 25, maxNodes: 4000) { el in
            axRole(el) == "AXButton" && (axHasClass(el, "codicon-stop-circle") || axDesc(el).localizedCaseInsensitiveContains("Cancel ("))
        }

        let sendBtn = findFirst(sessionEl, maxDepth: 25, maxNodes: 4000) { el in
            axRole(el) == "AXButton" && (axHasClass(el, "codicon-send") || axDesc(el).localizedCaseInsensitiveContains("Send ("))
        }

        let activeProgress = findFirst(sessionEl, maxDepth: 25, maxNodes: 4000) { el in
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
                        text = axDesc(row).trimmingCharacters(in: .whitespacesAndNewlines)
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
        return findFirst(window, maxDepth: 35, maxNodes: 4000) { el in
            let d = axDesc(el)
            let t = axTitle(el)
            return (axRole(el) == "AXButton" || axHasClass(el, "session-list-shortcut-row")) &&
                   (d.localizedCaseInsensitiveContains("New Session") || d.localizedCaseInsensitiveContains("New Chat") || t.localizedCaseInsensitiveContains("New Chat"))
        }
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

func resolveAppAndWindow(appKey: String, windowFilter: String?) -> (DesktopAppAdapter, NSRunningApplication, AXUIElement, WindowSnapshot) {
    let adapter = adapterFor(appKey)
    guard let app = adapter.findRunningApp() else {
        fail("\(adapter.displayName) is not running", hint: "Launch \(adapter.displayName) or use --transport cli.")
    }
    let appEl = wakeElectronAX(app)
    guard let wins = axAttr(appEl, kAXWindowsAttribute) as? [AXUIElement], !wins.isEmpty else {
        fail("No visible \(adapter.displayName) window found", hint: "Grant macOS Accessibility permission to your terminal/IDE under System Settings -> Privacy & Security -> Accessibility.")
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

// MARK: - Adaptive Wait Loop

func waitForTurnCompletion(
    adapter: DesktopAppAdapter,
    app: NSRunningApplication,
    window: AXUIElement,
    windowIndex: Int,
    beforeReply: String,
    beforeAssistantCount: Int,
    beforeAnchors: Int,
    beforeBlockingIds: Set<String>,
    waitSec: Int
) -> (completed: Bool, waitingForAction: Bool, snapshot: WindowSnapshot) {
    let deadline = Date().addingTimeInterval(TimeInterval(waitSec))
    var interval: TimeInterval = 0.25
    var sawBusyOrChange = false
    var stableSince: Date? = nil
    var lastCandidateReply = beforeReply
    var lastSnap = adapter.inspectWindow(app: app, window: window, index: windowIndex)

    Thread.sleep(forTimeInterval: 0.4)

    while Date() < deadline {
        let snap = adapter.inspectWindow(app: app, window: window, index: windowIndex)
        lastSnap = snap

        // Early exit if a NEW approval/question card appeared
        let currentBlocking = Set(snap.blockingActions.map { "\($0.category):\($0.label)" })
        if !currentBlocking.subtracting(beforeBlockingIds).isEmpty && !snap.busy {
            return (false, true, snap)
        }

        let currentReply = snap.latestReply
        let hasNewContent = (currentReply != beforeReply && !currentReply.isEmpty) ||
                            (snap.assistantCount > beforeAssistantCount) ||
                            (snap.completionAnchors > beforeAnchors)

        if snap.busy || hasNewContent {
            sawBusyOrChange = true
        }

        if sawBusyOrChange && !snap.busy && hasNewContent {
            if currentReply == lastCandidateReply {
                if let since = stableSince {
                    if Date().timeIntervalSince(since) >= 1.5 {
                        return (true, false, snap)
                    }
                } else {
                    stableSince = Date()
                }
            } else {
                lastCandidateReply = currentReply
                stableSince = Date()
            }
        } else {
            stableSince = nil
            lastCandidateReply = currentReply
        }

        // Also check blocking action even if busy flag lingers during approval prompt
        if !currentBlocking.subtracting(beforeBlockingIds).isEmpty {
            if let since = stableSince, Date().timeIntervalSince(since) >= 1.0 {
                return (false, true, snap)
            }
            if stableSince == nil { stableSince = Date() }
        }

        Thread.sleep(forTimeInterval: interval)
        interval = min(interval * 1.35, 1.0)
    }

    return (false, !lastSnap.blockingActions.isEmpty, lastSnap)
}

// MARK: - Subcommands

func snapshotSummaryDict(_ s: WindowSnapshot, maxTurns: Int? = nil) -> [String: Any] {
    let selectedTurns: [ChatTurn]
    if let n = maxTurns, n > 0 {
        selectedTurns = Array(s.turns.suffix(n))
    } else {
        selectedTurns = s.turns
    }
    return [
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
}

switch subcommand {
case "discover":
    let filterApp = argVal("--app")?.lowercased()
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
        let appEl = wakeElectronAX(app)
        let wins = (axAttr(appEl, kAXWindowsAttribute) as? [AXUIElement]) ?? []
        let winInfos: [[String: Any]] = wins.enumerated().map { idx, w in
            let s = adapter.inspectWindow(app: app, window: w, index: idx)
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
                "pendingActionCount": s.pendingActions.count
            ]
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
    emitJson(["ok": true, "apps": appsOut])

case "status":
    guard let appKey = argVal("--app") else { fail("status requires --app cursor|vscode") }
    let (_, _, _, snap) = resolveAppAndWindow(appKey: appKey, windowFilter: argVal("--window"))
    var out = snapshotSummaryDict(snap, maxTurns: 2)
    out["ok"] = true
    emitJson(out)

case "read":
    guard let appKey = argVal("--app") else { fail("read requires --app cursor|vscode") }
    let maxTurns = Int(argVal("--turns") ?? "10") ?? 10
    let (_, _, _, snap) = resolveAppAndWindow(appKey: appKey, windowFilter: argVal("--window"))
    if !snap.hasChatPanel {
        fail("Chat panel not visible in \(snap.appName) window '\(snap.windowTitle)'", hint: "Open the Chat/Agent view in \(snap.appName) first.")
    }
    var out = snapshotSummaryDict(snap, maxTurns: maxTurns)
    out["ok"] = true
    emitJson(out)

case "new-chat":
    guard let appKey = argVal("--app") else { fail("new-chat requires --app cursor|vscode") }
    let wsName = argVal("--workspace-name")
    let restoreFocus = !hasFlag("--no-restore-focus")
    let prevFront = NSWorkspace.shared.frontmostApplication
    let (adapter, app, win, snap) = resolveAppAndWindow(appKey: appKey, windowFilter: argVal("--window"))
    guard let btn = adapter.findNewChatButton(window: win, workspaceName: wsName) else {
        fail("Could not locate New Chat / New Session button in \(snap.appName) window '\(snap.windowTitle)'")
    }
    var pressed = (AXUIElementPerformAction(btn, kAXPressAction as CFString) == .success)
    if !pressed {
        app.activate()
        AXUIElementPerformAction(win, kAXRaiseAction as CFString)
        Thread.sleep(forTimeInterval: 0.2)
        pressed = (AXUIElementPerformAction(btn, kAXPressAction as CFString) == .success)
        if restoreFocus, let prev = prevFront, prev.processIdentifier != app.processIdentifier {
            prev.activate()
        }
    }
    Thread.sleep(forTimeInterval: 0.45)
    let afterSnap = adapter.inspectWindow(app: app, window: win, index: snap.windowIndex)
    var out = snapshotSummaryDict(afterSnap, maxTurns: 2)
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
    let prevFront = NSWorkspace.shared.frontmostApplication
    let (adapter, app, win, snap) = resolveAppAndWindow(appKey: appKey, windowFilter: argVal("--window"))

    let targetAction: PendingAction? = snap.pendingActions.first(where: { a in
        if let aid = actionId, a.id == aid { return true }
        if let lq = labelQuery, a.label.localizedCaseInsensitiveContains(lq) { return true }
        return false
    })
    guard let act = targetAction else {
        let avail = snap.pendingActions.map { "\($0.id):\($0.label)" }.joined(separator: ", ")
        fail("Matching action button not found", hint: avail.isEmpty ? "No pending actions visible." : "Available: \(avail)")
    }

    let beforeReply = snap.latestReply
    let beforeCount = snap.assistantCount
    let beforeAnchors = snap.completionAnchors
    let beforeBlocking = Set(snap.blockingActions.map { "\($0.category):\($0.label)" })

    var okPress = (AXUIElementPerformAction(act.element, kAXPressAction as CFString) == .success)
    if !okPress {
        app.activate()
        AXUIElementPerformAction(win, kAXRaiseAction as CFString)
        Thread.sleep(forTimeInterval: 0.2)
        okPress = (AXUIElementPerformAction(act.element, kAXPressAction as CFString) == .success)
        if restoreFocus, let prev = prevFront, prev.processIdentifier != app.processIdentifier {
            prev.activate()
        }
    }
    guard okPress else {
        fail("AXPress failed on button '\(act.label)'")
    }

    if waitSec <= 0 {
        emitJson(["ok": true, "clicked": act.label, "actionId": act.id, "app": snap.appKey, "window": snap.windowTitle])
        exit(0)
    }

    let (completed, waiting, afterSnap) = waitForTurnCompletion(
        adapter: adapter, app: app, window: win, windowIndex: snap.windowIndex,
        beforeReply: beforeReply, beforeAssistantCount: beforeCount, beforeAnchors: beforeAnchors,
        beforeBlockingIds: beforeBlocking, waitSec: waitSec
    )
    var out = snapshotSummaryDict(afterSnap, maxTurns: 4)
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

    let prevFront = NSWorkspace.shared.frontmostApplication
    let (adapter, app, win, snap) = resolveAppAndWindow(appKey: appKey, windowFilter: argVal("--window"))
    guard snap.hasChatPanel, let promptEl = snap.promptElement else {
        fail("Prompt input not found in \(snap.appName) window '\(snap.windowTitle)'", hint: "Open the Chat panel and make sure the input box is visible.")
    }
    if snap.busy {
        fail("\(snap.appName) is currently busy generating a response", hint: "Wait for completion or run 'cancel' first.", extra: ["busy": true, "window": snap.windowTitle])
    }

    let beforeReply = snap.latestReply
    let beforeCount = snap.assistantCount
    let beforeAnchors = snap.completionAnchors
    let beforeBlocking = Set(snap.blockingActions.map { "\($0.category):\($0.label)" })

    var sendMethod = "ax_background"
    var submitted = false

    // Attempt 1: Pure background AXValue write + AXPress(Send) — zero focus hijack, zero clipboard touch
    let directSet = AXUIElementSetAttributeValue(promptEl, kAXValueAttribute as CFString, payload as CFString)
    Thread.sleep(forTimeInterval: 0.15)
    var curVal = axValueStr(promptEl)
    if directSet == .success && curVal.contains(verifyNeedle) {
        // Re-inspect for newly enabled Send button now that input is non-empty
        let midSnap = adapter.inspectWindow(app: app, window: win, index: snap.windowIndex)
        if let sbtn = midSnap.sendButton, axEnabled(sbtn),
           AXUIElementPerformAction(sbtn, kAXPressAction as CFString) == .success {
            Thread.sleep(forTimeInterval: 0.25)
            // Verify prompt cleared or busy started
            let afterVal = axValueStr(promptEl)
            if afterVal.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || afterVal != curVal {
                submitted = true
            }
        }
    }

    // Attempt 2: Focus-restoring, clipboard-preserving paste fallback if Electron JS editor ignored background AXValue
    if !submitted {
        if !allowFocusFallback {
            fail("Background AX send did not sync with editor state and --no-focus-fallback was set.")
        }
        sendMethod = "focus_paste_restore"
        app.activate()
        AXUIElementPerformAction(win, kAXRaiseAction as CFString)
        Thread.sleep(forTimeInterval: 0.25)
        AXUIElementPerformAction(promptEl, kAXPressAction as CFString)
        AXUIElementSetAttributeValue(promptEl, kAXFocusedAttribute as CFString, true as CFBoolean)
        Thread.sleep(forTimeInterval: 0.15)

        let pb = NSPasteboard.general
        let savedPb = pb.string(forType: .string)
        pb.clearContents()
        pb.setString(payload, forType: .string)
        sendKey(0, flags: .maskCommand) // Cmd+A
        Thread.sleep(forTimeInterval: 0.08)
        sendKey(9, flags: .maskCommand) // Cmd+V
        Thread.sleep(forTimeInterval: 0.25)
        curVal = axValueStr(promptEl)
        if let saved = savedPb {
            pb.clearContents()
            pb.setString(saved, forType: .string)
        } else {
            pb.clearContents()
        }

        guard curVal.contains(verifyNeedle) else {
            if restoreFocus, let prev = prevFront, prev.processIdentifier != app.processIdentifier {
                prev.activate()
            }
            fail("Pre-submit verification failed: expected '\(verifyNeedle)' in prompt input. Aborted before submitting.")
        }

        // Prefer AXPress on Send button if available, else Return key
        let midSnap = adapter.inspectWindow(app: app, window: win, index: snap.windowIndex)
        if let sbtn = midSnap.sendButton, axEnabled(sbtn),
           AXUIElementPerformAction(sbtn, kAXPressAction as CFString) == .success {
            submitted = true
        } else {
            sendKey(36) // Return
            submitted = true
        }

        if restoreFocus, let prev = prevFront, prev.processIdentifier != app.processIdentifier {
            Thread.sleep(forTimeInterval: 0.15)
            prev.activate()
        }
    }

    if waitSec <= 0 {
        emitJson([
            "ok": submitted,
            "app": snap.appKey,
            "window": snap.windowTitle,
            "sendMethod": sendMethod,
            "sent": submitted,
            "waited": false
        ])
        exit(submitted ? 0 : 1)
    }

    let (completed, waiting, afterSnap) = waitForTurnCompletion(
        adapter: adapter, app: app, window: win, windowIndex: snap.windowIndex,
        beforeReply: beforeReply, beforeAssistantCount: beforeCount, beforeAnchors: beforeAnchors,
        beforeBlockingIds: beforeBlocking, waitSec: waitSec
    )
    var out = snapshotSummaryDict(afterSnap, maxTurns: 4)
    out["sendMethod"] = sendMethod
    out["sent"] = true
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

default:
    fail("Unknown command '\(subcommand)'", hint: "Run 'desktop-ax-driver --help' for usage.")
}
