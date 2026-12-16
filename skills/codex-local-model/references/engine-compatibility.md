# Local Engine Compatibility & Troubleshooting

## Common Local Endpoints

| Engine | Default `base_url` | Native `/v1/responses` | Notes |
| :--- | :--- | :--- | :--- |
| **Splash** | `http://127.0.0.1:8000/v1` | Yes | Strict Responses validation: rejects `additional_tools`, `tool_search`, and hosted `web_search`. |
| **oMLX** | `http://127.0.0.1:8000/v1` | Yes (0.8+) | Exposes OpenAI Responses and Chat Completions. |
| **vLLM** | `http://127.0.0.1:8000/v1` | Yes (modern builds) | Supports `/v1/responses`; check `--enable-auto-tool-choice` for tool calling. |
| **SGLang** | `http://127.0.0.1:30000/v1` | Yes (modern builds) | Supports `/v1/responses`; pass `--tool-call-parser` for tool calls. |
| **Ollama** | `http://127.0.0.1:11434/v1` | Yes (recent versions) | Older builds only expose `/v1/chat/completions` — use `responses_bridge.py` if `/v1/responses` returns 404. |
| **LM Studio** | `http://127.0.0.1:1234/v1` | Yes (0.3.x+ / Bionic) | Enable Local Server in LM Studio; older versions need `responses_bridge.py`. |
| **llama.cpp (`llama-server`)** | `http://127.0.0.1:8080/v1` | Version-dependent | If `/v1/responses` returns 404/405/501, point Codex at `responses_bridge.py`. |
| **PolyStrata / Strata / Other** | Custom port | Varies | Run `discover_engine.py --base-url <url>` to probe automatically. |

## Error-to-Fix Map

| Error message | Root cause | Fix |
| :--- | :--- | :--- |
| `` `wire_api = "chat"` is no longer supported `` | Modern Codex / ChatGPT Desktop removed the Chat Completions wire protocol. | Set `wire_api = "responses"`. If the local server only speaks `/v1/chat/completions`, run `scripts/responses_bridge.py` in front of it. |
| `only message, reasoning, function_call, function_call_output, custom_tool_call and custom_tool_call_output input items are supported` | ChatGPT Desktop fell back to a built-in model (`gpt-6.x` / `gpt-5.6`) whose `tool_mode` is `"code_mode_only"`, injecting an `additional_tools` input item. | Register the local model in `model_catalog_json` with `"tool_mode": null` and `"priority": 0`, set `model = "<local-model-id>"`, restart ChatGPT Desktop (`Cmd+Q`), and start a new thread. |
| `only function and custom tools are supported, not 'tool_search'` | The catalog entry has `"supports_search_tool": true` (default on built-in models). | Set `"supports_search_tool": false` in the custom catalog entry. |
| `only function and custom tools are supported, not 'web_search'` | Codex attaches OpenAI's hosted `web_search` tool by default. | Set `web_search = "disabled"` in `~/.codex/config.toml`. |
| `model_catalog_json path ... must contain at least one model` | Empty or unreadable catalog file. | Regenerate via `scripts/configure_codex.py enable`. |
| Model still fails inside an old ChatGPT thread | Existing threads persist the old model binding (`gpt-6.3-astra`). | Quit ChatGPT Desktop completely (`Cmd+Q`), reopen, and start a **new** thread. |

## Using `responses_bridge.py` for Chat-Completions-Only Engines

If `discover_engine.py` reports `protocol: "chat_only"`:

```bash
python3 scripts/responses_bridge.py \
  --upstream http://127.0.0.1:8080/v1 \
  --port 18080
```

Then configure Codex against `http://127.0.0.1:18080/v1`:

```bash
python3 scripts/configure_codex.py enable \
  --base-url http://127.0.0.1:18080/v1 \
  --provider-name local_bridge
```

The bridge forwards `GET /v1/models`, translates `POST /v1/responses` (both streaming SSE and non-streaming JSON, including `function_call` tool loops) to `/v1/chat/completions`, and strips unsupported hosted tools or `additional_tools` items.
