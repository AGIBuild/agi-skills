#!/usr/bin/env python3
"""Minimal zero-dependency OpenAI Responses API -> Chat Completions bridge.

Use this when a local inference engine only implements /v1/chat/completions
(returning 404/405/501 on /v1/responses). Translates both non-streaming JSON
and SSE streaming, including function/custom tool calls, while stripping
unsupported cloud-only items such as `additional_tools` and `web_search`.
"""

from __future__ import annotations

import argparse
import http.server
import json
import sys
import time
import urllib.error
import urllib.request
import uuid
from typing import Any

HOSTED_TOOL_PREFIXES = (
    "web_search",
    "file_search",
    "code_interpreter",
    "image_generation",
    "tool_search",
    "mcp",
)


def _extract_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for p in content:
            if isinstance(p, str):
                parts.append(p)
            elif isinstance(p, dict) and isinstance(p.get("text"), str):
                parts.append(p["text"])
        return "".join(parts)
    return str(content)


def _convert_user_content(content: Any) -> Any:
    if not isinstance(content, list):
        return _extract_text(content)
    parts: list[dict[str, Any]] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind in ("input_text", "output_text", "text") and isinstance(part.get("text"), str):
            parts.append({"type": "text", "text": part["text"]})
        elif kind == "input_image":
            img = part.get("image_url")
            url = img.get("url") if isinstance(img, dict) else img
            if isinstance(url, str) and url:
                parts.append({"type": "image_url", "image_url": {"url": url}})
    if len(parts) == 1 and parts[0]["type"] == "text":
        return parts[0]["text"]
    return parts if parts else ""


def responses_to_chat(body: dict[str, Any]) -> tuple[dict[str, Any], set[str]]:
    messages: list[dict[str, Any]] = []
    instructions = body.get("instructions")
    if isinstance(instructions, str) and instructions:
        messages.append({"role": "system", "content": instructions})

    raw_input = body.get("input", [])
    if isinstance(raw_input, str):
        items = [{"type": "message", "role": "user", "content": raw_input}]
    elif isinstance(raw_input, list):
        items = raw_input
    else:
        items = []

    pending_assistant: dict[str, Any] | None = None

    def flush_assistant() -> None:
        nonlocal pending_assistant
        if pending_assistant is not None:
            messages.append(pending_assistant)
            pending_assistant = None

    for item in items:
        if not isinstance(item, dict):
            continue
        kind = item.get("type", "message")
        if kind == "message":
            role = item.get("role", "user")
            if role in ("system", "developer"):
                flush_assistant()
                messages.append({"role": "system", "content": _extract_text(item.get("content"))})
            elif role == "user":
                flush_assistant()
                messages.append({"role": "user", "content": _convert_user_content(item.get("content"))})
            elif role == "assistant":
                pending_assistant = pending_assistant or {"role": "assistant", "content": ""}
                txt = _extract_text(item.get("content"))
                if txt:
                    pending_assistant["content"] = (pending_assistant.get("content") or "") + txt
        elif kind == "function_call":
            pending_assistant = pending_assistant or {"role": "assistant", "content": ""}
            pending_assistant.setdefault("tool_calls", []).append(
                {
                    "id": item.get("call_id") or f"call_{uuid.uuid4().hex[:12]}",
                    "type": "function",
                    "function": {
                        "name": item.get("name", ""),
                        "arguments": item.get("arguments", "{}"),
                    },
                }
            )
        elif kind == "custom_tool_call":
            pending_assistant = pending_assistant or {"role": "assistant", "content": ""}
            pending_assistant.setdefault("tool_calls", []).append(
                {
                    "id": item.get("call_id") or f"call_{uuid.uuid4().hex[:12]}",
                    "type": "function",
                    "function": {
                        "name": item.get("name", ""),
                        "arguments": json.dumps({"input": item.get("input", "")}),
                    },
                }
            )
        elif kind in ("function_call_output", "custom_tool_call_output"):
            flush_assistant()
            output = item.get("output")
            if isinstance(output, dict) and "content" in output:
                output = output["content"]
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": item.get("call_id", ""),
                    "content": _extract_text(output),
                }
            )
        # Gracefully ignore unsupported items like `additional_tools` or `reasoning` summaries

    flush_assistant()

    custom_tool_names: set[str] = set()
    chat_tools: list[dict[str, Any]] = []
    for tool in body.get("tools") or []:
        if not isinstance(tool, dict):
            continue
        t = str(tool.get("type", ""))
        if any(t.startswith(prefix) for prefix in HOSTED_TOOL_PREFIXES):
            continue
        if t == "function":
            fn = {
                k: tool[k]
                for k in ("name", "description", "parameters", "strict")
                if k in tool
            }
            if fn.get("name"):
                chat_tools.append({"type": "function", "function": fn})
        elif t == "custom" and tool.get("name"):
            custom_tool_names.add(tool["name"])
            chat_tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": tool["name"],
                        "description": tool.get("description", ""),
                        "parameters": {
                            "type": "object",
                            "properties": {"input": {"type": "string"}},
                            "required": ["input"],
                        },
                    },
                }
            )
        elif t == "namespace" and isinstance(tool.get("tools"), list):
            ns = tool.get("name", "")
            for child in tool["tools"]:
                if isinstance(child, dict) and child.get("name"):
                    fn = {
                        k: child[k]
                        for k in ("description", "parameters", "strict")
                        if k in child
                    }
                    fn["name"] = f"{ns}__{child['name']}" if ns else child["name"]
                    chat_tools.append({"type": "function", "function": fn})

    chat_body: dict[str, Any] = {
        "model": body.get("model"),
        "messages": messages,
        "stream": bool(body.get("stream", False)),
    }
    if chat_tools:
        chat_body["tools"] = chat_tools
        if "tool_choice" in body:
            chat_body["tool_choice"] = body["tool_choice"]
        if "parallel_tool_calls" in body:
            chat_body["parallel_tool_calls"] = body["parallel_tool_calls"]
    if isinstance(body.get("max_output_tokens"), int):
        chat_body["max_tokens"] = body["max_output_tokens"]
    if isinstance(body.get("temperature"), (int, float)):
        chat_body["temperature"] = body["temperature"]
    if isinstance(body.get("top_p"), (int, float)):
        chat_body["top_p"] = body["top_p"]
    return chat_body, custom_tool_names


