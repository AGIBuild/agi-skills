# Desktop Adapters & macOS Accessibility Guide

## Contents
1. [Supported Desktop Apps (Tier 1 Verified)](#1-supported-desktop-apps-tier-1-verified)
2. [Native Session & Subagent Data Plane (`session_id` / `agent_id`)](#2-native-session--subagent-data-plane-session_id--agent_id)
3. [Window States, Occlusion & Minimized Recovery](#3-window-states-occlusion--minimized-recovery)
4. [Send Path, Focus Guard & Clipboard Safety](#4-send-path-focus-guard--clipboard-safety)
5. [Interactive Cards (`exit 4`) & `click` / `cancel`](#5-interactive-cards-exit-4--click--cancel)
6. [Built-In 4-Scenario Verification Matrix (`verify-matrix`)](#6-built-in-4-scenario-verification-matrix-verify-matrix)
7. [Troubleshooting](#7-troubleshooting)
8. [Driver Identity, Spec-Driven Adapters & L2 Escape Hatch](#8-driver-identity-spec-driven-adapters--l2-escape-hatch)

---

## 1. Supported Desktop Apps (Tier 1 Verified)

| Target (`--target`) | Bundle IDs / Apps | Verified Selectors | Busy / Idle Signal |
| --- | --- | --- | --- |
| `cursor` (aliases: `grok`, `grok-build`) | `Cursor.app` (`com.anysphere.cursor`), `Grok Build.app` (`com.todesktop.230313mzl4w4u92`) | `AXGroup desc='Chat'`, `Chat transcript` (`mg-transcript-scroller`), turns (`You` / `Agent` + `agent-transcript-row-markdown`), prompt (`AXTextArea desc='Prompt'`, `ProseMirror`), `New Chat` / `New Agent in <workspace>` | Stop button in prompt toolbar or trailing status markers (`Thinking`, `Working`, `Exploring`, `Generating`) + `Worked for` / `agent-transcript-turn-actions` anchors |
| `vscode` (aliases: `copilot`, `code`) | `Visual Studio Code.app` (`com.microsoft.VSCode`), `Insiders` (`com.microsoft.VSCodeInsiders`) — supports both **Agents window** and **Editor Chat panel** | `interactive-session`, `interactive-list`, `monaco-list-row request/response`, `chat-markdown-part`, prompt (`native-edit-context`), send (`codicon-arrow-up-compact` / `codicon-send`, checking `!disabled`), mode/model (`chat-input-toolbars` `AXPopUpButton` fallback when `editor.accessibilitySupport="off"`), `New Chat` / `New Session` | `AXButton` `codicon-stop-circle` / `codicon-debug-stop` (`Cancel`) or `chat-working-progress-active` / `chat-terminal-running-spinner` |

> **Unverified Desktop Apps:** Other Electron/native chat apps (such as ChatGPT/Codex Desktop `com.openai.codex` which exposed only a 7-node `RootView` in testing) are intentionally omitted from Tier 1 until full AX DOM access is verified.

---

## 2. Native Session & Subagent Data Plane (`session_id` / `agent_id`)

`scripts/controller/session_reader.py` opens every target's local persistence store strictly **read-only** (`mode=ro`) so `send`, `wait`, `click --wait`, `read`, `sessions`, and `subagents` read authoritative data without scraping UI history:

1. **Tool-Only DOM Completion Trigger (0 LLM Tokens):** During `send` / `wait` / `click --wait`, `desktop-ax-driver.swift` polls a lightweight `inspectTurnSignal` (`busy`, `promptReady`, `completionAnchors`, trailing assistant text, approval cards → `exit 4`). A turn ends only when the prompt is ready **and** either `busy → idle` was observed or real reply text appeared; an empty response row is not enough, because VS Code adds it before the Stop button shows (often tens of seconds after submit in a new window). The state must then hold for `1.1s` (`0.55s` with a completion anchor). `send` saves a pre-send baseline so a later `wait` cannot mistake "not started yet" for "finished".
2. **Immediate Native Store Read with Freshness & Completeness Gate:** `agent_controller.py` then resolves `target_session_id` and calls `fetch_fresh_turn_from_store(...)` (grace: `0.6s` Copilot / `2.0s` Cursor). Freshness enforces **both** `turn_count > before_store_turns` (blocking repeated prompts like `"continue"` from matching Turn N-1) **and** latest user prompt match (blocking a lagging baseline from returning Turn N-1). Before overwriting DOM with store text, `store_covers_dom_reply` verifies the normalized DOM tail is present in the store reply; if not, DOM is preserved with `reply_source: "dom_newer_than_store"`. A failed target turn (`session.error`, e.g. model API `ETIMEDOUT`) exits `1` with the error instead of returning placeholder text.
3. **Per-Session Watch Isolation:** `--watch-file` strictly uses per-session exclusive files (`events.jsonl` for Copilot; `~/.grok/agent-host-daemon/sessions/<id>/session.sqlite-wal` or `<id>.jsonl` for Cursor/Grok Build) and **never** watches the shared `molten-search-index.sqlite`.

| Target | Native Stores | Native ID Resolution | Subagent Visibility | Flush Latency |
| --- | --- | --- | --- | --- |
| **VS Code / Copilot** (Agents window, Editor Chat, Copilot CLI) | `~/.copilot/session-state/<sdkSessionId>/events.jsonl` + `~/Library/Application Support/Code/User/globalStorage/agent-host.db` (`chats_v2`) | Exact prompt match in tail of active `events.jsonl` (or chat title match in `agent-host.db`) -> `target_session_id` | **Complete:** `tool.execution_start(task)`, `subagent.started` / `subagent.completed`, inner turns (`parentToolCallId` / `parentAgentTaskId`), inner tool calls, tokens, duration, and full result | **0 ms** (append-only JSONL) |
| **Cursor Desktop (Grok Build / Molten)** | Primary: `~/.grok/agent-host-daemon/projects/*/agent-transcripts/<id>/<id>.jsonl` + `subagents/*.jsonl` + `sessions/<id>/{meta.json,session.sqlite-wal}` + `~/Library/Application Support/Cursor/molten/subagent-links.json`; fallback: `molten-search-index.sqlite` | Per-session JSONL prompt match / `meta.json` title / `molten.log` / `read-cursors.json` / SQLite | **Complete:** every `subagents/*.jsonl` prompt, inner turns, `tool_use` calls, `turn_ended` status, and human-readable title from `subagent-links.json` | JSONL + WAL: **0 ms**; SQLite search index fallback: ~10–15 s async lag |
| **Cursor CLI (`cursor-agent`) & Classic Cursor** | `~/.cursor/projects/*/agent-transcripts/<agentId>/<agentId>.jsonl` + `subagents/*.jsonl` | Direct UUID `session_id` | **Complete:** every `subagents/*.jsonl` prompt, inner turns, and output | **0 ms** |

---

## 3. Window States, Occlusion & Minimized Recovery

`desktop-ax-driver.swift` combines `AXUIElement`, `CoreGraphics` (`CGWindowListCopyWindowInfo` front-to-back z-order), and multi-monitor coordinate mapping to classify every window into `foreground_top`, `behind_other_windows`, `partially_occluded`, `background_unoccluded`, `minimized`, or `hidden`:

- **On Top & Partially Occluded (`foreground_top`, `partially_occluded`, `background_unoccluded`):** Cursor submits purely in the background (`ax_background`) with zero focus change and zero clipboard use. VS Code uses focus-verified paste and immediately restores the previous app/window (including same-PID multi-window focus restoration).
- **100% Behind Other Windows (`behind_other_windows`, `occlusionRatio >= 0.90`):** macOS/Chromium throttles AX DOM repaints when an Electron window is 100% occluded. `waitForTurnCompletion` detects full occlusion and performs brief periodic visibility flushes (~0.35s) followed by immediate focus restoration so completed replies surface promptly without stranding the turn.
- **Minimized (`AXMinimized = true`):** Automatically unminimizes via AX + LaunchServices (`NSWorkspace.shared.openApplication(..., activates: true)`), submits safely, restores caller focus, waits for completion, and re-minimizes the window back to its original minimized state once the turn finishes.
- **VS Code `"editor.accessibilitySupport": "off"` Compatibility:** When VS Code sets `"editor.accessibilitySupport": "off"`, Monaco suppresses `AXValue` on `native-edit-context`. After pasting into the verified focused prompt, the driver clears the clipboard, performs a clean `Cmd+A` / `Cmd+C` readback to verify exact payload insertion inside Monaco, restores the user's multi-type clipboard, and then submits.

---

## 4. Send Path, Focus Guard & Clipboard Safety

1. **Pre-Flight TCC Check:** Verifies `AXIsProcessTrusted()` before touching windows so missing Accessibility permission fails fast with the exact host-app fix.
2. **Background AX First (`ax_background`):** Attempts direct `AXValue` write + `AXPress(Send)` with zero focus hijack and zero clipboard touch.
3. **3-Point Focus Guard Before Any Synthetic Key (`focus_paste_restore` / `unminimize_paste_restore`):** Before emitting `Cmd+A` / `Cmd+V`, the Swift engine verifies via live IPC (`kAXFrontmostAttribute` + `RunLoop` pump):
   - Target app is genuinely frontmost
   - Target window is the focused window of that app
   - Target prompt element reports `AXFocused == true`
   If any check fails, the driver aborts before emitting keystrokes (zero accidental pastes into other windows).
4. **Full Multi-Type Clipboard Preservation (`ClipboardSnapshot`):** Captures and restores all `NSPasteboardItem` types and raw binary payloads (not just plain text).

---

## 5. Interactive Cards (`exit 4`), `AskQuestion` (`answer`), `click` & `cancel`

When a Desktop agent pauses on an interactive question dialog (`AskQuestion` in Cursor/Grok Build; `ask_questions` carousel in VS Code Copilot) or a tool approval card (`Allow`, `Approve`, `Run`, `Accept`, `Reject`, `Deny`), `send` / `wait` exits immediately with **exit code `4`** (`waiting_for_action: true`) and returns structured `pendingQuestion` and/or `pendingActions`:

```json
{"ok":true,"session":"sess-a1b2c3d4e5","turn":3,"waiting_for_action":true,"pendingQuestion":{"title":"Name already in use","prompt":"The folder account-to-account-payments/ already exists. How should I continue?","options":[{"id":"opt-1","label":"Start with a different name (I'll give you the name)","selected":false},{"id":"opt-2","label":"Resume the existing folder, if it is an initiative","selected":false},{"id":"opt-3","label":"Other...","selected":false,"isOther":true}],"hasFreeformInput":true,"actions":[{"id":"submit","label":"Continue","kind":"submit","enabled":false},{"id":"skip","label":"Skip","kind":"skip","enabled":true}]},"pendingActions":[{"id":"act-1","label":"Skip","category":"question"},{"id":"stop","label":"Stop generation","category":"stop"}],"exit_code":4}
```

- **Answering Question Dialogs (`answer`, Preferred — Never `cancel` to Bypass):**
  ```bash
  # Single-select (by option id, 1-based index, or unique label substring; auto-submits & waits):
  python3 scripts/agent_controller.py answer --session "<session>" --option "opt-1"
  python3 scripts/agent_controller.py answer --session "<session>" --option "Start with a different name"

  # Multi-select (repeat --option):
  python3 scripts/agent_controller.py answer --session "<session>" --option "opt-1" --option "opt-2"

  # Custom freeform / "Other" answer (auto-clicks Other if needed, writes via AX/focus-guarded paste with clipboard restore, then submits):
  python3 scripts/agent_controller.py answer --session "<session>" --text "PayTo recurring collections"

  # Explicit skip (only when the user/caller intentionally wants to skip):
  python3 scripts/agent_controller.py answer --session "<session>" --skip
  ```
  - **Multi-step carousels:** If a form has multiple questions (e.g., `step: "1 / 2"`), `answer` advances to the next step and exits `4` again with the next `pendingQuestion`; keep calling `answer` until the turn finishes (`exit 0`).
  - **Non-blocking / staged selection:** Pass `--wait 0` to return immediately after submitting, or `--no-submit` to select options / fill text without clicking `Continue`/`Next`/`Submit`.
  - **`send` & `wait` Blocker Protection:** Calling `send` while a question/approval card is open returns **exit `4`** (`error_class: "waiting_for_action"`) with `pendingQuestion`/`pendingActions` instead of misreporting `busy` with a `cancel` hint. Calling `wait` when a card is already open (even while Cursor keeps its Stop button visible) immediately returns **exit `4`**.
- **Approval Cards (`click`):** Never blindly auto-approve untrusted/destructive commands or external writes. When an approval matches explicit user authorization or safe read-only/local workflow policy, invoke `click` with both `--action-id` and `--label`:
  ```bash
  python3 scripts/agent_controller.py click --session "<session>" --action-id act-1 --label "Allow Once" --wait 120
  ```
- **Aborting Generation (`cancel`):** Run `cancel --session "<session>"` only to abort genuinely stuck/unwanted generation—never to dismiss an `AskQuestion` dialog.

---

## 6. Built-In 4-Scenario Verification Matrix (`verify-matrix`)

Verify all four desktop window states (`top`, `behind`, `minimized`, `occluded`) on any target window without writing ad-hoc test scripts:

```bash
python3 scripts/agent_controller.py --pretty verify-matrix \
  --target cursor \
  --other-app vscode \
  --other-window "<non-active-window>"
```

The harness uses native Swift `window-op` (zero AppleScript) to arrange each geometry on single- or multi-monitor macOS desktops, asserts exact `windowState` / `occlusionRatio` / `maximized` / reply token / clipboard preservation, and restores both windows to their original bounds and minimized state in a `finally` block. Electron ignores resize writes while `AXEnhancedUserInterface` is on, so `window-op` pauses it during geometry changes and waits for the DOM tree to rebuild.

---

## 7. Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `AXIsProcessTrusted=false`, `CGPreflightPostEventAccess=false`, or `accessibilityTrusted`/`postEventTrusted: false` | The driver `~/.cache/agent-controller/AgentControllerDriver.app` lacks Accessibility and/or Input Monitoring (first install, or its identifier changed) | Run `grant-accessibility` (guides both panes, waits for the grant). See §8. |
| `does not expose an active Chat prompt` | Chat sidebar is closed or target window is on welcome screen | Open the Chat/Agent panel in the target app, or pass `--window "<title>"`. |
| `Self-control guard blocked targeting '...'` | Trying to drive the same Desktop IDE hosting your current session | Drive the *other* IDE (e.g., VS Code -> `cursor`, or Cursor -> `vscode`), use `--transport cli`, or pass `--allow-self-control` only when targeting an isolated second window. |
| VS Code shows "Screen Reader Optimized" banner | Electron requires `AXEnhancedUserInterface = true` to expose the DOM AX tree | Add `"editor.accessibilitySupport": "off"` to VS Code `settings.json`. `desktop-ax-driver` fully supports Monaco paste readback verification under this setting. |
| `exit_code: 2` (`wait_timeout`) | Target is still streaming or waiting on an unrecognized custom UI dialog | Run `read --session "<session>"` or `status --session "<session>"` to inspect current state, then `click` or `cancel`. |

---

## 8. Driver Identity, Spec-Driven Adapters & L2 Escape Hatch

- **One-Time Permission:** The driver is its own app (`AgentControllerDriver.app`, id `com.agibuild.agent-controller-driver`), ad-hoc signed with an **identifier-only designated requirement** so rebuilds and skill updates preserve Accessibility + Input Monitoring grants (**grant once**).
  - **Trade-off:** any local code signed with that identifier inherits the grant without a prompt. Upgrade path: per-machine self-signed cert requiring `certificate leaf = H"<hash>"` (see `ponytail:` note in `desktop_transport.py`). Never change the identifier casually.
- **Declarative Adapters (`scripts/adapters/*.json`):** Per-IDE AX selectors live in JSON specs loaded at runtime (`--adapters-dir`), decoupled from the compiled Swift OS engine. Fixing UI drift or adding a new IDE does not require recompiling Swift.
- **L2 Escape Hatch (`inspect` / `act`):** When L1 fails with `error_class: ui_drift`, run `inspect --target <app> --query <substr>` to dump bounded AX nodes with dot-paths (`0.2.1.4`) and act via `act --path <path> --op press|click|focus-paste` (same 3-point focus guard and clipboard preservation). When `session_reader` returns `error_class: schema_unsupported`, read the returned `store_path` directly.
