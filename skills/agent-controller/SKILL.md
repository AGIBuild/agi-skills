---
name: agent-controller
description: "Desktop-first controller for driving Cursor Desktop (Cursor / Grok Build) and VS Code (GitHub Copilot) Desktop across multi-turn sessions via a native macOS Accessibility engine, with an optional hardened headless CLI fallback (--transport cli). Use whenever the user asks to control Cursor from VS Code Copilot, control VS Code Copilot from Cursor, drive another desktop coding IDE/agent, inspect or click interactive chat cards/buttons in a desktop agent window, or automate multi-turn testing across coding agents—even if they do not name Accessibility, desktop-ax-driver, or cursor-agent. Do not use for single-agent local coding tasks, MCP server authoring, or configuring local LLM inference endpoints."
compatibility: "Primary Desktop transport requires macOS (Darwin), Xcode CLT (swiftc), Python 3.11+ (stdlib only), and macOS Accessibility permission. Optional --transport cli works cross-platform with cursor-agent or copilot CLI."
metadata:
  short-description: Desktop-first multi-turn controller for Cursor and VS Code Copilot
---

# Agent Controller

Drive **Cursor Desktop** (`cursor`) and **VS Code / GitHub Copilot Desktop** (`vscode`, alias `copilot`) through one cohesive, minimum-token CLI (`scripts/agent_controller.py`).

## Ownership & Architecture Boundaries

- **Control Plane vs Native Data Plane:**
  - **Write / UI Actions (`start`, `send`, `click`, `cancel`):** Default to `--transport desktop` (compiled Swift AX engine handling **on-top**, **behind**, **minimized**, and **partially occluded** windows automatically). Pass `--transport cli` only on non-macOS hosts, headless CI, or when macOS Accessibility is unavailable.
  - **Read / History / Subagents (`sessions`, `read`, `subagents`):** Read directly from each target's **native local session store by `session_id` / `agent_id`** (`~/.copilot/session-state/<sdkSessionId>/events.jsonl` + `agent-host.db`; Cursor `molten-search-index.sqlite` + `agent-transcripts/<id>/subagents/`). `start`/`send` auto-bind `target_session_id` so full history, tool traces, and **subagent inner conversations** are read without UI DOM scraping or virtual-scroll truncation (UI AX is used only as fallback if `--source ui` or while an async index catches up).
- **Zero Ad-Hoc Scripts:** Never write AppleScript, SQLite snippets, or polling loops. Everything—window recovery, session-ID binding, subagent parsing, circuit breakers (`--max-turns`, default `25`), bounded stdout (`--max-reply-chars`), and JSONL ledgering—is encapsulated in `scripts/`.
- **Minimum-Token Output by Default:** Compact single-line sparse JSON on `stdout`, diagnostics on `stderr`. Use `start --prompt ...` to bind and send Turn 1 in one call, and `--reply-only` on `send`/`read`/`subagents` for zero JSON wrapper tokens.
- **Never Auto-Approve Desktop Actions Without User Intent:** On approval (`Allow`/`Run`) or question cards, `send` exits early with code `4` (`waiting_for_action: true`, `pendingActions`). Inspect and decide—or ask the user—before calling `click`.
- **No Self-Control Loops:** `start` blocks targeting your own host IDE unless `--allow-self-control` is justified.

## Standard Workflow

Run from this skill's directory with `python3` (3.11+, stdlib only).

### 1. Discover Running Windows or Native Persisted Sessions

```bash
python3 scripts/agent_controller.py discover            # running desktop windows
python3 scripts/agent_controller.py sessions --limit 10 # native session_ids + subagent counts on disk
```

### 2. Start & Send Turn 1 in One Call (`start --prompt`)

```bash
python3 scripts/agent_controller.py start \
  --target cursor --new-chat --max-turns 25 \
  --prompt "Review the requirements and list open questions."
```

Store `session` (and returned native `target_session_id`). Omit `--prompt` to bind only.

### 3. Drive Multi-Turn Control & Inspect Full History / Subagents

```bash
# Send follow-up (--prompt - reads multi-line text from stdin; --reply-only strips JSON wrapper):
python3 scripts/agent_controller.py send --session "<session>" --prompt "Proceed with option B."

# Read full history from native store by session handle OR direct native --session-id (no window needed):
python3 scripts/agent_controller.py read --session "<session>" --turns 6
python3 scripts/agent_controller.py read --target copilot --session-id "<uuid>" --turns 10 --include-subagents

# List subagents spawned by a session, or inspect ONE subagent's full prompt/turns/result by --agent-id:
python3 scripts/agent_controller.py subagents --target copilot --session-id "<uuid>"
python3 scripts/agent_controller.py subagents --target copilot --session-id "<uuid>" --agent-id "<toolCallId_or_name>" --include-tools
```

Act strictly on deterministic exit codes:
- **`0`**: Completed cleanly.
- **`4`**: Paused on interactive card (`waiting_for_action: true`, inspect `pendingActions`; call `click --session "<session>" --action-id "<id>" --wait 120` only when authorized).
- **`2`**: Per-turn timeout (`status` / `read` to inspect or `cancel` to abort).
- **`3`**: `max_turns` circuit breaker tripped—stop and report to the user.
- **`1`**: Config, TCC permission (`AXIsProcessTrusted=false`), or target error (read `error` + `hint`).

### 4. Close Cleanly (`stop` / `gc`)

```bash
python3 scripts/agent_controller.py stop --session "<session>"
```

## On-Demand Reference Loading

- **Native session-store schemas (`session_id` / subagents), window states (top/behind/minimized/occluded), VS Code `editor.accessibilitySupport="off"`, `verify-matrix`, or macOS TCC Accessibility:** Read [references/desktop-adapters.md](references/desktop-adapters.md).
- **Optional `--transport cli` (permission tiers `read-only` / `workspace-write` / `full`, valid Copilot `--deny-tool` syntax, `--mcp-profile`, or Tier 2 experimental `claude`/`codex`):** Read [references/cli-fallback.md](references/cli-fallback.md).

