# Desktop Adapters & macOS Accessibility Guide

## Contents
1. [Supported Desktop Apps (Tier 1 Verified)](#1-supported-desktop-apps-tier-1-verified)
2. [How `desktop-ax-driver` Works Under the Hood](#2-how-desktop-ax-driver-works-under-the-hood)
3. [Send Path, Focus Restoration & Clipboard Safety](#3-send-path-focus-restoration--clipboard-safety)
4. [Interactive Cards (`exit 4`) & `click` / `cancel`](#4-interactive-cards-exit-4--click--cancel)
5. [Troubleshooting](#5-troubleshooting)

---

## 1. Supported Desktop Apps (Tier 1 Verified)

| Target (`--target`) | Bundle IDs / Apps | Verified Selectors | Busy / Idle Signal |
| --- | --- | --- | --- |
| `cursor` (aliases: `grok`, `grok-build`) | `Cursor.app` (`com.anysphere.cursor`), `Grok Build.app` (`com.todesktop.230313mzl4w4u92`) | `AXGroup desc='Chat'`, `Chat transcript` (`mg-transcript-scroller`), turns (`You` / `Agent` + `agent-transcript-row-markdown`), prompt (`AXTextArea desc='Prompt'`, `ProseMirror`), `New Chat` / `New Agent in <workspace>` | Stop button in prompt toolbar or trailing status markers (`Thinking`, `Working`, `Exploring`, `Generating`) + `Worked for` / `agent-transcript-turn-actions` anchors |
| `vscode` (aliases: `copilot`, `code`) | `Visual Studio Code.app` (`com.microsoft.VSCode`), `Insiders` (`com.microsoft.VSCodeInsiders`) — supports both **Agents window** and **Editor Chat panel** | `interactive-session`, `interactive-list`, `monaco-list-row request/response`, `chat-markdown-part`, prompt (`native-edit-context`, auto-parses active mode & model), `New Session` | `AXButton` `codicon-stop-circle` (`Cancel`) or `chat-working-progress-active` / `chat-terminal-running-spinner` |

> **Unverified Desktop Apps:** Other Electron/native chat apps (such as ChatGPT/Codex Desktop `com.openai.codex` which exposed only a 7-node `RootView` in testing) are intentionally omitted from Tier 1 until full AX DOM access is verified.

---

## 2. How `desktop-ax-driver` Works Under the Hood

1. **Auto-Compilation Outside Skill Dir:** On first macOS run (or after `desktop-ax-driver.swift` changes), `desktop_transport.py` compiles with `swiftc -O` into `~/.cache/agent-controller/bin/desktop-ax-driver` (override with `AGENT_CONTROLLER_CACHE_DIR`).
2. **Electron AX Wake-Up:** Electron/Chromium apps default to `AXEnhancedUserInterface = false`, exposing only ~12 root nodes. `desktop-ax-driver` sets `AXEnhancedUserInterface = true` on the target PID and waits up to 0.9s until Chromium populates the DOM tree (typically ~120–170ms on subsequent calls).
3. **Structured Extraction:** Parses clean `turns: [{index, role, text}]` and `latestReply` instead of dumping raw `AXStaticText` lines, skipping collapsed thinking/tool blocks and code-block toolbars.

---

## 3. Send Path, Focus Restoration & Clipboard Safety

1. **Background AX Attempt First (`send_method: "ax_background"`):** Attempts direct `AXUIElementSetAttributeValue(kAXValueAttribute)` on the prompt input + `AXPress` on the Send button without raising the window or touching the clipboard.
2. **Focus-Restoring, Clipboard-Preserving Fallback (`send_method: "focus_paste_restore"`):** Because rich Electron editors (ProseMirror / Monaco) often require synthetic input events to sync internal JS state, if direct AX write does not submit:
   - Records `NSWorkspace.shared.frontmostApplication`
   - Activates target window, backs up `NSPasteboard.general`, pastes via `Cmd+A` / `Cmd+V`, immediately restores the user's previous clipboard
   - Verifies `--verify` substring is inside the prompt before submitting (aborts safely if missing)
   - Submits via `AXPress(Send)` or `Return`, then immediately reactivates the caller's previous frontmost application (disable with `--no-restore-focus`).
3. **Adaptive Completion Wait:** Polls at `0.25s -> 0.5s -> 1.0s` until `!busy` AND new assistant reply is unchanged for `1.5s`.

---

## 4. Interactive Cards (`exit 4`) & `click` / `cancel`

When a Desktop agent pauses on a tool approval (`Allow`, `Approve`, `Run`, `Accept`, `Reject`, `Deny`) or interactive question card (`Submit`, `Confirm`), `send` exits immediately with **exit code `4`** (`waiting_for_action: true`) and returns `pendingActions`:

```json
{
  "ok": true,
  "waiting_for_action": true,
  "pendingActions": [
    { "id": "act-1", "label": "Allow Once", "category": "approval" },
    { "id": "act-2", "label": "Deny", "category": "approval" }
  ],
  "exit_code": 4
}
```

- **Default Safety Policy:** The controller never auto-clicks approvals. Only invoke `click` when the action matches explicit user authorization:
  ```bash
  python3 scripts/agent_controller.py click --session "<session>" --action-id act-1 --wait 120
  ```
- **Aborting Generation:** Run `cancel --session "<session>"` to press the app's Stop/Cancel button.

---

## 5. Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `No visible ... window found` | macOS Accessibility permission missing for host IDE/terminal | Grant permission in **System Settings -> Privacy & Security -> Accessibility** for your terminal or host IDE. |
| `does not expose an active Chat prompt` | Chat sidebar is closed or target window is on welcome screen | Open the Chat/Agent panel in the target app, or pass `--window "<title>"` to select the right window. |
| `Self-control guard blocked targeting '...'` | Trying to drive the same Desktop IDE currently running your session | Drive the *other* IDE (e.g., VS Code -> `cursor`), use `--transport cli`, or pass `--allow-self-control` only when targeting a separate window intentionally. |
| VS Code shows "Screen Reader Optimized" banner | Electron requires `AXEnhancedUserInterface = true` to expose the DOM AX tree | Add `"editor.accessibilitySupport": "off"` to VS Code `settings.json` to silence the editor banner while preserving full AX tree access. |
| `exit_code: 2` (`wait_timeout`) | Target is still streaming or waiting on an unrecognized custom UI dialog | Run `read --session "<session>"` or `status --session "<session>"` to inspect current state, then `click` or `cancel`. |
