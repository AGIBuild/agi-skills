# macOS Accessibility GUI Fallback (`cursor-ax-driver`)

## Contents
1. [When to Use GUI Fallback](#1-when-to-use-gui-fallback)
2. [Auto-Compilation & Cache Location](#2-auto-compilation--cache-location)
3. [Step-by-Step Usage](#3-step-by-step-usage)
4. [Safety Guarantees & Known Limitations](#4-safety-guarantees--known-limitations)

---

## 1. When to Use GUI Fallback

Prefer **Headless CLI** (`scripts/agent_controller.py send`) by default. Use `scripts/agent_controller.py gui` **only** when:
- You must watch or validate live **Cursor / Grok Build Desktop** chat rendering or interactive UI behavior.
- Headless `cursor-agent` is unavailable or unauthenticated, while Cursor Desktop is already logged in and running.

---

## 2. Auto-Compilation & Cache Location

`scripts/agent_controller.py gui` compiles `scripts/cursor-ax-driver.swift` on demand using `swiftc -O` and caches the binary outside the skill directory:
- Default path: `~/.cache/agent-controller/bin/cursor-ax-driver`
- Override directory: `AGENT_CONTROLLER_CACHE_DIR=/custom/dir`
- Rebuild manually anytime:
  ```bash
  python3 scripts/agent_controller.py gui compile
  ```

Compilation logs print to `stderr`; `stdout` always remains pure JSON.

---

## 3. Step-by-Step Usage

### 1. Discover Open Windows & Verify Chat Panel Is Visible
```bash
python3 scripts/agent_controller.py gui list-windows
```
Verify the target window has `"hasChatPanel": true` and `"hasPrompt": true`. If `"hasChatPanel": false`, open the Agent/Chat sidebar in Cursor first.

### 2. Inspect Status & Read Recent Chat Lines
```bash
python3 scripts/agent_controller.py gui status --window "<workspace_substring>"
python3 scripts/agent_controller.py gui read --window "<workspace_substring>" --tail 120
```

### 3. Send a Prompt & Wait for Completion
```bash
python3 scripts/agent_controller.py gui send \
  --window "<workspace_substring>" \
  --prompt-file /tmp/turn1.txt \
  --verify "unique 20-char prefix" \
  --wait 180
```
- Writes the prompt into a temporary UTF-8 file, injects it, verifies `--verify` is present in the `Prompt` `AXTextArea` **before** pressing Return, and deletes the temp file afterward.
- Waits until `workedForCount > beforeWorked && !busy` (immune to clock hour rollovers).
- Returns exit code `0` on completion, `1` on window/permission/verification error, `2` on wait timeout (still returning trailing chat lines so you can inspect progress).

---

## 4. Safety Guarantees & Known Limitations

- **Zero clipboard corruption:** Tries direct `AXUIElementSetAttributeValue(kAXValueAttribute)` first. Only if Electron ignores direct AX writes does it save the current `NSPasteboard.general` string, paste via `Cmd+A` / `Cmd+V`, and immediately restore the user's previous clipboard contents.
- **Pre-submit verification:** If the expected `--verify` substring is not read back from the `Prompt` text area, the driver aborts before pressing Return so stray keystrokes are never sent to the wrong window.
- **Focus limitation:** Sending via GUI briefly activates and raises the target Cursor window. Avoid running GUI sends in parallel across multiple windows.
- **macOS permission requirement:** If `list-windows` reports `No visible Cursor window found`, grant **System Settings -> Privacy & Security -> Accessibility** to the terminal or host IDE running `python3`.
- **Scope:** `cursor-ax-driver.swift` targets Cursor / Grok Build Desktop. For GitHub Copilot, use headless `--target copilot` instead of GUI Accessibility.
