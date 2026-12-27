---
name: agent-controller
description: "Desktop-first controller for driving Cursor Desktop (Cursor / Grok Build) and VS Code (GitHub Copilot) Desktop across multi-turn sessions via a native macOS Accessibility engine, with an optional hardened headless CLI fallback (--transport cli). Use whenever the user asks to control Cursor from VS Code Copilot, control VS Code Copilot from Cursor, drive another desktop coding IDE/agent, inspect or click interactive chat cards/buttons in a desktop agent window, or automate multi-turn testing across coding agents—even if they do not name Accessibility, desktop-ax-driver, or cursor-agent. Do not use for single-agent local coding tasks, MCP server authoring, or configuring local LLM inference endpoints."
compatibility: "Primary Desktop transport requires macOS (Darwin), Xcode CLT (swiftc), Python 3.11+ (stdlib only), and macOS Accessibility permission. Optional --transport cli works cross-platform with cursor-agent or copilot CLI."
metadata:
  short-description: Desktop-first multi-turn controller for Cursor and VS Code Copilot
---

# Agent Controller

Drive **Cursor Desktop** (`cursor`) and **VS Code / GitHub Copilot Desktop** (`vscode`, alias `copilot`) through one cohesive, minimum-token CLI (`scripts/agent_controller.py`).

## Ownership & Safety Boundaries

- **Desktop-First Default (`--transport desktop`):** Controls the live Desktop app across all window states (**on top**, **behind other windows**, **minimized**, or **non-maximized / partially occluded**) automatically. Pass `--transport cli` only on non-macOS hosts, headless CI, or when macOS Accessibility is unavailable.
- **Zero Ad-Hoc Scripts (Tool-Owned Mechanics):** All macOS AX/CoreGraphics/window-state recovery, Electron AX wake-up, multi-type clipboard & focus restoration, turn circuit breakers (`--max-turns`, default `25`), bounded stdout (`--max-reply-chars`), and JSONL ledgering live inside compiled Swift (`scripts/desktop-ax-driver.swift`) and `scripts/agent_controller.py`. Never write AppleScript, shell polling loops, or custom window-handling scripts.
- **Minimum-Token Output by Default:** Every command emits compact single-line sparse JSON (`stdout`), with diagnostics on `stderr`. Use `start --prompt ...` to open and send Turn 1 in one call, and pass `--reply-only` on `send`/`read` when only the bounded reply text is needed.
- **Never Auto-Approve Desktop Actions Without User Intent:** When an approval (`Allow`/`Run`) or question card appears, `send` exits early with code `4` (`waiting_for_action: true`) and returns `pendingActions`. Inspect `pendingActions` and decide—or ask the user—before calling `click`.
- **No Self-Control Loops:** `start` blocks targeting the same Desktop IDE hosting your session unless `--allow-self-control` is explicitly justified (e.g., targeting an isolated second window).

## Standard Workflow

Run from this skill's directory with `python3` (3.11+, stdlib only).

### 1. Discover Running Desktop Windows

```bash
python3 scripts/agent_controller.py discover
```

Check `apps[].windows` (`title`, `hasPrompt`, `state`, `mode`, `model`, `busy`). Add `--include-cli` only if inspecting CLI fallbacks.

### 2. Start & Send Turn 1 in One Call (`start --prompt`)

```bash
python3 scripts/agent_controller.py start \
  --target cursor --new-chat --max-turns 25 \
  --prompt "Review the requirements and list open questions."
```

Reuse the returned `session` handle (omit `--prompt` if you only want to bind the session first).

### 3. Continue Multi-Turn Conversation (`send` / `click` / `read` / `cancel`)

```bash
# Short follow-up (--reply-only omits JSON wrapper tokens on exit 0):
python3 scripts/agent_controller.py send --session "<session>" --prompt "Proceed with option B."

# Multi-line prompt via stdin (no temp files):
python3 scripts/agent_controller.py send --session "<session>" --prompt - <<'EOF'
Multi-line prompt text...
EOF
```

Act strictly on the deterministic exit code:
- **`0`**: Turn completed cleanly (`reply` contains the structured assistant response).
- **`4`**: Target paused on an interactive card (`waiting_for_action: true`, inspect `pendingActions`; call `click --session "<session>" --action-id "<id>" --wait 120` only when authorized).
- **`2`**: Per-turn timeout (`status` / `read` to inspect or `cancel` to abort).
- **`3`**: `max_turns` circuit breaker tripped—stop and report to the user.
- **`1`**: Configuration, permission (`AXIsProcessTrusted=false`), or target error (read `error` + `hint`).

### 4. Close Cleanly (`stop` / `gc`)

```bash
python3 scripts/agent_controller.py stop --session "<session>"
```

## On-Demand Reference Loading

- **Desktop window states (top/behind/minimized/occluded), VS Code `editor.accessibilitySupport="off"`, multi-monitor verification (`verify-matrix`), interactive `click` cards, or macOS TCC Accessibility:** Read [references/desktop-adapters.md](references/desktop-adapters.md).
- **Optional `--transport cli` (permission tiers `read-only` / `workspace-write` / `full`, valid Copilot `--deny-tool` syntax, `--mcp-profile`, or Tier 2 experimental `claude`/`codex`):** Read [references/cli-fallback.md](references/cli-fallback.md).

