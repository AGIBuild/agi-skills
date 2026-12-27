---
name: agent-controller
description: "Desktop-first controller for driving Cursor Desktop (Cursor / Grok Build) and VS Code (GitHub Copilot) Desktop across multi-turn sessions via a native macOS Accessibility engine, with an optional hardened headless CLI fallback (--transport cli). Use whenever the user asks to control Cursor from VS Code Copilot, control VS Code Copilot from Cursor, drive another desktop coding IDE/agent, inspect or click interactive chat cards/buttons in a desktop agent window, or automate multi-turn testing across coding agents—even if they do not name Accessibility, desktop-ax-driver, or cursor-agent. Do not use for single-agent local coding tasks, MCP server authoring, or configuring local LLM inference endpoints."
compatibility: "Primary Desktop transport requires macOS (Darwin), Xcode CLT (swiftc), Python 3.11+ (stdlib only), and macOS Accessibility permission. Optional --transport cli works cross-platform with cursor-agent or copilot CLI."
metadata:
  short-description: Desktop-first multi-turn controller for Cursor and VS Code Copilot
---

# Agent Controller

Control **Cursor Desktop** (`cursor`) and **VS Code / GitHub Copilot Desktop** (`vscode`, alias `copilot`) through one cohesive session-centric CLI (`scripts/agent_controller.py`).

## Ownership & Safety Boundaries

- **Desktop-First Default (`--transport desktop`):** Drives the live Desktop app so existing IDE extensions, interactive cards, visual diffs, and logged-in MCPs work as-is. Pass `--transport cli` only when no desktop window is open, on non-macOS hosts, or when explicitly requesting background headless execution.
- **Tool-Owned Mechanics (Do Not Re-Implement in Prompts):** `agent_controller.py` owns Electron AX wake-up, session binding, turn-count circuit breakers (`--max-turns`, default `25`), bounded stdout truncation (`--max-reply-chars`), clipboard/focus restoration, process-group cleanup, and JSONL ledgering. Never track turn counts manually or write ad-hoc polling loops.
- **Never Auto-Approve Desktop Actions Without User Intent:** Desktop apps run in the user's live IDE session. When an approval (`Allow`/`Run`) or question card appears, `send` exits early with code `4` (`waiting_for_action: true`) and returns `pendingActions`. Inspect `pendingActions` and decide—or ask the user—before calling `click`.
- **No Self-Control Loops:** `start` blocks targeting the same desktop IDE hosting your current session unless `--allow-self-control` is explicitly justified.

## Standard Workflow

Run commands from this skill's directory with `python3` (3.11+, zero third-party packages). `stdout` is always JSON; diagnostics stream to `stderr`.

### 1. Discover Running Desktop Windows & CLI Fallbacks

```bash
python3 scripts/agent_controller.py discover
```

Inspect `desktop.apps` to verify the target app (`cursor` or `vscode`), window title, `hasChatPanel`, `hasPrompt`, `mode`, `model`, and `busy`.

### 2. Bind a Session Once (`start`)

```bash
python3 scripts/agent_controller.py start \
  --target cursor \
  --window "Grok Build" \
  --new-chat \
  --max-turns 25 \
  --ledger /tmp/controller-run.jsonl
```

Store the returned `session` handle (e.g. `sess-a1b2c3d4e5`).

### 3. Drive Multi-Turn Conversation (`send` / `click` / `read` / `cancel`)

```bash
# Short prompt:
python3 scripts/agent_controller.py send --session "<session>" --prompt "Review the requirements and list open questions."

# Long or multi-line prompt via stdin (no temp files needed):
python3 scripts/agent_controller.py send --session "<session>" --prompt - <<'EOF'
Multi-line prompt text...
EOF
```

Act on the deterministic exit code:
- **`0`**: Turn completed cleanly (`reply` contains the structured assistant response).
- **`4`**: Target paused on an interactive approval/question card (`waiting_for_action: true`, inspect `pendingActions`, then run `click --session "<session>" --action-id "<id>" --wait 120` only when authorized).
- **`2`**: Per-turn wait timeout (`status` / `read` to inspect progress or `cancel` to abort).
- **`3`**: Session `max_turns` circuit breaker tripped—stop and report to the user.
- **`1`**: Configuration, permission, or target error (read `error` + `hint`).

### 4. Close Cleanly (`stop` / `gc`)

```bash
python3 scripts/agent_controller.py stop --session "<session>"
```

## On-Demand Reference Loading

- **When troubleshooting macOS Accessibility, Cursor/VS Code selectors, multi-window targeting, focus/clipboard behavior, or interactive `click` cards:** Read [references/desktop-adapters.md](references/desktop-adapters.md).
- **When using optional `--transport cli` (permission tiers `read-only` / `workspace-write` / `full`, valid Copilot `--deny-tool` syntax, `--mcp-profile`, or Tier 2 experimental `claude`/`codex`):** Read [references/cli-fallback.md](references/cli-fallback.md).

