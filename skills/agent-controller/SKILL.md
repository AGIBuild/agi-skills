---
name: agent-controller
description: "Control and orchestrate another AI coding agent (Cursor / cursor-agent, GitHub Copilot CLI, Claude Code, or Codex) across multi-turn sessions using a unified non-interactive CLI controller, with a deterministic macOS Accessibility GUI fallback for live Cursor Desktop windows. Use whenever the user asks to drive Cursor from Copilot, drive Copilot from Cursor, control another coding assistant or IDE agent, delegate or automate multi-turn testing/workflows across coding agents, inspect or send prompts to a Cursor Desktop chat window, or set up cross-agent headless automation—even if they do not name cursor-agent, copilot CLI, or Accessibility. Do not use for single-agent local coding tasks, MCP server authoring, or configuring local LLM inference endpoints."
compatibility: "Requires Python 3.11+ (stdlib only) and at least one target CLI (cursor-agent, copilot, claude, or codex). macOS GUI fallback requires Darwin, Xcode CLT (swiftc), and macOS Accessibility permission."
metadata:
  short-description: Control Cursor, Copilot, Claude Code, and Codex across multi-turn sessions
---

# Agent Controller

Drive another AI coding agent (**Cursor**, **GitHub Copilot**, **Claude Code**, or **Codex**) reliably across multi-turn sessions from a single unified JSON CLI (`scripts/agent_controller.py`).

## Default Transport & Non-Negotiable Invariants

1. **Headless CLI First (Default):** Always default to `scripts/agent_controller.py send` (headless JSON/JSONL over subprocess). It avoids window focus hijacking, never touches the user's clipboard, survives UI layout changes, and supports deterministic permission flags. Use `scripts/agent_controller.py gui` **only** when the user explicitly needs to watch or validate live Cursor Desktop UI rendering.
2. **Zero Interactive Blocking:** Never run raw target CLIs interactively inside an agent shell without closing stdin and disabling prompts. `scripts/agent_controller.py` enforces `stdin=DEVNULL`, `--no-ask-user` (Copilot), and `--trust` (Cursor) automatically.
3. **Always Resume by Exact `session_id`:** Turn 1 returns a normalized JSON payload containing `"session_id"`. Pass `--session "<session_id>"` on Turn 2+ to preserve multi-turn state. Never rely on fuzzy session name matching in headless mode.
4. **Least-Privilege Permissions:** Start exploratory or Q&A turns with `--read-only`. Pass `--allow-all` only when the user explicitly authorizes the target agent to edit files or run tools, and pair it with `--deny-tool` rules (Copilot/Claude) or workspace hooks to block forbidden writes.
5. **Externalized State & Build Cache:** Never write compiled binaries, prompt files, or run logs inside this skill directory. `agent_controller.py` caches the compiled macOS GUI binary under `~/.cache/agent-controller/bin/` (override via `AGENT_CONTROLLER_CACHE_DIR`) and writes optional audit ledgers only to caller-chosen `--ledger <path.jsonl>`.
6. **Mandatory Circuit Breakers:** Enforce `<= 25` turns per orchestrated run, `<= 240s` per turn (`--timeout`), and `<= 2` retries per failed call. On breach, stop immediately and report the exact blocker plus partial session state.

## High-Signal Gotchas (Read Before Calling)

- **Copilot CLI cold start & MCP trimming:** `copilot -p` initializes built-in MCPs and every server in `~/.copilot/mcp-config.json` on each turn, which can add 45–100s+ of cold-start overhead. Pass `--disable-builtin-mcps` and repeatable `--disable-mcp-server <name>` for unused servers to cut latency, or keep `--timeout 240`.
- **VS Code `code chat` is fire-and-forget:** `code chat -m agent -r "<prompt>"` injects a prompt into VS Code UI but never returns the assistant's reply on `stdout`. Always use `--target copilot` (GitHub Copilot CLI) for closed-loop multi-turn control.
- **Cursor multi-window safety:** In GUI mode, never assume window index `0` is the right workspace or that the Chat panel is open. Always run `gui list-windows` first and pass `--window "<workspace_substring>"`.
- **Target CLI deny-tool gaps:** Copilot (`--deny-tool`) and Claude (`--disallowedTools`) enforce CLI-level tool denies natively; `cursor-agent` and `codex` do not accept `--deny-tool` flags—use `--read-only` or a deterministic `PreToolUse` hook when hard write-blocking is required.

## Workflow

Run all commands from this skill's directory with `python3` (3.11+, zero external packages).

### Step 1: Discover Available Targets

```bash
python3 scripts/agent_controller.py discover
# Add --probe-gui on macOS only if you plan to control a live Cursor Desktop window:
python3 scripts/agent_controller.py discover --probe-gui
```

Inspect `available_headless_targets` and confirm the target binary is installed before sending prompts.

### Step 2: Preview Command with `--dry-run` (Recommended for New Permission Profiles)

```bash
python3 scripts/agent_controller.py send \
  --target copilot \
  --workspace /path/to/repo \
  --read-only \
  --disable-builtin-mcps \
  --prompt "Summarize the architecture of this repo." \
  --dry-run
```

### Step 3: Drive Multi-Turn Headless Conversation

**Turn 1 (creates session and returns `session_id` + `reply`):**

```bash
python3 scripts/agent_controller.py send \
  --target copilot \
  --workspace /path/to/repo \
  --read-only \
  --prompt "Review the PRD in docs/prd.md and ask clarifying questions." \
  --ledger /tmp/controller-run.jsonl
```

**Turn 2+ (pass back the exact `session_id` from Turn 1):**

```bash
python3 scripts/agent_controller.py send \
  --target copilot \
  --workspace /path/to/repo \
  --session "<session_id_from_turn_1>" \
  --read-only \
  --prompt-file /tmp/turn2_prompt.txt \
  --ledger /tmp/controller-run.jsonl
```

- Switch `--target` freely between `cursor`, `copilot`, `claude`, and `codex` using the same interface.
- For long prompts or prompts containing quotes/newlines, write UTF-8 text to a temporary file and pass `--prompt-file`, then clean up temporary files when done.
- `stdout` is always a single JSON object (`ok`, `session_id`, `reply`, `duration_ms`, `exit_code`, `usage`); diagnostics and warnings stream exclusively to `stderr`.

### Step 4: Verify Before Finishing

- After modifying scripts or installing on a new machine, run the offline self-test:
  ```bash
  python3 scripts/agent_controller.py self-test
  ```
- For end-to-end verification against a live target, send a 2-turn `--read-only` echo probe (`Turn 1: reply with TOKEN_X` -> `Turn 2 --session <id>: repeat the token`) and confirm `ok: true` and exact memory continuity.

## On-Demand Reference Loading

- **When comparing CLI flags, debugging JSON/JSONL parsing, setting `--deny-tool` sandboxes, or handling auth/timeout errors:** Read [references/adapters-and-gotchas.md](references/adapters-and-gotchas.md).
- **When controlling a live Cursor / Grok Build Desktop window on macOS via Accessibility:** Read [references/macos-gui-fallback.md](references/macos-gui-fallback.md).