def _usage_obj(raw_usage: dict[str, Any] | None) -> dict[str, Any]:
    u = raw_usage or {}
    in_tok = int(u.get("prompt_tokens") or 0)
    out_tok = int(u.get("completion_tokens") or 0)
    return {
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "total_tokens": int(u.get("total_tokens") or (in_tok + out_tok)),
    }


def _make_response_obj(
    resp_id: str,
    model: str,
    status: str,
    output: list[dict[str, Any]],
    usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": resp_id,
        "object": "response",
        "created_at": int(time.time()),
        "status": status,
        "model": model,
        "output": output,
        "usage": _usage_obj(usage),
        "error": None,
    }


def _tool_output_item(tc: dict[str, Any], custom_names: set[str]) -> dict[str, Any]:
    fn = tc.get("function", {})
    name = fn.get("name", "")
    call_id = tc.get("id") or f"call_{uuid.uuid4().hex[:12]}"
    args_str = fn.get("arguments", "{}")
    if name in custom_names:
        raw_input = args_str
        try:
            parsed = json.loads(args_str)
            if isinstance(parsed, dict) and isinstance(parsed.get("input"), str):
                raw_input = parsed["input"]
        except json.JSONDecodeError:
            pass
        return {
            "id": f"ctc_{uuid.uuid4().hex[:12]}",
            "type": "custom_tool_call",
            "status": "completed",
            "call_id": call_id,
            "name": name,
            "input": raw_input,
        }
    return {
        "id": f"fc_{uuid.uuid4().hex[:12]}",
        "type": "function_call",
        "status": "completed",
        "call_id": call_id,
        "name": name,
        "arguments": args_str,
    }


