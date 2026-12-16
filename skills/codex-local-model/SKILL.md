---
name: codex-local-model
description: Configure, verify, and toggle any local OpenAI-compatible LLM inference engine (Ollama, LM Studio, Splash, oMLX, llama.cpp, vLLM, SGLang, or custom endpoints) in Codex CLI and ChatGPT Desktop. Use when connecting Codex or ChatGPT Desktop to a local model, fixing custom provider errors (additional_tools, tool_search, web_search, wire_api="chat"), or switching back to OpenAI cloud models.
metadata:
  short-description: Connect any local LLM engine to Codex / ChatGPT Desktop
---

# Codex Local Model

Configure any local LLM server for **Codex CLI** and **ChatGPT Desktop** without locking to a specific inference engine.

## Required Invariants

Modern Codex and ChatGPT Desktop enforce four non-obvious constraints on custom local providers:

1. **Responses protocol only:** `wire_api = "chat"` is rejected at startup. Always use `wire_api = "responses"`. If the local engine only implements `/v1/chat/completions`, front it with `scripts/responses_bridge.py`.
2. **Custom `model_catalog_json` required for ChatGPT Desktop:** Without a catalog entry, ChatGPT Desktop's UI overrides `model` back to a built-in `gpt-6.x` / `gpt-5.6` model whose `tool_mode` (`"code_mode_only"`) injects `type: "additional_tools"` into `input`, causing local servers to reject requests with HTTP 400.
3. **Disable unsupported cloud-only capabilities:** Every local catalog entry must set `"tool_mode": null`, `"supports_search_tool": false`, and `"prefer_websockets": false`; `~/.codex/config.toml` must set `web_search = "disabled"`.
4. **Non-destructive & reversible:** Preserve unrelated keys (`plugins`, `mcp_servers`, `notify`, `desktop`), keep a one-time `.cloud.bak` backup, and restore cloud mode cleanly via `disable`.

## Workflow

Run scripts from this skill's directory using Python 3.11+ (stdlib only, zero external packages).

### 1. Discover Running Local Engine(s)

```bash
python3 scripts/discover_engine.py
# Or probe an explicit endpoint:
python3 scripts/discover_engine.py --base-url http://127.0.0.1:11434/v1 --json
```

- Inspect detected `engine`, `base_url`, `models`, `context_window`, and `protocol` (`responses_native`, `chat_only`, or `auth_required`).
- If multiple engines or models are running and the user did not specify which one to use, present the detected options briefly and confirm before mutating config.
- If `protocol` is `chat_only`, see [references/engine-compatibility.md](references/engine-compatibility.md) to start `scripts/responses_bridge.py` and target its local URL instead.

### 2. Configure Codex / ChatGPT Desktop

Enable globally (required for **ChatGPT Desktop** and default **Codex CLI**):

```bash
python3 scripts/configure_codex.py enable \
  --base-url http://127.0.0.1:8000/v1 \
  --model "<model-id>"
```

Useful options:
- `--provider-name <name>`: Provider key under `[model_providers.<name>]` (default: `localhost`).
- `--context-window <tokens>`: Override auto-detected context length (auto-computes `model_auto_compact_token_limit` at 90%).
- `--api-key <key>` or `--env-key <ENV_VAR>`: Attach auth if the local server or gateway requires one.
- `--vision`: Include `"image"` in `input_modalities` (auto-detected from `/v1/models` when available).
- `--profile <name>`: Write settings into `[profiles.<name>]` instead of top-level keys (useful for **Codex CLI only**, invoked as `codex -p <name>`, without changing ChatGPT Desktop's cloud default).

Check status or switch back to OpenAI cloud models anytime:

```bash
python3 scripts/configure_codex.py status
python3 scripts/configure_codex.py disable
```

### 3. Verify End-to-End Before Finishing

Always verify before reporting success:

```bash
python3 scripts/verify_connection.py
```

This checks:
1. Direct HTTP `GET /v1/models` and `POST /v1/responses` against the configured provider.
2. Live `codex app-server` handshake (`initialize` -> `model/list` -> `thread/start` -> `turn/start`) using the installed `codex` binary (or `ChatGPT.app`'s bundled `codex`), confirming the local model is selected as default and completes a turn with zero errors.

### 4. Finish & Remind About Restart

ChatGPT Desktop caches `~/.codex/config.toml` at launch and persists model bindings per thread. After verification passes, remind the user to:
1. Fully quit (`Cmd+Q`) and reopen ChatGPT Desktop.
2. Start a **new** thread (do not reuse a previously failed thread).

## Troubleshooting

Read [references/engine-compatibility.md](references/engine-compatibility.md) when encountering engine-specific quirks, HTTP 400 validation errors, or Chat-Completions-only servers.
