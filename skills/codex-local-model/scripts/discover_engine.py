#!/usr/bin/env python3
"""Discover running local OpenAI-compatible LLM engines and probe Responses API support."""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_ENDPOINTS = [
    ("http://127.0.0.1:8000/v1", "Splash / vLLM / oMLX"),
    ("http://127.0.0.1:11434/v1", "Ollama"),
    ("http://127.0.0.1:1234/v1", "LM Studio"),
    ("http://127.0.0.1:8080/v1", "llama.cpp"),
    ("http://127.0.0.1:30000/v1", "SGLang"),
    ("http://127.0.0.1:8001/v1", "Local OpenAI-compatible"),
]


def normalize_base_url(url: str) -> str:
    url = url.strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        url = "http://" + url
    parsed = urllib.parse.urlsplit(url)
    path = parsed.path.rstrip("/")
    if not path:
        path = "/v1"
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def root_origin(base_url: str) -> str:
    parsed = urllib.parse.urlsplit(base_url)
    return f"{parsed.scheme}://{parsed.netloc}"


def http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    api_key: str | None = None,
    timeout: float = 4.0,
) -> tuple[int, dict[str, str], Any, str]:
    headers = {"Accept": "application/json"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = None
            return resp.status, resp_headers, parsed, raw
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace") if err.fp else ""
        resp_headers = {k.lower(): v for k, v in err.headers.items()} if err.headers else {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = None
        return err.code, resp_headers, parsed, raw
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        return 0, {}, None, str(err)


def detect_engine_name(
    base_url: str,
    resp_headers: dict[str, str],
    models_data: list[dict[str, Any]],
    fallback_hint: str,
) -> str:
    server = resp_headers.get("server", "").lower()
    owned_by = " ".join(str(m.get("owned_by", "")).lower() for m in models_data)
    if "splash" in server or "splash" in owned_by:
        return "splash"
    if "omlx" in server or "omlx" in owned_by:
        return "omlx"
    if "vllm" in server or "vllm" in owned_by:
        return "vllm"
    if "sglang" in server or "sglang" in owned_by:
        return "sglang"
    if "llama.cpp" in server or "llamacpp" in owned_by:
        return "llama.cpp"
    if "lm studio" in server or "organization_owner" in owned_by:
        return "lmstudio"

    origin = root_origin(base_url)
    status, _, parsed, _ = http_json(f"{origin}/api/tags", timeout=1.5)
    if status == 200 and isinstance(parsed, dict) and "models" in parsed:
        return "ollama"

    port = urllib.parse.urlsplit(base_url).port
    if port == 11434:
        return "ollama"
    if port == 1234:
        return "lmstudio"
    if port == 8080:
        return "llama.cpp"
    if port == 30000:
        return "sglang"
    return fallback_hint.lower().split("/")[0].strip() or "openai-compatible"


def ollama_context_window(base_url: str, model_id: str) -> int | None:
    origin = root_origin(base_url)
    status, _, parsed, _ = http_json(
        f"{origin}/api/show",
        method="POST",
        payload={"name": model_id},
        timeout=2.0,
    )
    if status != 200 or not isinstance(parsed, dict):
        return None
    model_info = parsed.get("model_info")
    if isinstance(model_info, dict):
        for key, val in model_info.items():
            if key.endswith(".context_length") and isinstance(val, int) and val > 0:
                return val
    return None


def extract_model_info(
    base_url: str, engine: str, item: dict[str, Any]
) -> dict[str, Any]:
    model_id = str(item.get("id") or item.get("name") or "")
    ctx = (
        item.get("max_model_len")
        or item.get("context_length")
        or item.get("max_context_length")
        or item.get("n_ctx")
    )
    if not isinstance(ctx, int) or ctx <= 0:
        ctx = ollama_context_window(base_url, model_id) if engine == "ollama" else None
    modalities = item.get("input_modalities")
    if isinstance(modalities, list) and all(isinstance(x, str) for x in modalities):
        vision = "image" in modalities
    else:
        vision = bool(item.get("vision", False))
    reasoning_info = item.get("reasoning") if isinstance(item.get("reasoning"), dict) else None
    efforts = (
        reasoning_info.get("efforts")
        if reasoning_info and isinstance(reasoning_info.get("efforts"), list)
        else None
    )
    return {
        "id": model_id,
        "context_window": ctx,
        "vision": vision,
        "reasoning_efforts": efforts,
        "owned_by": item.get("owned_by"),
    }


def probe_protocol(
    base_url: str, model_id: str, api_key: str | None, timeout: float
) -> tuple[str, str]:
    status, _, parsed, raw = http_json(
        f"{base_url}/responses",
        method="POST",
        payload={
            "model": model_id,
            "input": "Reply with OK.",
            "max_output_tokens": 16,
            "stream": False,
        },
        api_key=api_key,
        timeout=timeout,
    )
    if status == 200:
        return "responses_native", "POST /v1/responses succeeded (HTTP 200)"
    if status in (401, 403):
        return "auth_required", f"HTTP {status}: API key required"
    if status in (404, 405, 501):
        chat_status, _, _, _ = http_json(
            f"{base_url}/chat/completions",
            method="POST",
            payload={
                "model": model_id,
                "messages": [{"role": "user", "content": "Reply with OK."}],
                "max_tokens": 16,
                "stream": False,
            },
            api_key=api_key,
            timeout=timeout,
        )
        if chat_status == 200:
            return (
                "chat_only",
                f"/v1/responses returned HTTP {status}, but /v1/chat/completions works (use scripts/responses_bridge.py)",
            )
        return "unknown", f"/v1/responses returned HTTP {status}; /v1/chat/completions returned HTTP {chat_status}"
    if status == 400:
        msg = ""
        if isinstance(parsed, dict):
            err = parsed.get("error")
            msg = err.get("message", "") if isinstance(err, dict) else str(err or "")
        return "responses_native", f"POST /v1/responses endpoint active (HTTP 400: {msg[:160]})"
    if status == 0:
        return "unreachable", f"Request failed: {raw[:160]}"
    return "unknown", f"POST /v1/responses returned HTTP {status}: {raw[:160]}"


def inspect_endpoint(
    base_url: str,
    hint: str = "custom",
    *,
    api_key: str | None = None,
    skip_probe: bool = False,
    timeout: float = 2.5,
    probe_timeout: float = 25.0,
) -> dict[str, Any] | None:
    status, headers, parsed, raw = http_json(
        f"{base_url}/models", api_key=api_key, timeout=timeout
    )
    if status == 0:
        return None
    if status in (401, 403):
        return {
            "base_url": base_url,
            "engine": hint,
            "protocol": "auth_required",
            "protocol_detail": f"GET /models returned HTTP {status}",
            "models": [],
        }
    if status != 200 or not isinstance(parsed, dict):
        return None

    raw_models = parsed.get("data")
    if not isinstance(raw_models, list):
        raw_models = parsed.get("models") if isinstance(parsed.get("models"), list) else []

    engine = detect_engine_name(base_url, headers, raw_models, hint)
    models = [extract_model_info(base_url, engine, m) for m in raw_models if isinstance(m, dict)]
    models = [m for m in models if m["id"]]

    protocol = "not_probed"
    detail = "Skipped protocol probe"
    if not skip_probe and models:
        protocol, detail = probe_protocol(
            base_url, models[0]["id"], api_key, probe_timeout
        )
    elif not models:
        protocol = "no_models_loaded"
        detail = "Endpoint reachable, but /models returned an empty list"

    return {
        "base_url": base_url,
        "engine": engine,
        "protocol": protocol,
        "protocol_detail": detail,
        "models": models,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Discover running local OpenAI-compatible LLM engines."
    )
    parser.add_argument(
        "--base-url",
        help="Probe a single explicit base URL (e.g. http://127.0.0.1:11434/v1)",
    )
    parser.add_argument("--api-key", help="Optional Bearer API key for authenticated endpoints")
    parser.add_argument(
        "--skip-probe",
        action="store_true",
        help="Skip sending a test request to /v1/responses",
    )
    parser.add_argument(
        "--probe-timeout",
        type=float,
        default=25.0,
        help="Timeout in seconds for the /v1/responses probe (default: 25)",
    )
    parser.add_argument("--json", action="store_true", help="Output JSON")
    args = parser.parse_args(argv)

    results: list[dict[str, Any]] = []
    if args.base_url:
        norm = normalize_base_url(args.base_url)
        found = inspect_endpoint(
            norm,
            "custom",
            api_key=args.api_key,
            skip_probe=args.skip_probe,
            timeout=5.0,
            probe_timeout=args.probe_timeout,
        )
        if found:
            results.append(found)
    else:
        for url, hint in DEFAULT_ENDPOINTS:
            found = inspect_endpoint(
                url,
                hint,
                api_key=args.api_key,
                skip_probe=args.skip_probe,
                timeout=1.5,
                probe_timeout=args.probe_timeout,
            )
            if found:
                results.append(found)

    if args.json:
        print(json.dumps({"endpoints": results}, indent=2, ensure_ascii=False))
    else:
        if not results:
            print("No running local OpenAI-compatible LLM engines detected.")
            return 1
        for ep in results:
            print(f"[{ep['engine']}] {ep['base_url']}")
            print(f"  protocol: {ep['protocol']} ({ep['protocol_detail']})")
            if not ep["models"]:
                print("  models: (none loaded)")
            for idx, m in enumerate(ep["models"]):
                ctx = m["context_window"] if m["context_window"] else "unknown"
                vis = "text+image" if m["vision"] else "text"
                tag = " (default)" if idx == 0 else ""
                print(f"  - {m['id']}{tag} | ctx={ctx} | modalities={vis}")
    return 0 if results else 1


if __name__ == "__main__":
    sys.exit(main())
