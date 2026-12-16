#!/usr/bin/env python3
"""Verify local model connectivity via both direct HTTP Responses API and codex app-server."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = Path.home() / ".codex" / "config.toml"
CHATGPT_CODEX_PATHS = [
    Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"),
    Path.home() / "Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
]

sys.path.insert(0, str(SCRIPT_DIR))
import discover_engine  # noqa: E402


def find_codex_binary(explicit: str | None = None) -> str | None:
    if explicit:
        return explicit if Path(explicit).exists() else None
    for candidate in CHATGPT_CODEX_PATHS:
        if candidate.exists():
            return str(candidate)
    return shutil.which("codex")


def verify_http(base_url: str, model: str, api_key: str | None, timeout: float) -> bool:
    print(f"[1/2] Direct HTTP check against {base_url} (model={model})")
    status, _, parsed, raw = discover_engine.http_json(
        f"{base_url}/models", api_key=api_key, timeout=5.0
    )
    if status != 200:
        print(f"  FAIL: GET /models returned HTTP {status}: {raw[:200]}")
        return False
    ids = [
        m.get("id")
        for m in (parsed.get("data", []) if isinstance(parsed, dict) else [])
        if isinstance(m, dict)
    ]
    print(f"  OK:   GET /models -> {len(ids)} model(s) available")

    status, _, parsed, raw = discover_engine.http_json(
        f"{base_url}/responses",
        method="POST",
        payload={
            "model": model,
            "input": "Reply with OK only.",
            "max_output_tokens": 32,
            "stream": False,
        },
        api_key=api_key,
        timeout=timeout,
    )
    if status != 200:
        print(f"  FAIL: POST /responses returned HTTP {status}: {raw[:300]}")
        return False
    print("  OK:   POST /responses returned HTTP 200")
    return True


def verify_codex_app_server(
    codex_bin: str,
    expected_model: str,
    *,
    profile: str | None,
    timeout: float,
) -> bool:
    print(f"[2/2] Codex app-server check using {codex_bin}")
    cmd = [
        codex_bin,
        "-c",
        "features.code_mode_host=true",
        "app-server",
        "-c",
        "features.statsig_gates=true",
    ]
    if profile:
        cmd.extend(["-p", profile])

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd="/tmp",
    )
    assert proc.stdin is not None and proc.stdout is not None

    try:
        for msg in (
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "clientInfo": {"name": "Codex Desktop", "version": "verify"},
                    "capabilities": {"experimentalApi": True},
                },
            },
            {"jsonrpc": "2.0", "method": "initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "model/list", "params": {}},
        ):
            proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

        deadline = time.time() + 10.0
        listed_models: list[dict[str, Any]] = []
        while time.time() < deadline:
            line = proc.stdout.readline()
            if not line:
                break
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if obj.get("id") == 2:
                listed_models = obj.get("result", {}).get("data", [])
                break

        default_entry = next((m for m in listed_models if m.get("isDefault")), None)
        if not default_entry or default_entry.get("id") != expected_model:
            print(
                f"  FAIL: model/list default is {default_entry.get('id') if default_entry else None!r}, "
                f"expected {expected_model!r}"
            )
            return False
        print(f"  OK:   model/list default -> {default_entry.get('id')} ({default_entry.get('displayName')})")

        proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "thread/start", "params": {}})
            + "\n"
        )
        proc.stdin.flush()

        tid = None
        deadline = time.time() + 10.0
        while time.time() < deadline:
            line = proc.stdout.readline()
            if not line:
                break
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if obj.get("id") == 3:
                thread = obj.get("result", {}).get("thread", {})
                tid = thread.get("id")
                print(
                    f"  OK:   thread/start -> provider={thread.get('modelProvider')}, model={thread.get('model')}"
                )
                break

        if not tid:
            print("  FAIL: thread/start did not return a thread id")
            return False

        proc.stdin.write(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "turn/start",
                    "params": {
                        "threadId": tid,
                        "input": [{"type": "text", "text": "Reply with OK only."}],
                    },
                }
            )
            + "\n"
        )
        proc.stdin.flush()

        end = time.time() + timeout
        reply_text = ""
        while time.time() < end:
            line = proc.stdout.readline()
            if not line:
                break
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            method = obj.get("method")
            params = obj.get("params", {})
            if method == "item/completed":
                item = params.get("item", {})
                if item.get("type") == "agentMessage":
                    reply_text = item.get("text", "")
            elif method == "error":
                print(f"  FAIL: app-server error -> {params}")
                return False
            elif method == "turn/completed":
                turn = params.get("turn", {})
                if turn.get("status") == "completed" and not turn.get("error"):
                    print(f"  OK:   turn/completed -> reply={reply_text.strip()[:80]!r}")
                    return True
                print(f"  FAIL: turn failed -> {turn.get('error')}")
                return False

        print("  FAIL: timed out waiting for turn/completed")
        return False
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify Codex / ChatGPT Desktop local model configuration end-to-end."
    )
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Path to config.toml")
    parser.add_argument("--profile", help="Optional Codex profile name")
    parser.add_argument("--codex-bin", help="Explicit path to codex binary")
    parser.add_argument("--http-only", action="store_true", help="Skip codex app-server test")
    parser.add_argument("--timeout", type=float, default=60.0, help="Turn timeout in seconds")
    args = parser.parse_args(argv)

    config_path = Path(args.config).expanduser()
    if not config_path.exists():
        print(f"Error: config file not found at {config_path}", file=sys.stderr)
        return 1

    data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    scope = data.get("profiles", {}).get(args.profile, {}) if args.profile else data
    provider_key = scope.get("model_provider")
    model = scope.get("model")
    provider = data.get("model_providers", {}).get(provider_key or "", {})
    base_url = provider.get("base_url")

    if not base_url or not model:
        print(
            "Error: active config does not specify a custom local provider and model.",
            file=sys.stderr,
        )
        return 1

    api_key = provider.get("experimental_bearer_token")
    if not api_key and provider.get("env_key"):
        api_key = os.environ.get(provider["env_key"])

    if not verify_http(base_url, model, api_key, args.timeout):
        return 1

    if args.http_only:
        print("All requested checks passed.")
        return 0

    codex_bin = find_codex_binary(args.codex_bin)
    if not codex_bin:
        print("[2/2] Skipped: no local codex binary found (HTTP check passed).")
        return 0

    if not verify_codex_app_server(
        codex_bin, model, profile=args.profile, timeout=args.timeout
    ):
        return 1

    print("All checks passed! Restart ChatGPT Desktop (Cmd+Q) and start a new thread.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