def make_handler(upstream_base: str, upstream_key: str | None):
    upstream_base = upstream_base.rstrip("/")

    class BridgeHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send_json(self, code: int, obj: Any) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Server", "codex-responses-bridge")
            self.end_headers()
            self.wfile.write(raw)

        def _upstream_headers(self) -> dict[str, str]:
            headers = {"Content-Type": "application/json", "Accept": "application/json"}
            auth = self.headers.get("Authorization")
            if upstream_key:
                headers["Authorization"] = f"Bearer {upstream_key}"
            elif auth:
                headers["Authorization"] = auth
            return headers

        def do_GET(self) -> None:
            if self.path == "/health":
                self._send_json(200, {"status": "ok", "upstream": upstream_base})
                return
            if self.path.rstrip("/") in ("/v1/models", "/models"):
                req = urllib.request.Request(
                    f"{upstream_base}/models", headers=self._upstream_headers()
                )
                try:
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        raw = resp.read()
                        self.send_response(resp.status)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                except Exception as err:
                    self._send_json(502, {"error": {"message": str(err), "type": "server_error"}})
                return
            self._send_json(404, {"error": {"message": f"Not found: {self.path}", "type": "not_found_error"}})

        def do_POST(self) -> None:
            if self.path.rstrip("/") not in ("/v1/responses", "/responses"):
                self._send_json(404, {"error": {"message": f"Not found: {self.path}", "type": "not_found_error"}})
                return

            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length)
            try:
                body = json.loads(raw_body.decode("utf-8"))
            except json.JSONDecodeError as err:
                self._send_json(400, {"error": {"message": f"Invalid JSON: {err}", "type": "invalid_request_error"}})
                return

            chat_body, custom_names = responses_to_chat(body)
            model = str(chat_body.get("model") or "local-model")
            resp_id = f"resp_{uuid.uuid4().hex[:24]}"

            req = urllib.request.Request(
                f"{upstream_base}/chat/completions",
                data=json.dumps(chat_body).encode("utf-8"),
                headers=self._upstream_headers(),
                method="POST",
            )

            if not chat_body["stream"]:
                try:
                    with urllib.request.urlopen(req, timeout=300) as resp:
                        chat_resp = json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as err:
                    detail = err.read().decode("utf-8", errors="replace") if err.fp else str(err)
                    self._send_json(err.code, {"error": {"message": detail, "type": "upstream_error"}})
                    return
                except Exception as err:
                    self._send_json(502, {"error": {"message": str(err), "type": "server_error"}})
                    return

                choice = (chat_resp.get("choices") or [{}])[0]
                msg = choice.get("message") or {}
                output: list[dict[str, Any]] = []
                reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
                if reasoning:
                    output.append(
                        {
                            "id": f"rs_{uuid.uuid4().hex[:16]}",
                            "type": "reasoning",
                            "status": "completed",
                            "summary": [{"type": "summary_text", "text": reasoning}],
                            "content": [{"type": "reasoning_text", "text": reasoning}],
                        }
                    )
                text = msg.get("content") or ""
                if text:
                    output.append(
                        {
                            "id": f"msg_{uuid.uuid4().hex[:16]}",
                            "type": "message",
                            "status": "completed",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": text, "annotations": []}],
                        }
                    )
                for tc in msg.get("tool_calls") or []:
                    output.append(_tool_output_item(tc, custom_names))
                self._send_json(
                    200,
                    _make_response_obj(resp_id, model, "completed", output, chat_resp.get("usage")),
                )
                return

            # Streaming SSE translation
            try:
                upstream = urllib.request.urlopen(req, timeout=300)
            except urllib.error.HTTPError as err:
                detail = err.read().decode("utf-8", errors="replace") if err.fp else str(err)
                self._send_json(err.code, {"error": {"message": detail, "type": "upstream_error"}})
                return
            except Exception as err:
                self._send_json(502, {"error": {"message": str(err), "type": "server_error"}})
                return

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()

            seq = 0

            def send_event(event_type: str, payload: dict[str, Any]) -> None:
                nonlocal seq
                payload["type"] = event_type
                payload["sequence_number"] = seq
                seq += 1
                chunk = f"event: {event_type}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                self.wfile.write(chunk.encode("utf-8"))
                self.wfile.flush()

            send_event(
                "response.created",
                {"response": _make_response_obj(resp_id, model, "in_progress", [])},
            )
            send_event(
                "response.in_progress",
                {"response": _make_response_obj(resp_id, model, "in_progress", [])},
            )

            msg_item_id = f"msg_{uuid.uuid4().hex[:16]}"
            rs_item_id = f"rs_{uuid.uuid4().hex[:16]}"
            msg_started = False
            rs_acc: list[str] = []
            text_acc: list[str] = []
            tool_acc: dict[int, dict[str, Any]] = {}
            usage: dict[str, Any] | None = None

            try:
                with upstream:
                    for raw_line in upstream:
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(chunk.get("usage"), dict):
                            usage = chunk["usage"]
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}

                        rs_piece = delta.get("reasoning_content") or delta.get("reasoning")
                        if rs_piece:
                            rs_acc.append(rs_piece)

                        piece = delta.get("content")
                        if piece:
                            if not msg_started:
                                msg_started = True
                                send_event(
                                    "response.output_item.added",
                                    {
                                        "output_index": 0,
                                        "item": {
                                            "id": msg_item_id,
                                            "type": "message",
                                            "status": "in_progress",
                                            "role": "assistant",
                                            "content": [],
                                        },
                                    },
                                )
                                send_event(
                                    "response.content_part.added",
                                    {
                                        "item_id": msg_item_id,
                                        "output_index": 0,
                                        "content_index": 0,
                                        "part": {"type": "output_text", "text": "", "annotations": []},
                                    },
                                )
                            text_acc.append(piece)
                            send_event(
                                "response.output_text.delta",
                                {
                                    "item_id": msg_item_id,
                                    "output_index": 0,
                                    "content_index": 0,
                                    "delta": piece,
                                },
                            )

                        for tc_delta in delta.get("tool_calls") or []:
                            idx = int(tc_delta.get("index", 0))
                            entry = tool_acc.setdefault(
                                idx,
                                {
                                    "id": tc_delta.get("id") or f"call_{uuid.uuid4().hex[:12]}",
                                    "function": {"name": "", "arguments": ""},
                                },
                            )
                            if tc_delta.get("id"):
                                entry["id"] = tc_delta["id"]
                            fn_delta = tc_delta.get("function") or {}
                            if fn_delta.get("name"):
                                entry["function"]["name"] += fn_delta["name"]
                            if fn_delta.get("arguments"):
                                entry["function"]["arguments"] += fn_delta["arguments"]
            finally:
                final_output: list[dict[str, Any]] = []
                next_index = 0
                if msg_started:
                    full_text = "".join(text_acc)
                    send_event(
                        "response.output_text.done",
                        {
                            "item_id": msg_item_id,
                            "output_index": 0,
                            "content_index": 0,
                            "text": full_text,
                        },
                    )
                    part = {"type": "output_text", "text": full_text, "annotations": []}
                    send_event(
                        "response.content_part.done",
                        {
                            "item_id": msg_item_id,
                            "output_index": 0,
                            "content_index": 0,
                            "part": part,
                        },
                    )
                    msg_item = {
                        "id": msg_item_id,
                        "type": "message",
                        "status": "completed",
                        "role": "assistant",
                        "content": [part],
                    }
                    send_event(
                        "response.output_item.done",
                        {"output_index": 0, "item": msg_item},
                    )
                    final_output.append(msg_item)
                    next_index = 1

                if rs_acc:
                    full_rs = "".join(rs_acc)
                    rs_item = {
                        "id": rs_item_id,
                        "type": "reasoning",
                        "status": "completed",
                        "summary": [{"type": "summary_text", "text": full_rs}],
                        "content": [{"type": "reasoning_text", "text": full_rs}],
                    }
                    send_event(
                        "response.output_item.added",
                        {"output_index": next_index, "item": rs_item},
                    )
                    send_event(
                        "response.output_item.done",
                        {"output_index": next_index, "item": rs_item},
                    )
                    final_output.append(rs_item)
                    next_index += 1

                for idx in sorted(tool_acc):
                    tc_item = _tool_output_item(tool_acc[idx], custom_names)
                    send_event(
                        "response.output_item.added",
                        {"output_index": next_index, "item": tc_item},
                    )
                    send_event(
                        "response.output_item.done",
                        {"output_index": next_index, "item": tc_item},
                    )
                    final_output.append(tc_item)
                    next_index += 1

                send_event(
                    "response.completed",
                    {
                        "response": _make_response_obj(
                            resp_id, model, "completed", final_output, usage
                        )
                    },
                )

        def log_message(self, fmt: str, *args: Any) -> None:
            sys.stderr.write(f"[bridge] {fmt % args}\n")

    return BridgeHandler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Local OpenAI Responses API -> Chat Completions bridge."
    )
    parser.add_argument(
        "--upstream",
        required=True,
        help="Upstream OpenAI-compatible base URL (e.g. http://127.0.0.1:8080/v1)",
    )
    parser.add_argument("--api-key", help="Optional Bearer key for upstream")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=18080, help="Bind port (default: 18080)")
    args = parser.parse_args(argv)

    upstream = args.upstream.rstrip("/")
    if not upstream.endswith("/v1"):
        upstream = upstream + "/v1"

    server = http.server.ThreadingHTTPServer(
        (args.host, args.port), make_handler(upstream, args.api_key)
    )
    print(
        f"Responses bridge listening on http://{args.host}:{args.port}/v1 -> {upstream}",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
