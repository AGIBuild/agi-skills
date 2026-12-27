# Optional Headless CLI Fallback (`--transport cli`)

## Contents
1. [When to Use CLI Fallback](#1-when-to-use-cli-fallback)
2. [Target Support Tiers](#2-target-support-tiers)
3. [Permission Tiers & Valid `--deny-tool` Syntax](#3-permission-tiers--valid---deny-tool-syntax)
4. [MCP Profile & Reliability Guarantees](#4-mcp-profile--reliability-guarantees)

---

## 1. When to Use CLI Fallback

Default to `--transport desktop` on macOS. Switch to `--transport cli` only when:
- Running on Linux/Windows or headless CI without a Desktop IDE window.
- Running a background task where you must not interact with Desktop windows at all.
- Hard CLI-level `--permission read-only` sandboxing is required.

```bash
python3 scripts/agent_controller.py start \
  --transport cli \
  --target copilot \
  --workspace /path/to/repo \
  --permission read-only \
  --mcp-profile none

python3 scripts/agent_controller.py send \
  --session "<session>" \
  --prompt "Summarize the module structure."
```

---

## 2. Target Support Tiers

| Tier | Targets | Status |
| --- | --- | --- |
| **Tier 1 (Verified)** | `cursor` (`cursor-agent`), `copilot` (`copilot`) | Live-tested multi-turn resumption, JSON/JSONL parsing, read-only enforcement, and process-group timeout cleanup. |
| **Tier 2 (Experimental)** | `claude` (`claude`), `codex` (`codex`) | Command builders and parsers implemented from documented CLI flags; unverified on hosts without those binaries installed. |

---

## 3. Permission Tiers & Valid `--deny-tool` Syntax

`start --transport cli` **always defaults to `--permission read-only`** (no silent writes):

| Tier | Cursor CLI | Copilot CLI | Claude (Exp.) | Codex (Exp.) |
| --- | --- | --- | --- | --- |
| `read-only` *(default)* | `--mode ask` | `--deny-tool shell --deny-tool write` | `--permission-mode plan` | `--sandbox read-only` |
| `workspace-write` | default agent mode | `--allow-tool 'write(<workspace>/**)'` | default | default |
| `full` | `--force` | `--allow-all-tools` | `--dangerously-skip-permissions` | `--full-auto` |

### Valid Copilot `--deny-tool` Rules (Validated Pre-Flight)
Copilot CLI requires `kind` or `kind(arg)` syntax (run `copilot help permissions`). `agent_controller.py` rejects invalid colon-prefixed patterns (like `mcp:confluence*`) before launching:
- Built-in kinds: `shell`, `shell(git push)`, `write`, `write(.env)`, `read`, `url(https://*.example.com)`, `memory`
- MCP server tools: `<mcp-server-name>` or `<mcp-server-name>(<tool-name>)` — e.g. `runlayer-plugin(execute_tool)`.

> **Structural Limitation:** If a single proxy MCP server exposes both read and write actions through one multiplexed tool (e.g. `runlayer-plugin(execute_tool)`), CLI `--deny-tool` can only block the entire tool, not specific argument payloads. Use a `PreToolUse` hook for payload-level write blocking.

---

## 4. MCP Profile & Reliability Guarantees

- **`--mcp-profile none` *(default for CLI)*:** Automatically adds `--disable-builtin-mcps` plus `--disable-mcp-server <name>` for every server listed in `~/.copilot/mcp-config.json` to eliminate cold-start MCP handshake overhead. Pass `--mcp-profile default` when external MCP tools are needed.
- **Zero Orphaned Subprocesses:** Every CLI subprocess runs in its own POSIX process group (`start_new_session=True`). On timeout (`exit 2`), the controller sends `SIGTERM` (2s grace) followed by `SIGKILL` to the entire process group via `os.killpg`.
- **Resumable Even After Timeout:** Copilot pre-assigns a UUID via `--session-id` on Turn 1; Cursor omits the redundant `create-chat` spawn and terminates options with `--` so Markdown prompts starting with `-` are never misinterpreted as flags.
- **Bounded Stdout Output:** `--max-reply-chars` (default `16000`) always caps stdout `reply`, even when `--output-file <path>` saves the complete untruncated response to disk.
